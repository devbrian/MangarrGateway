"""CDP extraction of the Cloudflare clearance token + WebView User-Agent.

After the Turnstile checkbox is hardware-tapped (device.py), the cleared cookie
lives in the WebView's cookie jar. This module reads it over the Chrome DevTools
Protocol page websocket that ``AdbDevice.forward_devtools`` exposes:

  * ``extract_clearance`` opens the CDP page websocket with
    ``suppress_origin=True`` (Chrome 111+ REJECTS a localhost Origin header on the
    devtools socket — proven in debug ``mangadot-cf-linux-fingerprint``, EXP27),
    issues ``Network.getAllCookies``, and returns the cleared token VALUE scoped
    to the challenge host (cross-site cookies excluded).
  * ``webview_user_agent`` reads the ``User-Agent`` from CDP ``GET /json/version``
    (the WebView UA must travel with the token to the gateway's httpx leg).

SECURITY (threat T-10-01, mirrors antibot.py T-04-12): the clearance token VALUE
is NEVER logged or printed — only a redacted "captured clearance" event is
emitted. The grep gate in 10-01-PLAN enforces this discipline.

R1: this module imports ONLY the approved third-party dep (``websocket-client``,
lazily) and the stdlib — never anything from ``src/manga_gateway``.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.request
from typing import Any, NamedTuple, Protocol, cast

_log = logging.getLogger("android_solver.cdp")

# CDP / Network cookie name for the Cloudflare clearance token.
_CLEARANCE_COOKIE = "cf_clearance"


class ClearanceCookie(NamedTuple):
    """A minted ``cf_clearance`` cookie: its VALUE + the wall-clock epoch it expires.

    ``expires`` is the CDP cookie ``expires`` field (Unix epoch seconds) when the site
    set a real lifetime (the Cloudflare "Challenge Passage" TTL), or ``None`` for a
    session cookie / a missing-or-non-positive value (CDP uses ``-1`` for session
    cookies). The expiry lets the gateway re-mint the clearance proactively BEFORE it
    lapses (off the request hot path) instead of only reactively on a 403. The
    ``value`` is NEVER logged (T-10-01); the expiry is non-sensitive.
    """

    value: str
    expires: float | None


_DEFAULT_WS_TIMEOUT = 15.0
_DEFAULT_HTTP_TIMEOUT = 10.0


class WebSocketLike(Protocol):
    """Minimal CDP page-websocket surface (so tests inject a MOCK socket)."""

    def send(self, payload: str) -> None: ...
    def recv(self) -> str | bytes: ...
    def close(self) -> None: ...


class WebSocketFactory(Protocol):
    def __call__(self, url: str, *, timeout: float) -> WebSocketLike: ...


class HttpGetter(Protocol):
    def __call__(self, url: str, *, timeout: float) -> bytes: ...


def _default_ws_factory(url: str, *, timeout: float) -> WebSocketLike:
    """Open a real CDP page websocket via websocket-client (lazy import)."""
    from websocket import create_connection

    # Chrome 111+ rejects a localhost Origin on the devtools socket → suppress it.
    return cast(
        WebSocketLike,
        create_connection(url, timeout=timeout, suppress_origin=True),
    )


def _default_http_get(url: str, *, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 — devtools http URL is sidecar-built
        return cast(bytes, resp.read())


def _belongs_to_host(cookie: dict[str, Any], host: str) -> bool:
    """True if ``cookie`` is bound to ``host`` (or a parent domain thereof).

    Mirrors ``antibot.py::_belongs_to_host`` (copied, NOT imported — R1). CDP
    cookie dicts carry ``domain`` with or without a leading dot; both denote
    subdomain-inclusive binding. Cross-site cookies are excluded.
    """
    if not host:
        return False
    raw = cookie.get("domain") or ""
    if not raw:
        return False
    domain = raw.lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


class CdpCommandError(RuntimeError):
    """The browser answered a CDP command with an ``error`` frame (it did NOT run)."""


def _recv_message(ws: WebSocketLike, command_id: int) -> dict[str, Any]:
    """Read CDP frames until the response matching ``command_id`` arrives."""
    while True:
        raw = ws.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        message = json.loads(raw)
        if message.get("id") == command_id:
            return cast(dict[str, Any], message)


def _recv_result(ws: WebSocketLike, command_id: int) -> dict[str, Any]:
    """The matching response's ``result`` payload (``{}`` for an ``error`` frame)."""
    return cast(dict[str, Any], _recv_message(ws, command_id).get("result", {}))


