"""A solve returns the cf_clearance minted under the SAME UA it returns (D-40).

kagane-clearance-rejected (2026-12-01): the direct-egress ``/solve`` launches the
WebView on the challenge URL with ``am start`` — under the RAW device UA
(``redroid11_x86_64 Build/RD2A…``) — and only then applies the CDP-session-scoped
``Emulation.setUserAgentOverride`` (261101-plw persona). Nothing re-navigated on the
direct path, so the Cloudflare challenge rendered under the raw UA while the solve
returned the persona UA. Live on prod, the gateway's httpx replay of that pair was
CF-challenged (403) on every kagane request; the same cookie flow re-run under the
persona UA replayed 200. The proxied path was never affected (it re-navigates after its
egress-verify).

Oracle (contract-derived, D-40): the returned ``cf_clearance`` must be the one minted
by a challenge rendered under the returned ``user_agent``. The fake WebView below
models just enough of that: a challenge page carries the UA of the request that loaded
it; the override governs later loads only; a minted cookie is bound to its challenge
page's UA. Drives the REAL ``AndroidSolvePipeline.solve`` — no adb, device or socket.
"""

from __future__ import annotations

from typing import Any

import pytest
from android_solver.cdp import ClearanceCookie
from android_solver.service import AndroidSolvePipeline

from android_solver import service

_CHALLENGE_URL = "https://kagane.moe/"
_HOST = "kagane.moe"
_RAW_UA = (
    "Mozilla/5.0 (Linux; Android 11; redroid11_x86_64 Build/RD2A.211001.002; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
    "Mobile Safari/537.36"
)
_PERSONA_UA = (
    "Mozilla/5.0 (Linux; Android 11; Pixel 4 Build/RQ3A.211001.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
    "Mobile Safari/537.36"
)
# A device UA effective_user_agent leaves untouched (no emulator model to rewrite).
_REAL_DEVICE_UA = _PERSONA_UA
_PROXY = {"server": "http://up.example:8080", "username": "u", "password": "p"}
_EGRESS_IP = "203.0.113.7"


def _bound(ua: str) -> str:
    return f"cf_clearance-bound-to[{ua}]"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeWebView:
    """Device + CDP + cookie jar of one WebView, modelling the UA-binding facts.

    ``auto_pass`` = a non-interactive challenge: it mints by itself ``mint_after_polls``
    cookie polls after its page loads. Otherwise a tap on the checkbox mints. Either way
    the cookie is bound to the UA its challenge page was LOADED under.
    ``launch_self_mints`` = the ``am start`` launch load's challenge passes on its own
    at once (a raw-bound cookie is in the jar before any CDP session exists).
    """

    def __init__(
        self,
        device_ua: str = _RAW_UA,
        *,
        auto_pass: bool = False,
        mint_after_polls: int = 2,
        launch_self_mints: bool = False,
    ) -> None:
        self.device_ua = device_ua
        self.auto_pass = auto_pass
        self.mint_after_polls = mint_after_polls
        self.launch_self_mints = launch_self_mints
        self.override: str | None = None
        self.page_ua: str | None = None
        self.jar: str | None = None
        self._pending: tuple[int, str] | None = None
        self.methods: list[str] = []
        self.challenge_loads: list[str] = []
        self.taps = 0

    # -- page loads ------------------------------------------------------------

    def _load_challenge(self, ua: str) -> None:
        self.page_ua = ua
        self.challenge_loads.append(ua)
        self._pending = (self.mint_after_polls, _bound(ua)) if self.auto_pass else None

    # -- AdbDevice surface -----------------------------------------------------

    def connect(self) -> None:
        return None

    def force_stop_and_clear(self) -> None:
        self.override, self.page_ua, self.jar, self._pending = None, None, None, None

    def launch_url(self, url: str) -> None:
        # ``am start`` — no CDP session exists yet, so never under an override.
        assert url == _CHALLENGE_URL
        self.methods.append("am start")
        self._load_challenge(self.device_ua)
        if self.launch_self_mints:
            self.jar, self._pending = _bound(self.device_ua), None

    def pidof(self) -> int:
        return 4321

    def forward_devtools(self, pid: int) -> int:
        return 9222

    def remove_forward(self, local_port: int) -> None:
        return None

    def set_global_http_proxy(self, host: str, port: int) -> None:
        return None

    def clear_global_http_proxy(self) -> None:
        return None

    def screencap(self) -> bytes:
        return b"PNG"

    def input_tap(self, x: int, y: int) -> None:
        self.taps += 1
        if not self.auto_pass and self.page_ua is not None:
            self.jar = _bound(self.page_ua)

    # -- CDP -------------------------------------------------------------------

    def cdp_call(
        self,
        ws: Any,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        command_id: int,
    ) -> dict[str, Any]:
        self.methods.append(method)
        if method == "Emulation.setUserAgentOverride":
            assert params is not None
            self.override = str(params["userAgent"])
        elif method == "Network.clearBrowserCookies":
            self.jar = None
        elif method == "Page.navigate":
            assert params is not None
            if params["url"] == _CHALLENGE_URL:
                self._load_challenge(self.override or self.device_ua)
            else:
                self.page_ua = None  # the proxied egress echo page
        elif method == "Runtime.evaluate" and command_id == service._EGRESS_READ_CMD_ID:
            return {"result": {"value": _EGRESS_IP}}
        return {}

    def extract_clearance(self, ws_url: str, host: str) -> ClearanceCookie | None:
        if self._pending is not None:
            left, cookie = self._pending
            if left <= 1:
                self.jar, self._pending = cookie, None
            else:
                self._pending = (left - 1, cookie)
        return ClearanceCookie(self.jar, 2000000000.0) if self.jar else None


