"""Page-validation probe: truncated-page detection cost and coverage (261130-wvy, #386).

Ungated recon tool (beside ``probe_rate_limits.py``; ``scripts`` is outside the
ruff/mypy gate). Issue #386: ``is_valid_image`` ran only Pillow ``verify()``, which
parses headers/structure but never touches pixel data, so a page cut short by a
dropped connection or a partial CDN object passed validation and was packaged.

Subcommands
-----------
``bench ROOT... --out PATH``
    Walks every ``**/*.cbz`` under each ROOT and, per page, times three checks
    (minimum of 3 runs, ``time.perf_counter_ns``):

    * V -- ``Image.open(...).verify()`` (the pre-#386 validator),
    * L -- ``Image.open(...).load()`` (Option A: full decode),
    * S -- a per-format structural truncation candidate (Option B).

    It also measures the peak RSS of decoding the largest pages in a child
    process, a truncation coverage matrix over generated and real images, and the
    corpus false-rejection count of each structural candidate. It then applies the
    pre-registered decision rule from the 261130-wvy plan and writes the full
    report as JSON to ``--out``.

``check ROOT...``
    Runs the SHIPPED ``manga_gateway.jobs.package.is_valid_image`` over every page
    of every CBZ under each ROOT. Exit 0: zero rejections and the added cost over
    verify-only is within BUDGET. Exit 1: any rejection. Exit 2: budget overrun.
    ``--trailer N`` appends N bytes after every page to prove bytes after a
    complete image are never rejected (the budget is reported, not gated, then).

Run with ``uv run python -I scripts/page_validation_probe.py ...`` so the
interpreter never imports modules from the cwd or the script directory. Corpus
roots are positional; no machine path is hardcoded. Nothing from a corpus is ever
written anywhere except the summary numbers in the JSON report.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import statistics
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import PIL
from PIL import Image

# ---------------------------------------------------------------------------
# Pre-registered BUDGET (261130-wvy plan, "Pre-registered decision rule").
# ---------------------------------------------------------------------------
BUDGET_P95_MS = 5.0  # added cost over verify-only, p95 per page
BUDGET_TOTAL_MS = 1000.0  # added cost over verify-only, total over the N largest
BUDGET_MEM_MIB = 256.0  # worst-case concurrent decoded memory (decode-always only)
LARGEST_N = 200
# config.py defaults: image_fetch_concurrency=6 x max_concurrent_chapters=8.
CONCURRENT_VALIDATIONS = 6 * 8
FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "AVIF")
CUT_LABELS = ("50%", "90%", "len-16", "len-2", "len-1")
PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
RUNS = 3


# ---------------------------------------------------------------------------
# Format sniffing + structural candidates (measurement copies; the production
# versions live in manga_gateway.jobs.package._structure_verdict).
# ---------------------------------------------------------------------------
def magic_format(data: bytes) -> str:
    """Magic-byte format name (Pillow naming) or ``other``."""
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"GIF8"):
        return "GIF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data[4:8] == b"ftyp":
        return "AVIF"
    return "other"


def s_jpeg(data: bytes) -> bool | None:
    return data[-2:] == b"\xff\xd9"


def s_png(data: bytes) -> bool | None:
    return data.endswith(PNG_IEND)


def s_webp(data: bytes) -> bool | None:
    if len(data) < 12:
        return False
    return int.from_bytes(data[4:8], "little") + 8 <= len(data)


def s_avif(data: bytes) -> bool | None:
    n = len(data)
    off = 0
    while off < n:
        if n - off < 8:
            return False
        size = int.from_bytes(data[off : off + 4], "big")
        header = 8
        if size == 1:
            if n - off < 16:
                return False
            size = int.from_bytes(data[off + 8 : off + 16], "big")
            header = 16
        elif size == 0:
            return True  # box extends to end of file
        if size < header or off + size > n:
            return False
        off += size
    return off == n


def _gif_sub_blocks(data: bytes, off: int) -> int | None:
    """Skip data sub-blocks from ``off``; return the offset after the terminator,
    or ``None`` if the stream runs off the end."""
    n = len(data)
    while True:
        if off >= n:
            return None
        size = data[off]
        off += 1
        if size == 0:
            return off
        off += size


def s_gif(data: bytes) -> bool | None:
    n = len(data)
    if n < 13:
        return False
    packed = data[10]
    off = 13
    if packed & 0x80:
        off += 3 * (1 << ((packed & 7) + 1))
    while True:
        if off >= n:
            return False
        intro = data[off]
        if intro == 0x3B:
            return True
        if intro == 0x21:
            if off + 2 > n:
                return False
            nxt = _gif_sub_blocks(data, off + 2)
        elif intro == 0x2C:
            if off + 10 > n:
                return False
            lpacked = data[off + 9]
            off += 10
            if lpacked & 0x80:
                off += 3 * (1 << ((lpacked & 7) + 1))
            if off + 1 > n:
                return False
            nxt = _gif_sub_blocks(data, off + 1)
        else:
            return None  # unrecognised introducer: undetermined
        if nxt is None:
            return False
        off = nxt


STRUCTURAL: dict[str, Callable[[bytes], bool | None]] = {
    "JPEG": s_jpeg,
    "PNG": s_png,
    "GIF": s_gif,
    "WEBP": s_webp,
    "AVIF": s_avif,
}


def structural(data: bytes, fmt: str) -> bool | None:
    fn = STRUCTURAL.get(fmt)
    return None if fn is None else fn(data)


# ---------------------------------------------------------------------------
# Checks under test
# ---------------------------------------------------------------------------
def check_v(data: bytes) -> tuple[bool, str | None]:
    try:
        Image.open(io.BytesIO(data)).verify()
        return True, None
    except Exception as exc:  # noqa: BLE001 - recon: record every failure type
        return False, type(exc).__name__


def check_l(data: bytes) -> tuple[bool, str | None]:
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def time_min(fn: Callable[[], object], runs: int = RUNS) -> float:
    """Minimum wall time of ``fn`` over ``runs`` runs, in milliseconds."""
    best = float("inf")
    for _ in range(runs):
        t0 = time.perf_counter_ns()
        fn()
        best = min(best, (time.perf_counter_ns() - t0) / 1e6)
    return best


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(q * (len(s) - 1))))
    return s[k]


def dist(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0, "median": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "n": len(values),
        "median": round(statistics.median(values), 4),
        "p95": round(pct(values, 0.95), 4),
        "max": round(max(values), 4),
    }


# ---------------------------------------------------------------------------
# Corpus walk
# ---------------------------------------------------------------------------
@dataclass
class Page:
    root: str
    archive: str
    entry: str
    fmt: str
    size: int
    width: int = 0
    height: int = 0
    bands: int = 0
    timings: dict[str, float] = field(default_factory=dict)
    verdicts: dict[str, Any] = field(default_factory=dict)

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def cbz(self) -> Path:
        return Path(self.root) / self.archive


def iter_pages(roots: list[str]) -> Iterator[tuple[Page, bytes]]:
    for root in roots:
        base = Path(root)
        for cbz in sorted(base.rglob("*.cbz")):
            with zipfile.ZipFile(cbz) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    data = zf.read(info)
                    page = Page(
                        root=str(base),
                        archive=str(cbz.relative_to(base)),
                        entry=info.filename,
                        fmt=magic_format(data),
                        size=len(data),
                    )
                    try:
                        with Image.open(io.BytesIO(data)) as im:
                            page.width, page.height = im.size
                            page.bands = len(im.getbands())
                    except Exception:  # noqa: BLE001
                        pass
                    yield page, data


# ---------------------------------------------------------------------------
# Peak memory (child process per page)
# ---------------------------------------------------------------------------
_MEM_CHILD = r"""
import io, resource, sys, zipfile
import PIL
from PIL import Image
cbz, entry = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(cbz) as zf:
    data = zf.read(entry)
