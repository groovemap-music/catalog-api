"""Search, similar-artist and network cache slots against the real key budget (gm-catalog-api-5w36)."""

from __future__ import annotations

from itertools import combinations
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis as fake_store
import pytest

from api import cache_budget
from api.cache import RecommendCache
from api.queries import search_queries
from api.queries.search_queries import MAX_SEARCH_OFFSET, _search_page_is_cacheable, execute_search
from api.telemetry import CACHE_RECOMMEND, CACHE_SEARCH


_ROW = {"type": "artist", "id": "1", "name": "Blue Note", "rank": 0.9, "highlight": "Blue", "year": None, "genres": None}
_TYPES = ("artist", "label", "master", "release")
_TYPE_SETS = [list(c) for n in range(1, 5) for c in combinations(_TYPES, n)]


def _store() -> fake_store.FakeAsyncValkey:
    return fake_store.FakeAsyncValkey(decode_responses=True)


async def _search(valkey: Any, q: str, types: list[str], limit: int, offset: int, *, total: int, rows: int = 1, **filters: Any) -> dict[str, Any]:
    with (
        patch.object(search_queries, "_run_results", new=AsyncMock(return_value=[_ROW] * rows)),
        patch.object(search_queries, "_run_total", new=AsyncMock(return_value=total)),
        patch.object(search_queries, "_run_type_counts", new=AsyncMock(return_value={})),
        patch.object(search_queries, "_run_decade_facets", new=AsyncMock(return_value=[])),
        patch.object(search_queries, "_run_genre_facets", new=AsyncMock(return_value=[])),
        patch.object(search_queries, "_run_media_facets", new=AsyncMock(return_value=[])),
        patch.object(search_queries, "native_ids_for_pairs", new=AsyncMock(return_value={})),
    ):
        return await execute_search(MagicMock(), valkey, q, types, filters.get("genres", []), None, None, limit, offset)


def test_only_client_page_sizes_on_early_boundaries_are_cacheable() -> None:
    assert _search_page_is_cacheable(20, 0)
    assert _search_page_is_cacheable(20, 40)
    assert _search_page_is_cacheable(8, 0)
    assert not _search_page_is_cacheable(20, 60)  # the fourth page
    assert not _search_page_is_cacheable(20, 5)  # off a boundary
    assert not _search_page_is_cacheable(100, 0)  # not a size a client sends
    assert not _search_page_is_cacheable(7, 0)


@pytest.mark.asyncio
async def test_has_more_is_false_when_the_next_page_would_pass_the_offset_cap() -> None:
    last = MAX_SEARCH_OFFSET - 20
    body = await _search(None, "blue", ["artist"], 20, last, total=100_000, rows=20)
    assert body["pagination"]["has_more"] is True
    body = await _search(None, "blue", ["artist"], 20, MAX_SEARCH_OFFSET, total=100_000, rows=20)
    assert body["pagination"]["has_more"] is False
    assert body["total"] == 100_000


@pytest.mark.asyncio
@patch.object(search_queries, "logger", MagicMock())
async def test_walking_one_popular_query_holds_a_bounded_share_and_leaves_a_heavier_entry() -> None:
    valkey = _store()
    heavy = await _search(valkey, "heavy", ["artist"], 20, 0, total=1_000_000)
    assert heavy["total"] == 1_000_000
    for types in _TYPE_SETS:
        for limit in (1, 7, 8, 20, 21, 100):
            for offset in {*range(0, 70), *range(0, MAX_SEARCH_OFFSET + 1, limit)[:70], MAX_SEARCH_OFFSET}:
                await _search(valkey, "popular", types, limit, offset, total=50_000)
    held = await valkey.zcard(cache_budget.index_key(CACHE_SEARCH)) - 1
    # 6 pages (3 of each client size) for each of the 15 sets of types.
    assert held <= 6 * len(_TYPE_SETS) == 90
    assert held <= cache_budget.budget_for(CACHE_SEARCH).max_keys * 0.12
    assert await valkey.zscore(cache_budget.cost_key(CACHE_SEARCH), search_queries.cache_key("heavy", ["artist"], [], None, None, 20, 0)) == 1_000_000


@pytest.mark.asyncio
async def test_a_filtered_page_weighs_less_than_the_same_unfiltered_page() -> None:
    valkey = _store()
    await _search(valkey, "blue", ["artist"], 20, 0, total=4_000)
    await _search(valkey, "blue", ["artist"], 20, 0, total=4_000, genres=["Jazz"])
    costs = cache_budget.cost_key(CACHE_SEARCH)
    scores = sorted(score for _, score in await valkey.zrange(costs, 0, -1, withscores=True))
    assert scores == [1_000, 4_000]


@pytest.mark.asyncio
async def test_a_run_of_cheap_artists_leaves_a_heavy_one_cached() -> None:
    valkey = _store()
    cache = RecommendCache(valkey, cache=CACHE_RECOMMEND)
    slots = cache_budget.budget_for(CACHE_RECOMMEND).max_keys
    for n in range(slots):
        await cache.set_within_budget(f"cheap:{n}", {"n": n}, ttl=60, cost=3)
    await cache.set_within_budget("heavy", {"n": 0}, ttl=60, cost=5_000)
    for n in range(slots, slots * 2):
        await cache.set_within_budget(f"cheap:{n}", {"n": n}, ttl=60, cost=3)
    assert await valkey.exists("heavy") == 1
    assert await valkey.zcard(cache_budget.index_key(CACHE_RECOMMEND)) <= slots
