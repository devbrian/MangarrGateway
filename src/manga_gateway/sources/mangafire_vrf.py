"""MangaFire ``vrf`` protection runtime — the site's OWN axios interceptors in QuickJS.

MangaFire's protected API calls require a ``vrf`` query token (live: ``403
{"message":"Missing token."}`` without it). We never port the cipher: the site's own
protection chunk runs in an embedded QuickJS context and WE only supply the browser
APIs it expects (261101-r4c).

``mangafire-vrf-signer-missing``: the site rotated its protection TWICE after
261101-r4c, which silently broke every fan-out:

1. (~2026-11-02..12) the global ``getProtectionToken(path, params)`` disappeared. The
   "polyfill" chunk is now an ES MODULE that imports the bundler runtime, bundles its
   own axios, and exports an axios REQUEST interceptor (HMAC-SHA256 via
   ``crypto.subtle`` → ``vrf=<kid>.<step>.<mac>`` + absolute URL) and a RESPONSE
   interceptor (``x-enc: 1`` bodies are AES-GCM decrypted via ``crypto.subtle`` then
   ``deflate-raw`` inflated via ``DecompressionStream``). The API moved to ``/api/v2``.
2. (2026-11-29) the assets moved ``/build/mf/`` → ``/build/mf24/``, so the old
   path-pinned chunk regex matched nothing.

So discovery no longer trusts a file name or a global. It follows the LIVE entry page
the way the browser does: the homepage's ``<script type="module">`` entry → the entry's
``X.interceptors.request.use(...)`` / ``.response.use(...)`` /
``X = A.create({baseURL})`` wiring → the import bindings those names come from → the
module + its static imports, linked into one script. Behaviour, not names, validates
the result: the request interceptor must actually add a query parameter to a probe
URL.

Failure modes surface as DISTINCT :class:`VrfSignerError` reasons (all
``source_unavailable``): ``no_chunk`` (nothing on the page leads to a signer),
``not_exposed`` (a chunk was found but does not link/evaluate/sign), ``rejected`` (the
signer produced a token the API 403s), ``decode`` (a 200 body the response interceptor
could not turn into JSON).

Pure: no networking, no FastAPI — the source fetches the homepage / entry / module
files via ``ctx.get_bytes`` and hands the text here.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import re
import time
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlparse

import quickjs
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..framework.errors import SourceError

# The API host every signed URL must point at (SSRF: the signer is third-party code —
# a URL it produces for any other host is never fetched).
SITE_ORIGIN = "https://mangafire.to"
_SITE_HOST = "mangafire.to"

# SSRF (mangafire-vrf-signer-missing): the ONLY URLs ever fetched from scraped HTML /
# chunk import specifiers are JS assets on the site's static CDN. The build segment
# (``mf`` → ``mf24``) and file names rotate, so only the host + ``/build/<seg>/assets/``
# shape is pinned — never a file name.
ASSET_URL_RE = re.compile(
    r"https://s\.mfcdn\.nl/build/[A-Za-z0-9_-]+/assets/[A-Za-z0-9_.-]+\.js"
)
_ASSET_FULL_RE = re.compile(rf"^{ASSET_URL_RE.pattern}$")
_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# ``window.__config = "…";`` / ``window.__build = "…";`` inline boot globals the
# protection module reads (``STR_WINDOW_KEY == "__config"``). String literals only.
_BOOT_GLOBAL_RE = re.compile(
    r'window\.(__[A-Za-z0-9_]+)\s*=\s*("(?:[^"\\\r\n]|\\.)*")\s*;'
)
# One leading static import statement (rolldown emits them first, unminified-spaced
# or not): named ``{a as b,c}``, namespace ``* as N``, default ``D``, or bare.
_IMPORT_STMT_RE = re.compile(
    r"""\s*import\s*(?:\{(?P<named>[^}]*)\}\s*from\s*"""
    r"""|\*\s*as\s+(?P<ns>[\w$]+)\s+from\s*|(?P<default>[\w$]+)\s+from\s*)?"""
    r"""(?P<q>["'])(?P<spec>[^"']+)(?P=q)\s*;?"""
)
# The module's ONE trailing ``export{a as b,…};`` (optionally followed by a
# ``//# sourceMappingURL`` comment).
_EXPORT_TAIL_RE = re.compile(r"export\s*\{(?P<names>[^}]*)\}\s*;?\s*(?://[^\n]*\s*)*$")
_IDENT_RE = re.compile(r"^[\w$]+$")
_REQ_USE_RE = re.compile(r"([\w$]+)\s*\.\s*interceptors\s*\.\s*request\s*\.\s*use\s*\(")
_RESP_USE_TMPL = r"{inst}\s*\.\s*interceptors\s*\.\s*response\s*\.\s*use\s*\("
_CREATE_TMPL = r"(?:^|[^\w$.]){inst}\s*=\s*([\w$]+)\s*\.\s*create\s*\(\s*\{{"
_BASEURL_RE = re.compile(r"""baseURL\s*:\s*(["'`])([^"'`]*)\1""")

_MAX_MODULES = 8
_MAX_BODY_BYTES = 8 * 1024 * 1024
_MAX_INFLATE_BYTES = 32 * 1024 * 1024
_MAX_BRIDGE_ROUNDS = 64
_MAX_JOBS_PER_DRAIN = 100_000

# Third-party JS fetched at runtime, so it is boxed (T-261101-r4c-01): QuickJS exposes
# no fs/network; these bound CPU/memory DoS. The engine refuses Python callbacks while
# a time limit is set, which is why WebCrypto/inflate are BRIDGED (JS queues an op,
# Python settles it between job drains) instead of called synchronously.
_MEMORY_LIMIT = 128 * 1024 * 1024
_TIME_LIMIT_S = 5.0
# PR #384 review: ``_TIME_LIMIT_S`` is PER engine call (QuickJS re-arms its interrupt
# clock on every eval / ``execute_pending_job``), so the job-count and round caps alone
# let one hostile call hold the single shared ``_JS_THREAD`` for jobs x 5 s. This is
# the CUMULATIVE wall-clock budget of one sign / decode / build; the worst overshoot
# is one more engine call, keeping the total inside the ~30 s per-source budget.
_CALL_BUDGET_S = 10.0

# The quickjs wrapper warns that different threads touching one runtime CRASH "even if
# it is not at the same time", so EVERY quickjs call (Context, limits, eval, job drain)
# runs on this ONE thread (T-261101-r4c-04). ponytail: one JS thread serializes every
# sign/decode (~10-40 ms each), ample under MangaFire's 100/min limiter.
_JS_THREAD = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="mangafire-vrf"
)