def _pipeline(
    monkeypatch: pytest.MonkeyPatch, webview: FakeWebView
) -> AndroidSolvePipeline:
    page_targets = b'[{"type":"page","webSocketDebuggerUrl":"ws://localhost:9222/p"}]'

    class _Ws:
        def send(self, payload: str) -> None:
            return None

        def recv(self) -> str:
            return "{}"

        def close(self) -> None:
            return None

    pipeline = AndroidSolvePipeline(
        webview,  # type: ignore[arg-type]
        timeout_s=60.0,
        ws_factory=lambda url, *, timeout: _Ws(),  # type: ignore[arg-type,return-value]
        http_get=lambda url, *, timeout: page_targets,
        launch_settle_s=0.0,
        poll_interval_s=1.0,
        hop_host="android-solver",
        hop_port=18081,
        egress_read_timeout_s=5.0,
    )
    monkeypatch.setattr(service, "time", FakeClock())
    monkeypatch.setattr(service, "cdp_call", webview.cdp_call)
    monkeypatch.setattr(service, "extract_clearance", webview.extract_clearance)
    monkeypatch.setattr(service, "locate_checkbox", lambda ws, **k: (50, 100))
    # /json/version reports the device's DEFAULT UA, never the session override.
    monkeypatch.setattr(
        service, "webview_user_agent", lambda url, **kwargs: webview.device_ua
    )
    monkeypatch.setattr(service, "repoint", lambda *a, **k: None)
    monkeypatch.setattr(service, "expected_egress", lambda *a, **k: _EGRESS_IP)
    monkeypatch.setattr(service.socket, "gethostbyname", lambda host: "172.27.0.3")
    monkeypatch.setattr(
        pipeline,
        "_wait_for_cf_frame",
        lambda ws, ws_url, host, cancel=None, *, deadline=None: None,
    )
    monkeypatch.setattr(pipeline, "_compute_scales", lambda ws: (2.0, 2.586))
    return pipeline


