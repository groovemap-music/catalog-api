"""An erasure is complete only when every store has cleared, and the service finishes it.

The relational half of an erasure commits first; the Neo4j and Valkey steps run after it and
can fail. Before this, the erasure row was written with `completed_at = NOW()` regardless, so a
graph that was down left the user's node in Neo4j under a record that said the erasure was done,
and the user — token revoked, login gone — had no way to ask again. These tests pin the record
to the truth (`completed_at` NULL while a step is owed, and what is owed in `notes`) and drive
the retry that finishes the owed steps, from the background loop and from the admin action.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog.testing
from fastapi.testclient import TestClient

import api.routers.activity as activity_router
from tests.conftest import TEST_USER_ID
from tests.test_admin_endpoints import _admin_auth_headers
from tests.test_erasure_export import PASSWORD, erasable, statements


__all__ = ["erasable"]

ERASURE_ID = "99999999-9999-9999-9999-999999999999"
OWED_ID = "88888888-8888-8888-8888-888888888888"


def executed_with(cur: MagicMock, fragment: str) -> list[tuple[Any, ...]]:
    """The parameters of every statement containing *fragment*, in order."""
    return [call.args[1] for call in cur.execute.await_args_list if fragment in " ".join(str(call.args[0]).split())]


def notes_of(parameters: tuple[Any, ...]) -> dict[str, Any]:
    """The ``notes`` object a Jsonb parameter carries."""
    notes: dict[str, Any] = parameters[0].obj
    return notes


def owed_row(pending: list[str], attempts: int = 1, erasure_id: str = OWED_ID) -> dict[str, Any]:
    return {
        "id": erasure_id,
        "notes": {"user_id": TEST_USER_ID, "pending": pending, "incomplete": [f"{step} failed" for step in pending], "attempts": attempts},
    }


@pytest.fixture(autouse=True)
def restore_activity_router() -> Any:
    """Put back whatever the stores were wired to, since some tests here rewire them."""
    original = (activity_router._pool, activity_router._valkey, activity_router._neo4j_driver, activity_router._config)
    yield
    activity_router.configure(*original)


@pytest.mark.usefixtures("erasable")
class TestTheRecordTellsTheTruth:
    """`activity.erasures` says complete only once Neo4j and Valkey have both cleared."""

    def test_the_record_is_written_incomplete_and_names_every_owed_step(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock
    ) -> None:
        test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)

        [insert] = [
            " ".join(str(call.args[0]).split()) for call in mock_cur.execute.await_args_list if "INSERT INTO activity.erasures" in str(call.args[0])
        ]
        assert "VALUES (%s, %s, NULL," in insert, "completed_at is not stamped before the cross-store steps have run"
        assert "NOW()" not in insert
        [parameters] = executed_with(mock_cur, "INSERT INTO activity.erasures")
        assert parameters[6].obj == {"user_id": TEST_USER_ID, "pending": ["neo4j", "valkey"], "incomplete": [], "attempts": 0}

    def test_a_clean_erasure_is_completed_and_keeps_no_account_id(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock
    ) -> None:
        response = test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)

        assert response.json()["incomplete"] == []
        [completed] = executed_with(mock_cur, "SET completed_at = NOW()")
        assert notes_of(completed) == {"pending": [], "incomplete": [], "attempts": 1}
        assert completed[1] == ERASURE_ID
        assert not executed_with(mock_cur, "UPDATE activity.erasures SET notes = %s")

    def test_a_failed_graph_deletion_leaves_the_erasure_open_with_what_is_owed(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock, mock_neo4j_session: MagicMock
    ) -> None:
        """The evidence's scenario: Neo4j unreachable, PostgreSQL and Valkey fine."""
        mock_neo4j_session.run.side_effect = ConnectionError("graph unreachable")

        response = test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)

        assert response.status_code == 202
        assert response.json()["incomplete"] == ["Neo4j deletion failed: ConnectionError"]
        assert not executed_with(mock_cur, "SET completed_at = NOW()"), "an erasure the graph still holds is not complete"
        [deferred] = executed_with(mock_cur, "UPDATE activity.erasures SET notes = %s")
        assert notes_of(deferred) == {
            "user_id": TEST_USER_ID,
            "pending": ["neo4j"],
            "incomplete": ["Neo4j deletion failed: ConnectionError"],
            "attempts": 1,
        }
        assert deferred[1] == ERASURE_ID

    def test_a_failed_cache_deletion_owes_only_the_cache_step(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        mock_valkey.delete.side_effect = RuntimeError("cache unavailable")

        test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)

        [deferred] = executed_with(mock_cur, "UPDATE activity.erasures SET notes = %s")
        assert notes_of(deferred)["pending"] == ["valkey"]

    def test_neither_outcome_can_reopen_a_finished_erasure(self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock) -> None:
        test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)

        outcome = [sql for sql in statements(mock_cur) if sql.startswith("UPDATE activity.erasures")]
        assert outcome
        assert all(sql.endswith("AND completed_at IS NULL") for sql in outcome)

    def test_a_lost_outcome_write_still_answers_the_caller(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: MagicMock, mock_neo4j_session: MagicMock
    ) -> None:
        """The insert already recorded every step as owed, so the retry covers a lost write."""
        mock_neo4j_session.run.side_effect = ConnectionError("graph unreachable")
        original = mock_cur.execute.side_effect

        async def fail_the_outcome(query: Any, _params: Any = None) -> None:
            if "UPDATE activity.erasures" in str(query):
                raise RuntimeError("database went away")

        mock_cur.execute.side_effect = fail_the_outcome
        try:
            response = test_client.post("/api/user/erasure", json={"password": PASSWORD}, headers=auth_headers)
        finally:
            mock_cur.execute.side_effect = original

        assert response.status_code == 202
        assert response.json()["incomplete"] == ["Neo4j deletion failed: ConnectionError"]


