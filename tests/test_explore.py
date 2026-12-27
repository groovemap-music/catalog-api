"""Tests for explore endpoints in the API service (api/routers/explore.py)."""

import json
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.queries import collaborator_queries, genre_tree_queries


class TestAutocompleteEndpoint:
    """Tests for GET /api/autocomplete."""

    def test_autocomplete_artist_success(self, test_client: TestClient) -> None:
        sample = [{"id": "1", "name": "Radiohead", "score": 1.0}]
        mock_func = AsyncMock(return_value=sample)
        with patch.dict("api.routers.explore.AUTOCOMPLETE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/autocomplete?q=radio&type=artist&limit=10")
        assert response.status_code == 200
        data = response.json()
        assert "results" in data

    @pytest.mark.parametrize(
        ("entity_type", "query", "sample"),
        [
            ("genre", "ambient", {"id": "Ambient", "name": "Ambient", "score": 1.0}),
            ("label", "warp", {"id": "100", "name": "Warp Records", "score": 0.9}),
            ("style", "techno", {"id": "Techno", "name": "Techno", "score": 0.8}),
        ],
    )
    def test_autocomplete_supported_catalog_types(
        self,
        test_client: TestClient,
        entity_type: str,
        query: str,
        sample: dict[str, Any],
    ) -> None:
        mock_func = AsyncMock(return_value=[sample])
        with patch.dict("api.routers.explore.AUTOCOMPLETE_DISPATCH", {entity_type: mock_func}):
            response = test_client.get(f"/api/autocomplete?q={query}&type={entity_type}&limit=7")

        assert response.status_code == 200
        assert response.json() == {"results": [sample]}
        mock_func.assert_awaited_once_with(ANY, query, 7)

    def test_autocomplete_minimum_length_validation(self, test_client: TestClient) -> None:
        response = test_client.get("/api/autocomplete?q=ab")
        assert response.status_code == 422

    def test_autocomplete_invalid_type(self, test_client: TestClient) -> None:
        response = test_client.get("/api/autocomplete?q=test&type=invalid")
        assert response.status_code == 400
        assert "error" in response.json()

    def test_autocomplete_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/autocomplete?q=test&type=artist")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original

    def test_autocomplete_uses_cache(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        sample = [{"id": "1", "name": "Cached", "score": 1.0}]
        cache_key = explore_module._get_cache_key("cached", "artist", 10)
        explore_module._autocomplete_cache[cache_key] = sample
        try:
            response = test_client.get("/api/autocomplete?q=cached&type=artist&limit=10")
            assert response.status_code == 200
            assert response.json()["results"] == sample
        finally:
            explore_module._autocomplete_cache.pop(cache_key, None)

    def test_a_new_import_state_misses_the_in_process_cache(self, test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """A record that returned to Discogs shows up in autocomplete after the next import, without a restart."""
        import api.import_cache as import_cache
        import api.routers.explore as explore_module

        monkeypatch.setattr(import_cache, "_observed_state", "1|removed-1")
        stale_key = explore_module._get_cache_key("returned", "artist", 10)
        explore_module._autocomplete_cache[stale_key] = []  # cached while the artist was removed
        fresh = [{"id": "7", "name": "Returned", "score": 1.0}]
        try:
            monkeypatch.setattr(import_cache, "_observed_state", "2|removed-1")
            with patch.dict("api.routers.explore.AUTOCOMPLETE_DISPATCH", {"artist": AsyncMock(return_value=fresh)}):
                response = test_client.get("/api/autocomplete?q=returned&type=artist&limit=10")
            assert response.status_code == 200
            assert response.json()["results"] == fresh
        finally:
            explore_module._autocomplete_cache.pop(stale_key, None)
            explore_module._autocomplete_cache.pop(explore_module._get_cache_key("returned", "artist", 10), None)


class TestExploreEndpoint:
    """Tests for GET /api/explore."""

    def test_explore_artist_found(self, test_client: TestClient) -> None:
        result = {"id": 1, "name": "Radiohead", "release_count": 10, "label_count": 2, "alias_count": 0}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/explore?name=Radiohead&type=artist")
        assert response.status_code == 200
        data = response.json()
        assert data["center"]["name"] == "Radiohead"
        assert "categories" in data

    @pytest.mark.parametrize(
        ("entity_type", "name", "result", "expected_categories"),
        [
            (
                "genre",
                "Rock",
                {"id": "Rock", "name": "Rock", "release_count": 10, "artist_count": 4, "label_count": 3, "style_count": 2},
                {"releases", "artists", "labels", "styles"},
            ),
            (
                "style",
                "Techno",
                {"id": "Techno", "name": "Techno", "release_count": 8, "artist_count": 5, "label_count": 2, "genre_count": 1},
                {"releases", "artists", "labels", "genres"},
            ),
        ],
    )
    def test_explore_genre_and_style_success(
        self,
        test_client: TestClient,
        entity_type: str,
        name: str,
        result: dict[str, Any],
        expected_categories: set[str],
    ) -> None:
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {entity_type: mock_func}):
            response = test_client.get(f"/api/explore?name={name}&type={entity_type}")

        assert response.status_code == 200
        data = response.json()
        assert data["center"] == {"id": str(result["id"]), "name": name, "type": entity_type}
        assert {category["category"] for category in data["categories"]} == expected_categories

    def test_explore_not_found_404(self, test_client: TestClient) -> None:
        mock_func = AsyncMock(return_value=None)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/explore?name=Unknown&type=artist")
        assert response.status_code == 404

    def test_explore_invalid_type(self, test_client: TestClient) -> None:
        response = test_client.get("/api/explore?name=test&type=invalid")
        assert response.status_code == 400

    def test_explore_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/explore?name=test&type=artist")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestExploreLabelFallback:
    """Tests for explore_label pre-computed vs fallback paths."""

    def test_explore_label_with_precomputed_stats(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Label with pre-computed stats reads properties directly."""
        mock_valkey.get = AsyncMock(return_value=None)
        result: dict[str, Any] = {"id": "1", "name": "Hooj Choons", "release_count": 500, "artist_count": 80, "genre_count": 5}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"label": mock_func}):
            response = test_client.get("/api/explore?name=Hooj Choons&type=label")
        assert response.status_code == 200
        data = response.json()
        assert data["center"]["name"] == "Hooj Choons"

    def test_explore_label_fallback_no_precomputed(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Label without pre-computed stats falls back to live traversal."""
        mock_valkey.get = AsyncMock(return_value=None)
        # Simulate label without pre-computed stats (release_count=None)
        result: dict[str, Any] = {"id": "1", "name": "New Label", "release_count": 50, "artist_count": 10, "genre_count": 3}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"label": mock_func}):
            response = test_client.get("/api/explore?name=New Label&type=label")
        assert response.status_code == 200


