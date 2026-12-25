"""Every model-supplied ``limit``/``offset`` is clamped before it reaches a query (gm-catalog-api-dayl).

The model writes tool input from the caller's question, and the runner calls the query layer
in-process, past the ``Query(ge=, le=)`` bounds of the matching HTTP route. Before this fix a caller
could ask for "the top 10 million collaborators" and the value went straight through.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from api.nlq.tools import (
    MAX_SEARCH_OFFSET,
    NLQToolRunner,
    bounded_int,
    get_authenticated_tool_schemas,
    get_public_tool_schemas,
)


HUGE = 10_000_000

# tool name: (default, the matching HTTP route's ceiling)
BOUNDS = {
    "search": (10, 100),
    "autocomplete": (10, 50),
    "get_collaborators": (20, 100),
    "get_similar_artists": (20, 50),
    "get_collection_gaps": (50, 200),
    "get_taste_blindspots": (5, 20),
}


def _runner() -> NLQToolRunner:
    return NLQToolRunner(neo4j_driver=object(), pg_pool=object(), valkey=object())


async def _limit_reaching_the_query(tool: str, params: dict[str, Any]) -> Any:
    """Run ``tool`` with its query function mocked, and return the ``limit`` that function received."""
    runner = _runner()
    if tool == "search":
        with patch("common.agent_tools.search", new=AsyncMock(return_value={"results": []})) as fn:
            await runner.execute(tool, {"q": "x", **params})
        return fn.await_args.kwargs["limit"]
    if tool == "autocomplete":
        handler = AsyncMock(return_value=[])
        with patch.dict("api.queries.neo4j_queries.AUTOCOMPLETE_DISPATCH", {"artist": handler}):
            await runner.execute(tool, {"type": "artist", "query": "kra", **params})
        return handler.await_args.args[2]
    if tool == "get_collaborators":
        with patch("common.agent_tools.get_collaborators", new=AsyncMock(return_value={})) as fn:
            await runner.execute(tool, {"artist_id": "1", **params})
        return fn.await_args.kwargs["limit"]
    if tool == "get_similar_artists":
        with (
            patch("api.queries.recommend_queries.get_artist_profile", new=AsyncMock(return_value={})),
            patch("api.queries.recommend_queries.get_candidate_artists", new=AsyncMock(return_value=[])),
            patch("api.queries.recommend_queries.compute_similar_artists", return_value=[]) as fn,
        ):
            await runner.execute(tool, {"artist_id": "1", **params})
        return fn.call_args.kwargs["limit"]
    if tool == "get_collection_gaps":
        with patch("api.queries.gap_queries.get_label_gaps", new=AsyncMock(return_value=([], 0))) as fn:
            await runner.execute(tool, {"entity_type": "label", "entity_id": "1", **params}, user_id="u1")
        return fn.await_args.kwargs["limit"]
    if tool == "get_taste_blindspots":
        with patch("api.queries.taste_queries.get_blind_spots", new=AsyncMock(return_value=[])) as fn:
            await runner.execute(tool, params, user_id="u1")
        return fn.await_args.kwargs["limit"]
    raise AssertionError(tool)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(BOUNDS))
async def test_a_huge_limit_is_clamped_to_the_routes_ceiling(tool: str) -> None:
    assert await _limit_reaching_the_query(tool, {"limit": HUGE}) == BOUNDS[tool][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(BOUNDS))
async def test_a_zero_or_negative_limit_is_raised_to_one(tool: str) -> None:
    assert await _limit_reaching_the_query(tool, {"limit": -5}) == 1
    assert await _limit_reaching_the_query(tool, {"limit": 0}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(BOUNDS))
@pytest.mark.parametrize("junk", ["lots", None, True, [3], {"n": 3}, float("inf")])
async def test_a_missing_or_non_numeric_limit_takes_the_default(tool: str, junk: Any) -> None:
    assert await _limit_reaching_the_query(tool, {"limit": junk}) == BOUNDS[tool][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(BOUNDS))
async def test_an_in_range_limit_passes_through_as_an_int(tool: str) -> None:
    assert await _limit_reaching_the_query(tool, {"limit": "3"}) == 3
    assert await _limit_reaching_the_query(tool, {}) == BOUNDS[tool][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("offset", "expected"), [(HUGE, MAX_SEARCH_OFFSET), (-10, 0), ("40", 40), ("x", 0), (None, 0)])
async def test_search_offset_is_clamped(offset: Any, expected: int) -> None:
    with patch("common.agent_tools.search", new=AsyncMock(return_value={"results": []})) as fn:
        await _runner().execute("search", {"q": "x", "offset": offset})
    assert fn.await_args.kwargs["offset"] == expected


def test_each_limit_schema_tells_the_model_the_bounds_the_runner_enforces() -> None:
    schemas = {s["name"]: s for s in [*get_public_tool_schemas(), *get_authenticated_tool_schemas()]}
    for tool, (default, ceiling) in BOUNDS.items():
        limit = schemas[tool]["input_schema"]["properties"]["limit"]
        assert (limit["type"], limit["minimum"], limit["maximum"]) == ("integer", 1, ceiling), tool
        assert f"default: {default}" in limit["description"], tool
    offset = schemas["search"]["input_schema"]["properties"]["offset"]
    assert (offset["minimum"], offset["maximum"]) == (0, MAX_SEARCH_OFFSET)


def test_every_limit_in_a_tool_schema_has_a_bound() -> None:
    """A new tool with a ``limit`` must be added to the bounds table, or this fails."""
    for schema in [*get_public_tool_schemas(), *get_authenticated_tool_schemas()]:
        properties = schema["input_schema"].get("properties", {})
        if "limit" in properties:
            assert schema["name"] in BOUNDS, schema["name"]
            assert "maximum" in properties["limit"], schema["name"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(5, 5), ("7", 7), (3.9, 3), (HUGE, 10), (-1, 1), (True, 4), (None, 4), ("", 4), (float("nan"), 4), (float("inf"), 4)],
)
def test_bounded_int(value: Any, expected: int) -> None:
    assert bounded_int(value, 4, minimum=1, maximum=10) == expected
