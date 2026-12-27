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
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from common import AsyncResilientNeo4jDriver

import api.activity as activity
import api.nlq.budget as budget
import api.routers.activity as activity_router
from api.auth import _hash_password
from api.models import ErasureRequest
from tests.test_real_databases import TEST_USER_EMAIL, TEST_USER_ID, postgres_pool


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from common import AsyncPostgreSQLPool


__all__ = ["postgres_pool"]

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PASSWORD = "integration-erasure-password"

_RESET = "TRUNCATE activity.events, activity.impressions, activity.event_idempotency, activity.erasures, activity.consent_grants"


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


# --- the account's address, consent and question budget leave with it (gm-catalog-api-j7jt) ---------------------

_OTHER_EMAIL = "someone-else@catalog-api.invalid"
_SEED_OTHER = "INSERT INTO users (id, email, hashed_password, is_active) VALUES (%s, %s, 'x', TRUE) ON CONFLICT (id) DO NOTHING"
_AUDIT = "INSERT INTO admin_audit_log (admin_id, action, target, details) VALUES (%s, %s, %s, %s::jsonb)"
_CONSENT = "INSERT INTO activity.consent_grants (user_id, purpose) VALUES (%s, %s)"


class _FailingBudgetDelete:
    """A Valkey whose delete fails until told otherwise: the per-user budget key is the step that cannot finish."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.broken = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def delete(self, *keys: str) -> int:
        if self.broken:
            raise ConnectionError("valkey went away")
        return int(await self._inner.delete(*keys))


async def _fake_valkey() -> Any:
    import fakeredis

    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def _text_hits(pool: AsyncPostgreSQLPool, needle: str) -> set[str]:
    """Every ``table.column`` of the public and activity schemas whose text contains ``needle``, any case."""
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute(
            "SELECT table_schema, table_name, column_name FROM information_schema.columns c "
            "WHERE table_schema IN ('public', 'activity') "
            "AND table_name IN (SELECT table_name FROM information_schema.tables WHERE table_schema = c.table_schema AND table_type = 'BASE TABLE')"
        )
        columns = list(await cursor.fetchall())
        hits: set[str] = set()
        for schema, table, column in columns:
            await cursor.execute(
                f'SELECT 1 FROM "{schema}"."{table}" WHERE "{column}"::text ILIKE %s LIMIT 1',  # noqa: S608 - identifiers come from the catalog
                (f"%{needle}%",),
            )
            if await cursor.fetchone():
                hits.add(f"{table}.{column}")
        return hits


async def test_an_erasure_removes_the_address_consent_and_budget_key_and_only_this_accounts(pool: AsyncPostgreSQLPool) -> None:
    other = uuid.UUID("00000000-0000-0000-0000-000000000077")
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute(_SEED_OTHER, (other, _OTHER_EMAIL))
        await cursor.execute("TRUNCATE admin_audit_log, activity.consent_grants")
        # Written before the fix, by sign-in's own spelling and by an operator's padded, upper-case one.
        await cursor.execute(_AUDIT, (TEST_USER_ID, "admin.login", TEST_USER_EMAIL, '{"success": false}'))
        await cursor.execute(_AUDIT, (TEST_USER_ID, "admin.login", f"  {TEST_USER_EMAIL.upper()} ", None))
        # Written since: the account id.
        await cursor.execute(_AUDIT, (TEST_USER_ID, "admin.login", str(TEST_USER_ID), '{"success": false}'))
        # Another account's rows, one of which merely mentions the first account's local part.
        await cursor.execute(_AUDIT, (other, "admin.login", _OTHER_EMAIL, '{"success": false}'))
        await cursor.execute(_AUDIT, (other, "dlq.purge", "integration-queue", None))
        await cursor.execute(_CONSENT, (TEST_USER_ID, "product_analytics"))
        await cursor.execute(_CONSENT, (TEST_USER_ID, "model_training"))
        await cursor.execute(_CONSENT, (other, "product_analytics"))

    inner = await _fake_valkey()
    mine, theirs = budget.user_counter_keys(str(TEST_USER_ID)), budget.user_counter_keys(str(other))
    for key in (*mine, *theirs, "nlq-budget:all-callers"):
        await inner.set(key, "3")
    valkey = _FailingBudgetDelete(inner)
    activity_router.configure(pool, valkey, _RestoredGraph())

    response = await activity_router.request_erasure(ErasureRequest(password=PASSWORD), {"sub": str(TEST_USER_ID)})

    # The one step that failed is reported, and the erasure stays open and retryable.
    [failure] = json.loads(response.body)["incomplete"]
    assert failure.startswith("Valkey deletion failed")
    [(_, completed_at, notes)] = await _erasure_rows(pool)
    assert completed_at is None
    assert notes["pending"] == ["valkey"]
    assert all([await inner.exists(key) for key in mine]), "the budget keys are still there while the step is owed"

    # The relational half is already done: address and consent are gone, in the same transaction as the erasure.
    assert not await _text_hits(pool, TEST_USER_EMAIL)
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT count(*) FROM activity.consent_grants WHERE user_id = %s", (TEST_USER_ID,))
        assert (await cursor.fetchone())[0] == 0
        await cursor.execute("SELECT action, target, details FROM admin_audit_log WHERE admin_id = %s ORDER BY created_at, id", (TEST_USER_ID,))
        rows = await cursor.fetchall()
    assert [(action, target) for action, target, _ in rows] == [
        ("admin.login", "erased-account"),
        ("admin.login", "erased-account"),
        ("admin.login", str(TEST_USER_ID)),
    ], "every row and its action stay; only the address is gone"
    assert rows[0][2] == {"success": False, "target_erased": True}
    assert rows[1][2] == {"target_erased": True}

    # Retrying while the store is still down changes nothing and fails the same way; once it is back it finishes.
    assert (await activity_router.retry_pending_erasures())[0]["completed"] is False
    valkey.broken = False
    [outcome] = await activity_router.retry_pending_erasures()
    assert outcome["completed"] is True
    [(_, completed_at, _)] = await _erasure_rows(pool)
    assert completed_at is not None
    assert not [key for key in mine if await inner.exists(key)]

    # Another account is untouched: its audit rows, consent and budget keys.
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT action, target FROM admin_audit_log WHERE admin_id = %s ORDER BY action", (other,))
        assert await cursor.fetchall() == [("admin.login", _OTHER_EMAIL), ("dlq.purge", "integration-queue")]
        await cursor.execute("SELECT count(*) FROM activity.consent_grants WHERE user_id = %s", (other,))
        assert (await cursor.fetchone())[0] == 1
    assert all([await inner.exists(key) for key in theirs]), "another account's budget keys stay"
    assert await inner.exists("nlq-budget:all-callers"), "the all-callers count stays"

    # Nothing anywhere names the address; the id survives only where it must (docs/identity-and-activity.md).
    assert not await _text_hits(pool, TEST_USER_EMAIL)
    assert await _text_hits(pool, str(TEST_USER_ID)) == {"users.id", "users.email", "admin_audit_log.admin_id", "admin_audit_log.target"}
    async for key in inner.scan_iter(match="*"):
        # The one key that names the id on purpose: the session-revocation marker, which expires with the longest token.
        assert str(TEST_USER_ID) not in key or key.startswith("password_changed:")
        assert TEST_USER_EMAIL not in key.lower()

    # Running it again is safe: nothing is owed, so nothing runs.
    assert await activity_router.retry_pending_erasures() == []


async def test_a_grant_cannot_outlive_an_erasure(pool: AsyncPostgreSQLPool) -> None:
    """A grant that reaches the database after the soft-erase writes nothing; one that got there first is deleted."""
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("TRUNCATE activity.consent_grants")
    activity_router.configure(pool, _clean_valkey(), _RestoredGraph())
    await activity_router.request_erasure(ErasureRequest(password=PASSWORD), {"sub": str(TEST_USER_ID)})
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute(activity_router._INSERT_GRANT, ("product_analytics", str(TEST_USER_ID), str(TEST_USER_ID), "product_analytics"))
        assert await cursor.fetchone() is None
        await cursor.execute("SELECT count(*) FROM activity.consent_grants WHERE user_id = %s", (TEST_USER_ID,))
        assert (await cursor.fetchone())[0] == 0


async def test_the_one_off_command_scrubs_the_rows_of_accounts_erased_before_the_fix(pool: AsyncPostgreSQLPool) -> None:
    """Erased earlier, the account's address is no longer on the users row; its `admin_id` still finds the rows."""
    from api.admin_setup import _SCRUB_ERASED_AUDIT_SQL

    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("TRUNCATE admin_audit_log")
        await cursor.execute(_AUDIT, (TEST_USER_ID, "admin.login", "gone@catalog-api.invalid", '{"success": false}'))
        await cursor.execute(_AUDIT, (TEST_USER_ID, "admin.login", str(TEST_USER_ID), None))
        # An account still in use keeps its rows.
        await cursor.execute(_SEED_OTHER, (uuid.UUID("00000000-0000-0000-0000-000000000078"), _OTHER_EMAIL))
        await cursor.execute(_AUDIT, ("00000000-0000-0000-0000-000000000078", "admin.login", _OTHER_EMAIL, None))
        await cursor.execute(
            "UPDATE users SET email = %s, is_active = FALSE WHERE id = %s", (f"erased+{TEST_USER_ID}@invalid.groovemap", TEST_USER_ID)
        )
        await cursor.execute(_SCRUB_ERASED_AUDIT_SQL, ("erased-account",))
        assert cursor.rowcount == 1
        await cursor.execute("SELECT target FROM admin_audit_log ORDER BY target")
        assert [row[0] for row in await cursor.fetchall()] == sorted([_OTHER_EMAIL, "erased-account", str(TEST_USER_ID)])
