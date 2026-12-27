"""Engine-backed regressions for catalog API query and write boundaries."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import datetime
from time import perf_counter
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import respx
from common import AsyncPostgreSQLPool, AsyncResilientNeo4jDriver, parse_postgres_host_port
from fastapi import FastAPI
from groovemap_schema.postgres import create_postgres_schema
from neo4j.exceptions import ClientError as Neo4jClientError
from neo4j.exceptions import Neo4jError
from psycopg.errors import QueryCanceled
from psycopg.rows import dict_row

from api.limiter import limiter
from api.queries import insights_neo4j_queries, strata_queries
from api.queries.credits_queries import get_person_connections
from api.queries.helpers import run_count, run_query, run_single
from api.queries.insights_neo4j_queries import (
    _STYLE_COTAG_CYPHER,
    _STYLE_LANDMARK_CYPHER,
    COTAGS_PER_STYLE,
    LANDMARKS_PER_STYLE,
    query_label_longevity,
    query_style_cotags,
    query_style_landmarks,
    query_style_year_counts,
)
from api.queries.strata_queries import get_shared_personnel, get_strata_catalog, get_strata_labels, get_strata_marks, get_strata_root
from api.queries.taste_queries import get_taste_projection
from api.routers import insights_compute
from api.strata import MAX_ROOT_RELEASES, Budget, apply_labels, build_strata, label_targets
from api.syncer import DISCOGS_API_BASE, sync_collection, sync_wantlist
from tests.placeholder_labels import PLACEHOLDER_LABEL_CASES


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TEST_USER_ID = UUID("00000000-0000-0000-0000-000000000042")
TEST_RELEASE_ID = 4828001
TEST_USER_EMAIL = "integration@catalog-api.invalid"

# The tables a single test must start clean on. `users` and `catalog_items` are the
# roots of the foreign keys the sync writes through, so truncating them with CASCADE
# also empties user_collections, user_wantlists, owned_copies, artifacts, observations,
# and collection_snapshots. `provider_aliases` is named explicitly because nothing
# references it and CASCADE therefore never reaches it.
_RESET_TABLES = "TRUNCATE users, catalog_items, provider_aliases CASCADE"

# The collection sync writes through `user_collections.user_id`, which the real schema
# constrains to `users(id)`. The fixture seeds the account the tests sync as; the
# password column is NOT NULL and is never read by anything under test.
_SEED_USER = """
    INSERT INTO users (id, email, hashed_password, is_active)
    VALUES (%s, %s, %s, TRUE)
    ON CONFLICT (id) DO NOTHING