Reason = Literal["no_chunk", "not_exposed", "rejected", "decode"]
_REASON_TEXT: dict[str, str] = {
    "no_chunk": "no candidate signer chunk",
    "not_exposed": "chunk found but signer not exposed",
    "rejected": "API rejected the signed token",
    "decode": "response decode failed",
}


class VrfSignerError(SourceError):
    """A MangaFire signer failure with a machine-readable ``reason``.

    Always ``code="source_unavailable"`` (the fan-out contract), but the message and
    ``reason`` keep the four failure modes distinct in logs and tests
    (``mangafire-vrf-signer-missing``).
    """

    def __init__(
        self,
        reason: Reason,
        detail: str,
        *,
        status: int | None = None,
        runtime_retired: bool = False,
    ) -> None:
        self.reason: Reason = reason
        # PR #384 review (round 3): THIS sign/decode found its runtime retired (or
        # retired it). The source retries on this — the failure's own cause — never
        # on the shared runtime's flag, which another request may have set.
        self.runtime_retired = runtime_retired
        super().__init__(
            "source_unavailable",
            f"mangafire vrf signer: {_REASON_TEXT[reason]}: {detail}",
            status=status,
        )


# Browser-globals shim, copied VERBATIM from the working spike (261101-r4c). It is
# load-bearing: the VM's decryption key derives from builtin arities and
# ``navigator.appCodeName``, so do not "tidy" it. Newer browser APIs live in
# ``_WEB_SHIM`` below so this block stays byte-identical.
_SHIM = r"""

var TextEncoder = function(){}; TextEncoder.prototype.encode = function(str){ var out=[]; for (var i=0;i<str.length;i++){ var c=str.charCodeAt(i); if (c>=0xd800&&c<0xdc00&&i+1<str.length){ var d=str.charCodeAt(i+1); if (d>=0xdc00&&d<0xe000){ c=0x10000+((c-0xd800)<<10)+(d-0xdc00); i++; } } if (c<0x80) out.push(c); else if (c<0x800) out.push(0xc0|c>>6,0x80|c&63); else if (c<0x10000) out.push(0xe0|c>>12,0x80|c>>6&63,0x80|c&63); else out.push(0xf0|c>>18,0x80|c>>12&63,0x80|c>>6&63,0x80|c&63); } return new Uint8Array(out); };
var TextDecoder = function(){}; TextDecoder.prototype.decode = function(u8){ var s=''; var i=0; var a=u8; while(i<a.length){ var c=a[i++]; if(c<128) s+=String.fromCharCode(c); else if(c<224) s+=String.fromCharCode((c&31)<<6|a[i++]&63); else if(c<240) s+=String.fromCharCode((c&15)<<12|(a[i++]&63)<<6|a[i++]&63); else { var cp=((c&7)<<18|(a[i++]&63)<<12|(a[i++]&63)<<6|a[i++]&63)-65536; s+=String.fromCharCode((cp>>10)+55296,(cp&1023)+56320); } } return s; };
var B64='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
var btoa = function(s){ var o='',i=0; for(;i<s.length;i+=3){ var a=s.charCodeAt(i),b=s.charCodeAt(i+1),c=s.charCodeAt(i+2); o+=B64[a>>2]+B64[((a&3)<<4)|(b>>4)]+(isNaN(b)?'=':B64[((b&15)<<2)|(c>>6)])+(isNaN(c)?'=':B64[c&63]); } return o; };
var atob = function(s){ s=s.replace(/[^A-Za-z0-9+\/]/g,''); var o='',i=0; for(;i<s.length;i+=4){ var a=B64.indexOf(s[i]),b=B64.indexOf(s[i+1]),c=B64.indexOf(s[i+2]),d=B64.indexOf(s[i+3]); o+=String.fromCharCode((a<<2)|(b>>4)); if(c>=0) o+=String.fromCharCode(((b&15)<<4)|(c>>2)); if(d>=0) o+=String.fromCharCode(((c&3)<<6)|d); } return o; };
var window = globalThis; var self = globalThis;
var navigator = { appCodeName: 'Mozilla', appName: 'Netscape', userAgent: 'Mozilla/5.0', language: 'en-US', languages: ['en-US'], platform: 'Linux x86_64', webdriver: false, plugins: [] };
var location = { href: 'https://mangafire.to/', origin: 'https://mangafire.to', hostname: 'mangafire.to', host: 'mangafire.to', protocol: 'https:', pathname: '/', search: '' };
var document = { cookie: '', referrer: '', createElement: function(){ return { getContext: function(){ return null; }, style: {} }; }, querySelector: function(){ return null; }, querySelectorAll: function(){ return []; }, getElementsByTagName: function(){ return []; }, head: {}, body: {}, documentElement: {}, addEventListener: function(){} };
var localStorage = { getItem: function(){ return null; }, setItem: function(){}, removeItem: function(){} }; var sessionStorage = localStorage;
var addEventListener = function(){}; var setTimeout = setTimeout || function(f){ f(); return 0; }; var clearTimeout = clearTimeout || function(){}; var setInterval = setInterval || function(){ return 0; }; var clearInterval = clearInterval || function(){};
"""  # noqa: E501

