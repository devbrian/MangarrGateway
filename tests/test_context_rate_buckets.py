"""Unit tests for the 260625-rom optional second rate-limit bucket (SRC-03 / D-30).

A source opts in via ``download_rate_limit_per_minute``; the framework then provisions
a SECOND, independent ``AsyncLimiter`` (keyed ``{source_key}:download``) that
``_send`` acquires ONLY for a per-call ``bucket="download"`` request. Splitting
kagane's hard-throttled token path off the search bucket means a download flood can no
longer drain the shared bucket and starve interactive search into 30s timeouts.

Coverage (mirrors the ``_RecordingTransport`` + real ``SourceContext`` shape in
``tests/test_transport_pool_split.py`` / ``tests/test_context_get_json_array.py`` —
pure-unit, no network, no Patchright):

(a) two distinct limiters are provisioned only when the source opts in (None ⇒ none);
(b) draining either bucket leaves the other's capacity intact (both directions);
(c) ``bucket="download"`` drains the download limiter, a default call drains the
    primary;
(d) the None path is byte-for-byte: a ``bucket="download"`` call on a non-opted source
    falls back to the primary limiter without error.

``AsyncLimiter.has_capacity()`` touches the running event loop, so every capacity probe
runs INSIDE an async test.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from manga_gateway.app import create_app
from manga_gateway.config import Settings
from manga_gateway.framework.context import SourceContext
from manga_gateway.framework.ratelimit import RateLimiter
from manga_gateway.framework.session import SessionManager
from manga_gateway.handles.store import HandleStore
from manga_gateway.metrics.collector import Collector, set_collector
from manga_gateway.metrics.store import InMemoryStore

# ───────────────────────────── transport fake ──────────────────────────────


class _RecordingTransport:
    """Fake Transport that always returns a canned 200 JSON object, counting calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        self.calls += 1
        return httpx.Response(
            200, json={"ok": True}, request=httpx.Request(method, url)
        )

    async def aclose(self) -> None:  # pragma: no cover - interface completeness
        pass


def _ctx(
    *,
    rate_limit_per_minute: int = 600,
    download_rate_limit_per_minute: int | None = None,
    image_rate_limit_per_second: int | None = None,
    transport: _RecordingTransport | None = None,
) -> SourceContext:
    session = SessionManager(transport or _RecordingTransport())
    # 261201-ej5: only forward the image kwarg when set, so the pre-existing (a)-(e)
    # tests keep exercising the exact constructor call they always did.
    extra: dict[str, int] = {}
    if image_rate_limit_per_second is not None:
        extra["image_rate_limit_per_second"] = image_rate_limit_per_second
    return SourceContext(
        source_key="x",
        rate_limit_per_minute=rate_limit_per_minute,
        download_rate_limit_per_minute=download_rate_limit_per_minute,
        session=session,
        ratelimiter=RateLimiter(),
        handle_store=HandleStore(),
        **extra,  # type: ignore[arg-type]
    )


# ─────────────────── (a) provisioning: opt-in vs None ───────────────────────


@pytest.mark.asyncio
async def test_download_rate_provisions_a_distinct_second_limiter() -> None:
    ctx = _ctx(rate_limit_per_minute=600, download_rate_limit_per_minute=24)
    assert ctx._download_limiter is not None
    assert ctx._download_limiter is not ctx._limiter


@pytest.mark.asyncio
async def test_none_provisions_no_second_limiter() -> None:
    # The regression guard: a source WITHOUT the attr gets a single bucket only.
    ctx = _ctx(rate_limit_per_minute=600, download_rate_limit_per_minute=None)
    assert ctx._download_limiter is None


# ──────────────── (b) drain isolation, both directions ──────────────────────


@pytest.mark.asyncio
async def test_draining_download_does_not_consume_search_tokens() -> None:
    ctx = _ctx(rate_limit_per_minute=600, download_rate_limit_per_minute=1)
    assert ctx._download_limiter is not None
    # Consume the download bucket's single token directly via the public API.
    await ctx._download_limiter.acquire()
    assert ctx._download_limiter.has_capacity() is False
    # The search bucket is untouched — its tokens were NOT consumed.
    assert ctx._limiter.has_capacity() is True


@pytest.mark.asyncio
async def test_draining_search_does_not_consume_download_tokens() -> None:
    # Symmetric direction: a small SEARCH bucket, a roomy download bucket.
    ctx = _ctx(rate_limit_per_minute=1, download_rate_limit_per_minute=600)
    assert ctx._download_limiter is not None
    await ctx._limiter.acquire()
    assert ctx._limiter.has_capacity() is False
    # Draining search leaves the download bucket with capacity.
    assert ctx._download_limiter.has_capacity() is True


# ─────────────── (c) bucket selection routes correctly ──────────────────────


