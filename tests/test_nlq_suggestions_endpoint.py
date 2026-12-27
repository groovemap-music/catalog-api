"""Tests for GET /api/nlq/suggestions."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_suggestions_endpoint_returns_chips() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    nlq_router.configure(NLQConfig(), engine=None, valkey=None, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore"})
        assert response.status_code == 200
        body = response.json()
        assert "suggestions" in body
        assert len(body["suggestions"]) >= 4


@pytest.mark.asyncio
async def test_suggestions_endpoint_uses_valkey_cache() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    valkey = AsyncMock()
    valkey.get = AsyncMock(return_value=None)
    valkey.setex = AsyncMock()

    nlq_router.configure(NLQConfig(), engine=None, valkey=valkey, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore", "focus": "Kraftwerk", "focus_type": "artist"})
        assert response.status_code == 200

    valkey.get.assert_awaited_once()
    valkey.setex.assert_awaited_once()
    args = valkey.setex.call_args.args
    assert 300 in args  # TTL is 5 minutes


@pytest.mark.asyncio
async def test_suggestions_endpoint_cache_hit_returns_cached_payload() -> None:
    """When Valkey has a cached payload, return it directly without calling build_suggestions."""
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    cached_payload = {"suggestions": ["cached suggestion 1", "cached suggestion 2"]}
    valkey = AsyncMock()
    valkey.get = AsyncMock(return_value=json.dumps(cached_payload))

    nlq_router.configure(NLQConfig(), engine=None, valkey=valkey, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore"})
        assert response.status_code == 200
        body = response.json()

    assert body == cached_payload
    # setex should NOT be called — we served from cache
    valkey.setex.assert_not_awaited()


@pytest.mark.asyncio
async def test_suggestions_endpoint_cache_read_failure_falls_through() -> None:
    """When Valkey.get raises, suggestions are still built and returned."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    valkey = AsyncMock()
    valkey.get = AsyncMock(side_effect=RuntimeError("Valkey down"))
    valkey.setex = AsyncMock()

    nlq_router.configure(NLQConfig(), engine=None, valkey=valkey, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore"})
        assert response.status_code == 200
        body = response.json()

    assert "suggestions" in body
    assert len(body["suggestions"]) >= 4


@pytest.mark.asyncio
async def test_suggestions_endpoint_cache_write_failure_still_returns_payload() -> None:
    """When Valkey.setex raises, the response is still returned to the client."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    valkey = AsyncMock()
    valkey.get = AsyncMock(return_value=None)
    valkey.setex = AsyncMock(side_effect=RuntimeError("Valkey down"))

    nlq_router.configure(NLQConfig(), engine=None, valkey=valkey, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore"})
        assert response.status_code == 200
        body = response.json()

    assert "suggestions" in body


@pytest.mark.asyncio
async def test_extract_user_id_returns_none_when_jwt_secret_is_none() -> None:
    """When _jwt_secret is None, a valid-format Bearer token still yields user_id=None (anonymous)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.nlq.engine import NLQResult
    from api.routers import nlq as nlq_router

    mock_engine = AsyncMock()
    mock_engine.run = AsyncMock(return_value=NLQResult(summary="ok", entities=[], tools_used=[]))

    # Configure with jwt_secret=None so the bearer-token branch returns None early
    nlq_router.configure(NLQConfig(enabled=True, api_key="sk-test"), engine=mock_engine, valkey=None, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)

    with TestClient(app) as client:
        response = client.post(
            "/api/nlq/query",
            json={"query": "test"},
            headers={"Authorization": "Bearer some.token.value"},
        )
        # user_id is None, so the uncached query is refused as anonymous and never reaches the engine
        assert response.status_code == 401

    mock_engine.run.assert_not_called()


def _sign_jwt(claims: dict, secret: str) -> str:
    """Build a signed HS256 JWT for _extract_user_id tests."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def _fake_request(token: str) -> object:
    """Minimal object exposing the .headers.get() interface _extract_user_id uses."""

    class _Headers:
        def __init__(self, auth: str) -> None:
            self._auth = auth

        def get(self, key: str, default: str = "") -> str:
            return self._auth if key.lower() == "authorization" else default

    class _Req:
        def __init__(self, auth: str) -> None:
            self.headers = _Headers(auth)

    return _Req(f"Bearer {token}")


@pytest.mark.asyncio
async def test_extract_user_id_rejects_challenge_token() -> None:
    """Regression: _extract_user_id must not resolve a 2FA challenge token to a user."""
    from api.routers import nlq as nlq_router

    secret = "test-nlq-secret"
    nlq_router.configure(nlq_router.NLQConfig(), engine=None, valkey=None, jwt_secret=secret)

    challenge = _sign_jwt({"sub": "00000000-0000-4000-8000-0000000000a1", "email": "x@y.com", "exp": 9_999_999_999, "type": "2fa_challenge"}, secret)
    assert await nlq_router._extract_user_id(_fake_request(challenge)) is None  # type: ignore[arg-type]

    access = _sign_jwt({"sub": "00000000-0000-4000-8000-0000000000a1", "email": "x@y.com", "exp": 9_999_999_999}, secret)
    assert await nlq_router._extract_user_id(_fake_request(access)) == "00000000-0000-4000-8000-0000000000a1"  # type: ignore[arg-type]


def _client(valkey: AsyncMock | None):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.nlq.config import NLQConfig
    from api.routers import nlq as nlq_router

    nlq_router.configure(NLQConfig(), engine=None, valkey=valkey, jwt_secret=None)
    app = FastAPI()
    app.include_router(nlq_router.router)
    return TestClient(app)


def test_every_pane_graph_explorer_ships_is_accepted() -> None:
    panes = ["explore", "trends", "path", "search", "insights", "genres", "credits", "fit", "collection", "wantlist", "recommendations", "gaps"]
    with _client(None) as client:
        for pane in panes:
            assert client.get("/api/nlq/suggestions", params={"pane": pane}).status_code == 200, pane


def test_an_unknown_pane_is_refused_and_nothing_is_cached() -> None:
    valkey = AsyncMock()
    valkey.get = AsyncMock(return_value=None)
    with _client(valkey) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "p" * 5000})
    assert response.status_code == 422
    valkey.get.assert_not_awaited()
    valkey.setex.assert_not_awaited()


def test_a_focus_over_255_characters_is_answered_but_never_cached() -> None:
    """graph-explorer sends the open node's name by itself, so a long real name must not become a 422."""
    valkey = AsyncMock()
    valkey.get = AsyncMock(return_value=None)
    with _client(valkey) as client:
        response = client.get("/api/nlq/suggestions", params={"pane": "explore", "focus": "N" * 300, "focus_type": "artist"})
        long_type = client.get("/api/nlq/suggestions", params={"pane": "explore", "focus": "Kraftwerk", "focus_type": "t" * 300})
    assert response.status_code == 200
    assert len(response.json()["suggestions"]) >= 4
    assert long_type.status_code == 200
    valkey.get.assert_not_awaited()
    valkey.setex.assert_not_awaited()


def test_the_suggestions_key_does_not_grow_with_the_focus() -> None:
    from api.routers.nlq import _suggestions_key

    assert len(_suggestions_key("explore", "N" * 255, "artist")) == len(_suggestions_key("explore", "a", "artist"))
