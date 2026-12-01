"""261130-wvy / #386: a truncated page fails ``is_valid_image`` and is never packaged.

Before #386, ``is_valid_image`` ran only Pillow ``verify()``, which parses headers
and structure but never touches pixel data: a JPEG cut short by a dropped
connection or a partial CDN object passed, was packaged, and the reader showed a
page that went grey from some point down. A PNG cut mid-chunk made ``verify()``
raise ``SyntaxError``, which escaped the narrowed except clause and failed the
whole job as "job failed: SyntaxError" instead of going through the per-page
re-fetch.

Oracle: for every fixture, the whole image passes and EVERY cut in the sweep
(each length in the last 64 bytes plus nine evenly spaced coarse cuts) returns
``False`` without raising. Through ``JobEngine.run`` a page that arrives truncated
and is whole on a re-fetch completes with the whole bytes packaged byte-for-byte
(PKG-04); a page that stays truncated is fetched exactly
``image_fetch_validate_attempts`` times and fails the job with a diagnosable
``page 1 invalid ... truncated=`` message, publishing no CBZ (D-29).

Every fixture is generated in-test from deterministic noise
(``random.Random(386)``); there are no binary fixture files.
"""

from __future__ import annotations

import io
import random
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from PIL import AvifImagePlugin, Image, ImageFile

from manga_gateway.jobs.model import JobStatus
from manga_gateway.jobs.package import (
    _structure_verdict,
    describe_non_image,
    is_valid_image,
)
from manga_gateway.jobs.store import open_store

from .test_job_engine import _engine_for, _has_cbz_under, _make_job, _StubSource

if TYPE_CHECKING:
    from pathlib import Path

    from manga_gateway.framework.context import SourceContext

_W, _H = 48, 160


def _noise(seed_offset: int = 0) -> Image.Image:
    rng = random.Random(386 + seed_offset)
    return Image.frombytes("RGB", (_W, _H), rng.randbytes(_W * _H * 3))


def _encode(im: Image.Image, **kw: Any) -> bytes:
    buf = io.BytesIO()
    im.save(buf, **kw)
    return buf.getvalue()


def _jpeg_exif() -> bytes:
    exif = Image.Exif()
    exif[0x010F] = "261130-wvy"  # Make
    exif[0x0110] = "issue-386"  # Model
    return _encode(_noise(), format="JPEG", quality=85, exif=exif.tobytes())


def _gif_animated() -> bytes:
    """Two frames, loop=0 and a comment, so extension blocks are present."""
    return _encode(
        _noise().convert("P"),
        format="GIF",
        save_all=True,
        append_images=[_noise(1).convert("P")],
        loop=0,
        duration=100,
        comment=b"261130-wvy",
    )


def _jpeg_with_thumbnail() -> tuple[bytes, int]:
    """A JPEG whose APP1 segment embeds a complete thumbnail JPEG (its own FFD9).

    Returns ``(jpeg, end)`` where ``end`` is the offset just past the thumbnail's
    EOI, so a cut there (or a few bytes after it) leaves an FFD9 at or near the end
    of truncated data.
    """
    thumb = _encode(_noise(2).resize((12, 40)), format="JPEG", quality=70)
    exif = Image.Exif()
    exif[0x010F] = "261130-wvy"
    payload = b"Exif\x00\x00" + exif.tobytes() + thumb
    segment = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    base = _encode(_noise(), format="JPEG", quality=85)
    jpeg = base[:2] + segment + base[2:]
    return jpeg, 2 + len(segment)


_JPEG_THUMB, _JPEG_THUMB_EOI_END = _jpeg_with_thumbnail()

_FIXTURES: dict[str, bytes] = {
    "jpeg-baseline": _encode(_noise(), format="JPEG", quality=85),
    "jpeg-progressive": _encode(_noise(), format="JPEG", quality=85, progressive=True),
    "jpeg-exif": _jpeg_exif(),
    "jpeg-thumbnail": _JPEG_THUMB,
    "png": _encode(_noise(), format="PNG"),
    "gif-static": _encode(_noise().convert("P"), format="GIF"),
    "gif-animated": _gif_animated(),
    "webp-lossy": _encode(_noise(), format="WEBP", quality=80),
    "webp-lossless": _encode(_noise(), format="WEBP", lossless=True),
    "avif": _encode(_noise(), format="AVIF", quality=60),
}