class TestExpandEndpoint:
    """Tests for GET /api/expand."""

    def test_expand_success(self, test_client: TestClient) -> None:
        mock_query = AsyncMock(return_value=[{"id": "r1", "name": "OK Computer"}])
        mock_count = AsyncMock(return_value=1)
        type_cats = {"releases": mock_query}
        count_cats = {"releases": mock_count}
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"artist": type_cats}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"artist": count_cats}),
        ):
            response = test_client.get("/api/expand?node_id=Radiohead&type=artist&category=releases")
        assert response.status_code == 200
        data = response.json()
        assert "children" in data
        assert "total" in data

    # ``rows`` is what the page read returns when asked for one row past the page; ``children`` what is shown.
    @pytest.mark.parametrize(
        ("limit", "offset", "rows", "children", "total", "has_more"),
        [
            (50, 0, [{"id": "1"}, {"id": "2"}], [{"id": "1"}, {"id": "2"}], 2, False),
            (1, 0, [{"id": "1"}, {"id": "2"}], [{"id": "1"}], 2, True),
            (1, 1, [{"id": "2"}], [{"id": "2"}], 2, False),
            (25, 50, [], [], 50, False),
            # A stored total too high (it still counts records Discogs removed, docs/removed-records.md) never
            # promises a next page that is empty: has_more follows the rows, not the total.
            (1, 1, [{"id": "2"}], [{"id": "2"}], 10, False),
            (2, 0, [{"id": "1"}], [{"id": "1"}], 10, False),
        ],
    )
    def test_expand_pagination_contract(
        self,
        test_client: TestClient,
        limit: int,
        offset: int,
        rows: list[dict[str, str]],
        children: list[dict[str, str]],
        total: int,
        has_more: bool,
    ) -> None:
        mock_query = AsyncMock(return_value=rows)
        mock_count = AsyncMock(return_value=total)
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"artist": {"releases": mock_query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"artist": {"releases": mock_count}}),
        ):
            response = test_client.get(f"/api/expand?node_id=artist-1&type=artist&category=releases&limit={limit}&offset={offset}")

        assert response.status_code == 200
        assert response.json() == {
            "children": children,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
        }
        mock_query.assert_awaited_once_with(ANY, "artist-1", limit + 1, offset, before_year=None)
        mock_count.assert_awaited_once_with(ANY, "artist-1", before_year=None)

    def test_expand_invalid_type(self, test_client: TestClient) -> None:
        response = test_client.get("/api/expand?node_id=x&type=invalid&category=releases")
        assert response.status_code == 400

    def test_expand_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/expand?node_id=x&type=artist&category=releases")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestTrendsEndpoint:
    """Tests for GET /api/trends."""

    def test_trends_success(self, test_client: TestClient) -> None:
        mock_func = AsyncMock(return_value=[{"year": 2000, "count": 5}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/trends?name=Radiohead&type=artist")
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Radiohead"
        assert "data" in data

    def test_trends_invalid_type(self, test_client: TestClient) -> None:
        response = test_client.get("/api/trends?name=test&type=invalid")
        assert response.status_code == 400

    def test_trends_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/trends?name=test&type=artist")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestTrendsCaching:
    """Tests for Valkey caching on genre/style trends."""

    @pytest.fixture(autouse=True)
    def _store_every_result(self) -> Any:
        """These tests use instant fake queries; the cost rule has its own tests (``test_cache_budget.py``)."""
        with patch("api.routers.explore._MIN_CACHE_RELEASES", 0):
            yield

    def test_trends_genre_cache_hit(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Cached genre trends should be returned without calling the query function."""

        cached = {"name": "Electronic", "type": "genre", "data": [{"year": 2000, "count": 5}]}
        mock_valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.get("/api/trends?name=Electronic&type=genre")
        assert response.status_code == 200
        assert response.json() == cached

    def test_trends_genre_cache_miss_stores_result(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """On cache miss, query result should be stored in Valkey."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_func = AsyncMock(return_value=[{"year": 2000, "count": 5}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"genre": mock_func}):
            response = test_client.get("/api/trends?name=Electronic&type=genre")
        assert response.status_code == 200
        mock_valkey.setex.assert_called_once()
        call_args = mock_valkey.setex.call_args
        assert call_args[0][0] == "trends:genre:name:Electronic"

    def test_trends_artist_skips_cache(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Artist trends should NOT be cached (only genre/style)."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_func = AsyncMock(return_value=[{"year": 2000, "count": 5}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/trends?name=Radiohead&type=artist")
        assert response.status_code == 200
        mock_valkey.get.assert_not_called()
        mock_valkey.setex.assert_not_called()

    def test_trends_cache_get_failure_falls_through(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Valkey get failure should fall through to query."""
        mock_valkey.get = AsyncMock(side_effect=Exception("connection lost"))
        mock_func = AsyncMock(return_value=[{"year": 2000, "count": 5}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"genre": mock_func}):
            response = test_client.get("/api/trends?name=Electronic&type=genre")
        assert response.status_code == 200
        mock_func.assert_called_once()

    def test_trends_cache_set_failure_still_returns(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Valkey set failure should not prevent response."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_valkey.setex = AsyncMock(side_effect=Exception("connection lost"))
        mock_func = AsyncMock(return_value=[{"year": 2000, "count": 5}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"genre": mock_func}):
            response = test_client.get("/api/trends?name=Electronic&type=genre")
        assert response.status_code == 200

    def test_trends_label_cache_hit(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Cached label trends should be returned without calling the query function."""
        cached = {"name": "Reprise Records", "type": "label", "data": [{"year": 1970, "count": 100}]}
        mock_valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.get("/api/trends?name=Reprise Records&type=label")
        assert response.status_code == 200
        assert response.json() == cached

    def test_trends_label_cache_miss_stores_result(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """On label cache miss, query result should be stored in Valkey."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_func = AsyncMock(return_value=[{"year": 1970, "count": 100}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"label": mock_func}):
            response = test_client.get("/api/trends?name=Reprise Records&type=label")
        assert response.status_code == 200
        mock_valkey.setex.assert_called_once()
        assert mock_valkey.setex.call_args[0][0] == "trends:label:name:Reprise Records"

    def test_trends_label_by_id_passes_id_and_caches_per_id(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(return_value=None)
        mock_func = AsyncMock(return_value=[{"year": 1970, "count": 100}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"label": mock_func}):
            response = test_client.get("/api/trends?name=Same&type=label&id=L2")
        assert response.status_code == 200
        assert mock_func.call_args.kwargs == {"label_id": "L2"}
        assert mock_valkey.setex.call_args[0][0] == "trends:label:id:L2"
        assert json.loads(mock_valkey.setex.call_args[0][2])["name"] == ""  # no caller-supplied name is cached

    def test_trends_label_name_equal_to_another_labels_id_never_shares_a_cache_entry(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Label A is named '808'; label B has id '808'. Each gets its own series through a shared fake cache."""
        store: dict[str, str] = {}
        mock_valkey.get = AsyncMock(side_effect=lambda key: store.get(key))
        mock_valkey.setex = AsyncMock(side_effect=lambda key, _ttl, value: store.__setitem__(key, value))
        series = {"A": [{"year": 1990, "count": 1}], "808": [{"year": 2000, "count": 9}]}

        async def fake(_driver: Any, _name: str, label_id: str | None = None) -> list[dict[str, int]]:
            return series[label_id or "A"]  # a bare name resolves to label A (the only label named '808')

        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"label": fake}):
            by_name = test_client.get("/api/trends?name=808&type=label").json()
            by_id = test_client.get("/api/trends?name=Other&type=label&id=808").json()
            by_name_again = test_client.get("/api/trends?name=808&type=label").json()  # served from the cache
            by_id_again = test_client.get("/api/trends?name=Other&type=label&id=808").json()
        assert by_name["data"] == by_name_again["data"] == series["A"]
        assert by_id["data"] == by_id_again["data"] == series["808"]
        assert len(store) == 2

    def test_trends_label_id_cache_hit_echoes_this_callers_name(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(return_value=json.dumps({"name": "", "type": "label", "data": [{"year": 1970, "count": 1}]}))
        response = test_client.get("/api/trends?name=Same&type=label&id=L2")
        assert response.json()["name"] == "Same"

    def test_trends_label_ambiguous_name_is_409_with_candidates(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        from api.queries.neo4j_queries import AmbiguousLabelNameError

        mock_valkey.get = AsyncMock(return_value=None)
        err = AmbiguousLabelNameError("Same", [{"id": "L1", "name": "Same"}, {"id": "L2", "name": "Same"}])
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"label": AsyncMock(side_effect=err)}):
            response = test_client.get("/api/trends?name=Same&type=label")
        assert response.status_code == 409
        assert [c["id"] for c in response.json()["candidates"]] == ["L1", "L2"]
        mock_valkey.setex.assert_not_called()

    def test_trends_empty_result_is_answered_but_not_cached(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """A name with no trends spends no cache budget, and the response is the same."""
        mock_valkey.get = AsyncMock(return_value=None)
        with patch.dict("api.routers.explore.TRENDS_DISPATCH", {"label": AsyncMock(return_value=[])}):
            response = test_client.get("/api/trends?name=No Such Label&type=label")
        assert response.status_code == 200
        assert response.json() == {"name": "No Such Label", "type": "label", "data": []}
        mock_valkey.setex.assert_not_called()


class TestExploreCaching:
    """Tests for Valkey caching on artist/label explore endpoints."""

    @pytest.fixture(autouse=True)
    def _store_every_result(self) -> Any:
        """These tests use instant fake queries; the cost rule has its own tests (``test_cache_budget.py``)."""
        with patch("api.routers.explore._MIN_CACHE_RELEASES", 0):
            yield

    def test_explore_artist_cache_hit(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Cached artist explore should be returned without Neo4j query."""
        cached = {"center": {"id": "1", "name": "Radiohead", "type": "artist"}, "categories": []}
        mock_valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.get("/api/explore?name=Radiohead&type=artist")
        assert response.status_code == 200
        assert response.json() == cached

    def test_explore_label_cache_hit(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Cached label explore should be returned without Neo4j query."""
        cached = {"center": {"id": "1", "name": "Hooj Choons", "type": "label"}, "categories": []}
        mock_valkey.get = AsyncMock(return_value=json.dumps(cached))

        response = test_client.get("/api/explore?name=Hooj Choons&type=label")
        assert response.status_code == 200
        assert response.json() == cached

    def test_explore_artist_cache_miss_stores(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """On cache miss, explore result should be stored in Valkey."""
        mock_valkey.get = AsyncMock(return_value=None)
        result: dict[str, Any] = {"id": "1", "name": "Radiohead", "release_count": 50, "label_count": 5, "alias_count": 2}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/explore?name=Radiohead&type=artist")
        assert response.status_code == 200
        mock_valkey.setex.assert_called_once()
        assert mock_valkey.setex.call_args[0][0] == "explore:artist:name:Radiohead"

    def test_explore_genre_skips_cache(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Genre explore should NOT be cached (already uses pre-computed properties)."""
        mock_valkey.get = AsyncMock(return_value=None)
        result: dict[str, Any] = {"id": "Rock", "name": "Rock", "release_count": 100, "artist_count": 50, "label_count": 20, "style_count": 10}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"genre": mock_func}):
            response = test_client.get("/api/explore?name=Rock&type=genre")
        assert response.status_code == 200
        mock_valkey.get.assert_not_called()
        mock_valkey.setex.assert_not_called()

    def test_explore_cache_get_failure_falls_through(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Valkey get failure should fall through to Neo4j query."""
        mock_valkey.get = AsyncMock(side_effect=Exception("connection lost"))
        result: dict[str, Any] = {"id": "1", "name": "Radiohead", "release_count": 50, "label_count": 5, "alias_count": 2}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/explore?name=Radiohead&type=artist")
        assert response.status_code == 200
        mock_func.assert_called_once()

    def test_explore_cache_set_failure_still_returns(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Valkey set failure should not prevent response."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_valkey.setex = AsyncMock(side_effect=Exception("write failed"))
        result: dict[str, Any] = {"id": "1", "name": "Radiohead", "release_count": 50, "label_count": 5, "alias_count": 2}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/explore?name=Radiohead&type=artist")
        assert response.status_code == 200


class TestNodeDetailsEndpoint:
    """Tests for GET /api/node/{node_id}."""

    def test_node_found(self, test_client: TestClient) -> None:
        result: dict[str, Any] = {"id": "1", "name": "Radiohead", "type": "artist"}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.DETAILS_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/node/1?type=artist")
        assert response.status_code == 200

    @pytest.mark.parametrize(
        ("entity_type", "node_id", "result"),
        [
            ("artist", "1", {"id": "1", "name": "Radiohead", "release_count": 50, "label_count": 5, "alias_count": 2}),
            ("genre", "Electronic", {"id": "Electronic", "name": "Electronic", "artist_count": 100}),
            ("label", "100", {"id": "100", "name": "Warp Records", "release_count": 500}),
        ],
    )
    def test_non_release_node_details_unchanged(
        self,
        test_client: TestClient,
        entity_type: str,
        node_id: str,
        result: dict[str, Any],
    ) -> None:
        """Non-release node responses are unchanged — no ``media`` key is added."""
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.DETAILS_DISPATCH", {entity_type: mock_func}):
            response = test_client.get(f"/api/node/{node_id}?type={entity_type}")

        assert response.status_code == 200
        assert response.json() == result
        assert "media" not in response.json()
        mock_func.assert_awaited_once_with(ANY, node_id)

    def test_release_node_details_includes_media_from_postgres(self, test_client: TestClient) -> None:
        """When PostgreSQL has a canonical media block, it is attached verbatim as ``media``."""
        neo4j_result: dict[str, Any] = {
            "id": "10",
            "name": "Selected Ambient Works",
            "year": 1992,
            "formats": ["Vinyl", "LP"],
        }
        media_block = {"taxonomy_version": "1", "items": [{"family": "vinyl", "medium": "vinyl_12"}], "families": ["vinyl"]}
        mock_details = AsyncMock(return_value=neo4j_result)
        mock_media = AsyncMock(return_value=media_block)
        with (
            patch.dict("api.routers.explore.DETAILS_DISPATCH", {"release": mock_details}),
            patch("api.routers.explore.get_release_media", mock_media),
        ):
            response = test_client.get("/api/node/10?type=release")

        assert response.status_code == 200
        body = response.json()
        assert body["media"] == media_block
        assert body["formats"] == ["Vinyl", "LP"]
        mock_media.assert_awaited_once_with(ANY, "10")

    def test_release_node_details_derives_media_fallback_when_null(self, test_client: TestClient) -> None:
        """When ``releases.media`` is NULL (or the row is missing), derive a fallback from ``formats``."""
        from common.media import legacy_format_names_to_media

        neo4j_result: dict[str, Any] = {
            "id": "20",
            "name": "Discovery",
            "year": 2001,
            "formats": ["Vinyl", "LP", "Album"],
        }
        mock_details = AsyncMock(return_value=neo4j_result)
        mock_media = AsyncMock(return_value=None)
        with (
            patch.dict("api.routers.explore.DETAILS_DISPATCH", {"release": mock_details}),
            patch("api.routers.explore.get_release_media", mock_media),
        ):
            response = test_client.get("/api/node/20?type=release")

        assert response.status_code == 200
        body = response.json()
        assert body["media"] == legacy_format_names_to_media(["Vinyl", "LP", "Album"])
        assert body["media"]["families"] == ["vinyl"]

    def test_release_node_details_media_key_never_omitted_with_no_formats(self, test_client: TestClient) -> None:
        """A release with no ``media`` row and no raw ``formats`` still gets a (empty) media block."""
        from common.media import legacy_format_names_to_media

        neo4j_result: dict[str, Any] = {"id": "30", "name": "Untitled", "year": None, "formats": None}
        mock_details = AsyncMock(return_value=neo4j_result)
        mock_media = AsyncMock(return_value=None)
        with (
            patch.dict("api.routers.explore.DETAILS_DISPATCH", {"release": mock_details}),
            patch("api.routers.explore.get_release_media", mock_media),
        ):
            response = test_client.get("/api/node/30?type=release")

        assert response.status_code == 200
        body = response.json()
        assert "media" in body
        assert body["media"] == legacy_format_names_to_media([])

    def test_node_not_found_404(self, test_client: TestClient) -> None:
        mock_func = AsyncMock(return_value=None)
        with patch.dict("api.routers.explore.DETAILS_DISPATCH", {"artist": mock_func}):
            response = test_client.get("/api/node/999?type=artist")
        assert response.status_code == 404

    def test_node_invalid_type(self, test_client: TestClient) -> None:
        response = test_client.get("/api/node/1?type=invalid")
        assert response.status_code == 400

    def test_node_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/node/1?type=artist")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestBuildCategories:
    """Tests for the _build_categories helper."""

    def test_artist_categories(self) -> None:
        from api.routers.explore import _build_categories

        result = {"release_count": 10, "label_count": 2, "alias_count": 3}
        cats = _build_categories("artist", result)
        assert len(cats) == 3
        assert cats[0]["category"] == "releases"
        assert cats[0]["count"] == 10

    def test_genre_categories(self) -> None:
        from api.routers.explore import _build_categories

        result = {"release_count": 5000, "artist_count": 100, "label_count": 50, "style_count": 20}
        cats = _build_categories("genre", result)
        assert len(cats) == 4
        assert any(c["category"] == "styles" for c in cats)

    def test_label_categories(self) -> None:
        from api.routers.explore import _build_categories

        result = {"release_count": 500, "artist_count": 80, "genre_count": 5}
        cats = _build_categories("label", result)
        assert len(cats) == 3
        assert any(c["category"] == "genres" for c in cats)

    def test_style_categories(self) -> None:
        from api.routers.explore import _build_categories

        result = {"release_count": 2000, "artist_count": 400, "label_count": 60, "genre_count": 4}
        cats = _build_categories("style", result)
        assert len(cats) == 4
        assert any(c["category"] == "genres" for c in cats)

    def test_unknown_type_returns_empty(self) -> None:
        from api.routers.explore import _build_categories

        cats = _build_categories("unknown", {"id": "x", "name": "x"})
        assert cats == []


class TestJWT:
    """Tests for the JWT helpers."""

    def test_b64url_decode_no_padding(self) -> None:
        import base64

        from api.auth import b64url_decode

        data = b'{"sub":"user-1"}'
        encoded = base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
        assert b64url_decode(encoded) == data

    def test_b64url_decode_with_padding_needed(self) -> None:
        # 1-byte payload needs 3 padding chars
        import base64

        from api.auth import b64url_decode

        data = b"x"
        encoded = base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
        assert b64url_decode(encoded) == data

    def test_verify_jwt_valid(self) -> None:
        from api.auth import decode_token
        from tests.conftest import make_test_jwt

        token = make_test_jwt()
        payload = decode_token(token, "test-jwt-secret-for-unit-tests-padded")
        assert payload is not None
        assert "sub" in payload

    def test_verify_jwt_wrong_secret(self) -> None:
        import pytest

        from api.auth import decode_token
        from tests.conftest import make_test_jwt

        token = make_test_jwt()
        with pytest.raises(ValueError):
            decode_token(token, "wrong-secret")

    def test_verify_jwt_invalid_format(self) -> None:
        import pytest

        from api.auth import decode_token

        with pytest.raises(ValueError):
            decode_token("not.a.valid.jwt.token", "secret")
        with pytest.raises(ValueError):
            decode_token("onlytwoparts.here", "secret")

    def test_verify_jwt_expired(self) -> None:
        import pytest

        from api.auth import decode_token
        from tests.conftest import make_test_jwt

        token = make_test_jwt(exp=1)  # Fixed epoch keeps the expiry case deterministic.
        with pytest.raises(ValueError, match="expired"):
            decode_token(token, "test-jwt-secret-for-unit-tests-padded")

    def test_verify_jwt_invalid_json_body(self) -> None:
        """Cover ValueError when body is not valid JSON."""
        import base64 as _b64
        import hashlib
        import hmac as _hmac

        import pytest

        from api.auth import decode_token

        secret = "test-secret"
        header_b64 = _b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
        # Valid base64 but not JSON
        body_b64 = _b64.urlsafe_b64encode(b"not-valid-json-{{{{").rstrip(b"=").decode()
        signing_input = f"{header_b64}.{body_b64}".encode("ascii")
        sig = _b64.urlsafe_b64encode(_hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()).rstrip(b"=").decode()
        with pytest.raises(Exception):  # noqa: B017
            decode_token(f"{header_b64}.{body_b64}.{sig}", secret)

    @pytest.mark.asyncio
    async def test_get_optional_user_no_credentials(self) -> None:
        from api.dependencies import get_optional_user

        result = await get_optional_user(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_get_optional_user_no_secret(self) -> None:
        from unittest.mock import MagicMock

        import api.dependencies as dependencies_module
        from api.dependencies import get_optional_user

        original = dependencies_module._jwt_secret
        dependencies_module._jwt_secret = None
        try:
            creds = MagicMock()
            creds.credentials = "some.token.here"
            result = await get_optional_user(creds)
            assert result is None
        finally:
            dependencies_module._jwt_secret = original

    @pytest.mark.asyncio
    async def test_get_optional_user_with_valid_creds(self) -> None:
        from unittest.mock import MagicMock

        import api.dependencies as dependencies_module
        from api.dependencies import get_optional_user
        from tests.conftest import make_test_jwt

        original = dependencies_module._jwt_secret
        dependencies_module._jwt_secret = "test-jwt-secret-for-unit-tests-padded"
        try:
            creds = MagicMock()
            creds.credentials = make_test_jwt()
            result = await get_optional_user(creds)
            assert result is not None
            assert "sub" in result
        finally:
            dependencies_module._jwt_secret = original


class TestAutocompleteCache:
    """Test cache eviction logic in the autocomplete endpoint."""

    def test_cache_eviction_when_full(self, test_client: TestClient) -> None:
        from unittest.mock import AsyncMock, patch

        import api.routers.explore as explore_module

        original_cache = explore_module._autocomplete_cache.copy()
        original_max = explore_module._AUTOCOMPLETE_CACHE_MAX

        try:
            # Fill the cache to its max capacity
            explore_module._AUTOCOMPLETE_CACHE_MAX = 4
            explore_module._autocomplete_cache.clear()
            for i in range(4):
                explore_module._autocomplete_cache[("key" + str(i), "artist", 10)] = [{"id": str(i)}]

            # Adding one more should trigger eviction (removes _MAX//4 = 1 item)
            mock_func = AsyncMock(return_value=[{"id": "new", "name": "New", "score": 1.0}])
            with patch.dict("api.routers.explore.AUTOCOMPLETE_DISPATCH", {"artist": mock_func}):
                response = test_client.get("/api/autocomplete?q=new&type=artist&limit=10")
            assert response.status_code == 200
            # Cache should have shrunk and then grown by one
            assert len(explore_module._autocomplete_cache) <= 4
        finally:
            explore_module._autocomplete_cache.clear()
            explore_module._autocomplete_cache.update(original_cache)
            explore_module._AUTOCOMPLETE_CACHE_MAX = original_max


class TestExpandInvalidCategory:
    """Test expand endpoint with valid type but invalid category."""

    def test_expand_valid_type_invalid_category(self, test_client: TestClient) -> None:
        response = test_client.get("/api/expand?node_id=Radiohead&type=artist&category=bogus")
        assert response.status_code == 400
        data = response.json()
        assert "error" in data
        assert "bogus" in data["error"]

    def test_expand_genre_invalid_category(self, test_client: TestClient) -> None:
        response = test_client.get("/api/expand?node_id=Rock&type=genre&category=nonexistent")
        assert response.status_code == 400


class TestGetOptionalUserInvalidToken:
    """Tests for get_optional_user with an invalid token (explore router)."""

    @pytest.mark.asyncio
    async def test_invalid_token_returns_none(self) -> None:
        """dependencies.py — bad Bearer token causes ValueError which returns None."""
        from unittest.mock import MagicMock

        import api.dependencies as dependencies_module
        from api.dependencies import get_optional_user

        original = dependencies_module._jwt_secret
        dependencies_module._jwt_secret = "test-jwt-secret-for-unit-tests-padded"
        try:
            creds = MagicMock()
            creds.credentials = "not.a.valid.jwt"
            result = await get_optional_user(creds)
            assert result is None
        finally:
            dependencies_module._jwt_secret = original


class TestYearRangeEndpoint:
    """Tests for GET /api/explore/year-range."""

    def test_year_range_success(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.get_year_range", AsyncMock(return_value={"min_year": 1950, "max_year": 2025})):
            response = test_client.get("/api/explore/year-range")
        assert response.status_code == 200
        data = response.json()
        assert data["min_year"] == 1950
        assert data["max_year"] == 2025

    def test_year_range_empty_graph(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.get_year_range", AsyncMock(return_value=None)):
            response = test_client.get("/api/explore/year-range")
        assert response.status_code == 200
        data = response.json()
        assert data["min_year"] is None

    def test_year_range_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/explore/year-range")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original

    def test_year_range_clamps_out_of_bounds(self, test_client: TestClient) -> None:
        """Years outside 1900-2030 are clamped to valid before_year bounds."""
        with patch("api.routers.explore.get_year_range", AsyncMock(return_value={"min_year": 198, "max_year": 5276})):
            response = test_client.get("/api/explore/year-range")
        assert response.status_code == 200
        data = response.json()
        assert data["min_year"] == 1900
        assert data["max_year"] == 2030


class TestGenreEmergenceEndpoint:
    """Tests for GET /api/explore/genre-emergence."""

    def test_genre_emergence_success(self, test_client: TestClient) -> None:
        mock_result = {
            "genres": [{"name": "Punk", "first_year": 1976}],
            "styles": [{"name": "Post-Punk", "first_year": 1978}],
        }
        with patch("api.routers.explore.get_genre_emergence", AsyncMock(return_value=mock_result)):
            response = test_client.get("/api/explore/genre-emergence?before_year=1980")
        assert response.status_code == 200
        data = response.json()
        assert len(data["genres"]) == 1
        assert len(data["styles"]) == 1

    def test_genre_emergence_requires_before_year(self, test_client: TestClient) -> None:
        response = test_client.get("/api/explore/genre-emergence")
        assert response.status_code == 422

    def test_genre_emergence_validation(self, test_client: TestClient) -> None:
        response = test_client.get("/api/explore/genre-emergence?before_year=1899")
        assert response.status_code == 422

    def test_genre_emergence_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/explore/genre-emergence?before_year=1980")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestPathEndpoint:
    """Tests for GET /api/path."""

    def test_path_found(self, test_client: TestClient) -> None:
        from_result = {"id": 1, "name": "Miles Davis"}
        to_result = {"id": 2, "name": "Daft Punk"}
        path_data = {
            "nodes": [
                {"id": "1", "name": "Miles Davis", "labels": ["Artist"]},
                {"id": "201", "name": "Kind of Blue", "labels": ["Release"]},
                {"id": "2", "name": "Daft Punk", "labels": ["Artist"]},
            ],
            "rels": ["BY", "BY"],
        }

        with (
            patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(side_effect=[from_result, to_result])}),
            patch("api.routers.explore.find_shortest_path", AsyncMock(return_value=path_data)),
        ):
            response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Daft+Punk&to_type=artist")

        assert response.status_code == 200
        data = response.json()
        assert data["found"] is True
        assert data["length"] == 2
        assert len(data["path"]) == 3
        assert data["path"][0]["rel"] is None
        assert data["path"][1]["rel"] == "BY"

    def test_path_not_found(self, test_client: TestClient) -> None:
        from_result = {"id": 1, "name": "Miles Davis"}
        to_result = {"id": 2, "name": "Daft Punk"}

        with (
            patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(side_effect=[from_result, to_result])}),
            patch("api.routers.explore.find_shortest_path", AsyncMock(return_value=None)),
        ):
            response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Daft+Punk&to_type=artist")

        assert response.status_code == 200
        data = response.json()
        assert data["found"] is False
        assert data["length"] is None
        assert data["path"] == []

    def test_a_removed_label_picked_by_id_is_a_404_that_says_so(self, test_client: TestClient) -> None:
        """Not "no path": that would read as a fact about the music (docs/removed-records.md)."""
        gone = {"id": "L9", "name": "Gone", "removed_from_discogs": True, "removed_in_dump": "20260901"}
        path = AsyncMock()
        with (
            patch("api.routers.explore.EXPLORE_DISPATCH", {"label": AsyncMock(side_effect=[gone, {"id": "L1", "name": "Live"}])}),
            patch("api.routers.explore.find_shortest_path", path),
        ):
            response = test_client.get("/api/path?from_name=Gone&from_type=label&from_id=L9&to_name=Live&to_type=label&to_id=L1")
        assert response.status_code == 404
        assert response.json() == {"error": "Label 'Gone' was removed from Discogs", "removed_from_discogs": True, "removed_in_dump": "20260901"}
        path.assert_not_awaited()

    def test_an_endpoint_the_search_finds_removed_is_a_404_that_says_so(self, test_client: TestClient) -> None:
        from api.queries.neo4j_queries import PathEndpointRemovedError

        with (
            patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(side_effect=[{"id": 1, "name": "A"}, {"id": 2, "name": "B"}])}),
            patch("api.routers.explore.find_shortest_path", AsyncMock(side_effect=PathEndpointRemovedError("2"))),
        ):
            response = test_client.get("/api/path?from_name=A&from_type=artist&to_name=B&to_type=artist")
        assert response.status_code == 404
        assert response.json()["removed_from_discogs"] is True
        assert response.json()["error"] == "Artist 'B' was removed from Discogs"

    def test_path_from_entity_not_found_404(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(return_value=None)}):
            response = test_client.get("/api/path?from_name=Nobody&from_type=artist&to_name=Daft+Punk&to_type=artist")

        assert response.status_code == 404
        assert "error" in response.json()

    def test_path_to_entity_not_found_404(self, test_client: TestClient) -> None:
        from_result = {"id": 1, "name": "Miles Davis"}

        with patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(side_effect=[from_result, None])}):
            response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Nobody&to_type=artist")

        assert response.status_code == 404

    def test_path_max_depth_capped_at_15(self, test_client: TestClient) -> None:
        """FastAPI rejects max_depth > 15 with 422 (Query le=15 constraint)."""
        response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Daft+Punk&to_type=artist&max_depth=99")
        assert response.status_code == 422

    def test_path_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Daft+Punk&to_type=artist")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original

    def test_path_invalid_from_type_400(self, test_client: TestClient) -> None:
        response = test_client.get("/api/path?from_name=Miles+Davis&from_type=banana&to_name=Daft+Punk&to_type=artist")
        assert response.status_code == 400

    def test_path_invalid_to_type_400(self, test_client: TestClient) -> None:
        response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Daft+Punk&to_type=banana")
        assert response.status_code == 400

    def test_path_same_entity_length_zero(self, test_client: TestClient) -> None:
        entity = {"id": 1, "name": "Miles Davis"}
        path_data = {
            "nodes": [{"id": "1", "name": "Miles Davis", "labels": ["Artist"]}],
            "rels": [],
        }

        with (
            patch("api.routers.explore.EXPLORE_DISPATCH", {"artist": AsyncMock(side_effect=[entity, entity])}),
            patch("api.routers.explore.find_shortest_path", AsyncMock(return_value=path_data)),
        ):
            response = test_client.get("/api/path?from_name=Miles+Davis&from_type=artist&to_name=Miles+Davis&to_type=artist")

        assert response.status_code == 200
        data = response.json()
        assert data["found"] is True
        assert data["length"] == 0
        assert len(data["path"]) == 1


class TestExpandBeforeYearEndpoint:
    """Tests for before_year parameter on /api/expand."""

    def test_expand_with_before_year(self, test_client: TestClient) -> None:
        mock_query = AsyncMock(return_value=[{"id": "r1", "name": "The Bends", "type": "release", "year": 1995}])
        mock_count = AsyncMock(return_value=1)
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"artist": {"releases": mock_query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"artist": {"releases": mock_count}}),
        ):
            response = test_client.get("/api/expand?node_id=Radiohead&type=artist&category=releases&before_year=1997")
        assert response.status_code == 200
        mock_query.assert_called_once_with(ANY, "Radiohead", 51, 0, before_year=1997)
        mock_count.assert_called_once_with(ANY, "Radiohead", before_year=1997)

    def test_expand_without_before_year(self, test_client: TestClient) -> None:
        mock_query = AsyncMock(return_value=[])
        mock_count = AsyncMock(return_value=0)
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"artist": {"releases": mock_query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"artist": {"releases": mock_count}}),
        ):
            response = test_client.get("/api/expand?node_id=Radiohead&type=artist&category=releases")
        assert response.status_code == 200
        mock_query.assert_called_once_with(ANY, "Radiohead", 51, 0, before_year=None)
        mock_count.assert_called_once_with(ANY, "Radiohead", before_year=None)

    def test_expand_before_year_validation_too_low(self, test_client: TestClient) -> None:
        response = test_client.get("/api/expand?node_id=x&type=artist&category=releases&before_year=1899")
        assert response.status_code == 422

    def test_expand_before_year_validation_too_high(self, test_client: TestClient) -> None:
        response = test_client.get("/api/expand?node_id=x&type=artist&category=releases&before_year=2031")
        assert response.status_code == 422


