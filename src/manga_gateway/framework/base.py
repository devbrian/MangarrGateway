"""Declarative ``Source`` base class (SRC-01/SRC-02, D-13).

Hybrid: a source declares static metadata as class attributes and overrides a few
small async hooks (``search`` / ``recent``). The framework owns ALL cross-cutting
infrastructure (networking, rate-limit, pagination, retry/backoff, session, solver)
via the injected :class:`~manga_gateway.framework.context.SourceContext` — so a
future source is ~30 lines with no networking glue (built for 50+ sources).

``source_cap()`` is the classmethod the registry calls (registry.caps()) to build
the per-source ``SourceCap`` advertised by ``GET /caps`` (CAPS-02).
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from ..models.caps import AntibotLevel, SourceCap

if TYPE_CHECKING:
    from decimal import Decimal

    import httpx

    from ..models.search import ExternalLinks, Release, SearchRequest
    from .context import SourceContext
    from .health import SourceHealth


class Source(ABC):
    """Abstract base every source subclasses (SRC-01).

    Declarative metadata (D-13) — overridden as class attributes per source:
    """

    key: str
    name: str
    base_url: str
    id_types: list[str]
    languages: list[str]
    rate_limit_per_minute: int
    antibot: AntibotLevel = "none"
    # D-39: the encrypted-response decrypt scheme dispatched via framework/decrypt.py.
    # None = non-encrypted; a concrete source registers + names a scheme at module
    # load time (e.g. ``@register_scheme("<name>") + decrypt_scheme = "<name>"``).
    decrypt_scheme: str | None = None
    # Optional Cloudflare-clearance URL the framework solver navigates to so the
    # site issues a ``cf_clearance`` cookie bound to the bypassed session. Set on
    # any ``antibot="cloudflare*"`` source; ignored otherwise. The application
    # wiring (app.py lifespan) reads this off the first cloudflare-gated source
    # and passes it to ``CloudflareSolver`` so the framework solver itself need
    # not know any source-specific URL by name.
    cloudflare_challenge_url: str | None = None
    # Phase 10 (SRC-01/SRC-02): the per-source anti-bot ENGINE selector. The
    # framework's ``SolverRouter`` dispatches ``get_clearance`` to the backend named
    # here — ``"patchright"`` (the default) keeps the desktop ``CloudflareSolver``
    # (comix, byte-for-byte unchanged); ``"android"`` routes to the ``AndroidSolver``
    # (the redroid-WebView sidecar) for the strict Cloudflare Turnstile that desktop
    # automation cannot clear from Linux (mangadot/kagane — resolved debug
    # ``mangadot-cf-linux-fingerprint``). The app wiring (Plan 10-04) builds the
    # ``{source_key: solver_engine}`` map from this attr — the ONLY per-source code a
    # new android source needs (a one-line override), no framework edit.
    solver_engine: str = "patchright"
    # On-demand (challenge-triggered) clearance. ``False`` (default) = the historic
    # EAGER path: a ``cloudflare*`` source mints/serves cf_clearance on EVERY request
    # (comix/kagane/mangadot — byte-for-byte unchanged). ``True`` = a source whose
    # Cloudflare managed challenge is INTERMITTENT (it flips on/off site-side): the
    # framework attaches CACHED clearance if the solver already holds one but does NOT
    # block on a fresh solve up front — it lets the request go out and only solves when
    # the response is an actual challenge (``is_cf_challenge`` → the existing D-35
    # force-resolve reconcile). This makes a source self-heal whether or not the
    # challenge is currently active, so the antibot config never has to be flipped back
    # and forth (debug ``pooltimeout-recurrence`` → mangaball dropped its 2026-06-15
    # challenge; eager clearance then routed every request through the android-solver
    # for a clearance it could never mint, hanging every download). Keep ``antibot``,
    # ``solver_engine``, and any ``session_prep`` as-is — this only defers the SOLVE.
    cloudflare_challenge_optional: bool = False
    # Bug 5 perf (warm-ordering): an ``android`` source that runs ALL of its logic as
    # in-page evals inside the shared redroid WebView and therefore HOLDS the warm,
    # cleared page across a whole search/download sequence (comix — it navigates to
    # comix.to once and stays there for every ``eval_in_webview`` call). ``False``
    # (default) = a clearance-only android source (mangadot/kagane) that mints a
    # ``cf_clearance`` and lets the httpx leg fetch — it does NOT keep the WebView
    # parked on its page. The app wiring passes the page-HOLDING android keys to
    # ``AndroidSolver`` as ``warm_last_keys``. Bug 5 follow-on #3 (Option A2): these
    # keys are EXCLUDED from the eager ``cf_clearance`` ``/solve`` (which would
    # ``pm clear`` + cold-launch and poison the warm page they depend on) and instead
    # EVAL-PRIMED LAST in ``warm()`` — a no-op warm-navigate eval that leaves the single
    # redroid parked on the holder's CLEARED + hydrated page, with the lighter
    # clearance-only sources already solved first, so the first post-boot search is
    # fast.
    holds_webview_page: bool = False
    # D-01: the httpx session-prep style the framework resolves into a SessionPrep
    # provider (framework/session_prep.py). ``None`` = no bootstrap (MangaDex/Comix
    # byte-for-byte unchanged); ``"csrf-bootstrap"`` = GET an HTML page, harvest the
    # meta csrf-token + PHPSESSID, and inject X-CSRF-Token + a Cookie on every
    # /api/v1 POST (MangaBall). The app wiring (app.py lifespan) maps this name onto
    # a CsrfBootstrap instance, mirroring how cloudflare_challenge_url feeds the solver.
    session_prep: str | None = None
    supports_search: bool = True
    supports_recent: bool = True
    # Engine recovery opt-in: treat a mid-fetch image-host 403 as a stale-baseUrl
    # signal and re-resolve the manifest (Pitfall 4, ``engine._fetch_all_pages``).
    # ``True`` (default) = the historic MangaDex at-home rotation behavior: a 403
    # re-navigates the source for a genuinely FRESH baseUrl that clears the block.
    # A source whose 403 is NOT baseUrl-bound — where re-resolving lands on the SAME
    # blocked origin so re-resolve is provably useless — sets this ``False`` so a 403
    # propagates as the original (correctly classified) SourceError and the job fails
    # fast instead of burning ``_MAX_MANIFEST_RERESOLVES`` wasted re-navs and the
    # misleading "stale manifest re-resolve budget exceeded" wording (debug
    # ``mangafire-stale-manifest-reresolve-budget``: a Cloudflare WAF deny of the
    # gateway egress IP on some MangaFire CDN zones — mangafire opts out and instead
    # self-heals via its own per-page zone-retry in ``fetch_image``).
    reresolve_manifest_on_403: bool = True
    # 260620-4im opt-in: route THIS source's ``fetch_image`` byte fetches through the
    # framework residential proxy pool (the OUTER, per-job-sticky egress dimension).
    # ``True`` = an image-CDN source whose direct egress IP is banned by the CDN's WAF
    # (MangaFire — verified 403 on all ``mfcdnN`` zones) opts in; the framework then
    # selects a sticky proxy per job, rotates to a different proxy on a fetch failure
    # (+cooldown), and routes every inner ``ctx.get_bytes`` (incl. the source's own
    # per-page zone-retry) through that one proxy. The NEXT image-CDN source enables it
    # with this single one-line flip — zero networking code. ``False`` (default) = every
    # existing source unchanged / DIRECT egress for the IMAGE leg. This flag governs
    # ONLY ``fetch_image``; the SEARCH (``ctx.get_json``/``get_json_array``/
    # ``post_json``) and the CF-solve (android ``/solve``) legs are governed
    # INDEPENDENTLY by ``solve_search_via_proxy_pool`` below (default off). Mirrors the
    # ``reresolve_manifest_on_403`` opt-out precedent.
    image_fetch_via_proxy_pool: bool = False
    # PROXY-02 / D-01 / D-02 opt-in (debug session ``mangadot-turnstile-cf``): route
    # THIS source's SEARCH (``ctx.get_json``/``get_json_array``/``post_json``) AND its
    # CF-SOLVE (android ``/solve``) egress through the shared residential ``ProxyPool``,
    # pinned PER SOURCE (one IP across solve+search+image while the clearance is valid —
    # D-04). The framework (Plan 02) reads this via ``getattr(source,
    # "solve_search_via_proxy_pool", False)`` at the ctx sites + solver dispatch (NEVER
    # names a source by key) and threads the source's pinned ``SourcePinnedProxies``
    # proxy into both legs, rotating the pinned IP when ``is_origin_block`` fires.
    # ``False`` (default) = direct/unchanged. This MIRRORS
    # ``image_fetch_via_proxy_pool`` and is INDEPENDENT of it (a source may opt into one
    # and not the other). The mangadot openresty-403 (a 403 BEYOND Cloudflare, on the
    # search + solve legs the image pool never covered) is the first opt-in.
    solve_search_via_proxy_pool: bool = False
    # D-30 / WR-02 per-source override: max concurrent download JOBS for THIS source.
    # ``None`` = use the global ``settings.max_concurrent_per_source`` default. A source
    # the rate-limit probe shows tolerates parallel chapter downloads sets this
    # explicitly (e.g. mangadot=3); the job manager clamps it to the global bound.
    # Sources with a parallelism constraint (e.g. comix CF-nav) leave it None.
    max_concurrent_jobs: int | None = None
    # 260625-rom / SRC-03 / D-30 optional SECOND rate-limit bucket. ``None`` (default,
    # every other source) ⇒ single-bucket behavior byte-for-byte unchanged: the source
    # has ONE per-source ``AsyncLimiter`` gating every ``limited`` call. An int
    # provisions a SECOND, independent per-source limiter (keyed ``{key}:download``)
    # for the calls a source tags ``bucket="download"`` — the token/DRM path (kagane's
    # ``POST /api/integrity`` → ``POST /api/v2/books/{id}``). Splitting that
    # hard-throttled token path off the search bucket means a download flood can no
    # longer drain the shared bucket and starve interactive search into 30s timeouts.
    # NOT advertised in ``source_cap()`` / ``SourceCap`` — the /caps contract still
    # exposes only the single primary ``rate_limit_per_minute``; the download bucket
    # is gateway-internal.
    download_rate_limit_per_minute: int | None = None
    # 261201-ej5 optional per-source IMAGE bucket. ``None`` (default, every source but
    # the opted-in ones) ⇒ image fetches stay ungated, as before. An int provisions a
    # THIRD per-source ``AsyncLimiter(n, time_period=1)`` keyed ``{key}:image`` for the
    # byte fetches a source tags ``bucket="image"``. The 1 s period caps the burst at
    # ``n`` — a 60 s bucket cannot, because it starts full. Never falls back onto the
    # API limiter (image traffic must not drain search). NOT advertised in
    # ``source_cap()``.
    image_rate_limit_per_second: int | None = None
    # D-09 per-source enumeration-cache TTL override (seconds). ``None`` = use the
    # global ``settings.enum_cache_ttl_seconds`` default. A source whose feed is
    # unusually volatile/stable can shorten/lengthen its cache window; the app
    # lifespan collects every non-None value into the EnumerationCache's
    # ``ttl_overrides`` map, and the framework clamps each entry to the 60-min handle
    # TTL ceiling (CACHE-05) regardless of the override.
    enum_cache_ttl_seconds: int | None = None
    # Placeholder fail-loud guard, part 1 (debug ``mangadot-placeholder-pages``): the
    # lowercase SHA-256 hex digests of KNOWN upstream placeholder images — an
    # anti-scraper substitute (e.g. mangadot's "Read at https://mangadot.net" WebP)
    # that the site serves with HTTP 200 IN PLACE of the real page. It is a valid,
    # decodable image, so Pillow validation (PKG-04) accepts it and the job would
    # "complete" with no real pages. The engine hashes each fetched page ONLY when this
    # set is non-empty and fails the job on a match instead of packaging it. An exact
    # digest can never match a legitimate page. Empty (default) = every other source
    # byte-for-byte unchanged (no hashing at all).
    placeholder_image_sha256: frozenset[str] = frozenset()
    # Placeholder fail-loud guard, part 2 (debug ``mangadot-placeholder-pages``): fail a
    # multi-page chapter whose pages are ALL byte-identical — the shape of a placeholder
    # served for every page URL (one static image regardless of path), which catches a
    # NEW placeholder variant whose digest is not yet in ``placeholder_image_sha256``.
    # A real chapter never repeats one image on every page; a single-page chapter is
    # never judged. ``False`` (default) = unchanged.
    reject_uniform_pages: bool = False

    @staticmethod
    def chapter_matches(req: SearchRequest, chapter_number: Decimal | None) -> bool:
        """Shared whole-number / floor chapter-match predicate (locked 1+2+3+4).

        ONE filter consumed identically by all four sources — no source re-implements
        the floor logic. It is a pure predicate: never mutates, never raises.

        Gate OFF (pass-through, returns ``True`` for everything):
          * ``req.type != "chapter"`` — a ``type=manga`` search is untouched.
          * ``req.chapter is None`` — a chapterless ``type=chapter`` search is
            untouched.

        Gate ON (``req.type == "chapter"`` and ``req.chapter is not None``):
          * ``chapter_number is None`` → ``False`` (locked 3: a release with no parsed
            chapter cannot match a requested chapter).
          * else keep iff ``floor(chapter_number) == floor(req.chapter)`` (locked
            1+2: the whole-number / floor family — ``179`` and ``179.5`` both floor to
            ``179``, so each returns the full ``179.x`` family; floor, not exact).

        ``req.chapter`` is ``float`` and ``chapter_number`` is ``Decimal``;
        ``math.floor`` returns ``int`` for both, so the comparison is ``int == int``
        (mypy-strict clean, no cast / no ``# type: ignore``).
        """
        if req.type != "chapter" or req.chapter is None:
            return True
        if chapter_number is None:
            return False
        return math.floor(chapter_number) == math.floor(req.chapter)

    @classmethod
    def source_cap(cls, health: SourceHealth | None = None) -> SourceCap:
        """Build the ``SourceCap`` the registry advertises (CAPS-02).

        ``enabled`` is dynamic (D-38): it reflects the live per-source breaker when
        a ``health`` is supplied, and defaults to ``True`` when none is (MangaDex /
        no-anti-bot sources keep their unchanged always-enabled behavior).
        """
        return SourceCap(
            key=cls.key,
            name=cls.name,
            enabled=(health.is_enabled if health else True),
            supports_search=cls.supports_search,
            supports_recent=cls.supports_recent,
            id_types=cls.id_types,
            languages=cls.languages,
            rate_limit_per_minute=cls.rate_limit_per_minute,
            antibot=cls.antibot,
        )

    @abstractmethod
    async def search(self, req: SearchRequest, ctx: SourceContext) -> list[Release]:
        """Resolve a search request into normalized releases (SRCH-01..07)."""
        ...

    @abstractmethod
    async def recent(
        self,
        *,
        languages: list[str] | None,
        limit: int,
        since: str | None,
        ctx: SourceContext,
    ) -> list[Release]:
        """Return newest-first recent releases (RCNT-01/02)."""
        ...

    @abstractmethod
    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        """Resolve a chapter id → ordered page URLs, INTERNALLY (PKG-01/R6).

        The manifest (page URLs / any fresh at-home token) is resolved at grab time and
        NEVER returned to a caller — only the gateway's own engine consumes it. Declared
        abstractly so the job engine dispatches source-agnostically (SRC-01).
        """
        ...

    @abstractmethod
    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        """Fetch one page image's raw bytes through the shared session (PKG-02)."""
        ...

    async def fetch_external_links(
        self, series_id: str, ctx: SourceContext
    ) -> ExternalLinks | None:
        """Resolve series-level external tracker links (D-01) — PARSING ONLY.

        Non-abstract, default-``None`` opt-out hook (Phase 13). A source that exposes
        cross-reference tracker IDs overrides this to PARSE already-fetched/cached data
        (FREE: Comix/MangaDex/Atsumaru) or perform ONE series-level detail GET
        (DETAIL-FETCH: Mangadot/WeebCentral/MangaFire) and return an
        :class:`~manga_gateway.models.search.ExternalLinks` via
        ``framework/external_links.normalize``. The source implements ONLY the parse —
        the framework owns resolve-once-per-``(sourceKey, seriesId)`` caching, the
        best-effort ``asyncio.timeout`` bound, and the swallow-all-errors-to-``None``
        contract (D-03), all in :meth:`SourceContext.resolve_external_links`.

        Returning ``None`` (the default) means "no tracker links" — every existing
        source that does NOT override this (mangaball, kagane) is unaffected: no new
        abstract method, no required change.
        """
        return None

    def is_origin_block(self, resp: httpx.Response) -> bool:
        """True iff ``resp`` is an ORIGIN reputation-block → rotate the pinned IP.

        PROXY-07 / D-08 rotation-trigger policy: the overridable per-source predicate
        the framework (Plan 02) consults to decide whether a 403 on the proxied
        search/solve leg means the PINNED residential IP is reputation-blocked at the
        ORIGIN (beyond Cloudflare) and should be rotated — distinct from a CF challenge
        (D-35: force-solve + retry) or a CSRF/WAF 403 (D-03: refresh/strip + retry),
        which keep their OWN branches and are subtracted by the Plan 02 caller BEFORE
        this hook is consulted.

        Default body: a 403 that is NOT a Cloudflare challenge (``is_cf_challenge``).
        This matches the documented mangadot openresty origin-403 signature (assumption
        A1 — a 403 with no ``cf-mitigated`` header and no CF body markers; the signature
        table proves origin-403 is distinguishable from a CF/CSRF/WAF 403). A source
        whose origin-block signature differs OVERRIDES this. Pure predicate — no I/O.

        ``is_cf_challenge`` is imported LAZILY here to avoid a base.py <-> context.py
        import cycle (context.py imports the ``Source`` base for typing).
        """
        from .context import is_cf_challenge

        return resp.status_code == 403 and not is_cf_challenge(resp)
