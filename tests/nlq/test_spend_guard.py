"""Who may spend the operator's model budget, and how much of it (gm-catalog-api-dayl).

The finding: an anonymous ``POST /api/nlq/query`` reached the Anthropic client, the only limit was
10/minute per address, and nothing capped the total. After the fix an uncached query needs a signed-in
caller and a place in a global daily budget; anyone may still read an answer from the public cache.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from fastapi.testclient import TestClient

import api.routers.nlq as nlq_router
from api.nlq.budget import DailyQueryBudget, Refusal, seconds_until_reset
from api.nlq.config import DEFAULT_NLQ_DAILY_QUERY_LIMIT, DEFAULT_NLQ_USER_DAILY_QUERY_LIMIT, NLQConfig
from api.nlq.engine import NLQResult
from api.valkey_routing import is_cache_name
from tests.conftest import make_test_jwt


QUERY = {"query": "who produced Thriller?"}


@pytest.fixture
def engine() -> Iterator[MagicMock]:
    """An available NLQ engine whose model is never called for real; restores the router afterwards."""
    saved = (nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._budget)
    mock = MagicMock()
    mock.run = AsyncMock(return_value=NLQResult(summary="Quincy Jones.", entities=[], tools_used=["search"]))
    nlq_router._nlq_config = NLQConfig(enabled=True, api_key="sk-test")
    nlq_router._engine = mock
    nlq_router._valkey = None
    try:
        yield mock
    finally:
        nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._budget = saved


class TestLoginForUncachedQueries:
    def test_an_anonymous_uncached_query_never_reaches_the_model(self, test_client: TestClient, engine: MagicMock) -> None:
        response = test_client.post("/api/nlq/query", json=QUERY)

        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json() == {"error": "Log in to ask a new question"}
        engine.run.assert_not_called()

    def test_an_anonymous_streaming_query_is_refused_before_any_stream(self, test_client: TestClient, engine: MagicMock) -> None:
        """The Ask UI streams; it reads a non-2xx status as an error rather than hanging on a stream."""
        response = test_client.post("/api/nlq/query", json=QUERY, headers={"Accept": "text/event-stream"})

        assert response.status_code == 401
        assert not response.headers["content-type"].startswith("text/event-stream")
        engine.run.assert_not_called()

    def test_an_anonymous_caller_still_gets_a_cached_answer(self, test_client: TestClient, engine: MagicMock) -> None:
        cached = {"query": QUERY["query"], "summary": "Quincy Jones.", "entities": [], "tools_used": ["search"], "actions": []}
        nlq_router._valkey = AsyncMock()
        nlq_router._valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.post("/api/nlq/query", json=QUERY)

        assert response.status_code == 200
        assert response.json()["cached"] is True
        engine.run.assert_not_called()

    def test_a_signed_in_caller_runs_the_query(self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]) -> None:
        response = test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["summary"] == "Quincy Jones."
        assert engine.run.call_args.args[1].user_id is not None

    def test_a_signed_in_public_data_answer_fills_the_cache_anonymous_callers_read(
        self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]
    ) -> None:
        store = fakeredis.FakeAsyncRedis(decode_responses=True)
        nlq_router._valkey = store
        assert test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers).status_code == 200

        response = test_client.post("/api/nlq/query", json=QUERY)

        assert response.status_code == 200
        assert response.json()["summary"] == "Quincy Jones."
        assert response.json()["cached"] is True
        assert engine.run.await_count == 1

    def test_an_answer_from_the_callers_collection_is_never_cached(
        self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]
    ) -> None:
        engine.run = AsyncMock(return_value=NLQResult(summary="You own 312 records.", entities=[], tools_used=["get_collection_stats"]))
        nlq_router._valkey = AsyncMock()
        nlq_router._valkey.get = AsyncMock(return_value=None)

        assert test_client.post("/api/nlq/query", json={"query": "how many records do I own?"}, headers=auth_headers).status_code == 200

        nlq_router._valkey.setex.assert_not_called()


class TestDailyBudget:
    def test_queries_past_the_daily_budget_are_refused_with_retry_after(
        self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]
    ) -> None:
        nlq_router._budget = DailyQueryBudget(2)

        statuses = [test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers).status_code for _ in range(3)]
        refused = test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers)

        assert statuses == [200, 200, 429]
        assert refused.status_code == 429
        assert 1 <= int(refused.headers["Retry-After"]) <= 24 * 60 * 60
        assert engine.run.await_count == 2

    def test_one_user_past_their_allowance_leaves_the_shared_budget_to_everyone_else(
        self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]
    ) -> None:
        """One account at the rate limit could otherwise spend the whole day's budget and shut everyone out."""
        nlq_router._budget = DailyQueryBudget(3, per_user_limit=1)
        other = {"Authorization": f"Bearer {make_test_jwt(user_id='00000000-0000-4000-8000-0000000000e1')}"}

        first = test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers)
        over = [test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers) for _ in range(3)]
        theirs = test_client.post("/api/nlq/query", json=QUERY, headers=other)

        assert first.status_code == 200
        assert [r.status_code for r in over] == [429, 429, 429]
        assert over[0].json() == {"error": "You have asked today's allowance of new questions; try again tomorrow"}
        assert int(over[0].headers["Retry-After"]) >= 1
        assert theirs.status_code == 200, "the over-allowance attempts must not have taken from the shared budget"
        assert engine.run.await_count == 2

    def test_a_streaming_query_past_the_budget_is_refused_before_any_stream(
        self, test_client: TestClient, engine: MagicMock, auth_headers: dict[str, str]
    ) -> None:
        nlq_router._budget = DailyQueryBudget(1)
        assert test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers).status_code == 200

        response = test_client.post("/api/nlq/query", json=QUERY, headers={"Accept": "text/event-stream", **auth_headers})

        assert response.status_code == 429
        assert engine.run.await_count == 1

    def test_a_cached_answer_is_served_and_costs_nothing_when_the_budget_is_spent(self, test_client: TestClient, engine: MagicMock) -> None:
        budget = DailyQueryBudget(1)
        budget._local_day, budget._local_counts = datetime.now(UTC).date(), {"all": 1}  # already spent today
        nlq_router._budget = budget
        cached = {"query": QUERY["query"], "summary": "Quincy Jones.", "entities": [], "tools_used": ["search"], "actions": []}
        nlq_router._valkey = AsyncMock()
        nlq_router._valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.post("/api/nlq/query", json=QUERY)

        assert response.status_code == 200
        assert budget._local_counts == {"all": 1}
        engine.run.assert_not_called()

    def test_configure_builds_the_budget_from_the_config_and_shared_valkey(self) -> None:
        saved = (nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._jwt_secret, nlq_router._budget)
        store = fakeredis.FakeAsyncRedis()
        try:
            nlq_router.configure(NLQConfig(daily_query_limit=7, user_daily_query_limit=2), None, store)
            assert nlq_router._budget.limit == 7
            assert nlq_router._budget.per_user_limit == 2
            assert nlq_router._budget._valkey is store
        finally:
            nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._jwt_secret, nlq_router._budget = saved


