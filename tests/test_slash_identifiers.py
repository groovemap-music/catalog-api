"""Identifiers that contain ``/`` are carried by the lookup and node routes; dot segments are not."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import UUID

import pytest
from fastapi.testclient import TestClient


NATIVE_ID = UUID("018f4e3a-0000-7000-8000-000000000001")
RELEASE = {"id": "1", "source": "discogs", "title": "A", "artist": "B", "year": 1975, "media_families": ["vinyl"]}

# The separator sent percent-encoded (what mcp-server does) and as written (what a proxy that
# decodes and re-sends does).
ENCODINGS = [pytest.param("", id="encoded"), pytest.param("/", id="literal")]

# Each arrives at the route, after one percent-decoding, as a path with a "." or ".." segment.
# "%2E" keeps the HTTP client from collapsing the segment before it is sent.
DOT_PATHS = ["%2E", "%2E%2E", "%2E%2E%2Fx", "x%2F%2E%2E", "a%2F%2E%2Fb", "x%5C%2E%2E"]


@pytest.mark.parametrize("safe", ENCODINGS)
@pytest.mark.parametrize(
    ("provider", "value", "normalized"),
    [
        ("catalog_number", "ABC 123/45", "ABC 123/45"),
        ("matrix", "A1/B1 SIDE", "A1/B1 SIDE"),
        ("catalog_number", "PB//41447/", "PB//41447/"),
    ],
)
def test_lookup_returns_the_record_for_a_value_with_a_slash(test_client: TestClient, safe: str, provider: str, value: str, normalized: str) -> None:
    async def resolve(_pool: Any, asked_provider: str, external_id: str) -> UUID | None:
        return NATIVE_ID if (asked_provider, external_id) == (provider, normalized) else None

    with (
        patch("api.routers.lookup.resolve_alias_native_id", resolve),
        patch("api.routers.lookup.releases_for_native_id", AsyncMock(return_value=[RELEASE])),
    ):
        response = test_client.get(f"/api/lookup/{provider}/{quote(value, safe=safe)}")

    assert response.status_code == 200
    assert response.json()["value"] == value
    assert response.json()["releases"] == [RELEASE]


@pytest.mark.parametrize("safe", ENCODINGS)
@pytest.mark.parametrize(
    ("entity_type", "node_id"),
    [("genre", "Funk / Soul"), ("style", "AOR/Arena Rock"), ("genre", "a..b/...")],
)
def test_node_returns_the_record_for_an_id_with_a_slash(test_client: TestClient, safe: str, entity_type: str, node_id: str) -> None:
    async def details(_driver: Any, asked: str) -> dict[str, Any] | None:
        return {"id": node_id, "name": node_id} if asked == node_id else None

    with patch.dict("api.routers.explore.DETAILS_DISPATCH", {entity_type: details}):
        response = test_client.get(f"/api/node/{quote(node_id, safe=safe)}?type={entity_type}")

    assert response.status_code == 200
    assert response.json() == {"id": node_id, "name": node_id}


@pytest.mark.parametrize("path", [*DOT_PATHS, ""])
def test_lookup_refuses_dot_segments_and_an_empty_value(test_client: TestClient, path: str) -> None:
    with patch("api.routers.lookup.resolve_alias_native_id", AsyncMock()) as resolve:
        response = test_client.get(f"/api/lookup/catalog_number/{path}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    resolve.assert_not_awaited()


@pytest.mark.parametrize("path", [*DOT_PATHS, ""])
def test_node_refuses_dot_segments_and_an_empty_id(test_client: TestClient, path: str) -> None:
    details = AsyncMock()
    with patch.dict("api.routers.explore.DETAILS_DISPATCH", {"genre": details}):
        response = test_client.get(f"/api/node/{path}?type=genre")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    details.assert_not_awaited()


@pytest.mark.parametrize("consumer", ["graph-explorer", "mcp-server"])
def test_contract_promises_a_slash_on_both_routes(test_client: TestClient, consumer: str) -> None:
    """The registry declares ``:path``, and the served route at that template takes a slash."""
    contract = Path(__file__).parents[1] / f"api/contracts/{consumer}/v1/routes.json"
    operations = json.loads(contract.read_text())["operations"]
    assert operations["node"]["path"] == "/api/node/{node_id:path}"
    assert operations["lookup"]["path"] == "/api/lookup/{provider}/{value:path}"

    node = operations["node"]["path"].replace("{node_id:path}", "a%2Fb")
    lookup = operations["lookup"]["path"].replace("{provider}", "matrix").replace("{value:path}", "a%2Fb")
    with (
        patch.dict("api.routers.explore.DETAILS_DISPATCH", {"genre": AsyncMock(return_value={"id": "a/b"})}),
        patch("api.routers.lookup.resolve_alias_native_id", AsyncMock(return_value=NATIVE_ID)),
        patch("api.routers.lookup.releases_for_native_id", AsyncMock(return_value=[RELEASE])),
    ):
        assert test_client.get(f"{node}?type=genre").status_code == 200
        assert test_client.get(lookup).status_code == 200
