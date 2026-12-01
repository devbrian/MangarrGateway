"""An eval returns a cf_clearance ONLY with the UA it was issued under (D-40).

PR #384 review, round 2. ``/eval`` with clearance reports the PERSONA UA, but the
cookie it reads from the jar may predate the CDP session's UA override:
``_ensure_webview_alive`` relaunches the WebView with ``am start`` (raw device UA), and
a page that comes up already cleared + hydrated takes the warm fast path — no
navigation — so a raw-issued cookie was returned paired with the persona UA.

Same oracle and fake as ``test_solve_ua_binding`` (a cookie is bound to the UA its
challenge page was LOADED under), driving the REAL
``AndroidSolvePipeline.eval_in_webview``. The page-holder invariants are asserted on
every scenario: the eval VALUE is always returned, the warm fast path still skips the
navigation, and the jar is NEVER cleared and the device NEVER cold-wiped.
"""

from __future__ import annotations

from typing import Any

import pytest
from android_solver.cdp import ClearanceCookie
from android_solver.device import AdbError
from android_solver.service import AndroidSolvePipeline

from android_solver import service
from tests.android_solver.test_solve_ua_binding import (
    _CHALLENGE_URL,
    _HOST,
    _PERSONA_UA,
    _RAW_UA,
    FakeWebView,
    _bound,
    _pipeline,
)

_VALUE = {"chapters": [1, 2, 3]}


class EvalWebView(FakeWebView):
    """``FakeWebView`` plus what an eval needs: a process, a page state, a jar.

    ``challenged`` = a challenge load does NOT pass by itself: the page stays on the
    interstitial until the eval's clear runs, which issues a cookie bound to the UA the
    page was loaded under. Otherwise a load comes up cleared + hydrated at once and
    issues nothing (the jar is left as it was).
    """

    def __init__(self, *, challenged: bool = True, running: bool = True) -> None:
        super().__init__()
        self.challenged = challenged
        self.running = running
        self.hydrated = False
        self.wipes = 0
        self.jar_reads = 0
        # A response to a request the OLD document sent under the raw device UA that
        # is still in flight when the eval navigates: it lands (and sets the cookie)
        # after the navigate is sent but before the new document commits.
        self.late_raw_response = False

    def _before_commit(self) -> None:
        if self.late_raw_response:
            self.jar = _bound(_RAW_UA)
            self.late_raw_response = False

    def force_stop_and_clear(self) -> None:
        self.wipes += 1
        super().force_stop_and_clear()

    def pidof(self) -> int:
        if not self.running:
            raise AdbError("pidof: no such process")
        return 4321

    def launch_url(self, url: str) -> None:
        super().launch_url(url)
        self.running = True

    def _load_challenge(self, ua: str) -> None:
        super()._load_challenge(ua)
        self.hydrated = not self.challenged

    def clear_challenge(self) -> None:
        """The eval's clear-if-challenged: the interstitial issues a cookie."""
        if not self.hydrated:
            assert self.page_ua is not None
            self.jar = _bound(self.page_ua)
            self.hydrated = True

    def cdp_call(
        self,
        ws: Any,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        command_id: int,
    ) -> dict[str, Any]:
        if method == "Runtime.evaluate" and command_id == service._EVAL_CMD_ID:
            self.methods.append(method)
            return {"result": {"value": _VALUE}}
        return super().cdp_call(ws, method, params, command_id=command_id)

    def extract_clearance(self, ws_url: str, host: str) -> ClearanceCookie | None:
        self.jar_reads += 1
        return super().extract_clearance(ws_url, host)


