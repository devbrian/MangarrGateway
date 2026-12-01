"""Unit tests for the per-source search+solve proxy surfaces (Phase 16, Plan 01).

Offline + deterministic, fake-credential sentinels ONLY (mirror
``tests/test_image_proxy_pool.py``): no real proxy host or credential anywhere.

Covers the three NEW surfaces this plan introduces, with NO wiring into the hot
request paths (that is Plan 02):

* ``PooledProxy.as_solve_dict()`` — the one new ``SecretStr`` unpack site, producing
  the android ``/solve``-body proxy dict (PROXY-04 solve leg, PROXY-06, T-4im-01);
* ``SourcePinnedProxies`` — the R1 singleton that pins ONE residential proxy per
  source and delegates rotate/cooldown to the shared ``ProxyPool`` (PROXY-04/05/06,
  D-04); pin/peek/rotate/exhaustion/None-pool + the credential-never-logged assertion;
* ``Source.solve_search_via_proxy_pool`` + ``Source.is_origin_block`` — the declarative
  opt-in attr and the overridable origin-block rotation trigger (PROXY-02/07, D-08).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import TYPE_CHECKING

import httpx
import pytest
import respx
from pydantic import SecretStr

from manga_gateway.config import Settings
from manga_gateway.framework.android_solver import AndroidSolver
from manga_gateway.framework.base import Source
from manga_gateway.framework.context import SourceContext
from manga_gateway.framework.errors import SourceError
from manga_gateway.framework.proxy_pool import PooledProxy, ProxyPool
from manga_gateway.framework.ratelimit import RateLimiter
from manga_gateway.framework.registry import SourceRegistry
from manga_gateway.framework.session import SessionManager
from manga_gateway.framework.source_pin import SourcePinnedProxies
from manga_gateway.handles.store import HandleStore
from manga_gateway.jobs.engine import JobEngine
from manga_gateway.jobs.model import JobStatus
from manga_gateway.jobs.store import open_store
from manga_gateway.models.search import Release, SearchRequest
from manga_gateway.sources.mangadot import MangadotSource

from .test_job_engine import _make_job
from .test_placeholder_guard import _distinct_png, _placeholder

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from manga_gateway.jobs.store import JobStore

TEST_API_KEY = "test-key-deterministic-0123456789"
# Obviously-fake values — NEVER a real proxy credential (T-4im-01). The password is a
# distinctive sentinel (no substring of any other field) so redaction/log asserts can't
# false-pass on an incidental collision.
_FAKE_HOST = "proxy.invalid"
_FAKE_USER = "fakeuser"
_FAKE_PASS = "NOTAREALSECRET-zzz9"


def _settings() -> Settings:
    return Settings(api_key=TEST_API_KEY)  # type: ignore[call-arg]


# ───────────────────────── PooledProxy.as_solve_dict (Task 1) ─────────────────────────


def test_as_solve_dict_with_creds_has_server_username_password() -> None:
    proxy = PooledProxy(
        host=_FAKE_HOST, port=8080, username=_FAKE_USER, password=SecretStr(_FAKE_PASS)
    )
    d = proxy.as_solve_dict()
    assert set(d) == {"server", "username", "password"}
    assert d["server"] == f"http://{_FAKE_HOST}:8080"
    assert d["server"].startswith("http://")
    assert d["username"] == _FAKE_USER
    assert d["password"] == _FAKE_PASS


def test_as_solve_dict_without_creds_is_server_only() -> None:
    proxy = PooledProxy(host=_FAKE_HOST, port=9090)
    d = proxy.as_solve_dict()
    assert set(d) == {"server"}
    assert d["server"] == f"http://{_FAKE_HOST}:9090"


def test_as_solve_dict_username_only_is_server_only() -> None:
    # Auth present iff BOTH a username and a password are set (mirrors build_proxy).
    proxy = PooledProxy(host=_FAKE_HOST, port=9090, username=_FAKE_USER)
    assert set(proxy.as_solve_dict()) == {"server"}


def test_as_solve_dict_does_not_change_redaction() -> None:
    proxy = PooledProxy(
        host=_FAKE_HOST, port=8080, username=_FAKE_USER, password=SecretStr(_FAKE_PASS)
    )
    # Calling the new accessor does not leak the secret into repr/str.
    _ = proxy.as_solve_dict()
    assert _FAKE_PASS not in repr(proxy)
    assert _FAKE_PASS not in str(proxy)


# ───────────────────────── SourcePinnedProxies (Task 2) ─────────────────────────


def _pool(n: int, clock: Callable[[], float] = time.monotonic) -> ProxyPool:
    """A real ``ProxyPool`` over ``n`` fake-credential (no real proxy) entries."""
    proxies = [PooledProxy(host=_FAKE_HOST, port=8000 + i) for i in range(n)]
    return ProxyPool(
        proxies,
        settings=_settings(),
        cooldown_seconds=300.0,
        rng=random.Random(0),
        clock=clock,
    )


def test_get_or_acquire_pins_once_and_returns_same_proxy() -> None:
    pins = SourcePinnedProxies(_pool(3))
    first = pins.get_or_acquire("mangadot")
    assert first is not None
    # Subsequent calls return the SAME pinned proxy without re-acquiring.
    assert pins.get_or_acquire("mangadot") is first
    assert pins.get_or_acquire("mangadot") is first


def test_current_peeks_without_acquiring() -> None:
    pins = SourcePinnedProxies(_pool(3))
    assert pins.current("mangadot") is None  # nothing pinned yet
    acquired = pins.get_or_acquire("mangadot")
    assert pins.current("mangadot") is acquired


def test_rotate_marks_failed_and_acquires_a_different_excluded_proxy() -> None:
    pins = SourcePinnedProxies(_pool(3))
    first = pins.get_or_acquire("mangadot")
    assert first is not None
    rotated = pins.rotate("mangadot", exclude={first.selection_key})
    assert rotated is not None
    assert rotated.selection_key != first.selection_key
    # The new proxy is now the pin.
    assert pins.current("mangadot") is rotated


def test_rotate_returns_none_on_exhaustion_and_leaves_no_pin() -> None:
    pins = SourcePinnedProxies(_pool(1))
    first = pins.get_or_acquire("mangadot")
    assert first is not None
    # Only proxy is excluded → acquire returns None → no pin remains.
    assert pins.rotate("mangadot", exclude={first.selection_key}) is None
    assert pins.current("mangadot") is None


def test_get_or_acquire_returns_none_when_pool_empty() -> None:
    pins = SourcePinnedProxies(_pool(0))
    assert pins.get_or_acquire("mangadot") is None
    assert pins.current("mangadot") is None


def test_none_pool_returns_none_for_all_methods() -> None:
    pins = SourcePinnedProxies(None)
    assert pins.get_or_acquire("mangadot") is None
    assert pins.current("mangadot") is None
    assert pins.rotate("mangadot", exclude=set()) is None


def test_per_source_isolation() -> None:
    pins = SourcePinnedProxies(_pool(3))
    a = pins.get_or_acquire("source_a")
    b = pins.get_or_acquire("source_b")
    assert a is not None and b is not None
    # Each source has its OWN independent pin.
    assert pins.current("source_a") is a
    assert pins.current("source_b") is b
    # Rotating A does not touch B.
    pins.rotate("source_a", exclude={a.selection_key})
    assert pins.current("source_b") is b


def test_rotate_cycle_logs_identity_never_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pool = ProxyPool(
        [
            PooledProxy(
                host=_FAKE_HOST,
                port=8000 + i,
                username=_FAKE_USER,
                password=SecretStr(_FAKE_PASS),
            )
            for i in range(3)
        ],
        settings=_settings(),
        cooldown_seconds=300.0,
        rng=random.Random(0),
    )
    pins = SourcePinnedProxies(pool)
    with caplog.at_level(logging.INFO, logger="manga_gateway"):
        first = pins.get_or_acquire("mangadot")
        assert first is not None
        pins.rotate("mangadot", exclude={first.selection_key})
    # host:port identity surfaces in the cooldown log; the password never does.
    assert any(_FAKE_HOST in rec.getMessage() for rec in caplog.records)
    for rec in caplog.records:
        assert _FAKE_PASS not in rec.getMessage()


# ──────── Source.solve_search_via_proxy_pool / is_origin_block (Task 3) ────────


class _DummySource(Source):
    """A minimal concrete ``Source`` for default-attr / hook assertions."""

    key = "dummy"
    name = "Dummy"
    base_url = "https://dummy.invalid"
    id_types = ["slug"]
    languages = ["en"]
    rate_limit_per_minute = 30

    async def search(self, req: SearchRequest, ctx: SourceContext) -> list[Release]:
        return []

    async def recent(
        self,
        *,
        languages: list[str] | None,
        limit: int,
        since: str | None,
        ctx: SourceContext,
    ) -> list[Release]:
        return []

    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        return []

    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        return b""


def test_solve_search_via_proxy_pool_defaults_false() -> None:
    assert _DummySource().solve_search_via_proxy_pool is False


def _resp(
    status: int, *, headers: dict[str, str] | None = None, body: bytes = b""
) -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, content=body)


def test_is_origin_block_true_for_plain_403() -> None:
    # A 403 with no CF challenge markers is an origin reputation-block → rotate.
    assert _DummySource().is_origin_block(_resp(403)) is True


def test_is_origin_block_false_for_cf_challenge_403() -> None:
    cf = _resp(403, headers={"server": "cloudflare", "cf-mitigated": "challenge"})
    assert _DummySource().is_origin_block(cf) is False


def test_is_origin_block_false_for_non_403() -> None:
    assert _DummySource().is_origin_block(_resp(200)) is False
    assert _DummySource().is_origin_block(_resp(500)) is False


# ───────── pin rotation on transport error (261003-pin-rotate-transport-error) ────────


class _ScriptedPinTransport:
    """Per-proxy transport: the ``dead`` one raises ConnectTimeout, else 200 JSON."""

    def __init__(self, *, dead: bool) -> None:
        self.dead = dead
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        self.calls += 1
        req = httpx.Request(method, url)
        if self.dead:
            raise httpx.ConnectTimeout("dead pin", request=req)
        return httpx.Response(200, json={"ok": True}, request=req)

    async def aclose(self) -> None:
        pass


class _ForbiddenTransport:
    """The non-pinned search transport — a pinned request must never reach it."""

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        raise AssertionError("pinned request leaked to the base transport")

    async def aclose(self) -> None:  # pragma: no cover - interface completeness
        pass


async def test_pinned_search_rotates_off_dead_pin_on_transport_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # transport_for builds lazily on first use, so creation order == use order: the
    # first pin used gets the dead transport regardless of the rng's pick.
    made: list[_ScriptedPinTransport] = []

    def _factory(settings: object, *, proxy_override: object) -> _ScriptedPinTransport:
        t = _ScriptedPinTransport(dead=not made)
        made.append(t)
        return t

    pool = ProxyPool(
        [
            PooledProxy(_FAKE_HOST, 8000 + i, _FAKE_USER, SecretStr(_FAKE_PASS))
            for i in range(2)
        ],
        settings=_settings(),
        cooldown_seconds=300.0,
        transport_factory=_factory,  # type: ignore[arg-type]
        rng=random.Random(0),
    )
    pins = SourcePinnedProxies(pool)
    first = pins.get_or_acquire("mangadot")
    assert first is not None
    ctx = SourceContext(
        source_key="mangadot",
        rate_limit_per_minute=6000,
        session=SessionManager(_ForbiddenTransport()),  # type: ignore[arg-type]
        ratelimiter=RateLimiter(),
        handle_store=HandleStore(),
        source_pins=pins,
        solve_search_via_proxy_pool=True,
        retry_attempts=1,  # prove the rotation is in-request, not a tenacity re-run
    )
    try:
        with caplog.at_level(logging.INFO, logger="manga_gateway"):
            assert await ctx.get_json("https://x/api") == {"ok": True}
        second = pins.current("mangadot")
        assert second is not None
        assert second.selection_key != first.selection_key
        # The dead proxy is cooled down: nothing left once the live pin is excluded.
        assert pool.acquire(exclude={second.selection_key}) is None
        assert [t.calls for t in made] == [1, 1]
        assert "rotat" in caplog.text
        assert _FAKE_PASS not in caplog.text  # T-4im-01: host:port only
    finally:
        await pool.aclose()


# ───────── pin rotation thrash + solve-failure rotation (261201-39j) ─────────
#
# Production 2026-12-01: a 2-minute host outage made every in-flight mangadot
# request fail on the one pinned proxy at once. Each rotated the SHARED pin
# independently, so the pin changed several times a second, healthy proxies were
# cooled, and a freshly minted clearance (valid only on the IP that earned it) was
# thrown away. Then a failed solve on the pin never rotated it. These tests pin
# both fixes.


def test_rotate_with_failed_rotates_when_failed_is_current() -> None:
    """261201-39j: ``failed`` equal to the current pin → the legacy rotation."""
    pins = SourcePinnedProxies(_pool(3))
    first = pins.get_or_acquire("mangadot")
    assert first is not None
    rotated = pins.rotate("mangadot", failed=first, exclude={first.selection_key})
    assert rotated is not None
    assert rotated.selection_key != first.selection_key
    assert pins.current("mangadot") is rotated


def test_rotate_adopts_sibling_pin_without_cooling_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """261201-39j (b): a straggler failing on an OLD pin adopts the sibling's new pin —
    no second rotation, no cooldown of the healthy new pin, one "cooled down" log."""
    pool = _pool(2)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    with caplog.at_level(logging.INFO, logger="manga_gateway"):
        p2 = pins.rotate("mangadot", failed=p1, exclude={p1.selection_key})
        assert p2 is not None and p2.selection_key != p1.selection_key
        adopted = pins.rotate("mangadot", failed=p1, exclude={p1.selection_key})
    assert adopted is p2
    assert pins.current("mangadot") is p2
    # P2 was NOT cooled: it is still acquirable once P1 is excluded.
    assert pool.acquire(exclude={p1.selection_key}) is p2
    cooled = [r for r in caplog.records if "cooled down" in r.getMessage()]
    assert len(cooled) == 1


def test_rotate_does_not_adopt_a_pin_this_request_already_failed_on() -> None:
    """261201-39j: a current pin in ``exclude`` is never adopted — normal rotate."""
    pins = SourcePinnedProxies(_pool(3))
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    p2 = pins.rotate("mangadot", failed=p1, exclude={p1.selection_key})
    assert p2 is not None
    p3 = pins.rotate(
        "mangadot", failed=p1, exclude={p1.selection_key, p2.selection_key}
    )
    assert p3 is not None
    assert p3.selection_key not in {p1.selection_key, p2.selection_key}
    assert pins.current("mangadot") is p3


def test_default_mark_failed_does_not_shorten_a_longer_cooldown() -> None:
    """PR #390 review (261201-39j): a placeholder cooldown (3600 s) on a proxy survives
    a later default (300 s) ``mark_failed`` from a fetch still in flight on it. Before
    the fix the second call overwrote the deadline and the proxy was back at 301 s."""
    now = [0.0]
    pool = _pool(1, clock=lambda: now[0])
    proxy = pool.acquire()
    assert proxy is not None
    pool.mark_failed(proxy, cooldown_seconds=3600.0)
    pool.mark_failed(proxy)  # default 300 s
    now[0] = 301.0
    assert pool.acquire() is None
    now[0] = 3601.0
    assert pool.acquire() is proxy


def test_rotate_adopting_sibling_pin_still_applies_the_longer_cooldown() -> None:
    """PR #390 review (261201-39j): a sibling rotated P1→P2 with the default cooldown;
    a placeholder page from P1 then asks for 3600 s. Oracle: P2 is adopted and NOT
    cooled, and P1 stays out past the default 300 s. Before the fix P1 was back at
    301 s."""
    now = [0.0]
    pool = _pool(2, clock=lambda: now[0])
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    p2 = pins.rotate("mangadot", failed=p1, exclude={p1.selection_key})
    assert p2 is not None
    adopted = pins.rotate(
        "mangadot", failed=p1, exclude={p1.selection_key}, cooldown_seconds=3600.0
    )
    assert adopted is p2
    assert pins.current("mangadot") is p2
    assert set(pool._cooldowns) == {p1.selection_key}  # the current pin is not cooled
    now[0] = 301.0
    assert pool.acquire(exclude={p2.selection_key}) is None  # P1 still out
    now[0] = 3601.0
    assert pool.acquire(exclude={p2.selection_key}) is p1


_SIDECAR = "http://android-solver.invalid:8191"
_MOBILE_UA = "Mozilla/5.0 (Linux; Android 11; Pixel 4) Chrome/120 Mobile"


class _Net:
    """The scripted world for one test: which proxy ports are dead / can't solve.

    * ``dead`` — the proxy itself is down: every request raises ``ProxyError``;
    * ``challenge_always`` — the origin challenges every request through that IP (a
      proxy Cloudflare will not clear);
    * ``solve_fail`` — the sidecar /solve through that proxy returns 504 (the sidecar's
      mapping of "clearance not minted … before deadline").

    A live proxy returns 200 only when the request carries ``cf_clearance=tok-<port>`` —
    the clearance minted through THAT proxy — else a Cloudflare challenge 403.
    """

    def __init__(self) -> None:
        self.dead: set[int] = set()
        self.challenge_always: set[int] = set()
        self.solve_fail: set[int] = set()
        self.origin_block: set[int] = set()  # plain (non-CF) 403 on every request
        self.solves: list[int] = []
        self.transports: dict[int, _PortTransport] = {}
        self.barrier: asyncio.Event | None = None
        self.barrier_n = 0

    def factory(self, settings: object, *, proxy_override: object) -> _PortTransport:
        url = (
            proxy_override.url
            if isinstance(proxy_override, httpx.Proxy)
            else httpx.URL(str(proxy_override))
        )
        assert url.port is not None
        t = _PortTransport(url.port, self)
        self.transports[url.port] = t
        return t

    def solve(self, request: httpx.Request) -> httpx.Response:
        server = json.loads(request.content)["proxy"]["server"]
        port = httpx.URL(server).port
        assert port is not None
        self.solves.append(port)
        if port in self.solve_fail:
            return httpx.Response(504, json={"detail": "clearance not minted"})
        return httpx.Response(
            200,
            json={
                "cf_clearance": f"tok-{port}",
                "user_agent": _MOBILE_UA,
                "host": "mangadot.net",
                "cf_clearance_expires": 2000000000.0,
            },
        )


class _PortTransport:
    def __init__(self, port: int, net: _Net) -> None:
        self.port = port
        self.net = net
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        self.calls += 1
        req = httpx.Request(method, url)
        net = self.net
        if self.port in net.dead:
            if net.barrier is not None:
                # Hold every request on the dead pin until all N are in flight on it.
                if self.calls >= net.barrier_n:
                    net.barrier.set()
                await net.barrier.wait()
            raise httpx.ProxyError("dead pin", request=req)
        if self.port in net.origin_block:
            return httpx.Response(403, text="forbidden", request=req)
        headers = kwargs.get("headers") or {}
        assert isinstance(headers, dict)
        cookie = str(headers.get("Cookie", ""))
        if (
            self.port not in net.challenge_always
            and f"cf_clearance=tok-{self.port}" in cookie
        ):
            return httpx.Response(200, json={"ok": True}, request=req)
        return httpx.Response(
            403,
            headers={"server": "cloudflare", "cf-mitigated": "challenge"},
            request=req,
        )

    async def aclose(self) -> None:
        pass


def _net_pool(net: _Net, n: int) -> ProxyPool:
    return ProxyPool(
        [
            PooledProxy(_FAKE_HOST, 8000 + i, _FAKE_USER, SecretStr(_FAKE_PASS))
            for i in range(n)
        ],
        settings=_settings(),
        cooldown_seconds=300.0,
        transport_factory=net.factory,  # type: ignore[arg-type]
        rng=random.Random(0),
    )


def _net_solver(pins: SourcePinnedProxies, **over: object) -> AndroidSolver:
    kwargs: dict[str, object] = {
        "base_url": _SIDECAR,
        "api_key": SecretStr("sidecar-secret"),
        "challenge_urls": {"mangadot": "https://mangadot.net/"},
        "timeout_s": 5.0,
        "source_pins": pins,
        "solve_search_keys": {"mangadot"},
    }
    kwargs.update(over)
    solver = AndroidSolver(**kwargs)  # type: ignore[arg-type]
    solver._solve_retry_backoff_s = 0.0
    return solver


def _net_ctx(
    pins: SourcePinnedProxies,
    solver: object,
    *,
    retry_attempts: int = 1,
    image_proxy_max_attempts: int = 3,
    solve_search_via_proxy_pool: bool = True,
    cloudflare_challenge_optional: bool = True,
    is_origin_block_fn: Callable[[httpx.Response], bool] | None = None,
) -> SourceContext:
    return SourceContext(
        source_key="mangadot",
        rate_limit_per_minute=6000,
        session=SessionManager(_ForbiddenTransport()),  # type: ignore[arg-type]
        ratelimiter=RateLimiter(),
        handle_store=HandleStore(),
        solver=solver,  # type: ignore[arg-type]
        antibot="cloudflare",
        cloudflare_challenge_optional=cloudflare_challenge_optional,
        source_pins=pins,
        solve_search_via_proxy_pool=solve_search_via_proxy_pool,
        retry_attempts=retry_attempts,
        image_proxy_max_attempts=image_proxy_max_attempts,
        is_origin_block_fn=is_origin_block_fn,
    )


def _solve_port(request: httpx.Request) -> int:
    port = httpx.URL(json.loads(request.content)["proxy"]["server"]).port
    assert port is not None
    return port


def _port(proxy: PooledProxy | None) -> int:
    assert proxy is not None
    return proxy.port


@respx.mock
async def test_concurrent_failures_on_one_pin_rotate_once_and_share_one_solve(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """261201-39j (a): 5 concurrent requests all in flight on one dead pin. Oracle:
    every request succeeds; only the dead proxy is cooled; the dead transport saw 5
    calls; exactly one other proxy took the retries; ONE /solve ran, through that new
    pin; and the new pin is the source's pin. No credential reaches a log line."""
    net = _Net()
    pool = _net_pool(net, 6)
    pins = SourcePinnedProxies(pool)
    dead = pins.get_or_acquire("mangadot")
    assert dead is not None
    net.dead.add(dead.port)
    net.barrier = asyncio.Event()
    net.barrier_n = 5
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    ctx = _net_ctx(pins, solver)
    try:
        with caplog.at_level(logging.INFO, logger="manga_gateway"):
            async with asyncio.timeout(10), asyncio.TaskGroup() as tg:
                tasks = [
                    tg.create_task(ctx.get_json("https://mangadot.net/api/x"))
                    for _ in range(5)
                ]
        assert [t.result() for t in tasks] == [{"ok": True}] * 5
        assert set(pool._cooldowns) == {dead.selection_key}
        assert net.transports[dead.port].calls == 5
        used = [p for p, t in net.transports.items() if p != dead.port and t.calls]
        assert len(used) == 1
        assert net.solves == used
        assert _port(pins.current("mangadot")) == used[0]
        assert _FAKE_PASS not in caplog.text  # T-39j-01: host:port only
        assert dead.selection_key not in caplog.text
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_solve_failure_on_pin_rotates_and_resolves_on_new_ip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """261201-39j (c1): the sidecar cannot mint on P1 (504) and P1 challenges every
    request. Oracle: the one request succeeds; /solve went to [P1, P2]; P2 is the pin
    and P1 is cooled. Before the fix the 504 HTTPStatusError surfaced on P1."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    net.challenge_always.add(p1.port)
    net.solve_fail.add(p1.port)
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    solver._solve_max_attempts = 1  # one /solve per pin keeps the oracle exact
    ctx = _net_ctx(pins, solver)
    try:
        with caplog.at_level(logging.INFO, logger="manga_gateway"):
            assert await ctx.get_json("https://mangadot.net/api/x") == {"ok": True}
        p2 = _port(pins.current("mangadot"))
        assert net.solves == [p1.port, p2]
        assert p2 != p1.port
        assert set(pool._cooldowns) == {p1.selection_key}
        assert "solve failed" in caplog.text
        assert _FAKE_PASS not in caplog.text
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_block_window_snapshot_is_not_replayed_on_a_rotated_pin() -> None:
    """261201-39j (c2): every failed /solve is a block window (deadline 0). Request 1
    mints tok-P1 on P1. Then P1 stops clearing. Oracle: request 2 still succeeds via
    P2 and /solve went to [P1, P1, P2] — the old-IP snapshot (restored through the
    block window) is NOT replayed on P2, and the block-window short-circuit does not
    serve it either. Before the fix request 2 raised source_unavailable."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins, solve_block_deadline_s=0.0)
    ctx = _net_ctx(pins, solver)
    try:
        assert await ctx.get_json("https://mangadot.net/api/x") == {"ok": True}
        assert net.solves == [p1.port]
        net.challenge_always.add(p1.port)
        net.solve_fail.add(p1.port)
        assert await ctx.get_json("https://mangadot.net/api/x") == {"ok": True}
        p2 = _port(pins.current("mangadot"))
        assert p2 != p1.port
        assert net.solves == [p1.port, p1.port, p2]
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_solve_failure_rotation_is_bounded_by_the_attempt_budget() -> None:
    """261201-39j (c3): no proxy can mint. Oracle: SourceError source_unavailable after
    exactly ``image_proxy_max_attempts`` (3) /solve POSTs to 3 distinct proxies — and
    ``retry_attempts=2`` does not multiply that (SourceError is not retried)."""
    net = _Net()
    pool = _net_pool(net, 5)
    pins = SourcePinnedProxies(pool)
    assert pins.get_or_acquire("mangadot") is not None
    net.solve_fail.update(8000 + i for i in range(5))
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    solver._solve_max_attempts = 1
    ctx = _net_ctx(pins, solver, retry_attempts=2, image_proxy_max_attempts=3)
    try:
        with pytest.raises(SourceError) as exc_info:
            await ctx.get_json("https://mangadot.net/api/x")
        assert exc_info.value.code == "source_unavailable"
        assert len(net.solves) == 3
        assert len(set(net.solves)) == 3
    finally:
        await pool.aclose()
        await solver.aclose()


