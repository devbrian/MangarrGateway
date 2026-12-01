"""Unit tests for ``MangaFireSource.recent`` — signed /api/v2/titles → newest chapter.

``GET /api/v2/titles?order[chapter_updated_at]=desc&limit=`` returns title-only rows
(``{data, meta}``; the hash title key is ``id``); ``recent`` fans out the per-title
chapter list (``GET /api/v2/titles/{id}/chapters``) under a bounded semaphore and mints
the NEWEST chapter DIRECT. The chapter id is always present, so there is no
``:DEFERRED``.

No network: the fake ``SourceContext`` is :class:`tests.test_mangafire_vrf.SignedApiCtx`
— every API call must carry a valid ``vrf`` from the site's (synthetic) request
interceptor and comes back AES-GCM encrypted like the live API
(mangafire-vrf-signer-missing). The ``_titles_body`` / ``_chapters_body`` builders and
``_FakeCtx`` here are shared by the search tests.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pytest

from manga_gateway.sources.mangafire import MangaFireSource
from tests.test_mangafire_vrf import SignedApiCtx

_GUID_RE = re.compile(r"^mangafire:[\w.-]+:ch-[\d.?]+:[a-z-]+:[\w.-]+$")


def _titles_body(titles: list[dict[str, Any]]) -> dict[str, Any]:
    """A ``/api/v2/titles`` response: ``{data:[{id,slug,title,…}], meta}``."""
    return {
        "data": titles,
        "meta": {"page": 1, "limit": len(titles), "has_more": False},
    }


def _chapters_body(
    chapters: list[dict[str, Any]],
    *,
    page: int = 1,
    last_page: int | None = 1,
    has_more: bool | None = None,
) -> dict[str, Any]:
    """A ``/api/v2/titles/{id}/chapters`` page (newest-first rows).

    ``last_page=None`` drops ``meta.last_page``/``total`` (the API omits them unless
    ``with_total=1`` is honoured) so only ``has_more`` drives pagination.
    """
    more = has_more if has_more is not None else (last_page or 1) > page
    meta: dict[str, Any] = {"page": page, "limit": 200, "has_more": more}
    if last_page is not None:
        meta.update({"total": len(chapters), "last_page": last_page})
    return {"data": chapters, "meta": meta}


class _FakeCtx(SignedApiCtx):
    """Routes the signed titles + chapters calls to canned (v2-shaped) bodies.

    ``chapter_pages`` maps title ``id`` → an ordered list of page bodies (one per page
    number, 1-indexed); a single-page series is a one-element list. ``titles_body``
    answers ``/titles``; ``chapters_body`` answers ``/chapters/{id}``.
    """

    def __init__(
        self,
        *,
        titles_body: dict[str, Any],
        chapter_pages: dict[str, list[dict[str, Any]]],
        chapters_body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(self._route)
        self._titles_body = titles_body
        self._chapter_pages = chapter_pages
        self._chapters_body = chapters_body or {}
        # (id, page) for every /titles/{id}/chapters GET — lets tests assert recent
        # never paginates past page 1 per title.
        self.chapter_page_gets: list[tuple[str, int]] = []

    def _route(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        m = re.fullmatch(r"/titles/([^/]+)/chapters", path)
        if m:
            hid = m.group(1)
            pages = self._chapter_pages.get(hid, [_chapters_body([])])
            page = int(params.get("page", "1"))
            self.chapter_page_gets.append((hid, page))
            return pages[min(page - 1, len(pages) - 1)]
        if path.startswith("/chapters/"):
            return self._chapters_body
        if path == "/titles":
            return self._titles_body
        raise AssertionError(f"unexpected API path {path!r}")

    @property
    def chapter_calls(self) -> list[tuple[str, dict[str, str]]]:
        return [c for c in self.api_calls if c[0].endswith("/chapters")]

    async def cached_resolve(self, key: Any, fetch_fn: Any) -> Any:
        return await fetch_fn()

    async def cached_enumerate(self, key: Any, fetch_fn: Any) -> Any:
        return await fetch_fn()

    def cached_resolve_key(
        self, normalized_query: str, languages: list[str], *, extra: object = None
    ) -> tuple[Any, ...]:
        return ("mangafire", normalized_query, tuple(sorted(languages)))

    def cached_enumerate_key(
        self, hid: str, languages: list[str], *, extra: object = None
    ) -> tuple[Any, ...]:
        return ("mangafire", hid, tuple(sorted(languages)))


@pytest.mark.asyncio
async def test_recent_mints_direct_newest_chapter_per_title() -> None:
    titles = [
        {"id": "kw9j9", "slug": "blue-lock", "title": "Blue Lock"},
        {"id": "abc12", "slug": "one-piece", "title": "One Piece"},
    ]
    chapter_pages = {
        "kw9j9": [
            _chapters_body(
                [
                    {"id": "z5orjwq", "number": 346.2, "created_at": 1757308339},
                    {"id": "0wdxdye", "number": 346.1, "created_at": 1757208339},
                ]
            )
        ],
        "abc12": [_chapters_body([{"id": "q1w2e3r", "number": 1120, "created_at": 1}])],
    }
    ctx = _FakeCtx(titles_body=_titles_body(titles), chapter_pages=chapter_pages)
    releases = await MangaFireSource().recent(
        languages=None,
        limit=50,
        since=None,
        ctx=ctx,  # type: ignore[arg-type]
    )

    assert len(releases) == 2
    by_title = {r.manga_title: r for r in releases}
    # Newest chapter (the first/newest-first row) is the DIRECT mint.
    assert by_title["Blue Lock"].chapter_number == Decimal("346.2")
    assert by_title["One Piece"].chapter_number == Decimal("1120")
    # v2 ``created_at`` (unix seconds) becomes the publish date.
    assert by_title["Blue Lock"].publish_date == "2025-09-08T05:12:19+00:00"
    resolved: dict[str, str] = {}
    for rel in releases:
        assert _GUID_RE.match(rel.guid), rel.guid
        assert rel.download_handle
        assert ":" not in rel.download_handle  # opaque, not a structured composite
        record = await ctx.handle_store.resolve(rel.download_handle)
        assert record is not None
        resolved[rel.manga_title or ""] = record.chapter_id
        assert rel.language == "en"
    # The resolve unit is the v2 chapter id (the /chapters/{id} key).
    assert resolved == {"Blue Lock": "z5orjwq", "One Piece": "q1w2e3r"}
    # The recent feed used the required order[...] bracket param (the fake 403s any
    # call whose vrf the synthetic interceptor did not sign over exactly this query).
    recent_call = ("/titles", {"order[chapter_updated_at]": "desc", "limit": "20"})
    assert recent_call in ctx.api_calls


@pytest.mark.asyncio
async def test_recent_chapter_page_request_shape() -> None:
    """Page 1, ``limit=200`` (the API cap; 201 → 422), language-scoped, with_total."""
    ctx = _FakeCtx(
        titles_body=_titles_body([{"id": "kw9j9", "title": "Blue Lock"}]),
        chapter_pages={"kw9j9": [_chapters_body([{"id": "a", "number": 1}])]},
    )
    await MangaFireSource().recent(
        languages=["fr"],
        limit=5,
        since=None,
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert ctx.chapter_calls == [
        (
            "/titles/kw9j9/chapters",
            {"language": "fr", "limit": "200", "page": "1", "with_total": "1"},
        )
    ]


@pytest.mark.asyncio
async def test_recent_skips_title_with_empty_chapter_list() -> None:
    titles = [
        {"id": "kw9j9", "title": "Blue Lock"},
        {"id": "zzz00", "title": "Empty Title"},
    ]
    chapter_pages = {
        "kw9j9": [_chapters_body([{"id": "a1", "number": 1, "created_at": 1}])],
        "zzz00": [_chapters_body([])],  # no chapters → skipped, never crashes the poll
    }
    ctx = _FakeCtx(titles_body=_titles_body(titles), chapter_pages=chapter_pages)
    releases = await MangaFireSource().recent(
        languages=["en"],
        limit=50,
        since=None,
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert [r.manga_title for r in releases] == ["Blue Lock"]


@pytest.mark.asyncio
async def test_recent_bounds_fanout_by_limit() -> None:
    titles = [{"id": f"h{i}", "title": f"Title {i}"} for i in range(5)]
    chapter_pages = {
        f"h{i}": [_chapters_body([{"id": f"c{i}", "number": 1, "created_at": 1}])]
        for i in range(5)
    }
    ctx = _FakeCtx(titles_body=_titles_body(titles), chapter_pages=chapter_pages)
    releases = await MangaFireSource().recent(
        languages=None,
        limit=2,
        since=None,
        ctx=ctx,  # type: ignore[arg-type]
    )
    # limit=2 bounds the per-title fan-out → at most 2 chapter-list GETs + 2 releases.
    assert len(releases) == 2
    assert len(ctx.chapter_calls) == 2


@pytest.mark.asyncio
async def test_recent_fetches_only_page_1_per_title() -> None:
    """Recent must read ONLY page 1 per title — never paginate the full history.

    The newest chapter is page-1 row 0 (newest-first), so even a multi-page series
    (``last_page=3`` here) must produce exactly one chapters GET, at ``page=1``.
    """
    titles = [{"id": "l33", "title": "Naruto"}]
    # A 3-page series: if recent paginated (like search's _chapter_list) it would GET
    # pages 1, 2 AND 3. Page 1's row 0 (number 700) is the newest and all recent needs.
    chapter_pages = {
        "l33": [
            _chapters_body(
                [{"id": "n700", "number": 700, "created_at": 1757308339}],
                page=1,
                last_page=3,
            ),
            _chapters_body(
                [{"id": "n400", "number": 400, "created_at": 2}], page=2, last_page=3
            ),
            _chapters_body(
                [{"id": "n1", "number": 1, "created_at": 3}], page=3, last_page=3
            ),
        ]
    }
    ctx = _FakeCtx(titles_body=_titles_body(titles), chapter_pages=chapter_pages)
    releases = await MangaFireSource().recent(
        languages=None,
        limit=10,
        since=None,
        ctx=ctx,  # type: ignore[arg-type]
    )
    # Exactly one chapters GET, and it was page 1 — pages 2/3 never fetched.
    assert ctx.chapter_page_gets == [("l33", 1)]
    # The minted release is the newest chapter (page-1 row 0), not a later page.
    assert len(releases) == 1
    assert releases[0].chapter_number == Decimal("700")
