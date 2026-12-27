"""Neo4j Cypher queries for collection gap analysis.

Finds releases that a user does NOT own for a given label, artist, or master,
enabling "Complete My Collection" functionality.

Records Discogs removed (docs/removed-records.md) are never a gap: a list of what to look for leaves them out. A removed
release the user owns still counts as owned, and the summary's ``total`` is the live releases plus the owned ones, so
``missing = total - owned`` is exactly the length of the unfiltered gap list. Metadata lookups by id answer for a removed
artist, label or master too, marked with ``removed_from_discogs`` and ``removed_in_dump``.

Graph model used:
  (User)-[:COLLECTED]->(Release)-[:BY]->(Artist)
  (User)-[:COLLECTED]->(Release)-[:ON]->(Label)
  (User)-[:WANTS]->(Release)
  (Release)-[:DERIVED_FROM]->(Master)
  (Release)-[:ISSUED_ON {qty, source}]->(Medium)-[:IN_FAMILY]->(MediaFamily)
  Release nodes have: id, title, year, formats (list of strings, deprecated),
  media_families (list of canonical family ids), sha256
"""

import asyncio
from typing import Any

from common import AsyncResilientNeo4jDriver

from api.identity import native_ids_for
from api.queries.helpers import run_count, run_query
from api.queries.removed import cypher as with_removed


async def attach_gap_identity(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add the ADR 0009 native id to gap rows.

    A gap row names a release the user does *not* own, so it gains `gm_item_id` and no
    owned copy: there is no copy to identify. The native id is resolved from the alias
    table rather than read off the graph node, which holds only a projection of identity.
    """
    if not rows:
        return rows
    gm_ids = await native_ids_for("release", [row["id"] for row in rows if row.get("id")])
    for row in rows:
        row["gm_item_id"] = gm_ids.get(str(row.get("id")))
    return rows


def _build_filters(exclude_wantlist: bool, families: list[str] | None, mediums: list[str] | None) -> str:
    """Build optional WHERE clause fragments for gap queries.

    ADR 0007: a family id matches the release's ``media_families`` list
    property directly; a medium id needs the ``ISSUED_ON`` -> ``Medium``
    traversal since medium ids are not stored on the release node itself.
    Combining both filters is an OR — a release matches the ``media``
    parameter if either its family or one of its mediums is requested.
    """
    clauses: list[str] = []
    if exclude_wantlist:
        clauses.append("AND NOT (u)-[:WANTS]->(r)")
    family_match = "ANY(f IN r.media_families WHERE f IN $families)"
    medium_match = "EXISTS { MATCH (r)-[:ISSUED_ON]->(med:Medium) WHERE med.id IN $mediums }"
    if families and mediums:
        clauses.append(f"AND ({family_match} OR {medium_match})")
    elif families:
        clauses.append(f"AND {family_match}")
    elif mediums:
        clauses.append(f"AND {medium_match}")
    return "\n    ".join(clauses)


async def get_label_gaps(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    label_id: str,
    limit: int = 50,
    offset: int = 0,
    exclude_wantlist: bool = False,
    families: list[str] | None = None,
    mediums: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Get releases on a label that the user does not own."""
    extra = _build_filters(exclude_wantlist, families, mediums)
    cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (l:Label {{id: $label_id}})<-[:ON]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    WITH DISTINCT u, r
    ORDER BY r.year DESC, r.title, r.id
    SKIP $offset LIMIT $limit
    OPTIONAL MATCH (r)-[:BY]->(a:Artist)
    OPTIONAL MATCH (r)-[:IS]->(g:Genre)
    OPTIONAL MATCH (u)-[w:WANTS]->(r)
    WITH r,
         collect(DISTINCT a.name)[0] AS artist_name,
         collect(DISTINCT g.name) AS genres,
         w IS NOT NULL AS on_wantlist
    RETURN r.id AS id, r.title AS title, r.year AS year,
           r.formats AS formats, artist_name AS artist, genres, on_wantlist
    ORDER BY r.year DESC, r.title, r.id
    """)
    count_cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (l:Label {{id: $label_id}})<-[:ON]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    RETURN count(r) AS total
    """)
    params: dict[str, Any] = {"user_id": user_id, "label_id": label_id, "limit": limit, "offset": offset}
    if families:
        params["families"] = families
    if mediums:
        params["mediums"] = mediums
    results, total = await asyncio.gather(run_query(driver, cypher, **params), run_count(driver, count_cypher, **params))
    return await attach_gap_identity(results), total