def _plain_403(resp: httpx.Response) -> bool:
    return resp.status_code == 403 and "cf-mitigated" not in resp.headers


@respx.mock
async def test_origin_block_retry_records_the_proxy_that_served() -> None:
    """PR #390 review (261201-39j): P1 origin-blocks, the retry through P2 serves the
    response. Oracle: ``served_pin()`` is P2 — the proxy a placeholder rotation must
    name. Before the fix it was P1 (restored by the retry's ``finally``), so the
    rotation no-op'd and P2 stayed pinned."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    net.origin_block.add(p1.port)
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    ctx = _net_ctx(pins, solver, is_origin_block_fn=_plain_403)
    try:
        assert await ctx.get_json("https://mangadot.net/api/x") == {"ok": True}
        p2 = pins.current("mangadot")
        assert p2 is not None and p2.port != p1.port
        assert SourceContext.served_pin() is p2
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_solve_failure_on_origin_block_replacement_rotates_in_budget() -> None:
    """PR #390 review (261201-39j): P1 origin-blocks and the forced solve on its
    replacement fails. Oracle (``retry_attempts=1``): the request still succeeds on a
    third proxy, /solve ran once per replacement, the failed replacement is cooled.
    Before the fix the sidecar 504 HTTPStatusError escaped the request."""
    net = _Net()
    pool = _net_pool(net, 4)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    net.origin_block.add(p1.port)
    # Whichever proxy replaces P1 cannot mint; every later one can.
    respx.post(f"{_SIDECAR}/solve").mock(
        side_effect=lambda request: (
            net.solve_fail.add(_solve_port(request)) if not net.solves else None,
            net.solve(request),
        )[1]
    )
    solver = _net_solver(pins)
    solver._solve_max_attempts = 1
    ctx = _net_ctx(pins, solver, is_origin_block_fn=_plain_403)
    try:
        assert await ctx.get_json("https://mangadot.net/api/x") == {"ok": True}
        assert len(net.solves) == 2 and len(set(net.solves)) == 2
        bad, good = net.solves
        assert _port(pins.current("mangadot")) == good
        cooled = {p.port for p in pool._proxies if p.selection_key in pool._cooldowns}
        assert cooled == {p1.port, bad}
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_origin_block_retry_solve_failures_stay_in_one_budget() -> None:
    """PR #390 review (261201-39j): P1 origin-blocks and NO replacement can mint.
    Oracle: ``source_unavailable`` after exactly ``image_proxy_max_attempts`` (3)
    /solve POSTs — the origin-block loop's own budget, not multiplied by the
    solve-failure rotation loop around it nor by ``retry_attempts=2``."""
    net = _Net()
    pool = _net_pool(net, 12)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    net.origin_block.add(p1.port)
    net.solve_fail.update(8000 + i for i in range(12))
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    solver._solve_max_attempts = 1
    ctx = _net_ctx(
        pins,
        solver,
        retry_attempts=2,
        image_proxy_max_attempts=3,
        is_origin_block_fn=_plain_403,
    )
    try:
        with pytest.raises(SourceError) as exc_info:
            await ctx.get_json("https://mangadot.net/api/x")
        assert exc_info.value.code == "source_unavailable"
        assert len(net.solves) == 3 and len(set(net.solves)) == 3
    finally:
        await pool.aclose()
        await solver.aclose()


@respx.mock
async def test_caller_joining_an_old_pin_solve_resolves_on_the_current_pin() -> None:
    """PR #390 review (261201-39j): request 1's /solve is in flight through P1 when the
    pin rotates to P2 and request 2 (on P2) joins that solve. Oracle: both requests
    succeed, /solve ran through [P1, P2] only, and healthy P2 is still the pin and
    never cooled. Before the fix request 2 replayed the P1 clearance on P2, the
    surviving challenge rotated P2 away and a third /solve ran."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    in_flight, release = asyncio.Event(), asyncio.Event()

    async def _slow_first_solve(request: httpx.Request) -> httpx.Response:
        if not net.solves:
            in_flight.set()
            resp = net.solve(request)  # records the P1 solve before blocking
            await release.wait()
            return resp
        return net.solve(request)

    respx.post(f"{_SIDECAR}/solve").mock(side_effect=_slow_first_solve)
    solver = _net_solver(pins)
    ctx = _net_ctx(pins, solver)
    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as tg:
            first = tg.create_task(ctx.get_json("https://mangadot.net/api/x"))
            await in_flight.wait()
            p2 = pins.rotate("mangadot", failed=p1, exclude={p1.selection_key})
            assert p2 is not None
            second = tg.create_task(ctx.get_json("https://mangadot.net/api/x"))
            for _ in range(50):  # let request 2 run until it parks
                await asyncio.sleep(0)
            # Request 2 was challenged on P2 and is parked on the shared P1 solve.
            assert net.transports[p2.port].calls == 1
            assert net.solves == [p1.port] and not second.done()
            release.set()
        assert first.result() == second.result() == {"ok": True}
        assert net.solves == [p1.port, p2.port]
        assert pins.current("mangadot") is p2
        assert set(pool._cooldowns) == {p1.selection_key}
    finally:
        await pool.aclose()
        await solver.aclose()