class TestBudgetCounter:
    NOON = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_counts_in_valkey_shared_by_every_worker(self) -> None:
        server = fakeredis.FakeServer()
        worker_a = DailyQueryBudget(3, fakeredis.FakeAsyncRedis(server=server))
        worker_b = DailyQueryBudget(3, fakeredis.FakeAsyncRedis(server=server))

        results = [await worker.try_spend(now=self.NOON) for worker in (worker_a, worker_b, worker_a, worker_b)]

        assert results == [None, None, None, Refusal("all", 12 * 60 * 60)]

    @pytest.mark.asyncio
    async def test_the_counter_expires_and_lives_on_the_noeviction_instance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VALKEY_KEY_PREFIX", "groovemap:")
        store = fakeredis.FakeAsyncRedis(decode_responses=True)
        await DailyQueryBudget(3, store).try_spend(now=self.NOON)

        [key] = await store.keys("*")
        assert key == "groovemap:nlq-budget:2026-12-14"
        assert 0 < await store.ttl(key) <= 2 * 24 * 60 * 60
        assert not is_cache_name(key), "an evicted counter would reset the day's spend to zero"

    @pytest.mark.asyncio
    async def test_each_user_has_their_own_shared_allowance_checked_before_the_global_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VALKEY_KEY_PREFIX", "groovemap:")
        store = fakeredis.FakeAsyncRedis(decode_responses=True)
        worker_a = DailyQueryBudget(10, store, per_user_limit=2)
        worker_b = DailyQueryBudget(10, fakeredis.FakeAsyncRedis(connection_pool=store.connection_pool), per_user_limit=2)

        alice = [await worker.try_spend("alice", now=self.NOON) for worker in (worker_a, worker_b, worker_a)]
        bob = await worker_b.try_spend("bob", now=self.NOON)

        assert alice == [None, None, Refusal("user", 12 * 60 * 60)]
        assert bob is None
        assert await store.get("groovemap:nlq-budget:2026-12-14:user:alice") == "3"
        assert await store.get("groovemap:nlq-budget:2026-12-14") == "3", "alice's refused attempt took nothing from the shared budget"
        assert not is_cache_name("groovemap:nlq-budget:2026-12-14:user:alice")

    @pytest.mark.asyncio
    async def test_a_zero_per_user_limit_leaves_only_the_global_cap(self) -> None:
        budget = DailyQueryBudget(2, per_user_limit=0)
        assert [await budget.try_spend("alice", now=self.NOON) for _ in range(3)] == [None, None, Refusal("all", 12 * 60 * 60)]

    @pytest.mark.asyncio
    async def test_a_new_utc_day_starts_a_new_budget(self) -> None:
        budget = DailyQueryBudget(1, fakeredis.FakeAsyncRedis())
        assert await budget.try_spend(now=self.NOON) is None
        assert await budget.try_spend(now=self.NOON) is not None
        assert await budget.try_spend(now=datetime(2026, 12, 15, 0, 0, 1, tzinfo=UTC)) is None

    @pytest.mark.asyncio
    async def test_without_valkey_the_cap_still_applies_per_process(self) -> None:
        budget = DailyQueryBudget(2)
        assert [await budget.try_spend(now=self.NOON) for _ in range(3)] == [None, None, Refusal("all", 12 * 60 * 60)]

    @pytest.mark.asyncio
    async def test_a_failing_valkey_falls_back_to_the_process_count_instead_of_lifting_the_cap(self) -> None:
        broken = AsyncMock()
        broken.incr = AsyncMock(side_effect=ConnectionError("valkey down"))
        budget = DailyQueryBudget(1, broken)
        assert await budget.try_spend(now=self.NOON) is None
        assert await budget.try_spend(now=self.NOON) is not None

    @pytest.mark.asyncio
    async def test_a_zero_limit_turns_the_cap_off(self) -> None:
        budget = DailyQueryBudget(0)
        assert [await budget.try_spend(now=self.NOON) for _ in range(50)] == [None] * 50

    def test_seconds_until_reset_counts_to_utc_midnight(self) -> None:
        assert seconds_until_reset(self.NOON) == 12 * 60 * 60
        assert seconds_until_reset(datetime(2026, 12, 14, 23, 59, 59, 999_000, tzinfo=UTC)) == 1


