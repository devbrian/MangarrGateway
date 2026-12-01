"""MangaFire source — an atsumaru-class title→chapter fan-out over a plain JSON API.

MangaFire (``https://mangafire.to``) rewrote its whole frontend (260706-hgu): it
dropped the PHP/jQuery server-rendered HTML + AJAX surface (the ``/filter`` HTML, the
``/ajax/manga/{slug}/chapter/{lang}`` HTML-in-JSON, the build-hash-tied ``vrf`` token,
and the per-image piece-shuffle descramble) for a React SPA backed by a JSON REST API.
Every API call is signed with a ``vrf`` query token (261101-r4c) and, since
``mangafire-vrf-signer-missing``, goes to ``/api/v2`` and comes back as an encrypted
envelope (``x-enc: 1``). Both halves are the site's OWN axios interceptors run in
QuickJS (``mangafire_vrf.MangaFireProtection``): the request interceptor turns
``(path, params)`` into the signed absolute URL, the response interceptor turns the raw
body back into JSON. The runtime is discovered from the live homepage entry module and
rebuilt once on a 403 (or when the API's ``x-build`` drifts from the homepage's), so a
build rotation self-heals. Still **no browser**: every outbound call is a bare ``ctx``
fetch (SRC-01/SRC-02), all API calls routed through ``_signed_get_json``.

Structurally it is a MangaDex/atsumaru-class source: a title-only search that
deep-enumerates each candidate's chapter list, DIRECT newest-chapter mint on recent, and
a manifest that reads server-minted page URLs verbatim. The four ``Source`` hooks
(``/api/v2`` shapes, mangafire-vrf-signer-missing):

* **search** — ``GET /titles?keyword=&limit=&page=`` → ``{data:[{id,slug,title,…}],
  meta}`` (TITLE-ONLY; ``id`` is the hash title key, formerly ``hid``) → prune
  candidates → per-candidate chapter-list fan-out → ``chapter_matches`` filter → slice →
  GAP-2 mint-after-slice.
* **recent** — ``GET /titles?order[chapter_updated_at]=desc&limit=`` (``order`` is an
  object param the bundled axios serializes with brackets) → per-title newest-chapter
  DIRECT mint.
* **chapter list** —
  ``GET /titles/{id}/chapters?language=&limit=200&page=&with_total=1`` →
  ``{data:[{id,number,name,volume,created_at}],meta:{last_page,has_more}}``. Max
  ``limit`` is 200 (201 → 422), so a long series PAGINATES page=1..meta.last_page (the
  extra pages fanned out concurrently) for the COMPLETE list (source-onboarding
  completeness rule). The chapter hash ``id`` is the resolve unit; ``created_at`` is a
  unix epoch (seconds).
* **fetch_manifest** — ``GET /chapters/{chapterId}`` →
  ``{data:{pages:{items:[{url,width,height}]}}}`` — direct ``mfcdnN.xyz`` CDN URLs, NO
  scramble offset. Each URL is SSRF-allowlisted (SEC-01) and returned clean (no URL
  fragment).
* **fetch_image** — ``ctx.get_bytes`` of the clean URL with adaptive CDN zone-retry
  (the ``mfcdnN`` WAF-block self-heal); NO descramble anymore.

The image CDN family (``{prefix}.mfcdn{N}.xyz``) is UNCHANGED and still IP-bans direct
datacenter egress, so the SSRF allowlist, the CDN zone-retry, and ``image_fetch_via_
proxy_pool`` all stay (see below).

SSRF (SEC-01): the page-image CDN host VARIES per content (``o48.mfcdn1.xyz``, …) and
is NEVER pinned. ``_is_allowed_image_url`` enforces only the stable invariants
(``https`` + the ``mfcdnN.xyz`` CDN-zone host shape + ``/mf/`` namespace + image
extension + no traversal), stripping any URL fragment BEFORE the path is matched so a
malicious ``#`` fragment cannot smuggle a path past the regex.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from collections.abc import Coroutine
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from urllib.parse import urldefrag, urlparse

from ..framework.base import Source
from ..framework.enum_cache import Enumeration
from ..framework.errors import SourceError
from ..framework.relevance import _normalize, prune_candidates
from ..handles.store import ResolutionRecord
from ..models.search import Release
from .mangafire_vrf import (
    MangaFireProtection,
    VrfSignerError,
    find_boot_globals,
    find_entry_url,
    module_import_urls,
    parse_entry,
)

if TYPE_CHECKING:
    from ..framework.context import SourceContext
    from ..models.search import SearchRequest

_log = logging.getLogger("manga_gateway")

# ── SSRF allowlist (host-agnostic; copy the mangaball/weebcentral shape, SEC-01) ──
# The page-image host is NEVER pinned (it varies per content), so the meaningful
# invariants carry the trust: https + public-host shape + /mf/ namespace + image
# extension + no traversal. The internal/metadata suffixes are rejected explicitly
# (the broad host regex would otherwise accept ``metadata.google.internal``).
_MANGAFIRE_IMG_PATH_RE = re.compile(
    r"^/mf/[A-Za-z0-9_./-]+\.(jpg|jpeg|png|webp)$",
    re.IGNORECASE,
)
# MangaFire page images are ALWAYS served from a ``{prefix}.mfcdn{N}.xyz`` CDN zone
# (prefix ∈ nw8/l1n/k99/m3z/o48; N ∈ _MANGAFIRE_CDN_ZONES). Pin the SSRF allowlist to
# exactly that zone family (WR-02): a compromised/hostile manifest URL pointing at an
# internal address or an attacker host no longer passes the public-host shape — it is a
# hard validation failure. If MangaFire ever adds a second CDN domain family it will
# surface here as an immediately-visible rejection rather than silently fetching any
# host. (The JSON API host — base_url / mangafire.to — is never routed through this
# image allowlist; only the resolved page-image CDN URLs are.)
_MANGAFIRE_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.mfcdn\d+\.xyz$", re.IGNORECASE)
_MANGAFIRE_INTERNAL_HOST_SUFFIXES = (".internal", ".local", ".localhost")

# ── adaptive CDN zone-retry (debug mangafire-stale-manifest-reresolve-budget) ───
# MangaFire serves a chapter's pages from ONE of a small rotating set of CDN zones,
# each host shaped ``{prefix}.mfcdn{N}.xyz`` (prefix ∈ nw8/l1n/k99/m3z/o48; N ∈ the
# set below). Cloudflare's WAF on SOME zones hard-blocks (403) the gateway's egress
# IP while OTHERS allow it; the block is egress-IP-dependent, so we do NOT pin a
# single "good" zone — on a per-page 403 we retry the IDENTICAL page path with the
# host's ``mfcdnN`` rewritten to each OTHER known zone until one returns bytes (the
# live cross-test proved the exact path returns 200 on an un-blocked zone), then
# remember the winning zone for the rest of the job. Extend this tuple if MangaFire
# adds a zone — no other code change needed.
_MANGAFIRE_CDN_ZONES: tuple[int, ...] = (1, 2, 3)
# Matches the ``mfcdnN`` label inside a MangaFire image host (``o48.mfcdn1.xyz``) so
# the zone digit can be rewritten while leaving the subdomain prefix + ``.xyz`` TLD
# (and the whole path) byte-for-byte intact.
_MANGAFIRE_ZONE_RE = re.compile(r"\.mfcdn(\d+)\.", re.IGNORECASE)
# Per-job sidecar attr stashed on the SourceContext holding the CDN zone that last
# answered 200 for THIS job, so subsequent pages try it FIRST and never re-probe the
# blocked zone every page. The context is per-job (engine._build_context), so this
# never cross-contaminates concurrent jobs — unlike source-instance state (the source
# object is a shared registry singleton).
_PREFERRED_ZONE_ATTR = "_mangafire_preferred_cdn_zone"
# 261101-r4c: the page CDN (now ``*.mfcdnN.xyz``) answers 403 to a bare GET — from the
# datacenter egress AND through the residential pool alike — and 200 with the site's
# Referer (curl-verified per header). Mirrors mangaball/comix ``_IMAGE_FETCH_HEADERS``.
_IMAGE_FETCH_HEADERS = {"Referer": "https://mangafire.to/"}

# ── control-flow constants (mirror atsumaru/weebcentral) ───────────────────────
# search() requests at most this many title results from /titles before pruning.
_SEARCH_RESULT_LIMIT = 30
# search() deep-enumerates at most this many title candidates (GAP-1 lock).
_DEFAULT_TITLE_CANDIDATES = 5
# Bounds the per-candidate chapter-list fan-out (search + recent) AND the per-title
# chapter-list PAGE fan-out (the >200-chapter pagination). Every API call is ALSO gated
# by the source rate limiter (``limited=True``); this semaphore caps the parallelism.
_CHAPTERS_FANOUT_CONCURRENCY = 6
# recent() bounds the per-title fan-out so a poll never balloons into dozens of GETs.
_RECENT_TITLE_CAP = 20
# Default chapter language when the request carries no language filter.
_DEFAULT_LANGUAGE = "en"
# Max page size the chapters endpoint accepts (limit=201 → HTTP 422 "must not be
# greater than 200"). A long series has meta.last_page > 1, so the COMPLETE list
# paginates page=1..last_page.
_CHAPTER_PAGE_LIMIT = 200
# Runaway guard for BOTH chapter-list walks (the ``last_page`` fan-out and the
# sequential ``has_more`` walk used when the API omits ``meta.last_page``,
# mangafire-vrf-signer-missing) — 100 × 200 = 20k rows, far past any real series.
# Reaching it is reported as an INCOMPLETE list, never as the feed's end (PR #384
# review).
_MAX_CHAPTER_PAGES = 100
# Cap on the signer chunk's transitive static-import graph fetched at (re)build — the
# live build needs 2 (polyfill + rolldown runtime); the cap bounds a hostile graph.
_MAX_SIGNER_MODULES = 8


def _iso_from_epoch(raw: Any) -> str | None:
    """Convert a MangaFire chapter unix-epoch (SECONDS) → RFC3339 ``date-time``.

    The JSON API renders the chapter date (``/api/v2``: ``created_at``; v1:
    ``createdAt``) as an integer unix epoch in SECONDS (e.g. ``1757308339``),
    replacing the old ``MMM dd, yyyy`` string. Returns
    the aware-UTC ISO string, or ``None`` for a missing/unparseable/out-of-range value
    so the caller can fall back to ``now(UTC)`` (the contract's ``publishDate`` is
    required RFC3339).
    """
    if raw is None or raw == "":
        return None
    try:
        secs = int(raw)
    except (TypeError, ValueError):
        return None
    try:
        return datetime.fromtimestamp(secs, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _is_allowed_image_url(url: str) -> bool:
    """True if ``url`` is a well-formed MangaFire ``/mf/`` page image (SSRF, SEC-01).

    Belt-and-suspenders defence on every manifest URL before the framework fetches it.
    The CDN host VARIES per content so it is NEVER pinned — the trust comes from
    ``https`` + the ``mfcdnN.xyz`` CDN-zone host shape + the ``/mf/`` namespace + an
    image extension + no traversal. Any URL fragment (a hostile ``#`` smuggle) is
    stripped BEFORE the path is parsed, so a fragment can never sneak a bad path past
    the regex. We reject internal/metadata host namespaces and validate the
    ``posixpath.normpath``-resolved path (httpx normalizes ``..`` before fetching).
    """
    clean, _frag = urldefrag(url)
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host.endswith(_MANGAFIRE_INTERNAL_HOST_SUFFIXES):
        return False
    if ".." in parsed.path.split("/"):
        return False
    norm_path = posixpath.normpath(parsed.path)
    return (
        parsed.scheme == "https"
        and bool(_MANGAFIRE_HOST_RE.match(host))
        and bool(_MANGAFIRE_IMG_PATH_RE.match(norm_path))
    )


def _zone_of(url: str) -> int | None:
    """The ``mfcdnN`` CDN zone number of ``url``'s host (``None`` if not a zoned host).

    Reads the ``.mfcdn{N}.`` label out of the host (``o48.mfcdn1.xyz`` → ``1``). A URL
    whose host carries no ``mfcdn`` label (a non-MangaFire-CDN host) returns ``None`` so
    the zone-retry path can no-op safely on it.
    """
    host = (urlparse(url).hostname or "").lower()
    m = _MANGAFIRE_ZONE_RE.search(host)
    return int(m.group(1)) if m else None


def _rewrite_zone(url: str, zone: int) -> str:
    """Return ``url`` with its host's ``mfcdnN`` zone label rewritten to zone ``zone``.

    Only the zone digit changes — the subdomain prefix, the ``.xyz`` TLD, and the
    entire path + query stay byte-for-byte identical (the live cross-test proved the
    exact path returns 200 on an un-blocked zone). A URL with no ``mfcdn`` label is
    returned unchanged. Operates on the netloc only so a path segment that happened to
    contain ``mfcdnN`` could never be rewritten.
    """
    parsed = urlparse(url)
    host = parsed.hostname or ""
    new_host = _MANGAFIRE_ZONE_RE.sub(f".mfcdn{zone}.", host, count=1)
    if new_host == host:
        return url
    netloc = new_host
    if parsed.port is not None:
        netloc = f"{new_host}:{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


class MangaFireSource(Source):
    """MangaFire (mangafire.to) — plain JSON API, title→chapter fan-out (260706-hgu).

    A MangaDex/atsumaru-class source since the site's React-SPA rewrite: a title-only
    ``/titles`` search deep-enumerates each candidate's ``/titles/{id}/chapters`` feed
    (paginating past the 200-cap), recent the newest chapter DIRECT, and
    ``/chapters/{id}`` yields server-minted CDN page URLs. Every API call is signed and
    decoded by the site's own interceptors via ``_signed_get_json`` (261101-r4c,
    mangafire-vrf-signer-missing). Zero networking glue — every outbound call is a
    ``ctx`` fetch (SRC-01/SRC-02). See the module docstring for the per-hook map.
    """

    key = "mangafire"
    name = "MangaFire"
    base_url = "https://mangafire.to"
    # Title-search only — MangaFire exposes no external metadata-id namespace (SRCH-07).
    id_types: list[str] = []
    # Recon-observed language set (the /api/titles/{hid}/chapters language filter).
    languages = ["en", "fr", "es", "es-la", "pt-br", "ja"]
    # Probe-measured (2026-06-10, scripts/probe_rate_limits.py, residential proxies) —
    # D-14. The mangafire.to API host enforces a real HTTP-429 ceiling: clean at
    # 120/min, 429 onset at 300/min. 100 is ~83% of the clean ceiling, governing limited
    # get_json search/chapter-list path. The image CDN (separate host) had NO limit
    # (clean to 960/min at concurrency 8); the get_bytes image path is exempt from this
    # limiter and bounded by max_concurrent_jobs.
    rate_limit_per_minute = 100
    # D-30 per-source override — bounds concurrent download JOBS only (search/recent use
    # the separate _CHAPTERS_FANOUT_CONCURRENCY semaphore). 3 is the D-14 probe-measured
    # safe value; the manifest is a single cheap httpx GET (no reader nav), so there is
    # no per-job contention to serialize.
    max_concurrent_jobs = 3
    # D-05: the JSON API answers cold over plain httpx (search/recent/chapters/read need
    # no clearance), but declare cloudflare anyway so the framework keeps a lazy-solved
    # clearance and degrades gracefully on a datacenter host that trips a managed
    # challenge. Deferred-solve (cloudflare_challenge_optional): cold requests go over
    # httpx first, and a real challenge (is_cf_challenge) → retried with force_resolve.
    antibot = "cloudflare"
    cloudflare_challenge_optional = True
    cloudflare_challenge_url = "https://mangafire.to/"
    # No response-byte decrypt seam and no session bootstrap — the API is plain JSON.
    decrypt_scheme = None
    session_prep = None
    supports_search = True
    supports_recent = True
    # Opt OUT of the engine's 403→stale-baseUrl re-resolve recovery (debug
    # ``mangafire-stale-manifest-reresolve-budget``). A MangaFire image 403 is a
    # Cloudflare WAF deny of the gateway's egress IP on a particular CDN zone
    # (``mfcdnN``), NOT a stale/expired baseUrl: re-resolving re-fetches the SAME pages
    # on the SAME blocked zone, so the engine's re-resolve is provably useless. We
    # instead self-heal INSIDE ``fetch_image`` by retrying the identical page path
    # across the OTHER CDN zones; a 403 only escapes ``fetch_image`` when ALL zones are
    # blocked, where re-resolve cannot help anyway — so failing fast is correct.
    reresolve_manifest_on_403 = False
    # 260620-4im opt-in: route this source's ``fetch_image`` byte fetches through the
    # framework residential proxy pool. MangaFire's image CDN zones IP-ban the gateway's
    # DIRECT egress (verified Cloudflare Error-1020 403 on all ``mfcdnN`` zones); ban
    # is IP-based, not fingerprint-based. A clean residential proxy returns ``200
    # image/jpeg``. LAYERING (locked): the proxy is the OUTER, per-job-sticky dimension
    # (framework-owned — one sticky proxy spans the WHOLE ``mfcdnN`` zone-retry below);
    # the zone-rewrite stays MangaFire-specific, INNER dimension (per-page, same proxy).
    # The framework rotates the proxy ONLY when the entire zone-retry fails. Search is
    # never given a pool (unchanged).
    image_fetch_via_proxy_pool = True

    def __init__(self) -> None:
        super().__init__()
        # 261101-r4c: the source is a registry singleton, so the protection runtime is
        # process-wide and built once; the lock makes the lazy build single-flight
        # under the search/chapter fan-out.
        self._signer: MangaFireProtection | None = None
        self._signer_lock = asyncio.Lock()

    # ─────────────────────────────── search ──────────────────────────────────

    async def search(self, req: SearchRequest, ctx: SourceContext) -> list[Release]:
        """Keyword search → per-chapter Releases (SRCH-01..07).

        Two-call flow (mirrors atsumaru's GAP-1 lock): ``GET /titles?keyword=`` is
        TITLE-ONLY, so ``search`` deep-enumerates the first
        ``_DEFAULT_TITLE_CANDIDATES`` (relevance-pruned) candidates via a chapter fanout
        (paginating past the 200-cap for the COMPLETE feed). For each candidate the feed
        is filtered by :meth:`chapter_matches`, kept NEWEST-FIRST (the API returns
        number desc), sliced to ``req.limit``, and ONLY THEN minted (GAP-2 — a
        long title would otherwise evict the returned releases' own handles). Zero
        networking glue (SRC-01/02).
        """
        query = req.query or ""
        if not query:
            return []
        lang = self._filter_language(req.languages)
        per_candidate_limit = req.limit or 50

        async def _resolve_fn() -> list[dict[str, Any]]:
            titles = await self._search_titles(query, _SEARCH_RESULT_LIMIT, ctx)
            return prune_candidates(
                titles,
                query,
                keys=lambda d: [d.get("title")],
                cap=_DEFAULT_TITLE_CANDIDATES,
            )

        # Layer 1 (D-01): cache the title→pruned-candidate resolution so a repeat
        # chapter search on the same (query, languages) skips the /titles fetch.
        candidates: list[dict[str, Any]] = await ctx.cached_resolve(
            ctx.cached_resolve_key(_normalize(query), req.languages or []),
            _resolve_fn,
        )
        ctx.candidates_enumerated = len(candidates)
        sem = asyncio.Semaphore(_CHAPTERS_FANOUT_CONCURRENCY)

        async def _fetch_candidate(hid: str, manga_title: str) -> list[Release]:
            # Layer 2 (CACHE-02/03): cache the UNFILTERED per-candidate chapter list.
            # The semaphore + the GET live INSIDE ``_enum_fn`` so a cache HIT acquires
            # no fan-out slot.
            async def _enum_fn() -> Enumeration:
                async with sem:
                    rows, complete = await self._chapter_list(hid, lang, ctx)
                return Enumeration(
                    items=rows,
                    chapter_numbers=tuple(
                        d
                        for c in rows
                        if isinstance(c, dict)
                        and (d := self._parse_decimal(c.get("number"))) is not None
                    ),
                    # The chapter-list endpoint is the COMPLETE feed — unless the
                    # runaway page cap cut it short (PR #384 review): a capped list
                    # is a partial window, never recorded as the end of the feed.
                    exhausted=complete,
                    requested_limit=per_candidate_limit,
                )

            # ``_chapter_list`` fetches the ``language=``-scoped feed, so the Layer-2
            # key MUST be namespaced by ``lang`` — keying on ``hid`` alone lets one
            # language's warmed rows leak into a later search for another language.
            enum = await ctx.cached_enumerate(
                ctx.cached_enumerate_key(hid, [lang]),
                _enum_fn,
            )
            return self._chapters_to_releases(
                enum.items,
                hid,
                manga_title,
                lang,
                per_candidate_limit,
                ctx,
                req,
            )

        tasks: list[Coroutine[Any, Any, list[Release]]] = []
        for title in candidates:
            hid = self._title_key(title)
            if not hid:
                continue
            manga_title = str(title.get("title") or "Unknown")
            tasks.append(_fetch_candidate(hid, manga_title))

        # gather (not TaskGroup): re-raise the FIRST child SourceError UNCHANGED so
        # fanout.py classifies it as the source's own failure (mirror atsumaru).
        results = await asyncio.gather(*tasks)
        releases: list[Release] = []
        for chunk in results:
            releases.extend(chunk)
        return releases

    def _chapters_to_releases(
        self,
        chapters: list[Any],
        hid: str,
        manga_title: str,
        lang: str,
        limit: int,
        ctx: SourceContext,
        req: SearchRequest,
    ) -> list[Release]:
        """Walk one candidate's chapter list → per-chapter Releases (GAP-2).

        Filtered by :meth:`chapter_matches`, kept NEWEST-FIRST (the API returns number
        desc), sliced to ``limit``, THEN minted — handle count per candidate is bounded
        by ``limit`` so the returned releases' handles always survive the store cap.
        """
        rows: list[dict[str, Any]] = []
        for chapter in chapters:
            if not isinstance(chapter, dict):
                continue
            if chapter.get("id") is None:
                continue  # no resolve unit
            number = self._parse_decimal(chapter.get("number"))
            if not self.chapter_matches(req, number):
                continue
            rows.append(chapter)
        releases: list[Release] = []
        for chapter in rows[:limit]:  # mint AFTER slice (newest-first preserved)
            rel = self._to_release(hid, manga_title, lang, chapter, ctx)
            if rel is not None:
                releases.append(rel)
        return releases

    # ─────────────────────────────── recent ──────────────────────────────────

    async def recent(
        self,
        *,
        languages: list[str] | None,
        limit: int,
        since: str | None,
        ctx: SourceContext,
    ) -> list[Release]:
        """Newest-updated titles → DIRECT newest-chapter releases (RCNT-01/02).

        GETs ``/titles?order[chapter_updated_at]=desc&limit=`` (the bracket param is
        required — a plain ``sort=`` is silently ignored; ``order`` travels as an object
        the signer's axios serializes, mangafire-vrf-signer-missing), then fans out PER
        TITLE under a bounded semaphore and mints the NEWEST chapter DIRECT (the chapter
        id is always present, no ``:DEFERRED``).

        Recent fetches ONLY page 1 of each title's chapter list
        (``_chapters_page(hid, lang, 1)``): the newest chapter is page-1 row 0 in the
        endpoint's newest-first (number desc) order, so the full ``_chapter_list``
        pagination that ``search`` needs is pure waste here — it would fetch each
        series' ENTIRE chapter history (``1 + Σ lastPage`` calls) just to read row 0.
        Page-1-only holds recent at ``1 + N`` calls. The route applies the
        authoritative newest-first sort + ``since`` cut; source-side ``since`` is left
        to the route (IN-01).
        """
        lang = self._filter_language(languages)
        bound = min(_RECENT_TITLE_CAP, limit or _RECENT_TITLE_CAP)
        titles = await self._recent_titles(bound, ctx)
        sem = asyncio.Semaphore(_CHAPTERS_FANOUT_CONCURRENCY)

        async def _newest_release(hid: str, manga_title: str) -> Release | None:
            # Page 1 ONLY — newest chapter is row 0 (newest-first); never paginate the
            # whole history for a single row (unlike search's _chapter_list).
            async with sem:
                rows, _, _ = await self._chapters_page(hid, lang, 1, ctx)
            newest = next(
                (r for r in rows if isinstance(r, dict) and r.get("id") is not None),
                None,
            )
            if newest is None:
                return None
            return self._to_release(hid, manga_title, lang, newest, ctx)

        tasks: list[Coroutine[Any, Any, Release | None]] = []
        for title in titles[:bound]:
            hid = self._title_key(title)
            if not hid:
                continue
            manga_title = str(title.get("title") or "Unknown")
            tasks.append(_newest_release(hid, manga_title))

        results = await asyncio.gather(*tasks)
        return [rel for rel in results if rel is not None]

    # ─────────────────────── R6 fetch/package hooks (PKG-01/02) ────────────────

    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        """Resolve a chapter id → ordered SSRF-allowlisted page URLs (PKG-01/R6).

        ``chapter_id`` is the chapter id (the ``/chapters/{id}`` key) minted by
        search/recent. GETs ``/chapters/{id}`` → ``{data:{pages:{items:[{url,width,
        height}]}}}``, reads the per-page CDN URLs VERBATIM (array order = page order),
        strips any fragment, and SSRF-allowlists each (a non-allowlisted URL raises
        ``source_unavailable`` pre-fetch — SEC-01). The new API carries NO scramble
        offset, so URLs are returned CLEAN (no URL fragment). The page count is
        guarded against ``ctx.expected_pages`` when known.
        """
        pages = await self._chapter_pages(chapter_id, ctx)
        urls: list[str] = []
        for page in pages:
            raw_url = page.get("url") if isinstance(page, dict) else None
            if not isinstance(raw_url, str) or not raw_url:
                raise SourceError(
                    "source_unavailable",
                    f"mangafire page missing url for chapter {chapter_id}",
                )
            clean, _frag = urldefrag(raw_url)
            if not _is_allowed_image_url(clean):
                # Never fetch a non-allowlisted (off-host / off-shape) URL (SEC-01).
                raise SourceError(
                    "source_unavailable",
                    f"image URL failed the SSRF allowlist: {clean!r}",
                )
            urls.append(clean)
        if ctx.expected_pages is not None and len(urls) != ctx.expected_pages:
            raise SourceError(
                "source_unavailable",
                f"manifest integrity: extracted {len(urls)} images, "
                f"chapter declares {ctx.expected_pages} pages",
            )
        return urls

    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        """Fetch one page image's bytes via the shared session (PKG-02).

        Strips any URL fragment and fetches the CLEAN URL via ``ctx.get_bytes`` (NEVER
        the browser — CLAUDE.md) with adaptive CDN zone-retry (see
        :meth:`_get_bytes_zone_retry` / debug ``mangafire-stale-manifest-reresolve-
        budget``). The new JSON API carries NO scramble offset, so there is nothing to
        descramble — the fetched bytes are returned as-is (PKG-04, never recompressed).

        PROXY LAYERING (260620-4im): this source opts into the framework residential
        proxy pool (``image_fetch_via_proxy_pool``). The engine invokes ``fetch_image``
        via ``ctx.fetch_image_via_pool``, which pins ONE per-job sticky proxy as the
        OUTER egress dimension — so every inner ``ctx.get_bytes`` here, including the
        ``mfcdnN`` zone-retry below, egresses through that SAME proxy. This method needs
        NO pool-aware code — the routing is transparent at the transport layer.
        """
        clean, _frag = urldefrag(url)
        return await self._get_bytes_zone_retry(clean, ctx)

    async def _get_bytes_zone_retry(self, clean_url: str, ctx: SourceContext) -> bytes:
        """``ctx.get_bytes`` the clean URL, retrying across CDN zones on a 403.

        MangaFire's per-page 403 is a Cloudflare WAF deny of the gateway's egress IP on
        a particular ``mfcdnN`` CDN zone, not a stale/expired URL (debug
        ``mangafire-stale-manifest-reresolve-budget``). The IDENTICAL page path returns
        200 on an un-blocked zone, so on a 403 we re-fetch the same path with the host's
        zone label rewritten to each OTHER known zone (:data:`_MANGAFIRE_CDN_ZONES`)
        until one answers; the winning zone is remembered on the per-job context
        (:data:`_PREFERRED_ZONE_ATTR`) so the rest of this job tries it FIRST and never
        re-probes the blocked zone every page.

        Every rewritten URL is re-validated through :func:`_is_allowed_image_url` (SSRF,
        SEC-01) before it is fetched — a rewrite that somehow failed the allowlist is
        skipped, never fetched blindly. A non-403 ``SourceError`` (a genuine page loss)
        propagates unchanged. When EVERY zone 403s the request raises a clear terminal
        ``source_unavailable`` naming the blocked host.

        PROXY LAYERING (260620-4im): the zone-retry is the INNER dimension. The
        framework proxy pool holds ONE sticky proxy for this whole call (OUTER), so all
        ``ctx.get_bytes`` candidate below egresses through the SAME proxy; the framework
        rotates to a DIFFERENT proxy only when this entire zone-retry raises.
        """
        # Build the zone-attempt order: the job's remembered-good zone first (if any),
        # then the current URL's zone, then every other known zone — de-duplicated,
        # order-preserving. A URL with no ``mfcdn`` label (current_zone is None) just
        # gets a single plain fetch with no rewrite.
        current_zone = _zone_of(clean_url)
        if current_zone is None:
            content, _ = await ctx.get_bytes_plain_with_headers(
                clean_url, extra_headers=_IMAGE_FETCH_HEADERS
            )
            return content

        preferred = getattr(ctx, _PREFERRED_ZONE_ATTR, None)
        order: list[int] = []
        for z in (preferred, current_zone, *_MANGAFIRE_CDN_ZONES):
            if isinstance(z, int) and z not in order:
                order.append(z)

        last_403: SourceError | None = None
        attempted: list[str] = []
        for zone in order:
            candidate = (
                clean_url if zone == current_zone else _rewrite_zone(clean_url, zone)
            )
            # SEC-01: never fetch a rewritten URL that fails the SSRF allowlist (it
            # will pass — same shape — but assert it defensively).
            if not _is_allowed_image_url(candidate):
                continue
            attempted.append(f"mfcdn{zone}")
            try:
                content, _ = await ctx.get_bytes_plain_with_headers(
                    candidate, extra_headers=_IMAGE_FETCH_HEADERS
                )
            except SourceError as exc:
                if exc.status == 403:
                    last_403 = exc
                    continue
                raise
            # Remember the zone that answered for the rest of this job. The context is
            # per-job (engine._build_context) so this never crosses jobs; the source
            # object is a shared singleton and must NOT hold this state.
            setattr(ctx, _PREFERRED_ZONE_ATTR, zone)
            return content

        host = (urlparse(clean_url).hostname or "").lower()
        raise SourceError(
            "source_unavailable",
            f"all mangafire CDN zones blocked (403): {host} "
            f"(tried {', '.join(attempted) or 'none'})",
            status=403,
        ) from last_403

    # ───────────────────────── data access (signed /api/v2) ───────────────────

    async def _get_signer(
        self, ctx: SourceContext, stale: MangaFireProtection | None = None
    ) -> MangaFireProtection:
        """The shared protection runtime, (re)built from the LIVE homepage.

        mangafire-vrf-signer-missing: discovery follows the page the way a browser
        does — homepage → ``<script type="module">`` entry → the entry's interceptor
        wiring → the signer module + its static imports (all SSRF-pinned to the static
        CDN) — instead of a file-name regex or a global, so an asset-path / chunk-name /
        export-alias rotation self-heals. Rebuilds only when unset or still the
        ``stale`` instance a caller saw fail, so a burst of concurrent 403s rebuilds
        exactly once (261101-r4c).
        """
        async with self._signer_lock:
            # ``retired`` (PR #384 review, round 2): a runtime a call left mid-flight
            # is replaced on the SAME single-flight path as a 403 / stale rebuild.
            if self._signer is None or self._signer is stale or self._signer.retired:
                # Same host as the API → counts against its limiter.
                raw = await ctx.get_bytes(f"{self.base_url}/", limited=True)
                html = raw.decode("utf-8", "replace")
                entry_url = find_entry_url(html)
                if entry_url is None:
                    raise VrfSignerError(
                        "no_chunk", "homepage has no static-CDN module entry script"
                    )
                entry_js = (await ctx.get_bytes(entry_url)).decode("utf-8", "replace")
                ref = parse_entry(entry_url, entry_js)
                modules = await self._fetch_modules(ref.module_url, ctx)
                self._signer = await asyncio.to_thread(
                    MangaFireProtection, ref, modules, find_boot_globals(html)
                )
            return self._signer

    async def _fetch_modules(self, root_url: str, ctx: SourceContext) -> dict[str, str]:
        """The signer module plus its transitive static imports, bounded.

        Every URL comes out of :func:`module_import_urls` already pinned to the static
        CDN asset shape (SSRF); the walk is capped so a hostile import graph cannot fan
        out unbounded fetches.
        """
        modules: dict[str, str] = {}
        todo = [root_url]
        while todo:
            url = todo.pop()
            if url in modules:
                continue
            if len(modules) >= _MAX_SIGNER_MODULES:
                raise VrfSignerError(
                    "not_exposed", f"signer import graph exceeds {_MAX_SIGNER_MODULES}"
                )
            js = (await ctx.get_bytes(url)).decode("utf-8", "replace")
            modules[url] = js
            todo.extend(module_import_urls(url, js))
        return modules

    def _drop_signer_if(self, signer: MangaFireProtection) -> None:
        """Forget ``signer`` (if still current) so the next call rebuilds it."""
        if self._signer is signer:
            self._signer = None

    async def _signed_get_json(
        self, path: str, params: dict[str, Any], ctx: SourceContext
    ) -> dict[str, Any]:
        """Every protected API call, through the site's own interceptors.

        ``path`` is relative to the discovered API base (``/api/v2``); ``params`` is the
        query dict the site's request interceptor serializes + signs into an absolute
        URL (mangafire-vrf-signer-missing). The raw response (+ headers: ``x-enc``) is
        handed to the site's response interceptor, which decrypts + inflates it. A 403
        (WR-07: branch on status, never the message) drops the runtime and rebuilds it
        ONCE, then retries ONCE — a build rotation / key refresh; a 403 on the FRESH
        runtime surfaces as the distinct ``rejected`` reason. An ``x-build`` header that
        differs from the homepage's build marks the runtime stale (the SPA reloads on
        the same signal) so the NEXT call rebuilds.

        PR #384 review: a 200 the runtime cannot DECODE is the same staleness seen from
        the response side (a rotated build can keep accepting the old token while
        encrypting under its new key), so it takes the same recovery — rebuild ONCE,
        retry ONCE. The build comparison runs BEFORE the decode, so a decode error can
        no longer skip it and leave the stale runtime in place for the next call. A
        decode failure on the FRESH runtime surfaces as ``decode``. A runtime RETIRED
        by an unsettled sign/decode (budget, engine timeout — round 2) is replaced
        the same way: rebuild once, retry once.
        """
        signer = await self._get_signer(ctx)
        undecodable = False

        async def _call(s: MangaFireProtection) -> dict[str, Any]:
            nonlocal undecodable
            url = await asyncio.to_thread(s.sign, path, params)
            body, headers = await ctx.get_bytes_plain_with_headers(url, limited=True)
            served_build = headers.get("x-build")
            if s.build and served_build and served_build != s.build:
                self._drop_signer_if(s)
            try:
                data = await asyncio.to_thread(
                    s.decode, 200, dict(headers.items()), body
                )
            except VrfSignerError:
                undecodable = True
                raise
            if not isinstance(data, dict):
                raise VrfSignerError(
                    "decode",
                    f"{path}: expected a JSON object, got {type(data).__name__}",
                )
            return data

        try:
            return await _call(signer)
        except SourceError as exc:
            # ``runtime_retired`` is carried by THIS attempt's own sign/decode failure
            # (PR #384 review, round 3) — never read off the shared runtime, whose
            # flag another request may have set while this one's GET was in flight.
            if (
                exc.status != 403
                and not undecodable
                and not getattr(exc, "runtime_retired", False)
            ):
                raise
        # ``stale=signer`` keeps the identity check: a concurrent caller's FRESH
        # runtime is reused, never dropped (261101-r4c).
        fresh = await self._get_signer(ctx, stale=signer)
        try:
            return await _call(fresh)
        except SourceError as exc:
            if exc.status != 403:
                raise
            raise VrfSignerError(
                "rejected",
                f"{path}: HTTP 403 again after rebuilding the signer "
                f"(build {fresh.build or '?'}, chunk {fresh.ref.module_url})",
                status=403,
            ) from exc

    @staticmethod
    def _rows(body: dict[str, Any]) -> list[dict[str, Any]]:
        """The list payload of a ``/api/v2`` collection (``data``; v1 ``items``)."""
        raw = body.get("data")
        if not isinstance(raw, list):
            raw = body.get("items")
        return (
            [it for it in raw if isinstance(it, dict)] if isinstance(raw, list) else []
        )

    @staticmethod
    def _title_key(title: dict[str, Any]) -> str:
        """The title key for ``/titles/{key}/chapters`` + the guid/``ids`` segment.

        ``/api/v2`` titles carry the hash key as ``id`` (``kw9j9``); the v1 shape had a
        numeric ``id`` plus the hash as ``hid`` — prefer ``hid`` when present so a v1
        row never sends the wrong key (mangafire-vrf-signer-missing).
        """
        key = title.get("hid") or title.get("id")
        return str(key) if key not in (None, "") else ""

    async def _search_titles(
        self, query: str, limit: int, ctx: SourceContext
    ) -> list[dict[str, Any]]:
        """GET ``/titles?keyword=&limit=&page=1`` → the title rows.

        TITLE-ONLY (each row is a series ``{id,slug,title,…}``, not a chapter). Returns
        ``[]`` for a missing/malformed ``data``.
        """
        body = await self._signed_get_json(
            "/titles", {"keyword": query, "limit": limit, "page": 1}, ctx
        )
        return self._rows(body)

    async def _recent_titles(
        self, limit: int, ctx: SourceContext
    ) -> list[dict[str, Any]]:
        """GET ``/titles?order[chapter_updated_at]=desc&limit=`` → newest titles.

        The ``order[...]`` bracket param is still REQUIRED (a plain ``sort=`` is
        silently ignored); it travels as the SPA sends it — an ``order`` OBJECT that the
        signer's bundled axios serializes to ``order[chapter_updated_at]=desc`` (so the
        signed string matches what the API verifies). Returns ``[]`` for a malformed
        body.
        """
        body = await self._signed_get_json(
            "/titles", {"order": {"chapter_updated_at": "desc"}, "limit": limit}, ctx
        )
        return self._rows(body)

    async def _chapter_list(
        self, hid: str, lang: str, ctx: SourceContext
    ) -> tuple[list[dict[str, Any]], bool]:
        """GET the COMPLETE per-title chapter list, paginating past the 200-cap.

        ``GET /titles/{id}/chapters?language=&limit=200&page=&with_total=1`` →
        ``{data,meta}``. The endpoint caps ``limit`` at 200, so a long series has
        ``meta.last_page > 1``; for the COMPLETE list (source-onboarding completeness
        rule) the extra pages 2..last_page are fetched concurrently (bounded semaphore)
        and concatenated in page order — which preserves the endpoint's newest-first
        (number desc) ordering. If the API omits ``last_page`` but says ``has_more``,
        pages are walked sequentially.

        Returns ``(rows, complete)``. Both walks are bounded by ``_MAX_CHAPTER_PAGES``
        — a guard against a runaway ``last_page`` / a ``has_more`` that never clears,
        not a product limit. ``complete`` is ``False`` when that guard, rather than the
        feed's own end, stopped the walk (PR #384 review): the caller must not record
        the rows as the whole feed.
        """
        first_items, last_page, has_more = await self._chapters_page(hid, lang, 1, ctx)
        items = list(first_items)
        if last_page is None:
            page = 1
            while has_more and page < _MAX_CHAPTER_PAGES:
                page += 1
                page_items, _, has_more = await self._chapters_page(
                    hid, lang, page, ctx
                )
                if not page_items:
                    has_more = False  # an empty page IS the end of the feed
                    break
                items.extend(page_items)
            return items, self._feed_complete(hid, capped=has_more)
        if last_page <= 1:
            return items, True
        sem = asyncio.Semaphore(_CHAPTERS_FANOUT_CONCURRENCY)

        async def _page(page: int) -> list[dict[str, Any]]:
            async with sem:
                page_items, _, _ = await self._chapters_page(hid, lang, page, ctx)
            return page_items

        last = min(last_page, _MAX_CHAPTER_PAGES)
        rest = await asyncio.gather(*[_page(p) for p in range(2, last + 1)])
        for page_items in rest:
            items.extend(page_items)
        return items, self._feed_complete(hid, capped=last_page > _MAX_CHAPTER_PAGES)

    @staticmethod
    def _feed_complete(hid: str, *, capped: bool) -> bool:
        """``not capped``, logging the (never yet observed) runaway-cap stop."""
        if capped:
            _log.warning(
                "mangafire chapter feed for %s stopped at the %d-page safety cap; "
                "the list is INCOMPLETE and is not recorded as exhausted",
                hid,
                _MAX_CHAPTER_PAGES,
            )
        return not capped

    async def _chapters_page(
        self, hid: str, lang: str, page: int, ctx: SourceContext
    ) -> tuple[list[dict[str, Any]], int | None, bool]:
        """One chapters page → ``(rows, meta.last_page or None, meta.has_more)``."""
        body = await self._signed_get_json(
            f"/titles/{hid}/chapters",
            {
                "language": lang,
                "limit": _CHAPTER_PAGE_LIMIT,
                "page": page,
                "with_total": 1,
            },
            ctx,
        )
        meta = body.get("meta")
        meta = meta if isinstance(meta, dict) else {}
        last_page = self._parse_int(meta.get("last_page", meta.get("lastPage")))
        return self._rows(body), last_page, bool(meta.get("has_more"))

    async def _chapter_pages(self, chapter_id: str, ctx: SourceContext) -> list[Any]:
        """GET ``/chapters/{id}`` → the raw page list (``data.pages.items``).

        Also accepts the v1 shape (``data.pages`` as a bare list). Raises
        ``source_unavailable`` when the page list is missing or empty.
        """
        body = await self._signed_get_json(f"/chapters/{chapter_id}", {}, ctx)
        data = body.get("data")
        pages = data.get("pages") if isinstance(data, dict) else None
        if isinstance(pages, dict):
            pages = pages.get("items")
        if not isinstance(pages, list) or not pages:
            raise SourceError(
                "source_unavailable",
                f"no pages in mangafire chapter {chapter_id}",
            )
        return pages

    @classmethod
    def _filter_language(cls, languages: list[str] | None) -> str:
        """The single language threaded into the chapter-list URLs.

        MangaFire is multi-language and the chapter feed is language-scoped, so a
        search/recent request picks the first requested language (or the English
        default).
        """
        if languages:
            return languages[0]
        return _DEFAULT_LANGUAGE

    # ─────────────────────────── Release normalization ───────────────────────────

    def _to_release(
        self,
        hid: str,
        manga_title: str,
        lang: str,
        chapter: dict[str, Any],
        ctx: SourceContext,
    ) -> Release | None:
        """Mint one Release from a single chapter row (D-08).

        The chapter ``id`` is the resolve unit (the ``/chapters/{id}`` key) AND is
        folded into the guid tail so chapters with a blank ``number`` (ch_str ``"?"``)
        don't collide and get silently deduped by Mangarr (issue #219). The v2 row
        carries ``created_at`` (v1: ``createdAt``), both unix-epoch seconds.
        """
        chapter_id = chapter.get("id")
        if chapter_id is None:
            return None
        chapter_id = str(chapter_id)
        chapter_number = self._parse_decimal(chapter.get("number"))
        created = chapter.get("created_at", chapter.get("createdAt"))
        publish_date = _iso_from_epoch(created) or datetime.now(UTC).isoformat()
        ch_str = (
            format(chapter_number.normalize(), "f")
            if chapter_number is not None
            else "?"
        )
        title = self._build_title(manga_title, ch_str, lang)
        guid = f"mangafire:{hid}:ch-{ch_str}:{lang}:{chapter_id}"

        handle = ctx.handle_store.mint(
            ResolutionRecord(
                source_key=self.key,
                chapter_id=chapter_id,  # the chapter id (v2: hash key) resolves it
                language=lang,
                title=title,
                manga_title=manga_title,
                chapter_number=chapter_number,
                volume=None,
                scanlation_group=None,
                page_count=None,
            )
        )

        return Release(
            guid=guid,
            title=title,
            source_key=self.key,
            download_handle=handle,
            publish_date=publish_date,
            manga_title=manga_title,
            chapter_number=chapter_number,
            language=lang,
            scanlation_group=None,
            page_count=None,
            # v2 has ONE (hash) title key; the numeric ``mangafireTitleId`` is gone
            # with the v1 API (mangafire-vrf-signer-missing).
            ids={"mangafireHid": hid},
        )

    @staticmethod
    def _build_title(manga_title: str, chapter: str, lang: str) -> str:
        """Compose a MangaParser-parseable release title (REL-02, MangaDex shape)."""
        return " ".join([manga_title, "-", f"Chapter {chapter}", f"({lang})"])

    @staticmethod
    def _parse_decimal(raw: Any) -> Decimal | None:
        """Parse a chapter number to Decimal (SRCH-06 — preserves ``1.5``)."""
        if raw is None or raw == "":
            return None
        try:
            return Decimal(str(raw))
        except (InvalidOperation, ValueError):
            return None

    @staticmethod
    def _parse_int(raw: Any) -> int | None:
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