class _Raising504Solver:
    async def get_clearance(self, source_key: str) -> object:
        req = httpx.Request("POST", f"{_SIDECAR}/solve")
        raise httpx.HTTPStatusError(
            "504", request=req, response=httpx.Response(504, request=req)
        )


async def test_non_pin_source_solver_error_is_unchanged() -> None:
    """261201-39j (d): a source NOT routed through the pin (pins wired, opt-in False)
    surfaces a solver HTTPStatusError exactly as before — no pin, no cooldown."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    ctx = _net_ctx(
        pins,
        _Raising504Solver(),
        solve_search_via_proxy_pool=False,
        cloudflare_challenge_optional=False,
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await ctx.get_json("https://mangadot.net/api/x")
        assert pins.current("mangadot") is None
        assert pool._cooldowns == {}
    finally:
        await pool.aclose()


# ───── placeholder pages served by the pinned IP rotate the pin (261201-39j) ─────
#
# Production 2026-12-01: mangadot also keys its "Read at mangadot.net" placeholder on
# the egress IP. With the pin on such a proxy, searches and solves worked but 17/17
# downloads failed the PR #384 placeholder guard, and nothing moved the pin off it.

_PLACEHOLDER_COOLDOWN_S = 3600.0


class _ImageNet:
    """Per-proxy image transports: ``bad`` ports answer every page with ``content_bad``
    (the placeholder), the rest with a distinct valid PNG per URL. An optional barrier
    holds bad-port responses until ``barrier_n`` are in flight (concurrent jobs)."""

    def __init__(self, content_bad: bytes) -> None:
        self.bad: set[int] = set()
        self.content_bad = content_bad
        self.calls: dict[int, int] = {}
        self.barrier: asyncio.Event | None = None
        self.barrier_n = 0
        self._bad_calls = 0

    def factory(self, settings: object, *, proxy_override: object) -> _ImageTransport:
        assert isinstance(proxy_override, httpx.Proxy)
        port = proxy_override.url.port
        assert port is not None
        return _ImageTransport(port, self)


class _ImageTransport:
    def __init__(self, port: int, net: _ImageNet) -> None:
        self.port = port
        self.net = net

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        net = self.net
        net.calls[self.port] = net.calls.get(self.port, 0) + 1
        req = httpx.Request(method, url)
        if self.port in net.bad:
            net._bad_calls += 1
            if net.barrier is not None:
                if net._bad_calls >= net.barrier_n:
                    net.barrier.set()
                await net.barrier.wait()
            return httpx.Response(200, content=net.content_bad, request=req)
        return httpx.Response(200, content=_distinct_png(hash(url) % 997), request=req)

    async def aclose(self) -> None:
        pass


class _PinnedPageSource:
    """A pin-routed source (the class attr the framework reads) whose pages ride
    ``ctx.get_bytes`` — i.e. the source pin — carrying mangadot's real guard attrs."""

    key = "mangadot"
    rate_limit_per_minute = 6000
    reresolve_manifest_on_403 = True
    solve_search_via_proxy_pool = True
    placeholder_image_sha256 = MangadotSource.placeholder_image_sha256
    reject_uniform_pages = True

    def __init__(self, pages: int = 3) -> None:
        self.urls = [
            f"https://mangadot.net/chapters/m/c/{i:03d}.webp" for i in range(pages)
        ]

    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        return self.urls

    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        return await ctx.get_bytes(url)


