"""Unit tests for the MangaFire protection runtime — no network, no real site JS.

``mangafire-vrf-signer-missing``: the site replaced the global ``getProtectionToken``
(261101-r4c) with an axios request/response-interceptor pair inside an ES-module chunk
(WebCrypto HMAC ``vrf`` + AES-GCM/``deflate-raw`` encrypted ``/api/v2`` bodies), then
moved its assets ``/build/mf/`` → ``/build/mf24/``. The synthetic bundle below mirrors
that LIVE wiring shape (homepage ``<script type="module">`` entry → the entry's
``fe=ee.create({baseURL})`` + ``fe.interceptors.request.use(e=>j(e,e=>fe.getUri(e)))``
+ ``.response.use(e=>(oe(e),ne(e)))`` → a signer chunk importing the bundler runtime)
with a transparent, Python-checkable cipher:

* request interceptor: ``vrf = b64url(HMAC-SHA256(window.__config, path?query))``;
* response interceptor: ``x-enc: 1`` → AES-GCM (iv = first 12 bytes) → deflate-raw.

So the tests prove discovery, ES-module linking, the WebCrypto/stream bridge and both
interceptors end to end — and that every failure mode raises its DISTINCT reason.

``bundle`` / ``stub_bootstrap_bytes`` / ``SignedApiCtx`` / ``encrypted_body`` are shared
with the other mangafire test fakes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import zlib
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from manga_gateway.framework.errors import SourceError
from manga_gateway.handles.store import HandleStore
from manga_gateway.sources import mangafire_vrf
from manga_gateway.sources.mangafire import MangaFireSource
from manga_gateway.sources.mangafire_vrf import (
    MangaFireProtection,
    ProtectionRef,
    VrfSignerError,
    find_boot_globals,
    find_entry_url,
    link_modules,
    module_import_urls,
    parse_entry,
)

SITE = "https://mangafire.to"
KEY = "0123456789abcdef0123456789abcdef"  # 32 bytes, served as window.__config
BUILD = "b1"
_TAG = "T3stRt01"


def _asset(seg: str, name: str) -> str:
    return f"https://s.mfcdn.nl/build/{seg}/assets/{name}-{_TAG}.js"


_RUNTIME_JS = "var e=(t)=>t;export{e as n};\n//# sourceMappingURL=x.map\n"

# The signer chunk: imports the bundler runtime, reads its key from the boot global
# (no key → the interceptor silently leaves the config UNSIGNED, exactly like the live
# chunk without ``crypto``), bundles a tiny axios (create/getUri), and exports the
# interceptors under the live export aliases (a = request, r = response, c = axios).
_SIGNER_BODY = "".join(
    [
        "var cfg=window.__config;",
        "var K=cfg?new TextEncoder().encode(cfg):null;",
        'var kp=K?crypto.subtle.importKey("raw",K,{name:"HMAC",hash:"SHA-256"},!1,',
        '["sign"]):null;',
        'var dk=K?crypto.subtle.importKey("raw",K,{name:"AES-GCM"},!1,["decrypt"])',
        ":null;",
        "function qs(p){var s=new URLSearchParams();Object.keys(p||{}).forEach(",
        "function(k){var v=p[k];if(v===void 0||v===null)return;",
        'if(typeof v==="object"){Object.keys(v).forEach(function(n){',
        's.append(k+"["+n+"]",v[n])})}else s.append(k,v)});return s.toString()}',
        "var ax=e({create:function(d){return{defaults:d,getUri:function(c){",
        'var u=(/^https?:/.test(c.url)?"":d.baseURL||"")+c.url;var q=qs(c.params);',
        'return q?u+(u.indexOf("?")<0?"?":"&")+q:u}}}});',
        'function b64u(b){var u=new Uint8Array(b),s="";',
        "for(var i=0;i<u.length;i++)s+=String.fromCharCode(u[i]);",
        'return btoa(s).replace(/\\+/g,"-").replace(/\\//g,"_").replace(/=+$/,"")}',
        "async function Rr(c,g){if(!kp)return c;",
        "var u=new URL(g(c),location.origin);",
        'var m=await crypto.subtle.sign("HMAC",await kp,',
        "new TextEncoder().encode(u.pathname+u.search));",
        "c.url=__ORIGIN__+u.pathname+u.search+",
        '(u.search?"&":"?")+"vrf="+b64u(m);',
        'c.params=void 0;c.responseType="arraybuffer";return c}',
        "async function Vr(r){var b=new Uint8Array(r.data);",
        'if(r.headers["x-enc"]==="1"){',
        'var p=await crypto.subtle.decrypt({name:"AES-GCM",iv:b.slice(0,12)},',
        "await dk,b.slice(12));",
        "r.data=await new Response(new Blob([p]).stream().pipeThrough(",
        'new DecompressionStream("deflate-raw"))).json();return r}',
        "r.data=JSON.parse(new TextDecoder().decode(b));return r}",
        "var Ur=1,Yr=2,Er=3,or=4,ii=5;",
    ]
)
_SIGNER_EXPORTS = (
    "export{Rr as a,ax as c,Ur as i,Yr as n,Er as o,Vr as r,or as s,ii as t};"
)


def signer_js(
    *,
    origin: str = "location.origin",
    prelude: str = "",
    exports: str = _SIGNER_EXPORTS,
) -> str:
    rt = f"rolldown-runtime-{_TAG}.js"
    body = _SIGNER_BODY.replace("__ORIGIN__", origin)
    return f'import{{n as e}}from"./{rt}";{prelude}{body}{exports}\n'


def entry_js(*, wiring: str | None = None) -> str:
    """The live entry wiring shape (import list + create + both interceptors)."""
    poly = f"polyfill-{_TAG}.js"
    rt = f"rolldown-runtime-{_TAG}.js"
    if wiring is None:
        wiring = (
            "var fe=ee.create({baseURL:`/api/v2`,withCredentials:!0});"
            "function oe(e){return e}"
            "fe.interceptors.request.use(e=>j(e,e=>fe.getUri(e))),"
            "fe.interceptors.response.use(e=>(oe(e),ne(e)),e=>Promise.reject(e));"
        )
    return (
        f'import{{t as e}}from"./{rt}";'
        f"import{{a as j,c as ee,i as te,n as M,o as N,r as ne,s as P,t as F}}"
        f'from"./{poly}";'
        f"{wiring}\n"
    )


def home_html(
    *, seg: str = "mf24", config: str | None = KEY, build: str = BUILD
) -> str:
    boot = f'window.__config = "{config}";' if config is not None else ""
    return (
        "<html><head>"
        f'<link rel="modulepreload" as="script" href="{_asset(seg, "main")}" />'
        f'<link rel="modulepreload" as="script" href="{_asset(seg, "polyfill")}" />'
        f'<script>{boot}window.__build = "{build}";</script>'
        f'<script type="module" src="{_asset(seg, "main")}"></script>'
        "</head><body></body></html>"
    )


def bundle(
    *, seg: str = "mf24", config: str | None = KEY, build: str = BUILD
) -> dict[str, str]:
    """URL → body for the homepage + every module the runtime fetches."""
    return {
        f"{SITE}/": home_html(seg=seg, config=config, build=build),
        _asset(seg, "main"): entry_js(),
        _asset(seg, "polyfill"): signer_js(),
        _asset(seg, "rolldown-runtime"): _RUNTIME_JS,
    }


def stub_bootstrap_bytes(url: str) -> bytes:
    """The default bundle's bytes for one bootstrap GET (homepage / entry / chunks)."""
    files = bundle()
    if url not in files:
        raise AssertionError(f"unexpected bootstrap GET {url}")
    return files[url].encode()


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def expected_vrf(path_and_query: str, key: str = KEY) -> str:
    mac = hmac.new(key.encode(), path_and_query.encode(), hashlib.sha256).digest()
    return _b64u(mac)


