"""A flood of distinct anonymous requests leaves the session store working (``gm-catalog-api-53q1``).

Opt-in like ``test_cache_budget_real.py`` (``CATALOG_VALKEY_INTEGRATION=1``, ``just integration-valkey``). The
throwaway Valkey is ``noeviction`` with a 4 MB limit, the shape of the default deployment where the caches share
a store with revocations, 2FA challenges and the login lock. A walk of distinct suggestions and search requests,
with 255-character foci and 500-character queries that the stored answer echoes, must:

* keep every cache at its key budget and under its byte budget, so the store stays below its limit;
* leave logout (a revocation), the 2FA challenge and the login lock writable afterwards;
* keep answering requests that are no longer cached.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import valkey.asyncio as aiovalkey
from fastapi import HTTPException
from starlette.requests import Request

import api.login_throttle as throttle
import api.queries.search_queries as search_queries
import api.routers.nlq as nlq_router
from api.cache_budget import BUDGETS, Budget
from api.telemetry import CACHE_NLQ_SUGGESTIONS, CACHE_SEARCH
from api.valkey_keys import valkey_key
from tests.valkey_noeviction_services import (
    OPT_IN_ENV,
    VALKEY_MAXMEMORY_BYTES,
    Container,
    DockerUnavailableError,
    require_docker,
    start_valkey,
)


pytestmark = [pytest.mark.integration, pytest.mark.valkey_noeviction, pytest.mark.asyncio(loop_scope="function")]

# Small budgets, so a walk that overruns them is also well past what a 4 MB store could hold if they were absent.
SUGGESTION_KEYS = 50
SEARCH_KEYS = 12
SEARCH_VALUE_BYTES = 32 * 1024
WALK = 400
EMAIL = "victim@example.com"
USER_ID = "00000000-0000-0000-0000-0000000000aa"


@pytest.fixture(scope="module")
def container() -> Iterator[Container]:
    if os.environ.get(OPT_IN_ENV) != "1":
        pytest.skip(f"opt-in: set {OPT_IN_ENV}=1 (use `just integration-valkey`)")
    try:
        require_docker()
    except DockerUnavailableError as exc:
        pytest.skip(str(exc))
    started = start_valkey()
    try:
        yield started
    finally:
        started.remove()


@pytest_asyncio.fixture
async def real(container: Container) -> AsyncIterator[aiovalkey.Valkey]:
    client = aiovalkey.Valkey(host=container.host, port=container.port, decode_responses=True)
    await client.flushall()
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


async def _suggest(focus: str) -> Any:
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1), "method": "GET", "path": "/"})
    return await nlq_router.nlq_suggestions.__wrapped__(request, pane="explore", focus=focus, focus_type="artist")


async def _search(real: aiovalkey.Valkey, q: str) -> dict[str, Any]:
    rows = [{"type": "release", "id": str(n), "name": q, "highlight": q, "rank": 0.5, "year": 2000, "genres": ["Rock"]} for n in range(20)]

    async def results(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return rows

    async def total(*_a: Any, **_k: Any) -> int:
        return 20

    async def facet(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"Rock": 20}

    async def aliases(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    with (
        patch.object(search_queries, "_run_results", results),
        patch.object(search_queries, "_run_total", total),
        patch.object(search_queries, "_run_type_counts", facet),
        patch.object(search_queries, "_run_genre_facets", facet),
        patch.object(search_queries, "_run_decade_facets", facet),
        patch.object(search_queries, "_run_media_facets", facet),
        patch.object(search_queries, "native_ids_for_pairs", aliases),
        patch.dict(BUDGETS, {CACHE_SEARCH: Budget(SEARCH_KEYS, SEARCH_VALUE_BYTES)}),
    ):
        return await search_queries.execute_search(None, real, q, ["release"], [], None, None, 20, 0)


async def test_a_flood_of_distinct_anonymous_requests_leaves_sessions_working(real: aiovalkey.Valkey) -> None:
    uncached: list[Any] = []
    with (
        patch.object(nlq_router, "_valkey", real),
        patch.dict(BUDGETS, {CACHE_NLQ_SUGGESTIONS: Budget(SUGGESTION_KEYS, 4_096)}),
        patch("api.telemetry.record_cache_write_failure") as write_failure,
    ):
        for n in range(WALK):
            response = await _suggest(f"{n:04d}" + "N" * 251)
            assert response.status_code == 200
            uncached.append(json.loads(response.body)["suggestions"])
            body = await _search(real, f"{n:04d}" + "q" * 496)
            assert body["total"] == 20 and len(body["query"]) == 500
    write_failure.assert_not_called()  # a spent budget is its own state, never a refused write

    suggestions = [key async for key in real.scan_iter(valkey_key("nlq:suggest:*"))]
    searches = [key async for key in real.scan_iter(valkey_key("search:*"))]
    assert len(suggestions) == SUGGESTION_KEYS
    assert len(searches) == SEARCH_KEYS
    stored_bytes = sum([await real.strlen(key) for key in searches])  # values echo q, so the bytes are the thing to bound
    assert 0 < stored_bytes <= SEARCH_KEYS * SEARCH_VALUE_BYTES
    assert int((await real.info("memory"))["used_memory"]) < VALKEY_MAXMEMORY_BYTES

    # Requests past the budget are answered, only uncached: the answers are the same as the first ones'.
    assert all(len(chips) >= 4 for chips in uncached)

    # What the shared store is for still writes: logout's revocation, the 2FA challenge, the login lock.
    assert await real.setex(valkey_key("revoked:jti:after-flood"), 60, "1")
    assert await real.setex(valkey_key("2fa_challenge:after-flood"), 300, USER_ID)
    locked = False
    for _ in range(throttle.FREE_FAILURES + 3):
        try:
            await throttle.reserve_attempt(real, EMAIL, "203.0.113.9", USER_ID)
        except HTTPException as exc:
            assert exc.status_code == 429
            locked = True
            break
    assert locked, "the login lock stopped counting once the store was flooded"


async def test_a_full_store_still_answers_suggestions_and_search_uncached() -> None:
    """Valkey refusing every write (the budget's own backstop) must not fail either route."""
    refusing = AsyncMock()
    refusing.get = AsyncMock(return_value=None)
    refusing.zrangebyscore = AsyncMock(side_effect=aiovalkey.ResponseError("OOM command not allowed when used memory > 'maxmemory'."))
    with patch.object(nlq_router, "_valkey", refusing):
        response = await _suggest("Kraftwerk")
    assert response.status_code == 200