_ALL_FIXTURES = list(_FIXTURES)


def _cuts(n: int) -> list[int]:
    """Every length in the last 64 bytes plus nine evenly spaced coarse cuts."""
    fine = range(max(1, n - 64), n)
    coarse = (n * k // 10 for k in range(1, 10))
    return sorted({*fine, *coarse})


# ─────────────────────────── package level ───────────────────────────


@pytest.mark.parametrize("name", _ALL_FIXTURES)
def test_whole_image_passes(name: str) -> None:
    assert is_valid_image(_FIXTURES[name]) is True


@pytest.mark.parametrize("name", _ALL_FIXTURES)
def test_every_cut_is_rejected_without_raising(name: str) -> None:
    data = _FIXTURES[name]
    accepted = [n for n in _cuts(len(data)) if is_valid_image(data[:n])]
    assert accepted == [], f"{name}: truncated lengths accepted {accepted}"


@pytest.mark.parametrize("name", _ALL_FIXTURES)
def test_every_cut_is_rejected_even_if_truncated_images_flag_is_on(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The validator must not depend on the process-global Pillow flag
    ``ImageFile.LOAD_TRUNCATED_IMAGES``: another module could flip it, and then
    Pillow pads missing data instead of raising (261130-wvy follow-up)."""
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
    data = _FIXTURES[name]
    assert is_valid_image(data) is True
    accepted = [n for n in _cuts(len(data)) if is_valid_image(data[:n])]
    assert accepted == [], f"{name}: truncated lengths accepted {accepted}"
    for trailer_name, trailer in _TRAILERS.items():
        assert is_valid_image(data + trailer) is True, trailer_name


def test_truncated_images_flag_is_off_after_importing_the_app() -> None:
    """Nothing the gateway imports turns Pillow's truncated-image tolerance on."""
    from manga_gateway.app import create_app
    from manga_gateway.framework.registry import SourceRegistry
    from manga_gateway.sources import register_builtin_sources

    register_builtin_sources(SourceRegistry())
    assert callable(create_app)
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


# Bytes after a complete image (padding, appended metadata, encoder/CDN quirks):
# Pillow accepts every one of these for every format, so the validator must too.
_TRAILERS: dict[str, bytes] = {
    "zeros16": b"\x00" * 16,
    "ff16": b"\xff" * 16,
    "random64": random.Random(3861).randbytes(64),
    "text": b"\nappended-metadata=1\n",
    "appended-jpeg": _encode(_noise(3).resize((8, 8)), format="JPEG"),
    "one-byte": b"\x0a",
}


@pytest.mark.parametrize("trailer", list(_TRAILERS))
@pytest.mark.parametrize("name", _ALL_FIXTURES)
def test_trailing_bytes_after_a_complete_image_pass(name: str, trailer: str) -> None:
    """Never reject a real page: bytes after the end marker are not truncation."""
    assert is_valid_image(_FIXTURES[name] + _TRAILERS[trailer]) is True


def test_jpeg_cut_leaving_a_thumbnail_ffd9_at_or_near_the_end_is_rejected() -> None:
    end = _JPEG_THUMB_EOI_END
    assert _JPEG_THUMB[end - 2 : end] == b"\xff\xd9"
    for k in range(17):
        assert is_valid_image(_JPEG_THUMB[: end + k]) is False, k


def test_png_cut_at_every_chunk_boundary_before_iend_is_rejected() -> None:
    png = _FIXTURES["png"]
    off, boundaries = 8, []
    while png[off + 4 : off + 8] != b"IEND":
        off += 12 + int.from_bytes(png[off : off + 4], "big")
        boundaries.append(off)
    assert boundaries
    for cut in boundaries:
        assert is_valid_image(png[:cut]) is False, cut
        assert is_valid_image(png[:cut] + b"\x00" * 3) is False, cut


def test_avif_cut_at_and_just_after_every_top_level_box_boundary_is_rejected() -> None:
    avif = _FIXTURES["avif"]
    off, boundaries = 0, []
    while off < len(avif):
        off += int.from_bytes(avif[off : off + 4], "big")
        boundaries.append(off)
    for boundary in boundaries[:-1]:
        for k in range(9):
            assert is_valid_image(avif[: boundary + k]) is False, (boundary, k)


def test_avif_decoder_runtime_error_rejects_the_page_instead_of_escaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillow's AVIF plugin raises ``RuntimeError`` when libavif fails a frame.

    PR #389 review (#386): seen on real AVIF pages cut short and followed by junk
    bytes. It must make the page invalid (so the engine re-fetches it), whether it
    comes from ``Image.open`` or from the decode arbiter's ``load()``.
    """
    avif = _FIXTURES["avif"]
    # Non-box trailing bytes send a complete AVIF to the decode arbiter (the box
    # walk cannot decide). Not zeros: a zero size reads as a box running to EOF.
    padded = avif + b"\xff" * 32
    assert is_valid_image(padded) is True

    def _boom(self: Image.Image, *a: Any, **kw: Any) -> Any:
        raise RuntimeError("Failed to decode frame 0: Decoding of color planes failed")

    with monkeypatch.context() as m:
        # The AVIF plugin overrides ``load``, so patch its own class.
        m.setattr(AvifImagePlugin.AvifImageFile, "load", _boom)
        assert is_valid_image(padded) is False

    def _open_boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("Failed to decode frame 0: Truncated data")

    with monkeypatch.context() as m:
        m.setattr(Image, "open", _open_boom)
        assert is_valid_image(avif) is False


def test_png_mid_chunk_cut_syntax_error_is_caught() -> None:
    """Pillow ``verify()`` raises SyntaxError on this cut; it must not escape (#386)."""
    png = _encode(_noise(), format="PNG")
    assert is_valid_image(png) is True
    assert is_valid_image(png[:-16]) is False


def test_bmp_has_no_cheap_check_so_full_decode_arbitrates() -> None:
    bmp = _encode(_noise(), format="BMP")
    assert is_valid_image(bmp) is True
    for cut in (len(bmp) - 1, len(bmp) - 16, len(bmp) // 2):
        assert is_valid_image(bmp[:cut]) is False, cut


def test_describe_names_the_jpeg_truncation() -> None:
    desc = describe_non_image(_FIXTURES["jpeg-baseline"][:-1])
    assert "truncated=" in desc
    assert "FFD9" in desc
    # head stays the last field so the #238 quote-escaping contract holds
    assert desc.index("truncated=") < desc.index('head="')


@pytest.mark.parametrize(
    "name", ["png", "gif-static", "gif-animated", "webp-lossy", "avif"]
)
def test_describe_names_the_truncation_for_every_format(name: str) -> None:
    for cut in (1, 2, 16):
        desc = describe_non_image(_FIXTURES[name][:-cut])
        assert "truncated=" in desc, (name, cut, desc)


@pytest.mark.parametrize(
    "body",
    [
        b"<!DOCTYPE html><html><body>520</body></html>",
        b'{"error": "nope"}',
        b"Just a moment...",
        b"\x1f\x8b\x08\x00garbage",
        b"",
    ],
)
def test_describe_non_image_bodies_carry_no_truncated_field(body: bytes) -> None:
    assert "truncated=" not in describe_non_image(body)


def test_avif_box_walk_size_zero_and_largesize() -> None:
    """Size 0 = last box runs to EOF; size 1 = u64 largesize (ISO-BMFF)."""
    ftyp = (16).to_bytes(4, "big") + b"ftypavif" + b"\x00" * 4
    to_eof = ftyp + (0).to_bytes(4, "big") + b"mdat" + b"x" * 40
    assert _structure_verdict(to_eof, "AVIF") == (True, None)
    large = ftyp + (1).to_bytes(4, "big") + b"mdat" + (16 + 40).to_bytes(8, "big")
    assert _structure_verdict(large + b"x" * 40, "AVIF") == (True, None)
    # A box walk that misses EOF is undetermined (decode arbiter), not rejected:
    # it cannot tell a truncated box from trailing bytes (261130-wvy follow-up).
    verdict, reason = _structure_verdict(large + b"x" * 39, "AVIF")
    assert verdict is None
    assert reason is not None and "declares 56 bytes" in reason


def test_webp_bytes_beyond_riff_size_are_not_truncation() -> None:
    webp = _FIXTURES["webp-lossy"]
    assert _structure_verdict(webp + b"\x00\x00", "WEBP") == (True, None)


@pytest.mark.parametrize(
    ("fmt", "magic"),
    [
        ("JPEG", b"\xff\xd8\xff"),
        ("PNG", b"\x89PNG\r\n\x1a\n"),
        ("GIF", b"GIF89a"),
        ("WEBP", b"RIFF\xff\xff\xff\xffWEBP"),
        ("AVIF", b"\x00\x00\x00\x01ftypavif"),
    ],
)
def test_hostile_bytes_never_raise(fmt: str, magic: bytes) -> None:
    """T-wvy-02: bounds-checked walks never raise or hang on hostile sizes."""
    rng = random.Random(386)
    for _ in range(300):
        body = magic + rng.randbytes(rng.randrange(0, 64))
        verdict, _reason = _structure_verdict(body, fmt)
        assert verdict in (True, False, None)
        assert is_valid_image(body) in (True, False)


# ─────────────────────────── engine level ───────────────────────────


class _SequenceImageSource(_StubSource):
    """``fetch_image`` returns successive items of a per-URL list, repeating the
    last item, and counts calls per URL."""

    def __init__(self, sequences: dict[str, list[bytes]]) -> None:
        super().__init__(manifest=list(sequences))
        self._sequences = sequences
        self.calls: dict[str, int] = {}

    async def fetch_image(self, url: str, ctx: SourceContext) -> bytes:
        n = self.calls.get(url, 0)
        self.calls[url] = n + 1
        seq = self._sequences[url]
        return seq[min(n, len(seq) - 1)]


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the engine's inter-attempt ``asyncio.sleep`` instant."""

    async def _instant(_delay: float) -> None:
        return None

    monkeypatch.setattr("manga_gateway.jobs.engine.asyncio.sleep", _instant)


def _cbz_entries(path: str) -> list[bytes]:
    """Sync CBZ reader (zipfile stays out of async scope, ASYNC rules)."""
    with zipfile.ZipFile(path) as zf:
        return [zf.read(name) for name in zf.namelist()]


_ENGINE_FORMATS = ["jpeg-baseline", "png", "gif-static", "webp-lossy", "avif"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ENGINE_FORMATS)
async def test_truncated_then_whole_completes_with_whole_bytes(
    tmp_path: Path, name: str
) -> None:
    whole = _FIXTURES[name]
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        url = "http://node/data/h/p1.img"
        src = _SequenceImageSource({url: [whole[:-1], whole]})
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED, job.message
        assert src.calls[url] == 2
        assert job.output_path is not None
        assert _cbz_entries(job.output_path) == [whole]  # PKG-04 byte-for-byte
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ENGINE_FORMATS)
async def test_stays_truncated_fails_job_after_attempts(
    tmp_path: Path, name: str
) -> None:
    whole = _FIXTURES[name]
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        url = "http://node/data/h/p1.img"
        src = _SequenceImageSource({url: [whole[:-1]]})
        out = tmp_path / "out"
        engine = _engine_for(src, store, output_root=str(out))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.FAILED
        assert src.calls[url] == engine._settings.image_fetch_validate_attempts
        assert job.message is not None
        assert "page 1 invalid" in job.message
        assert "truncated=" in job.message
        assert _has_cbz_under(out) is False
    finally:
        await store.close()
