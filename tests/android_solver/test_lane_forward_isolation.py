"""Two solver lanes running concurrently each keep their OWN devtools forward.

mangadot-placeholder-pages (follow-up, 2026-12-01): every lane's ``AdbDevice`` used to
forward the same local ``tcp:9222`` in the ONE sidecar adb server. adb keys its forward
table by local port alone (verified on the deployed sidecar's adb 1.0.41):

  * ``adb -s <laneB> forward tcp:9222 ...`` while lane A holds 9222 silently REBINDS the
    port to lane B's device, so lane A's next CDP call reaches lane B's WebView
    ("No such target id");
  * ``adb -s <laneB> forward --remove tcp:9222`` ignores ``-s`` and deletes the forward
    lane A is using ("Connection refused").

Either way a mangadot solve overlapping a kagane solve or a comix eval failed with
"clearance not minted ... before deadline" even though its own WebView held the cookie.

These tests drive the REAL ``AdbDevice`` + ``AndroidSolvePipeline.solve`` on two lanes
in two threads, against a fake adb server that models exactly those forward semantics
and a fake devtools network that routes ``localhost:<port>`` through that forward table.
No real adb, device, or socket is touched.
"""

from __future__ import annotations

import functools
import json
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import pytest
from android_solver.device import AdbDevice, CommandResult
from android_solver.service import AndroidSolvePipeline, SolveCancelled, SolveResult

from android_solver import cdp, service

_WAIT_S = 5.0  # bound on every cross-thread hand-off so a regression fails, never hangs
_RAW_UA = (
    "Mozilla/5.0 (Linux; Android 11; redroid11_x86_64 Build/RD2A.211001.002; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 "
    "Mobile Safari/537.36"
)


class _Lane:
    """One redroid device behind the shared adb server: its WebView pid, its single
    CDP page target, and its cookie jar (a cf_clearance for this lane's host)."""

    def __init__(self, serial: str, *, pid: int, host: str) -> None:
        self.serial = serial
        self.pid = pid
        self.host = host
        self.page_id = f"page-{serial}"
        self.clearance = f"clr-{serial}"

    def cookies(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "cf_clearance",
                "value": self.clearance,
                "domain": f".{self.host}",
                "expires": 1_900_000_000.0,
            }
        ]


class FakeAdbServer:
    """The ONE adb server every lane shares, with adb's real forward-table semantics.

    ``forward tcp:0`` binds a fresh port and prints it; ``forward tcp:N`` on a held port
    REBINDS it to the calling serial; ``forward --remove tcp:N`` deletes the entry
    whoever owns it (the serial is ignored) and fails if there is none.
    """

    def __init__(self, lanes: list[_Lane]) -> None:
        self.lanes = {lane.serial: lane for lane in lanes}
        self.forwards: dict[int, str] = {}  # local port -> serial
        self.allocated: dict[str, list[int]] = {s: [] for s in self.lanes}
        self.after_forward: dict[str, Callable[[], None]] = {}
        self.after_remove: dict[str, Callable[[], None]] = {}
        self._next_port = 40000
        self._lock = threading.Lock()

    def owner(self, port: int) -> _Lane | None:
        with self._lock:
            serial = self.forwards.get(port)
        return self.lanes[serial] if serial is not None else None

    def snapshot(self) -> dict[int, str]:
        with self._lock:
            return dict(self.forwards)

    def __call__(self, argv: list[str], *, timeout: float) -> CommandResult:
        assert argv[0] == "adb"
        args = argv[1:]
        serial = ""
        if args[:1] == ["-s"]:
            serial, args = args[1], args[2:]
        stdout = b""
        returncode = 0
        hook: Callable[[], None] | None = None
        if args[:1] == ["forward"] and args[1] == "--remove":
            port = int(args[2].removeprefix("tcp:"))
            with self._lock:
                if port in self.forwards:
                    del self.forwards[port]  # whoever owns it — adb ignores -s here
                else:
                    returncode = 1
            hook = self.after_remove.get(serial)
        elif args[:1] == ["forward"]:
            lane = self.lanes[serial]
            assert args[2] == f"localabstract:webview_devtools_remote_{lane.pid}"
            requested = int(args[1].removeprefix("tcp:"))
            with self._lock:
                if requested == 0:
                    port = self._next_port
                    self._next_port += 1
                    stdout = f"{port}\n".encode()
                else:
                    port = requested
                self.forwards[port] = serial  # a held port is silently rebound
                self.allocated[serial].append(port)
            hook = self.after_forward.get(serial)
        elif args[:2] == ["shell", "pidof"]:
            stdout = f"{self.lanes[serial].pid}\n".encode()
        elif args[:3] == ["shell", "wm", "size"]:
            stdout = b"Physical size: 1080x1920\n"
        # connect / am force-stop / pm clear / am start / input tap: succeed silently.
        if hook is not None:
            hook()
        return CommandResult(argv=list(argv), returncode=returncode, stdout=stdout)


