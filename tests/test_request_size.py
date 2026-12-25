"""Input size limits: field bounds on request models and the request body and URL caps (gm-catalog-api-wqq8)."""

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.api import app
from api.models import LoginRequest, RegisterRequest
from api.request_budgets import DEFAULT_MAX_REQUEST_BODY_BYTES, max_request_body_bytes
from api.request_size import RARITY_PAGE_PATH, RequestSizeLimitMiddleware
from api.routers.nlq import NLQQueryRequest
from tests.conftest import TEST_USER_EMAIL


_JSON = {"Content-Type": "application/json"}
_OBSERVATIONS_PATH = "/api/user/copies/22222222-2222-2222-2222-222222222222/observations"
# Bounded elsewhere: the query by the route (NLQ_MAX_QUERY_LENGTH, configurable), the context by a validator.
_BOUNDED_OUTSIDE_THE_SCHEMA = {("NLQQueryRequest", "query")}


def _long_email(length: int) -> str:
    domain = "@example.com"
    return "a" * (length - len(domain)) + domain


class TestFieldLimits:
    """The scenarios from the finding: each is a 422 before the database or the password hash is touched."""

    def test_over_long_email_is_refused_not_a_500(self, test_client: TestClient, mock_pool: MagicMock) -> None:
        response = test_client.post("/api/auth/register", json={"email": _long_email(300), "password": "cobalt heron lantern 42"})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "email"]
        mock_pool.connection.assert_not_called()

    @pytest.mark.parametrize("path", ["/api/auth/register", "/api/auth/login", "/api/admin/auth/login"])
    def test_over_long_password_is_refused(self, test_client: TestClient, mock_pool: MagicMock, path: str) -> None:
        response = test_client.post(path, json={"email": TEST_USER_EMAIL, "password": "p" * 1025})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "password"]
        mock_pool.connection.assert_not_called()

    def test_over_long_observation_value_is_refused(self, test_client: TestClient, mock_cur: MagicMock, auth_headers: dict[str, str]) -> None:
        body = {"kind": "matrix", "value": "v" * 4097, "source": "user"}
        response = test_client.post(_OBSERVATIONS_PATH, json=body, headers=auth_headers)
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "value"]
        mock_cur.execute.assert_not_called()

    def test_values_at_the_limit_are_accepted(self) -> None:
        request = RegisterRequest(email=_long_email(255), password="p" * 1024)
        assert len(request.email) == 255
        assert LoginRequest(email=f"  {_long_email(255).upper()}  ", password="p" * 1024).email == _long_email(255)

    def test_email_is_measured_after_lower_casing(self) -> None:
        # "İ".lower() is two characters, so 255 characters as sent no longer fit the column.
        with pytest.raises(ValidationError):
            RegisterRequest(email="İ" + _long_email(254), password="cobalt heron lantern 42")  # noqa: S106

    @pytest.mark.parametrize(
        "context",
        [{"entity_id": "x" * 501}, {"entity_type": "x" * 33}, {"entity_id": ["x" * 1000]}],
    )
    def test_nlq_context_reaching_the_model_prompt_is_bounded(self, context: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            NLQQueryRequest(query="who is this?", context=context)

    def test_nlq_context_accepts_an_ordinary_entity(self) -> None:
        context = {"entity_id": 108713, "entity_type": "artist"}
        assert NLQQueryRequest(query="who is this?", context=context).context == context

    def test_every_request_body_string_declares_a_bound(self) -> None:
        """A new body field cannot go in without a length limit (the rule mcp-server applies to tool arguments)."""
        document = app.openapi()
        schemas = document["components"]["schemas"]
        seen: set[str] = set()
        unbounded: list[tuple[str, str]] = []

        def walk(node: dict[str, Any], model: str, field: str) -> None:
            if ref := node.get("$ref"):
                name = ref.rsplit("/", 1)[1]
                if name not in seen:
                    seen.add(name)
                    for key, value in schemas[name].get("properties", {}).items():
                        walk(value, name, key)
                return
            for branch in node.get("anyOf", []):
                walk({"maxLength": node.get("maxLength"), **branch}, model, field)
            if items := node.get("items"):
                walk(items, model, field)
            for item in node.get("prefixItems", []):
                walk(item, model, field)
            if node.get("type") != "string" or node.get("maxLength") is not None:
                return
            if "enum" in node or "const" in node or node.get("format") in {"uuid", "date-time"}:
                return
            if node.get("pattern", "").startswith("^") and "{" in node.get("pattern", ""):
                return  # an anchored pattern with a repeat count
            unbounded.append((model, field))

        for path in document["paths"].values():
            for operation in path.values():
                for content in operation.get("requestBody", {}).get("content", {}).values():
                    walk(content["schema"], "body", "body")

        assert len(seen) > 15
        assert set(unbounded) - _BOUNDED_OUTSIDE_THE_SCHEMA == set()


def _chunks(size: int, chunk: int = 64 * 1024) -> Iterator[bytes]:
    for start in range(0, size, chunk):
        yield b"x" * min(chunk, size - start)


class TestRequestBodyLimit:
    @pytest.mark.parametrize("path", ["/api/auth/register", "/api/auth/login"])
    def test_huge_password_is_413(self, test_client: TestClient, mock_pool: MagicMock, path: str) -> None:
        response = test_client.post(path, json={"email": TEST_USER_EMAIL, "password": "p" * 20_000_000})
        assert response.status_code == 413
        assert response.json() == {"detail": f"Request body exceeds {DEFAULT_MAX_REQUEST_BODY_BYTES} bytes"}
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        mock_pool.connection.assert_not_called()

    def test_huge_observation_is_413(self, test_client: TestClient, mock_cur: MagicMock, auth_headers: dict[str, str]) -> None:
        body = {"kind": "matrix", "value": "v" * 5_000_000, "source": "user"}
        assert test_client.post(_OBSERVATIONS_PATH, json=body, headers=auth_headers).status_code == 413
        mock_cur.execute.assert_not_called()

    def test_chunked_body_with_no_declared_length_is_413(self, test_client: TestClient) -> None:
        response = test_client.post("/api/auth/login", content=_chunks(DEFAULT_MAX_REQUEST_BODY_BYTES + 1), headers=_JSON)
        assert response.status_code == 413

    def test_refusal_is_readable_by_an_allowed_browser_origin(self, test_client: TestClient) -> None:
        origin = "http://localhost:3000"
        response = test_client.post("/api/auth/login", content=b"x" * 300_000, headers={**_JSON, "Origin": origin})
        assert response.status_code == 413
        assert response.headers["access-control-allow-origin"] == origin

    def test_operator_can_change_the_limit(self, test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "16")
        assert test_client.post("/api/auth/login", json={"email": TEST_USER_EMAIL, "password": "p"}).status_code == 413
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "0")
        assert max_request_body_bytes() == DEFAULT_MAX_REQUEST_BODY_BYTES

    def test_rarity_page_takes_a_larger_body_than_other_routes(self, test_client: TestClient) -> None:
        counts = [[float(value), 1] for value in range(40_000)]
        distributions = {"artist": counts, "label": [], "genre": []}
        page = {"items": [], "next_after": None}
        with patch("api.routers.insights_compute.fetch_rarity_page", new=AsyncMock(return_value=page)):
            response = test_client.post(RARITY_PAGE_PATH, json=distributions)
        assert len(response.request.content) > DEFAULT_MAX_REQUEST_BODY_BYTES
        assert response.status_code == 200

    def test_over_long_url_is_414(self, test_client: TestClient) -> None:
        assert test_client.get("/api/search", params={"q": "q" * 40_000}).status_code == 414