# mangafire-vrf-signer-missing: the browser APIs the interceptor-era chunk touches.
# * URL / URLSearchParams — WHATWG-shaped (application/x-www-form-urlencoded
#   serializer: space→'+', [*-._A-Za-z0-9] verbatim) because the HMAC covers the
#   serialized path+query.
# * crypto.subtle — importKey('raw') stays in JS; sign / digest / encrypt / decrypt are
#   QUEUED as ops and settled by Python (stdlib hmac/hashlib + cryptography AES-GCM).
# * Blob / Response / DecompressionStream — just enough for ``new Response(new
#   Blob([b]).stream().pipeThrough(new DecompressionStream(f))).json()``; inflate is a
#   bridged op too.
# * fetch / XMLHttpRequest / Request / Headers / FormData … — inert stubs: the bundled
#   axios only feature-detects them (a bare reference to an undeclared global throws).
_WEB_SHIM = r"""
var __mfLog = [];
function __mfHex(b){ var u = b instanceof Uint8Array ? b : (ArrayBuffer.isView(b) ? new Uint8Array(b.buffer, b.byteOffset, b.byteLength) : new Uint8Array(b)); var s=''; for (var i=0;i<u.length;i++){ var c=u[i]; s += (c<16?'0':'') + c.toString(16); } return s; }
function __mfUnhex(h){ var u = new Uint8Array(h.length>>1); for (var i=0;i<u.length;i++) u[i]=parseInt(h.substr(i*2,2),16); return u.buffer; }
function __mfBytes(x){ if (x === undefined || x === null) return new Uint8Array(0); if (x instanceof Uint8Array) return x; if (x instanceof ArrayBuffer) return new Uint8Array(x); if (ArrayBuffer.isView(x)) return new Uint8Array(x.buffer, x.byteOffset, x.byteLength); if (x instanceof Blob) return x.__bytes; return new TextEncoder().encode(String(x)); }
function __mfConcat(parts){ var arrs = (parts || []).map(__mfBytes); var n = 0; arrs.forEach(function(a){ n += a.length; }); var out = new Uint8Array(n); var o = 0; arrs.forEach(function(a){ out.set(a, o); o += a.length; }); return out; }
function __mfText(u8){ return new TextDecoder().decode(u8); }
var __mfFormEnc = function(s){ var b = new TextEncoder().encode(String(s)); var o=''; for (var i=0;i<b.length;i++){ var c=b[i]; if (c===0x20) o+='+'; else if ((c>=0x30&&c<=0x39)||(c>=0x41&&c<=0x5a)||(c>=0x61&&c<=0x7a)||c===0x2a||c===0x2d||c===0x2e||c===0x5f) o+=String.fromCharCode(c); else o+='%'+(c<16?'0':'')+c.toString(16).toUpperCase(); } return o; };
var __mfFormDec = function(s){ s = String(s).replace(/\+/g,' '); var bytes=[]; for (var i=0;i<s.length;i++){ var ch=s.charAt(i); if (ch==='%' && /^[0-9A-Fa-f]{2}$/.test(s.substr(i+1,2))){ bytes.push(parseInt(s.substr(i+1,2),16)); i+=2; } else { var e=new TextEncoder().encode(ch); for (var j=0;j<e.length;j++) bytes.push(e[j]); } } return __mfText(new Uint8Array(bytes)); };
var URLSearchParams = function(init){ this._p=[]; if (init===undefined||init===null) return; if (typeof init==='object'){ if (init instanceof URLSearchParams){ this._p=init._p.map(function(kv){return [kv[0],kv[1]];}); return; } if (typeof init[Symbol.iterator]==='function'){ for (var it of init) this._p.push([String(it[0]),String(it[1])]); return; } for (var k in init) if (Object.prototype.hasOwnProperty.call(init,k)) this._p.push([k,String(init[k])]); return; } var s=String(init); if (s.charAt(0)==='?') s=s.slice(1); var self_=this; s.split('&').forEach(function(part){ if (part==='') return; var i=part.indexOf('='); var k=i<0?part:part.slice(0,i); var v=i<0?'':part.slice(i+1); self_._p.push([__mfFormDec(k),__mfFormDec(v)]); }); };
URLSearchParams.prototype.append=function(k,v){this._p.push([String(k),String(v)]);};
URLSearchParams.prototype.set=function(k,v){k=String(k); var f=false; this._p=this._p.filter(function(kv){ if (kv[0]!==k) return true; if (!f){ f=true; kv[1]=String(v); return true; } return false; }); if (!f) this._p.push([k,String(v)]);};
URLSearchParams.prototype.get=function(k){for (var i=0;i<this._p.length;i++) if (this._p[i][0]===String(k)) return this._p[i][1]; return null;};
URLSearchParams.prototype.getAll=function(k){return this._p.filter(function(kv){return kv[0]===String(k);}).map(function(kv){return kv[1];});};
URLSearchParams.prototype.has=function(k){return this.get(k)!==null;};
URLSearchParams.prototype['delete']=function(k){k=String(k); this._p=this._p.filter(function(kv){return kv[0]!==k;});};
URLSearchParams.prototype.sort=function(){ var a=this._p.map(function(kv,i){return [kv,i];}); a.sort(function(x,y){ var p=x[0][0], q=y[0][0]; var n=Math.min(p.length,q.length); for (var i=0;i<n;i++){ var d=p.charCodeAt(i)-q.charCodeAt(i); if (d) return d; } return (p.length-q.length)||(x[1]-y[1]); }); this._p=a.map(function(e){return e[0];}); };
URLSearchParams.prototype.forEach=function(cb,t){ var self_=this; this._p.slice().forEach(function(kv){ cb.call(t, kv[1], kv[0], self_); }); };
URLSearchParams.prototype.entries=function(){ return this._p.map(function(kv){return [kv[0],kv[1]];})[Symbol.iterator](); };
URLSearchParams.prototype[Symbol.iterator]=URLSearchParams.prototype.entries;
URLSearchParams.prototype.keys=function(){ return this._p.map(function(kv){return kv[0];})[Symbol.iterator](); };
URLSearchParams.prototype.values=function(){ return this._p.map(function(kv){return kv[1];})[Symbol.iterator](); };
Object.defineProperty(URLSearchParams.prototype,'size',{get:function(){return this._p.length;}});
URLSearchParams.prototype.toString=function(){return this._p.map(function(kv){return __mfFormEnc(kv[0])+'='+__mfFormEnc(kv[1]);}).join('&');};
var URL = function(input, base){ input=String(input); var m=/^([a-zA-Z][a-zA-Z0-9+.-]*):\/\/([^\/?#]*)([^?#]*)(\?[^#]*)?(#.*)?$/.exec(input); if (!m){ if (base===undefined) throw new TypeError('Invalid URL'); var b=new URL(String(base)); var r=/^([^?#]*)(\?[^#]*)?(#.*)?$/.exec(input); var path=r[1]; if (path==='') path=b.pathname; else if (path.charAt(0)!=='/') path=b.pathname.replace(/[^\/]*$/,'')+path; m=[null,b.protocol.slice(0,-1),b.host,path,r[2]||'',r[3]||'']; } this.protocol=m[1].toLowerCase()+':'; this.host=m[2].toLowerCase(); this.hostname=this.host.replace(/:\d+$/,''); var pm=/:(\d+)$/.exec(this.host); this.port=pm?pm[1]:''; this.pathname=(m[3]||'/').replace(/ /g,'%20'); var q=(m[4]||''); this.search=(q==='?'?'':q.replace(/ /g,'%20').replace(/"/g,'%22').replace(/</g,'%3C').replace(/>/g,'%3E').replace(/'/g,'%27')); this.hash=(m[5]==='#'?'':(m[5]||'')); this.origin=this.protocol+'//'+this.host; this.username=''; this.password=''; this.searchParams=new URLSearchParams(this.search); };
Object.defineProperty(URL.prototype,'href',{get:function(){ return this.origin+this.pathname+this.search+this.hash; }});
URL.prototype.toString=function(){return this.href;}; URL.prototype.toJSON=function(){return this.href;};
var __mfC = { q: [], p: {}, n: 0 };
function __mfCall(op, args){ return new Promise(function(res, rej){ var id = ++__mfC.n; __mfC.p[id] = [res, rej]; args.id = id; args.op = op; __mfC.q.push(args); }); }
function __mfTake(){ var q = __mfC.q; __mfC.q = []; return JSON.stringify(q); }
function __mfSettle(id, ok, hex){ var pr = __mfC.p[id]; delete __mfC.p[id]; if (!pr) return; if (ok) pr[0](__mfUnhex(hex)); else { var e = new Error('OperationError'); e.name = 'OperationError'; pr[1](e); } }
function __mfAlgName(a){ return typeof a === 'string' ? a : (a && a.name) || ''; }
var Blob = function(parts, opts){ this.__bytes = __mfConcat(parts); this.size = this.__bytes.length; this.type = (opts && opts.type) || ''; };
Blob.prototype.arrayBuffer = function(){ return Promise.resolve(this.__bytes.slice().buffer); };
Blob.prototype.text = function(){ return Promise.resolve(__mfText(this.__bytes)); };
Blob.prototype.slice = function(a, b, t){ return new Blob([this.__bytes.slice(a, b)], {type: t || ''}); };
var __MfStream = function(get){ this.__get = get; this.locked = false; };
__MfStream.prototype.pipeThrough = function(t){ var self_ = this; if (!t || typeof t.__mfTransform !== 'function') throw new TypeError('unsupported transform'); return new __MfStream(function(){ return self_.__get().then(t.__mfTransform); }); };
Blob.prototype.stream = function(){ var b = this.__bytes; return new __MfStream(function(){ return Promise.resolve(b); }); };
var DecompressionStream = function(format){ format = String(format); if (format !== 'gzip' && format !== 'deflate' && format !== 'deflate-raw') throw new TypeError('Unsupported compression format: ' + format); this.readable = {}; this.writable = {}; this.__mfTransform = function(u8){ return __mfCall('inflate', {fmt: format, data: __mfHex(u8)}).then(function(buf){ return new Uint8Array(buf); }); }; };
var Response = function(body, init){ this.__body = body === undefined ? null : body; this.status = (init && init.status) || 200; this.ok = this.status >= 200 && this.status < 300; this.statusText = (init && init.statusText) || ''; this.headers = {}; this.bodyUsed = false; };
Response.prototype.__bytes = function(){ var b = this.__body; this.bodyUsed = true; if (b instanceof __MfStream) return b.__get(); return Promise.resolve(__mfBytes(b)); };
Response.prototype.arrayBuffer = function(){ return this.__bytes().then(function(u){ return u.slice().buffer; }); };
Response.prototype.text = function(){ return this.__bytes().then(__mfText); };
Response.prototype.json = function(){ return this.text().then(function(t){ return JSON.parse(t); }); };
Response.prototype.blob = function(){ return this.__bytes().then(function(u){ return new Blob([u]); }); };
var crypto = {
  getRandomValues: function(a){ for (var i=0;i<a.length;i++) a[i]=(Math.random()*256)|0; return a; },
  randomUUID: function(){ var h=__mfHex(crypto.getRandomValues(new Uint8Array(16))); return h.slice(0,8)+'-'+h.slice(8,12)+'-4'+h.slice(13,16)+'-a'+h.slice(17,20)+'-'+h.slice(20,32); },
  subtle: {
    importKey: function(fmt, keyData, alg, extractable, usages){ if (fmt !== 'raw') return Promise.reject(new Error('NotSupportedError')); var a = typeof alg === 'string' ? {name: alg} : alg; return Promise.resolve({type: 'secret', algorithm: a, extractable: !!extractable, usages: usages || [], __raw: __mfHex(__mfBytes(keyData))}); },
    sign: function(alg, key, data){ var h = key.algorithm && key.algorithm.hash; return __mfCall('sign', {alg: __mfAlgName(alg), hash: __mfAlgName(h) || 'SHA-256', key: key.__raw, data: __mfHex(__mfBytes(data))}); },
    digest: function(alg, data){ return __mfCall('digest', {alg: __mfAlgName(alg), data: __mfHex(__mfBytes(data))}); },
    decrypt: function(alg, key, data){ return __mfCall('decrypt', {alg: __mfAlgName(alg), key: key.__raw, iv: alg.iv ? __mfHex(__mfBytes(alg.iv)) : '', ad: alg.additionalData ? __mfHex(__mfBytes(alg.additionalData)) : '', tag: alg.tagLength || 128, data: __mfHex(__mfBytes(data))}); },
    encrypt: function(alg, key, data){ return __mfCall('encrypt', {alg: __mfAlgName(alg), key: key.__raw, iv: alg.iv ? __mfHex(__mfBytes(alg.iv)) : '', ad: alg.additionalData ? __mfHex(__mfBytes(alg.additionalData)) : '', tag: alg.tagLength || 128, data: __mfHex(__mfBytes(data))}); }
  }
};
var performance = { now: function(){ return Date.now(); }, timeOrigin: Date.now() };
var fetch = function(){ return Promise.reject(new TypeError('fetch is not available')); };
var XMLHttpRequest = function(){}; var Request = function(){}; var Headers = function(){};
var FormData = function(){}; var File = function(){}; var ReadableStream = function(){};
var AbortController = function(){ this.signal = {aborted: false, addEventListener: function(){}}; this.abort = function(){}; }; var AbortSignal = function(){};
var TextEncoderStream = undefined; var WorkerGlobalScope = undefined; var importScripts = undefined;
var queueMicrotask = function(f){ Promise.resolve().then(f); };
"""  # noqa: E501

