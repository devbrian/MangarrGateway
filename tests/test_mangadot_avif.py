"""Regression: mangadot AVIF pages (debug ``mangadot-placeholder-pages``, stage 2).

mangadot.net now serves some chapters' page images as AVIF — live ``1277654|user``
(ONE PIECE ACADEMY ch1, MANGA MILLION) lists 45 pages, every one
``/chapters/manga_43847/user_0_ch1_en_b241b03f81fdbde9/NNN.avif`` (1031x1620). The
same-origin SSRF pin ``_MANGADOT_IMG_PATH_RE`` allowed only webp/jpg/jpeg/png, so
``fetch_manifest`` raised "manifest image URL failed the SSRF allowlist: '…/001.avif'"
and every AVIF chapter failed before a single page was fetched (52 prod jobs in 30
days). Same class as atsumaru/mangaball (debug ``avif-image-ssrf-allowlist``).

Covers every link a mangadot AVIF page crosses:

* the allowlist accepts the live URL shape AND stays exactly as tight otherwise
  (host pinned to ``mangadot.net``, https only, ``/chapters/`` namespace, anchored
  extension, traversal rejected);
* ``fetch_manifest`` resolves the live manifest shape in page order;
* Pillow (the runtime the container ships) validates an AVIF page, and the packager
  names the entry ``.avif`` and stores the bytes unmodified (PKG-04);
* end to end through ``JobEngine`` under mangadot's REAL placeholder guards: the REAL
  ``MangadotSource.fetch_manifest`` feeds the engine, distinct AVIF pages complete,
  and the CBZ carries them byte-for-byte as ``.avif`` entries.
"""

from __future__ import annotations

import io
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image, features

from manga_gateway.jobs.model import JobStatus
from manga_gateway.jobs.package import _entry_name, _sniff_ext, is_valid_image
from manga_gateway.jobs.store import open_store
from manga_gateway.sources.mangadot import MangadotSource, _is_allowed_image_url

from .test_job_engine import _engine_for, _make_job, _StubSource

if TYPE_CHECKING:
    from pathlib import Path

    from manga_gateway.framework.context import SourceContext

_BASE = "https://mangadot.net"
# The live 1277654|user folder (2026-11-30 manifest) — a user-upload chapter.
_LIVE_DIR = "/chapters/manga_43847/user_0_ch1_en_b241b03f81fdbde9"
_LIVE_AVIF_URL = f"{_BASE}{_LIVE_DIR}/001.avif"


def _avif(seed: int, size: tuple[int, int] = (12, 18)) -> bytes:
    """A real AVIF (libavif via Pillow) whose bytes differ per ``seed``."""
    img = Image.new("RGB", size, (seed % 256, (seed * 37) % 256, (seed * 91) % 256))
    # A per-seed stripe so neighbouring seeds never collapse to identical bytes.
    for y in range(size[1]):
        img.putpixel((seed % size[0], y), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="AVIF")
    return buf.getvalue()


def _live_manifest_body(n_pages: int) -> dict[str, Any]:
    """The live ``/api/uploads/1277654/images`` shape, trimmed to ``n_pages``."""
    return {
        "chapter": {"id": 1277654, "page_count": n_pages, "type": "chapter"},
        "manga": {"id": 43847, "title": "ONE PIECE ACADEMY"},
        "images": [
            {
                "url": f"{_LIVE_DIR}/{i:03d}.avif",
                "w": 1031,
                "h": 1620,
                "filename": f"{i:03d}.avif",
            }
            for i in range(1, n_pages + 1)
        ],
        "type": "chapter",
        "source": "user",
    }


