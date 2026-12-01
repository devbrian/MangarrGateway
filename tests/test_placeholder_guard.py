"""Placeholder fail-loud guard (debug ``mangadot-placeholder-pages``).

mangadot answered every page-image GET made under the android-solver persona UA with
ONE static anti-scraper WebP ("Read at https://mangadot.net", 900x1280, 13358 B) at
HTTP 200. It decodes cleanly, so ``is_valid_image`` accepted it and every job
"completed" with a CBZ of N copies of it. Two source-declared class attrs, checked by
the source-agnostic engine, now make that fail the job instead:

* ``placeholder_image_sha256`` — exact digest of a KNOWN placeholder (part 1);
* ``reject_uniform_pages`` — every page byte-identical on a >= 2-page chapter (part 2).

Both default OFF on ``Source``, so an undeclaring source is byte-for-byte unchanged.
Oracle: specified — the job must end ``failed`` with a diagnosable message and NO
archive published; legitimate (distinct) pages must still complete.

Reuses the ``test_job_engine`` harness (real on-disk JobStore + stub source in a fresh
registry) and drives the full ``JobEngine.run`` path.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from manga_gateway.framework.base import Source
from manga_gateway.jobs.model import JobStatus
from manga_gateway.jobs.package import is_valid_image, pages_all_identical
from manga_gateway.jobs.store import open_store
from manga_gateway.sources.mangadot import MangadotSource

from .test_job_engine import _engine_for, _has_cbz_under, _make_job, _StubSource

if TYPE_CHECKING:
    from pathlib import Path

_FIXTURE = os.path.join(
    os.path.dirname(__file__),
    "fixtures",
    "mangadot",
    "placeholder_read_at_mangadot.webp",
)


def _placeholder() -> bytes:
    """The live-captured mangadot placeholder (2026-11-30, gateway UA + proxy)."""
    with open(_FIXTURE, "rb") as fh:
        return fh.read()


def _distinct_png(seed: int) -> bytes:
    """A valid PNG whose bytes differ per ``seed`` (a stand-in for a real page)."""
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (seed % 256, (seed * 7) % 256, 3)).save(buf, format="PNG")
    return buf.getvalue()


class _MangadotLikeSource(_StubSource):
    """Stub carrying mangadot's REAL declared guard attrs (not copies of the values)."""

    placeholder_image_sha256 = MangadotSource.placeholder_image_sha256
    reject_uniform_pages = MangadotSource.reject_uniform_pages


def _urls(n: int) -> list[str]:
    return [
        f"https://mangadot.net/chapters/manga_1/chapter_1/{i:03d}.webp"
        for i in range(1, n + 1)
    ]


# ─────────────────────────── the declared values ───────────────────────────


def test_fixture_is_a_valid_image_that_pillow_accepts() -> None:
    """The bug's precondition: the placeholder passes the only payload check we had."""
    data = _placeholder()
    assert is_valid_image(data)
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "WEBP"
        assert im.size == (900, 1280)


def test_mangadot_declares_the_live_placeholder_digest() -> None:
    digest = hashlib.sha256(_placeholder()).hexdigest()
    assert digest in MangadotSource.placeholder_image_sha256
    assert MangadotSource.reject_uniform_pages is True


def test_guard_defaults_off_on_the_base_source() -> None:
    """Every source that declares nothing keeps the historic behavior."""
    assert Source.placeholder_image_sha256 == frozenset()
    assert Source.reject_uniform_pages is False


def test_every_declared_placeholder_digest_is_lowercase_sha256_hex() -> None:
    """Pre-deploy review hardening: the engine compares ``sha256(..).hexdigest()``
    (64 lowercase hex chars) by plain set membership, so a declared digest pasted in
    UPPERCASE, truncated (e.g. the 12-char prefix the failure message shows), or as a
    bare ``str`` instead of a ``frozenset`` would SILENTLY never match — the guard
    would look armed and do nothing. Checked across EVERY registered built-in
    source."""
    from manga_gateway.framework.registry import SourceRegistry
    from manga_gateway.sources import register_builtin_sources

    registry = SourceRegistry()
    register_builtin_sources(registry)
    hex64 = re.compile(r"[0-9a-f]{64}")
    for key, cls in registry.items():
        declared = cls.placeholder_image_sha256
        assert isinstance(declared, frozenset), f"{key}: must be a frozenset"
        for digest in declared:
            assert isinstance(digest, str) and hex64.fullmatch(digest), (
                f"{key}: placeholder digest {digest!r} is not 64 lowercase hex chars"
            )
        assert isinstance(cls.reject_uniform_pages, bool), key


# ─────────────────────── part 1: known placeholder digest ───────────────────────