# The driver: wires the discovered exports onto an axios instance exactly like the
# entry module does, and exposes sign/decode as promise-returning thunks for
# ``_run_async``. ``__mfSignFn`` mirrors axios ``Axios#_request`` (merge instance
# defaults, flatten per-method header buckets into AxiosHeaders, lower-case method)
# before handing the config to the request interceptor with ``getUri`` — the same
# ``e=>j(e,e=>fe.getUri(e))`` the SPA wires.
_DRIVER_JS = r"""
var __mfRes, __mfGen = 0;
function __mfStart(fn){ var g = ++__mfGen; __mfRes = undefined; Promise.resolve().then(fn).then(function(v){ if (g === __mfGen) __mfRes = {ok: true, v: v}; }, function(e){ if (g === __mfGen) __mfRes = {ok: false, e: String((e && (e.message || e.name)) || e)}; }); }
function __mfWire(m, axName, reqName, respName, base){
  if (!m) return 'module missing';
  var ax = m[axName], req = m[reqName], resp = respName === null ? null : m[respName];
  if (typeof req !== 'function') return 'request interceptor is not a function';
  if (!ax || typeof ax.create !== 'function') return 'axios export has no create()';
  if (resp !== null && typeof resp !== 'function') return 'response interceptor is not a function';
  var inst = ax.create({baseURL: base, withCredentials: true, headers: {Accept: 'application/json', 'Content-Type': 'application/json'}});
  globalThis.__mfP = {ax: ax, req: req, resp: resp, inst: inst};
  return 'ok';
}
function __mfUnsigned(path, params){ return __mfP.inst.getUri({url: path, params: params}); }
function __mfSignFn(path, params){ return function(){
  var P = __mfP; var cfg = {method: 'get', url: path, params: params};
  if (typeof P.ax.mergeConfig === 'function') cfg = P.ax.mergeConfig(P.inst.defaults, cfg);
  var h = cfg.headers || {}; var flat = Object.assign({}, h.common || {}, h.get || {}); var rest = {};
  Object.keys(h).forEach(function(k){ if (['delete','get','head','post','put','patch','common'].indexOf(k) < 0) rest[k] = h[k]; });
  cfg.headers = P.ax.AxiosHeaders ? P.ax.AxiosHeaders.concat(flat, rest) : Object.assign(flat, rest);
  cfg.method = 'get';
  return Promise.resolve(P.req(cfg, function(c){ return P.inst.getUri(c); })).then(function(c){ return P.inst.getUri(c || cfg); });
}; }
function __mfDecodeFn(hex, status, hdrs){ return function(){
  var P = __mfP;
  var resp = {data: __mfUnhex(hex), status: status, statusText: '', headers: P.ax.AxiosHeaders ? new P.ax.AxiosHeaders(hdrs) : hdrs, config: {responseType: 'arraybuffer', method: 'get'}, request: {}};
  return Promise.resolve(P.resp(resp)).then(function(r){
    var d = (r && typeof r === 'object' && 'data' in r) ? r.data : r;
    if (d instanceof ArrayBuffer || ArrayBuffer.isView(d)) d = JSON.parse(__mfText(__mfBytes(d)));
    else if (typeof d === 'string') d = JSON.parse(d);
    return d;
  });
}; }
"""  # noqa: E501


