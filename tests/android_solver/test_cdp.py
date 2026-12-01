"""extract_clearance / webview_user_agent driven against a MOCKED CDP socket.

No real WebView, adb, or websocket is touched. Asserts host-scoped cookie
selection (cross-site cookies excluded) and UA parsing.
"""

from __future__ import annotations

import json

import pytest
from android_solver.cdp import (
    CdpCommandError,
    ClearanceCookie,
    cdp_call,
    cdp_call_checked,
    cdp_call_collecting,
    effective_user_agent,
    extract_clearance,
    wait_for_event,
    webview_user_agent,
)


class FakeCdpWs:
    """Mock CDP page websocket: replays a per-method result for each command id."""

    def __init__(self, results: dict[str, dict]) -> None:
        self._results = results
        self._pending: list[dict] = []
        self.closed = False

    def send(self, payload: str) -> None:
        msg = json.loads(payload)
        self._pending.append(
            {"id": msg["id"], "result": self._results.get(msg["method"], {})}
        )

    def recv(self) -> str:
        return json.dumps(self._pending.pop(0))

    def close(self) -> None:
        self.closed = True


def _factory(ws: FakeCdpWs):
    def make(url: str, *, timeout: float) -> FakeCdpWs:
        assert url  # sidecar-built devtools ws url
        return ws

    return make


def test_extract_clearance_returns_only_challenge_host_token() -> None:
    cookies = [
        {"name": "cf_clearance", "value": "OTHER_HOST_TOKEN", "domain": ".example.com"},
        {"name": "session", "value": "noise", "domain": ".mangadot.net"},
        {
            "name": "cf_clearance",
            "value": "MANGADOT_TOKEN",
            "domain": ".mangadot.net",
            "expires": 2000000000.0,
        },
    ]
    ws = FakeCdpWs({"Network.getAllCookies": {"cookies": cookies}})

    minted = extract_clearance(
        "ws://localhost:9222/devtools/page/ABC",
        "mangadot.net",
        ws_factory=_factory(ws),
    )

    assert minted == ClearanceCookie(value="MANGADOT_TOKEN", expires=2000000000.0)
    assert ws.closed is True


def test_extract_clearance_excludes_cross_site_cookie() -> None:
    cookies = [
        {"name": "cf_clearance", "value": "OTHER_HOST_TOKEN", "domain": ".example.com"},
    ]
    ws = FakeCdpWs({"Network.getAllCookies": {"cookies": cookies}})

    value = extract_clearance(
        "ws://localhost:9222/devtools/page/ABC",
        "mangadot.net",
        ws_factory=_factory(ws),
    )

    assert value is None


def test_extract_clearance_matches_subdomain_binding() -> None:
    cookies = [
        {"name": "cf_clearance", "value": "KAGANE_TOKEN", "domain": "kagane.to"},
    ]
    ws = FakeCdpWs({"Network.getAllCookies": {"cookies": cookies}})

    minted = extract_clearance(
        "ws://localhost:9222/devtools/page/XYZ",
        "www.kagane.to",
        ws_factory=_factory(ws),
    )

    assert minted is not None
    assert minted.value == "KAGANE_TOKEN"


def test_extract_clearance_normalizes_session_and_missing_expiry() -> None:
    # CDP reports a session cookie as expires=-1 and may omit the field entirely; both
    # mean "no known lifetime" → expires None (the gateway then refreshes reactively).
    for cookie in (
        {"name": "cf_clearance", "value": "TOK", "domain": "kagane.to", "expires": -1},
        {"name": "cf_clearance", "value": "TOK", "domain": "kagane.to"},
    ):
        ws = FakeCdpWs({"Network.getAllCookies": {"cookies": [cookie]}})
        minted = extract_clearance(
            "ws://localhost:9222/devtools/page/XYZ",
            "kagane.to",
            ws_factory=_factory(ws),
        )
        assert minted == ClearanceCookie(value="TOK", expires=None)


def test_extract_clearance_skips_invalid_value_and_selects_later_valid_cookie() -> None:
    # A malformed host-scoped cf_clearance (empty/non-string value) must NOT abort the
    # scan — a later valid host-scoped token in the same CDP payload wins.
    cookies = [
        {"name": "cf_clearance", "value": "", "domain": "kagane.to"},  # malformed
        {"name": "cf_clearance", "value": None, "domain": "kagane.to"},  # malformed
        {
            "name": "cf_clearance",
            "value": "GOOD_TOKEN",
            "domain": "kagane.to",
            "expires": 2000000000.0,
        },
    ]
    ws = FakeCdpWs({"Network.getAllCookies": {"cookies": cookies}})

    minted = extract_clearance(
        "ws://localhost:9222/devtools/page/XYZ",
        "kagane.to",
        ws_factory=_factory(ws),
    )

    assert minted == ClearanceCookie(value="GOOD_TOKEN", expires=2000000000.0)


def test_webview_user_agent_parses_json_version() -> None:
    ua = "Mozilla/5.0 (Linux; Android 11; redroid11_x86_64) Chrome/148 Mobile wv"
    payload = json.dumps({"Browser": "WebView", "User-Agent": ua}).encode()

    def fake_get(url: str, *, timeout: float) -> bytes:
        assert url.endswith("/json/version")
        return payload

    result = webview_user_agent("http://localhost:9222/json/version", http_get=fake_get)

    assert result == ua