"""


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.fail(f"{name} must be supplied by `just test-integration`")
    return value


async def _consume(driver: AsyncResilientNeo4jDriver, cypher: str, **params: object) -> None:
    async with driver.session(database="neo4j") as session:
        result = await session.run(cypher, params)
        await result.consume()


@pytest_asyncio.fixture
async def neo4j_driver() -> AsyncIterator[AsyncResilientNeo4jDriver]:
    driver = AsyncResilientNeo4jDriver(
        uri=_required_env("NEO4J_HOST"),
        auth=(_required_env("NEO4J_USERNAME"), _required_env("NEO4J_PASSWORD")),
        max_retries=1,
    )
    await _consume(driver, "MATCH (n) DETACH DELETE n")
    try:
        yield driver
    finally:
        await driver.close()


@pytest_asyncio.fixture
async def postgres_pool() -> AsyncIterator[AsyncPostgreSQLPool]:
    """Apply the real PostgreSQL schema to the integration container, then reset it.

    The schema comes from ``groovemap_schema.postgres.create_postgres_schema``, pinned as
    a dev dependency on database-schema revision
    ``c093c092524b9ac206c40ed73986b009d933888e`` — the same producer revision
    ``contracts/persistence/v1/source.json`` records this repository as tested against.
    Applying the producer's own DDL is what keeps the fixture from drifting behind the
    tables the syncer, identity, and projection paths read; a hand-rolled subset is what
    let ``provider_aliases`` go missing after ADR 0009.
    """
    host, port = parse_postgres_host_port(_required_env("POSTGRES_HOST"))
    pool = AsyncPostgreSQLPool(
        connection_params={
            "host": host,
            "port": port,
            "dbname": _required_env("POSTGRES_DATABASE"),
            "user": _required_env("POSTGRES_USERNAME"),
            "password": _required_env("POSTGRES_PASSWORD"),
        },
        min_connections=1,
        max_connections=2,
        max_retries=1,
        health_check_interval=3600,
    )
    await pool.initialize()
    # The authoritative DDL, not a hand-rolled subset: every statement is IF NOT EXISTS,
    # so this is a no-op once the container already carries the schema. A non-zero
    # failure count means the producer and this image disagree, which is a fixture bug
    # rather than something a test should be left to discover as a missing relation.
    failures = await create_postgres_schema(pool)
    assert failures == 0, f"{failures} schema statements failed against the integration container"
    async with pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute(_RESET_TABLES)
        await cursor.execute(_SEED_USER, (TEST_USER_ID, TEST_USER_EMAIL, "integration-fixture-not-a-hash"))
    try:
        yield pool
    finally:
        await pool.close()


async def test_4828_connections_query_executes_with_valid_grouping(
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """The depth-two credits query must compile and preserve second-hop results."""
    await _consume(
        neo4j_driver,
        """
        CREATE (alice:Person {name: 'Alice'}),
               (bob:Person {name: 'Bob'}),
               (carol:Person {name: 'Carol'}),
               (shared:Release {id: 'shared'}),
               (second:Release {id: 'second'}),
               (alice)-[:CREDITED_ON]->(shared),
               (bob)-[:CREDITED_ON]->(shared),
               (bob)-[:CREDITED_ON]->(second),
               (carol)-[:CREDITED_ON]->(second)
        """,
    )

    rows = await get_person_connections(neo4j_driver, "Alice", depth=2, limit=50)

    assert len(rows) == 1
    assert rows[0]["name"] == "Bob"
    assert rows[0]["shared_count"] == 1
    assert rows[0]["second_hops"] == [{"name": "Carol", "via": "Bob", "shared": 1}]


async def test_query_helpers_surface_engine_results_errors_and_timeout(
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """Exercise helper iteration, single/count consumption, syntax errors, and Query timeout."""
    rows = await run_query(
        neo4j_driver,
        "UNWIND $values AS value RETURN value ORDER BY value",
        database="neo4j",
        values=[3, 1, 2],
    )
    single = await run_single(
        neo4j_driver,
        "RETURN $value AS value",
        database="neo4j",
        timeout=5.0,
        value="single",
    )
    count = await run_count(
        neo4j_driver,
        "UNWIND $values AS value RETURN count(value) AS total",
        database="neo4j",
        timeout=5.0,
        values=[1, 2, 3],
    )

    assert rows == [{"value": 1}, {"value": 2}, {"value": 3}]
    assert single == {"value": "single"}
    assert count == 3

    with pytest.raises(Neo4jError):
        await run_query(neo4j_driver, "RETURN missing_identifier AS value", database="neo4j")

    # Prove the workload is valid before scaling it high enough to hit the
    # server-side timeout. A pure Cypher aggregation keeps this portable across
    # Community images, where optional sleep procedures are not installed.
    assert await run_single(
        neo4j_driver,
        "UNWIND range(1, $upper) AS value RETURN sum(toFloat(value)) AS total",
        upper=10,
    ) == {"total": 55.0}

    started = perf_counter()
    with pytest.raises(Neo4jError):
        await run_query(
            neo4j_driver,
            "UNWIND range(1, $upper) AS value RETURN sum(toFloat(value)) AS total",
            timeout=0.05,
            upper=100_000_000,
        )
    assert perf_counter() - started < 2.0


def _collection_payload(*, labels: list[dict[str, str]], formats: list[dict[str, object]]) -> dict[str, object]:
    return {
        "releases": [
            {
                "instance_id": 7,
                "folder_id": 1,
                "rating": 4,
                "date_added": "2026-01-02T03:04:05Z",
                "basic_information": {
                    "id": TEST_RELEASE_ID,
                    "title": "Integration Record",
                    "year": 2026,
                    "artists": [{"name": "Integration Artist"}],
                    "labels": labels,
                    "formats": formats,
                },
            }
        ],
        "pagination": {"page": 1, "pages": 1},
    }


async def test_z7d3_collection_upsert_preserves_existing_optional_values(
    postgres_pool: AsyncPostgreSQLPool,
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """A sparse repeat sync must preserve prior PostgreSQL JSONB and Neo4j metadata."""
    await _consume(neo4j_driver, "CREATE (:Release {id: $release_id})", release_id=str(TEST_RELEASE_ID))
    formats = [{"name": "Vinyl", "qty": "1", "descriptions": ["LP"]}]
    first = _collection_payload(labels=[{"name": "Integration Label", "catno": "CAT-001"}], formats=formats)
    sparse = _collection_payload(labels=[{"name": "Integration Label"}], formats=[])
    url = f"{DISCOGS_API_BASE}/users/integration-user/collection/folders/0/releases"

    with respx.mock(assert_all_called=True) as router:
        route = router.get(url)
        route.side_effect = [httpx.Response(200, json=first), httpx.Response(200, json=sparse)]
        first_count = await sync_collection(
            TEST_USER_ID,
            "integration-user",
            "consumer-key",
            "consumer-secret",
            "access-token",
            "token-secret",
            "catalog-api-integration-test",
            postgres_pool,
            neo4j_driver,
        )
        second_count = await sync_collection(
            TEST_USER_ID,
            "integration-user",
            "consumer-key",
            "consumer-secret",
            "access-token",
            "token-secret",
            "catalog-api-integration-test",
            postgres_pool,
            neo4j_driver,
        )

    async with postgres_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT formats, metadata FROM user_collections WHERE user_id = %s AND release_id = %s AND instance_id = %s",
            (TEST_USER_ID, TEST_RELEASE_ID, 7),
        )
        stored = await cursor.fetchone()
    neo4j_release = await run_single(
        neo4j_driver,
        "MATCH (release:Release {id: $release_id}) RETURN release.catalog_number AS catalog_number",
        release_id=str(TEST_RELEASE_ID),
    )

    assert first_count == second_count == 1
    assert route.call_count == 2
    assert stored == {"formats": formats, "metadata": {"catalog_number": "CAT-001"}}
    assert neo4j_release == {"catalog_number": "CAT-001"}


def _dated_collection_payload(date_added: str | None) -> dict[str, object]:
    payload = _collection_payload(labels=[{"name": "Integration Label"}], formats=[])
    (release,) = payload["releases"]  # type: ignore[misc]
    if date_added is None:
        del release["date_added"]
    else:
        release["date_added"] = date_added
    return payload


def _dated_wantlist_payload(date_added: str | None) -> dict[str, object]:
    want: dict[str, object] = {
        "id": TEST_RELEASE_ID,
        "rating": 0,
        "notes": "integration want",
        "basic_information": {
            "title": "Integration Record",
            "year": 2026,
            "artists": [{"name": "Integration Artist"}],
            "formats": [{"name": "Vinyl", "qty": "1"}],
        },
    }
    if date_added is not None:
        want["date_added"] = date_added
    return {"wants": [want], "pagination": {"page": 1, "pages": 1}}


async def test_date_added_survives_a_sync_that_omits_it_and_still_updates(
    postgres_pool: AsyncPostgreSQLPool,
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """A stored date_added is kept when a re-sync lacks it, and replaced when it differs.

    Covers every store the field is written to: ``user_collections``, ``user_wantlists``,
    ``owned_copies.acquired_at``, and the Neo4j ``COLLECTED`` and ``WANTS`` edges.
    """
    await _consume(neo4j_driver, "CREATE (:Release {id: $release_id})", release_id=str(TEST_RELEASE_ID))
    first, later = "2026-01-02T03:04:05Z", "2026-03-04T05:06:07Z"
    collection_url = f"{DISCOGS_API_BASE}/users/integration-user/collection/folders/0/releases"
    wantlist_url = f"{DISCOGS_API_BASE}/users/integration-user/wants"
    credentials = ("consumer-key", "consumer-secret", "access-token", "token-secret", "catalog-api-integration-test")

    async def read_stores() -> dict[str, object]:
        async with postgres_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute("SELECT date_added FROM user_collections WHERE user_id = %s", (TEST_USER_ID,))
            collection = [row["date_added"] for row in await cursor.fetchall()]
            await cursor.execute("SELECT date_added FROM user_wantlists WHERE user_id = %s", (TEST_USER_ID,))
            wantlist = [row["date_added"] for row in await cursor.fetchall()]
            await cursor.execute("SELECT acquired_at FROM owned_copies WHERE user_id = %s", (TEST_USER_ID,))
            copies = [row["acquired_at"] for row in await cursor.fetchall()]
        collected = await run_query(
            neo4j_driver,
            "MATCH (:User {id: $user_id})-[c:COLLECTED]->(:Release {id: $release_id}) RETURN c.date_added AS date_added",
            user_id=str(TEST_USER_ID),
            release_id=str(TEST_RELEASE_ID),
        )
        wants = await run_query(
            neo4j_driver,
            "MATCH (:User {id: $user_id})-[w:WANTS]->(:Release {id: $release_id}) RETURN w.date_added AS date_added",
            user_id=str(TEST_USER_ID),
            release_id=str(TEST_RELEASE_ID),
        )
        return {
            "collection": collection,
            "wantlist": wantlist,
            "owned_copies": copies,
            "collected": [row["date_added"] for row in collected],
            "wants": [row["date_added"] for row in wants],
        }

    async def sync_both(date_added: str | None) -> None:
        with respx.mock(assert_all_called=True) as router:
            router.get(collection_url).respond(200, json=_dated_collection_payload(date_added))
            router.get(wantlist_url).respond(200, json=_dated_wantlist_payload(date_added))
            await sync_collection(TEST_USER_ID, "integration-user", *credentials, postgres_pool, neo4j_driver)
            await sync_wantlist(TEST_USER_ID, "integration-user", *credentials, postgres_pool, neo4j_driver)

    def expected(iso: str) -> dict[str, object]:
        moment = datetime.fromisoformat(iso)
        return {"collection": [moment], "wantlist": [moment], "owned_copies": [moment], "collected": [iso], "wants": [iso]}

    await sync_both(first)
    assert await read_stores() == expected(first)

    await sync_both(None)
    assert await read_stores() == expected(first)

    await sync_both(later)
    assert await read_stores() == expected(later)


# A small discography written the way the enrichers write it. Master 501 has no year, and
# no `(:Master {id: '0'})` exists: masterless releases simply have no DERIVED_FROM edge, as
# discogs-graph-enricher writes them since the sentinel fix.
_STRATA_GRAPH = """
CREATE (root:Artist {id: '1', name: 'Strata Root'}),
       (guest:Artist {id: '2', name: 'Strata Guest'}),
       (m500:Master {id: '500', title: 'Master A', year: 1971}),
       (m501:Master {id: '501', title: 'Master B', year: 0}),
       (r10:Release {id: '10', title: 'A, first press', year: 1971}),
       (r11:Release {id: '11', title: 'A, undated press', year: 0}),
       (r12:Release {id: '12', title: 'B, joint', year: 1980}),
       (r13:Release {id: '13', title: 'No master, dated', year: 1985}),
       (r14:Release {id: '14', title: 'No master, undated', year: 0}),
       (r10)-[:BY]->(root), (r11)-[:BY]->(root), (r13)-[:BY]->(root), (r14)-[:BY]->(root),
       (r12)-[:BY]->(root), (r12)-[:BY]->(guest),
       (r10)-[:DERIVED_FROM]->(m500), (r11)-[:DERIVED_FROM]->(m500), (r12)-[:DERIVED_FROM]->(m501),
       (p:Person {name: 'Shared Producer'}),
       (p)-[:CREDITED_ON {role: 'Producer [Assistant]', category: 'Production'}]->(r10),
       (p)-[:CREDITED_ON {role: 'Producer', category: 'Production'}]->(r12),
       (u:User {id: $user_id}),
       (u)-[:COLLECTED {instance_id: 1, date_added: '2019-05-01T12:00:00-07:00'}]->(r10),
       (u)-[:COLLECTED {instance_id: 2, date_added: '2021-01-01T00:00:00-08:00'}]->(r10),
       (u)-[:WANTS {date_added: '2018-02-03T04:05:06-08:00'}]->(r10),
       (u)-[:WANTS {date_added: '2020-06-07T08:09:10-07:00'}]->(r14)
