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
from PIL import Image

from manga_gateway.jobs.model import JobStatus
from manga_gateway.jobs.package import describe_non_image, is_valid_image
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


_FIXTURES: dict[str, bytes] = {
    "jpeg-baseline": _encode(_noise(), format="JPEG", quality=85),
    "jpeg-progressive": _encode(_noise(), format="JPEG", quality=85, progressive=True),
    "jpeg-exif": _jpeg_exif(),
}

_JPEG_FIXTURES = ["jpeg-baseline", "jpeg-progressive", "jpeg-exif"]


def _cuts(n: int) -> list[int]:
    """Every length in the last 64 bytes plus nine evenly spaced coarse cuts."""
    fine = range(max(1, n - 64), n)
    coarse = (n * k // 10 for k in range(1, 10))
    return sorted({*fine, *coarse})


# ─────────────────────────── package level ───────────────────────────


@pytest.mark.parametrize("name", _JPEG_FIXTURES)
def test_whole_image_passes(name: str) -> None:
    assert is_valid_image(_FIXTURES[name]) is True


@pytest.mark.parametrize("name", _JPEG_FIXTURES)
def test_every_cut_is_rejected_without_raising(name: str) -> None:
    data = _FIXTURES[name]
    accepted = [n for n in _cuts(len(data)) if is_valid_image(data[:n])]
    assert accepted == [], f"{name}: truncated lengths accepted {accepted}"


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


_ENGINE_FORMATS = ["jpeg-baseline"]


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