def cdp_call(
    ws: WebSocketLike,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    command_id: int,
) -> dict[str, Any]:
    """Send one CDP command over ``ws`` and return its ``result`` payload.

    Shared by ``extract_clearance`` and ``turnstile.locate_checkbox`` so the
    request/response framing lives in one place.
    """
    request: dict[str, Any] = {"id": command_id, "method": method}
    if params:
        request["params"] = params
    ws.send(json.dumps(request))
    return _recv_result(ws, command_id)


def cdp_call_checked(
    ws: WebSocketLike,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    command_id: int,
) -> dict[str, Any]:
    """Like ``cdp_call``, but RAISE :class:`CdpCommandError` on an ``error`` response.

    ``cdp_call`` flattens a rejected command to ``{}`` — indistinguishable from the
    empty ``result`` of a command that ran. For a command whose only signal IS that it
    ran (``Emulation.setUserAgentOverride``), the caller must be able to tell the two
    apart (PR #384 review). The error ``message`` is browser-authored protocol text
    (no token / cookie value).
    """
    request: dict[str, Any] = {"id": command_id, "method": method}
    if params:
        request["params"] = params
    ws.send(json.dumps(request))
    message = _recv_message(ws, command_id)
    error = message.get("error")
    if error is not None:
        detail = error.get("message") if isinstance(error, dict) else error
        raise CdpCommandError(f"{method} rejected: {detail}")
    return cast(dict[str, Any], message.get("result", {}))