"""


async def _seed_strata_copies(postgres_pool: AsyncPostgreSQLPool, user_id: str) -> dict[str, str]:
    """Two owned copies of release 10 (minted latest-acquired first), a stray copy, and another account's copy."""
    other_user = "00000000-0000-0000-0000-000000000043"
    async with postgres_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(_SEED_USER, (other_user, "other-strata@example.test", "integration-fixture-not-a-hash"))

        async def copy(owner: str, release_id: int, instance_id: int, date_added: str) -> str:
            await cursor.execute("INSERT INTO catalog_items (kind) VALUES ('release') RETURNING id")
            item = (await cursor.fetchone())["id"]
            await cursor.execute(
                "INSERT INTO user_collections (user_id, release_id, instance_id, date_added) VALUES (%s, %s, %s, %s) RETURNING id",
                (owner, release_id, instance_id, date_added),
            )
            row = (await cursor.fetchone())["id"]
            await cursor.execute(
                "INSERT INTO owned_copies (user_id, item_id, collection_row_id, acquired_at) VALUES (%s, %s, %s, %s) RETURNING id",
                (owner, item, row, date_added),
            )
            minted = (await cursor.fetchone())["id"]
            await cursor.execute("UPDATE user_collections SET owned_copy_id = %s WHERE id = %s", (minted, row))
            return str(minted)

        second = await copy(user_id, 10, 2, "2021-01-01T00:00:00-08:00")
        first = await copy(user_id, 10, 1, "2019-05-01T12:00:00-07:00")
        await copy(user_id, 12, 1, "2020-01-01T00:00:00-08:00")
        await copy(other_user, 10, 1, "2018-01-01T00:00:00-08:00")
    return {"first": first, "second": second}