scale = 1 if sys.platform == "darwin" else 1024
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
with Image.open(io.BytesIO(data)) as im:
    im.load()
after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
print(after - before)
"""


def peak_rss_mib(cbz: Path, entry: str) -> float | None:
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _MEM_CHILD, str(cbz), entry],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return round(int(proc.stdout.strip()) / 2**20, 2)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Truncation matrix fixtures
# ---------------------------------------------------------------------------
def generated_fixtures(width: int = 64, height: int = 256) -> dict[str, bytes]:
    rng = random.Random(386)
    img = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    img2 = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    out: dict[str, bytes] = {}

    def save(name: str, im: Image.Image, **kw: Any) -> None:
        buf = io.BytesIO()
        im.save(buf, **kw)
        out[name] = buf.getvalue()

    save("JPEG baseline", img, format="JPEG", quality=85)
    save("JPEG progressive", img, format="JPEG", quality=85, progressive=True)
    save("PNG", img, format="PNG")
    save("GIF static", img.convert("P"), format="GIF")
    save(
        "GIF animated",
        img.convert("P"),
        format="GIF",
        save_all=True,
        append_images=[img2.convert("P")],
        loop=0,
        duration=100,
        comment=b"261130-wvy",
    )
    save("WEBP lossy", img, format="WEBP", quality=80)
    save("WEBP lossless", img, format="WEBP", lossless=True)
    save("AVIF", img, format="AVIF", quality=60)
    return out


def cuts(n: int) -> list[tuple[str, int]]:
    return [
        ("50%", n // 2),
        ("90%", n * 9 // 10),
        ("len-16", n - 16),
        ("len-2", n - 2),
        ("len-1", n - 1),
    ]


def matrix_rows(name: str, fmt: str, data: bytes) -> list[dict[str, Any]]:
    rows = []
    for label, at in cuts(len(data)):
        piece = data[:at]
        v_ok, v_exc = check_v(piece)
        l_ok, l_exc = check_l(piece)
        s = structural(piece, fmt)
        rows.append(
            {
                "fixture": name,
                "format": fmt,
                "cut": label,
                "bytes": at,
                "V_rejects": not v_ok,
                "V_exception": v_exc,
                "L_rejects": not l_ok,
                "L_exception": l_exc,
                "S": "reject" if s is False else ("accept" if s else "undetermined"),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# bench
# ---------------------------------------------------------------------------
def cmd_bench(args: argparse.Namespace) -> int:
    pages: list[Page] = []
    smallest: dict[str, tuple[int, bytes, str]] = {}
    jpeg_trailing: list[dict[str, Any]] = []
    s_offenders: list[dict[str, Any]] = []
    whole_fails: dict[str, list[str]] = {"V": [], "L": []}

    t_start = time.time()
    for page, data in iter_pages(args.roots):
        fmt = page.fmt
        page.timings["V"] = time_min(partial(check_v, data))
        page.timings["L"] = time_min(partial(check_l, data))
        page.timings["S"] = time_min(partial(structural, data, fmt))
        v_ok, _ = check_v(data)
        l_ok, _ = check_l(data)
        s = structural(data, fmt)
        page.verdicts = {"V": v_ok, "L": l_ok, "S": s}
        ident = f"{page.archive}:{page.entry}"
        if not v_ok:
            whole_fails["V"].append(ident)
        if not l_ok:
            whole_fails["L"].append(ident)
        if s is False:
            s_offenders.append(
                {
                    "archive": page.archive,
                    "entry": page.entry,
                    "format": fmt,
                    "size": page.size,
                    "tail32": data[-32:].hex(),
                }
            )
        if fmt == "JPEG":
            last = data.rfind(b"\xff\xd9")
            if last != -1 and last + 2 != len(data):
                jpeg_trailing.append(
                    {
                        "archive": page.archive,
                        "entry": page.entry,
                        "trailing_bytes": len(data) - last - 2,
                        "trailer_hex": data[last + 2 : last + 2 + 32].hex(),
                    }
                )
        if fmt in FORMATS and (fmt not in smallest or page.size < smallest[fmt][0]):
            smallest[fmt] = (page.size, data, ident)
        pages.append(page)
    walk_s = time.time() - t_start

    if not pages:
        print("no pages found under the given roots", file=sys.stderr)
        return 1

    # --- per-format distributions ---------------------------------------
    per_format: dict[str, Any] = {}
    for fmt in sorted({p.fmt for p in pages}):
        sub = [p for p in pages if p.fmt == fmt]
        per_format[fmt] = {
            "pages": len(sub),
            **{k: dist([p.timings[k] for p in sub]) for k in ("V", "L", "S")},
        }

    added_l = [p.timings["L"] - p.timings["V"] for p in pages]
    added_s = [p.timings["S"] for p in pages]  # S runs in addition to V

    largest = sorted(pages, key=lambda p: p.pixels, reverse=True)[:LARGEST_N]

    def totals(group: list[Page]) -> dict[str, float]:
        v = sum(p.timings["V"] for p in group)
        lo = sum(p.timings["L"] for p in group)
        s = sum(p.timings["S"] for p in group)
        return {
            "pages": len(group),
            "V_ms": round(v, 2),
            "L_ms": round(lo, 2),
            "S_ms": round(s, 2),
            "added_L_over_V_ms": round(lo - v, 2),
            "added_S_over_V_ms": round(s, 2),
        }

    archives: dict[str, list[Page]] = {}
    for p in pages:
        archives.setdefault(f"{Path(p.root).name}/{p.archive}", []).append(p)
    big_archive_name, big_archive = max(
        archives.items(), key=lambda kv: (len(kv[1]), sum(p.size for p in kv[1]))
    )

    # --- memory --------------------------------------------------------
    cpu = os.cpu_count() or 1
    executor_workers = min(32, cpu + 4)
    concurrency = min(CONCURRENT_VALIDATIONS, executor_workers)
    mem_rows = []
    for p in largest[:5]:
        mem_rows.append(
            {
                "archive": p.archive,
                "entry": p.entry,
                "format": p.fmt,
                "w": p.width,
                "h": p.height,
                "bands": p.bands,
                "theoretical_mib": round(p.width * p.height * p.bands / 2**20, 2),
                "peak_rss_delta_mib": peak_rss_mib(p.cbz, p.entry),
            }
        )
    top = largest[0]
    worst_mib = top.width * top.height * top.bands * concurrency / 2**20

    # --- truncation matrix --------------------------------------------
    matrix: list[dict[str, Any]] = []
    for name, data in generated_fixtures().items():
        matrix.extend(matrix_rows(name, magic_format(data), data))
    for fmt, (_, data, ident) in sorted(smallest.items()):
        matrix.extend(matrix_rows(f"real smallest {fmt} ({ident})", fmt, data))

    # --- decision rule (verbatim from the plan) --------------------------
    reasons: list[str] = []
    l_p95 = pct(added_l, 0.95)
    l_total = totals(largest)["added_L_over_V_ms"]
    l_budget = (
        l_p95 <= BUDGET_P95_MS
        and l_total <= BUDGET_TOTAL_MS
        and worst_mib <= BUDGET_MEM_MIB
    )
    only_l = [
        r
        for r in matrix
        if r["L_rejects"] and not r["V_rejects"] and r["S"] != "reject"
    ]
    always_decode = bool(only_l) and l_budget
    reasons.append(
        f"always_decode={always_decode}: {len(only_l)} matrix cut(s) rejected by full "
        f"decode but accepted by both verify() and the structural candidate (rule (a) "
        f"needs >=1); full decode adds p95 {l_p95:.2f} ms/page (budget "
        f"{BUDGET_P95_MS}), {l_total:.1f} ms over the {len(largest)} largest pages "
        f"(budget {BUDGET_TOTAL_MS}), worst-case concurrent decode "
        f"{worst_mib:.1f} MiB (budget {BUDGET_MEM_MIB}; largest page "
        f"{top.width}x{top.height}x{top.bands} x {concurrency} concurrent) -> "
        f"budget {'met' if l_budget else 'NOT met'}"
    )
    structural_formats: list[str] = []
    for fmt in FORMATS:
        rows = [r for r in matrix if r["format"] == fmt]
        missed = [r for r in rows if r["S"] != "reject"]
        corpus_rej = sum(1 for o in s_offenders if o["format"] == fmt)
        corpus_n = sum(1 for p in pages if p.fmt == fmt)
        ok = bool(rows) and not missed and corpus_rej == 0
        if ok:
            structural_formats.append(fmt)
        reasons.append(
            f"{fmt}: structural candidate rejects "
            f"{len(rows) - len(missed)}/{len(rows)} "
            f"matrix cuts and {corpus_rej}/{corpus_n} corpus pages -> "
            f"{'included' if ok else 'EXCLUDED'}"
        )
    n_jpeg = sum(1 for p in pages if p.fmt == "JPEG")
    jpeg_tol = bool(jpeg_trailing)
    reasons.append(
        f"jpeg_trailing_tolerance={jpeg_tol}: {len(jpeg_trailing)}/{n_jpeg} corpus "
        f"JPEGs have bytes after their last FFD9"
    )
    decision = {
        "always_decode": always_decode,
        "structural_formats": structural_formats,
        "jpeg_trailing_tolerance": jpeg_tol,
        "reasons": reasons,
    }

    report = {
        "plan": "261130-wvy",
        "issue": 386,
        "pillow": PIL.__version__,
        "cpu_count": cpu,
        "walk_seconds": round(walk_s, 1),
        "pages_total": len(pages),
        "archives_total": len(archives),
        "per_format": per_format,
        "added_over_verify_all_pages": {
            "L": dist(added_l),
            "S": dist(added_s),
        },
        "largest_pixel_pages": totals(largest),
        "largest_archive": {"name": big_archive_name, **totals(big_archive)},
        "memory": {
            "children": mem_rows,
            "executor_workers": executor_workers,
            "concurrent_validations_bound": concurrency,
            "worst_case_concurrent_decode_mib": round(worst_mib, 1),
        },
        "whole_page_failures": whole_fails,
        "matrix": matrix,
        "structural_corpus_rejections": s_offenders,
        "jpeg_trailing_after_eoi": jpeg_trailing,
        "decision": decision,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    print_bench(report)
    return 0


def print_bench(r: dict[str, Any]) -> None:
    print(
        f"pages={r['pages_total']} archives={r['archives_total']} "
        f"pillow={r['pillow']} cpu={r['cpu_count']} walk={r['walk_seconds']}s"
    )
    print("\nper-format timings (ms; median / p95 / max)")
    print(f"{'fmt':6} {'n':>5}  {'V':>24}  {'L':>24}  {'S':>24}")
    for fmt, d in r["per_format"].items():
        cells = [
            f"{d[k]['median']:.3f}/{d[k]['p95']:.3f}/{d[k]['max']:.3f}"
            for k in ("V", "L", "S")
        ]
        line = "  ".join(f"{c:>24}" for c in cells)
        print(f"{fmt:6} {d['pages']:>5}  {line}")
    a = r["added_over_verify_all_pages"]
    print(
        f"\nadded over V, all pages: L p95={a['L']['p95']:.3f} max={a['L']['max']:.3f}"
        f" | S p95={a['S']['p95']:.4f} max={a['S']['max']:.4f}"
    )
    for key in ("largest_pixel_pages", "largest_archive"):
        t = r[key]
        print(
            f"{key}: {t.get('name', '')} pages={t['pages']} V={t['V_ms']} "
            f"L={t['L_ms']} S={t['S_ms']} +L={t['added_L_over_V_ms']} "
            f"+S={t['added_S_over_V_ms']} (ms)"
        )
    m = r["memory"]
    print("\npeak RSS of full decode (child process)")
    for c in m["children"]:
        print(
            f"  {c['format']:5} {c['w']}x{c['h']}x{c['bands']} theoretical="
            f"{c['theoretical_mib']} MiB peak_delta={c['peak_rss_delta_mib']} MiB"
        )
    print(
        f"  worst-case concurrent decode = {m['worst_case_concurrent_decode_mib']} MiB"
        f" ({m['concurrent_validations_bound']} concurrent; executor "
        f"{m['executor_workers']})"
    )
    print("\ntruncation matrix (V / L / S reject?)")
    for row in r["matrix"]:
        v = "R" if row["V_rejects"] else "a"
        if row["V_exception"]:
            v += f"({row['V_exception']})"
        lo = "R" if row["L_rejects"] else "a"
        s = {"reject": "R", "accept": "a", "undetermined": "?"}[row["S"]]
        print(f"  {row['fixture'][:48]:48} {row['cut']:7} V={v:24} L={lo} S={s}")
    print(
        f"\nwhole-page failures: V={len(r['whole_page_failures']['V'])} "
        f"L={len(r['whole_page_failures']['L'])}; structural corpus rejections="
        f"{len(r['structural_corpus_rejections'])}; JPEG trailing-after-EOI="
        f"{len(r['jpeg_trailing_after_eoi'])}"
    )
    for o in r["structural_corpus_rejections"]:
        print(f"  REJECT {o['format']} {o['archive']}:{o['entry']} {o['size']}B")
        print(f"         tail32={o['tail32']}")
    print("\ndecision:")
    d = r["decision"]
    print(
        f"  always_decode={d['always_decode']} "
        f"structural_formats={d['structural_formats']} "
        f"jpeg_trailing_tolerance={d['jpeg_trailing_tolerance']}"
    )
    for reason in d["reasons"]:
        print(f"  - {reason}")


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------
def cmd_check(args: argparse.Namespace) -> int:
    # The SHIPPED guard, not the bench candidates above.
    from manga_gateway.jobs.package import describe_non_image, is_valid_image

    per_format: dict[str, int] = {}
    per_archive: dict[str, int] = {}
    rejections: list[dict[str, Any]] = []
    rows: list[tuple[int, float, float]] = []  # (pixels, verify_ms, shipped_ms)
    trailer = random.Random(3861).randbytes(args.trailer) if args.trailer else b""
    added_by_format: dict[str, list[float]] = {}
    for page, original in iter_pages(args.roots):
        # --trailer N: append N bytes after each complete page (stress test for the
        # "never reject a real page" rule; forces the JPEG/AVIF decode fallback).
        data = original + trailer
        per_format[page.fmt] = per_format.get(page.fmt, 0) + 1
        key = f"{Path(page.root).name}/{page.archive}"
        per_archive[key] = per_archive.get(key, 0) + 1
        if not is_valid_image(data):
            rejections.append(
                {
                    "archive": key,
                    "entry": page.entry,
                    "format": page.fmt,
                    "describe": describe_non_image(data),
                    "tail32": data[-32:].hex(),
                }
            )
        v = time_min(partial(check_v, data))
        s = time_min(partial(is_valid_image, data))
        rows.append((page.pixels, v, s))
        added_by_format.setdefault(page.fmt, []).append(s - v)

    total = sum(per_format.values())
    print(f"pages={total} archives={len(per_archive)}")
    print("per format: " + ", ".join(f"{k}={v}" for k, v in sorted(per_format.items())))
    print("per archive:")
    for k, v in sorted(per_archive.items()):
        print(f"  {v:4}  {k}")
    added = [s - v for _, v, s in rows]
    largest = sorted(rows, key=lambda r: r[0], reverse=True)[:LARGEST_N]
    added_total = sum(s - v for _, v, s in largest)
    p95 = pct(added, 0.95)
    print(
        f"added over verify-only: p95={p95:.4f} ms/page median="
        f"{statistics.median(added) if added else 0.0:.4f} ms; total over the "
        f"{len(largest)} largest-pixel pages={added_total:.2f} ms "
        f"(verify-only {sum(r[1] for r in largest):.2f} ms, shipped "
        f"{sum(r[2] for r in largest):.2f} ms)"
    )
    for fmt, values in sorted(added_by_format.items()):
        print(
            f"  {fmt:5} added p95={pct(values, 0.95):.4f} max={max(values):.4f} "
            f"total={sum(values):.1f} ms over {len(values)} pages"
        )
    print(f"rejections={len(rejections)} (trailer={args.trailer} bytes)")
    for rej in rejections:
        print(f"  REJECT {rej['format']} {rej['archive']}:{rej['entry']}")
        print(f"         {rej['describe']}")
        print(f"         tail32={rej['tail32']}")
    if total == 0:
        print("no pages found", file=sys.stderr)
        return 1
    if rejections:
        return 1
    # The BUDGET applies to pages as served; --trailer is a tolerance stress test
    # whose decode-fallback cost is reported, not gated.
    if not args.trailer and (p95 > BUDGET_P95_MS or added_total > BUDGET_TOTAL_MS):
        print(
            f"BUDGET OVERRUN: p95 {p95:.3f} > {BUDGET_P95_MS} or total "
            f"{added_total:.1f} > {BUDGET_TOTAL_MS}",
            file=sys.stderr,
        )
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bench", help="measure verify / decode / structural checks")
    b.add_argument("roots", nargs="+", help="corpus roots (searched for **/*.cbz)")
    b.add_argument("--out", required=True, help="path for the JSON report")
    b.set_defaults(func=cmd_bench)
    c = sub.add_parser("check", help="run the shipped is_valid_image over a corpus")
    c.add_argument("roots", nargs="+", help="corpus roots (searched for **/*.cbz)")
    c.add_argument(
        "--trailer",
        type=int,
        default=0,
        help="append N deterministic random bytes to every page (tolerance test)",
    )
    c.set_defaults(func=cmd_check)
    args = ap.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