def cdp_call_collecting(
    ws: WebSocketLike,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    command_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Like ``cdp_call``, but also return the CDP events seen before the response.

    Returns ``(result, events)`` — ``events`` are the event frames (a ``method`` and
    no ``id``) that arrived before the matching ``command_id`` response: the events
    ``_recv_result`` drops (261003-mangaball-webview-images). Responses to other ids
    are skipped; frames after the match are left unread.
    """
    request: dict[str, Any] = {"id": command_id, "method": method}
    if params:
        request["params"] = params
    ws.send(json.dumps(request))
    events: list[dict[str, Any]] = []
    while True:
        raw = ws.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        message = json.loads(raw)
        if message.get("id") == command_id:
            return cast(dict[str, Any], message.get("result", {})), events
        if "method" in message and "id" not in message:
            events.append(message)


def wait_for_event(
    ws: WebSocketLike, method: str, *, timeout_s: float
) -> dict[str, Any] | None:
    """Read CDP frames until an event named ``method`` arrives; return its ``params``.

    Responses (id frames) and other events are skipped. Returns ``None`` once
    ``timeout_s`` elapses (immediately when it is ``0``). Socket/websocket timeouts
    propagate — the caller swallows them (261101-ryv: waits for ``Debugger.paused``
    after the comix signed-client XHR breakpoint trigger).
    """
    # ponytail: one recv can block up to the socket timeout (_WS_TIMEOUT_S, 15 s) —
    # the deadline is only checked between frames; fine because Debugger.enable
    # floods scriptParsed events. Use a select()-based wait if that ever bites.
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        raw = ws.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        message = json.loads(raw)
        if message.get("method") == method:
            return cast(dict[str, Any], message.get("params", {}))
    return None


def extract_clearance(
    devtools_ws_url: str,
    host: str,
    *,
    ws_factory: WebSocketFactory | None = None,
    timeout: float = _DEFAULT_WS_TIMEOUT,
    command_id: int = 1,
) -> ClearanceCookie | None:
    """Return the cleared cookie (value + expiry) scoped to ``host``, or ``None``.

    Opens the CDP page websocket (``suppress_origin=True``), issues
    ``Network.getAllCookies``, and selects the host-scoped token. The token value is
    returned to the caller but never logged here; the cookie's ``expires`` (epoch
    seconds, or ``None`` for a session/unknown lifetime) rides alongside it so the
    gateway can refresh the clearance ahead of its lapse.
    """
    factory = ws_factory or _default_ws_factory
    ws = factory(devtools_ws_url, timeout=timeout)
    try:
        result = cdp_call(ws, "Network.getAllCookies", command_id=command_id)
    finally:
        ws.close()

    cookies = result.get("cookies", [])
    minted = _select_host_clearance(cookies, host)
    if minted is not None:
        # Redacted event ONLY — the token value never reaches the logs (T-10-01).
        # The expiry is non-sensitive and aids field diagnosis of refresh cadence.
        _log.info("captured clearance for host %s (expires %s)", host, minted.expires)
    else:
        _log.warning("no host-scoped clearance cookie found for host %s", host)
    return minted


def _select_host_clearance(
    cookies: list[dict[str, Any]], host: str
) -> ClearanceCookie | None:
    for cookie in cookies:
        if cookie.get("name") == _CLEARANCE_COOKIE and _belongs_to_host(cookie, host):
            value = cookie.get("value")
            # Skip a malformed host match (empty/non-string value) and keep scanning —
            # a later host-scoped cf_clearance in the same payload may be valid.
            if not isinstance(value, str) or not value:
                continue
            return ClearanceCookie(value=value, expires=_cookie_expires(cookie))
    return None


def _cookie_expires(cookie: dict[str, Any]) -> float | None:
    """Normalize a CDP cookie's ``expires`` → a positive epoch float, else ``None``.

    CDP reports ``expires`` as Unix epoch seconds, or ``-1`` for a session cookie; a
    missing / non-positive / non-numeric value all mean "no known lifetime" → ``None``
    (the gateway then falls back to reactive-only re-solve for that source).
    """
    raw = cookie.get("expires")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw > 0 else None


# 261101-plw: mangadot.net's Cloudflare WAF BLOCKS the WebView's literal emulator
# model (``redroid11_x86_64``) outright — "Sorry, you have been blocked", no challenge
# rendered — while the SAME UA with any phone model gets the solvable managed
# challenge (verified with curl through the residential pool, direct and proxied).
# Every navigation therefore runs under the rewritten UA
# (``Emulation.setUserAgentOverride``) and the minted clearance is bound to that same
# string (D-40: a cf_clearance replays only under its issuing UA).
#
# mangadot-placeholder-pages (2026-11-30): rewriting ONLY the model left the redroid
# EMULATOR build id in place — ``Pixel 4 Build/RD2A.211001.002``, a model+build pairing
# no real Pixel 4 ever shipped (RD2A is the AOSP/redroid emulator build every lane's
# device reports). mangadot now keys an anti-scraper placeholder on exactly that
# signature: every page image comes back HTTP 200 as the same 900x1280 "Read at
# https://mangadot.net" WebP, which Pillow accepts, so jobs "completed" with no real
# pages. Live token pinpoint (headed Patchright, each UA cleared on its own): dropping
# the Build token, or swapping in a REAL Pixel-4 build id, serves the real page; the
# WebView ``; wv`` / ``Version/4.0`` markers are NOT the trigger. Because the
# cf_clearance is UA-bound, the gateway's image GET can only change UA by MINTING under
# a different one — so the model AND its build token are rewritten TOGETHER here into
# one coherent real-device persona: a Pixel 4 on its Android-11 release build
# ``RQ3A.211001.001``. The persona is Android-11-specific (matches the redroid11 image
# every lane runs — ``ro.build.version.release`` 11); a newer redroid image needs a
# matching persona so the ``Android N`` token stays consistent.
_UA_DEVICE_REWRITE = re.compile(r"redroid\d+_x86(?:_64)?(?:\s+Build/[^;)\s]+)?")
_UA_DEVICE_REPLACEMENT = "Pixel 4 Build/RQ3A.211001.001"


def effective_user_agent(raw: str | None) -> str | None:
    """``raw`` with the redroid emulator device rewritten to a real phone persona.

    The emulator model (261101-plw) AND the emulator build token that follows it
    (mangadot-placeholder-pages) are replaced together, so the result never pairs a
    phone model with the emulator build id. Identity for a UA that carries no emulator
    model (and for ``None``/empty).
    """
    if not raw:
        return raw
    return _UA_DEVICE_REWRITE.sub(_UA_DEVICE_REPLACEMENT, raw)


def webview_user_agent(
    devtools_http_url: str,
    *,
    http_get: HttpGetter | None = None,
    timeout: float = _DEFAULT_HTTP_TIMEOUT,
) -> str | None:
    """Read the WebView ``User-Agent`` from CDP ``GET /json/version``."""
    getter = http_get or _default_http_get
    payload = getter(devtools_http_url, timeout=timeout)
    data = json.loads(payload)
    return cast("str | None", data.get("User-Agent"))
