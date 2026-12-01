"""Unit tests for ``MangaFireSource.search`` — signed /api/v2/titles → chapter fan-out.

The LIVE flow (mangafire-vrf-signer-missing): ``GET /api/v2/titles?keyword=`` returns
title-only rows (the hash title key is ``id``); ``search`` prunes candidates,
deep-enumerates each candidate's ``GET /api/v2/titles/{id}/chapters`` feed (paginating
past the 200-cap for the COMPLETE list), filters by ``chapter_matches``, slices to
``req.limit`` and ONLY THEN mints (GAP-2 mint-after-slice).

No network: the shared ``_FakeCtx`` (from ``test_mangafire_recent``) answers the signed
API calls — 403 for a bad ``vrf``, AES-GCM-encrypted bodies otherwise — and mints real
handles.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pytest

from manga_gateway.framework.enum_cache import Enumeration
from manga_gateway.models.search import SearchRequest
from manga_gateway.sources import mangafire
from manga_gateway.sources.mangafire import MangaFireSource
from tests.test_mangafire_recent import _chapters_body, _FakeCtx, _titles_body

_GUID_RE = re.compile(r"^mangafire:[\w.-]+:ch-[\d.?]+:[a-z-]+:[\w.-]+$")


@pytest.mark.asyncio
async def test_search_mints_per_chapter_releases_with_chapter_id_handle() -> None:
    titles = [{"id": "kw9j9", "slug": "blue-lock", "title": "Blue Lock"}]
    chapter_pages = {
        "kw9j9": [
            _chapters_body(
                [{"id": "z5orjwq", "number": 346.2, "created_at": 1757308339}]
            )
        ]
    }
    ctx = _FakeCtx(titles_body=_titles_body(titles), chapter_pages=chapter_pages)
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock"),
        ctx,  # type: ignore[arg-type]
    )

    assert len(releases) == 1
    rel = releases[0]
    assert _GUID_RE.match(rel.guid), rel.guid
    assert rel.guid == "mangafire:kw9j9:ch-346.2:en:z5orjwq"
    assert rel.chapter_number == Decimal("346.2")
    assert rel.download_handle and ":" not in rel.download_handle
    # v2 has ONE (hash) title key — the numeric mangafireTitleId went with v1.
    assert rel.ids == {"mangafireHid": "kw9j9"}
    record = await ctx.handle_store.resolve(rel.download_handle)
    assert record is not None
    # The resolve unit is the v2 chapter id (the /chapters/{id} key).
    assert record.chapter_id == "z5orjwq"
    # The search hit /titles with the keyword (signed; the fake 403s a bad vrf).
    assert ("/titles", {"keyword": "blue lock", "limit": "30", "page": "1"}) in (
        ctx.api_calls
    )


@pytest.mark.asyncio
async def test_search_gap2_mints_only_for_sliced_releases() -> None:
    chapters = [
        {"id": f"c{n}", "number": n, "created_at": n}
        for n in range(40, 0, -1)  # newest-first, 40 chapters
    ]
    ctx = _FakeCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages={"kw9j9": [_chapters_body(chapters)]},
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=3),
        ctx,  # type: ignore[arg-type]
    )
    assert len(releases) == 3
    # GAP-2: a handle is minted ONLY for the post-slice survivors (store-cap safety).
    assert len(ctx.handle_store._cache) == 3  # noqa: SLF001 — store-size assertion
    # Newest-first slice: chapters 40, 39, 38 survive.
    assert [r.chapter_number for r in releases] == [
        Decimal("40"),
        Decimal("39"),
        Decimal("38"),
    ]


@pytest.mark.asyncio
async def test_search_chapter_type_filters_to_floor_family() -> None:
    chapters = [{"id": f"c{n}", "number": n, "created_at": n} for n in range(5, 0, -1)]
    ctx = _FakeCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages={"kw9j9": [_chapters_body(chapters)]},
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="chapter", query="blue lock", chapter=3.0),
        ctx,  # type: ignore[arg-type]
    )
    assert {r.chapter_number for r in releases} == {Decimal("3")}


@pytest.mark.asyncio
async def test_search_paginates_complete_chapter_list_past_200_cap() -> None:
    """A >200-chapter series has meta.last_page>1; the COMPLETE list paginates every
    page (source-onboarding completeness rule) so an old chapter on page 2 is found."""
    # Page 1: newest 200 (numbers 250..51). Page 2: oldest 50 (numbers 50..1).
    page1 = [{"id": f"c{n}", "number": n} for n in range(250, 50, -1)]
    page2 = [{"id": f"c{n}", "number": n} for n in range(50, 0, -1)]
    ctx = _FakeCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages={
            "kw9j9": [
                _chapters_body(page1, page=1, last_page=2),
                _chapters_body(page2, page=2, last_page=2),
            ]
        },
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=1000),
        ctx,  # type: ignore[arg-type]
    )
    numbers = {r.chapter_number for r in releases}
    # All 250 chapters across both pages are present (completeness proven).
    assert len(releases) == 250
    assert Decimal("1") in numbers  # the oldest chapter lives on page 2
    assert Decimal("250") in numbers
    # Both pages were fetched (page 1 + the fanned-out page 2).
    assert ctx.chapter_page_gets == [("kw9j9", 1), ("kw9j9", 2)]


@pytest.mark.asyncio
async def test_search_walks_has_more_when_last_page_is_absent() -> None:
    """Without ``meta.last_page`` the list is walked page by page on ``has_more``."""
    pages = [
        _chapters_body([{"id": "c3", "number": 3}], page=1, last_page=None),
        _chapters_body([{"id": "c2", "number": 2}], page=2, last_page=None),
        _chapters_body(
            [{"id": "c1", "number": 1}], page=3, last_page=None, has_more=False
        ),
    ]
    pages[0]["meta"]["has_more"] = True
    pages[1]["meta"]["has_more"] = True
    ctx = _FakeCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages={"kw9j9": pages},
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=50),
        ctx,  # type: ignore[arg-type]
    )
    assert [r.chapter_number for r in releases] == [
        Decimal("3"),
        Decimal("2"),
        Decimal("1"),
    ]
    assert ctx.chapter_page_gets == [("kw9j9", 1), ("kw9j9", 2), ("kw9j9", 3)]


class _RecordingCtx(_FakeCtx):
    """Keeps every ``Enumeration`` handed to the Layer-2 cache."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.enumerations: list[Enumeration] = []

    async def cached_enumerate(self, key: Any, fetch_fn: Any) -> Any:
        enum = await fetch_fn()
        self.enumerations.append(enum)
        return enum