class TestConfig:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, DEFAULT_NLQ_DAILY_QUERY_LIMIT),
            ("120", 120),
            ("0", 0),
            ("-3", DEFAULT_NLQ_DAILY_QUERY_LIMIT),
            ("lots", DEFAULT_NLQ_DAILY_QUERY_LIMIT),
        ],
    )
    def test_daily_query_limit_from_env(self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int) -> None:
        if raw is None:
            monkeypatch.delenv("NLQ_DAILY_QUERY_LIMIT", raising=False)
        else:
            monkeypatch.setenv("NLQ_DAILY_QUERY_LIMIT", raw)
        assert NLQConfig.from_env().daily_query_limit == expected

    @pytest.mark.parametrize(
        ("raw", "expected"), [(None, DEFAULT_NLQ_USER_DAILY_QUERY_LIMIT), ("5", 5), ("0", 0), ("-1", DEFAULT_NLQ_USER_DAILY_QUERY_LIMIT)]
    )
    def test_user_daily_query_limit_from_env(self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int) -> None:
        if raw is None:
            monkeypatch.delenv("NLQ_USER_DAILY_QUERY_LIMIT", raising=False)
        else:
            monkeypatch.setenv("NLQ_USER_DAILY_QUERY_LIMIT", raw)
        assert NLQConfig.from_env().user_daily_query_limit == expected


class TestRateLimit:
    def test_each_signed_in_user_has_their_own_bucket_from_nlq_rate_limit(self, test_client: TestClient, engine: MagicMock) -> None:
        """Keyed by user, so the limit follows the account rather than whichever address it sends from,
        and read from ``NLQ_RATE_LIMIT``, which used to be parsed but never applied."""
        nlq_router._nlq_config = NLQConfig(enabled=True, api_key="sk-test", rate_limit="1/minute")
        alice = {"Authorization": f"Bearer {make_test_jwt(user_id='00000000-0000-4000-8000-0000000000a2')}"}
        bob = {"Authorization": f"Bearer {make_test_jwt(user_id='00000000-0000-4000-8000-0000000000b2')}"}

        codes = [test_client.post("/api/nlq/query", json=QUERY, headers=who).status_code for who in (alice, alice, bob, bob)]

        assert codes == [200, 429, 200, 429]
        assert engine.run.await_count == 2

    @pytest.mark.parametrize(("configured", "expected"), [("5/minute", "5/minute"), ("2/second;20/hour", "2/second;20/hour"), ("often", "10/minute")])
    def test_the_rate_limit_comes_from_nlq_rate_limit(self, configured: str, expected: Any) -> None:
        saved = nlq_router._nlq_config
        try:
            nlq_router._nlq_config = NLQConfig(rate_limit=configured)
            assert nlq_router._query_rate_limit() == expected
        finally:
            nlq_router._nlq_config = saved