class _UnpinnedPageSource(_PinnedPageSource):
    solve_search_via_proxy_pool = False


def _engine(
    source: object,
    store: JobStore,
    tmp_path: Path,
    pins: SourcePinnedProxies,
    session_transport: object,
) -> JobEngine:
    registry = SourceRegistry()
    registry._sources[source.key] = lambda: source  # type: ignore[attr-defined,assignment]
    settings = Settings(  # type: ignore[call-arg]
        api_key=TEST_API_KEY,
        output_root=str(tmp_path / "out"),
        image_fetch_concurrency=4,
        image_proxy_placeholder_cooldown_seconds=_PLACEHOLDER_COOLDOWN_S,
    )
    return JobEngine(
        store=store,
        registry=registry,
        session=SessionManager(session_transport),  # type: ignore[arg-type]
        ratelimiter=RateLimiter(),
        handle_store=HandleStore(),
        settings=settings,
        source_pinned_proxies=pins,
    )


def _image_pool(net: _ImageNet, n: int) -> ProxyPool:
    return ProxyPool(
        [
            PooledProxy(_FAKE_HOST, 8000 + i, _FAKE_USER, SecretStr(_FAKE_PASS))
            for i in range(n)
        ],
        settings=_settings(),
        cooldown_seconds=300.0,
        transport_factory=net.factory,  # type: ignore[arg-type]
        rng=random.Random(0),
    )