def _eval_pipeline(
    monkeypatch: pytest.MonkeyPatch, webview: EvalWebView
) -> AndroidSolvePipeline:
    pipeline = _pipeline(monkeypatch, webview)
    monkeypatch.setattr(
        pipeline, "_is_hydrated_comix_page", lambda ws, host: webview.hydrated
    )
    monkeypatch.setattr(
        pipeline,
        "_clear_challenge_if_present",
        lambda ws, ws_url, host, cancel, deadline: webview.clear_challenge(),
    )
    monkeypatch.setattr(pipeline, "_wait_for_hydration", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_ensure_api_client", lambda *a, **k: None)
    return pipeline


def _eval(pipeline: AndroidSolvePipeline, **kwargs: Any) -> Any:
    return pipeline.eval_in_webview(_CHALLENGE_URL, _HOST, "extract()", **kwargs)


def _assert_warm_state_untouched(webview: EvalWebView) -> None:
    assert webview.wipes == 0  # never force-stop + pm clear
    assert "Network.clearBrowserCookies" not in webview.methods


def test_relaunched_page_cleared_under_the_raw_ua_is_not_paired_with_the_persona(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reviewer's sequence: the WebView process died; ``_ensure_webview_alive``
    # relaunches it with ``am start`` (RAW UA) and that load clears by itself, leaving
    # a raw-issued cookie. The override then applies, the page is hydrated → fast path,
    # no navigation. Before: (value, raw-bound cookie + persona UA).
    webview = EvalWebView(challenged=False, running=False)
    webview.launch_self_mints = True
    pipeline = _eval_pipeline(monkeypatch, webview)

    value, clearance = _eval(pipeline, with_clearance=True)

    assert value == _VALUE  # the eval itself is unaffected
    assert clearance is None  # raw-issued cookie: withheld, never mis-paired
    assert webview.jar == _bound(_RAW_UA)  # ...and left in the jar, untouched
    assert "Page.navigate" not in webview.methods  # warm fast path kept
    _assert_warm_state_untouched(webview)


def test_cookie_issued_under_the_persona_in_this_session_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Page not hydrated → navigate under the applied override → the clear issues a
    # cookie under the persona → returned, correctly paired.
    webview = EvalWebView()
    webview.page_ua = None
    pipeline = _eval_pipeline(monkeypatch, webview)

    value, clearance = _eval(pipeline, with_clearance=True)

    assert value == _VALUE
    assert clearance is not None
    assert clearance.user_agent == _PERSONA_UA
    assert clearance.cf_clearance == _bound(clearance.user_agent)
    assert webview.challenge_loads == [_PERSONA_UA]
    _assert_warm_state_untouched(webview)


def test_warm_fast_path_keeps_returning_the_cookie_it_saw_issued_under_the_persona(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webview = EvalWebView()
    pipeline = _eval_pipeline(monkeypatch, webview)
    _, first = _eval(pipeline, with_clearance=True)  # navigates + clears (persona)
    navs = webview.methods.count("Page.navigate")

    value, again = _eval(pipeline, with_clearance=True)  # warm: fast path

    assert webview.methods.count("Page.navigate") == navs  # no re-navigation
    assert value == _VALUE
    assert first is not None and again is not None
    assert again.cf_clearance == first.cf_clearance == _bound(_PERSONA_UA)
    assert again.user_agent == _PERSONA_UA
    _assert_warm_state_untouched(webview)


def test_pre_existing_cookie_that_a_persona_load_did_not_reissue_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A raw-issued cookie is already in the jar; this session navigates under the
    # persona but the load passes WITHOUT a new cookie being issued. The cookie's
    # issuer is still the raw UA → withheld.
    webview = EvalWebView(challenged=False)
    webview.jar = _bound(_RAW_UA)
    pipeline = _eval_pipeline(monkeypatch, webview)

    value, clearance = _eval(pipeline, with_clearance=True)

    assert value == _VALUE
    assert "Page.navigate" in webview.methods
    assert clearance is None
    _assert_warm_state_untouched(webview)


def test_withheld_clearance_self_heals_when_the_persona_session_reissues_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Withheld first (raw-issued, fast path) …
    webview = EvalWebView(challenged=False, running=False)
    webview.launch_self_mints = True
    pipeline = _eval_pipeline(monkeypatch, webview)
    assert _eval(pipeline, with_clearance=True)[1] is None
    # … then Cloudflare re-challenges a later eval's persona load and issues afresh.
    webview.challenged, webview.hydrated = True, False

    _, clearance = _eval(pipeline, with_clearance=True)

    assert clearance is not None
    assert clearance.cf_clearance == _bound(clearance.user_agent) == _bound(_PERSONA_UA)
    _assert_warm_state_untouched(webview)


@pytest.mark.parametrize("running", [True, False], ids=["warm", "relaunched"])
def test_plain_data_eval_is_unchanged_and_never_reads_the_jar(
    monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    # Comix's search / recent / manifest evals pass no ``with_clearance``: bare value
    # back, fast path, and not one extra CDP cookie read.
    webview = EvalWebView(challenged=False, running=running)
    if running:
        webview.page_ua, webview.hydrated = _PERSONA_UA, True
    pipeline = _eval_pipeline(monkeypatch, webview)

    assert _eval(pipeline) == _VALUE

    assert webview.jar_reads == 0
    assert "Page.navigate" not in webview.methods
    _assert_warm_state_untouched(webview)


def test_a_raw_ua_response_landing_during_the_navigation_is_not_credited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #384 review (round 3). The jar was read BEFORE the navigate, so a response
    to a raw-UA request of the old document that landed just after the read set a
    cookie that then looked "changed across the persona navigation" and was returned
    with the persona UA. The snapshot is now taken at the COMMIT, after the old
    document — and its in-flight requests — are gone."""
    webview = EvalWebView(challenged=False)  # the persona load itself issues nothing
    webview.late_raw_response = True
    pipeline = _eval_pipeline(monkeypatch, webview)

    value, clearance = _eval(pipeline, with_clearance=True)

    assert value == _VALUE
    assert webview.jar == _bound(_RAW_UA)  # the late raw-UA cookie is in the jar
    assert clearance is None  # … and is not paired with the persona
    _assert_warm_state_untouched(webview)


def test_a_persona_issue_after_a_late_raw_response_is_still_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same race, but the persona-loaded page IS challenged and issues its own cookie
    # afterwards: that one is credited (the raw one it replaced never is).
    webview = EvalWebView(challenged=True)
    webview.late_raw_response = True
    pipeline = _eval_pipeline(monkeypatch, webview)

    _, clearance = _eval(pipeline, with_clearance=True)

    assert clearance is not None
    assert clearance.cf_clearance == _bound(clearance.user_agent) == _bound(_PERSONA_UA)
    _assert_warm_state_untouched(webview)


@pytest.mark.parametrize("failure", ["rejected", "error_text"])
def test_a_navigation_that_did_not_commit_credits_nothing(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """PR #384 review (round 3): the eval's navigate went through the unchecked call,
    so a REJECTED navigation looked like a persona load. The old page — loaded under
    the raw UA and still challenged — then cleared and its cookie was credited to the
    persona. The eval itself still runs and returns its value, exactly as before."""
    rejects = (lambda m, p: m == "Page.navigate") if failure == "rejected" else None
    webview = EvalWebView(challenged=True, running=False)  # relaunch → raw-UA load
    webview.rejects = rejects or webview.rejects
    if failure == "error_text":
        webview.nav_error = "net::ERR_ABORTED"
    pipeline = _eval_pipeline(monkeypatch, webview)

    value, clearance = _eval(pipeline, with_clearance=True)

    assert value == _VALUE  # the eval is unaffected by the provenance bookkeeping
    assert webview.jar == _bound(_RAW_UA)  # the raw-loaded page cleared itself
    assert clearance is None
    _assert_warm_state_untouched(webview)


def test_plain_data_eval_navigation_is_the_unchecked_call_it_always_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A data eval that has to navigate makes NO commit probe and NO jar read.
    webview = EvalWebView(challenged=True)
    pipeline = _eval_pipeline(monkeypatch, webview)

    assert _eval(pipeline) == _VALUE

    assert webview.methods.count("Page.navigate") == 1
    assert "Page.getFrameTree" not in webview.methods
    assert webview.jar_reads == 0
    _assert_warm_state_untouched(webview)
