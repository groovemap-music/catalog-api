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


@pytest.mark.parametrize("safe", ENCODINGS)
@pytest.mark.parametrize("suffix", ["", "/profile", "/timeline"])
def test_credits_person_routes_take_a_name_with_a_slash(test_client: TestClient, safe: str, suffix: str) -> None:
    """Each route is reached with the whole name, however the slash was sent, and no route shadows another."""
    seen: list[str] = []

    async def record(_driver: Any, name: str, *_args: Any, **_kwargs: Any) -> Any:
        seen.append(name)
        return None

    with (
        patch("api.routers.credits._neo4j_driver", object()),
        patch("api.routers.credits.get_person_credits", record),
        patch("api.routers.credits.get_person_profile", record),
        patch("api.routers.credits.get_person_timeline", record),
    ):
        test_client.get(f"/api/credits/person/{quote('AC/DC', safe=safe)}{suffix}")
        # A name that itself ends in a sub-route name is that sub-route; repeating the suffix asks for the person.
        test_client.get(f"/api/credits/person/{quote('x/profile', safe=safe)}/profile")

    assert seen[0] == "AC/DC"
    assert seen[1] == "x/profile"


def test_credits_person_suffix_selects_the_route_not_the_name(test_client: TestClient) -> None:
    calls: dict[str, list[str]] = {"credits": [], "profile": [], "timeline": []}

    def recorder(kind: str) -> Any:
        async def record(_driver: Any, name: str, *_args: Any, **_kwargs: Any) -> Any:
            calls[kind].append(name)
            return None

        return record

    with (
        patch("api.routers.credits._neo4j_driver", object()),
        patch("api.routers.credits.get_person_credits", recorder("credits")),
        patch("api.routers.credits.get_person_profile", recorder("profile")),
        patch("api.routers.credits.get_person_timeline", recorder("timeline")),
    ):
        test_client.get("/api/credits/person/Bob%20Ludwig/profile")
        test_client.get("/api/credits/person/Bob%20Ludwig/timeline")
        test_client.get("/api/credits/person/a%2Fb/profile")
        test_client.get("/api/credits/person/a%2Fprofile")

    assert calls["profile"] == ["Bob Ludwig", "a/b", "a"]
    assert calls["timeline"] == ["Bob Ludwig"]
    assert calls["credits"] == []


@pytest.mark.parametrize("path", [*DOT_PATHS, ""])
@pytest.mark.parametrize("suffix", ["", "/profile", "/timeline"])
def test_credits_person_refuses_dot_segments_and_an_empty_name(test_client: TestClient, path: str, suffix: str) -> None:
    query = AsyncMock()
    with (
        patch("api.routers.credits._neo4j_driver", object()),
        patch("api.routers.credits.get_person_credits", query),
        patch("api.routers.credits.get_person_profile", query),
        patch("api.routers.credits.get_person_timeline", query),
    ):
        response = test_client.get(f"/api/credits/person/{path}{suffix}")

    assert response.status_code == 404
    query.assert_not_awaited()


@pytest.mark.parametrize("safe", ENCODINGS)
def test_collaborators_takes_an_id_with_a_slash(test_client: TestClient, safe: str) -> None:
    seen: list[str] = []

    async def identity(_driver: Any, artist_id: str) -> dict[str, Any] | None:
        seen.append(artist_id)
        return None

    with (
        patch("api.routers.explore._neo4j_driver", object()),
        patch("api.routers.explore.collaborator_queries.get_artist_identity", identity),
    ):
        response = test_client.get(f"/api/collaborators/{quote('AC/DC', safe=safe)}")

    assert seen == ["AC/DC"]
    assert response.status_code == 404


@pytest.mark.parametrize("path", [*DOT_PATHS, ""])
def test_collaborators_refuses_dot_segments_and_an_empty_id(test_client: TestClient, path: str) -> None:
    identity = AsyncMock()
    with (
        patch("api.routers.explore._neo4j_driver", object()),
        patch("api.routers.explore.collaborator_queries.get_artist_identity", identity),
    ):
        response = test_client.get(f"/api/collaborators/{path}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    identity.assert_not_awaited()


def test_contracts_declare_the_slash_routes() -> None:
    root = Path(__file__).parents[1] / "api/contracts"
    explorer = json.loads((root / "graph-explorer/v1/routes.json").read_text())["operations"]
    mcp = json.loads((root / "mcp-server/v1/routes.json").read_text())["operations"]
    assert explorer["credits_person"]["path"] == "/api/credits/person/{name:path}"
    assert explorer["credits_profile"]["path"] == "/api/credits/person/{name:path}/profile"
    assert explorer["credits_timeline"]["path"] == "/api/credits/person/{name:path}/timeline"
    assert explorer["collaborators"]["path"] == "/api/collaborators/{artist_id:path}"
    assert mcp["collaborators"]["path"] == "/api/collaborators/{artist_id:path}"
