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

import json
from collections.abc import Callable
from typing import Any

import pytest
from android_solver.cdp import CdpCommandError, ClearanceCookie
from android_solver.cdp import cdp_call_checked as real_cdp_call_checked
from android_solver.service import AndroidSolvePipeline, SolveError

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
        override_fails: BaseException | None = None,
        rejects: Callable[[str, dict[str, Any] | None], bool] | None = None,
    ) -> None:
        # ``rejects(method, params)``: the browser answers that command with a CDP
        # ``error`` frame — it does NOT run. The unchecked ``cdp_call`` reads that as
        # ``{}`` (success); ``cdp_call_checked`` raises (PR #384 review, round 2).
        self.rejects = rejects or (lambda method, params: False)
        # ``nav_error``: ``Page.navigate`` to the challenge answers with this
        # ``errorText`` and the document is NOT replaced (an aborted navigation).
        self.nav_error: str | None = None
        self.loader = "L0"  # the committed document's loaderId
        # ``override_fails``: what ``Emulation.setUserAgentOverride`` raises instead of
        # taking effect (PR #384 review) — the override then never governs any load.
        self.override_fails = override_fails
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

    def cdp_call_checked(
        self,
        ws: Any,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        command_id: int,
    ) -> dict[str, Any]:
        if self.rejects(method, params):
            self.methods.append(method)
            raise CdpCommandError(f"{method} rejected: nope")
        return self.cdp_call(ws, method, params, command_id=command_id)

    def cdp_call(
        self,
        ws: Any,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        command_id: int,
    ) -> dict[str, Any]:
        self.methods.append(method)
        if self.rejects(method, params):
            return {}  # an ``error`` frame, flattened: the command had NO effect
        if method == "Emulation.setUserAgentOverride":
            assert params is not None
            if self.override_fails is not None:
                raise self.override_fails
            self.override = str(params["userAgent"])
        elif method == "Network.clearBrowserCookies":
            self.jar = None
        elif method == "Page.navigate":
            assert params is not None
            if params["url"] == _CHALLENGE_URL and self.nav_error is not None:
                return {"frameId": "main", "errorText": self.nav_error}
            self._before_commit()
            self.loader = f"L{int(self.loader[1:]) + 1}"
            if params["url"] == _CHALLENGE_URL:
                self._load_challenge(self.override or self.device_ua)
            else:
                self.page_ua = None  # the proxied egress echo page
            return {"frameId": "main", "loaderId": self.loader}
        elif method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "loaderId": self.loader}}}
        elif method == "Runtime.evaluate" and command_id == service._EGRESS_READ_CMD_ID:
            return {"result": {"value": _EGRESS_IP}}
        return {}

    def _before_commit(self) -> None:
        """Hook: what lands between a navigate being sent and its commit."""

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
    monkeypatch.setattr(service, "cdp_call_checked", webview.cdp_call_checked)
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


_REJECTED = CdpCommandError("Emulation.setUserAgentOverride rejected: nope")


@pytest.mark.parametrize("proxy", [None, _PROXY], ids=["direct", "proxied"])
def test_solve_returns_the_device_ua_when_the_browser_rejects_the_override(
    monkeypatch: pytest.MonkeyPatch, proxy: dict[str, str] | None
) -> None:
    # PR #384 review: a CDP ``error`` response used to read as "override applied", so
    # the solve returned the persona UA for a challenge that ran under the raw device
    # UA — the kagane-clearance-rejected pairing bug through a different door. With no
    # override in force every load ran under the device UA, and that is what is
    # returned (D-40), on BOTH solve paths.
    webview = FakeWebView(override_fails=_REJECTED)
    result = _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=proxy)

    assert result.user_agent == _RAW_UA
    assert result.cf_clearance == _bound(result.user_agent)
    assert set(webview.challenge_loads) == {_RAW_UA}
    # Nothing was loaded under a different UA, so there is nothing to discard.
    assert "Network.clearBrowserCookies" not in webview.methods


