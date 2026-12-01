"""Unit tests for ``KaganeSource.search`` — search/series → ``/books`` feed fan-out.

The LIVE flow is TWO calls (live recon 2026-06-09):

1. ``POST /api/v2/search/series?page=0&size=N`` (JSON body
   ``{"title": q, "content_rating": ["Safe","Suggestive"]}``) → a TITLE-ONLY
   ``{content:[{series_id, title, alternate_titles, translated_language, ...}]}``
   envelope. ``search`` prunes to ``_DEFAULT_TITLE_CANDIDATES`` candidates.
2. ``GET /api/v2/series/{series_id}/books?limit=500`` per candidate → a cursor-paginated
   ``{items:[{book_id, chapter_no, sort_no, page_count, groups}], next_cursor}`` feed,
   walked via ``before=<next_cursor>`` until ``next_cursor`` is null (kagane.moe,
   261101-plw) — one Release per book.

Each Release carries the guid ``kagane:{series_id}:ch-{chapter_no}:{book_id}`` (D-08),
an opaque minted ``downloadHandle`` whose ``ResolutionRecord.chapter_id`` is the bare
``book_id``, and ``page_count`` from the book row. Handles are minted AFTER the
per-candidate slice (GAP-2).

No network: a fake ``SourceContext`` routes ``post_json_body``/``get_json`` by URL and
records calls for assertions.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pytest

from manga_gateway.handles.store import HandleStore
from manga_gateway.models.search import SearchRequest
from manga_gateway.sources.kagane import KaganeSource

_GUID_RE = re.compile(r"^kagane:[\w-]+:ch-[\d.?]+:[\w-]+$")
_SEARCH = "https://kagane.moe/api/v2/search/series"
_SERIES = "https://kagane.moe/api/v2/series"

# 261101-plw: per-series cursor pages — ``before`` cursor (None = first page) →
# ``(items, next_cursor)``.
_Pages = dict[str | None, tuple[list[dict[str, Any]], str | None]]


class _FakeCtxForSearch:
    """``SourceContext`` stand-in: routes by URL (search/series vs series detail)."""

    def __init__(
        self,
        *,
        content: list[dict[str, Any]],
        details: dict[str, list[dict[str, Any]]],
        pages: dict[str, _Pages] | None = None,
    ) -> None:
        self.handle_store = HandleStore()
        self._content = content
        self._details = details
        self._pages = pages or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.candidates_enumerated: int | None = None

    def cached_resolve_key(
        self, normalized_query: str, languages: list[str], *, extra: object = None
    ) -> tuple[Any, ...]:
        return ("kagane", normalized_query, tuple(sorted(languages)))

    def cached_enumerate_key(
        self, series_id: str, languages: list[str], *, extra: object = None
    ) -> tuple[Any, ...]:
        return ("kagane", series_id, tuple(sorted(languages)))

    async def cached_resolve(self, key: tuple[Any, ...], fetch_fn: Any) -> Any:
        return await fetch_fn()

    async def cached_enumerate(self, key: tuple[Any, ...], fetch_fn: Any) -> Any:
        return await fetch_fn()

    async def post_json_body(
        self,
        url: str,
        *,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((url, {"body": body, "params": params}))
        if url == _SEARCH:
            return {"content": self._content}
        raise AssertionError(f"unexpected post_json_body url: {url}")

    async def get_json(self, url: str, **params: Any) -> dict[str, Any]:
        self.calls.append((url, params))
        prefix = f"{_SERIES}/"
        if url.startswith(prefix) and url.endswith("/books"):
            series_id = url[len(prefix) : -len("/books")]
            if series_id in self._pages:
                items, next_cursor = self._pages[series_id][params.get("before")]
                return {"items": items, "next_cursor": next_cursor}
            return {"items": self._details.get(series_id, []), "next_cursor": None}
        raise AssertionError(f"unexpected get_json url: {url}")


def _ctx(
    *,
    content: list[dict[str, Any]],
    details: dict[str, list[dict[str, Any]]] | None = None,
    pages: dict[str, _Pages] | None = None,
) -> Any:
    return _FakeCtxForSearch(content=content, details=details or {}, pages=pages)


def _series(
    *, series_id: str, title: str = "Solo Leveling", lang: str = "en"
) -> dict[str, Any]:
    return {
        "series_id": series_id,
        "title": title,
        "alternate_titles": [],
        "translated_language": lang,
    }


def _book(
    *,
    book_id: str,
    chapter_no: Any = 200,
    sort_no: float = 200.0,
    pages: int = 12,
    views: int = 856,
) -> dict[str, Any]:
    return {
        "book_id": book_id,
        "title": f"Episode {chapter_no}",
        "chapter_no": str(chapter_no),
        "volume_no": None,
        "sort_no": sort_no,
        "page_count": pages,
        "views": views,
        "groups": [{"group_id": "g1", "title": "The Hours Between"}],
        "became_visible_at": "2026-03-07T14:27:20.534756Z",
        "created_at": "2026-03-07T14:27:20.534756Z",
    }


def _series_url_calls(ctx: Any) -> list[tuple[str, dict[str, Any]]]:
    return [c for c in ctx.calls if c[0].startswith(f"{_SERIES}/")]


@pytest.mark.asyncio
async def test_search_post_then_one_detail_per_candidate() -> None:
    ctx = _ctx(
        content=[_series(series_id="s1")],
        details={"s1": [_book(book_id="b1")]},
    )
    await KaganeSource().search(SearchRequest(type="manga", query="solo leveling"), ctx)
    urls = [u for u, _ in ctx.calls]
    assert urls.count(_SEARCH) == 1
    assert len(_series_url_calls(ctx)) == 1
    search_call = next(p for u, p in ctx.calls if u == _SEARCH)
    assert search_call["body"]["title"] == "solo leveling"
    assert search_call["body"]["content_rating"] == ["Safe", "Suggestive"]
    assert search_call["params"]["page"] == 0


@pytest.mark.asyncio
async def test_search_caps_candidates_to_five() -> None:
    content = [_series(series_id=f"s{i}", title=f"Series {i}") for i in range(8)]
    details = {f"s{i}": [_book(book_id=f"b{i}")] for i in range(8)}
    ctx = _ctx(content=content, details=details)
    await KaganeSource().search(SearchRequest(type="manga", query="series"), ctx)
    assert len(_series_url_calls(ctx)) == 5  # _DEFAULT_TITLE_CANDIDATES


@pytest.mark.asyncio
async def test_search_mints_book_id_handle_and_guid() -> None:
    ctx = _ctx(
        content=[_series(series_id="s1")],
        details={"s1": [_book(book_id="b1", chapter_no=200, pages=12)]},
    )
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="solo leveling"), ctx
    )
    assert len(releases) == 1
    rel = releases[0]
    assert _GUID_RE.match(rel.guid), rel.guid
    assert rel.guid == "kagane:s1:ch-200:b1"
    assert rel.download_handle and ":" not in rel.download_handle
    record = await ctx.handle_store.resolve(rel.download_handle)
    assert record is not None
    assert record.chapter_id == "b1"  # bare book_id (no composite)
    assert record.source_key == "kagane"
    assert record.page_count == 12
    assert rel.page_count == 12
    # REL-03: views (Komga-fork per-chapter counter) wired to display-only votes.
    assert rel.votes == 856
    assert rel.language == "en"
    assert rel.chapter_number == Decimal("200")
    assert rel.publish_date == "2026-03-07T14:27:20.534756+00:00"
    assert rel.ids == {"kaganeSeriesId": "s1", "kaganeBookId": "b1"}
    assert rel.scanlation_group == "The Hours Between"
    assert "[The Hours Between]" in rel.title


@pytest.mark.asyncio
async def test_search_release_without_views_has_null_votes() -> None:
    # REL-03: recent-feed `latest_chapters` rows lack `views` → votes is None.
    book = _book(book_id="b1")
    del book["views"]
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": [book]})
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="solo leveling"), ctx
    )
    assert len(releases) == 1
    assert releases[0].votes is None


@pytest.mark.asyncio
async def test_search_decimal_chapter_number_preserved() -> None:
    ctx = _ctx(
        content=[_series(series_id="s1")],
        details={"s1": [_book(book_id="b1", chapter_no="200.5", sort_no=200.5)]},
    )
    releases = await KaganeSource().search(SearchRequest(type="manga", query="x"), ctx)
    assert releases[0].chapter_number == Decimal("200.5")
    assert releases[0].guid == "kagane:s1:ch-200.5:b1"


@pytest.mark.asyncio
async def test_search_newest_first_slice_respects_limit() -> None:
    books = [
        _book(book_id=f"b{n}", chapter_no=n, sort_no=float(n)) for n in range(1, 6)
    ]
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": books})
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="x", limit=2), ctx
    )
    assert len(releases) == 2
    assert [r.chapter_number for r in releases] == [Decimal("5"), Decimal("4")]


@pytest.mark.asyncio
async def test_search_mints_handles_only_for_returned_releases() -> None:
    """GAP-2: mint a handle ONLY for the post-slice survivors (store-cap safety)."""
    books = [
        _book(book_id=f"b{n}", chapter_no=n, sort_no=float(n)) for n in range(1, 41)
    ]
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": books})
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="x", limit=3), ctx
    )
    assert len(releases) == 3
    assert len(ctx.handle_store._cache) == 3  # noqa: SLF001
    for rel in releases:
        assert await ctx.handle_store.resolve(rel.download_handle) is not None


@pytest.mark.asyncio
async def test_search_chapter_type_filters_to_floor_family() -> None:
    books = [
        _book(book_id=f"b{n}", chapter_no=n, sort_no=float(n)) for n in range(1, 6)
    ]
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": books})
    releases = await KaganeSource().search(
        SearchRequest(type="chapter", query="x", chapter=3.0), ctx
    )
    assert {r.chapter_number for r in releases} == {Decimal("3")}


@pytest.mark.asyncio
async def test_search_skips_books_without_id() -> None:
    books = [_book(book_id="good"), {"chapter_no": "5", "sort_no": 5.0}]
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": books})
    releases = await KaganeSource().search(SearchRequest(type="manga", query="x"), ctx)
    assert len(releases) == 1
    assert releases[0].guid.endswith(":good")


@pytest.mark.asyncio
async def test_search_empty_content_returns_no_releases() -> None:
    ctx = _ctx(content=[])
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="nothing"), ctx
    )
    assert releases == []
    assert len(ctx.calls) == 1  # only the search POST — no candidate to enumerate


@pytest.mark.asyncio
async def test_search_non_matching_language_filtered_out() -> None:
    """A series whose translated_language the caller excluded yields no fan-out."""
    ctx = _ctx(
        content=[_series(series_id="s1", lang="en")],
        details={"s1": [_book(book_id="b1")]},
    )
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="x", languages=["ja"]), ctx
    )
    assert releases == []
    assert len(_series_url_calls(ctx)) == 0  # filtered before the detail fan-out


# kagane-clearance-rejected (found live): "Chainsaw Man" relevance-ranks nine
# same-titled foreign editions above the English one (row 10).
_FOREIGN = ["es", "pt-br", "fr", "de", "id", "es-419", "ms", "it", "tl"]


@pytest.mark.asyncio
async def test_search_language_filter_runs_before_the_candidate_cap() -> None:
    """The wanted-language edition past row 5 must still be enumerated.

    Capping at ``_DEFAULT_TITLE_CANDIDATES`` BEFORE the language filter kept five
    foreign editions and dropped every one of them → 0 releases for "Chainsaw Man".
    """
    content = [
        _series(series_id=f"s-{lang}", title="Chainsaw Man", lang=lang)
        for lang in _FOREIGN
    ] + [_series(series_id="s-en", title="Chainsaw Man", lang="en")]
    details = {s["series_id"]: [_book(book_id=f"b-{s['series_id']}")] for s in content}
    ctx = _ctx(content=content, details=details)
    releases = await KaganeSource().search(
        SearchRequest(type="manga", query="Chainsaw Man", languages=["en"]), ctx
    )
    assert [u for u, _ in _series_url_calls(ctx)] == [f"{_SERIES}/s-en/books"]
    assert len(releases) == 1
    assert releases[0].language == "en"


@pytest.mark.parametrize(("n_wanted", "expected"), [(4, 4), (5, 5), (6, 5)])
@pytest.mark.asyncio
async def test_search_cap_still_applies_after_the_language_filter(
    n_wanted: int, expected: int
) -> None:
    """Boundary: the cap bounds the WANTED-language candidates (cap-1 / cap / cap+1)."""
    content = [_series(series_id="s-fr", title="Series fr", lang="fr")] + [
        _series(series_id=f"s{i}", title=f"Series {i}") for i in range(n_wanted)
    ]
    details = {s["series_id"]: [_book(book_id=f"b-{s['series_id']}")] for s in content}
    ctx = _ctx(content=content, details=details)
    await KaganeSource().search(
        SearchRequest(type="manga", query="series", languages=["en"]), ctx
    )
    called = [u for u, _ in _series_url_calls(ctx)]
    assert len(called) == expected
    assert f"{_SERIES}/s-fr/books" not in called


@pytest.mark.asyncio
async def test_search_single_books_page_sends_only_limit() -> None:
    """261101-plw: a series that fits one page → ONE /books GET, no ``before`` key."""
    ctx = _ctx(content=[_series(series_id="s1")], details={"s1": [_book(book_id="b1")]})
    releases = await KaganeSource().search(SearchRequest(type="manga", query="x"), ctx)
    calls = _series_url_calls(ctx)
    assert calls == [(f"{_SERIES}/s1/books", {"limit": 500})]
    assert releases[0].guid == "kagane:s1:ch-200:b1"
    assert releases[0].page_count == 12
    assert releases[0].votes == 856


@pytest.mark.asyncio
async def test_search_walks_books_cursor_via_before() -> None:
    """261101-plw: follow ``next_cursor`` through ``before`` until it is null."""
    b1 = _book(book_id="b1", chapter_no=1, sort_no=1.0)
    b2 = _book(book_id="b2", chapter_no=2, sort_no=2.0)
    b3 = _book(book_id="b3", chapter_no=3, sort_no=3.0)
    ctx = _ctx(
        content=[_series(series_id="s1")],
        pages={"s1": {None: ([b1, b2], "c1"), "c1": ([b3], None)}},
    )
    releases = await KaganeSource().search(SearchRequest(type="manga", query="x"), ctx)
    assert [p for _u, p in _series_url_calls(ctx)] == [
        {"limit": 500},
        {"limit": 500, "before": "c1"},
    ]
    assert [r.guid.rsplit(":", 1)[1] for r in releases] == ["b3", "b2", "b1"]


@pytest.mark.asyncio
async def test_search_books_cursor_loop_guard() -> None:
    """261101-plw: a repeated cursor (or an empty page) stops the walk — no hang."""
    repeat = _ctx(
        content=[_series(series_id="s1")],
        pages={"s1": {None: ([_book(book_id="b1")], "c1"), "c1": ([], "c1")}},
    )
    await KaganeSource().search(SearchRequest(type="manga", query="x"), repeat)
    assert len(_series_url_calls(repeat)) == 2
    same = _ctx(
        content=[_series(series_id="s1")],
        pages={
            "s1": {
                None: ([_book(book_id="b1")], "c1"),
                "c1": ([_book(book_id="b2", sort_no=201.0)], "c1"),
            }
        },
    )
    releases = await KaganeSource().search(SearchRequest(type="manga", query="x"), same)
    assert len(_series_url_calls(same)) == 2
    assert len(releases) == 2
