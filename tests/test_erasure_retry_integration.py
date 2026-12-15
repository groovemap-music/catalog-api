"""Engine-backed proof that an erasure the graph could not finish is recorded open, then finished.

The scenario from the ship-readiness finding: Neo4j unreachable when the account holder asks for
erasure. The relational half commits, the graph step fails, and the caller can never ask again.
Against the real schema this drives the endpoint handler with a real Neo4j driver pointed at a
port nothing listens on, reads the `activity.erasures` row back (`completed_at` NULL, the owed
step and the failure in `notes`), then runs the retry with the graph restored and checks the
`User` node is deleted and the row is complete, with the account id scrubbed from it.

The JSONB `notes` read-back, the `id = ANY(%s::uuid[])` exclusion and `FOR UPDATE SKIP LOCKED`
are the server's to accept, which is why this runs against the container rather than a fake.
The restored graph and Valkey are stand-ins that record what they are asked to delete: the
Cypher and the cache sweep are pinned by the unit tests, and what this proves is the record.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from common import AsyncResilientNeo4jDriver

import api.activity as activity
import api.routers.activity as activity_router
from api.auth import _hash_password
from api.models import ErasureRequest
from tests.test_real_databases import TEST_USER_ID, postgres_pool


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from common import AsyncPostgreSQLPool


__all__ = ["postgres_pool"]

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PASSWORD = "integration-erasure-password"

_RESET = "TRUNCATE activity.events, activity.impressions, activity.event_idempotency, activity.erasures"


def _clean_valkey() -> AsyncMock:
    """A cache that deletes what it is asked to and has nothing left when scanned."""
    valkey = AsyncMock()
    valkey.scan = AsyncMock(return_value=(0, []))
    return valkey


@pytest_asyncio.fixture
async def pool(postgres_pool: AsyncPostgreSQLPool) -> AsyncIterator[AsyncPostgreSQLPool]:
    async with postgres_pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute(_RESET)
        await cursor.execute("UPDATE users SET hashed_password = %s WHERE id = %s", (_hash_password(PASSWORD), TEST_USER_ID))
    activity.configure(postgres_pool)
    try:
        yield postgres_pool
    finally:
        activity.forget_subject(str(TEST_USER_ID))
        activity.configure(None)
        activity_router.configure(None)
        async with postgres_pool.connection() as conn, conn.cursor() as cursor:
            await cursor.execute(_RESET)


class _RestoredGraph:
    """A graph that is reachable again: it records each statement the retry runs."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, dict[str, Any]]] = []

    def session(self) -> _RestoredGraph:
        return self

    async def __aenter__(self) -> _RestoredGraph:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def run(self, cypher: str, **params: Any) -> None:
        self.ran.append((cypher, params))


async def _erasure_rows(pool: AsyncPostgreSQLPool) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT id, completed_at, notes FROM activity.erasures ORDER BY requested_at")
        return list(await cursor.fetchall())


async def test_an_erasure_the_graph_could_not_finish_is_recorded_open_and_the_retry_finishes_it(pool: AsyncPostgreSQLPool) -> None:
    # Nothing listens on port 1, so every graph call fails to connect, as in the evidence.
    unreachable = AsyncResilientNeo4jDriver(uri="bolt://127.0.0.1:1", auth=("neo4j", "unused"), max_retries=1)
    activity_router.configure(pool, _clean_valkey(), unreachable)
    try:
        response = await activity_router.request_erasure(ErasureRequest(password=PASSWORD), {"sub": str(TEST_USER_ID)})
    finally:
        await unreachable.close()

    assert response.status_code == 202
    [failure] = json.loads(response.body)["incomplete"]
    assert failure.startswith("Neo4j deletion failed")

    [(erasure_id, completed_at, notes)] = await _erasure_rows(pool)
    assert completed_at is None, "an erasure the graph still holds is not recorded complete"
    assert notes == {"user_id": str(TEST_USER_ID), "pending": ["neo4j"], "incomplete": [failure], "attempts": 1}

    # The graph is back. The retry finishes the owed step and nothing else.
    graph, valkey = _RestoredGraph(), _clean_valkey()
    activity_router.configure(pool, valkey, graph)
    outcomes = await activity_router.retry_pending_erasures()

    assert outcomes == [{"erasure_id": str(erasure_id), "completed": True, "incomplete": [], "attempts": 2}]
    assert graph.ran == [("MATCH (u:User {id: $user_id}) DETACH DELETE u", {"user_id": str(TEST_USER_ID)})]
    assert valkey.delete.await_count == 0, "the cache step had already cleared"
    [(_, completed_at, notes)] = await _erasure_rows(pool)
    assert completed_at is not None
    assert notes == {"pending": [], "incomplete": [], "attempts": 2}, "the account id goes once nothing is owed"

    assert await activity_router.retry_pending_erasures() == [], "a finished erasure is not taken again"


async def test_two_retry_passes_at_once_never_take_the_same_erasure(pool: AsyncPostgreSQLPool) -> None:
    """SKIP LOCKED: while one pass holds a row, a second pass does not see it."""
    subject_id = await activity.subject_for(str(TEST_USER_ID))
    assert subject_id is not None
    activity_router.configure(pool, _clean_valkey(), None)
    await activity_router._erase_postgres(str(TEST_USER_ID), subject_id, datetime.now(UTC))
    activity.forget_subject(str(TEST_USER_ID))

    second_pass: list[list[dict[str, Any]]] = []

    async def neo4j_step_that_races(_user_id: str) -> str | None:
        # While the first pass holds the row's lock, a whole second pass runs and finds nothing.
        second_pass.append(await activity_router.retry_pending_erasures())
        return None

    original = activity_router._erase_neo4j
    activity_router._erase_neo4j = neo4j_step_that_races  # type: ignore[assignment]
    try:
        [outcome] = await activity_router.retry_pending_erasures()
    finally:
        activity_router._erase_neo4j = original  # type: ignore[assignment]

    assert outcome["completed"] is True
    assert second_pass == [[]]