@pytest.mark.parametrize("uniform", [False, True], ids=["known-digest", "uniform"])
async def test_placeholder_on_pinned_ip_rotates_pin_and_next_job_uses_new_pin(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, uniform: bool
) -> None:
    """261201-39j: a pin-routed job failing the placeholder guard (known digest, or
    every page byte-identical) still fails, but moves the pin off the serving proxy
    with the LONG placeholder cooldown; the next job downloads through the new pin."""
    content_bad = _distinct_png(5) if uniform else _placeholder()
    net = _ImageNet(content_bad)
    pool = _image_pool(net, 4)
    pins = SourcePinnedProxies(pool)
    bad = pins.get_or_acquire("mangadot")
    assert bad is not None
    net.bad.add(bad.port)
    store = await open_store(str(tmp_path / "jobs.db"))
    engine = _engine(_PinnedPageSource(), store, tmp_path, pins, _ForbiddenTransport())
    try:
        job1 = _make_job(job_id="j_1", release_handle="h_1", source_key="mangadot")
        await store.insert(job1)
        with caplog.at_level(logging.INFO, logger="manga_gateway"):
            await engine.run(job1)
        assert job1.status == JobStatus.FAILED
        assert job1.message is not None
        assert ("byte-identical" if uniform else "known placeholder") in job1.message
        new = pins.current("mangadot")
        assert new is not None and new.port != bad.port
        assert set(pool._cooldowns) == {bad.selection_key}
        remaining = pool._cooldowns[bad.selection_key] - time.monotonic()
        assert remaining > _PLACEHOLDER_COOLDOWN_S - 60  # the LONG cooldown, not 300s
        assert "served placeholder pages" in caplog.text
        assert _FAKE_PASS not in caplog.text
        assert bad.selection_key not in caplog.text

        bad_calls = net.calls[bad.port]
        job2 = _make_job(job_id="j_2", release_handle="h_2", source_key="mangadot")
        await store.insert(job2)
        await engine.run(job2)
        assert job2.status == JobStatus.COMPLETED
        assert net.calls[bad.port] == bad_calls  # nothing more went out via bad IP
        assert net.calls[new.port] >= 3
    finally:
        await store.close()
        await pool.aclose()


