"""Kagane source — a ``cloudflare`` Komga-derived JSON-REST source (SRC-01).

Kagane (``https://kagane.moe`` — moved 2026-11-01, 261101-plw) is a Next.js SPA whose
backend is a **Komga-fork JSON-REST API** SAME-ORIGIN at ``https://kagane.moe/api/v2/...``,
with page images served from a SEPARATE host (``https://kstatic.to``, the
response-provided ``cache_url``). It adds **zero networking glue** — every API call
is ``ctx.post_json_body`` / ``ctx.get_json`` (SRC-01/SRC-02) and page images ride the
solver router's ``fetch_images_in_webview`` (kagane-clearance-rejected); all
anti-bot/rate-limit/retry/clearance live in the framework.

Two-axis classification (recon 2026-06-09, see the quick-task RECON write-up):

* **Axis A (prep/antibot) = mangaball** — ``antibot = "cloudflare"`` +
  ``cloudflare_challenge_url = "https://kagane.moe/"`` with
  ``cloudflare_challenge_optional = True``: clearance is ON-DEMAND — attached if held,
  solved only on a real challenge. On 2026-11-01 (261101-plw) the kagane.moe API
  answered the deploy egress with no challenge; since ~2026-11-24 it CF-challenges it
  (``cf-mitigated: challenge``), so in practice the first call after a restart 403s,
  the android sidecar mints, and the held clearance rides every later call
  (kagane-clearance-rejected). NO browser-DOM read: the API is clean JSON over httpx
  with a sidecar-minted cf_clearance + its UA, and the integrity token is a normal
  server route.
* **Axis B (search topology) = atsumaru** — title→chapter fan-out: ``search/series``
  returns TITLES; the COMPLETE chapter list is a separate per-series cursor-paginated
  ``GET /api/v2/series/{id}/books`` feed (261101-plw). ``recent`` is a title-only feed
  with the newest chapter EMBEDDED (``latest_chapters``) → DIRECT mint (no fan-out).

ENDPOINT SHAPES (live-recon-pinned 2026-06-09, re-pinned 2026-11-01 for 261101-plw):

* base: ``https://kagane.moe`` — ``POST /api/integrity`` ``{}`` → ``{token}``.
* API (SAME-ORIGIN on ``https://kagane.moe``):
  - search: ``POST /api/v2/search/series?page=0&size=N`` (no ``sort`` ⇒ relevance),
    JSON body ``{"title": <query>, "content_rating": ["Safe", "Suggestive"]}`` →
    ``{content:[{series_id, title, alternate_titles, current_books, translated_language,
    latest_chapters:[{book_id, chapter_no, created_at, ...}]}]}`` — TITLE-ONLY.
  - recent: same endpoint, ``?sort=updated_at,desc``, body ``{"content_rating":[...]}``;
    each row's ``latest_chapters[0]`` mints a DIRECT release (the book_id is present).
  - chapter list: ``GET /api/v2/series/{series_id}/books?limit=500[&before=<cursor>]``
    → ``{items:[{book_id, chapter_no, volume_no, sort_no, page_count, groups:[{title}],
    created_at, ...}], next_cursor}`` — walked until ``next_cursor`` is null.
  - book token + manifest: ``POST /api/v2/books/{book_id}?intent=Read`` with the
    ``x-integrity-token`` header → ``{access_token, cache_url,
    manifest:{pages:[{page_id, ext, page_no, ...}]}}``.
* image: ``GET {cache_url}/api/v2/books/page/{book_id}/{page_id}.{ext}
  ?token={access_token}`` with ``Origin: https://kagane.moe`` (404 without it) →
  plaintext JPEG (pages are ``ext=jxl``; the plain ``page/`` namespace transcodes
  them — a ``.jpg`` suffix 404s on most books — and the packager names the CBZ
  entry from the JPEG magic bytes, not the URL suffix; ``decrypt_scheme = None``).
  Since ~2026-11-24 the CDN CF-blocks httpx from the deploy egress but serves the
  WebView, so pages load as CORS-mode WebView subresources from a kagane.moe-origin
  page (kagane-clearance-rejected).

guid (D-08): ``kagane:{series_id}:ch-{chapter_no}:{book_id}``. The
``ResolutionRecord.chapter_id`` is the bare ``book_id`` — ``fetch_manifest`` keys the
whole token flow on it alone (no composite needed).

Framework seam: ``search/series`` + ``integrity`` + book-token are JSON-body POSTs with
query params, and the book-token needs an ``x-integrity-token`` header — none of which
the form-encoded ``ctx.post_json`` supports. They ride the additive
``ctx.post_json_body(url, *, body, params, headers)`` seam (added with this source);
the source still adds ZERO networking glue.

Anti-bot caveat: CF clearance is on-demand (261101-plw) — the reactive D-35 solve
routes to the android WebView sidecar (``solver_engine = "android"``), whose
``SOLVER_ALLOWED_HOSTS`` must carry kagane.moe. kagane.moe binds cf_clearance to the
User-Agent the challenge ran under; the sidecar must render the challenge under the
same persona UA it returns (kagane-clearance-rejected — a raw-UA challenge yields a
cookie the gateway's replay 403s on every request).
"""