@pytest.mark.asyncio
async def test_download_bucket_call_drains_the_download_limiter() -> None:
    transport = _RecordingTransport()
    ctx = _ctx(
        rate_limit_per_minute=1,
        download_rate_limit_per_minute=1,
        transport=transport,
    )
    assert ctx._download_limiter is not None
    await ctx.post_json_body("https://x/api", body={}, bucket="download")
    assert transport.calls == 1
    # The download limiter was acquired; the primary (search) bucket is untouched.
    assert ctx._download_limiter.has_capacity() is False
    assert ctx._limiter.has_capacity() is True


@pytest.mark.asyncio
async def test_default_bucket_call_drains_the_primary_limiter() -> None:
    transport = _RecordingTransport()
    ctx = _ctx(
        rate_limit_per_minute=1,
        download_rate_limit_per_minute=1,
        transport=transport,
    )
    assert ctx._download_limiter is not None
    # ``bucket`` omitted ⇒ default ⇒ the primary limiter, NOT the download one.
    await ctx.post_json_body("https://x/api", body={})
    assert transport.calls == 1
    assert ctx._limiter.has_capacity() is False
    assert ctx._download_limiter.has_capacity() is True


# ───────────────── (d) None path: byte-for-byte fallback ────────────────────


@pytest.mark.asyncio
async def test_download_bucket_call_falls_back_to_primary_when_not_opted_in() -> None:
    transport = _RecordingTransport()
    ctx = _ctx(
        rate_limit_per_minute=1,
        download_rate_limit_per_minute=None,
        transport=transport,
    )
    assert ctx._download_limiter is None
    # A download-tagged call on a source that did NOT opt in must NOT crash and must
    # fall back to the single primary limiter (every-other-source-unchanged contract).
    await ctx.post_json_body("https://x/api", body={}, bucket="download")
    assert transport.calls == 1
    assert ctx._limiter.has_capacity() is False


# ──────── (e) header-surfacing bytes: opt-in limiter (mangafire-vrf-signer-missing) ──


@pytest.mark.asyncio
async def test_get_bytes_plain_with_headers_limited_drains_the_primary_limiter() -> (
    None
):
    """``limited=True`` gates an encrypted-envelope API call like ``get_json`` does."""
    transport = _RecordingTransport()
    ctx = _ctx(rate_limit_per_minute=1, transport=transport)
    body, headers = await ctx.get_bytes_plain_with_headers(
        "https://x/api/v2/titles", limited=True
    )
    assert transport.calls == 1
    assert body == b'{"ok":true}'
    assert headers["content-type"] == "application/json"
    assert ctx._limiter.has_capacity() is False


@pytest.mark.asyncio
async def test_get_bytes_plain_with_headers_default_stays_unlimited() -> None:
    """The image-fetch default is unchanged: NOT rate-limited."""
    transport = _RecordingTransport()
    ctx = _ctx(rate_limit_per_minute=1, transport=transport)
    await ctx.get_bytes_plain_with_headers("https://x/img.jpg")
    assert transport.calls == 1
    assert ctx._limiter.has_capacity() is True


# ───── (f) 261201-ej5: short-window per-source IMAGE bucket (bucket="image") ─────
#
# MangaBall's image host throttles ~120 req / 10 s per IP. A 60 s token bucket starts
# full (a burst far over the window), so the image bucket uses a 1 s period. The image
# bucket is a THIRD limiter: it never drains/blocks the API limiter, and a source that
# declares nothing stays ungated on a ``bucket="image"`` call (today's behaviour).

_IMG = "https://x/img.jpg"


@pytest.mark.asyncio
async def test_ratelimiter_for_source_time_period_defaults_to_60() -> None:
    rl = RateLimiter()
    short = rl.for_source("k", 8, time_period=1)
    assert (short.max_rate, short.time_period) == (8, 1)
    assert rl.for_source("k2", 60).time_period == 60


@pytest.mark.asyncio
async def test_image_rate_provisions_a_distinct_one_second_limiter() -> None:
    ctx = _ctx(download_rate_limit_per_minute=24, image_rate_limit_per_second=8)
    assert ctx._image_limiter is not None
    assert (ctx._image_limiter.max_rate, ctx._image_limiter.time_period) == (8, 1)
    assert ctx._image_limiter is not ctx._limiter
    assert ctx._image_limiter is not ctx._download_limiter


@pytest.mark.asyncio
async def test_image_rate_none_provisions_no_image_limiter() -> None:
    assert _ctx()._image_limiter is None