class _FakeManifestCtx:
    """``SourceContext`` stand-in for the manifest GET (returns a canned body)."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body
        self.calls: list[str] = []

    async def get_json(self, url: str, **params: Any) -> dict[str, Any]:
        self.calls.append(url)
        return self._body


# ───────────────────────────── SSRF allowlist ──────────────────────────────


def test_allowlist_accepts_the_live_avif_page_url() -> None:
    assert _is_allowed_image_url(_LIVE_AVIF_URL)
    assert _is_allowed_image_url(f"{_BASE}{_LIVE_DIR}/045.avif")
    # Scraped-chapter folder shape and an upper-case extension (pin is IGNORECASE,
    # like every other extension in it).
    assert _is_allowed_image_url(f"{_BASE}/chapters/manga_5296/chapter_26/001.avif")
    assert _is_allowed_image_url(f"{_BASE}{_LIVE_DIR}/002.AVIF")


@pytest.mark.parametrize(
    "url",
    [
        # Off-host / look-alike hosts / any subdomain (host is pinned EXACTLY).
        f"https://evil.com{_LIVE_DIR}/001.avif",
        f"https://mangadot.net.evil.com{_LIVE_DIR}/001.avif",
        f"https://notmangadot.net{_LIVE_DIR}/001.avif",
        f"https://cdn.mangadot.net{_LIVE_DIR}/001.avif",
        # Plain http.
        f"http://mangadot.net{_LIVE_DIR}/001.avif",
        # Traversal out of /chapters/.
        f"{_BASE}/chapters/../../etc/passwd.avif",
        f"{_BASE}/chapters/../uploads/cover_47815a1c99fdb672.avif",
        # Off the /chapters/ namespace (covers live under /uploads/, API under /api/).
        f"{_BASE}/uploads/cover_47815a1c99fdb672.avif",
        f"{_BASE}/covers/1.avif",
        f"{_BASE}/api/uploads/1277654/images.avif",
        # The extension stays anchored: only exactly ``.avif`` was added.
        f"{_BASE}{_LIVE_DIR}/001.avifs",
        f"{_BASE}{_LIVE_DIR}/001.avif.js",
        f"{_BASE}{_LIVE_DIR}/001avif",
        f"{_BASE}{_LIVE_DIR}/001.svg",
    ],
)
def test_allowlist_stays_tight_around_avif(url: str) -> None:
    assert not _is_allowed_image_url(url)


# ───────────────────────────── fetch_manifest ──────────────────────────────


@pytest.mark.asyncio
async def test_fetch_manifest_resolves_the_live_avif_manifest() -> None:
    ctx = _FakeManifestCtx(_live_manifest_body(45))
    urls = await MangadotSource().fetch_manifest("1277654|user", ctx)  # type: ignore[arg-type]

    assert urls == [f"{_BASE}{_LIVE_DIR}/{i:03d}.avif" for i in range(1, 46)]
    assert ctx.calls == [f"{_BASE}/api/uploads/1277654/images"]


# ───────────────────────── Pillow + packaging links ─────────────────────────


def test_pillow_build_decodes_avif() -> None:
    """The pinned Pillow must carry libavif — without it every AVIF page would fail
    ``is_valid_image`` ("page N invalid") even with the allowlist fixed."""
    assert features.check("avif")
    content = _avif(1)
    with Image.open(io.BytesIO(content)) as img:
        img.load()
        assert img.format == "AVIF"
        assert img.size == (12, 18)


def test_avif_page_validates_and_is_packaged_as_avif() -> None:
    content = _avif(2)
    assert is_valid_image(content)
    assert _sniff_ext(content) == ".avif"
    assert _entry_name(1, "001.avif", 2, content) == "01.avif"
    # Bytes, not the URL, pick the extension (261101-plw): an AVIF behind a
    # mislabelled URL is still named .avif.
    assert _entry_name(1, "001.webp", 2, content) == "01.avif"


# ─────────────────────── end to end through JobEngine ───────────────────────


class _LiveShapeMangadotSource(_StubSource):
    """Real ``MangadotSource.fetch_manifest`` on the live body + mangadot's REAL
    declared placeholder guards; page bytes come from ``image_map``."""

    placeholder_image_sha256 = MangadotSource.placeholder_image_sha256
    reject_uniform_pages = MangadotSource.reject_uniform_pages

    def __init__(self, body: dict[str, Any], image_map: dict[str, bytes]) -> None:
        super().__init__(manifest=None, image_map=image_map)
        self._body = body

    async def fetch_manifest(self, chapter_id: str, ctx: SourceContext) -> list[str]:
        return await MangadotSource().fetch_manifest(
            "1277654|user",
            _FakeManifestCtx(self._body),  # type: ignore[arg-type]
        )


def _cbz_entries(path: str) -> list[tuple[str, bytes]]:
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


@pytest.mark.asyncio
async def test_avif_chapter_completes_end_to_end_under_mangadot_guards(
    tmp_path: Path,
) -> None:
    n_pages = 5
    pages = {
        f"{_BASE}{_LIVE_DIR}/{i:03d}.avif": _avif(i * 11) for i in range(1, n_pages + 1)
    }
    assert len(set(pages.values())) == n_pages  # genuinely distinct pages
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        src = _LiveShapeMangadotSource(_live_manifest_body(n_pages), pages)
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED, job.message
        assert job.total_pages == n_pages
        assert job.downloaded_pages == n_pages
        assert job.output_path is not None
        entries = _cbz_entries(job.output_path)
    finally:
        await store.close()

    assert [name for name, _ in entries] == [f"{i:02d}.avif" for i in range(1, 6)]
    # Shipped exactly as served — never recompressed (PKG-04), in page order.
    assert [content for _, content in entries] == list(pages.values())