def encrypted_body(payload: Any, key: str = KEY) -> bytes:
    """``payload`` the way the live API ships it: deflate-raw, then AES-GCM."""
    deflater = zlib.compressobj(wbits=-15)
    plain = deflater.compress(json.dumps(payload, ensure_ascii=False).encode())
    plain += deflater.flush()
    iv = os.urandom(12)
    return iv + AESGCM(key.encode()).encrypt(iv, plain, None)


def parse_signed(url: str, key: str = KEY) -> tuple[str, dict[str, str], bool]:
    """Split a signed URL → (path under /api/v2, params, token-valid?)."""
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.hostname == "mangafire.to"
    assert parts.path.startswith("/api/v2/"), url
    items = parts.query.split("&") if parts.query else []
    token = items[-1][len("vrf=") :] if items and items[-1].startswith("vrf=") else ""
    unsigned = "&".join(items[:-1]) if token else parts.query
    signed_over = parts.path + (f"?{unsigned}" if unsigned else "")
    valid = bool(token) and hmac.compare_digest(token, expected_vrf(signed_over, key))
    return parts.path[len("/api/v2") :], dict(parse_qsl(unsigned)), valid


Route = Callable[[str, dict[str, str]], Any]


class SignedApiCtx:
    """A fake ``SourceContext`` modelling the live protected API.

    ``get_bytes`` serves the bundle (homepage / entry / chunks). The signed calls arrive
    at ``get_bytes_plain_with_headers``: a token valid under the CURRENT key gets
    ``route(path, params)`` back ENCRYPTED (``x-enc: 1`` + ``x-build``); any other
    token is a 403 like the live API. :meth:`rotate` swaps the key/build the homepage
    serves and the API accepts — a site rotation.
    """

    def __init__(self, route: Route | None = None, *, seg: str = "mf24") -> None:
        self.handle_store = HandleStore()
        self.route: Route = route or (lambda path, params: {"data": []})
        self.seg = seg
        self.key = KEY
        self.build = BUILD
        self.served_build: str | None = None  # x-build override (drift tests)
        self.reject_all = False
        self.bootstrap_gets: list[str] = []
        self.api_calls: list[tuple[str, dict[str, str]]] = []
        self.limited_flags: list[bool] = []
        self.candidates_enumerated: int | None = None
        self.expected_pages: int | None = None

    def rotate(self, key: str, build: str) -> None:
        self.key, self.build = key, build

    async def get_bytes(self, url: str, *, limited: bool = False) -> bytes:
        self.bootstrap_gets.append(url)
        files = bundle(seg=self.seg, config=self.key, build=self.build)
        if url not in files:
            raise AssertionError(f"unexpected bootstrap GET {url}")
        return files[url].encode()

    async def get_bytes_plain_with_headers(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        limited: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        path, params, valid = parse_signed(url, self.key)
        self.api_calls.append((path, params))
        self.limited_flags.append(limited)
        if self.reject_all or not valid:
            raise SourceError("source_unavailable", "upstream 403", status=403)
        result = self.route(path, params)
        if isinstance(result, Exception):
            raise result
        headers = {"x-enc": "1", "x-build": self.served_build or self.build}
        return encrypted_body(result, self.key), headers

    def bootstrap_count(self) -> int:
        """How many times the runtime was (re)built (one homepage GET per build)."""
        return sum(1 for u in self.bootstrap_gets if u == f"{SITE}/")


def _protection(files: dict[str, str] | None = None) -> MangaFireProtection:
    files = files or bundle()
    html = files[f"{SITE}/"]
    entry_url = find_entry_url(html)
    assert entry_url is not None
    ref = parse_entry(entry_url, files[entry_url])
    modules: dict[str, str] = {}
    todo = [ref.module_url]
    while todo:
        url = todo.pop()
        if url not in modules:
            modules[url] = files[url]
            todo.extend(module_import_urls(url, modules[url]))
    return MangaFireProtection(ref, modules, find_boot_globals(html))


# ───────────────────────────────── discovery ─────────────────────────────────


@pytest.mark.parametrize("seg", ["mf", "mf24", "mf99"])
def test_find_entry_url_follows_any_build_segment(seg: str) -> None:
    """The 2026-11-29 ``/build/mf/`` → ``/build/mf24/`` move must not matter."""
    assert find_entry_url(home_html(seg=seg)) == _asset(seg, "main")


def test_find_entry_url_rejects_foreign_host_and_classic_scripts() -> None:
    html = home_html().replace("s.mfcdn.nl", "evil.example")
    assert find_entry_url(html) is None
    classic = f'<script src="{_asset("mf24", "main")}"></script>'
    assert find_entry_url(classic) is None


def test_find_boot_globals_reads_string_literals_only() -> None:
    html = home_html() + '<script>window.__evil = alert(1); window.__n = "a\\"b";'
    assert find_boot_globals(html) == {"__config": KEY, "__build": BUILD, "__n": 'a"b'}


def test_parse_entry_resolves_live_wiring_shape() -> None:
    ref = parse_entry(_asset("mf24", "main"), entry_js())
    assert ref == ProtectionRef(
        module_url=_asset("mf24", "polyfill"),
        request_export="a",
        response_export="r",
        axios_export="c",
        api_base="/api/v2",
    )


def test_module_import_urls_resolves_relative_and_pins_cdn() -> None:
    url = _asset("mf24", "polyfill")
    assert module_import_urls(url, signer_js()) == [_asset("mf24", "rolldown-runtime")]
    with pytest.raises(VrfSignerError) as ei:
        module_import_urls(url, 'import{n as e}from"https://evil.example/x.js";')
    assert ei.value.reason == "not_exposed"


@pytest.mark.parametrize(
    "wiring",
    [
        "console.log(j, ee);",  # no interceptor at all
        "var fe=ee.create({baseURL:`/api/v2`});"
        "fe.interceptors.request.use(e=>sig(e));",  # handler not from an import
    ],
)
def test_parse_entry_without_imported_request_interceptor_is_no_chunk(
    wiring: str,
) -> None:
    with pytest.raises(VrfSignerError) as ei:
        parse_entry(_asset("mf24", "main"), entry_js(wiring=wiring))
    assert ei.value.reason == "no_chunk"
    assert ei.value.code == "source_unavailable"
    assert "no candidate signer chunk" in str(ei.value)


@pytest.mark.parametrize(
    "wiring",
    [
        # client built from some OTHER axios than the signer chunk's
        "var fe=other.create({baseURL:`/api/v2`});"
        "fe.interceptors.request.use(e=>j(e,e=>fe.getUri(e)));",
        # no baseURL → no API base to sign against
        "var fe=ee.create({withCredentials:!0});"
        "fe.interceptors.request.use(e=>j(e,e=>fe.getUri(e)));",
    ],
)
def test_parse_entry_unresolvable_client_is_not_exposed(wiring: str) -> None:
    with pytest.raises(VrfSignerError) as ei:
        parse_entry(_asset("mf24", "main"), entry_js(wiring=wiring))
    assert ei.value.reason == "not_exposed"
    assert "chunk found but signer not exposed" in str(ei.value)


def test_link_modules_missing_dependency_is_not_exposed() -> None:
    with pytest.raises(VrfSignerError) as ei:
        link_modules(
            {_asset("mf24", "polyfill"): signer_js()}, _asset("mf24", "polyfill")
        )
    assert ei.value.reason == "not_exposed"


# ──────────────────────────── runtime: sign / decode ────────────────────────────


def test_sign_runs_the_sites_request_interceptor() -> None:
    prot = _protection()
    assert prot.api_base == "/api/v2"
    assert prot.build == BUILD
    url = prot.sign("/titles", {"keyword": "one piece", "limit": 5, "page": 1})
    # WHATWG form-encoding (space → '+') is what the HMAC covers.
    signed_over = "/api/v2/titles?keyword=one+piece&limit=5&page=1"
    assert url == f"{SITE}{signed_over}&vrf={expected_vrf(signed_over)}"


def test_sign_serializes_nested_order_object_like_the_spa() -> None:
    url = _protection().sign("/titles", {"order": {"chapter_updated_at": "desc"}})
    path, params, valid = parse_signed(url)
    assert (path, params, valid) == (
        "/titles",
        {"order[chapter_updated_at]": "desc"},
        True,
    )


def test_sign_without_query_appends_token_with_question_mark() -> None:
    url = _protection().sign("/chapters/0wdxdye", {})
    assert url.startswith(f"{SITE}/api/v2/chapters/0wdxdye?vrf=")
    assert parse_signed(url)[2]


def test_decode_runs_the_sites_response_interceptor() -> None:
    payload = {"data": [{"id": "kw9j9", "title": "Blue Lock ✓"}], "meta": {"page": 1}}
    prot = _protection()
    assert prot.decode(200, {"X-Enc": "1"}, encrypted_body(payload)) == payload
    # A plaintext body (no x-enc) passes through the same interceptor.
    plain = prot.decode(200, {}, json.dumps(payload, ensure_ascii=False).encode())
    assert plain == payload


def test_decode_tampered_ciphertext_is_decode_reason() -> None:
    body = bytearray(encrypted_body({"data": []}))
    body[-1] ^= 0xFF
    with pytest.raises(VrfSignerError) as ei:
        _protection().decode(200, {"x-enc": "1"}, bytes(body))
    assert ei.value.reason == "decode"
    assert "response decode failed" in str(ei.value)


def test_decode_truncated_deflate_stream_is_decode_reason() -> None:
    """PR #384 review: a deflate stream cut before its end marker still inflates to a
    complete JSON document (sync-flushed, never finished) — zlib returns it silently;
    the browser's DecompressionStream errors. It must be a decode error."""
    payload = {"data": [{"id": "kw9j9"}], "meta": {"page": 1}}
    deflater = zlib.compressobj(wbits=-15)
    cut = deflater.compress(json.dumps(payload).encode())
    cut += deflater.flush(zlib.Z_SYNC_FLUSH)  # every byte out, no final block
    assert json.loads(zlib.decompressobj(-15).decompress(cut)) == payload
    iv = os.urandom(12)
    body = iv + AESGCM(KEY.encode()).encrypt(iv, cut, None)

    with pytest.raises(VrfSignerError) as ei:
        _protection().decode(200, {"x-enc": "1"}, body)
    assert ei.value.reason == "decode"


class _EndlessJobs:
    """A QuickJS context whose promise job queue never empties; each job costs 1 s."""

    def __init__(self, clock: list[float]) -> None:
        self.clock = clock
        self.jobs = 0

    def execute_pending_job(self) -> bool:
        self.jobs += 1
        self.clock[0] += 1.0
        return True


def test_job_drain_stops_at_the_cumulative_time_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #384 review: the engine time limit is per job, so only the job COUNT bounded
    a drain (100k jobs x 5 s on the one shared JS thread). The drain now stops once its
    wall-clock deadline passes, long before the count cap."""
    clock = [1000.0]
    monkeypatch.setattr(mangafire_vrf.time, "monotonic", lambda: clock[0])
    ctx = _EndlessJobs(clock)

    with pytest.raises(RuntimeError, match="time budget"):
        mangafire_vrf._drain_jobs(ctx, clock[0] + mangafire_vrf._CALL_BUDGET_S)

    assert ctx.jobs == int(mangafire_vrf._CALL_BUDGET_S) + 1


def test_run_async_gives_one_call_one_budget_across_its_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(mangafire_vrf.time, "monotonic", lambda: clock[0])

    class _Ctx(_EndlessJobs):
        def eval(self, code: str) -> Any:
            return None

    ctx = _Ctx(clock)
    with pytest.raises(RuntimeError, match="time budget"):
        mangafire_vrf._run_async(ctx, "function(){}")
    assert clock[0] <= mangafire_vrf._CALL_BUDGET_S + 1.0


def _on_js_thread(fn: Callable[[], Any]) -> Any:
    return mangafire_vrf._JS_THREAD.submit(fn).result()


def test_a_timed_out_calls_late_result_never_reaches_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #384 review (round 2), on the REAL engine: a decode that blows its budget
    leaves its continuation queued; the next call on the same context services it, and
    its (later) settlement used to overwrite the shared result slot — a ``sign`` came
    back with the abandoned decode's payload. Each call now owns its result."""
    prot = _protection()
    ctx = prot._ctx
    stale = {"data": [{"id": "ABANDONED"}]}
    body = encrypted_body(stale)
    decode_fn = (
        f"__mfDecodeFn({json.dumps(body.hex())}, 200, {json.dumps({'x-enc': '1'})})"
    )
    sign_fn = f"__mfSignFn({json.dumps('/titles')}, {json.dumps({'keyword': 'next'})})"

    monkeypatch.setattr(mangafire_vrf, "_CALL_BUDGET_S", -1.0)  # spent at once
    with pytest.raises(mangafire_vrf._UnsettledCall, match="time budget"):
        _on_js_thread(lambda: mangafire_vrf._run_async(ctx, decode_fn))
    monkeypatch.undo()

    url = _on_js_thread(lambda: mangafire_vrf._run_async(ctx, sign_fn))

    assert isinstance(url, str), url  # not the abandoned decode's payload
    path, params, valid = parse_signed(url)
    assert (path, params, valid) == ("/titles", {"keyword": "next"}, True)


def test_an_unsettled_call_retires_the_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    prot = _protection()
    assert prot.retired is False
    monkeypatch.setattr(mangafire_vrf, "_CALL_BUDGET_S", -1.0)
    with pytest.raises(VrfSignerError):
        prot.decode(200, {"x-enc": "1"}, encrypted_body({"data": []}))
    monkeypatch.undo()

    assert prot.retired is True
    # Retired means retired: its leftover jobs are never serviced by a later call.
    with pytest.raises(VrfSignerError, match="retired"):
        prot.sign("/titles", {"keyword": "x"})
    with pytest.raises(VrfSignerError, match="retired"):
        prot.decode(200, {"x-enc": "1"}, encrypted_body({"data": []}))


def test_a_rejected_promise_is_settled_and_does_not_retire_the_runtime() -> None:
    # A tampered body REJECTS cleanly (the call settled) — nothing is left mid-flight.
    prot = _protection()
    body = bytearray(encrypted_body({"data": []}))
    body[-1] ^= 0xFF
    with pytest.raises(VrfSignerError):
        prot.decode(200, {"x-enc": "1"}, bytes(body))
    assert prot.retired is False
    assert prot.decode(200, {"x-enc": "1"}, encrypted_body({"ok": 1})) == {"ok": 1}


def test_an_engine_interruption_mid_drain_retires_the_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The per-call engine time limit surfaces as an exception out of the job drain.
    prot = _protection()

    def interrupted(ctx: Any, deadline: float) -> None:
        raise InterruptedError("interrupted")

    monkeypatch.setattr(mangafire_vrf, "_drain_jobs", interrupted)
    with pytest.raises(VrfSignerError) as ei:
        prot.sign("/titles", {"keyword": "x"})
    assert ei.value.runtime_retired is True
    assert prot.retired is True


def test_a_failure_at_the_bridge_boundary_retires_the_runtime() -> None:
    # The drain is fine; the BRIDGE hand-off is what breaks: ``__mfTake()`` yields
    # something that is not the op list (real engine, no Python-side stub).
    prot = _protection()
    _on_js_thread(
        lambda: prot._ctx.eval("__mfTake = function(){ return '{not json'; };")
    )
    with pytest.raises(VrfSignerError) as ei:
        prot.sign("/titles", {"keyword": "x"})
    assert ei.value.runtime_retired is True
    assert prot.retired is True


def test_reaching_the_bridge_round_limit_is_an_unsettled_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #384 review (round 3), real engine: the call's result settles at once, but a
    side operation is still bridged when the round limit is hit — its continuation
    stays queued. That used to RETURN the result and leave the continuation for the
    next call to run."""
    prot = _protection()
    ctx = prot._ctx
    fn = (
        "function(){ crypto.subtle.digest('SHA-256', new Uint8Array([1]))"
        ".then(function(){ globalThis.__late = (globalThis.__late || 0) + 1; });"
        " return 'done'; }"
    )
    monkeypatch.setattr(mangafire_vrf, "_MAX_BRIDGE_ROUNDS", 1)
    with pytest.raises(mangafire_vrf._UnsettledCall, match="round limit"):
        _on_js_thread(lambda: mangafire_vrf._run_async(ctx, fn))
    monkeypatch.undo()
    # Within the limit the same call drains fully and returns normally.
    assert _on_js_thread(lambda: mangafire_vrf._run_async(ctx, fn)) == "done"


class _ScriptedCtx:
    """A context with no jobs and no ops whose result read costs ``read_cost`` s."""

    def __init__(self, clock: list[float], read_cost: float) -> None:
        self.clock, self.read_cost = clock, read_cost

    def execute_pending_job(self) -> bool:
        return False

    def eval(self, code: str) -> Any:
        if code == "__mfTake()":
            return "[]"
        if code.startswith("JSON.stringify"):
            self.clock[0] += self.read_cost
            return '{"ok": true, "v": "late"}'
        return None


def test_a_result_read_that_overruns_the_budget_is_not_a_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PR #384 review (round 3): nothing checked the deadline after the result was
    # serialized, so a call could report success past its budget.
    clock = [0.0]
    monkeypatch.setattr(mangafire_vrf.time, "monotonic", lambda: clock[0])
    slow = _ScriptedCtx(clock, mangafire_vrf._CALL_BUDGET_S + 1.0)
    with pytest.raises(mangafire_vrf._UnsettledCall, match="time budget"):
        mangafire_vrf._run_async(slow, "function(){}")
    assert mangafire_vrf._run_async(_ScriptedCtx(clock, 0.0), "f") == "late"


def test_a_build_has_one_budget_and_the_probe_does_not_restart_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #384 review (round 3): the module eval was not counted and the probe sign
    started a fresh budget, so one build could hold the shared JS thread for several
    budgets. Here the startup drain alone spends the budget: the build must stop
    there and never enter the probe."""
    files = bundle()
    clock = [0.0]
    monkeypatch.setattr(mangafire_vrf.time, "monotonic", lambda: clock[0])
    real_drain = mangafire_vrf._drain_jobs
    probes: list[str] = []

    def slow_drain(ctx: Any, deadline: float) -> None:
        real_drain(ctx, deadline)
        clock[0] += mangafire_vrf._CALL_BUDGET_S + 1.0

    def probe(ctx: Any, fn_js: str, deadline: float | None = None) -> Any:
        probes.append(fn_js)
        raise AssertionError("the probe ran after the build budget was spent")

    monkeypatch.setattr(mangafire_vrf, "_drain_jobs", slow_drain)
    monkeypatch.setattr(mangafire_vrf, "_run_async", probe)
    with pytest.raises(VrfSignerError, match="time budget"):
        _protection(files)
    assert probes == []


def test_the_probe_sign_runs_on_the_builds_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float | None] = []
    real = mangafire_vrf._run_async

    def spy(ctx: Any, fn_js: str, deadline: float | None = None) -> Any:
        seen.append(deadline)
        return real(ctx, fn_js, deadline)

    monkeypatch.setattr(mangafire_vrf, "_run_async", spy)
    prot = _protection()
    assert len(seen) == 1 and seen[0] is not None  # the build's own deadline
    prot.sign("/titles", {"keyword": "x"})
    assert seen[1] is None  # a normal call starts its own budget