class _LaneWs:
    """A CDP page websocket on one lane's WebView (enough of CDP for a warm solve)."""

    def __init__(self, lane: _Lane) -> None:
        self.lane = lane
        self._queue: list[str] = []

    def send(self, payload: str) -> None:
        msg = json.loads(payload)
        method = msg["method"]
        result: dict[str, Any] = {}
        if method == "Page.getFrameTree":
            result = {"frameTree": {"frame": {"url": f"https://{self.lane.host}/"}}}
        elif method == "Network.getAllCookies":
            result = {"cookies": self.lane.cookies()}
        elif method == "Runtime.evaluate":
            expression = msg.get("params", {}).get("expression", "")
            value: Any = [1080, 1920] if "innerWidth" in expression else False
            result = {"result": {"value": value}}
        self._queue.append(json.dumps({"id": msg["id"], "result": result}))

    def recv(self) -> str:
        return self._queue.pop(0)

    def close(self) -> None:
        return None


class FakeDevtoolsNetwork:
    """``localhost:<port>`` inside the sidecar: each port reaches whichever device the
    adb forward table maps it to RIGHT NOW (like the real adb listener).

    Shared by every lane (one network namespace), so calls are attributed to the
    calling lane by thread name; ``after_json`` hooks are keyed the same way.
    """

    def __init__(self, server: FakeAdbServer) -> None:
        self.server = server
        self.urls: dict[str, list[str]] = {}
        self.after_json: dict[str, Callable[[], None]] = {}
        self._lock = threading.Lock()

    def _record(self, url: str) -> str:
        caller = threading.current_thread().name
        with self._lock:
            self.urls.setdefault(caller, []).append(url)
        return caller

    def _route(self, url: str) -> tuple[int, _Lane]:
        port = urlsplit(url).port
        assert port is not None, url
        lane = self.server.owner(port)
        if lane is None:
            raise ConnectionRefusedError(111, f"Connection refused: localhost:{port}")
        return port, lane

    def http_get(self, url: str, *, timeout: float) -> bytes:
        caller = self._record(url)
        port, lane = self._route(url)
        path = urlsplit(url).path
        if path == "/json/version":
            return json.dumps({"User-Agent": _RAW_UA}).encode()
        assert path == "/json", url
        # Chrome builds webSocketDebuggerUrl from the request's Host header.
        body = json.dumps(
            [
                {
                    "type": "page",
                    "webSocketDebuggerUrl": (
                        f"ws://localhost:{port}/devtools/page/{lane.page_id}"
                    ),
                }
            ]
        ).encode()
        hook = self.after_json.get(caller)
        if hook is not None:
            hook()
        return body

    def ws_factory(self, url: str, *, timeout: float) -> _LaneWs:
        self._record(url)
        _, lane = self._route(url)
        page_id = urlsplit(url).path.rsplit("/", 1)[-1]
        if page_id != lane.page_id:
            # What the real WebView answers when the forward reaches another device.
            raise ConnectionError(
                f"Handshake status 500 Internal Server Error: No such target id: "
                f"{page_id}"
            )
        return _LaneWs(lane)