async def get_label_gap_summary(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    label_id: str,
) -> dict[str, Any]:
    """Get summary counts for a label: total releases, owned, missing."""
    cypher = with_removed("""
    MATCH (l:Label {id: $label_id})
    OPTIONAL MATCH (l)<-[:ON]-(r:Release) WHERE LIVE(r)
    WITH l, count(DISTINCT r) AS live_releases
    OPTIONAL MATCH (u:User {id: $user_id})-[:COLLECTED]->(c:Release)-[:ON]->(l)
    WITH live_releases, count(DISTINCT c) AS owned, count(DISTINCT CASE WHEN REMOVED(c) THEN c END) AS owned_removed
    RETURN live_releases + owned_removed AS total, owned, live_releases + owned_removed - owned AS missing
    """)
    rows = await run_query(driver, cypher, user_id=user_id, label_id=label_id)
    if rows:
        return {"total": rows[0]["total"], "owned": rows[0]["owned"], "missing": rows[0]["missing"]}
    return {"total": 0, "owned": 0, "missing": 0}


async def get_label_metadata(
    driver: AsyncResilientNeo4jDriver,
    label_id: str,
) -> dict[str, Any] | None:
    """Get label name and ID."""
    rows = await run_query(driver, with_removed("MATCH (l:Label {id: $label_id}) RETURN l.id AS id, l.name AS name, MARKS(l)"), label_id=label_id)
    return rows[0] if rows else None