@pytest.mark.asyncio
async def test_image_bucket_caps_the_burst_without_touching_the_api_limiter() -> None:
    transport = _RecordingTransport()
    ctx = _ctx(
        rate_limit_per_minute=1, image_rate_limit_per_second=2, transport=transport
    )
    assert ctx._image_limiter is not None
    for _ in range(2):
        await ctx.get_bytes_plain_with_headers(_IMG, bucket="image")
    assert transport.calls == 2
    assert ctx._image_limiter.has_capacity() is False
    # The burst is capped at 2: a third call blocks on the image bucket.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            ctx.get_bytes_plain_with_headers(_IMG, bucket="image"), 0.1
        )
    assert transport.calls == 2
    assert ctx._limiter.has_capacity() is True


@pytest.mark.asyncio
async def test_image_bucket_on_undeclared_source_is_ungated() -> None:
    transport = _RecordingTransport()
    ctx = _ctx(rate_limit_per_minute=1, transport=transport)
    await ctx.get_bytes_plain_with_headers(_IMG, bucket="image")
    assert transport.calls == 1
    # Ungated as today — never falls back onto the search/API limiter.
    assert ctx._limiter.has_capacity() is True


class _StubImageSource:
    key = "zz-ej5-image-stub"
    rate_limit_per_minute = 600
    image_rate_limit_per_second = 2


class _StubPlainSource:
    key = "zz-ej5-plain-stub"
    rate_limit_per_minute = 600


@pytest.mark.asyncio
async def test_engine_context_wires_image_rate_limit_per_second() -> None:
    app = create_app(Settings(api_key="test-key-deterministic-0123456789"))
    async with app.router.lifespan_context(app):
        engine = app.state.job_manager._engine
        img_ctx = engine._build_context(_StubImageSource())
        plain_ctx = engine._build_context(_StubPlainSource())
    assert img_ctx._image_limiter is not None
    assert (img_ctx._image_limiter.max_rate, img_ctx._image_limiter.time_period) == (
        2,
        1,
    )
    assert plain_ctx._image_limiter is None


@pytest.mark.asyncio
async def test_image_bucket_waits_roll_up_under_their_own_op() -> None:
    """261201-ej5: image waits emit ``acquire:image``; other buckets keep ``acquire``.

    Job-path events carry no source attribution, so the op label is the only way to
    tell the image throttle apart in the rollups.
    """
    store = InMemoryStore(slow_factor=3.0)
    set_collector(Collector(store))
    try:
        # Image rate 20/s: the 21st call waits ~50 ms (over the 5 ms emit threshold).
        img = _ctx(image_rate_limit_per_second=20)
        for _ in range(21):
            await img.get_bytes_plain_with_headers(_IMG, bucket="image")
        # A 1-token-per-0.1 s primary: the 2nd limited call blocks ~0.1 s.
        api = _ctx()
        api._limiter = RateLimiter().for_source("ej5-api", 1, time_period=0.1)
        for _ in range(2):
            await api.get_bytes_plain_with_headers(_IMG, limited=True)
    finally:
        set_collector(None)
    ops = {row["op"] for row in store.rollups()}
    assert "acquire:image" in ops
    assert "acquire" in ops


# ───── (g) 261201-ej5: acquire_image_slots — non-``_send`` image fetches ─────
#
# A source whose images are fetched outside ``_send`` (a WebView batch) debits the
# SAME image bucket through this method, one token per URL.


@pytest.mark.asyncio
async def test_acquire_image_slots_is_a_noop_without_an_image_limit() -> None:
    ctx = _ctx(rate_limit_per_minute=1)
    await asyncio.wait_for(ctx.acquire_image_slots(10_000), 0.1)
    # Never falls back onto the search/API limiter.
    assert ctx._limiter.has_capacity() is True


@pytest.mark.asyncio
async def test_acquire_image_slots_debits_one_token_per_slot() -> None:
    ctx = _ctx(image_rate_limit_per_second=8)
    assert ctx._image_limiter is not None
    await asyncio.wait_for(ctx.acquire_image_slots(7), 0.1)
    assert ctx._image_limiter.has_capacity(1) is True
    assert ctx._image_limiter.has_capacity(2) is False
    await ctx.acquire_image_slots(1)
    # The bucket is shared with the httpx leg: a ``bucket="image"`` GET now blocks.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            ctx.get_bytes_plain_with_headers(_IMG, bucket="image"), 0.05
        )


@pytest.mark.asyncio
async def test_acquire_image_slots_handles_n_over_max_rate_and_records_wait() -> None:
    """n > max_rate must not raise (``AsyncLimiter.acquire(amount)`` would)."""
    store = InMemoryStore(slow_factor=3.0)
    set_collector(Collector(store))
    try:
        ctx = _ctx(image_rate_limit_per_second=50)
        loop = asyncio.get_running_loop()
        start = loop.time()
        await ctx.acquire_image_slots(60)  # 50 burst + 10 more at 50/s ≈ 0.2 s
        elapsed = loop.time() - start
    finally:
        set_collector(None)
    assert 0.15 <= elapsed < 1.0
    assert "acquire:image" in {row["op"] for row in store.rollups()}