class TestTheRetryFinishesWhatWasOwed:
    """`retry_pending_erasures` runs only the owed steps, and completes the record when they clear."""

    @pytest.mark.asyncio
    async def test_a_restored_graph_completes_the_erasure_and_scrubs_the_account_id(
        self, mock_pool: MagicMock, mock_cur: MagicMock, mock_neo4j: MagicMock, mock_neo4j_session: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_cur.fetchone.side_effect = [owed_row(["neo4j"]), None]

        outcomes = await activity_router.retry_pending_erasures()

        assert outcomes == [{"erasure_id": OWED_ID, "completed": True, "incomplete": [], "attempts": 2}]
        assert mock_neo4j_session.run.await_args.kwargs["user_id"] == TEST_USER_ID
        assert mock_valkey.delete.await_count == 0, "a step that already cleared is not owed"
        [completed] = executed_with(mock_cur, "SET completed_at = NOW()")
        assert notes_of(completed) == {"pending": [], "incomplete": [], "attempts": 2}
        assert completed[1] == OWED_ID

    @pytest.mark.asyncio
    async def test_a_store_still_down_keeps_the_erasure_open_and_counts_the_attempt(
        self, mock_pool: MagicMock, mock_cur: MagicMock, mock_neo4j: MagicMock, mock_neo4j_session: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_cur.fetchone.side_effect = [owed_row(["neo4j"], attempts=3), None]
        mock_neo4j_session.run.side_effect = ConnectionError("still unreachable")

        [outcome] = await activity_router.retry_pending_erasures()

        assert outcome == {"erasure_id": OWED_ID, "completed": False, "incomplete": ["Neo4j deletion failed: ConnectionError"], "attempts": 4}
        assert not executed_with(mock_cur, "SET completed_at = NOW()")
        [deferred] = executed_with(mock_cur, "UPDATE activity.erasures SET notes = %s")
        assert notes_of(deferred)["user_id"] == TEST_USER_ID, "the retry still needs it next time"
        assert notes_of(deferred)["attempts"] == 4

    @pytest.mark.asyncio
    async def test_an_erasure_failing_for_an_hour_raises_an_alert(
        self, mock_pool: MagicMock, mock_cur: MagicMock, mock_neo4j: MagicMock, mock_neo4j_session: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_neo4j_session.run.side_effect = ConnectionError("still unreachable")
        mock_cur.fetchone.side_effect = [
            owed_row(["neo4j"], attempts=activity_router.ERASURE_RETRY_ALERT_ATTEMPTS - 2),
            owed_row(["neo4j"], attempts=activity_router.ERASURE_RETRY_ALERT_ATTEMPTS - 1, erasure_id=ERASURE_ID),
            None,
        ]

        with structlog.testing.capture_logs() as logs:
            await activity_router.retry_pending_erasures()

        alerts = [entry for entry in logs if entry.get("alert") == "erasure_incomplete"]
        assert [entry["erasure_id"] for entry in alerts] == [ERASURE_ID], "only the erasure that reached the threshold alerts"
        assert alerts[0]["log_level"] == "error"
        assert TEST_USER_ID not in str(logs), "the account id is never logged"

    @pytest.mark.asyncio
    async def test_a_record_with_no_owed_list_runs_every_step(
        self, mock_pool: MagicMock, mock_cur: MagicMock, mock_neo4j: MagicMock, mock_neo4j_session: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_valkey.scan = AsyncMock(return_value=(0, []))
        mock_cur.fetchone.side_effect = [{"id": OWED_ID, "notes": {"user_id": TEST_USER_ID}}, None]

        [outcome] = await activity_router.retry_pending_erasures()

        assert outcome["completed"] is True
        assert outcome["attempts"] == 1
        assert mock_neo4j_session.run.await_count == 1
        assert mock_valkey.delete.await_count == 1

    @pytest.mark.asyncio
    async def test_the_row_is_locked_and_each_row_is_tried_once_per_pass(
        self,
        mock_pool: MagicMock,
        mock_cur: MagicMock,
        mock_conn: MagicMock,
        mock_neo4j: MagicMock,
        mock_neo4j_session: MagicMock,
        mock_valkey: AsyncMock,
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_neo4j_session.run.side_effect = ConnectionError("still unreachable")
        mock_cur.fetchone.side_effect = [owed_row(["neo4j"]), owed_row(["neo4j"], erasure_id=ERASURE_ID), None]
        excluded: list[list[str]] = []

        async def remember_exclusions(query: Any, params: Any = None) -> None:
            if "FROM activity.erasures" in str(query):
                excluded.append(list(params[0]))

        mock_cur.execute.side_effect = remember_exclusions

        outcomes = await activity_router.retry_pending_erasures()

        assert [outcome["erasure_id"] for outcome in outcomes] == [OWED_ID, ERASURE_ID]
        selects = [sql for sql in statements(mock_cur) if "FROM activity.erasures" in sql]
        assert all("FOR UPDATE SKIP LOCKED" in sql for sql in selects)
        assert mock_conn.transaction.called, "the lock is held for the attempt"
        assert excluded == [[], [OWED_ID], [OWED_ID, ERASURE_ID]], "a row that failed again is not taken twice in one pass"

    @pytest.mark.asyncio
    async def test_a_pass_stops_at_its_batch_limit(
        self, mock_pool: MagicMock, mock_cur: MagicMock, mock_neo4j: MagicMock, mock_neo4j_session: MagicMock, mock_valkey: AsyncMock
    ) -> None:
        activity_router.configure(mock_pool, mock_valkey, mock_neo4j)
        mock_neo4j_session.run.side_effect = ConnectionError("still unreachable")
        mock_cur.fetchone.side_effect = [owed_row(["neo4j"], erasure_id=f"{index:08d}-0000-0000-0000-000000000000") for index in range(5)]

        outcomes = await activity_router.retry_pending_erasures(limit=2)

        assert len(outcomes) == 2

    @pytest.mark.asyncio
    async def test_nothing_owed_is_an_empty_pass(self, mock_pool: MagicMock, mock_cur: MagicMock) -> None:
        activity_router.configure(mock_pool)
        mock_cur.fetchone.return_value = None

        assert await activity_router.retry_pending_erasures() == []


class TestTheRetryLoop:
    """The background loop: one pass per interval, a failed pass logged and tried again."""

    @pytest.mark.asyncio
    async def test_a_failed_pass_is_retried_next_interval(self) -> None:
        passes: list[int] = []

        async def retry() -> list[dict[str, Any]]:
            passes.append(1)
            if len(passes) == 1:
                raise RuntimeError("database unavailable")
            return [{"erasure_id": OWED_ID, "completed": True, "incomplete": [], "attempts": 2}]

        sleeps = 0

        async def sleep(_interval: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                raise asyncio.CancelledError

        with (
            patch("api.routers.activity.retry_pending_erasures", side_effect=retry),
            patch("api.routers.activity.asyncio.sleep", side_effect=sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await activity_router.run_erasure_retry_loop(60)

        assert len(passes) == 2

    @pytest.mark.asyncio
    async def test_cancellation_inside_a_pass_stops_the_loop(self) -> None:
        with (
            patch("api.routers.activity.retry_pending_erasures", AsyncMock(side_effect=asyncio.CancelledError)),
            pytest.raises(asyncio.CancelledError),
        ):
            await activity_router.run_erasure_retry_loop(60)

    @pytest.mark.asyncio
    async def test_the_service_starts_the_loop_at_its_interval(self) -> None:
        from types import SimpleNamespace

        from api.api import _start_erasure_retry

        app = MagicMock()
        with patch("api.routers.activity.run_erasure_retry_loop", AsyncMock()) as loop:
            _start_erasure_retry(app, SimpleNamespace(erasure_retry_interval=42))  # type: ignore[arg-type]
            await app.state.erasure_retry_task

        assert app.state.erasure_retry_task.done()
        loop.assert_awaited_once_with(42)

    def test_the_interval_is_configurable_and_has_a_floor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.config import ApiConfig

        for name, value in {
            "POSTGRES_HOST": "localhost:5432",
            "POSTGRES_USERNAME": "test",
            "POSTGRES_PASSWORD": "test",
            "POSTGRES_DATABASE": "test",
            "JWT_SECRET_KEY": "x" * 64,
        }.items():
            monkeypatch.setenv(name, value)

        monkeypatch.setenv("ERASURE_RETRY_INTERVAL", "45")
        assert ApiConfig.from_env().erasure_retry_interval == 45
        monkeypatch.setenv("ERASURE_RETRY_INTERVAL", "0")
        assert ApiConfig.from_env().erasure_retry_interval == 1
        monkeypatch.delenv("ERASURE_RETRY_INTERVAL")
        assert ApiConfig.from_env().erasure_retry_interval == 300


class TestTheAdminAction:
    """POST /api/admin/erasures/retry: an operator finishes the owed erasures now."""

    def test_it_runs_a_pass_and_reports_each_erasure_without_the_account(self, test_client: TestClient) -> None:
        outcomes = [
            {"erasure_id": OWED_ID, "completed": True, "incomplete": [], "attempts": 2},
            {"erasure_id": ERASURE_ID, "completed": False, "incomplete": ["Valkey deletion failed: RuntimeError"], "attempts": 5},
        ]
        with (
            patch("api.routers.activity.retry_pending_erasures", AsyncMock(return_value=outcomes)),
            patch("api.routers.activity.record_audit_entry", AsyncMock()) as audit,
        ):
            response = test_client.post("/api/admin/erasures/retry", headers=_admin_auth_headers())

        assert response.status_code == 200
        assert response.json() == {"retried": 2, "completed": 1, "erasures": outcomes}
        assert TEST_USER_ID not in response.text
        assert audit.await_args.kwargs["action"] == "erasure.retry"
        assert audit.await_args.kwargs["details"] == {"retried": 2, "completed": 1}

    def test_a_user_token_cannot_run_it(self, test_client: TestClient, auth_headers: dict[str, str]) -> None:
        with patch("api.routers.activity.retry_pending_erasures", AsyncMock()) as retry:
            response = test_client.post("/api/admin/erasures/retry", headers=auth_headers)

        assert response.status_code in (401, 403)
        retry.assert_not_awaited()

    def test_no_token_cannot_run_it(self, test_client: TestClient) -> None:
        assert test_client.post("/api/admin/erasures/retry").status_code in (401, 403)