async def test_strata_read_on_a_seeded_graph(
    postgres_pool: AsyncPostgreSQLPool,
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """The strata reads compile on the real engines and fold the seeded ladder correctly.

    Covers a masterless credit lane, an undated release and master, the master-year
    fallback, a MusicBrainz-only release joined by native id and one joined by release-group
    siblings, shared personnel keyed on category across differing raw roles, and the
    caller's collector state with the recorded time.
    """
    user_id = str(TEST_USER_ID)
    await _consume(neo4j_driver, _STRATA_GRAPH, user_id=user_id)
    async with postgres_pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("TRUNCATE musicbrainz.releases, musicbrainz.release_groups")
        await cursor.execute(
            """
            INSERT INTO musicbrainz.release_groups (mbid, name, discogs_master_id) VALUES
                ('00000000-0000-0000-0000-00000000a500', 'Group A', 500),
                ('00000000-0000-0000-0000-00000000b501', 'Group B', NULL),
                ('00000000-0000-0000-0000-00000000c999', 'Elsewhere', 999)
            """
        )
        await cursor.execute(
            """
            INSERT INTO musicbrainz.releases (mbid, name, release_group_mbid, discogs_release_id, data) VALUES
                ('00000000-0000-0000-0000-0000000000a1', 'A, MusicBrainz reissue',
                 '00000000-0000-0000-0000-00000000a500', NULL,
                 '{"release_events": [{"date": "2003-04"}, {"date": "1999-01-01"}]}'),
                ('00000000-0000-0000-0000-0000000000b1', 'B, linked sibling',
                 '00000000-0000-0000-0000-00000000b501', 12, '{}'),
                ('00000000-0000-0000-0000-0000000000b2', 'B, MusicBrainz only',
                 '00000000-0000-0000-0000-00000000b501', NULL, '{"release_events": []}'),
                ('00000000-0000-0000-0000-0000000000c1', 'Not this artist',
                 '00000000-0000-0000-0000-00000000c999', NULL, '{}')
            """
        )

    copies = await _seed_strata_copies(postgres_pool, user_id)

    root = await get_strata_root(neo4j_driver, "1")
    assert root == {"id": "1", "name": "Strata Root", "releases": 5, "removed_from_discogs": False, "removed_in_dump": None}
    assert await get_strata_root(neo4j_driver, "404") is None
    catalog = await get_strata_catalog(neo4j_driver, postgres_pool, "1", root["name"])
    marks = await get_strata_marks(neo4j_driver, user_id, "1", postgres_pool)

    assert {(r.provider, r.id, r.master_id, r.year) for r in catalog.releases} == {
        ("discogs", "10", "500", 1971),
        ("discogs", "11", "500", None),
        ("discogs", "12", "501", 1980),
        ("discogs", "13", None, 1985),
        ("discogs", "14", None, None),
        ("musicbrainz", "00000000-0000-0000-0000-0000000000a1", "500", 1999),
        ("musicbrainz", "00000000-0000-0000-0000-0000000000b2", "501", None),
    }
    assert dict(catalog.master_years) == {"500": 1971, "501": None}
    assert marks["10"].state == "wanted_owned"
    assert (marks["10"].owned_at, marks["10"].wanted_at) == ("2019-05-01T12:00:00-07:00", "2018-02-03T04:05:06-08:00")
    assert marks["14"].state == "wanted"
    # Both copies of release 10, earliest acquired first (which is not the order they were minted in).
    # Release 12's mint is a stray row for a release the caller does not own, 14 is only wanted, and
    # another account's copy of release 10 is not theirs: none of those may appear.
    assert marks["10"].owned_copy_ids == (copies["first"], copies["second"])
    assert marks["14"].owned_copy_ids == ()
    assert set(marks) == {"10", "14"}

    payload = build_strata(catalog, Budget(3, 12, 16), marks=marks)
    release_ids, master_ids, artist_ids = label_targets(payload)
    release_titles, master_titles, artist_names = await get_strata_labels(neo4j_driver, release_ids, master_ids, artist_ids)
    edges = await get_shared_personnel(neo4j_driver, master_ids, limit=8)
    assert edges == [{"source": "500", "target": "501", "categories": ["Production"], "people": 1}]
    apply_labels(payload, release_titles=release_titles, master_titles=master_titles, artist_names=artist_names, edges=edges)

    credits, masters, releases = payload["planes"]
    assert [(node["id"], [a["name"] for a in node["artists"]]) for node in credits["nodes"]] == [
        ("c:1", ["Strata Root"]),
        ("c:1+2", ["Strata Root", "Strata Guest"]),
    ]
    assert {node["id"]: (node["parent"], node["title"], node["year"], node["undated"]) for node in masters["nodes"]} == {
        "m:500": ("c:1", "Master A", 1971, False),
        "m:501": ("c:1+2", "Master B", 1980, False),
    }
    lane = masters["aggregates"]
    assert [(agg["id"], agg["kind"], agg["releases"], agg["undated_releases"]) for agg in lane] == [("nm:c:1", "no_master", 2, 1)]
    assert masters["edges"] == [{"source": "m:500", "target": "m:501", "kind": "shared_personnel", "categories": ["Production"], "people": 1}]

    nodes = {node["id"]: node for node in releases["nodes"]}
    assert releases["aggregates"] == []
    assert (nodes["r:10"]["title"], nodes["r:10"]["state"]) == ("A, first press", "wanted_owned")
    assert nodes["r:10"]["recorded_at"] == {"owned": "2019-05-01T12:00:00-07:00", "wanted": "2018-02-03T04:05:06-08:00"}
    assert (nodes["r:11"]["year"], nodes["r:11"]["year_source"]) == (1971, "master")
    assert (nodes["r:14"]["parent"], nodes["r:14"]["undated"], nodes["r:14"]["state"]) == ("nm:c:1", True, "wanted")
    assert nodes["r:13"]["parent"] == "nm:c:1"
    reissue = nodes["mb:00000000-0000-0000-0000-0000000000a1"]
    assert (reissue["parent"], reissue["title"], reissue["year"], reissue["state"]) == ("m:500", "A, MusicBrainz reissue", 1999, None)
    sibling_joined = nodes["mb:00000000-0000-0000-0000-0000000000b2"]
    # No release event and a master with no year: the MusicBrainz release lands in the undated lane.
    assert (sibling_joined["parent"], sibling_joined["year"], sibling_joined["undated"], sibling_joined["state"]) == ("m:501", None, True, None)
    assert payload["totals"] == {
        "credits": 2,
        "masters": 2,
        "releases": 7,
        "masterless_releases": 2,
        "undated_releases": 2,
        "musicbrainz_releases": 2,
    }

    assert nodes["r:10"]["owned_copy_ids"] == [copies["first"], copies["second"]]
    assert nodes["r:14"]["owned_copy_ids"] == []

    anonymous = build_strata(catalog, Budget(3, 12, 16))
    assert anonymous["signed_in"] is False
    assert "state" not in anonymous["planes"][2]["nodes"][0]
    assert "owned_copy" not in json.dumps(anonymous)

    # A pressing opens on its own page, however it is reached, with the same pressing drawn.
    deep = build_strata(catalog, Budget(3, 12, 16), focus="mb:00000000-0000-0000-0000-0000000000a1", marks=marks)
    assert deep["focus"]["id"] == "ra:m:500"
    assert "mb:00000000-0000-0000-0000-0000000000a1" in {node["id"] for node in deep["planes"][2]["nodes"]}
    assert "r:14" in {node["id"] for node in build_strata(catalog, Budget(3, 12, 16), focus="r:14", marks=marks)["planes"][2]["nodes"]}


# Two collectors over one catalog. The first owns release 10 twice (two copies) and wants it,
# wants 12, owns 13 (genre only, no master) and wants 14 (no genre, no master). The second
# collector holds a release the first never touches, so any read that leaked across users
# would show in the first one's totals.
_TASTE_GRAPH = """
CREATE (m500:Master {id: '500', title: 'Master A', year: 1971}),
       (m501:Master {id: '501', title: 'Master B', year: 0}),
       (rock:Genre {name: 'Rock'}), (jazz:Genre {name: 'Jazz'}), (elec:Genre {name: 'Electronic'}),
       (prog:Style {name: 'Prog Rock'}), (fusion:Style {name: 'Fusion'}),
       (r10:Release {id: '10'}), (r11:Release {id: '11'}), (r12:Release {id: '12'}),
       (r13:Release {id: '13'}), (r14:Release {id: '14'}), (r15:Release {id: '15'}),
       (r10)-[:DERIVED_FROM]->(m500), (r11)-[:DERIVED_FROM]->(m500), (r12)-[:DERIVED_FROM]->(m501),
       (r10)-[:IS]->(rock), (r10)-[:IS]->(prog), (r11)-[:IS]->(rock), (r11)-[:IS]->(prog),
       (r12)-[:IS]->(jazz), (r12)-[:IS]->(rock), (r12)-[:IS]->(fusion), (r13)-[:IS]->(elec),
       (r15)-[:IS]->(elec),
       (u:User {id: $user_id}), (other:User {id: $other_id}),
       (u)-[:COLLECTED {instance_id: 1, date_added: '2019-05-01T12:00:00-07:00'}]->(r10),
       (u)-[:COLLECTED {instance_id: 2, date_added: '2021-01-01T00:00:00-08:00'}]->(r10),
       (u)-[:WANTS {date_added: '2018-02-03T04:05:06-08:00'}]->(r10),
       (u)-[:WANTS {date_added: '2020-06-07T08:09:10-07:00'}]->(r12),
       (u)-[:COLLECTED {instance_id: 3}]->(r13),
       (u)-[:WANTS {date_added: '2022-02-02T00:00:00Z'}]->(r14),
       (other)-[:COLLECTED {instance_id: 4, date_added: '2024-01-01T00:00:00Z'}]->(r11),
       (other)-[:WANTS {date_added: '2024-01-02T00:00:00Z'}]->(r15)
"""


async def test_taste_projection_on_a_seeded_graph(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """The projection read compiles on the real engine and folds one collector's items alone.

    Covers a release owned in two copies and also wanted (one item), a want, an owned release
    with a genre and no style or master, a want with neither, a master with no year, the
    recorded span per state, and a second collector whose items never reach the first's.
    """
    user_id, other_id = str(TEST_USER_ID), "00000000-0000-0000-0000-000000000043"
    await _consume(neo4j_driver, _TASTE_GRAPH, user_id=user_id, other_id=other_id)

    mine = await get_taste_projection(neo4j_driver, user_id)

    assert mine["totals"] == {
        "items": 4,
        "owned": 2,
        "wanted": 3,
        "wanted_owned": 1,
        "masterless_items": 2,
        "genre_only_items": 1,
        "unplaced_items": 1,
    }
    assert mine["recorded_at"] == {
        "owned": {"first": "2019-05-01T12:00:00-07:00", "last": "2021-01-01T00:00:00-08:00", "undated": 1},
        "wanted": {"first": "2018-02-03T04:05:06-08:00", "last": "2022-02-02T00:00:00Z", "undated": 0},
    }
    assert [(g["id"], g["items"], g["owned"], g["wanted"], g["state"]) for g in mine["genres"]] == [
        ("Rock", 2, 1, 2, "wanted_owned"),
        ("Electronic", 1, 1, 0, "owned"),
        ("Jazz", 1, 0, 1, "wanted"),
    ]
    assert [(s["id"], s["items"], s["state"]) for s in mine["styles"]] == [("Fusion", 1, "wanted"), ("Prog Rock", 1, "wanted_owned")]
    master_a, master_b = mine["masters"]
    assert (master_a["id"], master_a["year"], master_a["state"], master_a["genres"], master_a["styles"]) == (
        "500",
        1971,
        "wanted_owned",
        ["Rock"],
        ["Prog Rock"],
    )
    assert master_a["recorded_at"]["owned"] == {"first": "2019-05-01T12:00:00-07:00", "last": "2021-01-01T00:00:00-08:00", "undated": 0}
    assert (master_b["id"], master_b["year"], master_b["state"], master_b["genres"]) == ("501", None, "wanted", ["Jazz", "Rock"])

    theirs = await get_taste_projection(neo4j_driver, other_id)
    assert theirs["totals"]["items"] == 2
    assert [m["id"] for m in theirs["masters"]] == ["500"]
    assert [g["id"] for g in theirs["genres"]] == ["Electronic", "Rock"]
    assert (await get_taste_projection(neo4j_driver, "nobody"))["totals"]["items"] == 0


async def _root_db_hits(driver: AsyncResilientNeo4jDriver, artist_id: str) -> tuple[int, set[str]]:
    """Total db hits and operator names of the strata root read, from a real PROFILE."""
    async with driver.session(database="neo4j") as session:
        result = await session.run(f"PROFILE {strata_queries._ROOT}", {"artist_id": artist_id})
        summary = await result.consume()
    assert summary.profile is not None
    hits, operators, stack = 0, set(), [summary.profile]
    while stack:
        plan = stack.pop()
        hits += plan.get("dbHits", 0)
        operators.add(plan["operatorType"].split("@")[0])
        stack.extend(plan.get("children", []))
    return hits, operators


async def test_a_root_above_the_strata_ceiling_is_sized_without_reading_its_releases(
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """The size check the route refuses on costs the same for one release as for 134,052.

    A root one past MAX_ROOT_RELEASES is seeded for real. Its BY degree comes back exact,
    and the root read's db hits match a five-release root's, so the check reads the node's
    degree count and never walks the root's releases.
    """
    above = MAX_ROOT_RELEASES + 1
    await _consume(neo4j_driver, "CREATE (:Artist {id: 'big', name: 'Placeholder'}), (:Artist {id: 'small', name: 'Small'})")
    await _consume(
        neo4j_driver,
        """
        UNWIND range(1, $count) AS i
        CALL (i) {
            MATCH (a:Artist {id: 'big'})
            CREATE (:Release {id: 'big-' + toString(i)})-[:BY]->(a)
        } IN TRANSACTIONS OF 20000 ROWS
        """,
        count=above,
    )
    await _consume(
        neo4j_driver,
        "MATCH (a:Artist {id: 'small'}) UNWIND range(1, 5) AS i CREATE (:Release {id: 'small-' + toString(i)})-[:BY]->(a)",
    )

    try:
        started = perf_counter()
        root = await get_strata_root(neo4j_driver, "big")
        elapsed = perf_counter() - started

        assert root == {"id": "big", "name": "Placeholder", "releases": above, "removed_from_discogs": False, "removed_in_dump": None}
        assert root["releases"] > MAX_ROOT_RELEASES
        assert elapsed < 1.0
        big_hits, operators = await _root_db_hits(neo4j_driver, "big")
        small_hits, _ = await _root_db_hits(neo4j_driver, "small")
        assert big_hits == small_hits
        assert not {"Expand(All)", "Expand(Into)", "OptionalExpand(All)"} & operators
    finally:
        # The neo4j_driver fixture clears the graph in one transaction, which a 134,052-node
        # root would push past the integration container's 256 MB heap.
        await _consume(
            neo4j_driver,
            "MATCH (:Artist {id: 'big'})<-[:BY]-(r:Release) CALL (r) { DETACH DELETE r } IN TRANSACTIONS OF 20000 ROWS",
        )


async def test_strata_read_bounds_surface_as_the_errors_the_route_maps_to_504(
    postgres_pool: AsyncPostgreSQLPool,
    neo4j_driver: AsyncResilientNeo4jDriver,
) -> None:
    """A graph read past its timeout and a PostgreSQL read past its statement bound both fail fast.

    The route turns a Neo4j ClientError naming TransactionTimedOut, and a QueryCanceled,
    into a 504. The statement bound is transaction-local, so it never leaks onto the
    pooled connection.
    """
    started = perf_counter()
    with pytest.raises(Neo4jClientError, match="TransactionTimedOut"):
        await run_query(neo4j_driver, "UNWIND range(1, $upper) AS value RETURN sum(toFloat(value)) AS total", timeout=0.05, upper=100_000_000)
    assert perf_counter() - started < 2.0

    async with postgres_pool.connection() as conn:
        default = await (await conn.execute("SHOW statement_timeout")).fetchone()
        started = perf_counter()
        with pytest.raises(QueryCanceled):
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.execute(strata_queries._STATEMENT_TIMEOUT, {"timeout": "50ms"})
                await cursor.execute("SELECT pg_sleep(5)")
        assert perf_counter() - started < 2.0
        assert await (await conn.execute("SHOW statement_timeout")).fetchone() == default


class _RolledBack(Exception):
    """Raised to roll back the rows a plan check loads."""


async def _strata_sibling_plan_on_a_selective_table(cursor: Any) -> str:
    await cursor.execute("TRUNCATE musicbrainz.releases")
    await cursor.execute(
        "INSERT INTO musicbrainz.releases (mbid, name, release_group_mbid, discogs_release_id, data) "
        "SELECT md5('r' || n)::uuid, 'r' || n, md5('g' || n)::uuid, n, '{}'::jsonb FROM generate_series(1, 5000) AS n"
    )
    await cursor.execute("ANALYZE musicbrainz.releases")
    await cursor.execute("SET LOCAL enable_seqscan = off")
    await cursor.execute("SELECT md5('g1')::uuid::text")
    group = (await cursor.fetchone())[0]
    await cursor.execute(f"EXPLAIN {strata_queries._MB_SIBLINGS}", {"group_mbids": [group]})
    return "\n".join(row[0] for row in await cursor.fetchall())


async def test_the_pinned_schema_indexes_the_strata_release_group_join(postgres_pool: AsyncPostgreSQLPool) -> None:
    """database-schema f21b3e1 indexes musicbrainz.releases (release_group_mbid), and the sibling read uses it."""
    async with postgres_pool.connection() as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'musicbrainz' AND indexname = 'idx_mb_releases_release_group_mbid'")
        assert await cursor.fetchone() == (
            "CREATE INDEX idx_mb_releases_release_group_mbid ON musicbrainz.releases USING btree (release_group_mbid)",
        )
        # The plan must not depend on whatever statistics the table holds (empty after ANALYZE, a few
        # fixture rows, or a reused database), so a rolled-back transaction loads a table where one
        # group is selective: 5,000 linked releases over 5,000 groups, analyzed. The partial
        # idx_mb_releases_discogs_id then has to read every row, and only the release-group index
        # reaches the group's row directly. Without that index the plan falls back to the partial one.
        with pytest.raises(_RolledBack):
            async with conn.transaction():
                plan = await _strata_sibling_plan_on_a_selective_table(cursor)
                raise _RolledBack
    assert "idx_mb_releases_release_group_mbid" in plan


# Two styles over two genres. Bop has one master shared by two 1959 releases, a second 1959 master,
# a masterless 1960 release, and an undated release. Cool's only 1959 release derives from a master
# dated 1970, so a master-year bucket would put it in the wrong cell. A genre-only release and an
# unrelated style must not leak into either style's cells.
_STYLE_YEAR_GRAPH = """
CREATE (jazz:Genre {name: 'Jazz'}), (funk:Genre {name: 'Funk / Soul'}),
       (bop:Style {name: 'Bop'}), (cool:Style {name: 'Cool'}),
       (m1:Master {id: 'm1', year: 1959}), (m2:Master {id: 'm2', year: 1959}), (m3:Master {id: 'm3', year: 1970}),
       (r1:Release {id: 'r1', year: 1959}), (r2:Release {id: 'r2', year: 1959}), (r3:Release {id: 'r3', year: 1959}),
       (r4:Release {id: 'r4', year: 1960}), (r5:Release {id: 'r5', year: 0}),
       (r6:Release {id: 'r6', year: 1959}), (r7:Release {id: 'r7', year: 1960}),
       (r8:Release {id: 'r8', year: 1959}),
       (r1)-[:IS]->(bop), (r2)-[:IS]->(bop), (r3)-[:IS]->(bop), (r4)-[:IS]->(bop), (r5)-[:IS]->(bop),
       (r1)-[:IS]->(jazz), (r2)-[:IS]->(jazz), (r3)-[:IS]->(jazz), (r4)-[:IS]->(jazz), (r5)-[:IS]->(jazz),
       (r3)-[:IS]->(funk),
       (r1)-[:DERIVED_FROM]->(m1), (r2)-[:DERIVED_FROM]->(m1), (r3)-[:DERIVED_FROM]->(m2),
       (r6)-[:IS]->(cool), (r6)-[:IS]->(jazz), (r6)-[:DERIVED_FROM]->(m3),
       (r7)-[:IS]->(cool),
       (r8)-[:IS]->(jazz)
"""


async def test_style_year_counts_on_a_seeded_graph(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Counts bucket on release year and shares are raw fractions, on the real engine.

    The Cypher runs under the long server-side timeout, so this also proves the engine accepts
    the ``Query(..., timeout=...)`` wrapper for the four style-year reads.
    """
    await _consume(neo4j_driver, _STYLE_YEAR_GRAPH)

    result = await query_style_year_counts(neo4j_driver)

    assert result["style_years"] == [
        {"style": "Bop", "year": 1959, "release_count": 3, "master_count": 2},
        {"style": "Bop", "year": 1960, "release_count": 1, "master_count": 0},
        {"style": "Cool", "year": 1959, "release_count": 1, "master_count": 1},
        {"style": "Cool", "year": 1960, "release_count": 1, "master_count": 0},
    ]
    # Genre cells bucket on release year too. The year-0 release (r5) is excluded, and r6/r8 join the
    # 1959 Jazz cell from outside Bop: r1, r2, r3, r6, r8.
    assert result["genre_years"] == [
        {"genre": "Funk / Soul", "year": 1959, "release_count": 1},
        {"genre": "Jazz", "year": 1959, "release_count": 5},
        {"genre": "Jazz", "year": 1960, "release_count": 1},
    ]
    parents = {(row["style"], row["genre"]): row for row in result["style_parents"]}
    assert set(parents) == {("Bop", "Jazz"), ("Bop", "Funk / Soul"), ("Cool", "Jazz")}
    # The undated release counts toward membership: Bop has five releases, not four.
    assert parents["Bop", "Jazz"] == {"style": "Bop", "genre": "Jazz", "release_count": 5, "style_release_count": 5, "share": 1.0}
    # Below the lifecycle rule's 0.20 floor or exactly on it, nothing is dropped here.
    assert parents["Bop", "Funk / Soul"] == {
        "style": "Bop",
        "genre": "Funk / Soul",
        "release_count": 1,
        "style_release_count": 5,
        "share": 0.2,
    }
    # r7 carries the style and no genre, so Jazz covers one of Cool's two releases.
    assert parents["Cool", "Jazz"] == {"style": "Cool", "genre": "Jazz", "release_count": 1, "style_release_count": 2, "share": 0.5}


# Landmarks. Bop has 28 candidate masters: b01 has 5 releases, b02 has 3, and the 25 others (b03..b27
# plus the shared a01) have one each. The top 25 keep b01, b02 and the first 23 single-release masters
# by master id, so b25, b26 and b27 fall off the cap. Cool has a tie at two releases (c10 sorts before
# c9 as a string), a master without a year, a master with year 0, and a masterless release that must
# not count. a01 is shared: a release tagged with both styles counts toward each, once. Other has only
# a masterless release, so it gets no landmark.
_LANDMARK_STYLES = "CREATE (:Style {name: 'Bop'}), (:Style {name: 'Cool'}), (:Style {name: 'Other'})"

_LANDMARK_BOP = """
MATCH (bop:Style {name: 'Bop'})
UNWIND range(1, 27) AS n
WITH bop, n, 'b' + CASE WHEN n < 10 THEN '0' ELSE '' END + toString(n) AS id
CREATE (m:Master {id: id, title: 'Bop ' + id, year: 1950 + n}), (r:Release {id: 'r-' + id, year: 1960}),
       (r)-[:IS]->(bop), (r)-[:DERIVED_FROM]->(m)
"""

_LANDMARK_BOP_EXTRA = """
MATCH (bop:Style {name: 'Bop'})
UNWIND [['b01', 4], ['b02', 2]] AS spec
MATCH (m:Master {id: spec[0]})
UNWIND range(1, spec[1]) AS k
CREATE (r:Release {id: 'x' + toString(k) + '-' + spec[0]}), (r)-[:IS]->(bop), (r)-[:DERIVED_FROM]->(m)
"""

_LANDMARK_COOL = """
MATCH (bop:Style {name: 'Bop'}), (cool:Style {name: 'Cool'}), (other:Style {name: 'Other'})
CREATE (a01:Master {id: 'a01', title: 'Shared', year: 1949}),
       (c9:Master {id: 'c9', title: 'Nine', year: 1961}), (c10:Master {id: 'c10', title: 'Ten', year: 1962}),
       (cn:Master {id: 'cn', title: 'No year'}), (cz:Master {id: 'cz', title: 'Zero year', year: 0})
CREATE (a1:Release {id: 'ca1'}), (a2:Release {id: 'ca2'}), (a3:Release {id: 'ca3'}), (a4:Release {id: 'ca4'}),
       (a5:Release {id: 'ca5'}), (a6:Release {id: 'ca6'}), (a7:Release {id: 'ca7'}), (a8:Release {id: 'ca8'})
CREATE (a1)-[:IS]->(cool), (a1)-[:DERIVED_FROM]->(c9), (a2)-[:IS]->(cool), (a2)-[:DERIVED_FROM]->(c9),
       (a3)-[:IS]->(cool), (a3)-[:DERIVED_FROM]->(c10), (a4)-[:IS]->(cool), (a4)-[:DERIVED_FROM]->(c10),
       (a5)-[:IS]->(cool), (a5)-[:DERIVED_FROM]->(cn),
       (a6)-[:IS]->(cool), (a6)-[:DERIVED_FROM]->(cz),
       (a7)-[:IS]->(cool),
       (a8)-[:IS]->(cool), (a8)-[:IS]->(bop), (a8)-[:DERIVED_FROM]->(a01)
CREATE (o:Release {id: 'other-r'}), (o)-[:IS]->(other)
"""


async def test_style_landmarks_rank_tie_break_and_cap_on_a_seeded_graph(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Landmarks rank by release count, break ties by master id, and stop at the cap, on the real engine.

    The Cypher runs under the long server-side timeout, so this also proves the engine accepts the
    ``Query(..., timeout=...)`` wrapper and the ``$limit`` slice for the landmark read.
    """
    for cypher in (_LANDMARK_STYLES, _LANDMARK_BOP, _LANDMARK_BOP_EXTRA, _LANDMARK_COOL):
        await _consume(neo4j_driver, cypher)

    landmarks = (await query_style_landmarks(neo4j_driver))["landmarks"]

    assert LANDMARKS_PER_STYLE == 25
    bop = [row for row in landmarks if row["style"] == "Bop"]
    single = ["a01"] + [f"b{n:02d}" for n in range(3, 25)]
    assert [(row["master_id"], row["release_count"]) for row in bop] == [("b01", 5), ("b02", 3), *[(master_id, 1) for master_id in single]]
    assert bop[0] == {"style": "Bop", "master_id": "b01", "title": "Bop b01", "year": 1951, "release_count": 5}
    assert bop[2] == {"style": "Bop", "master_id": "a01", "title": "Shared", "year": 1949, "release_count": 1}

    cool = [row for row in landmarks if row["style"] == "Cool"]
    # c10 and c9 tie at two releases and sort as strings; the single-release masters follow by id.
    assert [(row["master_id"], row["release_count"]) for row in cool] == [("c10", 2), ("c9", 2), ("a01", 1), ("cn", 1), ("cz", 1)]
    # The master's own year, null when absent or zero. The masterless release adds no landmark.
    assert {row["master_id"]: row["year"] for row in cool} == {"c10": 1962, "c9": 1961, "a01": 1949, "cn": None, "cz": None}
    # A style whose only release has no master has no landmarks.
    assert {row["style"] for row in landmarks} == {"Bop", "Cool"}


# Co-tags. Hub is co-tagged with 27 partner styles P01..P27: P01 on 5 releases, P02 on 3, P03 on 2 (one
# of them written with duplicate edges to both styles, so counting without DISTINCT would give P03 five
# and rank it above P02), and the 24 others on one each. The top 25 keep P01, P02, P03 and the first 22
# single-release partners by name, so P26 and P27 fall off Hub's list, yet each still lists Hub under
# its own cap. A lone Hub-only release must not pair Hub with itself. Tri is tagged with P01 and P02 on
# one three-style release, which pairs all three ways. Solo has only a release of its own.
_COTAG_STYLES = """
UNWIND range(1, 27) AS n
CREATE (:Style {name: 'P' + CASE WHEN n < 10 THEN '0' ELSE '' END + toString(n)})
"""

_COTAG_NAMED_STYLES = "CREATE (:Style {name: 'Hub'}), (:Style {name: 'Tri'}), (:Style {name: 'Solo'})"

_COTAG_HUB = """
MATCH (hub:Style {name: 'Hub'})
UNWIND range(1, 27) AS n
WITH hub, n, 'P' + CASE WHEN n < 10 THEN '0' ELSE '' END + toString(n) AS name
MATCH (p:Style {name: name})
CREATE (r:Release {id: 'h-' + name}), (r)-[:IS]->(hub), (r)-[:IS]->(p)
"""

_COTAG_HUB_EXTRA = """
MATCH (hub:Style {name: 'Hub'})
UNWIND [['P01', 4], ['P02', 2]] AS spec
MATCH (p:Style {name: spec[0]})
UNWIND range(1, spec[1]) AS k
CREATE (r:Release {id: 'x' + toString(k) + '-' + spec[0]}), (r)-[:IS]->(hub), (r)-[:IS]->(p)
"""

_COTAG_EDGE_CASES = """
MATCH (hub:Style {name: 'Hub'}), (p03:Style {name: 'P03'}), (p01:Style {name: 'P01'}), (p02:Style {name: 'P02'}),
      (tri:Style {name: 'Tri'}), (solo:Style {name: 'Solo'})
CREATE (dup:Release {id: 'dup'}), (dup)-[:IS]->(hub), (dup)-[:IS]->(hub), (dup)-[:IS]->(p03), (dup)-[:IS]->(p03)
CREATE (hub_only:Release {id: 'hub-only'}), (hub_only)-[:IS]->(hub)
CREATE (three:Release {id: 'three'}), (three)-[:IS]->(tri), (three)-[:IS]->(p01), (three)-[:IS]->(p02)
CREATE (lone:Release {id: 'solo-r'}), (lone)-[:IS]->(solo)
"""


async def test_style_cotags_count_tie_break_cap_and_self_pairs_on_a_seeded_graph(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Co-tags count shared releases once, break ties by name, cap per style, and never pair a style with itself.

    The Cypher runs under the long server-side timeout, so this also proves the engine accepts the
    ``Query(..., timeout=...)`` wrapper and the ``$limit`` slice for the co-tag read.
    """
    for cypher in (_COTAG_STYLES, _COTAG_NAMED_STYLES, _COTAG_HUB, _COTAG_HUB_EXTRA, _COTAG_EDGE_CASES):
        await _consume(neo4j_driver, cypher)

    cotags = (await query_style_cotags(neo4j_driver))["cotags"]

    def listed(style: str) -> list[tuple[str, int]]:
        return [(row["other"], row["release_count"]) for row in cotags if row["style"] == style]

    assert COTAGS_PER_STYLE == 25
    # Counting: Hub's duplicate-edge release counts once, so P03 stays below P02. Ties: the single-release
    # partners follow by name. Cap: 25 kept, P26 and P27 fall off.
    singles = [(f"P{n:02d}", 1) for n in range(4, 26)]
    assert listed("Hub") == [("P01", 5), ("P02", 3), ("P03", 2), *singles]
    assert len(listed("Hub")) == COTAGS_PER_STYLE

    # Each pair appears under both of its styles with the same count, and a style past Hub's cap still lists Hub.
    assert listed("P01") == [("Hub", 5), ("P02", 1), ("Tri", 1)]
    assert listed("P26") == [("Hub", 1)]
    assert listed("Tri") == [("P01", 1), ("P02", 1)]

    # Self pairs: the Hub-only release adds nothing, and no row pairs a style with itself.
    assert all(row["style"] != row["other"] for row in cotags)
    # A style whose only release carries no other style has no co-tags.
    assert "Solo" not in {row["style"] for row in cotags}
    assert set(cotags[0]) == {"style", "other", "release_count"}
    # Rows come back grouped by style, count descending, then name.
    assert [row["style"] for row in cotags] == sorted(row["style"] for row in cotags)


# One group of three equal styles: 1,000 releases carry all three, over 100 masters of the group's own.
# Adding groups grows the catalog without growing any one style. Written a group at a time, because the
# integration Neo4j has a 256 MB heap.
_STYLE_GROUP = """
CREATE (a:Style {name: 'A' + toString($group)}), (b:Style {name: 'B' + toString($group)}), (c:Style {name: 'C' + toString($group)})
WITH a, b, c
UNWIND range(1, 100) AS m
CREATE (master:Master {id: toString($group) + '-' + toString(m), title: 't', year: 1970})
WITH a, b, c, m, master
UNWIND range(1, 10) AS n
CREATE (r:Release {id: toString($group) + '-' + toString(m) + '-' + toString(n)}),
       (r)-[:IS]->(a), (r)-[:IS]->(b), (r)-[:IS]->(c), (r)-[:DERIVED_FROM]->(master)
"""


async def _peak_memory(driver: AsyncResilientNeo4jDriver, cypher: str, **params: object) -> int:
    async with driver.session(database="neo4j") as session:
        result = await session.run(f"PROFILE {cypher}", params)
        # The profile only exists once the rows have been read.
        _ = [record async for record in result]
        summary = await result.consume()
    assert summary.profile is not None
    return int(summary.profile["args"]["GlobalMemory"])


@pytest.mark.parametrize(
    ("cypher", "limit"),
    [(_STYLE_LANDMARK_CYPHER, LANDMARKS_PER_STYLE), (_STYLE_COTAG_CYPHER, COTAGS_PER_STYLE)],
    ids=["landmarks", "cotags"],
)
async def test_style_reads_peak_at_one_style_however_large_the_catalog(neo4j_driver: AsyncResilientNeo4jDriver, cypher: str, limit: int) -> None:
    """Six times the catalog costs about the same memory, because each style's count is released in turn.

    The shared transaction pool ran out on the full graph when these reads counted every style at
    once, however long their timeout was. Their peak has to follow the largest style, not the catalog.

    The old statements fail this: the landmark read at 2.55 times the memory, and the co-tag read at
    6.00. The co-tag read only plans its whole-graph hash join with the production ``Style.name`` index
    in place, so the test creates it. The graph is removed in batches, because the next file's
    single-transaction cleanup cannot fit this many nodes in the integration transaction pool.
    """
    await _consume(neo4j_driver, "CREATE CONSTRAINT peak_memory_style_name IF NOT EXISTS FOR (s:Style) REQUIRE s.name IS UNIQUE")
    try:
        for group in range(1, 9):
            await _consume(neo4j_driver, _STYLE_GROUP, group=group)
        small = await _peak_memory(neo4j_driver, cypher, limit=limit)

        for group in range(9, 49):
            await _consume(neo4j_driver, _STYLE_GROUP, group=group)
        large = await _peak_memory(neo4j_driver, cypher, limit=limit)
    finally:
        await _consume(neo4j_driver, "MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 2000 ROWS")
        await _consume(neo4j_driver, "DROP CONSTRAINT peak_memory_style_name IF EXISTS")

    assert large < small * 2


# Labels for the longevity ranking. The releases are written so each rule changes the outcome if it
# breaks: the undated and year-zero releases would widen or inflate Old's figures, the duplicate edge
# would give Old a sixth release, and the stub spans more years than anything else, so it would come
# first if a nameless label were ranked.
_LONGEVITY_LABELS = """
CREATE (old:Label {id: '20', name: 'Old'}), (stub:Label {id: '1818'}), (undated:Label {id: '30', name: 'Undated'}),
       (more:Label {id: '40', name: 'More'}), (fewer:Label {id: '41', name: 'Fewer'}),
       (tie_b:Label {id: '6', name: 'Tie B'}), (tie_a:Label {id: '50', name: 'Tie A'})
CREATE (o1:Release {id: 'o1', year: 1950}), (o2:Release {id: 'o2', year: 1961}), (o3:Release {id: 'o3', year: 1962}),
       (o4:Release {id: 'o4', year: 1975}), (o5:Release {id: 'o5', year: 1976}), (o6:Release {id: 'o6', year: 0}),
       (o7:Release {id: 'o7'})
CREATE (o1)-[:ON]->(old), (o2)-[:ON]->(old), (o3)-[:ON]->(old), (o4)-[:ON]->(old), (o5)-[:ON]->(old),
       (o5)-[:ON]->(old), (o6)-[:ON]->(old), (o7)-[:ON]->(old)
CREATE (s1:Release {id: 's1', year: 1900}), (s2:Release {id: 's2', year: 2020}), (s1)-[:ON]->(stub), (s2)-[:ON]->(stub)
CREATE (u1:Release {id: 'u1', year: 0}), (u2:Release {id: 'u2'}), (u1)-[:ON]->(undated), (u2)-[:ON]->(undated)
CREATE (m1:Release {id: 'm1', year: 1990}), (m2:Release {id: 'm2', year: 2000}), (m3:Release {id: 'm3', year: 2000}),
       (m1)-[:ON]->(more), (m2)-[:ON]->(more), (m3)-[:ON]->(more)
CREATE (f1:Release {id: 'f1', year: 1990}), (f2:Release {id: 'f2', year: 2000}), (f1)-[:ON]->(fewer), (f2)-[:ON]->(fewer)
CREATE (a1:Release {id: 'a1', year: 2001}), (a2:Release {id: 'a2', year: 2002}), (a1)-[:ON]->(tie_a), (a2)-[:ON]->(tie_a)
CREATE (b1:Release {id: 'b1', year: 2001}), (b2:Release {id: 'b2', year: 2002}), (b1)-[:ON]->(tie_b), (b2)-[:ON]->(tie_b)
"""


async def test_label_longevity_ranks_named_dated_labels_on_a_seeded_graph(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Span, totals, peak decade, tie-breaks and exclusions hold on the real engine, under the long timeout."""
    await _consume(neo4j_driver, _LONGEVITY_LABELS)

    labels = await query_label_longevity(neo4j_driver, limit=10)

    # Old spans 1950-1976 on five dated releases: the 1960s and 1970s tie, so the earlier decade wins.
    assert labels[0] == {
        "label_id": "20",
        "label_name": "Old",
        "first_year": 1950,
        "last_year": 1976,
        "years_active": 27,
        "total_releases": 5,
        "peak_decade": 1960,
        "is_placeholder": False,
    }
    # Equal spans rank by releases; equal spans and releases rank by id as a string, so '50' precedes '6'.
    assert [row["label_name"] for row in labels] == ["Old", "More", "Fewer", "Tie A", "Tie B"]
    assert labels[1]["peak_decade"] == 2000
    # The stub has no name, and Undated has no dated release, so neither can be stored.
    assert all(row["label_name"] for row in labels)

    assert [row["label_name"] for row in await query_label_longevity(neo4j_driver, limit=2)] == ["Old", "More"]


# One label per case, each spanning a different number of years, longest first.
_SEED_PLACEHOLDER_CASES = """
UNWIND $labels AS label
CREATE (l:Label {id: label.id, name: label.name})
CREATE (:Release {id: label.id + 'a', year: 1900})-[:ON]->(l), (:Release {id: label.id + 'b', year: label.last_year})-[:ON]->(l)
"""


async def _seed_placeholder_cases(driver: AsyncResilientNeo4jDriver) -> None:
    labels = [
        {"id": label_id, "name": name, "last_year": 2026 - index} for index, (label_id, name, _placeholder) in enumerate(PLACEHOLDER_LABEL_CASES)
    ]
    await _consume(driver, _SEED_PLACEHOLDER_CASES, labels=labels)


async def test_the_engine_applies_the_placeholder_rule_to_real_catalog_names(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Neo4j's regex engine, not Python's, decides in production: it must agree on every case."""
    await _seed_placeholder_cases(neo4j_driver)
    real = [label_id for label_id, _name, placeholder in PLACEHOLDER_LABEL_CASES if not placeholder]
    placeholders = {label_id for label_id, _name, placeholder in PLACEHOLDER_LABEL_CASES if placeholder}

    default = await query_label_longevity(neo4j_driver, limit=500)
    assert [row["label_id"] for row in default] == real
    assert not any(row["is_placeholder"] for row in default)

    included = await query_label_longevity(neo4j_driver, limit=500, include_placeholders=True)
    assert {row["label_id"] for row in included if row["is_placeholder"]} == placeholders
    assert [row for row in included if not row["is_placeholder"]] == default
    assert [row["label_id"] for row in included] == [label_id for label_id, _name, _placeholder in PLACEHOLDER_LABEL_CASES]


async def test_the_route_ranks_real_labels_and_includes_placeholders_by_choice(
    neo4j_driver: AsyncResilientNeo4jDriver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Placeholders rank above every real label here, and still take no place from one."""
    await _seed_placeholder_cases(neo4j_driver)
    first_real = [label_id for label_id, _name, placeholder in PLACEHOLDER_LABEL_CASES if not placeholder][:2]
    path = "/api/internal/insights/label-longevity?limit=2"

    default = (await _get_insights_route(neo4j_driver, monkeypatch, path)).json()["items"]
    included = (await _get_insights_route(neo4j_driver, monkeypatch, f"{path}&include_placeholders=true")).json()["items"]

    assert [row["label_id"] for row in default] == first_real
    assert [row for row in included if not row["is_placeholder"]] == default
    assert [row["label_id"] for row in included if row["is_placeholder"]] == ["1818", "147757"]
    assert included[0]["label_name"] == "Not On Label"


_GROUP_READ_ROUTES = [
    pytest.param("/api/internal/insights/label-longevity", "_LABEL_LONGEVITY_CYPHER", "LABEL_LONGEVITY_QUERY_TIMEOUT_SECONDS", id="label-longevity"),
    pytest.param("/api/internal/insights/style-landmarks", "_STYLE_LANDMARK_CYPHER", "STYLE_LANDMARK_QUERY_TIMEOUT_SECONDS", id="style-landmarks"),
    pytest.param("/api/internal/insights/style-cotags", "_STYLE_COTAG_CYPHER", "STYLE_COTAG_QUERY_TIMEOUT_SECONDS", id="style-cotags"),
]

_OUTLASTS_ITS_BUDGET = "UNWIND range(1, 1000000000) AS value RETURN sum(toFloat(value)) AS total"
# Grows many small lists, so the 128 MiB pool fails it in about a second. One long collect() doubles a
# single array and runs the 256 MB heap out instead, a different failure from the one Lux logged. The
# integration script sets that pool: at Neo4j's default of 70% of heap, this read hung late in a full
# suite run instead of failing.
_OUTGROWS_THE_POOL = "UNWIND range(1, 1000000000) AS value WITH value % 1000 AS bucket, collect(value) AS values RETURN count(*) AS total"


async def _get_insights_route(driver: AsyncResilientNeo4jDriver, monkeypatch: pytest.MonkeyPatch, path: str) -> httpx.Response:
    """Call the real route handler over ASGI, on the real driver, in this test's event loop."""
    app = FastAPI()
    app.include_router(insights_compute.router)
    app.dependency_overrides[insights_compute.require_internal_secret] = lambda: None
    monkeypatch.setattr(insights_compute, "_neo4j", driver)
    monkeypatch.setattr(limiter, "enabled", False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://catalog-api.invalid") as client:
        return await client.get(path)


@pytest.mark.parametrize(("path", "statement", "budget"), _GROUP_READ_ROUTES)
async def test_a_real_timeout_reaches_the_caller_as_a_retryable_503(
    neo4j_driver: AsyncResilientNeo4jDriver,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    statement: str,
    budget: str,
) -> None:
    """The server's own timeout, through the route, is a retryable 503 and never an empty result."""
    monkeypatch.setattr(insights_neo4j_queries, statement, _OUTLASTS_ITS_BUDGET)
    monkeypatch.setattr(insights_neo4j_queries, budget, 0.05)

    response = await _get_insights_route(neo4j_driver, monkeypatch, path)

    assert response.status_code == 503
    assert response.json() == {
        "error": "Neo4j temporarily unavailable (retryable error)",
        "code": "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
    }


@pytest.mark.parametrize(("path", "statement", "budget"), _GROUP_READ_ROUTES)
async def test_a_real_memory_pool_failure_reaches_the_caller_as_a_retryable_503(
    neo4j_driver: AsyncResilientNeo4jDriver,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    statement: str,
    budget: str,
) -> None:
    """The failure Lux logged, raised by a real pool, is a retryable 503 and never an empty result."""
    monkeypatch.setattr(insights_neo4j_queries, statement, _OUTGROWS_THE_POOL)
    monkeypatch.setattr(insights_neo4j_queries, budget, 30.0)

    response = await _get_insights_route(neo4j_driver, monkeypatch, path)

    assert response.status_code == 503
    assert response.json() == {
        "error": "Neo4j temporarily unavailable (retryable error)",
        "code": "Neo.TransientError.General.MemoryPoolOutOfMemoryError",
    }


async def test_rarity_masterless_hubs_and_duplicate_edges(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """Both zero types stay standalone; real masters retain pressing/reissue semantics."""
    from api.queries.rarity_queries import _PRESSING_QUERY, _TEMPORAL_QUERY
    from api.rarity.families.grooved import compute_pressing_scarcity_score

    await _consume(
        neo4j_driver,
        "CREATE (z:Master {id:'0'}), (nz:Master {id:0}), (u:Master {id:'u'}), (m:Master {id:'m'}), "
        "(a:Release {id:'standalone',year:1999}), (b:Release {id:'zero',year:1999}), "
        "(c:Release {id:'numeric-zero',year:1999}), (d:Release {id:'unique',year:1999}), "
        "(e:Release {id:'multi',year:2000}), (f:Release {id:'sibling',year:2020}), "
        "(g:Release {id:'false-reissue',year:2025}), (h:Release {id:'numeric-false-reissue',year:2025}), "
        "(b)-[:DERIVED_FROM]->(z), (g)-[:DERIVED_FROM]->(z), (c)-[:DERIVED_FROM]->(nz), "
        "(h)-[:DERIVED_FROM]->(nz), (d)-[:DERIVED_FROM]->(u), (e)-[:DERIVED_FROM]->(m), "
        "(f)-[:DERIVED_FROM]->(m), (f)-[:DERIVED_FROM]->(m)",
    )
    ids = ["standalone", "zero", "numeric-zero", "unique", "multi", "sibling"]
    pressing_rows = await run_query(neo4j_driver, _PRESSING_QUERY, database="neo4j", timeout=5, ids=ids)
    pressing = {row["release_id"]: row["pressing_count"] for row in pressing_rows}
    assert pressing == {"standalone": 0, "zero": 0, "numeric-zero": 0, "unique": 1, "multi": 2, "sibling": 2}
    assert compute_pressing_scarcity_score(pressing["zero"]) == 90.0
    assert compute_pressing_scarcity_score(pressing["unique"]) == 100.0
    temporal_rows = await run_query(neo4j_driver, _TEMPORAL_QUERY, database="neo4j", timeout=5, ids=ids)
    assert {row["release_id"]: row["latest_sibling_year"] for row in temporal_rows} == {
        "standalone": None,
        "zero": None,
        "numeric-zero": None,
        "unique": None,
        "multi": 2020,
        "sibling": 2000,
    }


async def test_rarity_zero_master_page_does_not_expand_hub(neo4j_driver: AsyncResilientNeo4jDriver) -> None:
    """A full 20k sentinel page must do linear work rather than 400m sibling rows."""
    from neo4j import Query

    from api.queries.rarity_queries import _PRESSING_QUERY, _TEMPORAL_QUERY, RARITY_PAGE_SIZE

    await _consume(neo4j_driver, "CREATE CONSTRAINT rarity_release_id IF NOT EXISTS FOR (r:Release) REQUIRE r.id IS UNIQUE")
    await _consume(
        neo4j_driver,
        "CREATE (m:Master {id:'0'}) WITH m UNWIND range(1, $size) AS id CREATE (:Release {id:toString(id),year:1999})-[:DERIVED_FROM]->(m)",
        size=RARITY_PAGE_SIZE,
    )
    ids = [str(index) for index in range(1, RARITY_PAGE_SIZE + 1)]

    def db_hits(plan) -> int:
        return plan.get("dbHits", 0) + sum(db_hits(child) for child in plan.get("children", []))

    async with neo4j_driver.session(database="neo4j") as session:
        for query in (_PRESSING_QUERY, _TEMPORAL_QUERY):
            started = perf_counter()
            result = await session.run(Query("PROFILE " + query, timeout=120), ids=ids)
            rows = [dict(row) async for row in result]
            summary = await result.consume()
            elapsed = perf_counter() - started
            assert len(rows) == RARITY_PAGE_SIZE
            assert all(row.get("pressing_count", 0) == 0 and row.get("latest_sibling_year") is None for row in rows)
            hits = db_hits(summary.profile)
            # A profile records actual storage work. This bound allows planner
            # variation but rejects even a fraction of a quadratic 20k hub scan.
            assert hits < RARITY_PAGE_SIZE * 50
            assert elapsed < 120
            print(f"rarity sentinel page: rows={len(rows)} db_hits={hits} seconds={elapsed:.3f}")