def test_missing_boot_key_leaves_url_unsigned_and_is_not_exposed() -> None:
    """The live failure shape: the chunk evaluates but silently skips signing (no key
    / no crypto) — the behaviour probe must catch it instead of shipping bare URLs."""
    with pytest.raises(VrfSignerError) as ei:
        _protection(bundle(config=None))
    assert ei.value.reason == "not_exposed"
    assert "added no token" in str(ei.value)


@pytest.mark.parametrize(
    ("signer", "needle"),
    [
        (signer_js(prelude="throw new Error('boom');"), "failed to evaluate"),
        (
            signer_js(exports="export{Ur as a,ax as c,Vr as r};"),
            "request interceptor is not a function",
        ),
        (signer_js(origin='"https://evil.example"'), "off the requested endpoint"),
        # PR #384 review (round 3): the allowed HOST is not enough — the site's code
        # must not pick the port, smuggle userinfo, or re-route the path.
        (
            signer_js(origin='"https://mangafire.to:8443"'),
            "off the requested endpoint",
        ),
        (
            signer_js(origin='"https://user@mangafire.to"'),
            "off the requested endpoint",
        ),
        (
            signer_js(origin='"https://mangafire.to/admin"'),
            "off the requested endpoint",
        ),
    ],
)
def test_broken_signer_chunk_is_not_exposed(signer: str, needle: str) -> None:
    files = bundle()
    files[_asset("mf24", "polyfill")] = signer
    with pytest.raises(VrfSignerError) as ei:
        _protection(files)
    assert ei.value.reason == "not_exposed"
    assert needle in str(ei.value)


