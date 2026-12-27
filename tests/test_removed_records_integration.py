"""Records Discogs removed are left out of graph reads, or shown marked, on a real Neo4j (gm-catalog-api-214a).

discogs-graph-enricher v0.11.0 sets ``removed_from_discogs = true`` and ``removed_in_dump`` on an Artist, Label, Master
or Release a complete dump no longer contains, and REMOVEs both when the record returns. The graph below holds all
three cases side by side: removed nodes, unmarked nodes (no property, as an older enricher wrote them, or an explicit
``false``), and a node that is marked and then returns. A mock cannot show the null-safe predicate, the planner or the
count store agree; docs/removed-records.md lists every read and its decision.

Nothing here touches a shared database: ``just test-integration`` starts throwaway containers.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from common import AsyncResilientNeo4jDriver

from api.queries import collaborator_queries, gap_queries, label_dna_queries, rarity_queries, strata_queries, user_queries
from api.queries import neo4j_queries as q
from api.queries.helpers import run_query
from api.strata import Mark, build_strata
from tests.test_real_databases import neo4j_driver


__all__ = ["neo4j_driver"]

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

DUMP = "20260901"

# A1 is live with no property at all (an older enricher's graph), A4 carries an explicit false, A2 is removed and
# A3 is marked removed until a test brings it back. R2 and R6 are removed releases; L2 and M2 a removed label and master.
_SEED = """
CREATE (a1:Artist {id: 'A1', name: 'Live Artist'}),
       (a2:Artist {id: 'A2', name: 'Gone Artist', removed_from_discogs: true, removed_in_dump: $dump}),
       (a3:Artist {id: 'A3', name: 'Back Artist', removed_from_discogs: true, removed_in_dump: $dump}),
       (a4:Artist {id: 'A4', name: 'False Artist', removed_from_discogs: false}),
       (l1:Label {id: 'L1', name: 'Live Label'}),
       (l2:Label {id: 'L2', name: 'Gone Label', removed_from_discogs: true, removed_in_dump: $dump}),
       (m1:Master {id: 'M1', title: 'Live Master', year: 1970}),
       (m2:Master {id: 'M2', title: 'Gone Master', year: 1971, removed_from_discogs: true, removed_in_dump: $dump}),
       (g:Genre {name: 'Rock'}),
       (u:User {id: 'U1'}),
       (r1:Release {id: 'R1', title: 'Live One', year: 1970}),
       (r2:Release {id: 'R2', title: 'Gone One', year: 1971, removed_from_discogs: true, removed_in_dump: $dump}),
       (r3:Release {id: 'R3', title: 'On Gone Label', year: 1972}),
       (r4:Release {id: 'R4', title: 'By Gone Artist', year: 1973}),
       (r5:Release {id: 'R5', title: 'Shared', year: 1974}),
       (r6:Release {id: 'R6', title: 'Gone Unowned', year: 1975, removed_from_discogs: true, removed_in_dump: $dump}),
       (r7:Release {id: 'R7', title: 'Back One', year: 1976}),
       (r1)-[:BY]->(a1), (r2)-[:BY]->(a1), (r2)-[:BY]->(a4), (r3)-[:BY]->(a1), (r4)-[:BY]->(a2), (r5)-[:BY]->(a1), (r5)-[:BY]->(a4),
       (r6)-[:BY]->(a1), (r7)-[:BY]->(a3), (r7)-[:BY]->(a1),
       (r1)-[:ON]->(l1), (r2)-[:ON]->(l1), (r3)-[:ON]->(l2), (r4)-[:ON]->(l1), (r5)-[:ON]->(l1), (r6)-[:ON]->(l1), (r7)-[:ON]->(l1),
       (r1)-[:DERIVED_FROM]->(m1), (r2)-[:DERIVED_FROM]->(m1), (r5)-[:DERIVED_FROM]->(m2),
       (r1)-[:IS]->(g), (r2)-[:IS]->(g), (r3)-[:IS]->(g), (r5)-[:IS]->(g), (r6)-[:IS]->(g),
       (u)-[:COLLECTED {date_added: '2020-01-01'}]->(r1),
       (u)-[:COLLECTED {date_added: '2021-01-01'}]->(r2),
       (u)-[:WANTS {date_added: '2022-01-01'}]->(r2)