_MANGADOT = _Lane("redroid:5555", pid=1111, host="mangadot.net")
_KAGANE = _Lane("redroid-kagane:5555", pid=2222, host="kagane.moe")


@pytest.fixture
def server() -> FakeAdbServer:
    return FakeAdbServer([_MANGADOT, _KAGANE])


@pytest.fixture
def network(
    server: FakeAdbServer, monkeypatch: pytest.MonkeyPatch
) -> FakeDevtoolsNetwork:
    net = FakeDevtoolsNetwork(server)
    # The solve's cookie polls (_host_already_cleared / _tap_until_cleared) open their
    # own page websocket via cdp.extract_clearance — route those through the same
    # forward table as every other devtools call.
    monkeypatch.setattr(
        service,
        "extract_clearance",
        functools.partial(cdp.extract_clearance, ws_factory=net.ws_factory),
    )
    return net


def _pipeline(
    server: FakeAdbServer, network: FakeDevtoolsNetwork, lane: _Lane
) -> AndroidSolvePipeline:
    return AndroidSolvePipeline(
        AdbDevice(lane.serial, runner=server),  # production default: no pinned port
        timeout_s=10.0,
        tap_poll_deadline_s=1.0,
        ws_factory=network.ws_factory,
        http_get=network.http_get,
        launch_settle_s=0.0,
        poll_interval_s=0.01,
        frame_poll_interval_s=0.01,
    )


def _run_concurrently(
    jobs: dict[str, Callable[[], SolveResult]],
    done: dict[str, threading.Event],
) -> dict[str, SolveResult | BaseException]:
    outcomes: dict[str, SolveResult | BaseException] = {}

    def runner(name: str, job: Callable[[], SolveResult]) -> None:
        try:
            outcomes[name] = job()
        except BaseException as exc:  # noqa: BLE001 — surfaced by the assertions below
            outcomes[name] = exc
        finally:
            done[name].set()

    threads = [
        threading.Thread(target=runner, args=(name, job), name=f"lane-{name}")
        for name, job in jobs.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4 * _WAIT_S)
        assert not thread.is_alive(), "a lane thread hung"
    return outcomes


def _ports_used(network: FakeDevtoolsNetwork, lane_thread: str) -> set[int]:
    ports = {urlsplit(u).port for u in network.urls[lane_thread]}
    return {p for p in ports if p is not None}


def _assert_each_lane_used_only_its_own_forward(
    server: FakeAdbServer, network: FakeDevtoolsNetwork
) -> None:
    (mangadot_port,) = server.allocated[_MANGADOT.serial]
    (kagane_port,) = server.allocated[_KAGANE.serial]
    assert mangadot_port != kagane_port
    # Every devtools call of each lane (/json, /json/version, the page websocket, each
    # cookie poll) went to that lane's own forward port and nothing else.
    assert _ports_used(network, "lane-mangadot") == {mangadot_port}
    assert _ports_used(network, "lane-kagane") == {kagane_port}


def test_one_lanes_teardown_leaves_the_other_lanes_forward_in_place(
    server: FakeAdbServer, network: FakeDevtoolsNetwork
) -> None:
    """Lane B runs a whole solve (forward → CDP → teardown) while lane A holds a live
    forward; A's forward survives B's teardown and A mints A's own cookie."""
    done = {"mangadot": threading.Event(), "kagane": threading.Event()}
    mangadot_forwarded = threading.Event()
    table_after_kagane_teardown: dict[int, str] = {}

    def mangadot_after_forward() -> None:
        mangadot_forwarded.set()
        assert done["kagane"].wait(_WAIT_S)  # A's forward is live for B's whole solve

    def kagane_after_remove() -> None:
        table_after_kagane_teardown.update(server.snapshot())

    server.after_forward[_MANGADOT.serial] = mangadot_after_forward
    server.after_remove[_KAGANE.serial] = kagane_after_remove

    mangadot = _pipeline(server, network, _MANGADOT)
    kagane = _pipeline(server, network, _KAGANE)

    def kagane_job() -> SolveResult:
        assert mangadot_forwarded.wait(_WAIT_S)
        return kagane.solve("https://kagane.moe/", "kagane.moe")

    outcomes = _run_concurrently(
        {
            "mangadot": lambda: mangadot.solve("https://mangadot.net/", "mangadot.net"),
            "kagane": kagane_job,
        },
        done,
    )

    # B's teardown removed ONLY B's forward: A's is still there, still A's device.
    (mangadot_port,) = server.allocated[_MANGADOT.serial]
    assert table_after_kagane_teardown == {mangadot_port: _MANGADOT.serial}
    for name, lane in (("mangadot", _MANGADOT), ("kagane", _KAGANE)):
        result = outcomes[name]
        assert isinstance(result, SolveResult), f"{name} lane failed: {result!r}"
        assert result.cf_clearance == lane.clearance
        assert result.host == lane.host
    _assert_each_lane_used_only_its_own_forward(server, network)
    assert server.snapshot() == {}  # each op removed exactly the forward it created