# ─────────────────────── source: _signed_get_json lifecycle ───────────────────────


@pytest.mark.parametrize("seg", ["mf", "mf24"])
@pytest.mark.asyncio
async def test_signed_get_json_discovers_signs_and_decrypts(seg: str) -> None:
    ctx = SignedApiCtx(
        lambda path, params: {"data": [{"id": "kw9j9"}], "p": path}, seg=seg
    )
    src = MangaFireSource()
    body = await src._signed_get_json("/titles", {"keyword": "blue lock"}, ctx)  # type: ignore[arg-type]
    assert body == {"data": [{"id": "kw9j9"}], "p": "/titles"}
    assert ctx.api_calls == [("/titles", {"keyword": "blue lock"})]
    # API calls count against the source limiter.
    assert ctx.limited_flags == [True]
    # Homepage → entry → signer chunk → its runtime import; then reused.
    assert ctx.bootstrap_gets == [
        f"{SITE}/",
        _asset(seg, "main"),
        _asset(seg, "polyfill"),
        _asset(seg, "rolldown-runtime"),
    ]
    await src._signed_get_json("/titles", {"keyword": "x"}, ctx)  # type: ignore[arg-type]
    assert ctx.bootstrap_count() == 1


@pytest.mark.asyncio
async def test_key_rotation_403_rebuilds_once_and_retries() -> None:
    ctx = SignedApiCtx()
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "a"}, ctx)  # type: ignore[arg-type]
    ctx.rotate("fedcba9876543210fedcba9876543210", "b2")
    body = await src._signed_get_json("/titles", {"keyword": "b"}, ctx)  # type: ignore[arg-type]
    assert body == {"data": []}
    assert ctx.bootstrap_count() == 2
    assert len(ctx.api_calls) == 3  # ok, 403 (stale key), ok (rebuilt)


