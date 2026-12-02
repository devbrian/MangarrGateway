"""Per-request source context — rate-limited + retried HTTP (SRC-02/SRC-03).

The framework injects a ``SourceContext`` into a source hook. It draws the ONE
shared transport from the :class:`SessionManager` (never builds a client — R1),
gates outbound calls through the per-source ``AsyncLimiter`` at the CALL SITE
(CLAUDE.md aiolimiter caveat — not a transport hook), and wraps each request in a
tenacity retry (exp backoff + jitter; retry transport errors / 5xx; STOP and raise
``SourceError`` on 401/403/404). Sources may also emit soft ``warn()`` warnings (D-14).

Phase 4 (Comix) threads four anti-bot seams through this context WITHOUT a second
client or any change to the MangaDex path (R1):

* D-40 clearance injection — for a ``cloudflare*`` source with a present solver, the
  captured ``cf_clearance`` cookie + the EXACT UA it was issued for are injected per
  request as a single ``headers=`` override (the cookies ride a per-request ``Cookie``
  header alongside ``User-Agent`` — NOT the httpx ``cookies=`` kwarg, deprecated in
  httpx 0.28 and which would pin clearance onto the R1-shared client's jar). A
  mismatched UA silently invalidates the cookie (Pitfall 1), so the two stay coupled.
* D-35 403 reconciliation — for ``cloudflare*`` sources ONLY, a 403 carrying CF
  challenge markers triggers a single forced re-solve + one retry, branching BEFORE
  the permanent-4xx STOP gate; a non-challenge 403, a second challenge, or any
  MangaDex 403 stays terminal (Pitfall 2). Bounded: at most one re-solve (T-04-07).
* D-39 decrypt seam — a declared ``decrypt_scheme`` routes the response body through
  ``framework.decrypt`` before return; ``None`` is identity pass-through.
* D-36 health feed — a terminal failure calls ``source_health.record_failure()``; a
  clean success calls ``record_success()`` (the breaker driving dynamic ``/caps``).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx
import tenacity

from ..metrics.collector import get_collector
from .decrypt import decrypt
from .errors import SourceError

_log = logging.getLogger("manga_gateway")

# 260620-4im: the in-flight active proxy is TASK-LOCAL, not a shared ``ctx`` field.
# One ``SourceContext`` is shared by up to ``image_fetch_concurrency`` concurrent
# page tasks (the engine runs ``_one`` under an ``asyncio.TaskGroup``), so a plain
# ``self._active_proxy`` would let parallel ``fetch_image_via_pool`` calls clobber
# each other — a page could egress through a sibling's proxy, or through the DIRECT
# (banned) transport after a sibling's ``finally`` cleared it. A ``ContextVar`` is
# copied per task at ``create_task`` time, so each page's set/reset stays isolated
# to its own await chain (incl. the inner ``_send_emitting`` read). Module-level
# (NOT per instance) so frequent job contexts don't leak ContextVars.
# ``_sticky_proxy`` stays a plain ``ctx`` field — per-JOB shared state, by design.
#
# Phase 16: GENERALIZED from the old image-only contextvar to ``_ACTIVE_PROXY`` — it now
# carries the active proxy for EITHER the image leg (``fetch_image_via_pool``) OR an
# opted-in source's search leg (``_request_response`` pins the source's residential
# IP). The routing semantics are identical (D-04 pins ONE IP across image+search), so
# the rename is MECHANICAL (Pitfall 5). REGRESSION-CRITICAL: this contextvar is the
# image dimension's hot path (the #65 / 260620-4im byte-for-byte contract), so the
# rename was verified in isolation against the full image suite BEFORE any search-leg
# pinning (STEP B) was layered on top of it.
_ACTIVE_PROXY: ContextVar[PooledProxy | None] = ContextVar("active_proxy", default=None)

# 261201-39j: the search pin that served the LAST successful request in this task
# (None when it went out unpinned). Deliberately NOT reset by ``_request_response`` so
# the awaiting caller in the same task (the engine's per-page ``_one``) can read which
# IP served a page and rotate the pin off it when the bytes are a placeholder. Each
# page runs in its own TaskGroup task, so concurrent pages never see each other's pin.
_SERVED_PIN: ContextVar[PooledProxy | None] = ContextVar("served_pin", default=None)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiolimiter import AsyncLimiter

    from ..handles.store import HandleStore
    from ..models.caps import AntibotLevel
    from ..models.search import ExternalLinks
    from .antibot import AntiBotSolver
    from .enum_cache import CacheKey, Enumeration, EnumerationCache
    from .health import SourceHealth
    from .proxy_pool import PooledProxy, ProxyPool
    from .ratelimit import RateLimiter
    from .session import SessionManager
    from .session_prep import SessionPrep
    from .source_pin import SourcePinnedProxies

# Permanent (non-retryable) upstream statuses — STOP, do not retry (Pattern 3).
_PERMANENT_STATUSES = (401, 403, 404)


class _PinSolveFailed(Exception):
    """A Cloudflare solve could not clear the request's PINNED proxy (261201-39j).

    Control-flow signal only: raised while this request's search pin is active (the
    solver raised, or a CF challenge survived the forced re-solve) and caught by the
    rotation loop in ``SourceContext._request_response``, which rotates the pin (or,
    inside the origin-block retry, by that retry's own loop — PR #390 review). It
    never escapes ``_request_response`` — a spent budget becomes a ``SourceError``.
    """


# Phase-13 best-effort budget for external-tracker link resolution (D-03). 5.0s
# comfortably covers a normal detail GET + one short tenacity backoff while leaving
# ~25s of the 30s per-source fan-out budget for the (load-bearing) chapter
# enumeration; kept under the tenacity ``max=8`` backoff so a hung link fetch can
# never become the binding cost. A slow/hung fetch trips ``asyncio.timeout`` and is
# swallowed to ``None`` (chapters return unaffected, R6).
_EXTERNAL_LINKS_TIMEOUT_S = 5.0

# limiter-wait metric threshold (Open Question 2): only emit a ``limiter-wait``
# event when the acquire actually blocked longer than this — a token-bucket
# acquire that returns immediately (~0ms) would otherwise flood the store.
_LIMITER_WAIT_EMIT_THRESHOLD_MS = 5.0


def is_cf_challenge(resp: httpx.Response) -> bool:
    """True when ``resp`` looks like a Cloudflare interstitial challenge (D-35).

    Heuristic (RESEARCH Code Examples / A4 — exact markers pinned by the D-43 smoke):
    a 403/503 served by ``cloudflare`` carrying either the ``cf-mitigated`` header or a
    ``challenge-platform``/``cf_chl`` body marker. A plain 403 (no CF fingerprint) is
    NOT a challenge — it stays a permanent STOP (Pitfall 2).
    """
    if resp.status_code not in (403, 503):
        return False
    server = resp.headers.get("server", "").lower()
    if "cloudflare" not in server:
        return False
    if "cf-mitigated" in resp.headers:
        return True
    body = resp.content
    return b"challenge-platform" in body or b"cf_chl" in body


def is_csrf_failure(resp: httpx.Response) -> bool:
    """True when ``resp`` is a stale-CSRF-token rejection (D-03, MangaBall seam).

    The httpx-form-POST analog of :func:`is_cf_challenge`: a 403 whose body carries
    a CSRF-validation marker means the gateway's held token went stale (the token
    is session-bound, no assumed TTL — RECON §"Session / CSRF bootstrap"), so the
    session-prep provider should refresh + retry ONCE before the permanent-4xx STOP.
    A plain 403 (no marker) is NOT a CSRF failure — it stays terminal (D-03: the CF
    and CSRF branches are independent; a non-marker 403 retries on neither path).

    WR-04: the marker phrasing is not yet live-verified, so match defensively —
    case-insensitive, and tolerant of escaping/casing/localized wording — by
    requiring a lowercased ``csrf`` co-occurring with ``token`` or ``validation``.
    This catches the JSON-escaped / differently-cased / whitespace-padded variants
    a lexical ``b"CSRF token validation failed"`` substring match would miss, while
    the two-term co-occurrence avoids matching unrelated 403 bodies that merely
    mention "csrf" in passing.
    """
    if resp.status_code != 403:
        return False
    body = resp.content.lower()
    return b"csrf" in body and (b"token" in body or b"validation" in body)


def is_waf_block(resp: httpx.Response) -> bool:
    """True when ``resp`` is a WAF "malicious payload" false-positive block (D-03).

    The query-rewrite sibling of :func:`is_cf_challenge` / :func:`is_csrf_failure`:
    mangaball.net sits behind a WAF that returns a 403 carrying
    ``{"error":"Malicious payload detected", … "code":403}`` for ANY search POST whose
    ``search_input`` contains a SQL-injection-flavoured token (the literal word
    "System" is the one live-confirmed trigger). The word is extremely common in
    manhwa titles, so the block is a false positive the source can recover from by
    stripping the trigger token and retrying — hence a distinct, catchable signal
    rather than a terminal ``source_unavailable``.

    Cheap and defensive: the status guard fires FIRST (a 200 carrying the marker words
    or any 5xx is NOT a WAF block), then a literal ``b"Malicious payload"`` substring
    match against the raw body (no JSON parse — tolerant of body/escaping variations).
    A plain 403 (no marker) and a CSRF-failure 403 both return False, so they stay on
    their existing terminal/CSRF-reconcile paths untouched.

    mangaball-scoped: it is the ONLY source that returns the ``Malicious payload``
    body, so no other source can ever trigger this predicate.
    """
    if resp.status_code != 403:
        return False
    return b"Malicious payload" in resp.content


def _is_retryable(exc: BaseException) -> bool:
    """Retry transport errors and 5xx responses; never permanent 4xx (Pattern 3).

    ``raise_for_status`` turns a 5xx into ``httpx.HTTPStatusError`` AFTER the
    permanent-4xx gate has already converted 401/403/404 into ``SourceError``, so
    any ``HTTPStatusError`` reaching here with a >=500 status is genuinely transient.
    """
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


# 261201-ej5: the internal rate-limit bucket selector. ``"image"`` is reachable only
# through ``get_bytes_plain_with_headers(bucket=...)``, never via ``**params``.
_Bucket = Literal["default", "download", "image"]


def _pop_bucket(params: dict[str, Any]) -> Literal["default", "download"]:
    """Pop the optional ``bucket`` selector out of a ``**params`` query dict.

    The ``**params`` JSON methods (``get_json`` / ``get_json_array`` /
    ``get_json_plain``) accept an optional ``bucket="download"`` to route onto the
    second rate-limit bucket WITHOUT a typed keyword-only arg — a typed keyword-only
    arg makes mypy reject a source unpacking a query ``**dict[str, list[str]]`` into the
    call (mangadex's ``**{"includes[]": [...]}``). Defaults to ``"default"``; any
    non-``"download"`` value normalizes to ``"default"`` (the selector is gateway
    internal, never client input). No source uses ``bucket`` as a real query key.
    """
    raw = params.pop("bucket", "default")
    return "download" if raw == "download" else "default"


class SourceContext:
    """Framework-owned HTTP + warning context handed to a source hook."""

    def __init__(
        self,
        *,
        source_key: str,
        rate_limit_per_minute: int,
        download_rate_limit_per_minute: int | None = None,
        image_rate_limit_per_second: int | None = None,
        session: SessionManager,
        ratelimiter: RateLimiter,
        handle_store: HandleStore,
        solver: AntiBotSolver | None = None,
        antibot: AntibotLevel = "none",
        cloudflare_challenge_optional: bool = False,
        decrypt_scheme: str | None = None,
        decrypt_config: dict[str, Any] | None = None,
        source_health: SourceHealth | None = None,
        session_prep: SessionPrep | None = None,
        expected_pages: int | None = None,
        candidates_enumerated: int | None = None,
        enum_cache: EnumerationCache | None = None,
        retry_attempts: int = 4,
        use_download_transport: bool = False,
        proxy_pool: ProxyPool | None = None,
        image_via_proxy_pool: bool = False,
        image_proxy_max_attempts: int = 3,
        source_pins: SourcePinnedProxies | None = None,
        solve_search_via_proxy_pool: bool = False,
        is_origin_block_fn: Callable[[httpx.Response], bool] | None = None,
    ) -> None:
        self._source_key = source_key
        self._session = session
        # debug pool-starves-search-cooldown (2026-06-17): the DOWNLOAD path
        # (engine._build_context passes use_download_transport=True) routes its
        # manifest + image fetches through session.download_transport — a SEPARATE
        # connection pool — so a download backlog can never exhaust the pool the
        # search fan-out needs. The search/recent path leaves this False and uses
        # session.transport. Default False keeps every existing caller on the search
        # transport (which itself falls back to the single shared pool when no
        # distinct download transport was wired into the SessionManager).
        self._use_download_transport = use_download_transport
        # 260606-lyb Change 1: per-context tenacity attempt budget. A class-level
        # ``@tenacity.retry`` decorator is evaluated ONCE at import and cannot read
        # ``self``, so each HTTP method drives its retryer from this value at call
        # time (see ``_retrying``). Default 4 preserves the historic budget for the
        # download/job contexts and EVERY caller that does not pass it; the SEARCH
        # path (search.py / recent.py) builds contexts with ``retry_attempts=2`` so
        # a down source fails fast on a repeat search (1 retry, not 3).
        self._retry_attempts = retry_attempts
        # Shared across search + (future) download paths (SRC-03).
        self._limiter: AsyncLimiter = ratelimiter.for_source(
            source_key, rate_limit_per_minute
        )
        # 260625-rom / SRC-03 / D-30 optional SECOND bucket. Provisioned ONLY when the
        # source opts in via ``download_rate_limit_per_minute`` (None ⇒ stays None ⇒
        # single-bucket behavior byte-for-byte unchanged for every other source). The
        # ``:download`` key suffix keeps the two app-global memoized limiters distinct
        # (per ``RateLimiter.for_source``), so draining the token/DRM bucket never
        # consumes the search bucket's tokens. ``_send`` selects this limiter only for a
        # ``bucket="download"`` call AND only when it exists — a download-tagged call on
        # a non-opted source falls back to ``self._limiter`` (regression-safe).
        self._download_limiter: AsyncLimiter | None = (
            ratelimiter.for_source(
                f"{source_key}:download", download_rate_limit_per_minute
            )
            if download_rate_limit_per_minute is not None
            else None
        )
        # 261201-ej5 optional THIRD bucket: a short-window (1 s period) image limiter,
        # provisioned ONLY when the source opts in via ``image_rate_limit_per_second``.
        # The ``:image`` key suffix keeps it distinct from the search and download
        # limiters, and ``RateLimiter`` memoizes it app-wide, so every concurrent job of
        # the source shares ONE limiter (the upstream throttle is per egress IP).
        # ``_send`` selects it for a ``bucket="image"`` call; when it is None that call
        # stays UNGATED (never falls back onto ``self._limiter``).
        self._image_limiter: AsyncLimiter | None = (
            ratelimiter.for_source(
                f"{source_key}:image", image_rate_limit_per_second, time_period=1
            )
            if image_rate_limit_per_second is not None
            else None
        )
        self._handle_store = handle_store
        self._warnings: list[tuple[str, str]] = []
        # Phase-4 anti-bot seams (default-off so MangaDex/test sites stay minimal).
        self._solver = solver
        self._antibot = antibot
        # On-demand clearance (debug pooltimeout-recurrence): when True, the cf half
        # of ``_clearance_kwargs`` attaches only ALREADY-HELD clearance on the first
        # attempt (``solve_if_missing=False``) and defers a fresh solve to the
        # challenge-triggered D-35 reconcile, so a source with an intermittent CF
        # challenge self-heals either way. Default False keeps every eager
        # ``cloudflare*`` source unchanged.
        self._cloudflare_challenge_optional = cloudflare_challenge_optional
        self._decrypt_scheme = decrypt_scheme
        self._decrypt_config = decrypt_config
        self._source_health = source_health
        # Phase-7 session-prep seam (D-01, default-off → MangaDex/Comix unchanged).
        # Contributes a PHPSESSID cookie + X-CSRF-Token into the SAME per-request
        # header dict the cf_clearance half builds (D-02/D-04 union path).
        self._session_prep = session_prep
        # #83/IN-03 manifest-integrity hint. On the DOWNLOAD path the engine builds
        # this context with ``expected_pages`` = the resolved record's declared page
        # count, so a source's ``fetch_manifest`` can assert the extracted manifest
        # length matches what search declared. ``None`` on the SEARCH path (search
        # never resolves a manifest) and for sources that do not opt in — a source
        # reads ``ctx.expected_pages`` only if it wants the check (MangaBall does).
        self.expected_pages = expected_pages
        # 260605-e9a deliverable 5: a title-search source reports how many of its
        # ≤5 title candidates it actually deep-enumerated (fanned a chapter list
        # out for). The route reads ``ctx.candidates_enumerated`` after ``search``
        # and threads it onto the per-source ``source-result`` metric event.
        # ``None`` for sources that do not deep-enumerate.
        self.candidates_enumerated = candidates_enumerated
        # Phase-13 per-request external-links scratch map (D-01/D-02). A FREE source
        # (Comix/MangaDex/Atsumaru) stashes the raw per-series tracker-link dict it
        # already fetched during ``search`` here, keyed by series id, so its
        # zero-HTTP ``fetch_external_links`` reads it back with no second fetch.
        # ``ctx`` is per-request (search.py builds a fresh ctx per source), so this
        # mirrors the per-request public ``expected_pages``/``candidates_enumerated``
        # attrs above — it is scratch state, never cross-request shared.
        self.external_links_raw: dict[str, dict[str, Any]] = {}
        # Phase-9 enumeration-cache seam (CACHE-01, default-off → MangaDex/Comix and
        # every non-app unit test stay byte-for-byte unchanged, matching the
        # solver/session_prep default-None seams). ONE process-wide EnumerationCache
        # is threaded in by the POST /search route; the recent + download paths leave
        # it None (recent is never cached, download resolves one handle — CACHE-05).
        self._enum_cache = enum_cache
        # 260620-4im image proxy pool seam (default-off → every existing caller AND the
        # search path byte-for-byte unchanged). ``_proxy_pool`` is the shared pool;
        # ``_image_via_proxy_pool`` is THIS source's opt-in flag (only an opted-in
        # download ctx routes ``fetch_image`` through the pool). The sticky/active proxy
        # live HERE because ``ctx`` is per-job (engine._build_context), mirroring the
        # per-job ``_PREFERRED_ZONE_ATTR`` sidecar — never cross-job shared.
        self._proxy_pool = proxy_pool
        self._image_via_proxy_pool = image_via_proxy_pool
        self._image_proxy_max_attempts = image_proxy_max_attempts
        # The job's sticky proxy (reused across pages) — per-job shared state, correct
        # to live on the (per-job) ctx. The proxy currently IN FLIGHT is NOT here: it is
        # the module-level ``_ACTIVE_PROXY`` ContextVar so concurrent page tasks
        # sharing this ctx don't clobber each other's routing (see the note above).
        self._sticky_proxy: PooledProxy | None = None
        # Phase 16 search+solve proxy seam (PROXY-02..07, default-off ⇒ every existing
        # caller AND every non-opted source byte-for-byte unchanged). UNLIKE the image
        # seam above, the pin itself does NOT live on ctx (which is per-request, rebuilt
        # each search): it lives on the shared R1 ``SourcePinnedProxies`` singleton,
        # keyed per SOURCE, so the pinned IP OUTLIVES the per-request ctx rebuild (D-04:
        # the IP the cf_clearance was minted on persists across the search/solve legs).
        # ctx holds only: a REFERENCE to that singleton, this source's opt-in bool, and
        # the source's bound ``is_origin_block`` predicate (the D-08 rotation trigger,
        # threaded here at the four ctx-construction sites; Task 3 only CALLS it). All
        # three are read via getattr at the call sites so no source is named by key.
        self._source_pins = source_pins
        self._solve_search_via_proxy_pool = solve_search_via_proxy_pool
        self._is_origin_block_fn = is_origin_block_fn

    @property
    def handle_store(self) -> HandleStore:
        """The app-scoped handle store a source mints into (HDL-01)."""
        return self._handle_store

    @property
    def warnings(self) -> list[tuple[str, str]]:
        """Soft warnings emitted by the source during this request (D-14)."""
        return self._warnings

    def warn(self, code: str, message: str) -> None:
        """Emit a soft warning alongside returned releases (D-14, partial success)."""
        self._warnings.append((code, message))

    # ─────────────────────────── anti-bot helpers ───────────────────────────

    @property
    def _is_cloudflare(self) -> bool:
        """True for a ``cloudflare`` / ``cloudflare+encrypted`` source with a solver."""
        return self._antibot.startswith("cloudflare") and self._solver is not None

    async def _clearance_kwargs(
        self, *, force_cf: bool, force_csrf: bool, pinned: bool = False
    ) -> dict[str, Any]:
        """Build the per-request ``headers=`` kwarg from BOTH credential seams.

        D-02/D-04 union: the cf_clearance half (D-40, browser) and the session-prep
        half (D-01, httpx CSRF) compose into ONE per-request ``headers`` dict and ONE
        ``Cookie`` header. Each half independently returns nothing when it does not
        apply, so:

        * MangaDex (``antibot="none"``, ``session_prep=None``) → ``{}`` (byte-for-byte
          unchanged);
        * Comix (``cloudflare*``, ``session_prep=None``) → the cf half only;
        * MangaBall (``antibot="none"``, ``session_prep="csrf-bootstrap"``) → the CSRF
          half only — but the UNION path runs (D-04 built now, not special-cased).

        D-40 / R1 discipline (extended to the CSRF cookie): cookies ride a single
        per-request ``Cookie`` request header, NEVER the httpx ``cookies=`` kwarg
        (deprecated in httpx 0.28, would pin credentials onto the R1-shared client's
        jar and leak them onto every other source). Both halves' cookies join into the
        SAME ``Cookie`` string with ``"; "``. The cf half also pins the EXACT UA the
        cookie was issued for (Pitfall 1 — a mismatched UA silently invalidates it).
        The two retry escalations are INDEPENDENT (260624-ize): ``force_cf`` forces a
        fresh CF solve (D-35) on the cf half, ``force_csrf`` forces a session-prep
        refresh (D-03/D-05) on the csrf half. A CSRF-only-stale 403 on a union source
        (cf+csrf, e.g. MangaBall) therefore refreshes ONLY the CSRF token — the cf
        half stays peek-only, so the solver is never asked to mint clearance (no
        doomed solve when no live Cloudflare challenge is firing).
        """
        headers: dict[str, str] = {}
        cookie_parts: list[str] = []

        # cf_clearance half (D-40) — browser-issued cookie + its bound UA.
        if self._is_cloudflare:
            assert self._solver is not None  # guarded by _is_cloudflare
            # On-demand clearance: for an intermittent-challenge source on the FIRST
            # attempt (not a forced D-35 reconcile), peek the held clearance only —
            # never block on a fresh solve. If no challenge fires, the request just
            # succeeds with no solve; if one does, ``_request_response`` detects it
            # (``is_cf_challenge``) and retries with ``force_cf=True``, which drives a
            # real solve through the ``else`` branch below. Eager sources
            # (``cloudflare_challenge_optional=False``) keep ``solve_if_missing=True``.
            # ``force_cf`` is the ONLY signal that escalates this half — a CSRF-only
            # retry (``force_csrf=True``, ``force_cf=False``) leaves it peek-only.
            solve_if_missing = not (
                self._cloudflare_challenge_optional and not force_cf
            )
            try:
                clearance = await self._call_solver(
                    force_resolve=force_cf, solve_if_missing=solve_if_missing
                )
            except Exception as exc:
                # 261201-39j: a solve that fails on THIS request's pinned proxy is a
                # rotation signal (the IP may never clear); unpinned → unchanged.
                if pinned:
                    raise _PinSolveFailed from exc
                raise
            if clearance is not None:
                headers["User-Agent"] = clearance.user_agent
                cookie_parts.extend(
                    f"{name}={value}" for name, value in clearance.cookies.items()
                )

        # session-prep half (D-01) — CSRF token header + session cookie.
        if self._session_prep is not None:
            creds = await self._call_session_prep(force_refresh=force_csrf)
            if creds is not None:
                headers["X-CSRF-Token"] = creds.csrf_token
                cookie_parts.extend(
                    f"{name}={value}" for name, value in creds.cookies.items()
                )

        if cookie_parts:
            headers["Cookie"] = "; ".join(cookie_parts)
        return {"headers": headers} if headers else {}

    async def _session_prep_active(self) -> bool:
        """True iff session-prep yields credentials for THIS source (WR-03).

        The shared ``CsrfBootstrap`` is threaded into every source's context, so
        ``self._session_prep is not None`` is true even for MangaDex/Comix. The
        provider returns ``None`` for an unconfigured key, so a non-``None``
        ``prepare(source_key)`` result is the precise signal that this source is a
        real csrf-bootstrap source — the analog of ``_is_cloudflare`` requiring a
        present solver. Called only on the CSRF-403 reconcile path; the credentials
        are cached by the provider, so this does not add a network round-trip on the
        subsequent forced refresh.
        """
        if self._session_prep is None:
            return False
        return await self._call_session_prep(force_refresh=False) is not None

    async def _call_session_prep(self, *, force_refresh: bool) -> Any:
        """Call ``prepare``, passing the internal ``force_refresh`` path if supported.

        ``force_refresh`` is an internal escalation kwarg kept OFF the ``SessionPrep``
        Protocol (mirror the antibot ``force_resolve`` discipline, D-41). A provider
        that does not accept it (``NoSessionPrep``) is called with ``source_key`` only.
        """
        assert self._session_prep is not None
        prepare = self._session_prep.prepare
        if force_refresh and "force_refresh" in inspect.signature(prepare).parameters:
            return await prepare(self._source_key, force_refresh=True)  # type: ignore[call-arg]
        return await prepare(self._source_key)

    async def _call_solver(
        self, *, force_resolve: bool, solve_if_missing: bool = True
    ) -> Any:
        """Call ``get_clearance``, passing the internal escalation kwargs the solver
        supports.

        ``force_resolve`` (D-35 re-solve) and ``solve_if_missing`` (on-demand peek —
        ``False`` means "serve only already-held clearance, do NOT block on a fresh
        solve") are internal kwargs kept OFF the ``AntiBotSolver`` Protocol so the
        public seam does not churn (D-41). Each is forwarded ONLY when the chosen
        solver declares it, via ``inspect.signature`` — a solver that accepts neither
        (the ``NoopSolver`` default) is called with ``source_key`` only.
        ``solve_if_missing=True`` (the default) is never forwarded, so eager callers
        stay byte-for-byte unchanged.
        """
        assert self._solver is not None
        get = self._solver.get_clearance
        params = inspect.signature(get).parameters
        kwargs: dict[str, Any] = {}
        if force_resolve and "force_resolve" in params:
            kwargs["force_resolve"] = True
        if not solve_if_missing and "solve_if_missing" in params:
            kwargs["solve_if_missing"] = False
        return await get(self._source_key, **kwargs)

    async def _decrypt(self, body: bytes) -> bytes:
        """Route ``body`` through the framework decrypt seam (D-39; None = identity).

        Async by contract since 04-04: a registered scheme may be either sync or async,
        so the seam is awaited even though ``None`` and sync schemes pass through
        synchronously.
        """
        return await decrypt(self._decrypt_scheme, body, self._decrypt_config or {})

    @staticmethod
    def _parse_json_object(body: bytes) -> dict[str, Any]:
        """Parse ``body`` to a JSON object, raising a typed error on a non-object.

        IN-01: the ``get_json``/``post_json``/``get_json_plain`` return type is
        ``dict[str, Any]``, but ``json.loads`` of a top-level array/scalar body
        would satisfy that annotation at runtime and only blow up later as an
        ``AttributeError`` inside ``body.get(...)``. Validate the decoded type here
        so a malformed envelope surfaces as a typed ``SourceError`` instead.
        """
        result = json.loads(body)
        if not isinstance(result, dict):
            raise SourceError(
                "source_unavailable",
                f"non-object JSON body (got {type(result).__name__})",
            )
        return result

    @staticmethod
    def _parse_json_array(body: bytes) -> list[Any]:
        """Parse ``body`` to a top-level JSON array, raising on a non-array.

        The list-bodied twin of :meth:`_parse_json_object` (IN-01): the
        ``get_json_array`` return type is ``list[Any]``, but ``json.loads`` of a
        top-level object/scalar body would satisfy that annotation at runtime and
        only blow up later as a ``TypeError`` when the source iterates the rows.
        Validate the decoded type here so a malformed body surfaces as a typed
        ``SourceError`` instead. Used for bare-array endpoints like mangadot's
        ``GET /api/manga/{id}/chapters/list`` which return ``[{…}, …]`` rather
        than the ``{data:[…]}`` envelope every other JSON method expects.
        """
        result = json.loads(body)
        if not isinstance(result, list):
            raise SourceError(
                "source_unavailable",
                f"non-array JSON body (got {type(result).__name__})",
            )
        return result

    # ─────────────────────────── enumeration cache ───────────────────────────

    async def cached_enumerate(
        self, key: CacheKey, fetch_fn: Callable[[], Awaitable[Enumeration]]
    ) -> Enumeration:
        """Layer-2 chapter-feed enumeration through the injected cache (CACHE-01/03).

        A thin pass-through: with ``enum_cache=None`` (the default seam) this is a bare
        ``await fetch_fn()`` — byte-for-byte the pre-seam path, no caching. With a cache
        injected a HIT returns the cached :class:`Enumeration` WITHOUT re-running
        ``fetch_fn`` (and therefore without acquiring ``self._limiter`` — the limiter
        lives inside ``fetch_fn``, one level deeper than the cache check, so a HIT costs
        no upstream call and no token, CACHE-03).
        """
        if self._enum_cache is None:
            return await fetch_fn()
        return await self._enum_cache.cached_enumerate(key, fetch_fn)

    async def cached_resolve(
        self, key: CacheKey, fetch_fn: Callable[[], Awaitable[Any]]
    ) -> Any:
        """Layer-1 title/query → series-id resolution through the cache (D-01).

        Same HIT / miss / ``None``-default semantics as :meth:`cached_enumerate`; the
        limiter stays inside ``fetch_fn`` (CACHE-03).
        """
        if self._enum_cache is None:
            return await fetch_fn()
        return await self._enum_cache.cached_resolve(key, fetch_fn)

    async def resolve_external_links(
        self,
        series_id: str,
        parse_fn: Callable[[], Awaitable[ExternalLinks | None]],
    ) -> ExternalLinks | None:
        """Best-effort, resolve-once-per-``(sourceKey, seriesId)`` tracker links
        (D-01/D-03).

        The single framework owner of the best-effort contract so sources stay
        parse-only (SRC-01/02): ``parse_fn`` (the source's ``fetch_external_links``)
        runs inside an :func:`asyncio.timeout` bound at
        :data:`_EXTERNAL_LINKS_TIMEOUT_S`, and ALL exceptions — including
        ``TimeoutError`` — are swallowed to ``None`` so a slow/hung/failing link fetch
        never fails or stalls the search (chapter releases return unaffected, R6).

        Mirrors :meth:`cached_resolve`: keyed on ``(sourceKey, "extlinks:"+seriesId)``
        via :meth:`cached_resolve_key`, so a repeat search for the same series is a
        HIT with no re-parse/no HTTP/no token (R4). With ``enum_cache=None`` (the
        default seam) ``cached_resolve`` is the bare pass-through, so the wrapper still
        applies the timeout + swallow even with no cache wired.
        """

        async def _guarded() -> ExternalLinks | None:
            try:
                async with asyncio.timeout(_EXTERNAL_LINKS_TIMEOUT_S):
                    return await parse_fn()
            except Exception:  # noqa: BLE001 — best-effort: links are advisory (D-03)
                return None

        key = self.cached_resolve_key(f"extlinks:{series_id}", [])
        return cast("ExternalLinks | None", await self.cached_resolve(key, _guarded))

    def cache_replace(self, key: CacheKey, enum: Enumeration) -> None:
        """Overwrite the Layer-2 window after a completeness-driven deeper refetch
        (CACHE-04). A no-op when ``enum_cache`` is absent/disabled."""
        if self._enum_cache is None:
            return
        self._enum_cache.cache_replace(key, enum)

    def cached_enumerate_key(
        self, series_id: str, languages: list[str], *, extra: Any = None
    ) -> CacheKey:
        """Build the canonical Layer-2 cache key for THIS source (T-09-01).

        Delegates to :meth:`EnumerationCache.enum_key` so the source cannot
        accidentally key on ``type``/``chapter`` — only
        ``(source_key, series_id, sorted(languages)[, extra])``. ``extra`` carries
        a source-supplied discriminator (e.g. MangaDex's ``(stop_floor, offset)``
        window, CR-01); language-agnostic sources pass ``languages=[]`` (IN-02).
        """
        from .enum_cache import EnumerationCache  # noqa: PLC0415

        return EnumerationCache.enum_key(
            self._source_key, series_id, languages, extra=extra
        )

    def cached_resolve_key(
        self, normalized_query: str, languages: list[str], *, extra: Any = None
    ) -> CacheKey:
        """Build the canonical Layer-1 cache key for THIS source (D-01/T-09-01).

        ``extra`` carries a source-supplied discriminator (e.g. the interactive
        candidate count on MangaDex/Comix, WR-01) appended to the key tuple."""
        from .enum_cache import EnumerationCache  # noqa: PLC0415

        return EnumerationCache.resolve_key(
            self._source_key, normalized_query, languages, extra=extra
        )

    # ─────────────────────────── HTTP ───────────────────────────

    def _retrying(self) -> tenacity.AsyncRetrying:
        """A FRESH tenacity retryer per call, honoring the per-context attempt budget.

        260606-lyb Change 1: the retry POLICY is byte-for-byte the historic
        class-level decorator (exp backoff + jitter; retry transport errors / 5xx via
        :func:`_is_retryable`; reraise the final exception) — the ONLY change is
        ``stop_after_attempt(self._retry_attempts)`` reading the per-instance budget
        instead of the hardcoded ``4``. A decorator is import-time and cannot read
        ``self``, so each HTTP method builds a retryer here and drives its body closure
        through it. A new instance per call keeps tenacity's internal attempt state
        un-shared across concurrent requests.
        """
        return tenacity.AsyncRetrying(
            wait=tenacity.wait_exponential_jitter(initial=0.5, max=8),
            stop=tenacity.stop_after_attempt(self._retry_attempts),
            retry=tenacity.retry_if_exception(_is_retryable),
            reraise=True,
        )

    async def get_json(self, url: str, **params: Any) -> dict[str, Any]:
        """GET ``url`` with ``params`` → parsed JSON, rate-limited + retried.

        Gates the limiter at the call site (CLAUDE.md). For a ``cloudflare*`` source it
        injects clearance (D-40) and reconciles a challenge 403 with a single re-solve +
        retry (D-35); a permanent 4xx raises ``SourceError`` (no retry); transport
        errors / 5xx bubble to tenacity. The plaintext body is decrypted (D-39) before
        parse, and health is fed on the terminal outcome (D-36) — the parse runs INSIDE
        the failure-feeding ``try`` so a malformed-shape ``200`` (a non-object body →
        ``SourceError`` from :meth:`_parse_json_object`) also trips ``_feed_failure``.

        ``bucket`` (260625-rom; ``"default"`` | ``"download"``) selects the rate-limit
        bucket and is popped out of the query ``params`` BEFORE the closure so a retry
        re-reads the same value (see :meth:`_send`). It is taken from ``**params``
        rather than a typed keyword-only arg so a source that unpacks a query ``**dict``
        is unaffected (mypy parity); no source uses ``bucket`` as a query key.
        """
        bucket = _pop_bucket(params)

        async def _attempt() -> dict[str, Any]:
            try:
                body = await self._request_bytes(
                    url, params=params, limited=True, op="get_json", bucket=bucket
                )
                result = self._parse_json_object(body)
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return result

        return await self._retrying()(_attempt)

    async def get_json_array(self, url: str, **params: Any) -> list[Any]:
        """GET ``url`` with ``params`` → parsed top-level JSON ARRAY, like
        :meth:`get_json` but parsing a bare list body rather than an object.

        Some endpoints return a bare top-level JSON array (mangadot's
        ``GET /api/manga/{id}/chapters/list`` → ``[{…}, …]``) which
        :meth:`_parse_json_object` rejects. This method is byte-for-byte the
        ``get_json`` transport path — the SAME call-site rate limit
        (``_request_bytes(..., limited=True)``), clearance injection (D-40),
        challenge-403 single re-solve + retry (D-35), tenacity retry, decrypt
        seam (D-39; identity for plaintext sources), and health feed (D-36) —
        differing ONLY in the final parse (:meth:`_parse_json_array`, which
        raises ``SourceError`` on a non-array body). The parse runs INSIDE the
        failure-feeding ``try`` (byte-for-byte parity with :meth:`get_json`) so a
        non-array ``200`` body also trips ``_feed_failure``. Additive: the existing
        object-bodied call paths (comix/mangadex/mangaball) are untouched.

        ``bucket`` (260625-rom) is popped out of ``**params`` before the closure — see
        :meth:`get_json` and :func:`_pop_bucket` for why it is not a typed keyword arg.
        """
        bucket = _pop_bucket(params)

        async def _attempt() -> list[Any]:
            try:
                body = await self._request_bytes(
                    url, params=params, limited=True, op="get_json_array", bucket=bucket
                )
                result = self._parse_json_array(body)
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return result

        return await self._retrying()(_attempt)

    async def post_json(
        self,
        url: str,
        *,
        data: dict[str, Any],
        bucket: Literal["default", "download"] = "default",
    ) -> dict[str, Any]:
        """POST ``data`` as a form body → parsed JSON, rate-limited + retried.

        The form-POST twin of :meth:`get_json` for PHP/Laravel/Django backends whose
        API is entirely ``POST /api/v1/...`` with ``application/x-www-form-urlencoded``
        bodies (MangaBall, RECON §"Endpoint map"). httpx form-encodes ``data=dict``
        automatically. Routed through the SAME ONE shared transport, call-site limiter,
        tenacity retry, credential merge (the session-prep CSRF token + cookie ride the
        per-request headers, D-02/D-04), CSRF-403 refresh-once-and-retry (D-03), the
        permanent-4xx STOP, and ``_feed_success``/``_feed_failure`` health calls (D-36)
        as ``get_json`` — including the parse running INSIDE the failure-feeding
        ``try`` so a non-object ``200`` body also trips ``_feed_failure``. Sources add
        ZERO networking glue (SRC-02).
        """

        async def _attempt() -> dict[str, Any]:
            try:
                body = await self._request_bytes(
                    url,
                    params=None,
                    limited=True,
                    method="POST",
                    data=data,
                    op="post_json",
                    bucket=bucket,
                )
                result = self._parse_json_object(body)
            except SourceError as exc:
                # 260620-5yq: a ``waf_blocked`` is a recoverable soft signal the source
                # absorbs (sanitize-and-retry), so it records NO source-health failure —
                # every other code feeds health byte-for-byte as before. Always re-raise
                # so the source still sees the signal (tenacity does not retry a
                # SourceError, so it surfaces after exactly ONE transport call).
                if exc.code != "waf_blocked":
                    self._feed_failure()
                raise
            self._feed_success()
            return result

        return await self._retrying()(_attempt)

    async def post_json_body(
        self,
        url: str,
        *,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        bucket: Literal["default", "download"] = "default",
    ) -> dict[str, Any]:
        """POST a JSON request body → parsed JSON object, rate-limited + retried.

        The JSON-body twin of :meth:`post_json` (which form-encodes
        ``application/x-www-form-urlencoded``). Some modern JSON-REST backends require
        ``Content-Type: application/json`` request bodies AND query params on the same
        POST, and a per-call custom header — Kagane's Komga-derived ``/api/v2`` API is
        the first: ``POST /api/v2/search/series?page=&size=&sort=`` with a JSON body,
        and the download-path book-token POST needs an ``x-integrity-token`` header
        (live recon 2026-06-09). ``body`` is sent via httpx ``json=`` (httpx sets the
        ``application/json`` content type); ``params`` rides the query string;
        ``headers`` are merged ON TOP of the framework's credential headers (D-02/D-40)
        so a per-call header (e.g. ``x-integrity-token``) composes with the injected
        ``cf_clearance`` cookie + UA without the source touching the transport.

        Routed through the SAME ONE shared transport, call-site limiter, tenacity retry,
        clearance injection + challenge-403 single re-solve (D-35), the permanent-4xx
        STOP, the decrypt seam (D-39; identity for plaintext sources), and the
        ``_feed_success``/``_feed_failure`` health calls (D-36) as ``get_json`` —
        including the parse running INSIDE the failure-feeding ``try`` so a non-object
        ``200`` body also trips ``_feed_failure``. Sources add ZERO networking glue
        (SRC-02): clearance, rate-limit, retry, and health all stay in the framework.
        """

        async def _attempt() -> dict[str, Any]:
            try:
                raw = await self._request_bytes(
                    url,
                    params=params,
                    limited=True,
                    method="POST",
                    json_body=body,
                    extra_headers=headers,
                    op="post_json_body",
                    bucket=bucket,
                )
                result = self._parse_json_object(raw)
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return result

        return await self._retrying()(_attempt)

    async def get_json_plain(self, url: str, **params: Any) -> dict[str, Any]:
        """Identical to :meth:`get_json` but BYPASSES the decrypt seam (D-39).

        Some ``cloudflare+encrypted`` sources mix plaintext + encrypted endpoints —
        Comix's ``/api/v1/manga`` (search) and ``/api/v1/manga/{hid}/chapter-indexes``
        are plaintext while ``/api/v1/manga/{hid}/chapters`` and
        ``/api/v1/chapters/{id}`` are encrypted (live recon, Plan 04-04). The source
        chooses this method per-call when the endpoint is plaintext; everything else
        (clearance injection, rate limit, retry, 403 reconciliation, health feed —
        including the parse running INSIDE the failure-feeding ``try`` so a non-object
        ``200`` body also trips ``_feed_failure``) stays identical to ``get_json``.

        ``bucket`` (260625-rom) is popped out of ``**params`` before the closure — see
        :meth:`get_json` and :func:`_pop_bucket` for why it is not a typed keyword arg.
        """
        bucket = _pop_bucket(params)

        async def _attempt() -> dict[str, Any]:
            try:
                body = await self._request_bytes(
                    url,
                    params=params,
                    limited=True,
                    decrypt=False,
                    op="get_json_plain",
                    bucket=bucket,
                )
                result = self._parse_json_object(body)
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return result

        return await self._retrying()(_attempt)

    async def get_bytes(self, url: str, *, limited: bool = False) -> bytes:
        """GET ``url`` → decrypted response bytes, retried like ``get_json``.

        Image bytes are served by the at-home node host (``uploads.mangadex.org``),
        NOT ``api.mangadex.org``: they are not counted against the per-source API
        budget, so by default this does NOT acquire ``self._limiter`` (D-31 /
        Pitfall 3). The per-job ``asyncio.Semaphore`` (Plan 03) is the real ceiling
        for image fetch. Callers that issue API/page GETs which DO count against the
        per-source budget (e.g. WeebCentral's metadata detail GET, WR-03) pass
        ``limited=True`` so the call is gated by the same per-minute rate limiter as
        the source's other traffic. Raises ``SourceError`` on a permanent 4xx; lets
        transport errors / 5xx bubble to tenacity. Bytes are decrypted (D-39) but
        never recompressed (PKG-04).
        """

        async def _attempt() -> bytes:
            try:
                body = await self._request_bytes(
                    url, params=None, limited=limited, op="get_bytes"
                )
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return body

        return await self._retrying()(_attempt)

    async def get_bytes_plain(self, url: str) -> bytes:
        """Identical to :meth:`get_bytes` but BYPASSES the decrypt seam (D-39).

        Mirrors :meth:`get_json_plain` for the bytes path: some
        ``cloudflare+encrypted`` sources have plaintext CDN payloads even though
        their API responses are encrypted (Comix: ``/api/v1/chapters/{id}`` is
        encrypted but the resolved ``https://{cdn}.store/si/{token}/{NN}.webp``
        CDN serves plaintext WebP). Without this opt-out, routing a binary blob
        through the source's registered ``decrypt_scheme`` would corrupt the
        bytes. Everything else (clearance injection, retry, 403 reconciliation,
        health feed) stays identical to :meth:`get_bytes`.
        """

        async def _attempt() -> bytes:
            try:
                body = await self._request_bytes(
                    url, params=None, limited=False, decrypt=False, op="get_bytes_plain"
                )
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return body

        return await self._retrying()(_attempt)

    async def get_bytes_plain_with_headers(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        limited: bool = False,
        bucket: Literal["default", "image"] = "default",
    ) -> tuple[bytes, httpx.Headers]:
        """Source-agnostic header-surfacing twin of :meth:`get_bytes_plain`.

        For sources that run a per-source POST-fetch decode keyed by a RESPONSE
        header, the framework must surface the headers alongside the bytes — but the
        decode itself lives entirely in the source, so the framework stays agnostic of
        any header name. Returns ``(resp.content, resp.headers)``: the raw fetched bytes
        plus the (case-insensitive) ``httpx.Headers``.

        ``extra_headers`` are merged onto the request (same precedence as every other
        caller: credential headers win on a name clash, source keys compose). Comix uses
        it to send ``Origin``/``Referer: https://comix.to`` on its image fetch so the
        CDN serves the ORIGINAL unscrambled WebP rather than the datacenter-egress
        tile-scrambled variant (debug ``comix-scramble-seed-regression``).

        Everything else mirrors :meth:`get_bytes_plain` exactly — the same ``_retrying``
        wrapper, the same ``_feed_failure``/``_feed_success`` health feed, NOT
        rate-limited (``limited=False``), and the SAME ``"get_bytes_plain"`` op label so
        metrics rollups for image fetch do not fork. The framework decrypt seam stays
        opted out (D-39): ``self._decrypt`` is NEVER run on this path, identical to
        :meth:`get_bytes_plain`.

        ``limited=True`` (``mangafire-vrf-signer-missing``) gates the call on the
        source's per-minute limiter like ``get_json`` and labels it
        ``"get_bytes_limited"`` so image metrics do not absorb it — for API endpoints
        whose response body is an encrypted envelope the SOURCE decodes using a
        response header (MangaFire ``/api/v2``: ``x-enc: 1`` + ``x-build``).

        ``bucket="image"`` (261201-ej5) gates the call on the source's short-window
        image limiter (``image_rate_limit_per_second``) on its own — no ``limited=True``
        — so the op label stays ``"get_bytes_plain"`` and the API limiter is never
        touched. A source that declares no image rate is ungated, as before.
        """
        op = "get_bytes_limited" if limited else "get_bytes_plain"

        async def _attempt() -> tuple[bytes, httpx.Headers]:
            try:
                resp = await self._request_response(
                    url,
                    params=None,
                    limited=limited,
                    op=op,
                    extra_headers=extra_headers,
                    bucket=bucket,
                )
            except SourceError:
                self._feed_failure()
                raise
            self._feed_success()
            return resp.content, resp.headers

        return await self._retrying()(_attempt)

    async def acquire_image_slots(self, n: int) -> None:
        """Take ``n`` tokens from the source's image limiter (261201-ej5).

        For image fetches that do NOT ride ``_send`` (e.g. a batch fetched inside the
        solver WebView) but hit the same per-IP upstream throttle: the source debits
        one token per URL before sending. A no-op when the source declared no
        ``image_rate_limit_per_second``. The wait is recorded as ``acquire:image``.

        Tokens are taken ONE at a time: ``AsyncLimiter.acquire(amount)`` raises when
        ``amount > max_rate``, and its waiter heap is ordered by amount, so a
        multi-token waiter would starve behind concurrent single-image acquires.
        """
        limiter = self._image_limiter
        if limiter is None or n <= 0:
            return
        wait_start = time.perf_counter()
        for _ in range(n):
            await limiter.acquire()
        self._emit_limiter_wait(
            (time.perf_counter() - wait_start) * 1000.0, "acquire:image"
        )

    async def fetch_image_via_pool(
        self, fetch: Callable[[], Awaitable[bytes]]
    ) -> bytes:
        """Run ``fetch`` through the proxy pool (sticky + rotate + cooldown).

        The framework wrapper the engine puts around an opted-in source's
        ``fetch_image`` (260620-4im). When no pool is wired OR this source did not opt
        in (the ``image_fetch_via_proxy_pool`` Source attribute, wired here as
        ``self._image_via_proxy_pool``) — and ALWAYS on the search path, which is
        never given a pool — this is a transparent ``await fetch()``: ``_ACTIVE_PROXY``
        is never set, so transport routing stays byte-for-byte today (the regression
        contract).

        With a pool active it orchestrates, per call: pick the job's sticky proxy (or
        ``acquire`` a fresh one), set ``_ACTIVE_PROXY`` so every inner
        ``ctx.get_bytes``
        (incl. the source's per-page zone-retry) egresses through it, and run ``fetch``.
        On a fetch failure (``SourceError`` incl. upstream 403, or any
        ``httpx.HTTPError`` — proxy 407 / ConnectTimeout / connect error) the proxy is
        ``mark_failed``'d and a DIFFERENT proxy is acquired (excluding the ones already
        tried THIS page), up to ``image_proxy_max_attempts`` total; the first success
        becomes the new sticky. All attempts failing re-raises the LAST failure
        unchanged (the terminal image-fetch surface the engine already understands); no
        proxy available at all raises a clear terminal
        ``SourceError("source_unavailable", …)`` (T-4im-03). Logs the chosen proxy
        identity (host:port) only — NEVER creds (T-4im-01).
        """
        if self._proxy_pool is None or not self._image_via_proxy_pool:
            return await fetch()  # regression-safe passthrough (non-opted / search)

        tried: set[str] = set()
        last_exc: BaseException | None = None
        for _ in range(self._image_proxy_max_attempts):
            # Reuse the sticky proxy unless it was already tried-and-failed THIS page.
            sticky = self._sticky_proxy
            if sticky is not None and sticky.selection_key not in tried:
                proxy: PooledProxy | None = sticky
            else:
                proxy = self._proxy_pool.acquire(exclude=tried)
            if proxy is None:
                break  # every proxy excluded / on cooldown → terminal below
            tried.add(proxy.selection_key)
            # Set the in-flight proxy task-locally so concurrent page tasks sharing
            # this ctx route independently; ``reset`` in ``finally`` restores it.
            token = _ACTIVE_PROXY.set(proxy)
            try:
                result = await fetch()
            except (SourceError, httpx.HTTPError) as exc:
                last_exc = exc
                self._proxy_pool.mark_failed(proxy)
                if (
                    self._sticky_proxy is not None
                    and self._sticky_proxy.selection_key == proxy.selection_key
                ):
                    self._sticky_proxy = None  # drop a now-bad sticky
                _log.info(
                    "image proxy %s failed — rotating to a different proxy",
                    proxy.identity,
                )
                continue
            finally:
                _ACTIVE_PROXY.reset(token)
            self._sticky_proxy = proxy  # first success becomes the new sticky
            _log.debug("image proxy %s served the fetch", proxy.identity)
            return result

        if last_exc is not None:
            raise last_exc  # the terminal image-fetch surface the engine understands
        raise SourceError(
            "source_unavailable",
            "no image proxy available (all proxies on cooldown)",
        )

    async def _request_response(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        limited: bool,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        op: str = "request",
        bucket: _Bucket = "default",
    ) -> httpx.Response:
        """Single request → validated ``httpx.Response`` (clearance + 403 reconcile).

        Branches BEFORE the permanent-4xx gate (Pitfall 2). Two INDEPENDENT reconcile
        branches (D-03), each forcing exactly ONE refresh + ONE retry:

        * ``cloudflare*`` sources ONLY: a challenge 403 (``is_cf_challenge``) forces one
          re-solve + retry (D-35, T-04-07);
        * session-prep sources ONLY: a CSRF-marker 403 (``is_csrf_failure``) forces one
          token refresh + retry (D-03/D-05).

        Everything else — a non-challenge/non-CSRF 403, a second 403 after a reconcile,
        or any MangaDex 403 — hits the unchanged strict 401/403/404 STOP. The forced
        retry passes ``force_cf=cf_stale`` / ``force_csrf=csrf_stale`` so ONLY the stale
        seam(s) refresh (260624-ize) — a CSRF-only-stale 403 no longer drives a doomed
        CF solve. ``method``/``data`` thread a form-POST through
        the SAME machinery as GET; httpx form-encodes ``data=dict`` as
        ``application/x-www-form-urlencoded``. Returns the validated response (after the
        STOP gate + ``raise_for_status``); callers decide whether to decrypt the body.

        Phase 16 (PROXY-02/PROXY-06): for an opted-in source the request egress is
        PINNED to the source's residential proxy. The set/reset of ``_ACTIVE_PROXY``
        below makes ``_send_emitting`` pick ``transport_for(pin)`` for the initial
        ``_send`` AND the forced reconcile retries AND (Task 3) the D-08 rotation retry:
        ONE choke point covering ``get_json``/``get_json_array``/``post_json``. Guarded
        so the IMAGE path (which already set ``_ACTIVE_PROXY`` in
        ``fetch_image_via_pool`` for the download/image leg) WINS: the search-leg set
        only fires when no proxy is
        already active, so the image dimension is never double-wrapped (regression
        contract). A non-opted/unpinned source leaves ``_ACTIVE_PROXY`` unset and falls
        through to ``download_transport``/``transport`` exactly as today (PROXY-06
        precedence is structural: a pinned proxy simply wins the transport pick).
        An ``httpx.TransportError`` on the active pin rotates to a different pin and
        re-sends, bounded by ``image_proxy_max_attempts`` (261003-pin-rotate-transport-
        error); with no pin the error propagates unchanged.
        """
        pin_token: Token[PooledProxy | None] | None = self._set_search_pin()
        try:
            # 261003-pin-rotate-transport-error — the transport-failure analog of the
            # D-08 origin-block rotation (``_rotate_and_retry_origin_block``). Tenacity
            # wraps this whole method and ``_set_search_pin`` → ``get_or_acquire``
            # returns the SAME sticky pin on every attempt, so a dead proxy
            # (ConnectTimeout / 407 ProxyError) was re-hit forever. ``rotate`` →
            # ``mark_failed`` cools it down, so the NEXT request's ``_set_search_pin``
            # also rides the new pin. No per-rotation reset token is needed: the outer
            # ``finally`` resets ``pin_token``, discarding the intermediate sets.
            # 261201-39j: ``rotate(failed=old)`` is a compare-and-swap, so concurrent
            # failures on one pin rotate it ONCE — stragglers adopt the sibling's new
            # pin, and their CF challenges on that shared pin coalesce into the
            # AndroidSolver's single-flight ``_coalesce`` solve.
            tried: set[str] = set()
            while True:
                try:
                    resp = await self._reconcile_request(
                        url,
                        params=params,
                        limited=limited,
                        method=method,
                        data=data,
                        json_body=json_body,
                        extra_headers=extra_headers,
                        op=op,
                        bucket=bucket,
                        pinned=pin_token is not None,
                    )
                    _SERVED_PIN.set(
                        _ACTIVE_PROXY.get() if pin_token is not None else None
                    )
                    return resp
                except (httpx.TransportError, _PinSolveFailed) as exc:
                    # 261201-39j: a failed CF solve on the pin rotates it too, sharing
                    # the transport-error ``tried`` budget and the CAS ``rotate``.
                    old = _ACTIVE_PROXY.get()
                    if pin_token is None or old is None:
                        raise  # no pin → unchanged; tenacity sees the raw error
                    tried.add(old.selection_key)
                    new_pin = None
                    if len(tried) < self._image_proxy_max_attempts:
                        assert self._source_pins is not None  # pin token implies pins
                        new_pin = self._source_pins.rotate(
                            self._source_key, failed=old, exclude=tried
                        )
                    if new_pin is None:  # budget spent or pool exhausted
                        if isinstance(exc, _PinSolveFailed):
                            # Non-retryable, so tenacity cannot multiply the budget.
                            raise SourceError(
                                "source_unavailable",
                                "Cloudflare clearance could not be minted on the "
                                "pinned proxy (rotation budget spent)",
                            ) from exc
                        raise  # surface the last transport error unchanged
                    _log.info(
                        "search proxy %s failed (%s) — pin rotated, now on %s",
                        old.identity,  # host:port only — NEVER creds (T-39j-01)
                        "solve failed"
                        if isinstance(exc, _PinSolveFailed)
                        else type(exc).__name__,
                        new_pin.identity,
                    )
                    _ACTIVE_PROXY.set(new_pin)
        finally:
            if pin_token is not None:
                _ACTIVE_PROXY.reset(pin_token)

    def _set_search_pin(self) -> Token[PooledProxy | None] | None:
        """Set ``_ACTIVE_PROXY`` to this source's pin for an opted-in search request.

        Phase 16 (PROXY-02/PROXY-06). Returns the contextvar reset token when it set the
        pin (the caller resets it in a ``finally``), or ``None`` when it set nothing
        (the caller then skips the reset). Sets NOTHING (returns ``None``) when:

        * this source did not opt in (``_solve_search_via_proxy_pool`` False) or there
          is no pinned-proxy singleton (``_source_pins`` None) — non-opted regression
          path; or
        * a proxy is ALREADY active (``_ACTIVE_PROXY`` set): the image/download leg's
          ``fetch_image_via_pool`` already pinned it, and that set MUST win (the search
          leg never double-wraps the image path); or
        * the pool is exhausted / disabled (``get_or_acquire`` returns ``None``) — the
          request then egresses unpinned (the D-08 terminal is surfaced by the 403 gate,
          not here).

        ``_source_pins`` and ``_proxy_pool`` share the SAME underlying pool (both come
        from the lifespan's one ``image_proxy_pool``), so the ``assert self._proxy_pool
        is not None`` in ``_send_emitting`` holds whenever a pin is active here.
        """
        if not self._solve_search_via_proxy_pool or self._source_pins is None:
            return None
        if _ACTIVE_PROXY.get() is not None:
            return None  # image/download leg already pinned — that set wins
        pin = self._source_pins.get_or_acquire(self._source_key)
        if pin is None:
            return None  # pool exhausted/disabled — egress unpinned
        return _ACTIVE_PROXY.set(pin)

    @staticmethod
    def served_pin() -> PooledProxy | None:
        """The search pin that served this task's last successful request, or None.

        261201-39j: read by the job engine right after a page fetch (same task) so a
        placeholder page can be traced to the proxy IP that served it.
        """
        return _SERVED_PIN.get()

    def rotate_pin_off_placeholder(
        self, served: PooledProxy | None, *, cooldown_seconds: float
    ) -> None:
        """Rotate the source pin off ``served``, a proxy that served placeholder bytes.

        261201-39j: mangadot serves its "Read at …" placeholder keyed on the proxy IP
        too, so the job engine calls this when a job fails the placeholder guard
        (PR #384). ``served`` (from :meth:`served_pin`) is cooled for
        ``cooldown_seconds`` and the pin moves off it via the CAS ``rotate``, so N
        concurrent failing jobs rotate once and the NEXT job egresses elsewhere. The
        held clearance for the old IP is not reused on the new pin (AndroidSolver
        ``_pin_matches``). No-op for a source not routed through the pin, or when the
        page went out unpinned (the image-pool path never sets a search pin).
        """
        if (
            served is None
            or not self._solve_search_via_proxy_pool
            or self._source_pins is None
        ):
            return
        new_pin = self._source_pins.rotate(
            self._source_key,
            failed=served,
            exclude={served.selection_key},
            cooldown_seconds=cooldown_seconds,
        )
        _log.warning(
            "proxy %s served placeholder pages (source=%s) — pin now on %s",
            served.identity,  # host:port only — NEVER creds (T-39j-01)
            self._source_key,
            new_pin.identity if new_pin is not None else "none (pool exhausted)",
        )

    async def _reconcile_request(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        limited: bool,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        op: str = "request",
        bucket: _Bucket = "default",
        pinned: bool = False,
    ) -> httpx.Response:
        """The send + CF/CSRF reconcile + permanent-4xx STOP body of a single request.

        Split out of :meth:`_request_response` so the opted-in search pin (set/reset by
        the caller around this whole body) covers the initial send, the forced reconcile
        retries, AND the Task-3 D-08 rotation retry from ONE choke point. Behaviour is
        byte-for-byte the pre-split path for every non-opted caller. ``pinned``
        (261201-39j) is True only while this request's search pin is active: a solve
        failure then raises ``_PinSolveFailed`` so the caller rotates the pin.
        """
        resp = await self._send(
            url,
            params=params,
            limited=limited,
            force_cf=False,
            force_csrf=False,
            method=method,
            data=data,
            json_body=json_body,
            extra_headers=extra_headers,
            op=op,
            bucket=bucket,
            pinned=pinned,
        )
        # Issue #172: do NOT pre-gate on ``status_code == 403``. ``is_cf_challenge``
        # recognizes Cloudflare 503 interstitials as challenges too, and it carries
        # its own status awareness (early-returns False for any status ∉ {403, 503}
        # and only inspects the body after the status+server checks, so it is cheap
        # and safe on the 2xx happy path). A hard-coded 403 gate let a 503 CF
        # challenge skip this forced-re-solve branch and burn tenacity retries
        # against the same stale cookie/UA without recovering.
        cf_stale = self._is_cloudflare and is_cf_challenge(resp)
        # WR-03: gate the CSRF branch on THIS source actually being a csrf-bootstrap
        # source — not merely on a shared provider being present. In app.py the one
        # shared CsrfBootstrap is threaded into EVERY source's context (incl.
        # MangaDex/Comix), so ``self._session_prep is not None`` is true for all of
        # them; gating on it alone would fire a forced refresh + retry on a
        # non-CSRF source's 403 that happens to contain the marker bytes, breaking
        # the "MangaDex/Comix byte-for-byte unchanged" invariant. ``prepare`` returns
        # ``None`` for an unconfigured key, so an active-credentials check couples the
        # branch to real csrf sources, mirroring how ``_is_cloudflare`` couples the
        # antibot level with solver presence. Evaluated ONLY inside the 403+marker
        # path so the non-CSRF happy path issues no extra prepare() call.
        csrf_stale = (
            self._session_prep is not None
            and resp.status_code == 403
            and is_csrf_failure(resp)
            and await self._session_prep_active()
        )
        if cf_stale or csrf_stale:
            # D-35 / D-03: stale credential → ONE forced refresh + single retry.
            resp = await self._send(
                url,
                params=params,
                limited=limited,
                force_cf=cf_stale,
                force_csrf=csrf_stale,
                method=method,
                data=data,
                json_body=json_body,
                extra_headers=extra_headers,
                op=op,
                bucket=bucket,
                pinned=pinned,
            )
            # debug comix-recent-403 follow-up: distinguish "the re-solve could not
            # clear Cloudflare" from a plain post-refresh 403. When a CF challenge
            # SURVIVES the forced re-solve, the solver failed to earn a fresh
            # cf_clearance — almost always because headless Chromium is now
            # fingerprint-blocked by the host's Cloudflare. Emit a distinct WARN so
            # this is diagnosable from logs immediately, without waiting for the
            # source cooldown / the generic "upstream 403" warning to surface.
            if cf_stale and is_cf_challenge(resp):
                _log.warning(
                    "Cloudflare challenge SURVIVED a forced re-solve "
                    "(source=%s op=%s status=%d) — the solver could not earn a "
                    "fresh cf_clearance; headless Chromium may be blocked "
                    "(check GATEWAY_CLOUDFLARE_HEADLESS=false). "
                    "Source enters cooldown.",
                    self._source_key,
                    op,
                    resp.status_code,
                )
                if pinned:
                    # 261201-39j: a fresh solve on this pinned IP still could not
                    # clear it → rotate the pin rather than fail on the same IP.
                    raise _PinSolveFailed
        if resp.status_code in _PERMANENT_STATUSES:
            # D-03 (260620-5yq): a WAF "malicious payload" 403 is a recoverable
            # false positive the SOURCE owns (strip the trigger token + retry), so
            # mint a DISTINCT ``waf_blocked`` code BEFORE the generic terminal raise.
            # This runs AFTER the CF/CSRF reconcile branches above (both False for the
            # WAF body), so their behaviour is untouched; every other 403/401/404 still
            # raises the unchanged ``source_unavailable`` (mangaball-scoped — it is the
            # only source returning the ``Malicious payload`` body).
            if is_waf_block(resp):
                raise SourceError(
                    "waf_blocked",
                    "upstream WAF block (sanitizable query)",
                    status=resp.status_code,
                )
            # Phase 16 (PROXY-05/PROXY-07, D-08): an ORIGIN reputation-block 403 on an
            # opted-in source's PINNED IP → rotate to a fresh IP, re-solve on it, retry.
            # The per-source ``is_origin_block`` predicate (threaded onto
            # ``_is_origin_block_fn`` by Task 1) is consulted ONLY here in the 403 path,
            # so the happy path is untouched. Gated to OPTED-IN sources with a pin, and
            # SUBTRACTS the CF/CSRF/WAF cases (cf_stale/csrf_stale already reconciled
            # IN PLACE above on the same pin — D-35 unchanged; WAF raised just above) so
            # only a SURVIVING non-CF, non-CSRF, non-WAF origin-403 rotates. A non-opted
            # ctx (``_is_origin_block_fn is None``) skips this entirely and falls to the
            # unchanged ``source_unavailable`` raise below.
            origin_block = (
                self._solve_search_via_proxy_pool
                and self._source_pins is not None
                and self._is_origin_block_fn is not None
                and not cf_stale
                and not csrf_stale
                and not is_waf_block(resp)
                and self._is_origin_block_fn(resp)
            )
            if origin_block:
                return await self._rotate_and_retry_origin_block(
                    url,
                    params=params,
                    limited=limited,
                    method=method,
                    data=data,
                    json_body=json_body,
                    extra_headers=extra_headers,
                    op=op,
                    bucket=bucket,
                    status=resp.status_code,
                    pinned=pinned,
                )
            raise SourceError(
                "source_unavailable",
                f"upstream {resp.status_code}",
                status=resp.status_code,
            )
        resp.raise_for_status()  # 5xx → HTTPStatusError → retried by _is_retryable
        return resp

    async def _rotate_and_retry_origin_block(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        limited: bool,
        method: str,
        data: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        extra_headers: dict[str, str] | None,
        op: str,
        bucket: _Bucket,
        status: int,
        pinned: bool = False,
    ) -> httpx.Response:
        """D-08 origin-403 recovery: rotate the pin + re-solve on the new IP + retry.

        Phase 16 (PROXY-05/PROXY-07, D-05/D-06/D-08). The debug evidence is decisive: a
        FRESH clearance still origin-403'd 9s later on the SAME IP (debug
        mangadot-turnstile-cf), so re-solving in place is provably useless — the IP is
        reputation-blocked at the origin. Rotate FIRST, then ``force_cf=True`` (the next
        ``_send`` re-mints clearance via the solver's ``force_resolve``, which pops
        ``_held[source_key]`` and re-solves THROUGH the now-rotated pin — D-05 couples
        rotation + re-clear), then retry the request through the new pin's transport.

        Budget is ``image_proxy_max_attempts`` (D-06, default 3); exhaustion (``rotate``
        returns ``None`` — every proxy on cooldown/excluded) raises the terminal
        ``source_unavailable`` (T-4im-03 pattern). Rotation runs only with a pin active
        (the caller gated ``_source_pins is not None``); ``_set_search_pin`` already set
        ``_ACTIVE_PROXY``, so each rotation re-``set``s it to the new pin and the inner
        ``_send_emitting`` picks ``transport_for(new_pin)``. The CF branch was already
        tried IN PLACE upstream (cheap re-solve); only a surviving non-CF origin-403
        reaches here, so the order composes (cheap CF re-solve first, expensive rotate
        only if it survives).

        PR #390 review (261201-39j): a FAILED forced solve on a replacement pin spends
        one iteration of THIS loop and rotates again — it never reaches the caller's
        rotation loop, so the two budgets cannot multiply. ``pinned`` is the caller's
        search-pin state: on success the replacement stays the task's active proxy so
        the caller records the proxy that actually served the response.
        """
        assert self._source_pins is not None  # caller gated this
        tried: set[str] = set()
        # 261201-39j: the pin this request last tried, passed as ``failed=`` so
        # concurrent origin-403s on one pin rotate it once (stragglers adopt).
        last = _ACTIVE_PROXY.get()
        if last is not None:
            tried.add(last.selection_key)
        for _ in range(self._image_proxy_max_attempts):
            new_pin = self._source_pins.rotate(
                self._source_key, failed=last, exclude=tried
            )
            if new_pin is None:
                # Pool exhausted — never re-use a known-bad IP (T-4im-03 terminal).
                raise SourceError(
                    "source_unavailable",
                    "no proxy available for opted-in source (all proxies on cooldown)",
                    status=status,
                )
            tried.add(new_pin.selection_key)
            last = new_pin
            token = _ACTIVE_PROXY.set(new_pin)
            try:
                # force_cf=True: re-mint clearance on the NEW pin (D-05) + retry through
                # the new pin's transport (the contextvar set above routes it).
                resp = await self._send(
                    url,
                    params=params,
                    limited=limited,
                    force_cf=True,
                    force_csrf=False,
                    method=method,
                    data=data,
                    json_body=json_body,
                    extra_headers=extra_headers,
                    op=op,
                    bucket=bucket,
                    pinned=True,  # the solve below runs through ``new_pin``
                )
            except _PinSolveFailed:
                # PR #390 review (261201-39j): the replacement IP could not be cleared
                # — previously the raw solver error escaped here. Rotate again inside
                # this loop's own budget (the next ``rotate(failed=last)`` cools it).
                _log.info(
                    "solve failed on %s (source=%s op=%s) — rotating pin again",
                    new_pin.identity,  # host:port only — NEVER creds (T-16-03)
                    self._source_key,
                    op,
                )
                continue
            finally:
                _ACTIVE_PROXY.reset(token)
            # The survivor is already the singleton's ``current(source_key)`` (rotate
            # set it), so the NEXT request's ``_set_search_pin`` rides the working IP —
            # no dangling contextvar set needed (the response below is already fetched).
            if resp.status_code not in _PERMANENT_STATUSES:
                resp.raise_for_status()  # 5xx → retried by tenacity
                if pinned:
                    # PR #390 review (261201-39j): ``new_pin`` served this response, so
                    # the caller must record IT as the served pin (not the blocked pin
                    # the ``finally`` above restored). The caller's ``finally`` resets
                    # its own token, discarding this set.
                    _ACTIVE_PROXY.set(new_pin)
                return resp
            # Still blocked → if it is ANOTHER origin block, keep rotating; otherwise
            # the new IP hit a different terminal 4xx (e.g. a 404) — stop rotating.
            if self._is_origin_block_fn is None or not self._is_origin_block_fn(resp):
                raise SourceError(
                    "source_unavailable",
                    f"upstream {resp.status_code}",
                    status=resp.status_code,
                )
            _log.info(
                "origin block on %s (source=%s op=%s) — rotated pin, retrying",
                new_pin.identity,  # host:port only — NEVER creds (T-16-03)
                self._source_key,
                op,
            )
        # Budget spent, still origin-blocked on every rotated IP.
        raise SourceError(
            "source_unavailable",
            "no proxy available for opted-in source (all proxies on cooldown)",
            status=status,
        )

    async def _request_bytes(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        limited: bool,
        decrypt: bool = True,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        op: str = "request",
        bucket: _Bucket = "default",
    ) -> bytes:
        """Single request → optionally-decrypted body (delegates to
        :meth:`_request_response`).

        The validated-response machinery (clearance injection, the two independent
        403-reconcile branches, the permanent-4xx STOP, ``raise_for_status``) now lives
        in :meth:`_request_response`; this method adds ONLY the decrypt-or-not branch.
        Returns DECRYPTED bytes (D-39) when ``decrypt`` is True (the default);
        ``*_plain`` opts out for plaintext endpoints. Byte-for-byte equivalent to the
        pre-refactor path for every caller.
        """
        resp = await self._request_response(
            url,
            params=params,
            limited=limited,
            method=method,
            data=data,
            json_body=json_body,
            extra_headers=extra_headers,
            op=op,
            bucket=bucket,
        )
        if not decrypt:
            return resp.content
        return await self._decrypt(resp.content)

    async def _send(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        limited: bool,
        force_cf: bool,
        force_csrf: bool,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        op: str = "request",
        bucket: _Bucket = "default",
        pinned: bool = False,
    ) -> httpx.Response:
        """Inject credentials (D-02/D-40) and issue ONE request (rate-gated, see below).

        Gating: a ``bucket="image"`` call gates on the source's image limiter (ungated
        when the source declares none, 261201-ej5) regardless of ``limited``; any other
        call is gated iff ``limited`` — on the download limiter for
        ``bucket="download"`` when provisioned, else the primary limiter.

        ``method`` defaults to ``"GET"`` (the unchanged search/image path). For
        ``method="POST"`` the ``data=dict`` form body is attached and httpx
        form-encodes it as ``application/x-www-form-urlencoded`` (A2).

        Metrics seam (OBS-01/02/05, RESEARCH Pattern 2): this is the ONE http choke
        point, so the awaited transport call is wrapped in ``perf_counter`` and an
        additive ``emit_http`` (+ ``emit_limiter_wait`` for the limiter acquire).
        The emit is STRICTLY additive — it never changes control flow, exception
        propagation, or timing of the request: a ``None`` collector short-circuits
        to a no-op, and ``_emit_http`` swallows any collector-side error so a
        metric failure can never break search/download (T-08-15).
        """
        kwargs = await self._clearance_kwargs(
            force_cf=force_cf, force_csrf=force_csrf, pinned=pinned
        )
        # Pass ``params`` to httpx ONLY when NON-EMPTY. httpx treats ``params=`` as
        # the COMPLETE query and REPLACES any query already present on ``url`` — so
        # an EMPTY dict (``get_json``/``get_json_plain(url)`` forward ``**params``
        # == ``{}``) would STRIP the URL's own query string. This is a latent
        # footgun that bit comix search (debug ``comix-search-api-403``): the source
        # replays a fully-formed, JS-pre-signed URL carrying the ``_=`` request
        # token in its query, and ``params={}`` wiped the entire query (token and
        # all) → ``{"message":"Missing token."}`` 403. Existing callers build their
        # query via a real (non-empty) ``params`` dict on a query-LESS ``url``, so
        # skipping the empty-dict case is byte-for-byte unchanged for them while
        # letting a caller GET a pre-signed URL verbatim.
        if params:
            kwargs["params"] = params
        if data is not None:
            kwargs["data"] = data
        if json_body is not None:
            # httpx serializes ``json=`` to a body + sets ``Content-Type:
            # application/json`` (the JSON-body POST path, post_json_body).
            kwargs["json"] = json_body
        if extra_headers:
            # Merge per-call headers ON TOP of the credential headers (D-02/D-40) so a
            # source-supplied header (e.g. ``x-integrity-token``) composes with the
            # injected ``cf_clearance`` cookie + UA. The clearance headers win on a
            # name clash (they are the credential of record); ``extra_headers`` here
            # carry only source-specific, non-credential keys.
            merged = dict(extra_headers)
            merged.update(kwargs.get("headers") or {})
            kwargs["headers"] = merged
        # ``attempt`` rides ``force_cf`` (the D-35 CF reconcile attempt): a forced
        # re-solve is the attempt-2 retry. A CSRF refresh (``force_csrf``) is NOT a
        # solver attempt, so it must not bump ``attempt`` (260624-ize). tenacity's own
        # retries each re-enter ``_send`` and emit their own http event, so per-attempt
        # counts come for free.
        attempt = 2 if force_cf else 1
        # 261201-ej5: the image bucket is checked FIRST and never falls back — an
        # undeclared source's ``bucket="image"`` call stays ungated (today's
        # behaviour), so image traffic can never drain the search/API bucket.
        # 260625-rom / SRC-03: otherwise a ``bucket="download"`` call uses the separate
        # download limiter ONLY when the source opted in (provisioned it); else it
        # FALLS BACK to the primary limiter — so a download-tagged call on a non-opted
        # source is byte-for-byte unchanged. Every ``default`` call, and every call on
        # a single-bucket source, gates the primary ``self._limiter``.
        selected: AsyncLimiter | None
        if bucket == "image":
            selected = self._image_limiter
        elif not limited:
            selected = None
        elif bucket == "download" and self._download_limiter is not None:
            selected = self._download_limiter
        else:
            selected = self._limiter
        if selected is not None:
            wait_start = time.perf_counter()
            async with selected:  # gate at CALL SITE (aiolimiter caveat)
                wait_ms = (time.perf_counter() - wait_start) * 1000.0
                # 261201-ej5: job-path events carry no source attribution, so a
                # separate op is the only way to tell the image throttle apart in
                # the rollups; every other bucket keeps ``acquire``.
                self._emit_limiter_wait(
                    wait_ms, "acquire:image" if bucket == "image" else "acquire"
                )
                return await self._send_emitting(
                    method, url, op=op, attempt=attempt, **kwargs
                )
        return await self._send_emitting(method, url, op=op, attempt=attempt, **kwargs)

    async def _send_emitting(
        self,
        method: str,
        url: str,
        *,
        op: str,
        attempt: int,
        **kwargs: Any,
    ) -> httpx.Response:
        """Issue the ONE transport request, emitting an additive ``http`` event.

        Behaviour-neutral: on success returns the response unchanged after emitting
        an outcome CLASSIFIED by status; on exception emits ``outcome="error"`` then
        re-raises the ORIGINAL exception untouched. A ``None`` collector makes both
        emits no-ops.

        Outcome classification mirrors the request-middleware WR-04 split (and the
        contract ``client_error`` value): ``>=500 -> "error"``,
        ``>=400 -> "client_error"``, else ``"ok"``. This success path is reached
        BEFORE the caller's ``raise_for_status()`` (``_request_response`` raises
        only AFTER ``_send`` returns), so a 4xx/5xx transport response DOES land here
        and was previously mis-emitted as ``"ok"`` — a 401/404/500 from the upstream
        is now visible in the failures ring / error_rate per-call, not just at the
        request rollup. (Even where tenacity/raise_for_status would later convert a
        5xx to the except branch, this classification is correct + harmless.)
        """
        start = time.perf_counter()
        # Transport pick (three-way). 260620-4im / Phase 16: while a proxied
        # ``fetch_image`` OR an opted-in source's pinned search request is in flight
        # (the task-local ``_ACTIVE_PROXY`` is set), every inner ``ctx.get_bytes`` /
        # ``get_json``, incl. the source's per-page zone-retries, egresses the SAME
        # proxy (proxy OUTER, source-logic INNER). The read is task-local so concurrent
        # page fetches never cross-route. Otherwise route to the download pool on the
        # download path, else the search pool (debug pool-starves-search-cooldown). All
        # share ONE identity (clearance rides per-request headers), so this only picks
        # which connection pool/egress.
        active_proxy = _ACTIVE_PROXY.get()
        if active_proxy is not None:
            # The pool that owns the active pin builds its per-proxy transport. On the
            # image/download leg that is ``self._proxy_pool``; on the opted-in SEARCH
            # leg the ctx is NOT given a ``proxy_pool``, so fall back to the pool in the
            # pinned-proxy singleton (Phase 16). Both are the SAME lifespan pool (D-03),
            # so whichever is present caches one transport per proxy.
            pool = self._proxy_pool or (
                self._source_pins.pool if self._source_pins is not None else None
            )
            assert pool is not None  # set iff a proxy is active (one of the two pools)
            transport = pool.transport_for(active_proxy)
        elif self._use_download_transport:
            transport = self._session.download_transport
        else:
            transport = self._session.transport
        try:
            resp = await transport.request(method, url, **kwargs)
        except Exception as exc:
            duration_ms = (time.perf_counter() - start) * 1000.0
            self._emit_http(
                op=op,
                method=method,
                url=url,
                status=None,
                outcome="error",
                duration_ms=duration_ms,
                attempt=attempt,
                error=repr(exc),
            )
            raise
        duration_ms = (time.perf_counter() - start) * 1000.0
        # Classify by status (mirrors middleware WR-04 + contract client_error).
        if resp.status_code >= 500:
            outcome = "error"
        elif resp.status_code >= 400:
            outcome = "client_error"
        else:
            outcome = "ok"
        self._emit_http(
            op=op,
            method=method,
            url=url,
            status=resp.status_code,
            outcome=outcome,
            duration_ms=duration_ms,
            attempt=attempt,
            error=None,
        )
        return resp

    @staticmethod
    def _emit_http(
        *,
        op: str,
        method: str,
        url: str,
        status: int | None,
        outcome: str,
        duration_ms: float,
        attempt: int,
        error: str | None,
    ) -> None:
        """No-op-safe, failure-isolated ``emit_http`` (T-08-14/T-08-15)."""
        collector = get_collector()
        if collector is None:
            return
        try:
            collector.emit_http(
                op=op,
                method=method,
                url=url,
                status=status,
                outcome=outcome,
                duration_ms=duration_ms,
                attempt=attempt,
                error=error,
            )
        except Exception:  # noqa: BLE001 — a metric failure must never break a request
            pass

    @staticmethod
    def _emit_limiter_wait(wait_ms: float, op: str = "acquire") -> None:
        """Emit ``limiter-wait`` only when the acquire actually blocked (Open Q2)."""
        if wait_ms < _LIMITER_WAIT_EMIT_THRESHOLD_MS:
            return
        collector = get_collector()
        if collector is None:
            return
        try:
            collector.emit_limiter_wait(duration_ms=wait_ms, op=op)
        except Exception:  # noqa: BLE001 — a metric failure must never break a request
            pass

    def _feed_failure(self) -> None:
        if self._source_health is not None:
            self._source_health.record_failure()

    def _feed_success(self) -> None:
        if self._source_health is not None:
            self._source_health.record_success()