# ─────────────────────────────── discovery ────────────────────────────────


def find_entry_url(html: str) -> str | None:
    """The homepage's ES-module entry script on the static CDN, else ``None``.

    Prefers ``<script type="module" src>``; the URL must match :data:`ASSET_URL_RE`
    (SSRF pin) — a module script on any other host is ignored.
    """
    for m in _SCRIPT_TAG_RE.finditer(html):
        attrs = {
            a.group(1).lower(): (a.group(2) if a.group(2) is not None else a.group(3))
            for a in _ATTR_RE.finditer(m.group(1))
        }
        src = attrs.get("src")
        if attrs.get("type", "").lower() == "module" and src:
            if _ASSET_FULL_RE.match(src):
                return src
    return None


def find_boot_globals(html: str) -> dict[str, str]:
    """``window.__X = "…";`` string literals from the homepage inline scripts.

    The protection module reads ``window.__config`` (and the SPA ``window.__build``);
    each value is re-validated as a JSON string literal before it reaches the engine.
    """
    out: dict[str, str] = {}
    for m in _BOOT_GLOBAL_RE.finditer(html):
        try:
            value = json.loads(m.group(2))
        except ValueError:
            continue
        if isinstance(value, str):
            out[m.group(1)] = value
    return out


@dataclass(frozen=True)
class ProtectionRef:
    """Where the signer lives, as wired by the entry module."""

    module_url: str  # the chunk exporting the interceptors (SSRF-pinned asset URL)
    request_export: str  # export name of the axios request interceptor
    response_export: str | None  # export name of the response interceptor (decoder)
    axios_export: str  # export name of the bundled axios (``create`` / ``getUri``)
    api_base: str  # the axios instance ``baseURL`` (``/api/v2``)


@dataclass(frozen=True)
class _ImportStmt:
    spec: str
    named: tuple[tuple[str, str], ...]  # (imported, local)
    namespace: str | None
    default: str | None


def _split_leading_imports(js: str) -> tuple[list[_ImportStmt], str]:
    """Peel the module's leading static ``import`` statements off ``js``."""
    stmts: list[_ImportStmt] = []
    pos = 0
    while True:
        m = _IMPORT_STMT_RE.match(js, pos)
        if m is None:
            break
        named: list[tuple[str, str]] = []
        if m.group("named") is not None:
            for item in m.group("named").split(","):
                item = item.strip()
                if not item:
                    continue
                parts = re.split(r"\s+as\s+", item)
                imported, local = (parts[0], parts[-1])
                if not (_IDENT_RE.match(imported) and _IDENT_RE.match(local)):
                    raise ValueError(f"unsupported import binding {item!r}")
                named.append((imported, local))
        stmts.append(
            _ImportStmt(
                spec=m.group("spec"),
                named=tuple(named),
                namespace=m.group("ns"),
                default=m.group("default"),
            )
        )
        pos = m.end()
    return stmts, js[pos:]


def _resolve_asset(base_url: str, spec: str) -> str | None:
    url = urljoin(base_url, spec)
    return url if _ASSET_FULL_RE.match(url) else None


def module_import_urls(module_url: str, js: str) -> list[str]:
    """Static import URLs of one module (SSRF-pinned; off-pin specifiers raise)."""
    try:
        stmts, _ = _split_leading_imports(js)
    except ValueError as exc:
        raise VrfSignerError("not_exposed", f"{module_url}: {exc}") from exc
    urls: list[str] = []
    for st in stmts:
        url = _resolve_asset(module_url, st.spec)
        if url is None:
            raise VrfSignerError(
                "not_exposed", f"{module_url} imports off-CDN module {st.spec!r}"
            )
        urls.append(url)
    return urls