def test_direct_solve_returns_the_cookie_minted_under_the_returned_ua(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The prod failure: interactive Turnstile on the direct (no-proxy) path. Before the
    # fix the only challenge load was the raw-UA ``am start`` launch, so the solve
    # returned a raw-bound cookie paired with the persona UA → CF 403 on every replay.
    webview = FakeWebView()
    result = _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST)

    assert result.user_agent == _PERSONA_UA
    assert result.cf_clearance == _bound(result.user_agent)
    # The challenge that minted it was re-loaded under the persona AFTER the override.
    assert webview.challenge_loads == [_RAW_UA, _PERSONA_UA]
    override = webview.methods.index("Emulation.setUserAgentOverride")
    renav = webview.methods.index("Page.navigate")
    assert override < renav
    assert webview.taps >= 1


def test_direct_solve_discards_a_raw_ua_cookie_the_launch_load_left_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Auto-pass variant: the raw-UA launch load mints a raw-bound cookie by itself
    # BEFORE the persona re-navigate. It must not be harvested — the solve clears the
    # (cold, post-pm-clear) jar before re-running the challenge under the persona.
    webview = FakeWebView(auto_pass=True, mint_after_polls=3, launch_self_mints=True)
    result = _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST)

    assert result.cf_clearance == _bound(_PERSONA_UA)
    assert result.cf_clearance != _bound(_RAW_UA)
    assert result.user_agent == _PERSONA_UA
    clear = webview.methods.index("Network.clearBrowserCookies")
    assert webview.methods.index("Emulation.setUserAgentOverride") < clear
    assert clear < webview.methods.index("Page.navigate")


def test_direct_solve_without_a_ua_rewrite_keeps_todays_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Boundary: a device UA effective_user_agent leaves untouched gets no override, so
    # the launch load already ran under the returned UA — no jar clear, no re-navigate.
    webview = FakeWebView(device_ua=_REAL_DEVICE_UA)
    result = _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST)

    assert result.user_agent == _REAL_DEVICE_UA
    assert result.cf_clearance == _bound(_REAL_DEVICE_UA)
    assert "Emulation.setUserAgentOverride" not in webview.methods
    assert "Network.clearBrowserCookies" not in webview.methods
    assert "Page.navigate" not in webview.methods
    assert webview.challenge_loads == [_REAL_DEVICE_UA]


def test_proxied_solve_clears_launch_cookies_and_loads_the_challenge_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The proxied path already re-navigated after its egress-verify (why mangadot never
    # broke); it now also drops the raw-UA launch load's cookies, and still loads the
    # challenge exactly ONCE under the persona (no double navigation).
    webview = FakeWebView()
    result = _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=_PROXY)

    assert result.cf_clearance == _bound(result.user_agent)
    assert result.user_agent == _PERSONA_UA
    assert result.egress_ip == _EGRESS_IP
    assert webview.challenge_loads == [_RAW_UA, _PERSONA_UA]
    navs = [m for m in webview.methods if m == "Page.navigate"]
    assert len(navs) == 2  # the egress echo, then the challenge
    assert webview.methods.index("Network.clearBrowserCookies") < webview.methods.index(
        "Page.navigate"
    )


@pytest.mark.parametrize(
    ("device_ua", "cdp_raises", "expected"),
    [
        (_RAW_UA, False, True),  # rewritten → override applied
        (_REAL_DEVICE_UA, False, False),  # nothing to rewrite → no override
        (_RAW_UA, True, False),  # override call failed → page stays on the device UA
    ],
)
def test_override_user_agent_reports_whether_it_applied(
    monkeypatch: pytest.MonkeyPatch, device_ua: str, cdp_raises: bool, expected: bool
) -> None:
    webview = FakeWebView(device_ua=device_ua)
    pipeline = _pipeline(monkeypatch, webview)
    if cdp_raises:

        def boom(*a: Any, **k: Any) -> dict[str, Any]:
            raise ConnectionError("devtools socket dropped")

        monkeypatch.setattr(service, "cdp_call", boom)

    assert (
        pipeline._override_user_agent(object(), 9222, command_id=12)  # type: ignore[arg-type]
        is expected
    )