class TestRequestSizeMiddleware:
    """The message handling a test client cannot produce."""

    @staticmethod
    async def _run(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        received: list[dict[str, Any]] = []
        sent: list[dict[str, Any]] = []
        incoming = iter(messages)

        async def downstream(_scope: Any, receive: Any, _send: Any) -> None:
            received.append(await receive())
            received.append(await receive())

        async def receive() -> dict[str, Any]:
            return next(incoming)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {"type": "http", "path": "/x", "headers": [], "query_string": b""}
        await RequestSizeLimitMiddleware(downstream)(scope, receive, send)
        return received, sent

    def test_replays_the_whole_body_then_passes_later_messages_through(self) -> None:
        received, sent = asyncio.run(
            self._run(
                [
                    {"type": "http.request", "body": b"ab", "more_body": True},
                    {"type": "http.request", "body": b"cd", "more_body": False},
                    {"type": "http.disconnect"},
                ]
            )
        )
        assert received == [{"type": "http.request", "body": b"abcd", "more_body": False}, {"type": "http.disconnect"}]
        assert sent == []

    def test_client_leaving_mid_body_never_reaches_the_application(self) -> None:
        received, sent = asyncio.run(self._run([{"type": "http.request", "body": b"ab", "more_body": True}, {"type": "http.disconnect"}]))
        assert received == []
        assert sent == []
