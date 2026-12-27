"""Collaboration Network endpoints — artist connection graph and centrality.

Provides multi-hop collaborator traversal, betweenness centrality scores,
and community/cluster detection around artists.
"""

import json
from typing import Any

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from neo4j.exceptions import ClientError as Neo4jClientError

from api.cache_budget import store_within_budget
from api.limiter import limiter
from api.queries import network_queries
from api.queries.removed import mark_fields
from api.telemetry import CACHE_NETWORK_CENTRALITY, CACHE_NETWORK_CLUSTER, cache_get, record_cache_write_failure
from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/network", tags=["network"])

_neo4j: Any = None
_valkey: Any = None

# Cache TTL for centrality and cluster results (1 hour — moderately expensive)
# Both keys carry the caller's artist id, so these caches live under the shared key budget (gm-catalog-api-53q1).
_NETWORK_CACHE_TTL = 3600


def configure(neo4j: Any, valkey: Any = None) -> None:
    """Configure the network router with database connections."""
    global _neo4j, _valkey
    _neo4j = neo4j
    _valkey = valkey


@router.get("/artist/{artist_id}/collaborators")
@limiter.limit("30/minute")
async def artist_collaborators(
    request: Request,  # noqa: ARG001
    artist_id: str,
    depth: int = Query(2, ge=1, le=3),
    limit: int = Query(50, ge=1, le=200),
) -> JSONResponse:
    """Return direct and indirect collaborators via shared releases.

    Depth controls how many hops to traverse:
    - depth=1: direct collaborators only
    - depth=2: collaborators of collaborators (default)
    - depth=3: accepted for compatibility; only two hops are traversed, so it is
      answered as depth=2 and the response reports ``depth: 2``

    Collaborators of collaborators are reached only through bridge artists with at most
    5,000 credits and a name, so placeholders such as "Various" do not connect everyone.
    """
    effective_depth = min(depth, network_queries.MAX_COLLABORATOR_DEPTH)
    if not _neo4j:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)

    try:
        identity = await network_queries.get_artist_identity(_neo4j, artist_id)
        if not identity:
            return JSONResponse(content={"error": f"Artist '{artist_id}' not found"}, status_code=404)

        collaborators, total, truncated = await network_queries.get_collaborator_page(
            _neo4j,
            artist_id,
            depth=effective_depth,
            limit=limit,
        )
    except Neo4jClientError as exc:
        if "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Network collaborators query timed out", artist_id=artist_id, depth=depth)
            return JSONResponse(
                content={"error": "Network collaborators query timed out — try reducing depth or limit"},
                status_code=504,
            )
        raise

    return JSONResponse(
        content={
            "artist_id": identity["artist_id"],
            "artist_name": identity["artist_name"],
            "depth": effective_depth,
            "collaborators": collaborators,
            "total": total,
            "truncated": truncated,
            **mark_fields(identity),
        }
    )


@router.get("/artist/{artist_id}/centrality")
@limiter.limit("30/minute")
async def artist_centrality(
    request: Request,  # noqa: ARG001
    artist_id: str,
) -> JSONResponse:
    """Return degree and collaboration centrality scores for an artist."""
    if not _neo4j:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)

    # Check Valkey cache
    cache_key = valkey_key(f"network:centrality:{artist_id}")
    if _valkey:
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_NETWORK_CENTRALITY)
            if cached:
                return JSONResponse(content=json.loads(cached))
        except Exception:
            logger.debug("⚠️ Network centrality cache get failed", key=cache_key)

    try:
        result = await network_queries.get_artist_centrality(_neo4j, artist_id)
    except Neo4jClientError as exc:
        if "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Network centrality query timed out", artist_id=artist_id)
            return JSONResponse(
                content={"error": "Centrality query timed out — try again later"},
                status_code=504,
            )
        raise

    if not result:
        return JSONResponse(content={"error": f"Artist '{artist_id}' not found"}, status_code=404)

    response = {
        "artist_id": result["artist_id"],
        "artist_name": result["artist_name"],
        "centrality": {
            "degree": result["degree"],
            "collaborator_count": result["collaborator_count"],
            "collaboration_releases": result["collaboration_releases"],
            "group_count": result["group_count"],
            "alias_count": result["alias_count"],
        },
        **mark_fields(result),
    }

    if _valkey:
        try:
            await store_within_budget(
                _valkey,
                cache=CACHE_NETWORK_CENTRALITY,
                key=cache_key,
                value=json.dumps(response),
                ttl=_NETWORK_CACHE_TTL,
                cost=result["collaboration_releases"],
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_NETWORK_CENTRALITY, exc)

    return JSONResponse(content=response)


@router.get("/cluster/{artist_id}")
@limiter.limit("30/minute")
async def artist_cluster(
    request: Request,  # noqa: ARG001
    artist_id: str,
    limit: int = Query(50, ge=1, le=200),
) -> JSONResponse:
    """Detect community/cluster around an artist.

    Groups connected artists by their primary genre to approximate
    community structure via shared-release co-occurrence.
    """
    if not _neo4j:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)

    # Check Valkey cache
    cache_key = valkey_key(f"network:cluster:{artist_id}:{limit}")
    if _valkey:
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_NETWORK_CLUSTER)
            if cached:
                return JSONResponse(content=json.loads(cached))
        except Exception:
            logger.debug("⚠️ Network cluster cache get failed", key=cache_key)

    try:
        identity = await network_queries.get_artist_identity(_neo4j, artist_id)
        if not identity:
            return JSONResponse(content={"error": f"Artist '{artist_id}' not found"}, status_code=404)

        clusters = await network_queries.get_artist_cluster(_neo4j, artist_id, limit=limit)
    except Neo4jClientError as exc:
        if "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Network cluster query timed out", artist_id=artist_id)
            return JSONResponse(
                content={"error": "Cluster detection query timed out — try again later"},
                status_code=504,
            )
        raise

    response = {
        "artist_id": identity["artist_id"],
        "artist_name": identity["artist_name"],
        "clusters": clusters,
        "total_clusters": len(clusters),
        "total_members": sum(c["size"] for c in clusters),
    }

    if _valkey:
        try:
            await store_within_budget(
                _valkey,
                cache=CACHE_NETWORK_CLUSTER,
                key=cache_key,
                value=json.dumps(response),
                ttl=_NETWORK_CACHE_TTL,
                # The artist's own release count: the page size the caller picked must not set the weight.
                cost=identity.get("release_count") or 0,
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_NETWORK_CLUSTER, exc)

    return JSONResponse(content=response)
