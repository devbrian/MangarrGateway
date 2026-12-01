"""CBZ packaging primitives (PKG-03/04, D-24/D-25/D-26).

The blocking, source-agnostic units the Plan 03 job engine composes: image
validation, output-path computation, and archive writing. Every function here is
**synchronous and BLOCKING by design** (Pillow decode, ``zipfile`` writes,
``os.replace``); the engine calls them via ``asyncio.to_thread`` so the event loop
never stalls (Pitfall 2). Do NOT add ``async``/event-loop calls here.

Guarantees:

* ``is_valid_image`` runs Pillow ``verify()`` plus a per-format structural
  truncation check (JPEG EOI, PNG chunk walk to IEND, GIF block walk, WebP RIFF
  size, AVIF ISO-BMFF box walk) that tolerates bytes after a complete image, with
  a full decode only when no cheap check decides (261130-wvy, #386). It NEVER
  recompresses (PKG-04 originals) and rejects HTML-error-page / cut-short bodies
  (Pitfall 6, T-03-03).
* ``write_cbz`` builds a ``ZIP_STORED`` archive (images are already compressed, so
  deflate is wasted CPU) in a staging temp, then ``os.replace`` publishes it
  atomically only on success (D-26); a failure mid-write removes the staging temp
  and leaves no partial CBZ (D-29). It writes page images ONLY: no metadata XML
  file is ever emitted (PKG-04). Mangarr adds metadata after hand-off. The staging
  temp is named with the OWNING ``job_id`` (``staging_temp_glob`` /
  ``_staging_prefix``) so a concurrent job's ``DELETE ?deleteData=true`` cleanup
  can target ONLY its own temp and never delete a sibling job's in-flight staging
  temp in the same directory (bug output-path-group-slash-filenotfound, Bug B).
* ``compute_output_path`` lays out ``{output_root}/manga-{slug}/{title}{suffix}``
  with the source-scraped title AND the folder slug run through ``util/sanitize.py``
  so neither can traverse out of the output root (SEC-02/D-24/D-25, T-03-04). The
  folder slug is a three-tier decision (issue #16): (1) ``manga-{mangaId}`` when a
  POSITIVE ``manga_id`` is present (UNCHANGED); (2) else ``manga-{sanitized
  manga_title}`` when a resolved series title is available — per-series foldering
  for mangaId-less grabs; (3) else the flat ``manga-unknown/`` fallback (D-24). A
  falsy / non-positive ``manga_id`` (``None`` OR ``<= 0``) is treated as "no id"
  so a ``manga_id=0`` placeholder never produces a ``manga-0`` bucket and never
  skips the issue-#9 collision hash (bug output-path-group-slash-filenotfound).
  On every id-less path a ``fallback_discriminator`` (typically the source-stable
  chapter id) is folded into the filename as a short hash so two different series
  with the same chapter title cannot collide (issue #9) — this still applies in
  the per-series folder case.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import struct
import tarfile
import tempfile
import zipfile
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from ..util.sanitize import sanitize_filename

# Default page extension when an at-home filename carries none.
_DEFAULT_EXT = ".jpg"
# Suffix per advertised output format (folder has no archive suffix).
_FORMAT_SUFFIX = {"cbz": ".cbz", "cbt": ".cbt"}


def _staging_prefix(job_id: str) -> str:
    """``mkstemp``/``mkdtemp`` prefix encoding the OWNING job (Bug B).

    The staging temp lives in the SAME directory as concurrent jobs' temps, so the
    prefix carries the ``job_id`` to make it per-job identifiable. ``mkstemp`` then
    appends its own random component, so the full name is
    ``j-{job_id}-{random}{.cbz.tmp}`` — unique per call AND attributable to one
    job. ``staging_temp_glob`` reconstructs the per-job glob from this prefix so
    cleanup never touches a sibling job's temp.
    """
    return f"j-{job_id}-"


# Staging-temp suffix per advertised output format (mirrors app.py _STAGING_GLOBS).
_STAGING_SUFFIX = {"cbz": ".cbz.tmp", "cbt": ".cbt.tmp", "folder": ".folder.tmp"}


def staging_temp_glob(job_id: str, *, output_format: str) -> str:
    """Glob matching ONLY ``job_id``'s staging temp(s) in the output directory.

    Cleanup (``JobManager._unlink_job_files``) uses this to delete a removed job's
    own leftover staging temp WITHOUT a blanket ``*.cbz.tmp`` sibling sweep that
    would race-delete a concurrent job's in-flight temp (bug
    output-path-group-slash-filenotfound, Bug B). The pattern pins the per-job
    ``_staging_prefix`` and the format suffix, so it can match only this job's temp.
    Unknown formats fall back to the ``.cbz.tmp`` default (mirrors the writer map).
    """
    suffix = _STAGING_SUFFIX.get(output_format, ".cbz.tmp")
    return f"{_staging_prefix(job_id)}*{suffix}"


# Pillow's failure modes for a bad page. ``SyntaxError`` is in the set because
# Pillow raises it for a broken PNG chunk (and some AVIF truncations); before
# 261130-wvy it escaped ``is_valid_image``, ``asyncio.to_thread`` and the engine's
# per-page re-fetch, and failed the whole job as "job failed: SyntaxError" (#386).
# ``DecompressionBombError`` (a plain ``Exception``) escaped the same way for a
# garbled header declaring > 2x MAX_IMAGE_PIXELS; the bomb guard itself is left
# untouched — the page is simply rejected as invalid. ``IndexError`` /
# ``struct.error`` are what Pillow's own parsers raise on a short PNG/GIF chunk
# read (its decode loop catches exactly these as "truncated png/gif"); they
# surface from open/verify when ``ImageFile.LOAD_TRUNCATED_IMAGES`` is on.
# ``RuntimeError`` is what Pillow's AVIF plugin raises when libavif fails a frame
# ("Failed to decode frame 0: Decoding of color planes failed") — reproduced on real
# AVIF pages cut short and followed by junk bytes, where the box walk defers to the
# decode arbiter; uncaught it failed the whole job instead of re-fetching the page
# (PR #389 review, #386).
_PILLOW_ERRORS = (
    UnidentifiedImageError,
    OSError,
    ValueError,
    SyntaxError,
    IndexError,
    struct.error,
    RuntimeError,
    Image.DecompressionBombError,
)

_JPEG_EOI = b"\xff\xd9"
_PNG_SIGNATURE_LEN = 8

# A structural verdict: ``(True, None)`` complete; ``(False, reason)`` truncated
# (definitive); ``(None, reason | None)`` undetermined, so the full-decode arbiter
# in :func:`is_valid_image` decides, and ``reason`` (when set) names why the cheap
# check could not accept, for :func:`describe_non_image` once the arbiter rejects.
_Verdict = tuple[bool | None, str | None]


def _jpeg_verdict(content: bytes) -> _Verdict:
    """Fast path: a JPEG ending with EOI ``FFD9`` is complete.

    Not ending with ``FFD9`` is NOT a rejection (261130-wvy follow-up): real JPEGs
    can carry bytes after EOI (padding, appended metadata, encoder/CDN quirks) and
    sources absent from the corpus may serve them. Such a page goes to the decode
    arbiter, which rejects every truncated JPEG in the test matrix and accepts a
    complete one whatever follows its EOI. A truncation cannot END on ``FFD9``
    inside entropy-coded data (an ``FF`` there is always stuffed with ``00`` or is
    an RST marker), so the fast path never accepts a cut-short scan.
    """
    if content[-2:] == _JPEG_EOI:
        return True, None
    return None, "jpeg missing end-of-image marker FFD9"


def _png_verdict(content: bytes) -> _Verdict:
    """Walk the chunks from the signature to a complete ``IEND`` chunk.

    Whatever follows ``IEND`` is ignored (trailing bytes are not truncation);
    data ending before a complete ``IEND`` is truncated. Decode is NOT a usable
    fallback here: zlib data is complete before ``IEND``, so Pillow decodes a PNG
    cut inside its trailer chunk. Each chunk advances the offset by at least its
    12-byte frame (T-wvy-02).
    """
    n = len(content)
    off = _PNG_SIGNATURE_LEN
    while n - off >= 8:
        length = int.from_bytes(content[off : off + 4], "big")
        end = off + 12 + length  # 4 length + 4 type + data + 4 CRC
        if end > n:
            return (
                False,
                f"png chunk at offset {off} declares {end - off} bytes, "
                f"only {n - off} remain",
            )
        if content[off + 4 : off + 8] == b"IEND":
            return True, None
        off = end
    return False, f"png data ends at offset {n} before IEND chunk"


def _gif_skip_sub_blocks(content: bytes, off: int) -> int | None:
    """Skip GIF data sub-blocks from ``off``; the offset after the zero-length
    terminator, or ``None`` if the stream runs off the end. Each iteration
    advances by at least one byte (T-wvy-02)."""
    n = len(content)
    while off < n:
        size = content[off]
        off += 1 + size
        if size == 0:
            return off
    return None


def _gif_verdict(content: bytes) -> _Verdict:
    """Walk the GIF block stream to the 0x3B trailer (bytes after it are ignored).

    A bare "ends with 0x3B" test is wrong: a cut inside LZW data ends in 0x3B about
    one time in 256. An unrecognised introducer is undetermined (decode arbiter),
    which errs toward accepting unusual real GIFs rather than rejecting them.
    """
    n = len(content)
    off = 13  # 6-byte signature + 7-byte logical screen descriptor
    if n >= off and content[10] & 0x80:
        off += 3 * (1 << ((content[10] & 0x07) + 1))  # global colour table
    nxt: int | None = off if n >= 13 else None
    while nxt is not None and nxt < n:
        off = nxt
        intro = content[off]
        if intro == 0x3B:  # trailer
            return True, None
        if intro == 0x21:  # extension: label byte, then data sub-blocks
            nxt = _gif_skip_sub_blocks(content, off + 2)
        elif intro == 0x2C:  # image descriptor (9 bytes after the introducer)
            if off + 10 > n:
                break
            packed = content[off + 9]
            data = off + 10
            if packed & 0x80:
                data += 3 * (1 << ((packed & 0x07) + 1))  # local colour table
            # 1-byte LZW minimum code size, then data sub-blocks
            nxt = _gif_skip_sub_blocks(content, data + 1)
        else:
            return None, None
    return False, f"gif block stream ends before trailer 0x3B at offset {n}"


def _webp_verdict(content: bytes) -> _Verdict:
    # Truncation = shorter than the RIFF size declares; bytes beyond the declared
    # size are not truncation. Every corpus WebP (976/976) matches exactly.
    declared = int.from_bytes(content[4:8], "little") + 8 if len(content) >= 8 else 8
    if len(content) >= 12 and declared <= len(content):
        return True, None
    return False, f"webp RIFF declares {declared} bytes, got {len(content)}"


def _avif_box_walk(content: bytes) -> str | None:
    """Walk the top-level ISO-BMFF boxes: ``None`` if they end exactly at EOF,
    else a fixed-template reason. Size 1 = 16-byte header with a u64 largesize;
    size 0 = box runs to EOF. Every box advances the offset by at least its 8-byte
    header (T-wvy-02)."""
    n = len(content)
    off = 0
    while off < n:
        remain = n - off
        if remain < 8:
            return f"avif box at offset {off} has an incomplete header"
        size = int.from_bytes(content[off : off + 4], "big")
        header = 8
        if size == 1:
            if remain < 16:
                return f"avif box at offset {off} has an incomplete header"
            size = int.from_bytes(content[off + 8 : off + 16], "big")
            header = 16
        elif size == 0:
            return None  # last box extends to end of file
        if size < header:
            return f"avif box at offset {off} declares invalid size {size}"
        if size > remain:
            return (
                f"avif box at offset {off} declares {size} bytes, only {remain} remain"
            )
        off += size
    return None


def _avif_verdict(content: bytes) -> _Verdict:
    """Fast path: top-level boxes summing exactly to the length are complete.

    Otherwise undetermined, not rejected (261130-wvy follow-up): Pillow/libavif
    accept an AVIF with trailing bytes after its last box (random bytes, text and
    zero padding were all probed), so a strict "ends exactly at EOF" rule could
    reject a page that worked before #386, and a box walk cannot tell trailing
    junk from a truncated box. The decode arbiter decides instead: libavif
    rejected every truncated AVIF in the bench matrix. Every corpus AVIF (83/83)
    takes the fast path.
    """
    reason = _avif_box_walk(content)
    if reason is None:
        return True, None
    return None, reason


_STRUCTURE_CHECKS = {
    "JPEG": _jpeg_verdict,
    "PNG": _png_verdict,
    "GIF": _gif_verdict,
    "WEBP": _webp_verdict,
    "AVIF": _avif_verdict,
}


def _structure_verdict(content: bytes, fmt: str | None) -> _Verdict:
    """Cheap end-of-file truncation verdict for ``content`` (261130-wvy, #386).

    ``fmt`` is a Pillow format name. Returns ``(True, None)`` when the bytes are
    structurally complete, ``(False, reason)`` when they are definitely truncated,
    and ``(None, reason | None)`` when the cheap check cannot decide (no check for
    the format, or a JPEG/AVIF that does not end where its fast path expects): the
    full-decode arbiter in :func:`is_valid_image` then decides. ``reason`` is a
    fixed template (format name, offsets, counts): no page bytes, so it is safe in
    the wire-visible job message.

    Pure slicing and ``int.from_bytes`` with bounds checks: it never raises and
    never modifies the bytes (PKG-04). No rule rejects bytes AFTER a complete
    image (never reject a real page): only data ending before the image does is
    truncation.

    The 261130-wvy bench chose these checks over decoding every page: full decode
    added p95 21.8 ms/page and 3.8 s over the 200 largest real pages (budget 5 ms /
    1 s) and a worst-case 488 MiB of concurrent decoded pixels (budget 256 MiB),
    while the structural checks caught every truncation in the matrix at under
    0.001 ms/page with zero rejections across 1671 real pages. Only a page that
    misses a fast path (none in the corpus) pays for a decode.
    """
    check = _STRUCTURE_CHECKS.get(fmt or "")
    if check is None:
        return None, None
    return check(content)


class _EofWatchingStream(io.BytesIO):
    """A ``BytesIO`` that records a read hitting end-of-data (261130-wvy).

    Pillow's decode loop raises on a premature EOF only while the process-global
    ``ImageFile.LOAD_TRUNCATED_IMAGES`` is false; when it is true Pillow silently
    pads the missing data (JPEG even injects a fake EOI). Any module could flip
    that global, so the decode arbiter does not rely on it: a decode that needed
    more bytes than the page has is a truncation whatever the flag says. A
    complete image never asks for data past its end (the decoder stops at its own
    end marker), so trailing bytes do not trip this.
    """

    hit_eof = False

    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        if not data and size != 0:
            self.hit_eof = True
        return data


def _decodes_completely(content: bytes) -> bool:
    """Full decode from a FRESH open (``verify()`` leaves an image unusable).

    True only if the decode completes without error AND never read past the end
    of the data, so the verdict holds whatever ``ImageFile.LOAD_TRUNCATED_IMAGES``
    is set to. Pillow's ``MAX_IMAGE_PIXELS`` bomb guard still applies.
    """
    stream = _EofWatchingStream(content)
    try:
        with Image.open(stream) as fresh:
            stream.hit_eof = False  # only reads made by the decode count
            fresh.load()
    except _PILLOW_ERRORS:
        return False
    return not stream.hit_eof


def is_valid_image(content: bytes) -> bool:
    """Return True iff ``content`` is a complete image (validate-only, no recompress).

    Two layers (261130-wvy, #386):

    1. ``Image.verify()`` parses the header/structure and raises on a non-image (an
       HTML error body, garbage, or empty bytes) — Pitfall 6 / T-03-03.
    2. ``verify()`` never touches pixel data, so a page cut short still passes it.
       A per-format structural truncation check (:func:`_structure_verdict`) then
       decides; when it cannot (a format with no cheap check, or a JPEG/AVIF that
       misses its fast path, e.g. bytes after the image), a full decode arbitrates.

    The original bytes are written into the CBZ unchanged: this function never
    transcodes or modifies them (PKG-04). It never sets
    ``ImageFile.LOAD_TRUNCATED_IMAGES`` and does not depend on it
    (:class:`_EofWatchingStream`). Synchronous by design: the engine calls it via
    ``asyncio.to_thread``.
    """
    if not content:
        return False
    try:
        im = Image.open(io.BytesIO(content))
        fmt = im.format
        im.verify()
    except _PILLOW_ERRORS:
        # Non-image / truncated / unidentifiable body — the exact failures Pillow
        # raises for a bad page; narrowed from a bare ``except`` (IN-01).
        return False
    verdict, _reason = _structure_verdict(content, fmt)
    if verdict is not None:
        return verdict
    # The cheap check could not decide: a full decode arbitrates.
    return _decodes_completely(content)


def page_sha256(content: bytes) -> str:
    """Lowercase SHA-256 hex digest of a fetched page (``mangadot-placeholder-pages``).

    Compared by the engine against a source's declared ``placeholder_image_sha256``
    (only when that set is non-empty) and offloaded via ``asyncio.to_thread`` like
    :func:`is_valid_image`, so hashing a multi-MB page never stalls the event loop.
    """
    return hashlib.sha256(content).hexdigest()


def pages_all_identical(pages: list[tuple[str, bytes]]) -> bool:
    """True iff there are >= 2 pages and EVERY page's bytes equal the first's.

    ``mangadot-placeholder-pages`` guard part 2: one static image answered for every
    page URL is the shape of an upstream placeholder, not a chapter. A single page is
    never judged (``False``). Plain byte equality — real pages differ in length, so the
    comparison short-circuits on the first mismatch without hashing anything.
    """
    if len(pages) < 2:
        return False
    first = pages[0][1]
    return all(content == first for _, content in pages[1:])


# Head bytes sniffed/previewed when a page fails ``is_valid_image`` (#238).
_SNIFF_HEAD_LEN = 48


def _classify_non_image(content: bytes) -> str:
    """Cheap magic-byte / leading-content class for bytes that aren't an image.

    Pure prefix inspection — NEVER decodes or fully parses the body. Distinguishes
    the realistic ``page N invalid`` causes from each other: a CDN/anti-bot HTML
    error page (``html``), a JSON/text error body (``json``/``text``, e.g. a bare
    ``520`` or a Cloudflare "Just a moment" snippet), a double-gzipped/compressed
    blob (``gzip``), or otherwise-unidentifiable bytes (``binary``).
    """
    if content[:2] == b"\x1f\x8b":  # gzip magic
        return "gzip"
    lead = content[:512].lstrip()[:64].lower()
    if lead.startswith((b"<!doctype html", b"<html", b"<head", b"<?xml")) or (
        b"<html" in lead
    ):
        return "html"
    if lead[:1] in (b"{", b"["):
        return "json"
    sample = content[:256]
    printable = sum(1 for b in sample if 0x20 <= b <= 0x7E or b in (0x09, 0x0A, 0x0D))
    if sample and printable / len(sample) > 0.85:
        return "text"
    return "binary"


def describe_non_image(content: bytes, *, head_len: int = _SNIFF_HEAD_LEN) -> str:
    """Diagnostic one-liner for bytes that FAILED :func:`is_valid_image` (#238).

    Surfaces the byte length + a magic-byte/leading-content classification + a short
    printable preview of the head so a ``page N invalid`` failure is self-diagnosing
    from telemetry alone (CDN HTML error page vs anti-bot challenge vs truncation vs
    empty body) — WITHOUT recompressing or fully parsing the body. Non-printable
    head bytes are escaped ``\\xNN`` and printable ``"``/``\\`` are backslash-escaped,
    so the preview never breaks the surrounding ``head="..."`` quoting (#238).
    """
    n = len(content)
    if n == 0:
        return "0 bytes (empty body)"
    kind = _classify_non_image(content)
    head = content[:head_len]

    def _escape(b: int) -> str:
        if b == 0x5C:  # backslash
            return "\\\\"
        if b == 0x22:  # double quote
            return '\\"'
        return chr(b) if 0x20 <= b <= 0x7E else f"\\x{b:02x}"

    preview = "".join(_escape(b) for b in head)
    suffix = "…" if n > head_len else ""
    # 261130-wvy (#386): name a structural truncation so "page N invalid" tells a
    # cut-short page apart from an error body. Placed before ``head=`` so the
    # quoted preview stays the last field.
    truncated = ""
    # A JPEG/AVIF that missed its fast path carries a reason with verdict ``None``;
    # this function only describes bytes that already FAILED is_valid_image, so
    # the decode arbiter has confirmed that reason by the time it is shown.
    verdict, reason = _structure_verdict(content, _magic_format(content))
    if verdict is not True and reason:
        truncated = f", truncated={reason}"
    return f'{n} bytes, sniff={kind}{truncated}, head="{preview}{suffix}"'


def _magic_format(content: bytes) -> str | None:
    """Pillow format name implied by ``content``'s magic bytes (261130-wvy).

    Used only to pick the structural check for :func:`describe_non_image`; it is
    deliberately separate from :func:`_sniff_ext` (archive naming), which stays
    unchanged.
    """
    if content.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if content.startswith(b"GIF8"):
        return "GIF"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "WEBP"
    if content[4:8] == b"ftyp":
        return "AVIF"
    return None


def compute_output_path(
    output_root: str,
    manga_id: int | None,
    title: str,
    *,
    output_format: str = "cbz",
    fallback_discriminator: str | None = None,
    manga_title: str | None = None,
) -> Path:
    """Compute the gateway-owned output path, traversal-safe (D-24/D-25, SEC-02).

    Layout: ``{output_root}/manga-{slug}/{sanitized title}{suffix}``. The folder
    ``slug``, the source-scraped ``title``, and the ``manga_title`` all pass through
    ``sanitize_filename`` so a malicious value (e.g. ``../../etc``) is reduced to a
    single safe path component and can never escape ``output_root`` (T-03-04).
    ``folder`` format yields a directory path (no suffix).

    Folder-slug tiers (issue #16, LOCKED Option A):

    1. POSITIVE ``manga_id`` → ``manga-{sanitize(mangaId)}`` (UNCHANGED).
    2. no usable ``manga_id`` but ``manga_title`` sanitizes to a NON-EMPTY string
       → ``manga-{that slug}``. ``fallback=""`` is the signal that an empty / dots-
       only / all-unsafe title means "no usable title" and falls through to tier 3.
    3. otherwise → the flat ``manga-unknown/`` bucket (D-24).

    "No usable ``manga_id``" means ``None`` OR ``<= 0`` (bug
    output-path-group-slash-filenotfound): a ``manga_id=0`` placeholder is falsy
    and must NOT mint a ``manga-0`` bucket nor skip the #9 collision hash, so it
    is funneled to tiers 2/3 exactly like ``None``.

    Missing-mangaId filename hash (D-24, issue #9): on EVERY id-less path (tiers 2
    and 3, i.e. ``manga_id`` is ``None`` or ``<= 0``) the optional
    ``fallback_discriminator`` — typically the source-stable chapter id — is folded
    into the filename as an 8-char SHA-256 prefix: ``{title}-{hash}{suffix}``. This
    prevents two unrelated series sharing a chapter title from clobbering each
    other, and is preserved even in the per-series folder (tier 2). When the
    discriminator is ``None`` the filename is left bare.
    """
    # A falsy / non-positive id (None OR <= 0) is "no usable id" → tiers 2/3.
    # ``isinstance`` guards a non-int slipping through (defense-in-depth; the
    # contract type is ``int | None``) so the ``> 0`` comparison never raises.
    has_id = isinstance(manga_id, int) and manga_id > 0
    if has_id:
        slug = sanitize_filename(str(manga_id), fallback="unknown")
    else:
        # Tier 2: a non-empty sanitized series title buckets per-series; fallback=""
        # treats an empty/dots-only/all-unsafe title as "no usable title" → tier 3.
        # The title MUST pass through sanitize_filename (SEC-02/T-q7x-01 traversal).
        # Accepted theoretical case: a title sanitizing to a pure integer (e.g.
        # "2020") could share a dir with a real mangaId=2020 — benign on this
        # no-mangaId path; the #9 chapter-id filename hash still prevents file
        # clobber. Do NOT add complexity for it.
        title_slug = (
            sanitize_filename(manga_title, fallback="")
            if manga_title is not None
            else ""
        )
        slug = title_slug or "unknown"
    folder = f"manga-{slug}"
    name = sanitize_filename(title, fallback="untitled")
    if not has_id and fallback_discriminator:
        digest = hashlib.sha256(fallback_discriminator.encode("utf-8")).hexdigest()[:8]
        name = f"{name}-{digest}"
    suffix = _FORMAT_SUFFIX.get(output_format, "")  # folder -> "" (directory)
    return Path(output_root) / folder / f"{name}{suffix}"


# Magic-byte → archive extension. The URL suffix is only a HINT: kagane's manifest
# declares ``.jxl`` but its CDN transcodes to JPEG on the wire (261101-plw), so an
# entry named from the URL would carry the wrong extension and readers choke.
_MAGIC_EXT: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
)


def _sniff_ext(content: bytes) -> str | None:
    """Extension implied by ``content``'s magic bytes, or ``None`` if unknown."""
    if not isinstance(content, bytes):  # let the writer raise on a bad payload (D-26)
        return None
    for magic, ext in _MAGIC_EXT:
        if content.startswith(magic):
            return ext
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    if content[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    if content.startswith((b"\xff\x0a", b"\x00\x00\x00\x0cJXL ")):
        return ".jxl"
    return None


def _entry_name(index: int, original: str, width: int, content: bytes = b"") -> str:
    """Zero-padded reading-order entry name (Pitfall 5).

    The extension is the one the BYTES carry (:func:`_sniff_ext`) so the archive entry
    matches what readers will decode; the ``original`` URL suffix is the fallback for
    an unrecognised magic (261101-plw).
    """
    ext = _sniff_ext(content) or Path(original).suffix or _DEFAULT_EXT
    return f"{index:0{width}d}{ext}"


def write_cbz(pages: list[tuple[str, bytes]], final_path: Path, *, job_id: str) -> None:
    """Write a ZIP_STORED CBZ to ``final_path``, atomically (D-26, PKG-03/04).

    ``pages`` is ``[(original_filename, content), ...]`` in reading order. Entries
    are zero-padded to a width derived from the page count so they sort correctly in
    a manga reader (Pitfall 5), each keeping its original extension. Images are
    stored uncompressed (``ZIP_STORED``) and unchanged (PKG-04). The archive is built
    in a staging temp in the SAME directory, then ``os.replace`` publishes it
    atomically only on success; any failure removes the staging temp so no partial
    CBZ is ever published (D-26/D-29).

    The staging temp's name encodes ``job_id`` (``_staging_prefix``) so a concurrent
    job's ``DELETE ?deleteData=true`` cleanup can target ONLY its own temp — it
    never glob-deletes this in-flight temp out from under ``os.replace`` (Bug B).

    Synchronous + blocking by design: call via ``asyncio.to_thread`` (Pitfall 2).
    """
    width = max(2, len(str(len(pages))))
    final_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(final_path.parent),
        prefix=_staging_prefix(job_id),
        suffix=".cbz.tmp",
    )
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
            for i, (original, content) in enumerate(pages, start=1):
                zf.writestr(_entry_name(i, original, width, content), content)
        os.replace(tmp, final_path)  # atomic publish (D-26)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)  # no partial CBZ (D-29)
        raise


def write_cbt(pages: list[tuple[str, bytes]], final_path: Path, *, job_id: str) -> None:
    """Write a CBT (tar) archive atomically: ``write_cbz`` with a tar swap (Open Q3).

    Same ordering / zero-padding / staging->atomic-publish guarantees as
    ``write_cbz`` — including the per-``job_id`` staging-temp name (Bug B). tar
    stores entries uncompressed in ``"w"`` mode, matching the ZIP_STORED rationale.
    Synchronous + blocking: call via ``asyncio.to_thread``.
    """
    width = max(2, len(str(len(pages))))
    final_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(final_path.parent),
        prefix=_staging_prefix(job_id),
        suffix=".cbt.tmp",
    )
    os.close(fd)
    try:
        with tarfile.open(tmp, "w") as tf:
            for i, (original, content) in enumerate(pages, start=1):
                info = tarfile.TarInfo(name=_entry_name(i, original, width, content))
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        os.replace(tmp, final_path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_folder(
    pages: list[tuple[str, bytes]], final_dir: Path, *, job_id: str
) -> None:
    """Write zero-padded page images into ``final_dir`` (folder format, Open Q3).

    Builds into a staging sibling directory (named with the owning ``job_id``, Bug
    B) then ``os.replace`` swaps it into place so a partially-written folder is
    never published (D-26/D-29). An existing ``final_dir`` from a prior grab is
    removed first so ``os.replace`` does not fail on a populated target (Windows +
    non-empty POSIX), making ``folder`` re-grabs behave like CBZ/CBT re-grabs
    (WR-04). Synchronous + blocking: call via ``asyncio.to_thread`` — this runs
    inside that offloaded thread already.
    """
    width = max(2, len(str(len(pages))))
    final_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            dir=str(final_dir.parent),
            prefix=_staging_prefix(job_id),
            suffix=".folder.tmp",
        )
    )
    try:
        for i, (original, content) in enumerate(pages, start=1):
            (staging / _entry_name(i, original, width, content)).write_bytes(content)
        # Clear any existing folder so the swap does not fail on a populated dir
        # (re-grab path, WR-04); CBZ/CBT publish over their target via os.replace.
        shutil.rmtree(final_dir, ignore_errors=True)
        os.replace(staging, final_dir)  # atomic dir swap (same FS)
    except BaseException:
        for child in staging.glob("*"):
            child.unlink(missing_ok=True)
        if staging.exists():
            staging.rmdir()
        raise