async def get_artist_gaps(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    artist_id: str,
    limit: int = 50,
    offset: int = 0,
    exclude_wantlist: bool = False,
    families: list[str] | None = None,
    mediums: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Get releases by an artist that the user does not own."""
    extra = _build_filters(exclude_wantlist, families, mediums)
    cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (a:Artist {{id: $artist_id}})<-[:BY]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    WITH DISTINCT u, r
    ORDER BY r.year DESC, r.title, r.id
    SKIP $offset LIMIT $limit
    OPTIONAL MATCH (r)-[:ON]->(l:Label)
    OPTIONAL MATCH (r)-[:IS]->(g:Genre)
    OPTIONAL MATCH (u)-[w:WANTS]->(r)
    WITH r,
         collect(DISTINCT l.name)[0] AS label_name,
         collect(DISTINCT g.name) AS genres,
         w IS NOT NULL AS on_wantlist
    RETURN r.id AS id, r.title AS title, r.year AS year,
           r.formats AS formats, label_name AS label, genres, on_wantlist
    ORDER BY r.year DESC, r.title, r.id
    """)
    count_cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (a:Artist {{id: $artist_id}})<-[:BY]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    RETURN count(r) AS total
    """)
    params: dict[str, Any] = {"user_id": user_id, "artist_id": artist_id, "limit": limit, "offset": offset}
    if families:
        params["families"] = families
    if mediums:
        params["mediums"] = mediums
    results, total = await asyncio.gather(run_query(driver, cypher, **params), run_count(driver, count_cypher, **params))
    return await attach_gap_identity(results), total


async def get_artist_gap_summary(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    artist_id: str,
) -> dict[str, Any]:
    """Get summary counts for an artist: total releases, owned, missing."""
    cypher = with_removed("""
    MATCH (a:Artist {id: $artist_id})
    OPTIONAL MATCH (a)<-[:BY]-(r:Release) WHERE LIVE(r)
    WITH a, count(DISTINCT r) AS live_releases
    OPTIONAL MATCH (u:User {id: $user_id})-[:COLLECTED]->(c:Release)-[:BY]->(a)
    WITH live_releases, count(DISTINCT c) AS owned, count(DISTINCT CASE WHEN REMOVED(c) THEN c END) AS owned_removed
    RETURN live_releases + owned_removed AS total, owned, live_releases + owned_removed - owned AS missing
    """)
    rows = await run_query(driver, cypher, user_id=user_id, artist_id=artist_id)
    if rows:
        return {"total": rows[0]["total"], "owned": rows[0]["owned"], "missing": rows[0]["missing"]}
    return {"total": 0, "owned": 0, "missing": 0}


async def get_artist_metadata(
    driver: AsyncResilientNeo4jDriver,
    artist_id: str,
) -> dict[str, Any] | None:
    """Get artist name and ID."""
    rows = await run_query(driver, with_removed("MATCH (a:Artist {id: $artist_id}) RETURN a.id AS id, a.name AS name, MARKS(a)"), artist_id=artist_id)
    return rows[0] if rows else None


async def get_master_gaps(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    master_id: str,
    limit: int = 50,
    offset: int = 0,
    exclude_wantlist: bool = False,
    families: list[str] | None = None,
    mediums: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Get editions of a master release that the user does not own."""
    extra = _build_filters(exclude_wantlist, families, mediums)
    cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (m:Master {{id: $master_id}})<-[:DERIVED_FROM]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    WITH DISTINCT u, r
    ORDER BY r.year DESC, r.title, r.id
    SKIP $offset LIMIT $limit
    OPTIONAL MATCH (r)-[:BY]->(a:Artist)
    OPTIONAL MATCH (r)-[:ON]->(l:Label)
    OPTIONAL MATCH (r)-[:IS]->(g:Genre)
    OPTIONAL MATCH (u)-[w:WANTS]->(r)
    WITH r,
         collect(DISTINCT a.name)[0] AS artist_name,
         collect(DISTINCT l.name)[0] AS label_name,
         collect(DISTINCT g.name) AS genres,
         w IS NOT NULL AS on_wantlist
    RETURN r.id AS id, r.title AS title, r.year AS year,
           r.formats AS formats, artist_name AS artist, label_name AS label,
           genres, on_wantlist
    ORDER BY r.year DESC, r.title, r.id
    """)
    count_cypher = with_removed(f"""
    MATCH (u:User {{id: $user_id}})
    MATCH (m:Master {{id: $master_id}})<-[:DERIVED_FROM]-(r:Release)
    WHERE NOT (u)-[:COLLECTED]->(r) AND LIVE(r)
    {extra}
    RETURN count(r) AS total
    """)
    params: dict[str, Any] = {"user_id": user_id, "master_id": master_id, "limit": limit, "offset": offset}
    if families:
        params["families"] = families
    if mediums:
        params["mediums"] = mediums
    results, total = await asyncio.gather(run_query(driver, cypher, **params), run_count(driver, count_cypher, **params))
    return await attach_gap_identity(results), total


async def get_master_gap_summary(
    driver: AsyncResilientNeo4jDriver,
    user_id: str,
    master_id: str,
) -> dict[str, Any]:
    """Get summary counts for a master: total editions, owned, missing."""
    cypher = with_removed("""
    MATCH (m:Master {id: $master_id})
    OPTIONAL MATCH (m)<-[:DERIVED_FROM]-(r:Release) WHERE LIVE(r)
    WITH m, count(DISTINCT r) AS live_releases
    OPTIONAL MATCH (u:User {id: $user_id})-[:COLLECTED]->(c:Release)-[:DERIVED_FROM]->(m)
    WITH live_releases, count(DISTINCT c) AS owned, count(DISTINCT CASE WHEN REMOVED(c) THEN c END) AS owned_removed
    RETURN live_releases + owned_removed AS total, owned, live_releases + owned_removed - owned AS missing
    """)
    rows = await run_query(driver, cypher, user_id=user_id, master_id=master_id)
    if rows:
        return {"total": rows[0]["total"], "owned": rows[0]["owned"], "missing": rows[0]["missing"]}
    return {"total": 0, "owned": 0, "missing": 0}


async def get_master_metadata(
    driver: AsyncResilientNeo4jDriver,
    master_id: str,
) -> dict[str, Any] | None:
    """Get master title and ID."""
    rows = await run_query(
        driver, with_removed("MATCH (m:Master {id: $master_id}) RETURN m.id AS id, m.title AS name, MARKS(m)"), master_id=master_id
    )
    return rows[0] if rows else None