@pytest.mark.asyncio
async def test_concurrent_403s_rebuild_exactly_once() -> None:
    ctx = SignedApiCtx()
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    ctx.rotate("fedcba9876543210fedcba9876543210", "b2")
    results = await asyncio.gather(
        *[
            src._signed_get_json("/titles", {"keyword": str(i)}, ctx)  # type: ignore[arg-type]
            for i in range(4)
        ]
    )
    assert results == [{"data": []}] * 4
    assert ctx.bootstrap_count() == 2


@pytest.mark.asyncio
async def test_always_403_is_rejected_reason_after_one_rebuild() -> None:
    ctx = SignedApiCtx()
    ctx.reject_all = True
    src = MangaFireSource()
    with pytest.raises(VrfSignerError) as ei:
        await src._signed_get_json("/titles", {"keyword": "x"}, ctx)  # type: ignore[arg-type]
    assert ei.value.reason == "rejected"
    assert ei.value.status == 403
    assert ei.value.code == "source_unavailable"
    assert "API rejected the signed token" in str(ei.value)
    assert len(ctx.api_calls) == 2
    assert ctx.bootstrap_count() == 2


@pytest.mark.asyncio
async def test_non_403_error_propagates_without_rebuild() -> None:
    boom = SourceError("source_unavailable", "upstream 500", status=500)
    ctx = SignedApiCtx(lambda path, params: boom)
    src = MangaFireSource()
    with pytest.raises(SourceError) as ei:
        await src._signed_get_json("/titles", {"keyword": "x"}, ctx)  # type: ignore[arg-type]
    assert ei.value is boom
    assert ctx.bootstrap_count() == 1
    assert len(ctx.api_calls) == 1