from __future__ import annotations

import asyncio
import posixpath
import re
from collections.abc import Coroutine
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
from cachetools import TTLCache

from ..framework.base import Source
from ..framework.enum_cache import Enumeration
from ..framework.errors import SourceError
from ..framework.relevance import _normalize, prune_candidates
from ..handles.store import ResolutionRecord
from ..models.search import Release

if TYPE_CHECKING:
    from ..framework.context import SourceContext
    from ..models.search import SearchRequest

# 261101-plw: the old host went NXDOMAIN 2026-11-01 and the site moved to kagane.moe
# (kagane.net 301s there). The data API is still SAME-ORIGIN
# (``kagane.moe/api/v2/...``); page images are still on ``kstatic.to``.
_API_BASE = "https://kagane.moe"

# Search/recent request body: the keyword rides ``title`` (NOT ``keyword`` — that field
# is a no-op, falsified live). ``content_rating`` mirrors the site's own default so
# suggestive titles are not silently dropped (comix uses the same widening).
_CONTENT_RATING = ["Safe", "Suggestive"]
# search() page size pulled from the site's own relevance call (?size=99).
_SEARCH_PAGE_SIZE = 30

# search() deep-enumerates at most this many relevance-pruned title candidates (mirrors
# atsumaru/mangaball GAP-1). Each candidate is a full series-detail fan-out.
_DEFAULT_TITLE_CANDIDATES = 5
# Bounds the per-candidate series-detail fan-out in search() (mirrors atsumaru): at most
# this many chapter-list fetches run concurrently.
_CHAPTERS_FANOUT_CONCURRENCY = 6
# recent() reads one search/series page (newest-first) and mints DIRECT from each row's
# embedded ``latest_chapters`` — no per-title fan-out — so the only bound is the page
# size; cap it so a single recent poll stays cheap.
_RECENT_PAGE_SIZE = 50
# 261101-plw: the ``/books`` feed server-caps ``limit`` at 500 per page.
_BOOKS_PAGE_LIMIT = 500

# kagane-clearance-rejected: page images are fetched as WebView subresources on
# kagane's own android lane (mangaball's 261003-mangaball-webview-images mechanism),
# NOT over httpx. Since ~2026-11-24 the kstatic.to CDN answers every httpx request
# from the deploy egress with a Cloudflare "Attention Required!" block page (403),
# while the WebView on the SAME IP is served plaintext JPEG — a client-fingerprint
# gate, not an IP one. The CDN also 404s ``{"error": -7}`` without
# ``Origin: https://kagane.moe`` (261101-plw), so the images load in CORS mode
# (``cors=True``) from a kagane.moe-origin parking page.
# ``/cdn-cgi/trace`` is Cloudflare's own tiny text endpoint on the kagane.moe zone:
# never challenged, and (unlike the Next.js pages) it does not replace the WebView
# target and drop the CDP socket.
_WEBVIEW_PAGE_URL = "https://kagane.moe/cdn-cgi/trace"
# Pages per ``/fetch-images`` call. A page is ~1.2-1.7 MB of JPEG, so a call's
# base64 JSON reply stays ~20 MB; each call re-loads the parking page (~1 s).
_WEBVIEW_FETCH_CHUNK = 10
# Page bytes prefetched by ``fetch_manifest``, popped by ``fetch_image``. Bounded by
# BYTES (``getsizeof=len``), not entry count: ~2 concurrent chapters fit; an evicted
# page falls back to a single-URL WebView refetch.
_WEBVIEW_STASH_BYTES = 256 * 1024 * 1024
_webview_image_stash: TTLCache[str, bytes] = TTLCache(
    maxsize=_WEBVIEW_STASH_BYTES, ttl=900, getsizeof=len
)

