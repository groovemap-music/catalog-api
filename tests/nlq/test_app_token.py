"""A scoped app token (``nlq:query``) may ask a question, counted against its owner's daily allowance (gm-catalog-api-67bk).

gm-catalog-api-dayl made an uncached ``POST /api/nlq/query`` need a signed-in caller. A delegated client
(mcp-server ``nlq_query``) holds an app token, not a session, so it got 401. The model is a mock throughout.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

import api.dependencies as deps
import api.routers.nlq as nlq_router
from api.app_tokens import hash_token
from api.nlq.budget import DailyQueryBudget
from api.routers.app_tokens import ALLOWED_SCOPES
from tests.conftest import TEST_USER_ID, make_test_jwt
from tests.nlq.test_spend_guard import QUERY, engine  # noqa: F401  — the shared fixture


PLAINTEXT = "dscg_nlqtokenplaintext"


def _row(scope: list[str], owner: str = TEST_USER_ID) -> dict[str, Any]:
    return {
        "id": UUID("11111111-1111-1111-1111-111111111111"),
        "user_id": owner,
        "name": "mcp-server",
        "scope": scope,
        "token_hash": hash_token(PLAINTEXT),
    }


def _install(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> None:
    monkeypatch.setattr(deps, "_lookup_active_token", AsyncMock(return_value=row))
    monkeypatch.setattr(deps, "_touch_last_used_at", AsyncMock())


HEADERS = {"Authorization": f"Bearer {PLAINTEXT}"}


def test_the_scope_is_part_of_the_vocabulary() -> None:
    assert "nlq:query" in ALLOWED_SCOPES


def test_a_token_with_the_scope_runs_the_query(test_client: TestClient, engine: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _install(monkeypatch, _row(["nlq:query"]))

    response = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["summary"] == "Quincy Jones."
    assert engine.run.call_args.args[1].user_id == TEST_USER_ID


def test_a_token_without_the_scope_gets_401_and_never_reaches_the_model(
    test_client: TestClient,
    engine: MagicMock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _row(["collection:read"]))

    response = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    engine.run.assert_not_called()


def test_a_revoked_token_gets_401_even_when_the_answer_is_cached(
    test_client: TestClient,
    engine: MagicMock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A presented app token is never quietly treated as an anonymous caller who may read the cache."""
    _install(monkeypatch, None)
    nlq_router._valkey = AsyncMock()
    nlq_router._valkey.get = AsyncMock(return_value='{"query": "q", "summary": "cached"}')

    response = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)

    assert response.status_code == 401
    engine.run.assert_not_called()


def test_the_token_spends_its_owners_allowance_shared_with_their_login(
    test_client: TestClient,
    engine: MagicMock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nlq_router._budget = DailyQueryBudget(10, per_user_limit=2)
    _install(monkeypatch, _row(["nlq:query"]))
    owner_jwt = {"Authorization": f"Bearer {make_test_jwt()}"}
    other = {"Authorization": f"Bearer {make_test_jwt(user_id='someone-else')}"}

    via_token = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)
    via_jwt = test_client.post("/api/nlq/query", json=QUERY, headers=owner_jwt)
    over_token = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)
    over_jwt = test_client.post("/api/nlq/query", json=QUERY, headers=owner_jwt)
    theirs = test_client.post("/api/nlq/query", json=QUERY, headers=other)

    assert [via_token.status_code, via_jwt.status_code] == [200, 200]
    assert over_token.status_code == 429
    assert int(over_token.headers["Retry-After"]) >= 1
    assert over_jwt.status_code == 429
    assert theirs.status_code == 200
    assert engine.run.await_count == 3


def test_the_global_cap_still_applies_to_a_token(
    test_client: TestClient,
    engine: MagicMock,  # noqa: F811, ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nlq_router._budget = DailyQueryBudget(1)
    _install(monkeypatch, _row(["nlq:query"]))

    first = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)
    second = test_client.post("/api/nlq/query", json=QUERY, headers=HEADERS)

    assert (first.status_code, second.status_code) == (200, 429)
    assert "Retry-After" in second.headers
