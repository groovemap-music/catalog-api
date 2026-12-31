"""The configured NLQ model must be one the provider serves, and its replies must have room."""

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anthropic import APIConnectionError, AuthenticationError, NotFoundError

from api.nlq.config import DEFAULT_NLQ_MODEL, NLQ_MAX_OUTPUT_TOKENS, NLQConfig
from api.nlq.engine import NLQContext, NLQEngine
from api.nlq.model_check import ensure_model_served


# Ids the Claude API answers with 404 (Anthropic model deprecations, retired on or before 2026-12-14).
RETIRED_MODELS = (
    "claude-sonnet-4-5-20250929",
    "claude-sonnet-4-20250514",
    "claude-opus-4-1-20250805",
    "claude-opus-4-20250514",
    "claude-3-7-sonnet-20250219",
    "claude-3-5-haiku-20241022",
    "claude-3-haiku-20240307",
)


def _status_error(error: type, status: int) -> Exception:
    return error("provider error", response=MagicMock(status_code=status), body=None)


def _client(**retrieve: object) -> MagicMock:
    client = MagicMock()
    client.models.retrieve = AsyncMock(**retrieve)
    return client


def test_default_model_is_still_served() -> None:
    with patch.dict(os.environ, {}, clear=True):
        configured = NLQConfig.from_env().model

    assert configured == NLQConfig().model == DEFAULT_NLQ_MODEL
    assert configured not in RETIRED_MODELS


@pytest.mark.asyncio
async def test_served_model_passes() -> None:
    client = _client()

    assert await ensure_model_served(client, DEFAULT_NLQ_MODEL) is True

    assert client.models.retrieve.await_args.args == (DEFAULT_NLQ_MODEL,)


@pytest.mark.asyncio
async def test_unknown_model_turns_ask_off_and_does_not_raise() -> None:
    client = _client(side_effect=_status_error(NotFoundError, 404))

    with patch("api.nlq.model_check.logger") as logger:
        assert await ensure_model_served(client, "claude-sonnet-4-20250514") is False

    assert logger.error.call_args.kwargs["model"] == "claude-sonnet-4-20250514"
    assert logger.error.call_args.kwargs["reason"] == "unknown"


@pytest.mark.asyncio
async def test_retired_model_turns_ask_off() -> None:
    """The Models API keeps a retired model in the catalogue: retrieve succeeds with ``lifecycle: retired``."""
    client = _client(return_value=MagicMock(lifecycle="retired", retires_at=None))

    with patch("api.nlq.model_check.logger") as logger:
        assert await ensure_model_served(client, "claude-3-haiku-20240307") is False

    assert logger.error.call_args.kwargs["reason"] == "retired"


@pytest.mark.asyncio
async def test_deprecated_model_stays_on_with_a_warning_naming_the_retirement_date() -> None:
    client = _client(return_value=MagicMock(lifecycle="deprecated", retires_at=datetime(2027, 3, 1, tzinfo=UTC)))

    with patch("api.nlq.model_check.logger") as logger:
        assert await ensure_model_served(client, "claude-old") is True

    assert logger.warning.call_args.kwargs == {"model": "claude-old", "retires_at": "2027-03-01T00:00:00+00:00"}
    logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_active_model_logs_nothing() -> None:
    client = _client(return_value=MagicMock(lifecycle="active", retires_at=None))

    with patch("api.nlq.model_check.logger") as logger:
        assert await ensure_model_served(client, DEFAULT_NLQ_MODEL) is True

    logger.warning.assert_not_called()
    logger.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [APIConnectionError(request=MagicMock()), _status_error(AuthenticationError, 401)],
    ids=["unreachable", "rejected-key"],
)
async def test_failure_that_says_nothing_about_the_model_does_not_stop_startup(failure: Exception) -> None:
    with patch("api.nlq.model_check.logger") as logger:
        assert await ensure_model_served(_client(side_effect=failure), DEFAULT_NLQ_MODEL) is True

    assert logger.error.call_args.kwargs == {"model": DEFAULT_NLQ_MODEL, "error_type": type(failure).__name__}


@pytest.mark.asyncio
async def test_engine_leaves_room_for_thinking_in_the_reply_budget() -> None:
    """Thinking is on by default and counts against max_tokens, so a 1024 ceiling truncates answers."""
    text = MagicMock(type="text", text="An answer about an artist.")
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=MagicMock(stop_reason="end_turn", content=[text]))

    await NLQEngine(config=NLQConfig(), client=client, tool_runner=MagicMock()).run("Who is on this label?", NLQContext())

    assert client.messages.create.await_args.kwargs["max_tokens"] == NLQ_MAX_OUTPUT_TOKENS >= 16000