@pytest.mark.asyncio
async def test_x_build_drift_marks_runtime_stale_for_next_call() -> None:
    ctx = SignedApiCtx()
    ctx.served_build = "b-new"  # the API now serves a different build than the page
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "x"}, ctx)  # type: ignore[arg-type]
    assert src._signer is None
    await src._signed_get_json("/titles", {"keyword": "y"}, ctx)  # type: ignore[arg-type]
    assert ctx.bootstrap_count() == 2


class _RotatedBodyCtx(SignedApiCtx):
    """A rotation the API answers with 200, not 403 (PR #384 review).

    The token check still accepts the PREVIOUS build's signature, but every body is
    encrypted under the CURRENT key and stamped with the CURRENT ``x-build`` — so a
    runtime built before :meth:`rotate` gets a 200 it cannot decode.
    """

    def __init__(self, route: Route | None = None) -> None:
        super().__init__(route)
        self.accepted_keys = [self.key]
        self.garble = False

    def rotate(self, key: str, build: str) -> None:
        super().rotate(key, build)
        self.accepted_keys.append(key)

    async def get_bytes_plain_with_headers(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        limited: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        path, params, _ = parse_signed(url, self.key)
        self.api_calls.append((path, params))
        if not any(parse_signed(url, k)[2] for k in self.accepted_keys):
            raise SourceError("source_unavailable", "upstream 403", status=403)
        body = encrypted_body(self.route(path, params), self.key)
        if self.garble:
            body = body[:-1] + bytes([body[-1] ^ 0xFF])
        return body, {"x-enc": "1", "x-build": self.build}


@pytest.mark.asyncio
async def test_undecodable_200_after_a_rotation_rebuilds_once_and_retries() -> None:
    """PR #384 review: ``decode()`` raised BEFORE the ``x-build`` comparison and the
    recovery only covered a 403, so a rotation answered with 200 failed this call AND
    left the stale runtime in place for every later one."""
    ctx = _RotatedBodyCtx(lambda path, params: {"data": [], "q": params["keyword"]})
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    ctx.rotate("fedcba9876543210fedcba9876543210", "b2")

    body = await src._signed_get_json("/titles", {"keyword": "b"}, ctx)  # type: ignore[arg-type]

    assert body == {"data": [], "q": "b"}
    assert ctx.bootstrap_count() == 2
    assert len(ctx.api_calls) == 3  # ok, 200-undecodable (stale), ok (rebuilt)
    assert src._signer is not None and src._signer.build == "b2"
    # The fresh runtime is reused — no rebuild per call.
    await src._signed_get_json("/titles", {"keyword": "c"}, ctx)  # type: ignore[arg-type]
    assert ctx.bootstrap_count() == 2


@pytest.mark.asyncio
async def test_concurrent_undecodable_200s_rebuild_exactly_once() -> None:
    ctx = _RotatedBodyCtx()
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    ctx.rotate("fedcba9876543210fedcba9876543210", "b2")
    results = await asyncio.gather(
        *[
            src._signed_get_json("/titles", {"keyword": str(i)}, ctx)  # type: ignore[arg-type]
            for i in range(4)
        ]
    )
    assert results == [{"data": []}] * 4
    assert ctx.bootstrap_count() == 2  # the identity check kept the fresh runtime


@pytest.mark.asyncio
async def test_always_undecodable_is_decode_reason_after_one_rebuild() -> None:
    ctx = _RotatedBodyCtx()
    ctx.garble = True
    with pytest.raises(VrfSignerError) as ei:
        await MangaFireSource()._signed_get_json("/titles", {"keyword": "x"}, ctx)  # type: ignore[arg-type]
    assert ei.value.reason == "decode"
    assert len(ctx.api_calls) == 2  # rebuild once, retry once — never a loop
    assert ctx.bootstrap_count() == 2


@pytest.mark.asyncio
async def test_retired_runtime_is_rebuilt_exactly_once_for_concurrent_callers() -> None:
    """PR #384 review (round 2): retirement rides the SAME single-flight rebuild as a
    403 — four callers that find the runtime retired trigger ONE rebuild."""
    ctx = SignedApiCtx()
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    assert src._signer is not None
    retired = src._signer
    retired.retired = True
    results = await asyncio.gather(
        *[
            src._signed_get_json("/titles", {"keyword": str(i)}, ctx)  # type: ignore[arg-type]
            for i in range(4)
        ]
    )
    assert results == [{"data": []}] * 4
    assert ctx.bootstrap_count() == 2
    assert src._signer is not retired and src._signer.retired is False


@pytest.mark.asyncio
async def test_a_call_that_retires_the_runtime_recovers_on_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = SignedApiCtx(lambda path, params: {"data": [], "q": params["keyword"]})
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    real = mangafire_vrf._run_async
    state = {"tripped": False}

    def once_unsettled(js_ctx: Any, fn_js: str, deadline: float | None = None) -> Any:
        if not state["tripped"]:
            state["tripped"] = True
            raise mangafire_vrf._UnsettledCall("signer call exceeded its time budget")
        return real(js_ctx, fn_js, deadline)

    monkeypatch.setattr(mangafire_vrf, "_run_async", once_unsettled)

    body = await src._signed_get_json("/titles", {"keyword": "b"}, ctx)  # type: ignore[arg-type]

    assert body == {"data": [], "q": "b"}  # this call's own params, on a fresh runtime
    assert ctx.bootstrap_count() == 2
    assert [c for c in ctx.api_calls if c[1].get("keyword") == "b"] == [
        ("/titles", {"keyword": "b"})
    ]


@pytest.mark.asyncio
async def test_another_requests_retirement_does_not_repeat_this_get() -> None:
    """PR #384 review (round 3): request A signed fine and is waiting on HTTP when
    request B retires the shared runtime. A's 429 is A's own failure — it must
    propagate, not trigger a second GET because the SHARED flag happens to be set."""
    release = asyncio.Event()
    waiting = asyncio.Event()
    throttled = SourceError("source_unavailable", "upstream 429", status=429)

    class _HeldCtx(SignedApiCtx):
        async def get_bytes_plain_with_headers(
            self,
            url: str,
            *,
            extra_headers: dict[str, str] | None = None,
            limited: bool = False,
        ) -> tuple[bytes, dict[str, str]]:
            path, params, _ = parse_signed(url, self.key)
            if params.get("keyword") != "a":
                return await super().get_bytes_plain_with_headers(
                    url, extra_headers=extra_headers, limited=limited
                )
            self.api_calls.append((path, params))
            waiting.set()
            await release.wait()
            raise throttled

    ctx = _HeldCtx()
    src = MangaFireSource()
    await src._signed_get_json("/titles", {"keyword": "warm"}, ctx)  # type: ignore[arg-type]
    shared = src._signer
    assert shared is not None

    a = asyncio.create_task(src._signed_get_json("/titles", {"keyword": "a"}, ctx))  # type: ignore[arg-type]
    await waiting.wait()  # A has signed and its GET is in flight
    shared.retired = True  # … and B retires the runtime meanwhile
    release.set()

    with pytest.raises(SourceError) as ei:
        await a
    assert ei.value is throttled
    assert [c for c in ctx.api_calls if c[1].get("keyword") == "a"] == [
        ("/titles", {"keyword": "a"})
    ]  # exactly one GET
    assert ctx.bootstrap_count() == 1  # and no rebuild on A's account


@pytest.mark.asyncio
async def test_non_object_payload_is_decode_reason() -> None:
    ctx = SignedApiCtx(lambda path, params: [1, 2, 3])
    with pytest.raises(VrfSignerError) as ei:
        await MangaFireSource()._signed_get_json("/titles", {}, ctx)  # type: ignore[arg-type]
    assert ei.value.reason == "decode"
    # A decodable body of the wrong SHAPE is not a stale runtime: no rebuild, no retry.
    assert ctx.bootstrap_count() == 1
    assert len(ctx.api_calls) == 1


@pytest.mark.asyncio
async def test_homepage_without_module_entry_is_no_chunk() -> None:
    class _NoEntryCtx(SignedApiCtx):
        async def get_bytes(self, url: str, *, limited: bool = False) -> bytes:
            self.bootstrap_gets.append(url)
            return b"<html><script src='/app.js'></script></html>"

    ctx = _NoEntryCtx()
    with pytest.raises(VrfSignerError) as ei:
        await MangaFireSource()._signed_get_json("/titles", {}, ctx)  # type: ignore[arg-type]
    assert ei.value.reason == "no_chunk"
    assert ctx.api_calls == []