async def test_concurrent_placeholder_jobs_rotate_the_pin_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """261201-39j: 3 concurrent jobs all served placeholders by the same pinned IP.
    Oracle: all 3 fail, the pin rotated ONCE (one cooldown, of the bad proxy only),
    and a 4th job completes through the new pin."""
    net = _ImageNet(_placeholder())
    pool = _image_pool(net, 4)
    pins = SourcePinnedProxies(pool)
    bad = pins.get_or_acquire("mangadot")
    assert bad is not None
    net.bad.add(bad.port)
    net.barrier = asyncio.Event()
    net.barrier_n = 9  # 3 jobs x 3 pages all in flight on the bad IP
    store = await open_store(str(tmp_path / "jobs.db"))
    engine = _engine(_PinnedPageSource(), store, tmp_path, pins, _ForbiddenTransport())
    try:
        jobs = [
            _make_job(job_id=f"j_{i}", release_handle=f"h_{i}", source_key="mangadot")
            for i in range(3)
        ]
        for job in jobs:
            await store.insert(job)
        with caplog.at_level(logging.INFO, logger="manga_gateway"):
            async with asyncio.timeout(10), asyncio.TaskGroup() as tg:
                for job in jobs:
                    tg.create_task(engine.run(job))
        assert [j.status for j in jobs] == [JobStatus.FAILED] * 3
        assert set(pool._cooldowns) == {bad.selection_key}
        cooled = [r for r in caplog.records if "cooled down" in r.getMessage()]
        assert len(cooled) == 1
        new = pins.current("mangadot")
        assert new is not None and new.port != bad.port

        job4 = _make_job(job_id="j_4", release_handle="h_4", source_key="mangadot")
        await store.insert(job4)
        await engine.run(job4)
        assert job4.status == JobStatus.COMPLETED
        assert net.calls[new.port] >= 3
    finally:
        await store.close()
        await pool.aclose()


