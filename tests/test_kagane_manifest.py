"""Unit tests for ``KaganeSource.fetch_manifest`` — the 3-call token flow + SSRF.

``fetch_manifest(book_id)`` (live recon 2026-06-09):

1. ``POST https://kagane.moe/api/integrity`` ``{}`` → ``{token}`` (cf_clearance attached
   by the framework when held — on-demand since 261101-plw).
2. ``POST https://kagane.moe/api/v2/books/{book_id}?intent=Read`` with the
   ``x-integrity-token`` header → ``{access_token, cache_url, manifest:{pages:[{page_id,
   ext, page_no}]}}``.
3. EXTRACT each page URL by joining the server-provided ``cache_url`` + the page path +
   the ``access_token`` query, ordered by ``page_no``, SSRF-allowlisted, and guarded
   against ``ctx.expected_pages``. A ``jxl`` page keeps its ``.jxl`` suffix (the CDN
   transcodes to JPEG on the wire; the packager names the entry from the bytes —
   261101-plw).

4. kagane-clearance-rejected: the pages are prefetched as CORS-mode WebView
   subresources (the kstatic.to CDN CF-blocks httpx from the deploy egress and 404s
   without ``Origin: https://kagane.moe``) and ``fetch_image`` serves them from the
   stash — never over httpx.

No network: a fake ``SourceContext`` returns canned integrity + book-token bodies via
``post_json_body`` and records params/headers; a fake solver stands in for the router's
``fetch_images_in_webview``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from manga_gateway.framework.errors import SourceError
from manga_gateway.sources import kagane
from manga_gateway.sources.kagane import KaganeSource

_INTEGRITY = "https://kagane.moe/api/integrity"
_BOOKS = "https://kagane.moe/api/v2/books"
_CACHE = "https://kstatic.to"
_WEBVIEW_PAGE = "https://kagane.moe/cdn-cgi/trace"


@pytest.fixture(autouse=True)
def _clear_webview_stash() -> Iterator[None]:
    kagane._webview_image_stash.clear()
    yield
    kagane._webview_image_stash.clear()


class _FakeWebviewSolver:
    """Records ``fetch_images_in_webview`` calls; scripted bytes or exception."""

    def __init__(
        self,
        data: dict[str, bytes | None] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.data = data
        self.error = error
        self.calls: list[tuple[str, str, list[str], bool]] = []

    async def fetch_images_in_webview(
        self,
        source_key: str,
        page_url: str,
        urls: list[str],
        *,
        timeout: float | None = None,  # noqa: ASYNC109 — mirrors the router kwarg
        cors: bool = False,
    ) -> list[bytes | None]:
        self.calls.append((source_key, page_url, list(urls), cors))
        if self.error is not None:
            raise self.error
        if self.data is None:
            return [f"img:{u.rsplit('/', 1)[-1]}".encode() for u in urls]
        return [self.data.get(u) for u in urls]


class _FakeCtxForManifest:
    def __init__(
        self,
        *,
        cache_url: str = _CACHE,
        access_token: str = "drmtok",
        pages: list[dict[str, Any]] | None = None,
        expected_pages: int | None = None,
        book_overrides: dict[str, Any] | None = None,
        solver: object | None = None,
        no_solver: bool = False,
    ) -> None:
        if not no_solver:
            self._solver = solver if solver is not None else _FakeWebviewSolver()
        self._cache_url = cache_url
        self._access_token = access_token
        self._pages = (
            pages
            if pages is not None
            else [
                {"page_id": "p2", "ext": "jxl", "page_no": 2},
                {"page_id": "p1", "ext": "jxl", "page_no": 1},
            ]
        )
        self._book_overrides = book_overrides
        self.expected_pages = expected_pages
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post_json_body(
        self,
        url: str,
        *,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        bucket: str = "default",
    ) -> dict[str, Any]:
        self.calls.append(
            (
                url,
                {
                    "body": body,
                    "params": params,
                    "headers": headers,
                    "bucket": bucket,
                },
            )
        )
        if url == _INTEGRITY:
            return {"token": "integ-jwt"}
        if url.startswith(f"{_BOOKS}/"):
            if self._book_overrides is not None:
                return self._book_overrides
            return {
                "access_token": self._access_token,
                "cache_url": self._cache_url,
                "manifest": {"pages": self._pages},
            }
        raise AssertionError(f"unexpected post_json_body url: {url}")

    async def get_bytes_plain_with_headers(
        self, url: str, *, extra_headers: dict[str, str] | None = None
    ) -> tuple[bytes, httpx.Headers]:
        self.calls.append((url, {"extra_headers": extra_headers}))
        return b"jpegbytes", httpx.Headers()


@pytest.mark.asyncio
async def test_fetch_manifest_three_calls_ordered_urls() -> None:
    ctx = _FakeCtxForManifest()
    urls = await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    # Ordered by page_no (p1 then p2 despite reversed input).
    assert urls == [
        f"{_CACHE}/api/v2/books/page/bookX/p1.jxl?token=drmtok",
        f"{_CACHE}/api/v2/books/page/bookX/p2.jxl?token=drmtok",
    ]
    # Exactly two ctx HTTP calls — the page bytes ride the WebView solver, never
    # httpx — so a future unintended extra HTTP call in the happy path fails this test.
    assert len(ctx.calls) == 2
    # integrity first, then the book-token POST.
    assert ctx.calls[0][0] == _INTEGRITY
    book_url, book_call = ctx.calls[1]
    assert book_url == f"{_BOOKS}/bookX"
    assert book_call["headers"] == {"x-integrity-token": "integ-jwt"}
    assert book_call["params"] == {"intent": "Read"}


@pytest.mark.asyncio
async def test_fetch_manifest_both_token_posts_use_download_bucket() -> None:
    # 260625-rom / SRC-03: both token POSTs (integrity + book-token) must acquire the
    # SEPARATE download limiter so a download flood cannot starve interactive search.
    ctx = _FakeCtxForManifest()
    await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert len(ctx.calls) == 2
    integ_url, integ_call = ctx.calls[0]
    book_url, book_call = ctx.calls[1]
    assert integ_url == _INTEGRITY
    assert book_url == f"{_BOOKS}/bookX"
    # The proof fetch_manifest tags BOTH POSTs onto the download bucket.
    assert integ_call["bucket"] == "download"
    assert book_call["bucket"] == "download"


@pytest.mark.asyncio
async def test_fetch_manifest_empty_book_id_raises() -> None:
    ctx = _FakeCtxForManifest()
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_no_token_raises() -> None:
    ctx = _FakeCtxForManifest(access_token="")
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_no_pages_raises() -> None:
    ctx = _FakeCtxForManifest(
        book_overrides={
            "access_token": "t",
            "cache_url": _CACHE,
            "manifest": {"pages": []},
        }
    )
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_off_host_cache_url_raises_ssrf() -> None:
    ctx = _FakeCtxForManifest(cache_url="https://evil.com")
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_non_https_cache_url_raises_ssrf() -> None:
    ctx = _FakeCtxForManifest(cache_url="http://kstatic.to")
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_subdomain_cache_url_allowed() -> None:
    ctx = _FakeCtxForManifest(cache_url="https://cdn.kagane.moe")
    urls = await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert all(u.startswith("https://cdn.kagane.moe/api/v2/books/page/") for u in urls)


@pytest.mark.asyncio
async def test_fetch_manifest_ext_preserved() -> None:
    """261101-plw: the manifest ``ext`` is kept verbatim (no jxl→jpg substitution)."""
    ctx = _FakeCtxForManifest(pages=[{"page_id": "p1", "ext": "png", "page_no": 1}])
    urls = await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert urls == [f"{_CACHE}/api/v2/books/page/bookX/p1.png?token=drmtok"]


def _pages(n: int) -> list[dict[str, Any]]:
    return [
        {"page_id": f"p{i:02d}", "ext": "jxl", "page_no": i} for i in range(1, n + 1)
    ]


@pytest.mark.asyncio
async def test_fetch_manifest_prefetches_pages_via_cors_webview_in_chunks() -> None:
    """kagane-clearance-rejected: every page loads through kagane's WebView lane.

    CORS mode (the CDN 404s without ``Origin: https://kagane.moe``) from the
    kagane.moe-origin parking page, in chunks of ``_WEBVIEW_FETCH_CHUNK``, in page
    order — and never through httpx (the CDN CF-blocks it from the deploy egress).
    """
    solver = _FakeWebviewSolver()
    ctx = _FakeCtxForManifest(pages=_pages(23), solver=solver)
    urls = await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert len(urls) == 23
    assert [c[2] for c in solver.calls] == [urls[0:10], urls[10:20], urls[20:23]]
    assert {(c[0], c[1], c[3]) for c in solver.calls} == {
        ("kagane", _WEBVIEW_PAGE, True)
    }
    assert all(not u.startswith(_CACHE) for u, _ in ctx.calls)  # no httpx image GET
    assert set(kagane._webview_image_stash) == set(urls)


@pytest.mark.asyncio
async def test_fetch_image_serves_the_stash_then_refetches_singly() -> None:
    solver = _FakeWebviewSolver()
    ctx = _FakeCtxForManifest(solver=solver)
    src = KaganeSource()
    urls = await src.fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert len(solver.calls) == 1

    assert await src.fetch_image(urls[0], ctx) == b"img:p1.jxl?token=drmtok"  # type: ignore[arg-type]
    assert len(solver.calls) == 1  # stash hit — no WebView call
    # Already popped (e.g. the engine's Pillow-invalid refetch) → one single-URL
    # CORS-mode WebView fetch.
    assert await src.fetch_image(urls[0], ctx) == b"img:p1.jxl?token=drmtok"  # type: ignore[arg-type]
    assert solver.calls[-1] == ("kagane", _WEBVIEW_PAGE, [urls[0]], True)
    assert all(not u.startswith(_CACHE) for u, _ in ctx.calls)


@pytest.mark.asyncio
async def test_failed_page_is_not_stashed_and_raises_without_the_token() -> None:
    url_p1 = f"{_CACHE}/api/v2/books/page/bookX/p1.jxl?token=drmtok"
    url_p2 = f"{_CACHE}/api/v2/books/page/bookX/p2.jxl?token=drmtok"
    solver = _FakeWebviewSolver({url_p1: b"P1", url_p2: None})
    ctx = _FakeCtxForManifest(solver=solver)
    src = KaganeSource()
    assert await src.fetch_manifest("bookX", ctx) == [url_p1, url_p2]  # type: ignore[arg-type]
    assert url_p2 not in kagane._webview_image_stash
    with pytest.raises(SourceError) as excinfo:
        await src.fetch_image(url_p2, ctx)  # type: ignore[arg-type]
    assert excinfo.value.code == "source_unavailable"
    assert "kstatic.to" in str(excinfo.value)
    assert "drmtok" not in str(excinfo.value)  # the per-book CDN token never leaks
    assert solver.calls[-1] == ("kagane", _WEBVIEW_PAGE, [url_p2], True)


@pytest.mark.parametrize(
    "solver_kwargs",
    [
        {"no_solver": True},
        {"solver": _FakeWebviewSolver(error=RuntimeError("not on the android engine"))},
        {
            "solver": _FakeWebviewSolver(
                error=httpx.HTTPStatusError(
                    "504",
                    request=httpx.Request("POST", "http://s/fetch-images"),
                    response=httpx.Response(504),
                )
            )
        },
    ],
    ids=["no-solver", "runtime-error", "sidecar-504"],
)
@pytest.mark.asyncio
async def test_webview_unavailable_is_source_unavailable(
    solver_kwargs: dict[str, Any],
) -> None:
    ctx = _FakeCtxForManifest(**solver_kwargs)
    with pytest.raises(SourceError) as excinfo:
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert excinfo.value.code == "source_unavailable"
    assert "drmtok" not in str(excinfo.value)


class _FailsOnBatch(_FakeWebviewSolver):
    """Serves batches normally until batch ``n`` (1-based), which raises ``error``."""

    def __init__(self, n: int, error: BaseException) -> None:
        super().__init__()
        self._n, self._boom = n, error

    async def fetch_images_in_webview(
        self,
        source_key: str,
        page_url: str,
        urls: list[str],
        *,
        timeout: float | None = None,  # noqa: ASYNC109 — mirrors the router kwarg
        cors: bool = False,
    ) -> list[bytes | None]:
        if len(self.calls) + 1 == self._n:
            self.calls.append((source_key, page_url, list(urls), cors))
            raise self._boom
        return await super().fetch_images_in_webview(
            source_key, page_url, urls, timeout=timeout, cors=cors
        )


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("sidecar gone"), asyncio.CancelledError()],
    ids=["transport-error", "cancelled"],
)
@pytest.mark.asyncio
async def test_aborted_prefetch_releases_the_pages_it_already_stashed(
    error: BaseException,
) -> None:
    """PR #384 review (round 3): batch 3 of 3 fails, so no manifest is returned and
    nothing would ever pop batches 1-2 — 20 pages of bytes stayed in the process-wide
    stash (keyed by the token-bearing URL) until the TTL or byte cap."""
    solver = _FailsOnBatch(3, error)
    ctx = _FakeCtxForManifest(pages=_pages(23), solver=solver)
    with pytest.raises((SourceError, asyncio.CancelledError)):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert len(solver.calls) == 3
    assert len(kagane._webview_image_stash) == 0


@pytest.mark.asyncio
async def test_aborted_prefetch_keeps_entries_another_job_stored() -> None:
    # Two jobs resolve the same chapter and get the same token → the same URLs. Job B
    # re-stashes a page (its own bytes object) while job A is still prefetching; when
    # A then aborts it must release only what IS still its own.
    theirs = b"job-B-bytes"

    class _Interleaved(_FailsOnBatch):
        async def fetch_images_in_webview(self, *a: Any, **k: Any) -> Any:
            if len(self.calls) == 1:  # between A's batch 1 and its failing batch 2
                first = self.calls[0][2][0]
                kagane._webview_image_stash[first] = theirs
            return await super().fetch_images_in_webview(*a, **k)

    solver = _Interleaved(2, httpx.ConnectError("sidecar gone"))
    ctx = _FakeCtxForManifest(pages=_pages(15), solver=solver)
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert list(kagane._webview_image_stash.values()) == [theirs]


def test_webview_stash_is_bounded_by_bytes() -> None:
    """~1.5 MB pages: the stash caps total bytes, not entry count."""
    stash = kagane._webview_image_stash
    assert stash.maxsize == kagane._WEBVIEW_STASH_BYTES
    assert stash.getsizeof(b"x" * 1234) == 1234


@pytest.mark.asyncio
async def test_fetch_manifest_page_missing_id_or_ext_raises() -> None:
    ctx = _FakeCtxForManifest(pages=[{"page_no": 1, "ext": "jxl"}])  # no page_id
    with pytest.raises(SourceError):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_integrity_guard_mismatch_raises() -> None:
    ctx = _FakeCtxForManifest(expected_pages=3)  # 2 pages extracted, declares 3
    with pytest.raises(SourceError, match="integrity"):
        await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_manifest_integrity_guard_passes_on_match() -> None:
    ctx = _FakeCtxForManifest(expected_pages=2)
    urls = await KaganeSource().fetch_manifest("bookX", ctx)  # type: ignore[arg-type]
    assert len(urls) == 2