def test_a_lanes_forward_never_redirects_another_lanes_cdp_calls(
    server: FakeAdbServer, network: FakeDevtoolsNetwork
) -> None:
    """Lane B forwards while lane A is mid-solve (between page discovery and its CDP
    session + cookie polls); A must keep talking to A's WebView, never B's."""
    done = {"mangadot": threading.Event(), "kagane": threading.Event()}
    mangadot_discovered = threading.Event()
    kagane_forwarded = threading.Event()

    def mangadot_after_json() -> None:
        if not mangadot_discovered.is_set():
            mangadot_discovered.set()
            assert kagane_forwarded.wait(_WAIT_S)

    def kagane_after_forward() -> None:
        kagane_forwarded.set()
        assert done["mangadot"].wait(_WAIT_S)  # B's forward is live for A's CDP work

    network.after_json["lane-mangadot"] = mangadot_after_json
    server.after_forward[_KAGANE.serial] = kagane_after_forward

    mangadot = _pipeline(server, network, _MANGADOT)
    kagane = _pipeline(server, network, _KAGANE)

    def kagane_job() -> SolveResult:
        assert mangadot_discovered.wait(_WAIT_S)
        return kagane.solve("https://kagane.moe/", "kagane.moe")

    outcomes = _run_concurrently(
        {
            "mangadot": lambda: mangadot.solve("https://mangadot.net/", "mangadot.net"),
            "kagane": kagane_job,
        },
        done,
    )

    for name, lane in (("mangadot", _MANGADOT), ("kagane", _KAGANE)):
        result = outcomes[name]
        assert isinstance(result, SolveResult), f"{name} lane failed: {result!r}"
        assert result.cf_clearance == lane.clearance
    _assert_each_lane_used_only_its_own_forward(server, network)
    assert server.snapshot() == {}


@pytest.mark.parametrize("failure", ["cdp", "cancel"])
def test_a_failed_solve_removes_its_own_forward_and_no_other(
    failure: str, server: FakeAdbServer, network: FakeDevtoolsNetwork
) -> None:
    """#275 teardown on the error/cancel path removes exactly the failing op's forward;
    a concurrent lane's forward is untouched."""
    # Lane B (kagane) holds a live forward the whole time lane A fails.
    kagane_device = AdbDevice(_KAGANE.serial, runner=server)
    kagane_port = kagane_device.forward_devtools(_KAGANE.pid)

    cancel = threading.Event()
    mangadot = _pipeline(server, network, _MANGADOT)
    if failure == "cdp":

        def ws_factory(url: str, *, timeout: float) -> _LaneWs:
            network.ws_factory(url, timeout=timeout)
            raise OSError("devtools socket dropped")

        mangadot._ws_factory = ws_factory
        expected: type[BaseException] = OSError
    else:
        server.after_forward[_MANGADOT.serial] = cancel.set
        expected = SolveCancelled

    with pytest.raises(expected):
        mangadot.solve("https://mangadot.net/", "mangadot.net", cancel)

    assert len(server.allocated[_MANGADOT.serial]) == 1
    assert server.snapshot() == {kagane_port: _KAGANE.serial}
