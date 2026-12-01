"""Unit tests for the mangafire release-normalization helpers (JSON API, 260706-hgu).

The site's React-SPA rewrite dropped the lxml HTML scraping entirely — data now arrives
as plain JSON dicts. These tests exercise ``_to_release`` (guid/handle/epoch date), the
title-key selection and the unix-epoch conversion directly against recon-shaped rows
(``/api/v2`` since mangafire-vrf-signer-missing: hash ``id`` keys, ``created_at``).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from manga_gateway.handles.store import HandleStore
from manga_gateway.sources.mangafire import MangaFireSource, _iso_from_epoch


class _HandleOnlyCtx:
    """Minimal ctx — ``_to_release`` only touches ``handle_store`` (#219 regression)."""

    def __init__(self) -> None:
        self.handle_store = HandleStore()


def test_iso_from_epoch_seconds_to_rfc3339() -> None:
    # created_at is a unix epoch in SECONDS (e.g. 1757308339 → 2025-09-08T...).
    assert _iso_from_epoch(1757308339) == "2025-09-08T05:12:19+00:00"
    assert _iso_from_epoch("1757308339") == "2025-09-08T05:12:19+00:00"
    # Missing / unparseable / absurd values fall back to None (caller uses now(UTC)).
    assert _iso_from_epoch(None) is None
    assert _iso_from_epoch("") is None
    assert _iso_from_epoch("not-a-number") is None
    assert _iso_from_epoch(10**30) is None


@pytest.mark.parametrize(
    ("title", "key"),
    [
        ({"id": "kw9j9", "slug": "blue-lock"}, "kw9j9"),  # v2: hash key is ``id``
        ({"id": 50, "hid": "kw9"}, "kw9"),  # v1 row: never send the numeric id
        ({"slug": "no-key"}, ""),
        ({"id": ""}, ""),
    ],
)
def test_title_key_prefers_hash_key(title: dict[str, Any], key: str) -> None:
    assert MangaFireSource._title_key(title) == key


def test_to_release_builds_guid_handle_and_ids() -> None:
    source = MangaFireSource()
    ctx = _HandleOnlyCtx()
    rel = source._to_release(
        "kw9j9",
        "Naruto",
        "en",
        {"id": "z5orjwq", "number": 700, "created_at": 1757308339},
        ctx,  # type: ignore[arg-type]
    )
    assert rel is not None
    assert rel.chapter_number == Decimal("700")
    assert rel.guid == "mangafire:kw9j9:ch-700:en:z5orjwq"
    assert rel.ids == {"mangafireHid": "kw9j9"}
    assert rel.language == "en"
    assert rel.publish_date == "2025-09-08T05:12:19+00:00"
    # The handle is opaque; it resolves to the chapter id (the /chapters/{id} key).
    assert rel.download_handle and ":" not in rel.download_handle


def test_to_release_reads_v1_created_at_spelling() -> None:
    rel = MangaFireSource()._to_release(
        "kw9j9",
        "Naruto",
        "en",
        {"id": 4736538, "number": "1.5", "createdAt": 1757308339},
        _HandleOnlyCtx(),  # type: ignore[arg-type]
    )
    assert rel is not None
    assert rel.publish_date == "2025-09-08T05:12:19+00:00"
    assert rel.chapter_number == Decimal("1.5")
    assert rel.guid.endswith(":4736538")


def test_blank_number_chapters_get_distinct_guids() -> None:
    """#219: two chapters with a blank ``number`` (ch_str=='?') in the same
    manga+language must NOT share a guid, or Mangarr dedupes one away. The unique
    chapter id disambiguates them."""
    source = MangaFireSource()
    ctx = _HandleOnlyCtx()
    rel_a = source._to_release(
        "kw9j9",
        "Naruto",
        "en",
        {"id": "aaa111", "number": ""},
        ctx,  # type: ignore[arg-type]
    )
    rel_b = source._to_release(
        "kw9j9",
        "Naruto",
        "en",
        {"id": "bbb222", "number": None},
        ctx,  # type: ignore[arg-type]
    )
    assert rel_a is not None and rel_b is not None
    # Both render the ambiguous "?" chapter number ...
    assert ":ch-?:" in rel_a.guid and ":ch-?:" in rel_b.guid
    # ... yet the guids are distinct (the chapter id tail disambiguates) → no dedupe.
    assert rel_a.guid != rel_b.guid
    assert rel_a.guid.endswith(":aaa111")
    assert rel_b.guid.endswith(":bbb222")


def test_to_release_missing_id_returns_none() -> None:
    source = MangaFireSource()
    ctx = _HandleOnlyCtx()
    assert (
        source._to_release("kw9j9", "Naruto", "en", {"number": 1}, ctx)  # type: ignore[arg-type]
        is None
    )