def _pages(count: int, *, last_page: int | None, stuck_has_more: bool = False) -> Any:
    """``count`` one-chapter pages, newest first (page 1 holds chapter ``count``)."""
    pages = [
        _chapters_body(
            [{"id": f"c{count - i}", "number": count - i}],
            page=i + 1,
            last_page=last_page,
            has_more=(True if stuck_has_more else i + 1 < count)
            if last_page is None
            else None,
        )
        for i in range(count)
    ]
    return {"kw9j9": pages}


@pytest.mark.parametrize("last_page", [3, None], ids=["last_page", "has_more"])
@pytest.mark.asyncio
async def test_search_never_records_a_page_capped_feed_as_exhausted(
    monkeypatch: pytest.MonkeyPatch, last_page: int | None
) -> None:
    """PR #384 review: the page cap is a runaway guard. A feed it cut short (page 3
    exists but the cap is 2) was cached ``exhausted=True`` — the end of the feed — so
    the chapter past the cap was missing from the search AND from every cache hit."""
    monkeypatch.setattr(mangafire, "_MAX_CHAPTER_PAGES", 2)
    ctx = _RecordingCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages=_pages(3, last_page=last_page),
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=50),
        ctx,  # type: ignore[arg-type]
    )
    assert [r.chapter_number for r in releases] == [Decimal("3"), Decimal("2")]
    assert ctx.chapter_page_gets == [("kw9j9", 1), ("kw9j9", 2)]  # the guard held
    (enum,) = ctx.enumerations
    assert enum.exhausted is False


@pytest.mark.parametrize("last_page", [2, None], ids=["last_page", "has_more"])
@pytest.mark.asyncio
async def test_search_records_a_feed_ending_exactly_at_the_cap_as_exhausted(
    monkeypatch: pytest.MonkeyPatch, last_page: int | None
) -> None:
    # Boundary: the feed's own end coincides with the cap — that IS the whole feed.
    monkeypatch.setattr(mangafire, "_MAX_CHAPTER_PAGES", 2)
    ctx = _RecordingCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages=_pages(2, last_page=last_page),
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=50),
        ctx,  # type: ignore[arg-type]
    )
    assert [r.chapter_number for r in releases] == [Decimal("2"), Decimal("1")]
    (enum,) = ctx.enumerations
    assert enum.exhausted is True


@pytest.mark.asyncio
async def test_search_fetches_every_page_the_api_reports_below_the_cap() -> None:
    # Completeness is unchanged below the guard: all ``last_page`` pages are fetched.
    ctx = _RecordingCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages=_pages(7, last_page=7),
    )
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query="blue lock", limit=50),
        ctx,  # type: ignore[arg-type]
    )
    assert len(releases) == 7
    assert sorted(ctx.chapter_page_gets) == [("kw9j9", p) for p in range(1, 8)]
    assert ctx.enumerations[0].exhausted is True


@pytest.mark.asyncio
async def test_search_empty_query_returns_no_releases() -> None:
    ctx = _FakeCtx(titles_body=_titles_body([]), chapter_pages={})
    releases = await MangaFireSource().search(
        SearchRequest(type="manga", query=""),
        ctx,  # type: ignore[arg-type]
    )
    assert releases == []
    assert ctx.api_calls == []
    assert ctx.bootstrap_gets == []  # no signer build for a no-op search