@pytest.mark.asyncio
async def test_known_placeholder_page_fails_the_job_and_publishes_nothing(
    tmp_path: Path,
) -> None:
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(3)
        # Only page 2 is the placeholder — the uniform check cannot be what fires.
        src = _MangadotLikeSource(
            manifest=urls,
            image_map={
                urls[0]: _distinct_png(1),
                urls[1]: _placeholder(),
                urls[2]: _distinct_png(3),
            },
        )
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job(source_key="stub")
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.FAILED
        assert job.message is not None
        assert "page 2 is the source's known placeholder image" in job.message
        assert "72cb8b3e7b3a" in job.message
        assert not _has_cbz_under(tmp_path / "out")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_single_page_placeholder_still_fails(tmp_path: Path) -> None:
    """Boundary (N=1): part 2 never judges one page, so part 1 must catch it."""
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(1)
        src = _MangadotLikeSource(manifest=urls, image_map={urls[0]: _placeholder()})
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.FAILED
        assert job.message is not None
        assert "known placeholder image" in job.message
        assert not _has_cbz_under(tmp_path / "out")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_known_placeholder_is_not_refetched(tmp_path: Path) -> None:
    """The substitute is deterministic for the request identity — fail fast, no
    ``image_fetch_validate_attempts`` re-fetch loop."""
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(1)
        src = _MangadotLikeSource(manifest=urls, image_map={urls[0]: _placeholder()})
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.FAILED
        assert src.image_fetch_count == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_undeclaring_source_is_unchanged_and_never_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source with no declared digests packages the same bytes exactly as before,
    and the engine never even hashes its pages (zero overhead, byte-for-byte)."""

    def _boom(_content: bytes) -> str:
        raise AssertionError("page_sha256 must not run for an undeclaring source")

    monkeypatch.setattr("manga_gateway.jobs.engine.page_sha256", _boom)
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(2)
        src = _StubSource(
            manifest=urls,
            image_map={urls[0]: _placeholder(), urls[1]: _distinct_png(2)},
        )
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED
    finally:
        await store.close()


# ─────────────────────── part 2: all pages byte-identical ───────────────────────


class _UniformOnlySource(_StubSource):
    """Opts into part 2 only — models a NEW placeholder whose digest is unknown."""

    reject_uniform_pages = True


@pytest.mark.asyncio
@pytest.mark.parametrize("n_pages", [2, 3, 12])
async def test_uniform_unknown_placeholder_fails(tmp_path: Path, n_pages: int) -> None:
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(n_pages)
        same = _distinct_png(99)  # valid image, digest NOT declared anywhere
        src = _UniformOnlySource(manifest=urls, image_map=dict.fromkeys(urls, same))
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.FAILED
        assert job.message is not None
        assert f"all {n_pages} pages are byte-identical" in job.message
        assert not _has_cbz_under(tmp_path / "out")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_uniform_check_never_judges_a_single_page(tmp_path: Path) -> None:
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(1)
        src = _UniformOnlySource(manifest=urls, image_map={urls[0]: _distinct_png(5)})
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("n_pages", [2, 3, 12])
async def test_legitimate_distinct_pages_complete_under_mangadot_guards(
    tmp_path: Path, n_pages: int
) -> None:
    """The guards must not reject real chapters: distinct pages under mangadot's
    real declared attrs complete and are all packaged."""
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(n_pages)
        src = _MangadotLikeSource(
            manifest=urls,
            image_map={u: _distinct_png(i) for i, u in enumerate(urls, start=1)},
        )
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED
        assert job.downloaded_pages == n_pages
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_repeated_page_among_distinct_pages_still_completes(
    tmp_path: Path,
) -> None:
    """A real chapter may legitimately repeat ONE page (e.g. a credits image at both
    ends); only ALL-identical is the placeholder shape."""
    store = await open_store(str(tmp_path / "jobs.db"))
    try:
        urls = _urls(3)
        credits = _distinct_png(7)
        src = _MangadotLikeSource(
            manifest=urls,
            image_map={urls[0]: credits, urls[1]: _distinct_png(8), urls[2]: credits},
        )
        engine = _engine_for(src, store, output_root=str(tmp_path / "out"))
        job = _make_job()
        await store.insert(job)

        await engine.run(job)

        assert job.status == JobStatus.COMPLETED
    finally:
        await store.close()


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ([], False),
        ([b"a"], False),  # a single page is never judged
        ([b"a", b"a"], True),  # N=2 boundary
        ([b"a", b"b"], False),
        ([b"a", b"a", b"b"], False),  # one differing page breaks uniformity
        ([b"a", b"b", b"a"], False),
        ([b"x" * 5, b"x" * 5, b"x" * 5], True),
    ],
)
def test_pages_all_identical(contents: list[bytes], expected: bool) -> None:
    pages = [(f"{i:03d}.webp", c) for i, c in enumerate(contents)]
    assert pages_all_identical(pages) is expected