class _FrameListWs:
    """Replays a fixed list of frames; records sent requests (261003-es9)."""

    def __init__(self, frames: list[dict]) -> None:
        self.frames = [json.dumps(f) for f in frames]
        self.sent: list[dict] = []

    def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    def recv(self) -> str:
        return self.frames.pop(0)

    def close(self) -> None:
        pass


def test_cdp_call_collecting_returns_events_before_matching_response() -> None:
    ev1 = {"method": "Network.requestWillBeSent", "params": {"requestId": "1"}}
    ev2 = {"method": "Network.responseReceived", "params": {"requestId": "1"}}
    after = {"method": "Network.loadingFinished", "params": {}}
    ws = _FrameListWs(
        [
            ev1,
            {"id": 99, "result": {"other": 1}},
            ev2,
            {"id": 7, "result": {"ok": 1}},
            after,
        ]
    )
    result, events = cdp_call_collecting(
        ws, "Runtime.evaluate", {"expression": "1"}, command_id=7
    )
    assert result == {"ok": 1}
    assert events == [ev1, ev2]  # the id=99 response is skipped, not an event
    assert ws.sent == [
        {"id": 7, "method": "Runtime.evaluate", "params": {"expression": "1"}}
    ]
    assert ws.frames == [json.dumps(after)]  # frames after the match are not consumed


def test_cdp_call_checked_raises_on_an_error_response() -> None:
    # PR #384 review: ``cdp_call`` flattens a REJECTED command to ``{}`` — the same
    # value a command that ran returns — so "did it apply" was unanswerable.
    rejected = {"id": 12, "error": {"code": -32601, "message": "not supported"}}
    assert cdp_call(_FrameListWs([rejected]), "Emulation.x", command_id=12) == {}
    with pytest.raises(CdpCommandError, match="not supported"):
        cdp_call_checked(_FrameListWs([rejected]), "Emulation.x", command_id=12)


def test_cdp_call_checked_returns_the_result_of_a_command_that_ran() -> None:
    ws = _FrameListWs(
        [{"method": "Page.frameNavigated", "params": {}}, {"id": 12, "result": {}}]
    )
    assert cdp_call_checked(ws, "Emulation.x", {"a": 1}, command_id=12) == {}
    assert ws.sent == [{"id": 12, "method": "Emulation.x", "params": {"a": 1}}]


# The exact UA every deployed redroid lane reports (ro.product.model redroid11_x86_64,
# ro.build.id RD2A.211001.002, com.android.webview 125.0.6422.113).
_REDROID_RAW_UA = (
    "Mozilla/5.0 (Linux; Android 11; redroid11_x86_64 Build/RD2A.211001.002; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
    "Mobile Safari/537.36"
)


def test_effective_user_agent_rewrites_redroid_device_to_real_persona() -> None:
    """261101-plw + mangadot-placeholder-pages: the emulator model AND its build token
    are rewritten together into a real Pixel-4 persona; everything else is untouched."""
    assert effective_user_agent(_REDROID_RAW_UA) == (
        "Mozilla/5.0 (Linux; Android 11; Pixel 4 Build/RQ3A.211001.001; wv) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
        "Mobile Safari/537.36"
    )
    # A model with no build token still lands on the full persona.
    assert effective_user_agent(
        "Mozilla/5.0 (Linux; Android 11; redroid11_x86_64)"
    ) == ("Mozilla/5.0 (Linux; Android 11; Pixel 4 Build/RQ3A.211001.001)")
    assert effective_user_agent(None) is None
    assert effective_user_agent("") == ""


def test_effective_user_agent_never_emits_the_placeholder_signature() -> None:
    """mangadot-placeholder-pages regression: the 261101-plw persona paired the phone
    model with the EMULATOR build id ("Pixel 4 Build/RD2A.211001.002") — the exact
    signature mangadot answers with its "Read at https://mangadot.net" placeholder on
    every page image. No rewritten UA may carry the emulator build id or model."""
    ua = effective_user_agent(_REDROID_RAW_UA)
    assert ua is not None
    assert "RD2A" not in ua
    assert "redroid" not in ua
    assert "Pixel 4 Build/RD2A" not in ua


def test_effective_user_agent_is_identity_for_a_real_device() -> None:
    """A UA with no emulator model passes through byte-for-byte (incl. the persona
    itself, so the rewrite is idempotent and the minted-UA readers agree)."""
    real = (
        "Mozilla/5.0 (Linux; Android 13; SM-S911B Build/TP1A.220624.014; wv) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
        "Mobile Safari/537.36"
    )
    assert effective_user_agent(real) == real
    persona = effective_user_agent(_REDROID_RAW_UA)
    assert effective_user_agent(persona) == persona


def test_wait_for_event_skips_responses_and_other_events() -> None:
    """261101-ryv: returns the matching event's params, skipping id frames/events."""
    ws = _FrameListWs(
        [
            {"method": "Debugger.scriptParsed", "params": {"scriptId": "1"}},
            {"id": 9, "result": {}},
            {"method": "Debugger.paused", "params": {"callFrames": [1]}},
        ]
    )
    assert wait_for_event(ws, "Debugger.paused", timeout_s=5.0) == {"callFrames": [1]}


def test_wait_for_event_zero_timeout_returns_none_without_reading() -> None:
    ws = _FrameListWs([{"method": "Debugger.paused", "params": {}}])
    assert wait_for_event(ws, "Debugger.paused", timeout_s=0.0) is None
    assert len(ws.frames) == 1
