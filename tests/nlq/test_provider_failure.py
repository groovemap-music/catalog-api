"""A model-provider failure answers 502 or 503 as JSON and returns the caller's allowance (gm-catalog-api-jarp).

Before: a provider error escaped as a bare ``500 text/plain`` and the day's budget stayed spent, so fifty
provider errors used up a user's day. The provider is a fake here; nothing calls a model.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from anthropic import APIConnectionError, AuthenticationError, InternalServerError
from fastapi.testclient import TestClient

import api.routers.nlq as nlq_router
from api.nlq.budget import DailyQueryBudget
from api.nlq.config import NLQConfig
from api.nlq.engine import ModelProviderError, NLQEngine
from api.nlq.tools import NLQToolRunner


QUERY = {"query": "who produced Thriller?"}


def _status_error(error: type, status: int) -> Exception:
    return error("provider error", response=MagicMock(status_code=status), body=None)


@pytest.fixture
def failing_engine() -> MagicMock:
    saved = (nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._budget)
    engine = MagicMock()
    nlq_router._nlq_config = NLQConfig(enabled=True, api_key="sk-test")
    nlq_router._engine = engine
    nlq_router._valkey = None
    nlq_router._budget = DailyQueryBudget(10, per_user_limit=3)
    yield engine
    nlq_router._nlq_config, nlq_router._engine, nlq_router._valkey, nlq_router._budget = saved


def _provider_error(cause: Exception, *, replied: bool = False) -> ModelProviderError:
    return ModelProviderError(cause, replied=replied)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("cause", "status"),
    [
        (APIConnectionError(request=MagicMock()), 503),
        (_status_error(InternalServerError, 529), 503),
        (_status_error(AuthenticationError, 401), 502),
    ],
    ids=["unreachable", "overloaded", "rejected-key"],
)
def test_provider_failure_is_json_with_the_right_status(
    test_client: TestClient, failing_engine: MagicMock, auth_headers: dict[str, str], cause: Exception, status: int
) -> None:
    failing_engine.run = AsyncMock(side_effect=_provider_error(cause))

    response = test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers)

    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    assert "error" in response.json()
    if status == 503:
        assert int(response.headers["retry-after"]) > 0


def test_allowance_is_returned_when_no_reply_was_produced(test_client: TestClient, failing_engine: MagicMock, auth_headers: dict[str, str]) -> None:
    failing_engine.run = AsyncMock(side_effect=_provider_error(APIConnectionError(request=MagicMock())))

    statuses = [test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers).status_code for _ in range(6)]

    # The per-user allowance is 3: without the refund the fourth try would be 429.
    assert statuses == [503] * 6


def test_allowance_stays_spent_when_the_model_had_already_replied(
    test_client: TestClient, failing_engine: MagicMock, auth_headers: dict[str, str]
) -> None:
    failing_engine.run = AsyncMock(side_effect=_provider_error(APIConnectionError(request=MagicMock()), replied=True))

    statuses = [test_client.post("/api/nlq/query", json=QUERY, headers=auth_headers).status_code for _ in range(4)]

    assert statuses == [503, 503, 503, 429]


def test_streaming_failure_emits_an_error_event_and_returns_the_allowance(
    test_client: TestClient, failing_engine: MagicMock, auth_headers: dict[str, str]
) -> None:
    failing_engine.run = AsyncMock(side_effect=_provider_error(APIConnectionError(request=MagicMock())))
    headers = {"Accept": "text/event-stream", **auth_headers}

    bodies = [test_client.post("/api/nlq/query", json=QUERY, headers=headers) for _ in range(5)]

    assert all(r.status_code == 200 and "event: error" in r.text and "model provider" in r.text for r in bodies)


@pytest.mark.asyncio
async def test_shared_counters_are_returned_too() -> None:
    store = fakeredis.FakeAsyncRedis(decode_responses=True)
    budget = DailyQueryBudget(5, store, per_user_limit=2)

    assert await budget.try_spend("u1") is None
    await budget.refund("u1")

    assert [int(v) for v in [await store.get(k) for k in await store.keys("*")]] == [0, 0]


@pytest.mark.asyncio
async def test_engine_marks_whether_the_model_replied_before_it_failed() -> None:
    text = MagicMock(type="tool_use", id="t1", input={}, spec_set=None)
    text.name = "search"
    first = MagicMock(stop_reason="tool_use", content=[text])
    client = MagicMock()
    runner = MagicMock(spec=NLQToolRunner)
    runner.execute = AsyncMock(return_value={})
    runner.extract_entities = MagicMock(return_value=[])

    client.messages.create = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))
    with pytest.raises(ModelProviderError) as first_turn:
        await NLQEngine(config=NLQConfig(), client=client, tool_runner=runner).run(
            "q", MagicMock(user_id=None, personal_tools=True, current_entity_id=None)
        )
    assert first_turn.value.replied is False

    client.messages.create = AsyncMock(side_effect=[first, APIConnectionError(request=MagicMock())])
    with pytest.raises(ModelProviderError) as later_turn:
        await NLQEngine(config=NLQConfig(), client=client, tool_runner=runner).run(
            "q", MagicMock(user_id=None, personal_tools=True, current_entity_id=None)
        )
    assert later_turn.value.replied is True


@pytest.mark.asyncio
async def test_refund_without_a_working_shared_counter_falls_back_to_this_process() -> None:
    store = fakeredis.FakeAsyncRedis(decode_responses=True)
    budget = DailyQueryBudget(5, store)
    assert await budget.try_spend() is None
    await store.flushall()  # the shared count is gone: the decrement goes below zero and is undone
    await budget.refund()
    assert await store.keys("*") == []  # no key is left behind without an expiry
    assert await budget.try_spend() is None
    assert [await store.ttl(k) for k in await store.keys("*")] != [-1]

    broken = MagicMock()
    broken.incr = AsyncMock(side_effect=ConnectionError("down"))
    broken.decr = AsyncMock(side_effect=ConnectionError("down"))
    unreachable = DailyQueryBudget(5, broken)
    await unreachable.refund()  # logs and carries on


@pytest.mark.asyncio
async def test_a_failing_refund_does_not_hide_the_provider_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    failing_budget = MagicMock()
    failing_budget.refund = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(nlq_router, "_budget", failing_budget)
    assert await nlq_router._give_back_allowance(_provider_error(APIConnectionError(request=MagicMock())), "u1", None) is None
    failing_budget.refund.assert_awaited_once()