# SSRF allowlist for the EXTRACTED page-image URLs (T-v7n-02, CLAUDE.md). The CDN host
# is the response-provided ``cache_url`` (``kstatic.to``, live); the path namespace is
# ``/api/v2/books/page/`` and the extension is an image one. Host + namespace +
# extension are the stable invariants — the per-page ``{page_id}`` filename is NOT
# over-pinned beyond the extension. ``*.kagane.moe`` is allowed too in case
# ``cache_url`` moves onto a kagane subdomain (261101-plw: replaces the dead old host's
# suffix).
_KAGANE_IMAGE_HOSTS = frozenset({"kstatic.to", "www.kstatic.to"})
_KAGANE_IMG_PATH_RE = re.compile(
    r"^/api/v2/books/page/[A-Za-z0-9_./-]+\.(jxl|jpg|jpeg|png|webp|avif|gif)$",
    re.IGNORECASE,
)


def _iso_or_none(raw: Any) -> str | None:
    """Normalize a Kagane timestamp → RFC3339 ``date-time`` (or ``None``).

    Kagane rows carry already-RFC3339 strings (``2026-03-07T14:27:20.534756Z`` /
    ``…+00:00``); normalize defensively to an aware-UTC ISO string. Returns ``None`` for
    a missing/unparseable value so the caller can fall back to "now".
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _is_allowed_image_url(url: str) -> bool:
    """True if ``url`` is a Kagane page-image URL (SSRF allowlist, T-v7n-02).

    Belt-and-suspenders defence on every extracted manifest URL before the framework
    fetches it: ``https`` + host ``kstatic.to`` (or any ``*.kagane.moe``) + the
    ``/api/v2/books/page/`` namespace + an image extension. Rejects non-HTTPS, off-host,
    off-namespace, and traversal URLs. Validates the ``posixpath.normpath``-resolved
    path (httpx normalizes ``..`` first) and rejects any literal ``..`` segment.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return False
    if not (host in _KAGANE_IMAGE_HOSTS or host.endswith(".kagane.moe")):
        return False
    if ".." in parsed.path.split("/"):
        return False
    norm_path = posixpath.normpath(parsed.path)
    return bool(_KAGANE_IMG_PATH_RE.match(norm_path))