class TestCollaboratorsEndpoint:
    """Tests for GET /api/collaborators/{artist_id}."""

    def test_collaborators_success(self, test_client: TestClient) -> None:
        identity = {"artist_id": "a1", "artist_name": "Miles Davis"}
        collabs = [{"artist_id": "a2", "artist_name": "John Coltrane", "release_count": 5}]
        total = 10

        with (
            patch("api.routers.explore.collaborator_queries.get_artist_identity", AsyncMock(return_value=identity)),
            patch("api.routers.explore.collaborator_queries.get_collaborators", AsyncMock(return_value=collabs)),
            patch("api.routers.explore.collaborator_queries.count_collaborators", AsyncMock(return_value=total)),
        ):
            response = test_client.get("/api/collaborators/a1?limit=20")

        assert response.status_code == 200
        data = response.json()
        assert data["artist_id"] == "a1"
        assert data["artist_name"] == "Miles Davis"
        assert data["collaborators"] == collabs
        assert data["total"] == 10

    def test_collaborators_limit_is_forwarded(self, test_client: TestClient) -> None:
        identity = {"artist_id": "a1", "artist_name": "Solo Artist"}
        collaborators = AsyncMock(return_value=[])
        with (
            patch("api.routers.explore.collaborator_queries.get_artist_identity", AsyncMock(return_value=identity)),
            patch("api.routers.explore.collaborator_queries.get_collaborators", collaborators),
            patch("api.routers.explore.collaborator_queries.count_collaborators", AsyncMock(return_value=0)),
        ):
            response = test_client.get("/api/collaborators/a1?limit=5")
        assert response.status_code == 200
        assert response.json()["collaborators"] == []
        collaborators.assert_awaited_once_with(ANY, "a1", limit=5)

    @pytest.mark.parametrize("limit", [0, 101])
    def test_collaborators_limit_bounds(self, test_client: TestClient, limit: int) -> None:
        assert test_client.get(f"/api/collaborators/a1?limit={limit}").status_code == 422

    def test_collaborators_not_found_404(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.collaborator_queries.get_artist_identity", AsyncMock(return_value=None)):
            response = test_client.get("/api/collaborators/unknown")

        assert response.status_code == 404
        assert "not found" in response.json()["error"]

    def test_collaborators_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/collaborators/a1")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original

    def test_collaborators_timeout_504(self, test_client: TestClient) -> None:
        from neo4j.exceptions import ClientError as Neo4jClientError

        exc = Neo4jClientError("TransactionTimedOut")
        with patch("api.routers.explore.collaborator_queries.get_artist_identity", AsyncMock(side_effect=exc)):
            response = test_client.get("/api/collaborators/a1")

        assert response.status_code == 504
        assert "timed out" in response.json()["error"]

    def test_collaborators_other_neo4j_error_returns_500(self, test_client: TestClient) -> None:
        from neo4j.exceptions import ClientError as Neo4jClientError

        exc = Neo4jClientError("SomeOtherError")
        with patch("api.routers.explore.collaborator_queries.get_artist_identity", AsyncMock(side_effect=exc)):
            response = test_client.get("/api/collaborators/a1")
        assert response.status_code == 500


class TestGenreTreeEndpoint:
    """Tests for GET /api/genre-tree: served from the stored tree, never a scan."""

    def test_genre_tree_success(self, test_client: TestClient) -> None:
        genres = [{"name": "Rock", "release_count": 1000, "styles": [{"name": "Punk", "release_count": 200}]}]
        with patch("api.routers.explore.genre_tree_store.get_genre_tree", AsyncMock(return_value=genres)):
            response = test_client.get("/api/genre-tree")

        assert response.status_code == 200
        assert response.json() == {"genres": genres}

    def test_genre_tree_empty(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.genre_tree_store.get_genre_tree", AsyncMock(return_value=[])):
            response = test_client.get("/api/genre-tree")
        assert response.status_code == 200
        assert response.json() == {"genres": []}

    def test_genre_tree_not_built_yet_is_503_with_retry_after(self, test_client: TestClient) -> None:
        from api.genre_tree_store import GenreTreeNotReadyError

        with patch("api.routers.explore.genre_tree_store.get_genre_tree", AsyncMock(side_effect=GenreTreeNotReadyError("cold"))):
            response = test_client.get("/api/genre-tree")
        assert response.status_code == 503
        assert "retry-after" in response.headers

    def test_genre_tree_request_never_queries_neo4j(self, test_client: TestClient) -> None:
        import api.genre_tree_store as store

        snapshot = store.Snapshot(genres=[{"name": "Jazz", "release_count": 5, "styles": []}], signature="1:5:0", built_at=0.0)
        with (
            patch.object(store, "_snapshot", snapshot),
            patch("api.queries.genre_tree_queries.build_genre_tree", AsyncMock(side_effect=AssertionError("scan on the request path"))),
            patch("api.queries.helpers.run_query", AsyncMock(side_effect=AssertionError("query on the request path"))),
        ):
            response = test_client.get("/api/genre-tree")
        assert response.status_code == 200
        assert response.json()["genres"][0]["name"] == "Jazz"


class TestGraphStatsEndpoint:
    """Tests for GET /api/graph/stats."""

    def test_graph_stats_success(self, test_client: TestClient) -> None:
        fake_counts = {"artists": 1000, "labels": 500, "releases": 5000, "masters": 2000, "genres": 15, "styles": 300}
        with patch("api.routers.explore.get_graph_stats", AsyncMock(return_value=fake_counts)):
            response = test_client.get("/api/graph/stats")
        assert response.status_code == 200
        data = response.json()
        assert data["total_entities"] == 8815
        assert data["counts"]["artists"] == 1000
        assert data["counts"]["genres"] == 15

    def test_graph_stats_empty_graph(self, test_client: TestClient) -> None:
        with patch("api.routers.explore.get_graph_stats", AsyncMock(return_value={})):
            response = test_client.get("/api/graph/stats")
        assert response.status_code == 200
        data = response.json()
        assert data["total_entities"] == 0
        assert data["counts"] == {}

    def test_graph_stats_no_driver_503(self, test_client: TestClient) -> None:
        import api.routers.explore as explore_module

        original = explore_module._neo4j_driver
        explore_module._neo4j_driver = None
        try:
            response = test_client.get("/api/graph/stats")
            assert response.status_code == 503
        finally:
            explore_module._neo4j_driver = original


class TestCollaboratorQueries:
    """Tests for api/queries/collaborator_queries.py functions."""

    @pytest.mark.asyncio
    async def test_get_artist_identity(self) -> None:
        expected = {"artist_id": "a1", "artist_name": "Miles Davis"}
        with patch("api.queries.collaborator_queries.run_single", AsyncMock(return_value=expected)) as mock_run:
            result = await collaborator_queries.get_artist_identity(MagicMock(), "a1")
        assert result == expected
        mock_run.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_artist_identity_not_found(self) -> None:
        with patch("api.queries.collaborator_queries.run_single", AsyncMock(return_value=None)):
            result = await collaborator_queries.get_artist_identity(MagicMock(), "unknown")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_collaborators(self) -> None:
        expected = [{"artist_id": "a2", "artist_name": "Coltrane", "release_count": 5}]
        with patch("api.queries.collaborator_queries.run_query", AsyncMock(return_value=expected)) as mock_run:
            result = await collaborator_queries.get_collaborators(MagicMock(), "a1", limit=10)
        assert result == expected
        mock_run.assert_called_once()
        _, kwargs = mock_run.call_args
        assert kwargs["artist_id"] == "a1"
        assert kwargs["limit"] == 10

    @pytest.mark.asyncio
    async def test_count_collaborators(self) -> None:
        with patch("api.queries.collaborator_queries.run_count", AsyncMock(return_value=42)) as mock_run:
            result = await collaborator_queries.count_collaborators(MagicMock(), "a1")
        assert result == 42
        mock_run.assert_called_once()


class TestGenreTreeQueries:
    """Tests for api/queries/genre_tree_queries.py (the scan semantics are proven on a real Neo4j)."""

    @pytest.mark.asyncio
    async def test_build_reads_counts_from_the_genre_nodes_and_scans_one_genre_at_a_time(self) -> None:
        genres = [{"name": "Jazz", "release_count": 5}, {"name": "Rock", "release_count": 9}]
        styles = {"Jazz": [{"name": "Bop", "release_count": 3}], "Rock": [{"name": "Punk", "release_count": 4}]}

        async def fake_run_query(_driver: Any, cypher: str, **params: Any) -> list[dict[str, Any]]:
            return genres if "RETURN g.name AS name, g.release_count" in cypher else styles[params["genre"]]

        with patch("api.queries.genre_tree_queries.run_query", AsyncMock(side_effect=fake_run_query)) as mock_run:
            tree = await genre_tree_queries.build_genre_tree(MagicMock())
        assert [g["name"] for g in tree] == ["Rock", "Jazz"]
        assert tree[0] == {"name": "Rock", "release_count": 9, "styles": styles["Rock"]}
        assert mock_run.await_count == 3  # one genre list, then one scan per genre
        assert all(c.kwargs["timeout"] <= 120.0 for c in mock_run.await_args_list)

    @pytest.mark.asyncio
    async def test_build_counts_a_genre_with_no_stored_count(self) -> None:
        async def fake_run_query(_driver: Any, cypher: str, **_params: Any) -> list[dict[str, Any]]:
            return [{"name": "Odd", "release_count": None}] if "RETURN g.name AS name" in cypher else []

        with (
            patch("api.queries.genre_tree_queries.run_query", AsyncMock(side_effect=fake_run_query)),
            patch("api.queries.genre_tree_queries.run_single", AsyncMock(return_value={"release_count": 7})),
        ):
            tree = await genre_tree_queries.build_genre_tree(MagicMock())
        assert tree == [{"name": "Odd", "release_count": 7, "styles": []}]


_NEO4J_RELEASE: dict[str, Any] = {"id": "10", "name": "Selected Ambient Works", "year": 1992, "formats": ["Vinyl"]}
_MEDIA_BLOCK: dict[str, Any] = {"taxonomy_version": "1", "items": [], "families": ["vinyl"]}
_IDENTIFIER_ITEMS: list[dict[str, Any]] = [
    {"type": "barcode", "value": "5 012394 144777", "description": None},
    {"type": "matrix_runout", "value": "PB 41447-A2", "description": "A side runout"},
]
_COMPANY_ITEMS: list[dict[str, Any]] = [{"name": "Damont", "discogs_id": 12345, "role": "Pressed By", "role_category": "pressing", "catno": None}]


class TestReleaseDetailCatalogBlocks:
    """ADR 0011: release detail carries `identifiers`, `companies`, and `country`."""

    def _get(self, test_client: TestClient, blocks: dict[str, Any]) -> dict[str, Any]:
        with (
            patch.dict("api.routers.explore.DETAILS_DISPATCH", {"release": AsyncMock(return_value=dict(_NEO4J_RELEASE))}),
            patch("api.routers.explore.get_release_media", AsyncMock(return_value=_MEDIA_BLOCK)),
            patch("api.routers.explore.get_release_catalog_blocks", AsyncMock(return_value=blocks)),
        ):
            response = test_client.get("/api/node/10?type=release")
        assert response.status_code == 200
        return dict(response.json())

    def test_release_detail_carries_all_three_blocks(self, test_client: TestClient) -> None:
        body = self._get(
            test_client,
            {"identifiers": _IDENTIFIER_ITEMS, "companies": _COMPANY_ITEMS, "country": "UK"},
        )

        assert body["identifiers"] == _IDENTIFIER_ITEMS
        assert body["companies"] == _COMPANY_ITEMS
        assert body["country"] == "UK"

    def test_release_without_blocks_still_carries_the_keys(self, test_client: TestClient) -> None:
        """Empty lists and a null country, so a consumer never branches on key presence."""
        body = self._get(test_client, {"identifiers": [], "companies": [], "country": None})

        assert body["identifiers"] == []
        assert body["companies"] == []
        assert body["country"] is None

    def test_the_blocks_are_additive_beside_media(self, test_client: TestClient) -> None:
        body = self._get(test_client, {"identifiers": [], "companies": [], "country": "UK"})

        assert body["media"] == _MEDIA_BLOCK
        assert body["name"] == "Selected Ambient Works"
        assert body["formats"] == ["Vinyl"]

    def test_blocks_are_read_for_the_requested_release(self, test_client: TestClient) -> None:
        mock_blocks = AsyncMock(return_value={"identifiers": [], "companies": [], "country": None})
        with (
            patch.dict("api.routers.explore.DETAILS_DISPATCH", {"release": AsyncMock(return_value=dict(_NEO4J_RELEASE))}),
            patch("api.routers.explore.get_release_media", AsyncMock(return_value=_MEDIA_BLOCK)),
            patch("api.routers.explore.get_release_catalog_blocks", mock_blocks),
        ):
            response = test_client.get("/api/node/10?type=release")

        mock_blocks.assert_awaited_once_with(ANY, "10")

        assert response.status_code == 200
        assert response.json()["identifiers"] == []
        assert response.json()["companies"] == []
        assert response.json()["country"] is None

    def test_non_release_detail_gains_none_of_them(self, test_client: TestClient) -> None:
        result = {"id": "1", "name": "Aphex Twin", "release_count": 50, "label_count": 5, "alias_count": 2}
        with patch.dict("api.routers.explore.DETAILS_DISPATCH", {"artist": AsyncMock(return_value=result)}):
            response = test_client.get("/api/node/1?type=artist")

        assert response.json() == result

    @pytest.mark.asyncio
    async def test_no_postgres_pool_yields_the_empty_answer(self) -> None:
        """The three keys are present even with no relational store configured."""
        import api.routers.explore as explore_router

        original = explore_router._pg_pool
        try:
            explore_router._pg_pool = None
            blocks = await explore_router._resolve_release_blocks("10")
        finally:
            explore_router._pg_pool = original

        assert blocks == {"identifiers": [], "companies": [], "country": None}


class TestLabelIdentity:
    """Labels sharing a name stay apart in /api/explore and /api/expand: by id, 409 on a bare ambiguous name."""

    @staticmethod
    def _ambiguous() -> Any:
        from api.queries.neo4j_queries import AmbiguousLabelNameError

        return AmbiguousLabelNameError("Same", [{"id": "L1", "name": "Same"}, {"id": "L2", "name": "Same"}])

    def test_explore_label_by_id_passes_id_and_caches_per_id(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(return_value=None)
        result: dict[str, Any] = {"id": "L2", "name": "Same", "release_count": 5, "artist_count": 1, "genre_count": 1}
        mock_func = AsyncMock(return_value=result)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"label": mock_func}), patch("api.routers.explore._MIN_CACHE_RELEASES", 0):
            response = test_client.get("/api/explore?name=Same&type=label&id=L2")
        assert response.status_code == 200
        assert response.json()["center"]["id"] == "L2"
        assert mock_func.call_args.kwargs == {"label_id": "L2"}
        assert mock_valkey.setex.call_args[0][0] == "explore:label:id:L2"

    def test_explore_label_ambiguous_name_is_409_with_candidates(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(return_value=None)
        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"label": AsyncMock(side_effect=self._ambiguous())}):
            response = test_client.get("/api/explore?name=Same&type=label")
        assert response.status_code == 409
        assert [c["id"] for c in response.json()["candidates"]] == ["L1", "L2"]
        mock_valkey.setex.assert_not_called()

    def test_explore_label_name_equal_to_another_labels_id_never_shares_a_cache_entry(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        """Label A is named '808'; label B has id '808'. Each gets its own center through a shared fake cache."""
        store: dict[str, str] = {}
        mock_valkey.get = AsyncMock(side_effect=lambda key: store.get(key))
        mock_valkey.setex = AsyncMock(side_effect=lambda key, _ttl, value: store.__setitem__(key, value))
        rows = {"A": {"id": "A", "name": "808", "release_count": 1}, "808": {"id": "808", "name": "Other", "release_count": 9}}

        async def fake(_driver: Any, _name: str, label_id: str | None = None) -> dict[str, Any]:
            return rows[label_id or "A"]

        with patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"label": fake}), patch("api.routers.explore._MIN_CACHE_RELEASES", 0):
            by_name = test_client.get("/api/explore?name=808&type=label").json()
            by_id = test_client.get("/api/explore?name=x&type=label&id=808").json()
            by_name_again = test_client.get("/api/explore?name=808&type=label").json()
            by_id_again = test_client.get("/api/explore?name=x&type=label&id=808").json()
        assert by_name["center"]["id"] == by_name_again["center"]["id"] == "A"
        assert by_id["center"]["id"] == by_id_again["center"]["id"] == "808"
        assert len(store) == 2

    def test_expand_label_by_id_skips_name_resolution(self, test_client: TestClient) -> None:
        query, count = AsyncMock(return_value=[{"id": "r1"}]), AsyncMock(return_value=1)
        resolve = AsyncMock()
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"label": {"releases": query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"label": {"releases": count}}),
            patch("api.routers.explore.resolve_label_id", resolve),
        ):
            response = test_client.get("/api/expand?node_id=Same&id=L2&type=label&category=releases")
        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert query.call_args.kwargs["label_id"] == count.call_args.kwargs["label_id"] == "L2"
        resolve.assert_not_called()

    def test_expand_label_unique_name_resolves_once_for_page_and_total(self, test_client: TestClient) -> None:
        query, count = AsyncMock(return_value=[{"id": "r1"}]), AsyncMock(return_value=1)
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"label": {"releases": query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"label": {"releases": count}}),
            patch("api.routers.explore.resolve_label_id", AsyncMock(return_value="L7")) as resolve,
        ):
            response = test_client.get("/api/expand?node_id=Unique&type=label&category=releases")
        assert response.status_code == 200
        assert resolve.await_count == 1
        assert query.call_args.kwargs["label_id"] == count.call_args.kwargs["label_id"] == "L7"

    def test_expand_label_ambiguous_name_is_409_with_candidates(self, test_client: TestClient) -> None:
        query, count = AsyncMock(), AsyncMock()
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"label": {"releases": query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"label": {"releases": count}}),
            patch("api.routers.explore.resolve_label_id", AsyncMock(side_effect=self._ambiguous())),
        ):
            response = test_client.get("/api/expand?node_id=Same&type=label&category=releases")
        assert response.status_code == 409
        assert [c["id"] for c in response.json()["candidates"]] == ["L1", "L2"]
        query.assert_not_called()

    def test_expand_cache_key_separates_a_label_id_from_a_name(self) -> None:
        from api.routers.explore import _expand_cache_key

        assert _expand_cache_key("label", "808", "releases", 50, 0, None) != _expand_cache_key("label", "808", "releases", 50, 0, None, by_id=True)

    def test_expand_non_label_types_get_no_label_id(self, test_client: TestClient) -> None:
        query, count = AsyncMock(return_value=[{"id": "r1"}]), AsyncMock(return_value=1)
        with (
            patch.dict("api.routers.explore.EXPAND_DISPATCH", {"artist": {"releases": query}}),
            patch.dict("api.routers.explore.COUNT_DISPATCH", {"artist": {"releases": count}}),
        ):
            test_client.get("/api/expand?node_id=Radiohead&id=L2&type=artist&category=releases")
        assert "label_id" not in query.call_args.kwargs