"""

_FULLTEXT = [("artist_name_fulltext", "Artist"), ("label_name_fulltext", "Label")]


async def _seed(driver: AsyncResilientNeo4jDriver) -> None:
    await run_query(driver, "MATCH (n) DETACH DELETE n", database="neo4j", timeout=None)
    for index, label in _FULLTEXT:
        await run_query(
            driver,
            f"CREATE FULLTEXT INDEX {index} IF NOT EXISTS FOR (n:{label}) ON EACH [n.name] OPTIONS {{indexConfig: {{`fulltext.analyzer`: 'standard-no-stop-words'}}}}",
            database="neo4j",
            timeout=None,
        )
    for label in ("Artist", "Label", "Master", "Release"):
        await run_query(driver, f"DROP INDEX removed_{label.lower()} IF EXISTS", database="neo4j", timeout=None)
    await run_query(driver, _SEED, database="neo4j", timeout=None, dump=DUMP)
    await run_query(driver, "CALL db.awaitIndexes(60)", database="neo4j", timeout=None)


async def _return(driver: AsyncResilientNeo4jDriver, node_id: str) -> None:
    """What the enricher does when a record comes back in a later dump: REMOVE both properties, nothing else."""
    await run_query(driver, "MATCH (n {id: $id}) REMOVE n.removed_from_discogs, n.removed_in_dump", database="neo4j", timeout=None, id=node_id)


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(str(row["id"]) for row in rows)


# -- Search and exploration leave removed records out ----------------------------------------------------------------


async def test_autocomplete_leaves_removed_out_and_keeps_unmarked_and_false(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    assert _ids(await q.autocomplete_artist(neo4j_driver, "artist", limit=10)) == ["A1", "A4"]
    assert _ids(await q.autocomplete_label(neo4j_driver, "label", limit=10)) == ["L1"]


async def test_a_returned_record_shows_up_again_with_no_other_work(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    assert await q.explore_artist(neo4j_driver, "Back Artist") is None
    assert "A3" not in _ids(await q.autocomplete_artist(neo4j_driver, "artist", limit=10))
    await _return(neo4j_driver, "A3")
    assert _ids(await q.autocomplete_artist(neo4j_driver, "artist", limit=10)) == ["A1", "A3", "A4"]
    explored = await q.explore_artist(neo4j_driver, "Back Artist")
    assert explored is not None
    assert explored["id"] == "A3"


async def test_explore_by_name_does_not_find_a_removed_record(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    assert await q.explore_artist(neo4j_driver, "Gone Artist") is None
    assert await q.explore_label(neo4j_driver, "Gone Label") is None
    assert (await q.explore_artist(neo4j_driver, "Live Artist") or {}).get("id") == "A1"


async def test_a_label_looked_up_by_id_is_answered_marked(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    gone = await q.explore_label(neo4j_driver, "", label_id="L2")
    live = await q.explore_label(neo4j_driver, "", label_id="L1")
    assert gone is not None
    assert (gone["removed_from_discogs"], gone["removed_in_dump"]) == (True, DUMP)
    assert live is not None
    assert (live["removed_from_discogs"], live["removed_in_dump"]) == (False, None)


@pytest.mark.parametrize(
    ("entity", "category", "node", "expected"),
    [
        ("artist", "releases", "Live Artist", ["R1", "R3", "R5", "R7"]),
        ("artist", "labels", "Live Artist", ["L1"]),
        ("label", "releases", "Live Label", ["R1", "R4", "R5", "R7"]),  # R4 is live; only its artist is removed
        ("label", "artists", "Live Label", ["A1", "A4"]),
        ("genre", "releases", "Rock", ["R1", "R3", "R5"]),
        ("genre", "artists", "Rock", ["A1", "A4"]),
        ("genre", "labels", "Rock", ["L1"]),
    ],
)
async def test_expand_leaves_removed_out_and_counts_agree_with_the_list(
    neo4j_driver: AsyncResilientNeo4jDriver, entity: str, category: str, node: str, expected: list[str]
) -> None:
    await _seed(neo4j_driver)
    rows = await q.EXPAND_DISPATCH[entity][category](neo4j_driver, node, 50, 0)
    assert _ids(rows) == expected
    assert await q.COUNT_DISPATCH[entity][category](neo4j_driver, node) == len(expected)


async def test_collaborators_leave_a_removed_artist_and_release_out(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    collaborators = await collaborator_queries.get_collaborators(neo4j_driver, "A1", limit=10)
    assert sorted(row["artist_id"] for row in collaborators) == ["A4"]  # A3 is removed; A2 shares no release
    assert await collaborator_queries.count_collaborators(neo4j_driver, "A1") == 1
    await _return(neo4j_driver, "A3")
    assert await collaborator_queries.count_collaborators(neo4j_driver, "A1") == 2


# -- Paths: removed nodes are not stepping stones, and a removed endpoint is not "no path" --------------------------


async def test_a_path_does_not_run_through_a_removed_node(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    # A4 -> R2 -> M1 is two hops, but R2 is removed; the live routes are four (through A1, L1 or Rock to R1).
    path = await q.find_shortest_path(neo4j_driver, "A4", "M1", max_depth=6)
    assert path is not None
    ids = [node.get("id") or node.get("name") for node in path["nodes"]]
    assert ids[:2] == ["A4", "R5"]
    assert ids[3:] == ["R1", "M1"]
    assert ids[2] in {"A1", "L1", "Rock"}
    await _return(neo4j_driver, "R2")
    returned = await q.find_shortest_path(neo4j_driver, "A4", "M1", max_depth=6)
    assert returned is not None
    assert [node["id"] for node in returned["nodes"]] == ["A4", "R2", "M1"]


async def test_a_removed_endpoint_is_refused_not_answered_with_no_path(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    with pytest.raises(q.PathEndpointRemovedError) as raised:
        await q.find_shortest_path(neo4j_driver, "A1", "A2")
    assert raised.value.endpoint_id == "A2"


# -- A user's own items are shown marked, never dropped --------------------------------------------------------------


async def test_collection_and_wantlist_keep_a_removed_release_marked(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)

    async def passthrough(rows: list[dict[str, Any]], **_: Any) -> list[dict[str, Any]]:
        return rows

    with patch.object(user_queries, "attach_release_identity", passthrough):
        collection, collected = await user_queries.get_user_collection(neo4j_driver, "U1")
        wantlist, wanted = await user_queries.get_user_wantlist(neo4j_driver, "U1")
    assert collected == len(collection) == 2
    by_id = {row["id"]: row for row in collection}
    assert (by_id["R2"]["removed_from_discogs"], by_id["R2"]["removed_in_dump"]) == (True, DUMP)
    assert (by_id["R1"]["removed_from_discogs"], by_id["R1"]["removed_in_dump"]) == (False, None)
    assert wanted == len(wantlist) == 1
    assert (wantlist[0]["id"], wantlist[0]["removed_from_discogs"]) == ("R2", True)


async def test_gaps_leave_removed_out_and_the_summary_agrees_with_the_list(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    gaps, total = await gap_queries.get_label_gaps(neo4j_driver, "U1", "L1")
    assert _ids(gaps) == ["R4", "R5", "R7"]  # R6 is removed and unowned: not something to look for
    assert total == 3
    summary = await gap_queries.get_label_gap_summary(neo4j_driver, "U1", "L1")
    # R1 and R2 are owned (R2 removed, still owned); live releases are R1, R4, R5, R7.
    assert summary == {"total": 5, "owned": 2, "missing": 3}
    assert summary["missing"] == total
    metadata = await gap_queries.get_label_metadata(neo4j_driver, "L2")
    assert metadata is not None
    assert metadata["removed_from_discogs"] is True


async def test_strata_keep_the_callers_removed_release_marked_and_drop_it_for_everyone_else(
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    await _seed(neo4j_driver)
    root = await strata_queries.get_strata_root(neo4j_driver, "A1")
    catalog = await strata_queries.get_strata_catalog(neo4j_driver, None, "A1", root["name"] if root else None, root)
    flagged = {release.id: release.removed for release in catalog.releases}
    assert flagged == {"R1": False, "R2": True, "R3": False, "R5": False, "R6": True, "R7": False}
    by_m2 = next(release for release in catalog.releases if release.id == "R5")
    assert by_m2.master_id is None  # M2 is removed, so R5 has no live master
    assert sorted(next(r for r in catalog.releases if r.id == "R7").credit) == ["A1"]  # A3 is removed

    def drawn(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {node["release_id"]: node for node in payload["planes"][2]["nodes"]}

    anonymous = drawn(build_strata(catalog))
    assert set(anonymous) == {"R1", "R3", "R5", "R7"}
    marks = await strata_queries.get_strata_marks(neo4j_driver, "U1", "A1")
    assert marks["R2"] == Mark(owned=True, wanted=True, owned_at="2021-01-01", wanted_at="2022-01-01")
    signed_in = drawn(build_strata(catalog, marks=marks))
    assert set(signed_in) == {"R1", "R2", "R3", "R5", "R7"}
    assert (signed_in["R2"]["removed_from_discogs"], signed_in["R2"]["removed_in_dump"]) == (True, DUMP)


# -- Precomputed results and counts ---------------------------------------------------------------------------------


async def test_rarity_pages_skip_removed_releases_and_score_a_returned_one(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    page = await run_query(neo4j_driver, rarity_queries._RELEASE_ID_PAGE_QUERY, cursor="", limit=100)
    assert [row["release_id"] for row in page] == ["R1", "R3", "R4", "R5", "R7"]
    await _return(neo4j_driver, "R6")
    page = await run_query(neo4j_driver, rarity_queries._RELEASE_ID_PAGE_QUERY, cursor="", limit=100)
    assert "R6" in [row["release_id"] for row in page]


async def test_label_dna_profiles_count_live_releases_and_mark_a_removed_label(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    live = await label_dna_queries.get_label_identity(neo4j_driver, "L1")
    assert live is not None
    assert (live["release_count"], live["artist_count"]) == (4, 2)  # R1, R4, R5, R7; A1 and A4 (A2 and A3 are removed)
    gone = await label_dna_queries.get_label_identity(neo4j_driver, "L2")
    assert gone is not None
    assert gone["removed_from_discogs"] is True


async def test_graph_totals_subtract_removed_nodes_only_when_the_index_answers(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    await _seed(neo4j_driver)
    # No index: the store's totals are kept (they still count removed nodes) and the absence is reported as None.
    assert await q.count_removed(neo4j_driver) == {"Artist": None, "Label": None, "Master": None, "Release": None}
    assert await q.get_graph_stats(neo4j_driver) == {"artists": 4, "labels": 2, "releases": 7, "masters": 2, "genres": 1, "styles": 0}
    for label in ("Artist", "Label", "Master", "Release"):
        await run_query(
            neo4j_driver,
            f"CREATE RANGE INDEX removed_{label.lower()} IF NOT EXISTS FOR (n:{label}) ON (n.removed_from_discogs)",
            database="neo4j",
            timeout=None,
        )
    await run_query(neo4j_driver, "CALL db.awaitIndexes(60)", database="neo4j", timeout=None)
    assert await q.count_removed(neo4j_driver) == {"Artist": 2, "Label": 1, "Master": 1, "Release": 2}
    assert await q.get_graph_stats(neo4j_driver) == {"artists": 2, "labels": 1, "releases": 5, "masters": 1, "genres": 1, "styles": 0}
    await _return(neo4j_driver, "A3")
    assert (await q.get_graph_stats(neo4j_driver))["artists"] == 3
