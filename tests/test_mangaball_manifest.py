"""Unit tests for MangaBall ``fetch_manifest`` + ``fetch_image`` (v2 backend).

261003-mangaball-api-v2: the manifest is ``GET /api/v1/chapter-detail?chapter_id=<id>``
→ ``{"status","code","data":{"chapter":{…,"pages":[absolute URLs in order]},…}}``.
Each page URL is SSRF-allowlisted (https + public host + ``/storage/`` + image
extension — the CDN host is read from the response, NEVER reconstructed, RECON §4),
and the count is guarded against the chapter's expected pages when known.

* N ``pages`` → N URLs in order, with hosts that DIFFER from ``base_url``.
* A non-allowlisted entry → SourceError, never fetched.
* A pages≠count mismatch → SourceError (integrity guard).
* Empty pages / missing ``data`` / missing ``chapter`` → SourceError.
* ``fetch_image`` sends ``Referer: https://mangaball.net/`` (the CDN hotlink-blocks
  a bare GET).

No network: a fake ``SourceContext`` serves the chapter-detail JSON via get_json.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from manga_gateway.framework.errors import SourceError
from manga_gateway.handles.store import HandleStore
from manga_gateway.sources import mangaball
from manga_gateway.sources.mangaball import MangaBallSource, _is_allowed_image_url

_CHAPTER_DETAIL = "https://mangaball.net/api/v1/chapter-detail"

# The two exact live v2 CDN URL shapes (verified 2026-10-03).
_LIVE_POKE_URL = (
    "https://bulbasaur.poke-black-and-white.net/storage/"
    "689f5dbee93bccbdc8ffd5c7/0/48/harimanga/en/001.jpg"
)
_LIVE_RED_BLUE_URL = (
    "https://chikorita.red-and-blue.net/storage/6aaa08555e43ba036cfe18eb/0/11/"
    "atsu/en/6ac10263052042d762e1ee0c-001.avif"
)


class _FakeCtxForManifest:
    """``SourceContext`` stand-in: serves the chapter-detail JSON via get_json.

    ``expected_pages`` mirrors the real ``SourceContext.expected_pages`` integrity
    hint the engine forwards on the download path (#83/IN-03); ``None`` (the default)
    is the v2 case (no page count anywhere) where the guard is a no-op.
    """

    def __init__(
        self, detail: dict[str, Any], expected_pages: int | None = None
    ) -> None:
        self.handle_store = HandleStore()
        self._detail = detail
        self.get_calls: list[tuple[str, dict[str, Any]]] = []
        self.expected_pages = expected_pages

    async def get_json(self, url: str, **params: Any) -> dict[str, Any]:
        self.get_calls.append((url, params))
        return self._detail


def _ctx(detail: dict[str, Any], expected_pages: int | None = None) -> Any:
    return _FakeCtxForManifest(detail, expected_pages)


def _page_url(host: str, n: int, lang: str = "en") -> str:
    """A real-shape page URL: /storage/{titleId}/{vol}/{chap}/{group}/{lang}/NNN.jpg."""
    return f"https://{host}/storage/68515cf3702284f834179a32/0/58/harimanga/{lang}/{n:03d}.jpg"


def _detail(urls: list[str]) -> dict[str, Any]:
    """The v2 chapter-detail envelope carrying ``urls`` as ``data.chapter.pages``."""
    return {
        "status": "success",
        "code": 200,
        "data": {
            "chapter": {"id": "6a1e164ac01e2cf095f75b1a", "pages": urls},
            "title": {"id": "68515cf3702284f834179a32"},
            "group": {"id": "g1"},
        },
    }


def _detail_n(host: str, n: int) -> dict[str, Any]:
    return _detail([_page_url(host, i + 1) for i in range(n)])


# ───────────────────────────── _is_allowed_image_url ────────────────────────


def test_is_allowed_image_url_accepts_varying_cdn_hosts() -> None:
    """The CDN host varies per content — the allowlist keys on path + https,
    not a single host literal (RECON §4)."""
    base = "/storage/68515cf3702284f834179a32/0/58/694f5f8e/en/01.jpg"
    assert _is_allowed_image_url(f"https://chikorita.red-and-blue.net{base}")
    assert _is_allowed_image_url(f"https://bulbasaur.poke-black-and-white.net{base}")
    assert _is_allowed_image_url(f"https://jigglypuff.poke-black-and-white.net{base}")


def test_is_allowed_image_url_accepts_varying_filename_shapes() -> None:
    """GAP-3 round 2 (live W-04): the page FILENAME varies by upload source and is
    NOT pinned — only the ``/storage/`` namespace + image extension + https + public
    host are enforced. All of these are real live shapes that MUST be accepted."""
    host = "https://chikorita.red-and-blue.net"
    # Zero-padded page index (daomeoden group dir).
    assert _is_allowed_image_url(f"{host}/storage/t/0/1184.1/daomeoden/vi/01.jpg")
    # translation-id-prefixed index.
    assert _is_allowed_image_url(
        f"{host}/storage/t/0/1184.1/daomeoden/vi/6a1e164ac01e2cf095f75b1a-001.jpg"
    )
    # Opaque token filename (comick/mangadex mirrors).
    assert _is_allowed_image_url(
        "https://bulbasaur.poke-black-and-white.net/storage/t/0/1184/mangadex/pt-br/HRK0MmP.png"
    )
    # .webp page.
    assert _is_allowed_image_url(
        "https://jigglypuff.poke-black-and-white.net/storage/t/0/7/comick/en/6a1c-001.webp"
    )
    # .avif page — the CDN's live format as of 260721 (debug avif-image-ssrf-allowlist).
    assert _is_allowed_image_url(
        "https://ampharos.red-and-blue.net/storage/68521c665cd6b2cdfbcfd79e/0/182/atsu/en/6a5f4e4b235a123b6c66f2f7-001.avif"
    )


def test_is_allowed_image_url_rejects_non_https() -> None:
    url = "http://chikorita.red-and-blue.net/storage/t/0/58/tx/en/01.jpg"
    assert not _is_allowed_image_url(url)


def test_is_allowed_image_url_rejects_off_shape_path() -> None:
    # Wrong path prefix (not /storage/...).
    assert not _is_allowed_image_url("https://evil.example.net/etc/passwd")
    # The site logo lives under /public/, not /storage/ — rejected by the namespace.
    assert not _is_allowed_image_url("https://mangaball.net/public/frontend/logo.svg")
    # Covers live under /covers/, not /storage/ — rejected by the namespace.
    assert not _is_allowed_image_url(
        "https://bulbasaur.poke-black-and-white.net/covers/t/cover_1.webp"
    )
    # Under /storage/ but a non-image extension — rejected by the extension guard
    # (an HTML/JSON exfil target must never be fetched as a "page image").
    assert not _is_allowed_image_url("https://cdn.example.net/storage/t/chapter.html")
    assert not _is_allowed_image_url("https://cdn.example.net/storage/t/data.json")
    assert not _is_allowed_image_url("https://mangaball.net/storage/x/logo.svg")


def test_is_allowed_image_url_rejects_empty_host() -> None:
    assert not _is_allowed_image_url("https:///storage/t/0/58/tx/en/01.jpg")


def test_is_allowed_image_url_rejects_path_traversal() -> None:
    """CR-01: a raw ``/storage/..`` path matches the regex but httpx fetches the
    NORMALIZED path off-shape — the guard must reject the traversal vector."""
    # Raw path contains ``..``; httpx would fetch /etc/01.jpg outside /storage/.
    assert not _is_allowed_image_url(
        "https://cdn.example.net/storage/../../../etc/01.jpg"
    )
    # A traversal that still ends in the allowed shape after the ``..`` is also
    # rejected (normalized path escapes /storage/).
    assert not _is_allowed_image_url(
        "https://cdn.example.net/storage/a/b/../../../../x/01.jpg"
    )


def test_is_allowed_image_url_rejects_internal_metadata_hosts() -> None:
    """CR-01: the broad host regex matches ``metadata.google.internal`` and the
    like — internal/metadata namespaces must be rejected (cloud-metadata SSRF)."""
    base = "/storage/t/0/58/tx/en/01.jpg"
    assert not _is_allowed_image_url(f"https://metadata.google.internal{base}")
    assert not _is_allowed_image_url(f"https://internal.corp.local{base}")
    assert not _is_allowed_image_url(f"https://foo.localhost{base}")


def test_is_allowed_image_url_accepts_live_v2_cdn_shapes() -> None:
    """Both exact live v2 page URLs (jpg on poke-black-and-white, avif on
    red-and-blue) pass the allowlist (261003-mangaball-api-v2)."""
    assert _is_allowed_image_url(_LIVE_POKE_URL)
    assert _is_allowed_image_url(_LIVE_RED_BLUE_URL)


# ───────────────────────────── fetch_manifest ───────────────────────────────


@pytest.mark.asyncio
async def test_fetch_manifest_returns_pages_in_order() -> None:
    row_id = "6a1e164ac01e2cf095f75b1a"
    host = "chikorita.red-and-blue.net"
    ctx = _ctx(_detail_n(host, 3))
    urls = await MangaBallSource().fetch_manifest(row_id, ctx)

    assert len(urls) == 3
    assert urls[0].endswith("/en/001.jpg")
    assert urls[1].endswith("/en/002.jpg")
    assert urls[2].endswith("/en/003.jpg")
    # Hosts come from the response and differ from base_url (no reconstruction).
    for url in urls:
        assert host in url
        assert "mangaball.net" not in url
    # Exactly one chapter-detail GET with the row id as a query param.
    assert ctx.get_calls == [(_CHAPTER_DETAIL, {"chapter_id": row_id})]


@pytest.mark.asyncio
async def test_fetch_manifest_rejects_non_allowlisted_url() -> None:
    """An off-shape pages entry raises SourceError (no blind fetch, SSRF)."""
    host = "chikorita.red-and-blue.net"
    poisoned = [
        _page_url(host, 1),
        "https://internal.metadata.server/latest/meta-data/",
        _page_url(host, 2),
    ]
    ctx = _ctx(_detail(poisoned))
    with pytest.raises(SourceError) as excinfo:
        await MangaBallSource().fetch_manifest("a" * 24, ctx)
    assert excinfo.value.code == "source_unavailable"
    # The offending URL is named in the error (observability).
    assert "metadata.server" in str(excinfo.value)


@pytest.mark.asyncio
async def test_fetch_manifest_pages_count_mismatch_raises() -> None:
    """A pages≠count mismatch raises (integrity guard)."""
    ctx = _ctx(_detail_n("chikorita.red-and-blue.net", 3))
    with pytest.raises(SourceError) as excinfo:
        await MangaBallSource()._manifest_for_translation("a" * 24, 5, ctx)
    assert excinfo.value.code == "source_unavailable"


@pytest.mark.asyncio
async def test_fetch_manifest_engages_pages_guard_via_expected_pages() -> None:
    """#83/IN-03: ``fetch_manifest`` engages the guard from ``ctx.expected_pages``."""
    ctx = _ctx(_detail_n("chikorita.red-and-blue.net", 3), expected_pages=5)
    with pytest.raises(SourceError) as excinfo:
        await MangaBallSource().fetch_manifest("a" * 24, ctx)
    assert excinfo.value.code == "source_unavailable"
    assert "integrity" in str(excinfo.value)


@pytest.mark.asyncio
async def test_fetch_manifest_expected_pages_match_passes() -> None:
    ctx = _ctx(_detail_n("chikorita.red-and-blue.net", 3), expected_pages=3)
    urls = await MangaBallSource().fetch_manifest("a" * 24, ctx)
    assert len(urls) == 3


@pytest.mark.asyncio
async def test_fetch_manifest_expected_pages_none_skips_guard() -> None:
    """``expected_pages=None`` (the v2 default) degrades the guard to a no-op."""
    ctx = _ctx(_detail_n("chikorita.red-and-blue.net", 3))
    urls = await MangaBallSource().fetch_manifest("a" * 24, ctx)
    assert len(urls) == 3


@pytest.mark.asyncio
async def test_fetch_manifest_empty_or_missing_pages_raises() -> None:
    """Empty pages / missing ``data`` / missing ``chapter`` → source_unavailable."""
    for detail in (
        _detail([]),
        {"status": "success", "code": 200},
        {"status": "success", "code": 200, "data": {"title": {}}},
    ):
        with pytest.raises(SourceError) as excinfo:
            await MangaBallSource().fetch_manifest("a" * 24, _ctx(detail))
        assert excinfo.value.code == "source_unavailable"


# ───────────────────────────── fetch_image ──────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_image_sends_mangaball_referer() -> None:
    """The CDN hotlink-blocks a bare GET (403) — the Referer must ride along."""

    class _ImgCtx:
        def __init__(self) -> None:
            self.fetched: list[tuple[str, dict[str, str] | None, str]] = []

        async def get_bytes_plain_with_headers(
            self,
            url: str,
            *,
            extra_headers: dict[str, str] | None = None,
            bucket: str = "default",
        ) -> tuple[bytes, httpx.Headers]:
            self.fetched.append((url, extra_headers, bucket))
            return b"JPEGDATA", httpx.Headers()

    ctx = _ImgCtx()
    data = await MangaBallSource().fetch_image(_LIVE_RED_BLUE_URL, ctx)  # type: ignore[arg-type]
    assert data == b"JPEGDATA"
    # 261201-ej5: the httpx leg rides the source's short-window image bucket.
    assert ctx.fetched == [
        (_LIVE_RED_BLUE_URL, {"Referer": "https://mangaball.net/"}, "image")
    ]


def test_image_rate_limit_is_8_per_second_and_caps_is_unchanged() -> None:
    """261201-ej5: 8/s image bucket; /caps still advertises only the API rate."""
    assert MangaBallSource.image_rate_limit_per_second == 8
    cap = MangaBallSource.source_cap().model_dump(by_alias=True, mode="json")
    assert cap["rateLimitPerMinute"] == 480
    assert not [k for k in cap if "image" in k.lower()]


# ──────── challenged-zone WebView images (261003-mangaball-webview-images) ────────

_ZONE1 = "bulbasaur.poke-black-and-white.net"
_ZONE2 = "chikorita.red-and-blue.net"
_WEBVIEW_PAGE = "https://mangaball.net/robots.txt"


@pytest.fixture(autouse=True)
def _clear_webview_stash() -> Any:
    mangaball._webview_image_stash.clear()
    yield
    mangaball._webview_image_stash.clear()


class _FakeWebviewSolver:
    """Records ``fetch_images_in_webview`` calls; scripted bytes or exception."""

    def __init__(
        self, data: dict[str, bytes | None], error: Exception | None = None
    ) -> None:
        self.data = data
        self.error = error
        self.calls: list[tuple[str, str, list[str]]] = []

    async def fetch_images_in_webview(
        self,
        source_key: str,
        page_url: str,
        urls: list[str],
        *,
        timeout: float | None = None,  # noqa: ASYNC109 — mirrors the router kwarg
    ) -> list[bytes | None]:
        self.calls.append((source_key, page_url, urls))
        if self.error is not None:
            raise self.error
        return [self.data.get(u) for u in urls]


class _WebviewCtx(_FakeCtxForManifest):
    def __init__(self, detail: dict[str, Any], solver: object | None) -> None:
        super().__init__(detail)
        if solver is not None:
            self._solver = solver
        self.fetched: list[tuple[str, dict[str, str] | None, str]] = []
        self.slots: list[int] = []
        # (kind, tokens, solver calls made BEFORE this acquire)
        self.events: list[tuple[str, int, int]] = []

    async def get_bytes_plain_with_headers(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        bucket: str = "default",
    ) -> tuple[bytes, httpx.Headers]:
        self.fetched.append((url, extra_headers, bucket))
        return b"HTTPX", httpx.Headers()

    async def acquire_image_slots(self, n: int) -> None:
        # 261201-ej5: record the debit in line with the solver calls (shared log).
        self.slots.append(n)
        calls = getattr(getattr(self, "_solver", None), "calls", None)
        self.events.append(("acquire", n, len(calls) if calls is not None else 0))


_MIXED = [_page_url(_ZONE1, 1), _page_url(_ZONE2, 2), _page_url(_ZONE1, 3)]


@pytest.mark.asyncio
async def test_mixed_chapter_batches_zone1_once_and_serves_from_stash() -> None:
    solver = _FakeWebviewSolver({_MIXED[0]: b"P1", _MIXED[2]: b"P3"})
    ctx = _WebviewCtx(_detail(_MIXED), solver)
    src = MangaBallSource()

    assert await src.fetch_manifest("a" * 24, ctx) == _MIXED  # type: ignore[arg-type]
    assert solver.calls == [("mangaball", _WEBVIEW_PAGE, [_MIXED[0], _MIXED[2]])]

    assert await src.fetch_image(_MIXED[0], ctx) == b"P1"  # type: ignore[arg-type]
    assert len(solver.calls) == 1  # stash hit — no solver call
    assert ctx.fetched == []  # and no httpx GET for a zone-1 URL

    # Already popped → exactly one single-URL WebView refetch.
    assert await src.fetch_image(_MIXED[0], ctx) == b"P1"  # type: ignore[arg-type]
    assert solver.calls[-1] == ("mangaball", _WEBVIEW_PAGE, [_MIXED[0]])
    assert len(solver.calls) == 2


@pytest.mark.asyncio
async def test_zone2_chapter_makes_no_solver_call_and_uses_referer() -> None:
    urls = [_page_url(_ZONE2, 1), _page_url(_ZONE2, 2)]
    solver = _FakeWebviewSolver({})
    ctx = _WebviewCtx(_detail(urls), solver)
    src = MangaBallSource()
    assert await src.fetch_manifest("a" * 24, ctx) == urls  # type: ignore[arg-type]
    assert await src.fetch_image(urls[0], ctx) == b"HTTPX"  # type: ignore[arg-type]
    assert solver.calls == []
    assert ctx.fetched == [(urls[0], {"Referer": "https://mangaball.net/"}, "image")]


@pytest.mark.asyncio
async def test_none_body_is_not_stashed_and_raises_on_fetch() -> None:
    url = _page_url(_ZONE1, 1)
    solver = _FakeWebviewSolver({url: None})
    ctx = _WebviewCtx(_detail([url]), solver)
    src = MangaBallSource()
    await src.fetch_manifest("a" * 24, ctx)  # type: ignore[arg-type]
    assert url not in mangaball._webview_image_stash
    with pytest.raises(SourceError) as excinfo:
        await src.fetch_image(url, ctx)  # type: ignore[arg-type]
    assert excinfo.value.code == "source_unavailable"
    assert _ZONE1 in str(excinfo.value)
    assert solver.calls[-1] == ("mangaball", _WEBVIEW_PAGE, [url])


@pytest.mark.parametrize(
    "solver",
    [
        None,
        _FakeWebviewSolver({}, error=RuntimeError("not on the android engine")),
        _FakeWebviewSolver(
            {},
            error=httpx.HTTPStatusError(
                "504",
                request=httpx.Request("POST", "http://s/fetch-images"),
                response=httpx.Response(504),
            ),
        ),
    ],
)
@pytest.mark.asyncio
async def test_zone1_solver_missing_or_failing_is_source_unavailable(
    solver: object | None,
) -> None:
    url = _page_url(_ZONE1, 1)
    ctx = _WebviewCtx(_detail([url]), solver)
    with pytest.raises(SourceError) as excinfo:
        await MangaBallSource().fetch_manifest("a" * 24, ctx)  # type: ignore[arg-type]
    assert excinfo.value.code == "source_unavailable"
    with pytest.raises(SourceError):
        await MangaBallSource().fetch_image(url, ctx)  # type: ignore[arg-type]
    assert ctx.fetched == []


# ───────── 261201-ej5: WebView fetches are paced on the image bucket ─────────


@pytest.mark.asyncio
async def test_webview_prefetch_is_chunked_at_the_image_rate_one_token_per_url() -> (
    None
):
    """A 19-page zone-1 chapter → chunks of 8/8/3, in order, tokens before each."""
    urls = [_page_url(_ZONE1, n) for n in range(1, 20)]
    data: dict[str, bytes | None] = {u: f"P{i}".encode() for i, u in enumerate(urls)}
    data[urls[9]] = None  # a failed URL stays aligned and is not stashed
    solver = _FakeWebviewSolver(data)
    ctx = _WebviewCtx(_detail(urls), solver)
    src = MangaBallSource()
    rate = MangaBallSource.image_rate_limit_per_second
    assert rate == 8

    assert await src.fetch_manifest("a" * 24, ctx) == urls  # type: ignore[arg-type]

    sent = [c[2] for c in solver.calls]
    assert sent == [urls[0:8], urls[8:16], urls[16:19]]
    assert all(c[:2] == ("mangaball", _WEBVIEW_PAGE) for c in solver.calls)
    # One token per URL, acquired BEFORE the chunk it pays for.
    assert ctx.events == [("acquire", 8, 0), ("acquire", 8, 1), ("acquire", 3, 2)]
    assert sum(ctx.slots) == len(urls)
    # Results stay aligned with the input URLs across chunk boundaries.
    for i, url in enumerate(urls):
        if i == 9:
            assert url not in mangaball._webview_image_stash
        else:
            assert mangaball._webview_image_stash[url] == f"P{i}".encode()


@pytest.mark.asyncio
async def test_webview_single_url_refetch_debits_one_token() -> None:
    url = _page_url(_ZONE1, 1)
    solver = _FakeWebviewSolver({url: b"P1"})
    ctx = _WebviewCtx(_detail([url]), solver)
    # Stash miss → one single-URL WebView refetch, one token.
    assert await MangaBallSource().fetch_image(url, ctx) == b"P1"  # type: ignore[arg-type]
    assert ctx.slots == [1]
    assert solver.calls == [("mangaball", _WEBVIEW_PAGE, [url])]


@pytest.mark.asyncio
async def test_webview_chunk_failure_partway_strands_nothing_in_the_stash() -> None:
    urls = [_page_url(_ZONE1, n) for n in range(1, 12)]

    class _FailsSecondCall(_FakeWebviewSolver):
        async def fetch_images_in_webview(
            self,
            source_key: str,
            page_url: str,
            urls: list[str],
            *,
            timeout: float | None = None,  # noqa: ASYNC109 — mirrors the router kwarg
        ) -> list[bytes | None]:
            if self.calls:
                self.error = RuntimeError("lane dropped")
            return await super().fetch_images_in_webview(source_key, page_url, urls)

    solver = _FailsSecondCall({u: b"P" for u in urls})
    ctx = _WebviewCtx(_detail(urls), solver)
    with pytest.raises(SourceError) as excinfo:
        await MangaBallSource().fetch_manifest("a" * 24, ctx)  # type: ignore[arg-type]
    assert excinfo.value.code == "source_unavailable"
    assert len(solver.calls) == 2
    assert len(mangaball._webview_image_stash) == 0


@pytest.mark.asyncio
async def test_webview_fetch_debits_the_real_shared_image_limiter() -> None:
    """End to end on a real ``SourceContext``: 8 URLs drain the 8/s bucket."""
    from manga_gateway.framework.context import SourceContext
    from manga_gateway.framework.ratelimit import RateLimiter
    from manga_gateway.framework.session import SessionManager

    urls = [_page_url(_ZONE1, n) for n in range(1, 9)]
    solver = _FakeWebviewSolver({u: b"P" for u in urls})
    src = MangaBallSource()
    ctx = SourceContext(
        source_key=src.key,
        rate_limit_per_minute=600,
        session=SessionManager(object()),  # type: ignore[arg-type]
        ratelimiter=RateLimiter(),
        handle_store=HandleStore(),
        solver=solver,  # type: ignore[arg-type]
        image_rate_limit_per_second=src.image_rate_limit_per_second,
    )
    assert ctx._image_limiter is not None
    assert await src._webview_fetch(ctx, urls) == [b"P"] * 8
    assert ctx._image_limiter.has_capacity() is False