class TestPathLabelIdentity:
    """/api/path: labels sharing a name stay apart by from_id / to_id; a bare ambiguous name is 409 with candidates."""

    @staticmethod
    def _ambiguous() -> Any:
        from api.queries.neo4j_queries import AmbiguousLabelNameError

        return AmbiguousLabelNameError("Same", [{"id": "L1", "name": "Same"}, {"id": "L2", "name": "Same"}])

    @staticmethod
    def _label_rows() -> dict[str, dict[str, Any]]:
        return {"L1": {"id": "L1", "name": "Same"}, "L2": {"id": "L2", "name": "Same"}}

    @staticmethod
    def _fake_path(_driver: Any, from_id: str, to_id: str, **_kw: Any) -> dict[str, Any]:
        """A two-hop path that starts at ``from_id``, so each label's path is distinguishable."""
        return {
            "nodes": [
                {"id": from_id, "name": f"node-{from_id}", "labels": ["Label" if from_id.startswith("L") else "Artist"]},
                {"id": to_id, "name": f"node-{to_id}", "labels": ["Artist"]},
            ],
            "rels": ["ON"],
        }

    def test_path_from_id_selects_that_label_and_is_distinct_per_label(self, test_client: TestClient) -> None:
        rows = self._label_rows()

        async def explore_label(_driver: Any, _name: str, label_id: str | None = None) -> dict[str, Any]:
            return rows[label_id or "L1"]

        fsp = AsyncMock(side_effect=self._fake_path)
        with (
            patch.dict(
                "api.routers.explore.EXPLORE_DISPATCH", {"label": explore_label, "artist": AsyncMock(return_value={"id": "A9", "name": "Radiohead"})}
            ),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            by_l1 = test_client.get("/api/path?from_name=Same&from_type=label&from_id=L1&to_name=Radiohead&to_type=artist").json()
            by_l2 = test_client.get("/api/path?from_name=Same&from_type=label&from_id=L2&to_name=Radiohead&to_type=artist").json()
        assert by_l1["found"] is True and by_l2["found"] is True
        assert by_l1["path"][0]["id"] == "L1"
        assert by_l2["path"][0]["id"] == "L2"
        assert by_l1 != by_l2
        assert [c.args[1] for c in fsp.call_args_list] == ["L1", "L2"]

    def test_path_to_id_selects_that_label_and_is_distinct_per_label(self, test_client: TestClient) -> None:
        rows = self._label_rows()

        async def explore_label(_driver: Any, _name: str, label_id: str | None = None) -> dict[str, Any]:
            return rows[label_id or "L1"]

        fsp = AsyncMock(side_effect=self._fake_path)
        with (
            patch.dict(
                "api.routers.explore.EXPLORE_DISPATCH", {"label": explore_label, "artist": AsyncMock(return_value={"id": "A9", "name": "Radiohead"})}
            ),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            to_l1 = test_client.get("/api/path?from_name=Radiohead&from_type=artist&to_name=Same&to_type=label&to_id=L1").json()
            to_l2 = test_client.get("/api/path?from_name=Radiohead&from_type=artist&to_name=Same&to_type=label&to_id=L2").json()
        assert to_l1["path"][-1]["id"] == "L1"
        assert to_l2["path"][-1]["id"] == "L2"
        assert to_l1 != to_l2
        assert [c.args[2] for c in fsp.call_args_list] == ["L1", "L2"]

    def test_path_ambiguous_bare_label_name_is_409_with_candidates(self, test_client: TestClient) -> None:
        fsp = AsyncMock()
        with (
            patch.dict(
                "api.routers.explore.EXPLORE_DISPATCH",
                {"label": AsyncMock(side_effect=self._ambiguous()), "artist": AsyncMock(return_value={"id": "A9", "name": "Radiohead"})},
            ),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            response = test_client.get("/api/path?from_name=Same&from_type=label&to_name=Radiohead&to_type=artist")
        assert response.status_code == 409
        assert [c["id"] for c in response.json()["candidates"]] == ["L1", "L2"]
        assert "id=<label id>" in response.json()["error"]
        fsp.assert_not_called()

    def test_path_ambiguous_bare_to_name_is_409_with_candidates(self, test_client: TestClient) -> None:
        fsp = AsyncMock()
        with (
            patch.dict(
                "api.routers.explore.EXPLORE_DISPATCH",
                {"label": AsyncMock(side_effect=self._ambiguous()), "artist": AsyncMock(return_value={"id": "A9", "name": "Radiohead"})},
            ),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            response = test_client.get("/api/path?from_name=Radiohead&from_type=artist&to_name=Same&to_type=label")
        assert response.status_code == 409
        assert [c["id"] for c in response.json()["candidates"]] == ["L1", "L2"]
        fsp.assert_not_called()

    def test_path_unique_label_name_is_unchanged_and_passes_no_label_id(self, test_client: TestClient) -> None:
        explore_label = AsyncMock(return_value={"id": "L7", "name": "Unique"})
        fsp = AsyncMock(side_effect=self._fake_path)
        with (
            patch.dict(
                "api.routers.explore.EXPLORE_DISPATCH", {"label": explore_label, "artist": AsyncMock(return_value={"id": "A9", "name": "Radiohead"})}
            ),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            response = test_client.get("/api/path?from_name=Unique&from_type=label&to_name=Radiohead&to_type=artist")
        assert response.status_code == 200
        assert response.json()["found"] is True
        assert explore_label.call_args.args == (ANY, "Unique")
        assert "label_id" not in explore_label.call_args.kwargs
        assert fsp.call_args.args[1] == "L7"

    def test_path_id_is_ignored_when_type_is_not_label(self, test_client: TestClient) -> None:
        artist = AsyncMock(return_value={"id": "A9", "name": "Radiohead"})
        genre = AsyncMock(return_value={"id": "G1", "name": "Rock"})
        fsp = AsyncMock(side_effect=self._fake_path)
        with (
            patch.dict("api.routers.explore.EXPLORE_DISPATCH", {"artist": artist, "genre": genre}),
            patch("api.routers.explore.find_shortest_path", fsp),
        ):
            response = test_client.get("/api/path?from_name=Radiohead&from_type=artist&from_id=L2&to_name=Rock&to_type=genre&to_id=L9")
        assert response.status_code == 200
        assert "label_id" not in artist.call_args.kwargs
        assert "label_id" not in genre.call_args.kwargs
        assert fsp.call_args.args[1] == "A9"