class KaganeSource(Source):
    """Kagane (kagane.moe) — on-demand cloudflare, Komga-fork JSON-REST, title fan-out.

    A clean-JSON source: ``search/series`` is title-only so ``search`` deep-enumerates
    each candidate's complete cursor-paginated ``/books`` feed (atsumaru fan-out shape),
    and the download path mints a per-book DRM token (integrity → book-token → page URL)
    entirely through ``ctx`` (zero networking glue; module docstring, 261101-plw).
    """

    key = "kagane"
    name = "Kagane"
    base_url = "https://kagane.moe"
    # Title-search only — Kagane exposes no external metadata-id namespace to mint on.
    id_types: list[str] = []
    # Predominantly English-translated aggregator; per-series ``translated_language``
    # gates the language filter (see :meth:`_language_wanted`).
    languages = ["en"]
    # PROBE-MEASURED (2026-06-25, scripts/probe_rate_limits.py via residential proxies +
    # the deploy android-solver) — the two paths throttle DIFFERENTLY, so 260625-rom
    # splits them into two independent buckets (SRC-03 / D-30):
    #   * SEARCH path — ``POST /api/v2/search/series`` + the chapter-list
    #     ``GET /api/v2/series/{id}/books`` (261101-plw) — is latency-bound with NO
    #     hard throttle (clean ≥120/min). ⇒ ``rate_limit_per_minute = 60`` (safely
    #     under the clean ceiling).
    #   * DOWNLOAD/token path — ``POST /api/integrity`` → ``POST /api/v2/books/{id}``
    #     (inside ``fetch_manifest``) — HARD-blocks ~30/min with ``Retry-After``. ⇒
    #     ``download_rate_limit_per_minute = 24`` (~80% of the 30/min block) on the
    #     SEPARATE download bucket (both POSTs tagged ``bucket="download"``).
    #   * image bytes stay limiter-exempt (no limiter at all).
    # WHY the split is clean: the chapter list is part of SEARCH (``GET .../books``),
    # NOT the token path — so a download flood draining the 24/min token bucket can no
    # longer starve interactive search into 30s timeouts (the old single 24/min bucket
    # gated BOTH and let downloads exhaust the search budget).
    rate_limit_per_minute = 60
    download_rate_limit_per_minute = 24
    # D-30: the token path's tight 30/min bucket is the bottleneck (each job mints 2
    # token calls). 2 keeps concurrent jobs comfortably under it (the limiter paces the
    # 4 token calls of 2 jobs across the budget); image fetch is exempt. The job manager
    # clamps this to the global max_concurrent_chapters (8).
    max_concurrent_jobs = 2
    antibot = "cloudflare"
    cloudflare_challenge_url = "https://kagane.moe/"
    # Phase 10 (SRC-02): route clearance to the Android-WebView solver sidecar, NOT
    # the desktop Patchright solver. kagane (on its old host) gated
    # ``POST /api/integrity`` behind the same strict Cloudflare Turnstile that desktop
    # automation cannot clear from Linux (resolved debug
    # ``mangadot-cf-linux-fingerprint``); the real Android WebView
    # clears it. This one-line attr is the only per-source code the engine switch needs.
    solver_engine = "android"
    # On-demand clearance (261101-plw): on 2026-11-01 the kagane.moe API answered the
    # deploy egress with no challenge, so clearance is LAZY — held clearance is
    # attached if present and a real solve only fires on an actual challenge response
    # (D-35 reconcile) — so kagane never blocks on an android solve that cannot mint
    # while no challenge is firing (mangaball precedent). Since ~2026-11-24 the API
    # DOES challenge the deploy egress; lazy still holds (one reactive solve, then the
    # held clearance rides every call) — kagane-clearance-rejected.
    cloudflare_challenge_optional = True
    decrypt_scheme = None
    session_prep = None
    supports_search = True
    supports_recent = True

    # ─────────────────────────────── search ──────────────────────────────────

    async def search(self, req: SearchRequest, ctx: SourceContext) -> list[Release]:
        """Keyword search → per-chapter Releases (SRCH-01..07, D-08).

        Two-call live flow (atsumaru fan-out): ``POST /api/v2/search/series`` is
        TITLE-ONLY, so ``search`` deep-enumerates the first
        ``_DEFAULT_TITLE_CANDIDATES`` (relevance-pruned) candidates via a per-series
        cursor walk of ``GET /api/v2/series/{id}/books`` (261101-plw). Each candidate's
        COMPLETE ``/books`` feed is
        filtered by :meth:`chapter_matches`, ordered newest-first, sliced to
        ``req.limit``, and ONLY THEN minted (GAP-2). ZERO glue — both calls are ``ctx``.
        """

        async def _resolve_fn() -> list[dict[str, Any]]:
            body = await ctx.post_json_body(
                f"{_API_BASE}/api/v2/search/series",
                body={"title": req.query or "", "content_rating": _CONTENT_RATING},
                params={"page": 0, "size": _SEARCH_PAGE_SIZE},
            )
            content = body.get("content")
            # kagane-clearance-rejected: drop unwanted-language editions BEFORE the
            # relevance cap — kagane lists one series row per translation, and for
            # "Chainsaw Man" nine same-titled foreign editions out-rank the English
            # one (row 10), so capping first kept five foreign rows and returned
            # nothing. Safe under the resolve cache: its key carries the languages.
            rows = [
                r
                for r in (content or [])
                if isinstance(r, dict) and self._language_wanted(req.languages, r)
            ]
            return prune_candidates(
                rows,
                req.query or "",
                keys=lambda d: [d.get("title"), *_alternate_titles(d)],
                cap=_DEFAULT_TITLE_CANDIDATES,
            )

        # Layer 1 (D-01): cache the title→pruned-candidate resolution.
        candidates: list[dict[str, Any]] = await ctx.cached_resolve(
            ctx.cached_resolve_key(_normalize(req.query or ""), req.languages or []),
            _resolve_fn,
        )
        # Drop candidates whose translated language the caller excluded (cheap
        # pre-filter so a discarded language costs no series-detail fan-out call).
        # Already applied inside ``_resolve_fn``; kept as a guard for a resolution
        # cached by an older build.
        candidates = [c for c in candidates if self._language_wanted(req.languages, c)]
        ctx.candidates_enumerated = len(candidates)
        per_candidate_limit = req.limit or 50
        sem = asyncio.Semaphore(_CHAPTERS_FANOUT_CONCURRENCY)

        async def _fetch_candidate(series: dict[str, Any]) -> list[Release]:
            series_id = str(series["series_id"])

            async def _enum_fn() -> Enumeration:
                # Semaphore + GET INSIDE the cached fn so a HIT takes no slot/token.
                # 261101-plw: walk the ``/books`` cursor feed via ``before`` until
                # ``next_cursor`` is null; a repeated cursor or an empty page also
                # stops the walk (T-plw-02 loop guard).
                rows: list[dict[str, Any]] = []
                cursor: str | None = None
                async with sem:
                    while True:
                        params: dict[str, Any] = {"limit": _BOOKS_PAGE_LIMIT}
                        if cursor is not None:
                            params["before"] = cursor
                        page = await ctx.get_json(
                            f"{_API_BASE}/api/v2/series/{series_id}/books", **params
                        )
                        items = page.get("items")
                        page_rows = [
                            b
                            for b in (items if isinstance(items, list) else [])
                            if isinstance(b, dict)
                        ]
                        rows.extend(page_rows)
                        nxt = page.get("next_cursor")
                        if not (isinstance(nxt, str) and nxt) or nxt == cursor:
                            break
                        if not page_rows:
                            break
                        cursor = nxt
                return Enumeration(
                    items=rows,
                    chapter_numbers=tuple(
                        d
                        for b in rows
                        if (d := self._parse_decimal(b.get("chapter_no"))) is not None
                    ),
                    # the cursor walk ends only at a null ``next_cursor`` →
                    # the list is complete (261101-plw)
                    exhausted=True,
                    requested_limit=per_candidate_limit,
                )

            enum = await ctx.cached_enumerate(
                ctx.cached_enumerate_key(series_id, []), _enum_fn
            )
            return self._books_to_releases(
                enum.items, series, per_candidate_limit, ctx, req
            )

        tasks: list[Coroutine[Any, Any, list[Release]]] = []
        for series in candidates:
            if series.get("series_id"):
                tasks.append(_fetch_candidate(series))

        results = await asyncio.gather(*tasks)
        releases: list[Release] = []
        for chunk in results:
            releases.extend(chunk)
        return releases

    def _books_to_releases(
        self,
        books: list[Any],
        series: dict[str, Any],
        limit: int,
        ctx: SourceContext,
        req: SearchRequest,
    ) -> list[Release]:
        """Walk one series' ``/books`` feed items → per-chapter Releases (GAP-2).

        Filtered by :meth:`chapter_matches`, ordered NEWEST-FIRST by ``sort_no`` (the
        monotonic chapter ordinal), sliced to ``limit``, THEN minted — so the handle
        count per candidate is bounded by ``limit`` (store-cap safety).
        """
        rows: list[tuple[float, dict[str, Any]]] = []
        for book in books:
            if not isinstance(book, dict) or not book.get("book_id"):
                continue
            number = self._parse_decimal(book.get("chapter_no"))
            if not self.chapter_matches(req, number):
                continue
            rows.append((self._parse_float(book.get("sort_no")), book))
        rows.sort(key=lambda row: row[0], reverse=True)  # newest-first
        releases: list[Release] = []
        for _sort, book in rows[:limit]:  # mint AFTER slice (GAP-2)
            rel = self._to_release(series, book, ctx)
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
        """Newest-updated series → DIRECT newest-chapter releases (RCNT-01/02).

        ONE call: ``POST /api/v2/search/series?sort=updated_at,desc`` returns
        newest-first series rows, each EMBEDDING ``latest_chapters`` (the newest chapter
        carries a stable ``book_id``), so recent mints a DIRECT release per row with no
        per-series fan-out (``1`` call total). The route applies the authoritative
        newest-first sort + ``since`` cut (IN-01). Zero glue (SRC-02).
        """
        body = await ctx.post_json_body(
            f"{_API_BASE}/api/v2/search/series",
            body={"content_rating": _CONTENT_RATING},
            params={"page": 0, "size": _RECENT_PAGE_SIZE, "sort": "updated_at,desc"},
        )
        content = body.get("content")
        rows = [r for r in (content or []) if isinstance(r, dict)]
        releases: list[Release] = []
        for series in rows:
            if not self._language_wanted(languages, series):
                continue
            latest = series.get("latest_chapters")
            newest = next(
                (
                    c
                    for c in (latest if isinstance(latest, list) else [])
                    if isinstance(c, dict) and c.get("book_id")
                ),
                None,
            )
            if newest is None:
                continue
            rel = self._to_release(series, newest, ctx)
            if rel is not None:
                releases.append(rel)
        return releases

    # ─────────────────────── R6 fetch/package hooks (PKG-01/02) ────────────────

    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        """Resolve a ``book_id`` → ordered page URLs via the token flow (PKG-01).

        Two ``ctx`` calls (zero glue): (1) mint an integrity token on
        ``kagane.moe/api/integrity``; (2) POST it as ``x-integrity-token`` to the
        same-origin book-token endpoint with ``intent=Read`` (261101-plw) →
        ``{access_token, cache_url, manifest.pages}``;
        (3) EXTRACT each page URL by joining the server-provided ``cache_url`` (never a
        reconstructed host) + the page path + the ``access_token`` query. Every URL is
        SSRF-allowlisted (T-v7n-02). The extracted count is guarded against the
        chapter's declared ``page_count`` when known (``ctx.expected_pages``).
        (4) Prefetch the pages through the WebView into the stash ``fetch_image``
        reads (kagane-clearance-rejected).
        """
        book_id = chapter_id
        if not book_id:
            raise SourceError("source_unavailable", "empty kagane chapter id")

        # 1. integrity token (cf_clearance attached by the framework when held).
        integ = await ctx.post_json_body(
            f"{self.base_url}/api/integrity", body={}, bucket="download"
        )
        token = integ.get("token")
        if not isinstance(token, str) or not token:
            raise SourceError(
                "source_unavailable", "kagane integrity mint returned no token"
            )

        # 2. book token + page manifest (open host, integrity-header gated).
        book = await ctx.post_json_body(
            f"{_API_BASE}/api/v2/books/{book_id}",
            body={},
            # replaces the retired datasaver param (261101-plw)
            params={"intent": "Read"},
            headers={"x-integrity-token": token},
            bucket="download",
        )
        access_token = book.get("access_token")
        cache_url = book.get("cache_url")
        manifest = book.get("manifest")
        pages = manifest.get("pages") if isinstance(manifest, dict) else None
        if not (isinstance(access_token, str) and access_token):
            raise SourceError(
                "source_unavailable", f"no access_token for book {book_id}"
            )
        if not (isinstance(cache_url, str) and cache_url):
            raise SourceError("source_unavailable", f"no cache_url for book {book_id}")
        if not isinstance(pages, list) or not pages:
            raise SourceError("source_unavailable", f"no pages for book {book_id}")

        # 3. EXTRACT + order + allowlist the page URLs.
        ordered: list[dict[str, Any]] = sorted(
            (p for p in pages if isinstance(p, dict)),
            key=lambda p: self._parse_float(p.get("page_no")),
        )
        urls: list[str] = []
        base = cache_url.rstrip("/")
        for page in ordered:
            page_id = page.get("page_id")
            ext = page.get("ext")
            if not (
                isinstance(page_id, str) and page_id and isinstance(ext, str) and ext
            ):
                raise SourceError(
                    "source_unavailable",
                    f"book {book_id} page missing page_id/ext",
                )
            # 261101-plw: keep the manifest's own ``ext`` (``jxl``) — the plain
            # ``page/`` namespace transcodes it to JPEG (``page/original/`` would serve
            # raw JXL Pillow cannot validate), and a substituted ``.jpg`` suffix 404s
            # ("Page not found") on most books. The packager names the CBZ entry from
            # the bytes' magic, not this suffix (``package._sniff_ext``).
            path = f"{base}/api/v2/books/page/{book_id}/{page_id}.{ext}"
            url = f"{path}?token={access_token}"
            if not _is_allowed_image_url(url):
                raise SourceError(
                    "source_unavailable",
                    f"page URL failed the SSRF allowlist: {path}",
                )
            urls.append(url)
        if ctx.expected_pages is not None and len(urls) != ctx.expected_pages:
            raise SourceError(
                "source_unavailable",
                f"manifest integrity: extracted {len(urls)} pages, "
                f"chapter declares {ctx.expected_pages}",
            )
        # 4. kagane-clearance-rejected: prefetch every page through the WebView in
        # chunks and stash the bytes for ``fetch_image`` (a ``None`` = that page
        # failed; it is retried singly there).
        #
        # PR #384 review (round 3): the stash is process-wide and keyed by the
        # token-bearing URL. If a later chunk fails (or the job is cancelled) the
        # manifest is never returned, so nothing would ever pop the earlier chunks —
        # they sat there until the TTL / byte cap. Release exactly what THIS prefetch
        # put in (identity-checked, so an entry another in-flight job for the same
        # chapter stored under the same URL is left alone).
        stashed: dict[str, bytes] = {}
        try:
            for i in range(0, len(urls), _WEBVIEW_FETCH_CHUNK):
                chunk = urls[i : i + _WEBVIEW_FETCH_CHUNK]
                for url, data in zip(
                    chunk, await self._webview_fetch(ctx, chunk), strict=True
                ):
                    if data is not None:
                        _webview_image_stash[url] = data
                        stashed[url] = data
        except BaseException:
            for url, data in stashed.items():
                if _webview_image_stash.get(url) is data:
                    _webview_image_stash.pop(url, None)
            raise
        return urls

    async def _webview_fetch(
        self, ctx: SourceContext, urls: list[str]
    ) -> list[bytes | None]:
        """CORS-mode WebView subresource fetch of ``urls`` (kagane-clearance-rejected).

        Rides the solver router to kagane's own android lane (mangaball's
        ``_webview_fetch`` shape, Refs #378); a sidecar/transport failure surfaces as
        ``source_unavailable``. Error text never carries a URL (the query holds the
        per-book CDN token).
        """
        solver = getattr(ctx, "_solver", None)
        if solver is None or not hasattr(solver, "fetch_images_in_webview"):
            raise SourceError(
                "source_unavailable", "kagane page images need the android solver"
            )
        try:
            return list(
                await solver.fetch_images_in_webview(
                    self.key, _WEBVIEW_PAGE_URL, urls, cors=True
                )
            )
        except (httpx.HTTPError, RuntimeError) as exc:
            raise SourceError(
                "source_unavailable",
                f"webview image fetch failed: {type(exc).__name__}",
            ) from exc

    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        """Return one page image's raw bytes (PKG-02).

        kagane-clearance-rejected: served from the ``fetch_manifest`` WebView stash; a
        miss (failed page, eviction, restart, or the engine's Pillow-invalid refetch)
        re-fetches that one URL through the WebView. The CDN serves plaintext JPEG for
        the ``.jxl`` page path (no decrypt). Bounded by the per-job semaphore, not the
        API limiter.
        """
        data = _webview_image_stash.pop(url, None)
        if data is None:
            data = (await self._webview_fetch(ctx, [url]))[0]
        if data is None:
            raise SourceError(
                "source_unavailable",
                f"webview image fetch failed for {urlparse(url).hostname}",
            )
        return data

    # ─────────────────────────── Release normalization ───────────────────────────

    def _to_release(
        self,
        series: dict[str, Any],
        book: dict[str, Any],
        ctx: SourceContext,
    ) -> Release | None:
        """Mint one Release from a series row + a book/chapter row (D-08).

        ``book`` is a ``/books`` feed item (search — has ``page_count``/``groups``) OR a
        ``latest_chapters`` row (recent — no page_count/groups); both carry ``book_id``,
        ``chapter_no``, ``volume_no``.
        """
        book_id = book.get("book_id")
        if not book_id:
            return None
        book_id = str(book_id)
        series_id = str(series.get("series_id"))
        manga_title = str(series.get("title") or "Unknown")
        language = str(series.get("translated_language") or "en")
        chapter_number = self._parse_decimal(book.get("chapter_no"))
        page_count = self._parse_int(book.get("page_count"))
        # REL-03: display-only votes from the Komga-fork per-chapter view
        # counter (unit = views). None for recent-feed ``latest_chapters`` rows
        # which lack the field (correct/desired — _parse_int is None-safe). NOT
        # added to the minted ResolutionRecord (display-only).
        votes = self._parse_int(book.get("views"))
        group = _first_group(book)
        publish_date = (
            _iso_or_none(book.get("became_visible_at"))
            or _iso_or_none(book.get("available_at"))
            or _iso_or_none(book.get("created_at"))
            or datetime.now(UTC).isoformat()
        )

        ch_str = (
            format(chapter_number.normalize(), "f")
            if chapter_number is not None
            else "?"
        )
        title = self._build_title(manga_title, ch_str, language, group=group)
        guid = f"kagane:{series_id}:ch-{ch_str}:{book_id}"

        handle = ctx.handle_store.mint(
            ResolutionRecord(
                source_key=self.key,
                # fetch_manifest keys the whole token flow on the bare book_id.
                chapter_id=book_id,
                language=language,
                title=title,
                manga_title=manga_title,
                chapter_number=chapter_number,
                volume=self._parse_int(book.get("volume_no")),
                scanlation_group=group,
                page_count=page_count,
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
            language=language,
            scanlation_group=group,
            page_count=page_count,
            votes=votes,
            ids={"kaganeSeriesId": series_id, "kaganeBookId": book_id},
        )

    @classmethod
    def _language_wanted(
        cls, languages: list[str] | None, series: dict[str, Any]
    ) -> bool:
        """True unless the caller's language filter excludes this series' language.

        An unset filter passes through. Otherwise the series' ``translated_language``
        (default ``en``) must be among the requested languages.
        """
        if not languages:
            return True
        lang = str(series.get("translated_language") or "en")
        return lang in languages

    @staticmethod
    def _build_title(
        manga_title: str, chapter: str, language: str, *, group: str | None = None
    ) -> str:
        """Compose a MangaParser-parseable release title (REL-02), MangaDex shape."""
        parts = [manga_title, "-", f"Chapter {chapter}", f"({language})"]
        if group:
            parts.append(f"[{group}]")
        return " ".join(parts)

    @staticmethod
    def _parse_decimal(raw: Any) -> Decimal | None:
        """Parse a chapter/volume number to Decimal (SRCH-06 — preserves ``1.5``)."""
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

    @staticmethod
    def _parse_float(raw: Any) -> float:
        """Parse a sort/page ordinal to float; unparseable → 0.0 (stable ordering)."""
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0


def _alternate_titles(series: dict[str, Any]) -> list[str]:
    """Extract a series row's ``alternate_titles`` as a flat list of strings (#139)."""
    raw = series.get("alternate_titles")
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, str) and s.strip()]
    return []


def _first_group(book: dict[str, Any]) -> str | None:
    """First scanlation group NAME from a book row's ``groups`` (advisory, REL-03)."""
    groups = book.get("groups")
    for g in groups if isinstance(groups, list) else []:
        if isinstance(g, dict) and (name := g.get("title")):
            return str(name)
    return None