def _first_arg(js: str, start: int) -> str | None:
    """Text of the first call argument beginning at ``start`` (just after ``(``)."""
    depth = 0
    i = start
    quote: str | None = None
    while i < len(js):
        ch = js[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return js[start:i]
            depth -= 1
        elif ch == "," and depth == 0:
            return js[start:i]
        i += 1
    return None


def _handler_calls(arg: str) -> tuple[list[str], bool]:
    """Callee names applied to the handler's own parameter, in source order.

    ``e=>j(e,e=>fe.getUri(e))`` → (["j"], False); ``e=>(oe(e),ne(e))`` →
    (["oe","ne"], False); a bare identifier ``j`` → (["j"], True).
    """
    arg = arg.strip()
    if _IDENT_RE.match(arg):
        return [arg], True
    m = re.match(r"^(?:async\s*)?\(?\s*([\w$]+)\s*\)?\s*=>", arg)
    if m is None:
        return [], False
    param = re.escape(m.group(1))
    calls = re.findall(rf"(?<![\w$.])([\w$]+)\(\s*{param}\s*[,)]", arg[m.end() :])
    return calls, False


def parse_entry(entry_url: str, entry_js: str) -> ProtectionRef:
    """Find the interceptor/axios exports the entry module wires onto its API client.

    Raises ``no_chunk`` when the entry wires no request interceptor from an imported
    chunk, ``not_exposed`` when the wiring is found but cannot be fully resolved.
    """
    try:
        stmts, _ = _split_leading_imports(entry_js)
    except ValueError as exc:
        raise VrfSignerError("not_exposed", f"entry imports: {exc}") from exc
    bindings: dict[str, tuple[str, str]] = {}  # local → (imported, module url)
    for st in stmts:
        url = _resolve_asset(entry_url, st.spec)
        if url is None:
            continue
        for imported, local in st.named:
            bindings[local] = (imported, url)

    req_match = None
    req_local: str | None = None
    for m in _REQ_USE_RE.finditer(entry_js):
        arg = _first_arg(entry_js, m.end())
        if arg is None:
            continue
        calls, _bare = _handler_calls(arg)
        hit = next((c for c in calls if c in bindings), None)
        if hit is not None:
            req_match, req_local = m, hit
            break
    if req_match is None or req_local is None:
        raise VrfSignerError(
            "no_chunk",
            f"entry {entry_url} wires no axios request interceptor from an imported "
            "chunk",
        )
    req_export, module_url = bindings[req_local]
    inst = re.escape(req_match.group(1))

    resp_export: str | None = None
    resp_m = re.search(_RESP_USE_TMPL.format(inst=inst), entry_js)
    if resp_m is not None:
        arg = _first_arg(entry_js, resp_m.end())
        if arg is not None:
            calls, _bare = _handler_calls(arg)
            same = [c for c in calls if bindings.get(c, ("", ""))[1] == module_url]
            if same:
                resp_export = bindings[same[-1]][0]

    create_m = re.search(_CREATE_TMPL.format(inst=inst), entry_js)
    if create_m is None or bindings.get(create_m.group(1), ("", ""))[1] != module_url:
        raise VrfSignerError(
            "not_exposed",
            f"entry {entry_url}: API client is not created from the signer chunk's "
            "axios",
        )
    axios_export = bindings[create_m.group(1)][0]
    base_m = _BASEURL_RE.search(entry_js, create_m.end(), create_m.end() + 400)
    api_base = base_m.group(2) if base_m else ""
    if not api_base.startswith("/"):
        raise VrfSignerError(
            "not_exposed", f"entry {entry_url}: API client baseURL not found"
        )
    return ProtectionRef(
        module_url=module_url,
        request_export=req_export,
        response_export=resp_export,
        axios_export=axios_export,
        api_base=api_base.rstrip("/"),
    )


# ─────────────────────────────── linking ──────────────────────────────────


def _link_one(url: str, js: str) -> tuple[str, list[str]]:
    """One ES module → a strict IIFE registering its exports in ``__mfMods``."""
    try:
        stmts, body = _split_leading_imports(js)
    except ValueError as exc:
        raise VrfSignerError("not_exposed", f"{url}: {exc}") from exc
    tail = _EXPORT_TAIL_RE.search(body)
    exports: list[tuple[str, str]] = []  # (alias, local)
    if tail is not None:
        for item in tail.group("names").split(","):
            item = item.strip()
            if not item:
                continue
            parts = re.split(r"\s+as\s+", item)
            local, alias = parts[0], parts[-1]
            if not (_IDENT_RE.match(local) and _IDENT_RE.match(alias)):
                raise VrfSignerError("not_exposed", f"{url}: export {item!r}")
            exports.append((alias, local))
        body = body[: tail.start()]
    # Any other export form (``export default`` …) is a SyntaxError inside the IIFE and
    # surfaces as a ``not_exposed`` evaluation failure.
    deps: list[str] = []
    prelude: list[str] = []
    for st in stmts:
        dep = _resolve_asset(url, st.spec)
        if dep is None:
            raise VrfSignerError("not_exposed", f"{url} imports {st.spec!r} off-CDN")
        deps.append(dep)
        ref = f"__mfMods[{json.dumps(dep)}]"
        for imported, local in st.named:
            prelude.append(f"const {local}={ref}[{json.dumps(imported)}];")
        if st.namespace:
            prelude.append(f"const {st.namespace}={ref};")
        if st.default:
            prelude.append(f"const {st.default}={ref}['default'];")
    ret = ",".join(f"{json.dumps(alias)}:{local}" for alias, local in exports)
    script = (
        f"__mfMods[{json.dumps(url)}]=(function(){{'use strict';"
        f"{''.join(prelude)}\n{body}\n;return {{{ret}}};}}).call(undefined);\n"
    )
    return script, deps


def link_modules(modules: Mapping[str, str], root_url: str) -> str:
    """Link ``root_url`` and its static imports into ONE script, deps first.

    ES-module semantics we rely on are preserved: strict mode, ``this === undefined``
    at module top level, one evaluation per module. Live bindings degrade to the
    value at module end — fine for the function/object exports involved.
    """
    order: list[str] = []
    scripts: dict[str, str] = {}
    visiting: set[str] = set()

    def visit(url: str) -> None:
        if url in scripts:
            return
        if url in visiting:
            raise VrfSignerError("not_exposed", f"circular import at {url}")
        if url not in modules:
            raise VrfSignerError("not_exposed", f"module {url} was not fetched")
        visiting.add(url)
        script, deps = _link_one(url, modules[url])
        for dep in deps:
            visit(dep)
        visiting.discard(url)
        scripts[url] = script
        order.append(url)

    visit(root_url)
    return "var __mfMods = globalThis.__mfMods || (globalThis.__mfMods = {});\n" + (
        "".join(scripts[u] for u in order)
    )


# ─────────────────────────────── bridge ───────────────────────────────────


_HASHES = {
    "SHA-1": "sha1",
    "SHA-256": "sha256",
    "SHA-384": "sha384",
    "SHA-512": "sha512",
}


def _crypto_op(op: Mapping[str, Any]) -> bytes:
    """Settle one queued WebCrypto / inflate op with standard primitives.

    These are the BROWSER's primitives (what ``crypto.subtle`` / ``DecompressionStream``
    provide natively) — the site's chunk still decides keys, messages and envelopes.
    """
    kind = op.get("op")
    data = bytes.fromhex(str(op.get("data", "")))
    if kind == "sign":
        if op.get("alg") != "HMAC":
            raise ValueError(f"unsupported sign alg {op.get('alg')!r}")
        digest = _HASHES[str(op.get("hash"))]
        return hmac.new(bytes.fromhex(str(op["key"])), data, digest).digest()
    if kind == "digest":
        return hashlib.new(_HASHES[str(op.get("alg"))], data).digest()
    if kind in ("decrypt", "encrypt"):
        if op.get("alg") != "AES-GCM" or int(op.get("tag", 128)) != 128:
            raise ValueError(f"unsupported cipher {op.get('alg')!r}")
        aes = AESGCM(bytes.fromhex(str(op["key"])))
        iv = bytes.fromhex(str(op.get("iv", "")))
        ad = bytes.fromhex(str(op.get("ad", ""))) or None
        if kind == "decrypt":
            return aes.decrypt(iv, data, ad)
        return aes.encrypt(iv, data, ad)
    if kind == "inflate":
        wbits = {"deflate-raw": -15, "deflate": 15, "gzip": 31}[str(op.get("fmt"))]
        inflater = zlib.decompressobj(wbits)
        out = inflater.decompress(data, _MAX_INFLATE_BYTES)
        if inflater.unconsumed_tail:
            raise ValueError("inflated body exceeds the size cap")
        if not inflater.eof:
            # PR #384 review: zlib hands back the bytes of a stream that never
            # reached its end marker without complaint; the browser's
            # DecompressionStream this stands in for errors on it. Truncated →
            # a decode error, never a partial body.
            raise ValueError("compressed stream ended before its end marker")
        return out
    raise ValueError(f"unsupported op {kind!r}")


class _RetiredRuntime(RuntimeError):
    """A call reached a runtime an earlier unsettled call already retired."""


class _UnsettledCall(RuntimeError):
    """A sign/decode left the engine MID-FLIGHT (PR #384 review, round 2).

    Budget spent, per-call engine timeout, runaway job queue, a bridge-round
    exception, or a promise that never settled: the context still holds that call's
    queued jobs / bridged ops. ``__mfStart``'s generation guard already stops such a
    call's late continuation from writing the NEXT call's result slot; the runtime is
    additionally RETIRED so its leftovers never run again.
    """


def _check_budget(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise _UnsettledCall("signer call exceeded its time budget")


def _drain_jobs(ctx: Any, deadline: float) -> None:
    """Run queued promise jobs until none is left, the count cap, or ``deadline``.

    Jobs still queued when the budget runs out stay queued (PR #384 review) — which
    is why the caller retires the runtime on :class:`_UnsettledCall`.
    """
    for _ in range(_MAX_JOBS_PER_DRAIN):
        if not ctx.execute_pending_job():
            return
        _check_budget(deadline)
    raise _UnsettledCall("runaway promise job queue")


def _run_async(ctx: Any, fn_js: str, deadline: float | None = None) -> Any:
    """Run ``fn_js`` (a JS function expression returning a value or promise) to
    settlement, servicing bridged ops; returns the JSON-decoded result.

    ONE ``deadline`` bounds the whole call (default: ``_CALL_BUDGET_S`` from now; a
    build passes its own so the probe sign does not start a second budget). It is
    checked before every engine entry and once more before returning (PR #384 review,
    round 3), so a call never reports success past its budget; the per-entry engine
    limit bounds the overshoot of the entry in progress.

    MUST be called on ``_JS_THREAD``.
    """
    if deadline is None:
        deadline = time.monotonic() + _CALL_BUDGET_S
    try:
        _check_budget(deadline)
        ctx.eval(f"__mfStart({fn_js});")
        for _ in range(_MAX_BRIDGE_ROUNDS):
            _drain_jobs(ctx, deadline)
            ops = json.loads(ctx.eval("__mfTake()"))
            if not ops:
                break
            for op in ops:
                _check_budget(deadline)
                try:
                    result = _crypto_op(op)
                except Exception:  # noqa: BLE001 — a failed op rejects its JS promise
                    ctx.eval(f"__mfSettle({int(op['id'])}, false, '')")
                    continue
                ctx.eval(
                    f"__mfSettle({int(op['id'])}, true, {json.dumps(result.hex())})"
                )
        else:
            # PR #384 review (round 3): the last round's settles were never drained,
            # so a continuation is still queued even if the result slot is already
            # filled. The generation guard protects that slot, not the module's own
            # state — the call is unsettled.
            raise _UnsettledCall("bridge round limit reached with work still queued")
        _check_budget(deadline)
        raw = ctx.eval("JSON.stringify(__mfRes === undefined ? null : __mfRes)")
        res = json.loads(raw) if isinstance(raw, str) else None
        _check_budget(deadline)
    except _UnsettledCall:
        raise
    except Exception as exc:
        # An engine timeout / exception between ``__mfStart`` and the result read
        # leaves the call's jobs and ops queued exactly like a spent budget does.
        raise _UnsettledCall(str(exc)) from exc
    if not isinstance(res, dict):
        raise _UnsettledCall("signer call never settled")
    if not res.get("ok"):
        raise RuntimeError(str(res.get("e")))
    return res.get("v")


# ─────────────────────────────── runtime ──────────────────────────────────


_PROBE_PATH = "/titles"
_PROBE_PARAMS: dict[str, Any] = {"keyword": "probe", "limit": 1}


class MangaFireProtection:
    """The site's request/response interceptors, live in one QuickJS context.

    SYNC + blocking by design — callers offload with ``asyncio.to_thread``; every
    engine touch runs on ``_JS_THREAD``. ``build`` is the homepage ``window.__build``
    (the API echoes it as ``x-build``; a mismatch means the site rotated).
    """

    def __init__(
        self,
        ref: ProtectionRef,
        modules: Mapping[str, str],
        boot_globals: Mapping[str, str] | None = None,
    ) -> None:
        self.ref = ref
        self.api_base = ref.api_base
        boot = dict(boot_globals or {})
        self.build: str | None = boot.get("__build")
        # PR #384 review (round 2): set once a call left the engine mid-flight
        # (:class:`_UnsettledCall`). A retired runtime refuses every later call; the
        # source swaps it through its single-flight ``_get_signer`` rebuild.
        self.retired = False
        script = link_modules(modules, ref.module_url)
        try:
            self._ctx = _JS_THREAD.submit(self._build, script, boot).result()
        except VrfSignerError:
            raise
        except Exception as exc:
            raise VrfSignerError(
                "not_exposed", f"{ref.module_url} failed to evaluate: {exc}"
            ) from exc

    def _build(self, script: str, boot: Mapping[str, str]) -> Any:
        # PR #384 review (round 3): ONE budget for the whole build — module eval,
        # startup drain, wiring, the unsigned probe and the probe sign — checked
        # before each engine entry. (A live build takes ~0.4 s.)
        deadline = time.monotonic() + _CALL_BUDGET_S
        ctx = quickjs.Context()
        ctx.set_memory_limit(_MEMORY_LIMIT)  # limits FIRST, before any third-party JS
        ctx.set_time_limit(_TIME_LIMIT_S)
        ctx.eval(_SHIM)
        ctx.eval(_WEB_SHIM)
        ctx.eval(_DRIVER_JS)
        for name, value in boot.items():
            ctx.eval(f"window[{json.dumps(name)}] = {json.dumps(value)};")
        _check_budget(deadline)
        ctx.eval(script)
        _drain_jobs(ctx, deadline)
        _check_budget(deadline)
        ref = self.ref
        args = ", ".join(
            json.dumps(v)
            for v in (
                ref.axios_export,
                ref.request_export,
                ref.response_export,
                ref.api_base,
            )
        )
        wired = ctx.eval(f"__mfWire(__mfMods[{json.dumps(ref.module_url)}], {args})")
        if wired != "ok":
            raise VrfSignerError("not_exposed", f"{ref.module_url}: {wired}")
        # Behaviour check: the interceptor must change the probe URL (add the token
        # param — named ``vrf`` today, but the name is the chunk's business).
        _check_budget(deadline)
        unsigned = ctx.eval(
            f"__mfUnsigned({json.dumps(_PROBE_PATH)}, {json.dumps(_PROBE_PARAMS)})"
        )
        signed = self._sign_on_thread(ctx, _PROBE_PATH, _PROBE_PARAMS, deadline)
        if urlparse(signed).query == urlparse(str(unsigned)).query:
            raise VrfSignerError(
                "not_exposed",
                f"{ref.module_url}: request interceptor added no token to the URL",
            )
        return ctx

    def _sign_on_thread(
        self,
        ctx: Any,
        path: str,
        params: Mapping[str, Any],
        deadline: float | None = None,
    ) -> str:
        fn = f"__mfSignFn({json.dumps(path)}, {json.dumps(dict(params))})"
        try:
            url = self._run(ctx, fn, deadline)
        except Exception as exc:
            raise VrfSignerError(
                "not_exposed",
                f"sign failed: {exc}",
                runtime_retired=isinstance(exc, (_UnsettledCall, _RetiredRuntime)),
            ) from exc
        if not isinstance(url, str) or not url:
            raise VrfSignerError("not_exposed", "sign returned no URL")
        absolute = urljoin(f"{SITE_ORIGIN}/", url)
        parsed = urlparse(absolute)
        # Untrusted engine output → the gateway chose the endpoint, the site's code
        # only signs it. Pin https + the bare API host (``netloc``: no port, no
        # userinfo) + the EXACT path that was asked for; only the query — where the
        # interceptor serializes the params and appends its token — is the chunk's
        # (PR #384 review, round 3; the live interceptor returns exactly this shape).
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != _SITE_HOST
            or unquote(parsed.path) != unquote(f"{self.api_base}{path}")
        ):
            raise VrfSignerError(
                "not_exposed",
                f"signer produced a URL off the requested endpoint: {url!r}",
            )
        return absolute

    def _run(self, ctx: Any, fn_js: str, deadline: float | None = None) -> Any:
        """:func:`_run_async`, retiring this runtime when the call is left unsettled.

        MUST be called on ``_JS_THREAD`` (which serializes every call, so the flag is
        read and written by one thread).
        """
        if self.retired:
            raise _RetiredRuntime("signer runtime retired after an unsettled call")
        try:
            return _run_async(ctx, fn_js, deadline)
        except _UnsettledCall:
            self.retired = True
            raise

    def sign(self, path: str, params: Mapping[str, Any]) -> str:
        """Absolute signed URL for GET ``{api_base}{path}`` with ``params``."""
        return _JS_THREAD.submit(self._sign_on_thread, self._ctx, path, params).result()

    def decode(self, status: int, headers: Mapping[str, str], body: bytes) -> Any:
        """Run the response interceptor over a raw 2xx body → the JSON payload."""
        if len(body) > _MAX_BODY_BYTES:
            raise VrfSignerError("decode", f"body too large ({len(body)} bytes)")
        if self.ref.response_export is None:
            try:
                return json.loads(body)
            except ValueError as exc:
                raise VrfSignerError(
                    "decode", "non-JSON body and no response interceptor found"
                ) from exc
        hdrs = {str(k).lower(): str(v) for k, v in headers.items()}
        fn = (
            f"__mfDecodeFn({json.dumps(body.hex())}, {int(status)}, {json.dumps(hdrs)})"
        )
        try:
            return _JS_THREAD.submit(self._run, self._ctx, fn).result()
        except Exception as exc:
            raise VrfSignerError(
                "decode",
                str(exc),
                runtime_retired=isinstance(exc, (_UnsettledCall, _RetiredRuntime)),
            ) from exc