@pytest.mark.parametrize("proxy", [None, _PROXY], ids=["direct", "proxied"])
def test_solve_mints_nothing_when_the_override_outcome_is_unknown(
    monkeypatch: pytest.MonkeyPatch, proxy: dict[str, str] | None
) -> None:
    # The command was sent but its answer never arrived: the override may or may not be
    # in force, so no returned UA could be vouched for → no token (PR #384 review).
    webview = FakeWebView(override_fails=TimeoutError("devtools recv timed out"))
    with pytest.raises(SolveError, match="UA override outcome unknown"):
        _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=proxy)
    assert webview.taps == 0


class _ErrorFrameWs:
    """A devtools socket whose browser answers every command with an ``error``."""

    def __init__(self) -> None:
        self._id = 0

    def send(self, payload: str) -> None:
        self._id = json.loads(payload)["id"]

    def recv(self) -> str:
        return json.dumps({"id": self._id, "error": {"message": "nope"}})

    def close(self) -> None:
        return None


def test_override_user_agent_reads_a_cdp_error_response_as_not_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reviewer's exact case, through the REAL ``cdp_call_checked`` framing.
    pipeline = _pipeline(monkeypatch, FakeWebView())
    monkeypatch.setattr(service, "cdp_call_checked", real_cdp_call_checked)

    assert (
        pipeline._override_user_agent(_ErrorFrameWs(), 9222, command_id=12)
        == "not_applied"
    )


@pytest.mark.parametrize(
    ("device_ua", "override_fails", "expected"),
    [
        (_RAW_UA, None, "applied"),  # rewritten → override confirmed
        (_REAL_DEVICE_UA, None, "not_needed"),  # nothing to rewrite → no override
        (_RAW_UA, _REJECTED, "not_applied"),  # browser refused → device UA stays
        (_RAW_UA, ConnectionError("devtools socket dropped"), "unknown"),
    ],
)
def test_override_user_agent_reports_which_ua_is_in_force(
    monkeypatch: pytest.MonkeyPatch,
    device_ua: str,
    override_fails: BaseException | None,
    expected: str,
) -> None:
    webview = FakeWebView(device_ua=device_ua, override_fails=override_fails)
    pipeline = _pipeline(monkeypatch, webview)

    assert (
        pipeline._override_user_agent(object(), 9222, command_id=12)  # type: ignore[arg-type]
        == expected
    )


def test_override_user_agent_sends_nothing_when_the_device_ua_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webview = FakeWebView()
    pipeline = _pipeline(monkeypatch, webview)

    def boom(url: str, **kwargs: Any) -> str:
        raise RuntimeError("/json/version hiccup")

    monkeypatch.setattr(service, "webview_user_agent", boom)

    assert (
        pipeline._override_user_agent(object(), 9222, command_id=12)  # type: ignore[arg-type]
        == "not_applied"
    )
    assert "Emulation.setUserAgentOverride" not in webview.methods


# ── PR #384 review, round 2: the reset sequence + an absent device UA ─────────────


def _is_challenge_nav(method: str, params: dict[str, Any] | None) -> bool:
    return method == "Page.navigate" and (params or {}).get("url") == _CHALLENGE_URL


def _is_cookie_clear(method: str, params: dict[str, Any] | None) -> bool:
    return method == "Network.clearBrowserCookies"


@pytest.mark.parametrize("proxy", [None, _PROXY], ids=["direct", "proxied"])
def test_solve_mints_nothing_when_the_browser_rejects_the_cookie_clear(
    monkeypatch: pytest.MonkeyPatch, proxy: dict[str, str] | None
) -> None:
    # The raw-UA launch load left a raw-bound cookie; the clear that should discard it
    # is REJECTED. Unchecked, the solve re-ran the challenge, found that cookie already
    # in the jar and returned it with the persona UA. An unproven pair → no token.
    webview = FakeWebView(
        auto_pass=True, launch_self_mints=True, rejects=_is_cookie_clear
    )
    with pytest.raises(SolveError, match="clearBrowserCookies was rejected"):
        _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=proxy)
    assert webview.jar == _bound(_RAW_UA)  # the hazard was real: it is still there