class _DirectPlaceholderTransport:
    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200, content=_placeholder(), request=httpx.Request(method, url)
        )

    async def aclose(self) -> None:
        pass


async def test_non_pin_source_placeholder_rotates_nothing(tmp_path: Path) -> None:
    """261201-39j: a source NOT routed through the pin fails the guard exactly as
    before — no pin acquired, no cooldown."""
    net = _ImageNet(_placeholder())
    pool = _image_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    store = await open_store(str(tmp_path / "jobs.db"))
    engine = _engine(
        _UnpinnedPageSource(), store, tmp_path, pins, _DirectPlaceholderTransport()
    )
    try:
        job = _make_job(source_key="mangadot")
        await store.insert(job)
        await engine.run(job)
        assert job.status == JobStatus.FAILED
        assert job.message is not None and "known placeholder" in job.message
        assert pins.current("mangadot") is None
        assert pool._cooldowns == {}
        assert net.calls == {}
    finally:
        await store.close()
        await pool.aclose()


@respx.mock
async def test_held_clearance_is_not_reused_after_a_placeholder_rotation() -> None:
    """261201-39j: after the pin rotates off a placeholder-serving IP, the clearance
    held for that IP is not served on the new pin; the next solve runs on the new
    pin."""
    net = _Net()
    pool = _net_pool(net, 3)
    pins = SourcePinnedProxies(pool)
    p1 = pins.get_or_acquire("mangadot")
    assert p1 is not None
    respx.post(f"{_SIDECAR}/solve").mock(side_effect=net.solve)
    solver = _net_solver(pins)
    ctx = _net_ctx(pins, solver)
    try:
        held = await solver.get_clearance("mangadot")
        assert held is not None and held.cookies["cf_clearance"] == f"tok-{p1.port}"
        ctx.rotate_pin_off_placeholder(p1, cooldown_seconds=_PLACEHOLDER_COOLDOWN_S)
        p2 = _port(pins.current("mangadot"))
        assert p2 != p1.port
        assert await solver.get_clearance("mangadot", solve_if_missing=False) is None
        fresh = await solver.get_clearance("mangadot")
        assert fresh is not None and fresh.cookies["cf_clearance"] == f"tok-{p2}"
        assert net.solves == [p1.port, p2]
    finally:
        await pool.aclose()
        await solver.aclose()