def test_direct_solve_mints_nothing_when_the_browser_rejects_the_renavigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The persona re-load is REJECTED, so the page is still the raw-UA launch load;
    # tapping it mints a raw-bound cookie that was returned with the persona UA.
    webview = FakeWebView(rejects=_is_challenge_nav)
    with pytest.raises(SolveError, match="Page.navigate was rejected"):
        _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST)
    assert webview.taps == 0
    assert webview.challenge_loads == [_RAW_UA]


def test_proxied_solve_fails_at_once_when_the_browser_rejects_the_renavigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Proxied: the page is parked on the egress echo, so nothing could mint — but the
    # solve now fails at the rejected step instead of tapping blind to its deadline.
    webview = FakeWebView(rejects=_is_challenge_nav)
    with pytest.raises(SolveError, match="Page.navigate was rejected"):
        _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=_PROXY)
    assert webview.taps == 0


@pytest.mark.parametrize("proxy", [None, _PROXY], ids=["direct", "proxied"])
@pytest.mark.parametrize("absent", [None, ""], ids=["missing", "empty"])
def test_solve_returns_the_device_ua_when_the_first_ua_read_comes_back_empty(
    monkeypatch: pytest.MonkeyPatch, proxy: dict[str, str] | None, absent: str | None
) -> None:
    # PR #384 review (round 2): /json/version answered WITHOUT a User-Agent, so no
    # override was sent and the challenge ran under the raw device UA — but the read
    # counted as "nothing to rewrite", and the post-mint read (which now succeeds)
    # had the persona rewrite applied: a raw-bound cookie with the persona UA.
    webview = FakeWebView()
    pipeline = _pipeline(monkeypatch, webview)
    reads = iter([absent])
    monkeypatch.setattr(
        service, "webview_user_agent", lambda url, **k: next(reads, webview.device_ua)
    )

    result = pipeline.solve(_CHALLENGE_URL, _HOST, proxy=proxy)

    assert "Emulation.setUserAgentOverride" not in webview.methods
    assert result.user_agent == _RAW_UA
    assert result.cf_clearance == _bound(result.user_agent)


def test_solve_reports_no_ua_rather_than_a_guess_when_the_ua_is_never_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No read ever yields a UA: the token is kept (IN-01) with an EMPTY UA — never a
    # persona the challenge did not run under.
    webview = FakeWebView()
    pipeline = _pipeline(monkeypatch, webview)
    monkeypatch.setattr(service, "webview_user_agent", lambda url, **k: None)

    result = pipeline.solve(_CHALLENGE_URL, _HOST)

    assert result.user_agent == ""
    assert result.cf_clearance == _bound(_RAW_UA)


def test_override_user_agent_reports_an_absent_device_ua_as_not_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webview = FakeWebView()
    pipeline = _pipeline(monkeypatch, webview)
    monkeypatch.setattr(service, "webview_user_agent", lambda url, **k: None)
    assert (
        pipeline._override_user_agent(object(), 9222, command_id=12)  # type: ignore[arg-type]
        == "not_applied"
    )
    assert "Emulation.setUserAgentOverride" not in webview.methods


@pytest.mark.parametrize("proxy", [None, _PROXY], ids=["direct", "proxied"])
def test_solve_mints_nothing_when_the_challenge_navigation_reports_an_error(
    monkeypatch: pytest.MonkeyPatch, proxy: dict[str, str] | None
) -> None:
    # PR #384 review (round 3): ``Page.navigate`` answers normally but with
    # ``errorText`` — the navigation was aborted, so on the direct path the raw-UA
    # launch load is STILL the page and a tap on it mints a raw-bound cookie that was
    # returned with the persona UA. The reset step now fails on it, on both paths.
    webview = FakeWebView()
    webview.nav_error = "net::ERR_ABORTED"
    with pytest.raises(SolveError, match="did not load the page"):
        _pipeline(monkeypatch, webview).solve(_CHALLENGE_URL, _HOST, proxy=proxy)
    assert webview.taps == 0
