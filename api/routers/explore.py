"""Explore endpoints — migrated from explore service."""

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Coroutine
from typing import Annotated, Any

import structlog
from common.media import legacy_format_names_to_media
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from neo4j.exceptions import ClientError as Neo4jClientError
from psycopg.errors import QueryCanceled

from api import genre_tree_store, request_budgets
from api.cache_budget import budget_for, store_within_budget
from api.dependencies import get_optional_user
from api.import_cache import observed_state
from api.limiter import caller_key_func, limit_for, limiter
from api.models import PathNode, PathResponse
from api.path_identifiers import is_refused_identifier, unknown_route
from api.queries import collaborator_queries
from api.queries.neo4j_queries import (
    AUTOCOMPLETE_DISPATCH,
    COUNT_DISPATCH,
    DETAILS_DISPATCH,
    EXPAND_DISPATCH,
    EXPLORE_DISPATCH,
    TRENDS_DISPATCH,
    AmbiguousLabelNameError,
    PathEndpointRemovedError,
    PathTooBroadError,
    TrendsBusyError,
    find_shortest_path,
    get_genre_emergence,
    get_graph_stats,
    get_year_range,
    node_label_to_type,
    resolve_label_id,
)
from api.queries.neo4j_queries import (
    DEFAULT_PATH_DEPTH as _DEFAULT_PATH_DEPTH,
)
from api.queries.neo4j_queries import (
    MAX_PATH_DEPTH as _MAX_PATH_DEPTH,
)
from api.queries.release_media_queries import get_release_catalog_blocks, get_release_media
from api.queries.removed import mark_fields
from api.queries.strata_queries import get_shared_personnel, get_strata_catalog, get_strata_labels, get_strata_marks, get_strata_root
from api.strata import (
    DEFAULT_BUDGET,
    MAX_ROOT_RELEASES,
    Budget,
    BudgetError,
    Catalog,
    FocusNotFoundError,
    Mark,
    apply_labels,
    build_strata,
    decode_catalog,
    encode_catalog,
    label_targets,
)
from api.telemetry import CACHE_EXPAND, CACHE_EXPLORE, CACHE_STRATA, CACHE_STRATA_PERSONNEL, CACHE_TRENDS, cache_get, record_cache_write_failure
from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

router = APIRouter()

_neo4j_driver: Any = None
_valkey: Any = None
_pg_pool: Any = None

# Valkey cache TTL for trends (genre/style/label) and explore (artist/label)
# 24 hours — data changes only on import
_TRENDS_CACHE_TTL = 86400
_EXPLORE_CACHE_TTL = 86400

# An entity with fewer releases than this is not stored. The key of every entry is chosen by the caller
# and a full budget refuses rather than evicts, so cheap names (a stub artist, a typo) would otherwise
# hold the slots that the heavy roots need (gm-catalog-api-dcwo). The cost is the entity's release
# count, which the data fixes: unlike a measured latency, a client cannot raise it with load.
_MIN_CACHE_RELEASES = 500


def configure(neo4j: Any, jwt_secret: str | None, valkey: Any = None, pg_pool: Any = None) -> None:  # noqa: ARG001
    global _neo4j_driver, _valkey, _pg_pool
    _neo4j_driver = neo4j
    _valkey = valkey
    _pg_pool = pg_pool


# Keyed on the import-cache state too, so an import (which may mark or unmark records Discogs removed) retires every entry
# without a restart (docs/removed-records.md).
_autocomplete_cache: OrderedDict[tuple[str, str, int, str], list[dict[str, Any]]] = OrderedDict()
_AUTOCOMPLETE_CACHE_MAX = 512
_autocomplete_lock: asyncio.Lock | None = None  # lazy init to avoid binding to wrong event loop


def _get_cache_key(query: str, entity_type: str, limit: int) -> tuple[str, str, int, str]:
    return (query.lower().strip(), entity_type, limit, observed_state() or "")


def _build_categories(entity_type: str, result: dict[str, Any]) -> list[dict[str, Any]]:
    if entity_type == "artist":
        return [
            {"id": "cat-releases", "name": "Releases", "category": "releases", "count": result.get("release_count", 0)},
            {"id": "cat-labels", "name": "Labels", "category": "labels", "count": result.get("label_count", 0)},
            {"id": "cat-aliases", "name": "Aliases & Members", "category": "aliases", "count": result.get("alias_count", 0)},
        ]
    if entity_type == "genre":
        return [
            {"id": "cat-releases", "name": "Releases", "category": "releases", "count": result.get("release_count", 0)},
            {"id": "cat-artists", "name": "Artists", "category": "artists", "count": result.get("artist_count", 0)},
            {"id": "cat-labels", "name": "Labels", "category": "labels", "count": result.get("label_count", 0)},
            {"id": "cat-styles", "name": "Styles", "category": "styles", "count": result.get("style_count", 0)},
        ]
    if entity_type == "label":
        return [
            {"id": "cat-releases", "name": "Releases", "category": "releases", "count": result.get("release_count", 0)},
            {"id": "cat-artists", "name": "Artists", "category": "artists", "count": result.get("artist_count", 0)},
            {"id": "cat-genres", "name": "Genres", "category": "genres", "count": result.get("genre_count", 0)},
        ]
    if entity_type == "style":
        return [
            {"id": "cat-releases", "name": "Releases", "category": "releases", "count": result.get("release_count", 0)},
            {"id": "cat-artists", "name": "Artists", "category": "artists", "count": result.get("artist_count", 0)},
            {"id": "cat-labels", "name": "Labels", "category": "labels", "count": result.get("label_count", 0)},
            {"id": "cat-genres", "name": "Genres", "category": "genres", "count": result.get("genre_count", 0)},
        ]
    return []


@router.get("/api/autocomplete")
@limiter.limit("30/minute")
async def autocomplete(
    request: Request,  # noqa: ARG001
    q: str = Query(..., min_length=3),
    type: str = Query("artist"),
    limit: int = Query(10, ge=1, le=50),
) -> JSONResponse:
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    entity_type = type.lower()
    if entity_type not in AUTOCOMPLETE_DISPATCH:
        return JSONResponse(content={"error": f"Invalid type: {type}. Must be artist, genre, label, or style"}, status_code=400)
    global _autocomplete_lock
    if _autocomplete_lock is None:
        _autocomplete_lock = asyncio.Lock()
    cache_key = _get_cache_key(q, entity_type, limit)
    async with _autocomplete_lock:
        if cache_key in _autocomplete_cache:
            _autocomplete_cache.move_to_end(cache_key)
            return JSONResponse(content={"results": _autocomplete_cache[cache_key]})
    query_func = AUTOCOMPLETE_DISPATCH[entity_type]
    results = await query_func(_neo4j_driver, q, limit)
    async with _autocomplete_lock:
        if len(_autocomplete_cache) >= _AUTOCOMPLETE_CACHE_MAX:
            evict_count = _AUTOCOMPLETE_CACHE_MAX // 4
            for _ in range(evict_count):
                _autocomplete_cache.popitem(last=False)
        _autocomplete_cache[cache_key] = results
    return JSONResponse(content={"results": results})


def _ambiguous_label_response(exc: AmbiguousLabelNameError) -> JSONResponse:
    """409 listing the labels that share a name, so the caller can retry with ``id=<label id>``."""
    return JSONResponse(
        content={
            "error": f"Label name '{exc.name}' is ambiguous: {len(exc.candidates)} labels share it. Retry with id=<label id>.",
            "candidates": exc.candidates,
        },
        status_code=409,
    )


def _explore_cache_key(entity_type: str, name: str, label_id: str | None) -> str:
    """Id and name lookups use separate namespaces, so a name equal to an id can never read an id entry."""
    if label_id:
        return valkey_key(f"explore:label:id:{label_id}")
    return valkey_key(f"explore:{entity_type}:name:{name}")


@router.get("/api/explore")
@limiter.limit(limit_for("explore"), key_func=caller_key_func)
async def explore(
    request: Request,  # noqa: ARG001 — required by slowapi rate limiter
    name: str = Query(...),
    type: str = Query("artist"),
    id: str | None = Query(None, description="Label id; identifies one label when several share a name (type=label)"),
) -> JSONResponse:
    """One artist, genre, label or style by name (a label also by ``id``), with its category counts.

    A record Discogs removed is not found by name. A label looked up by ``id`` is answered even when removed, with
    ``removed_from_discogs: true`` and its ``removed_in_dump``. The counts are discogs-graph-enricher's stored totals
    where it wrote them, and those can still count removed records until the enricher leaves them out
    (docs/removed-records.md); the lists behind them never include removed records.
    """
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    entity_type = type.lower()
    if entity_type not in EXPLORE_DISPATCH:
        return JSONResponse(content={"error": f"Invalid type: {type}. Must be artist, genre, label, or style"}, status_code=400)
    label_id = id if entity_type == "label" else None

    # Cache artist and label explore results in Valkey (expensive COUNT traversals)
    if _valkey and entity_type in ("artist", "label"):
        cache_key = _explore_cache_key(entity_type, name, label_id)
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_EXPLORE)
            if cached:
                return JSONResponse(content=json.loads(cached))
        except Exception:
            logger.debug("⚠️ Explore cache get failed", key=cache_key)

    query_func = EXPLORE_DISPATCH[entity_type]
    try:
        result = await (query_func(_neo4j_driver, name, label_id=label_id) if label_id else query_func(_neo4j_driver, name))
    except AmbiguousLabelNameError as exc:
        return _ambiguous_label_response(exc)
    if not result:
        return JSONResponse(content={"error": f"{type.capitalize()} '{name}' not found"}, status_code=404)
    categories = _build_categories(entity_type, result)
    response = {"center": {"id": str(result["id"]), "name": result["name"], "type": entity_type}, "categories": categories}

    if _valkey and entity_type in ("artist", "label"):
        cache_key = _explore_cache_key(entity_type, name, label_id)
        try:
            await store_within_budget(
                _valkey,
                cache=CACHE_EXPLORE,
                key=cache_key,
                value=json.dumps(response),
                ttl=_EXPLORE_CACHE_TTL,
                cost=result.get("release_count"),
                min_cost=_MIN_CACHE_RELEASES,
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_EXPLORE, exc)

    return JSONResponse(content=response)


# The Valkey instance is noeviction and shared with auth state, and every part of an expand key is chosen
# by an unauthenticated caller, so the cache writes only pages that are expensive to recompute and
# bounded in number: hub-sized parents (total >= this), the default page size, and the first
# _EXPAND_CACHE_MAX_PAGES pages; a before_year page only at offset 0 (131 years x 20 pages would not be bounded
# enough). Every other request is answered exactly the same, just uncached.
_EXPAND_CACHE_MIN_TOTAL = 1000
_EXPAND_CACHE_PAGE_SIZE = 50
_EXPAND_CACHE_MAX_PAGES = 20


# A global budget on top of the per-page rules: an index of live expand keys (a sorted set scored by expiry)
# caps how many exist at once, and a page over the per-value cap is not stored; both come from api/cache_budget.py's BUDGETS.
_EXPAND_CACHE_MAX_KEYS = budget_for(CACHE_EXPAND).max_keys
_EXPAND_CACHE_MAX_VALUE_BYTES = budget_for(CACHE_EXPAND).max_value_bytes
_EXPAND_INDEX_KEY = valkey_key("expand:index")


async def _store_expand_page(cache_key: str, body: dict[str, Any]) -> None:
    """Write one page unless the live-key budget is spent. Expired index entries are dropped first."""
    now = time.time()
    await _valkey.zremrangebyscore(_EXPAND_INDEX_KEY, "-inf", now)
    if await _valkey.zcard(_EXPAND_INDEX_KEY) >= _EXPAND_CACHE_MAX_KEYS:
        record_cache_write_failure(CACHE_EXPAND, RuntimeError("expand cache budget spent"))
        return
    encoded = json.dumps(body)
    if len(encoded.encode("utf-8")) > _EXPAND_CACHE_MAX_VALUE_BYTES:
        return  # a page past the per-value cap is answered, not stored
    await _valkey.zadd(_EXPAND_INDEX_KEY, {cache_key: now + _EXPLORE_CACHE_TTL})
    await _valkey.expire(_EXPAND_INDEX_KEY, _EXPLORE_CACHE_TTL)
    await _valkey.setex(cache_key, _EXPLORE_CACHE_TTL, encoded)


def _expand_page_is_cacheable(limit: int, offset: int, before_year: int | None) -> bool:
    if limit != _EXPAND_CACHE_PAGE_SIZE or offset % _EXPAND_CACHE_PAGE_SIZE or offset >= _EXPAND_CACHE_PAGE_SIZE * _EXPAND_CACHE_MAX_PAGES:
        return False
    return before_year is None or offset == 0


def _expand_cache_key(entity_type: str, node_id: str, category: str, limit: int, offset: int, before_year: int | None, *, by_id: bool = False) -> str:
    """One page and its total, keyed on everything that changes either. Hashed so a name cannot collide on ``:``.

    ``by_id`` separates a label id from a name, so a label named like another label's id never reads its page.
    """
    parts: list[Any] = [entity_type, node_id, category, limit, offset, before_year]
    if by_id:
        parts.append("id")
    digest = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return valkey_key(f"expand:{digest}")


@router.get("/api/expand")
@limiter.limit(limit_for("expand"), key_func=caller_key_func)
async def expand(
    request: Request,  # noqa: ARG001 — required by slowapi rate limiter
    node_id: str = Query(...),
    type: str = Query(...),
    category: str = Query(...),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    before_year: int | None = Query(default=None, ge=1900, le=2030),
    id: str | None = Query(None, description="Label id; identifies one label when several share a name (type=label)"),
) -> JSONResponse:
    """One page of a node's children in a category, with ``total``, ``offset``, ``limit`` and ``has_more``.

    ``children`` never include a record Discogs removed. ``has_more`` is true exactly when another child follows this
    page: the page is read one row long, so it never promises an empty next page. ``total`` can be higher than the
    number of children there are, because some totals are discogs-graph-enricher's stored counts, which may still
    count removed records until the enricher leaves them out; page with ``has_more``, not with ``total``
    (docs/removed-records.md).
    """
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    entity_type = type.lower()
    label_id = id if entity_type == "label" else None
    category_lower = category.lower()
    if entity_type not in EXPAND_DISPATCH:
        return JSONResponse(content={"error": f"Invalid type: {type}"}, status_code=400)
    type_categories = EXPAND_DISPATCH[entity_type]
    if category_lower not in type_categories:
        valid = ", ".join(type_categories.keys())
        return JSONResponse(content={"error": f"Invalid category '{category}' for type '{type}'. Valid: {valid}"}, status_code=400)
    cache_key = _expand_cache_key(entity_type, label_id or node_id, category_lower, limit, offset, before_year, by_id=bool(label_id))
    cacheable = _expand_page_is_cacheable(limit, offset, before_year)
    if _valkey and cacheable:
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_EXPAND)
            if cached:
                return JSONResponse(content=json.loads(cached))
        except Exception:
            logger.debug("⚠️ Expand cache get failed", key=cache_key)

    query_func = type_categories[category_lower]
    count_func = COUNT_DISPATCH[entity_type][category_lower]
    id_kwargs: dict[str, Any] = {}
    if entity_type == "label":
        # Resolve a bare name once, here, so the page and its total are for the same label and a shared name is a 409.
        try:
            id_kwargs["label_id"] = label_id if label_id else await resolve_label_id(_neo4j_driver, node_id)
        except AmbiguousLabelNameError as exc:
            return _ambiguous_label_response(exc)
    # One row past the page decides has_more, never the total: a stored total can still count records Discogs removed
    # (docs/removed-records.md), and a page must not promise a next page that is empty.
    rows, total = await asyncio.gather(
        query_func(_neo4j_driver, node_id, limit + 1, offset, before_year=before_year, **id_kwargs),
        count_func(_neo4j_driver, node_id, before_year=before_year, **id_kwargs),
    )
    results = rows[:limit]
    body = {"children": results, "total": total, "offset": offset, "limit": limit, "has_more": len(rows) > limit}
    # Only pages worth caching are written (see _expand_page_is_cacheable); an empty page never is.
    if _valkey and cacheable and results and total >= _EXPAND_CACHE_MIN_TOTAL:
        try:
            await _store_expand_page(cache_key, body)
        except Exception as exc:
            record_cache_write_failure(CACHE_EXPAND, exc)
    return JSONResponse(content=body)


@router.get("/api/explore/year-range")
async def year_range() -> JSONResponse:
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    result = await get_year_range(_neo4j_driver)
    if result is None:
        return JSONResponse(content={"min_year": None, "max_year": None})
    # Clamp to valid bounds so the frontend slider stays within the
    # before_year validation range (ge=1900, le=2030).
    min_year = max(1900, min(2030, result.get("min_year", 1900)))
    max_year = max(1900, min(2030, result.get("max_year", 2030)))
    return JSONResponse(content={"min_year": min_year, "max_year": max_year})


@router.get("/api/explore/genre-emergence")
async def genre_emergence(
    before_year: int = Query(..., ge=1900, le=2030),
) -> JSONResponse:
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    result = await get_genre_emergence(_neo4j_driver, before_year)
    return JSONResponse(content=result)


async def _anonymous_marks() -> dict[str, Mark] | None:
    return None


# Shared-personnel edges returned per drawn master, at most: the renderer draws only
# neighbours within one credit and lists the rest in its panel, so the strongest few suffice.
_STRATA_EDGES_PER_MASTER = 4


# A strata catalog is the whole ladder of a root of up to MAX_ROOT_RELEASES (134,051) releases, megabytes
# rather than the ~10 KB of the other caches, so BUDGETS gives it 30 keys of at most 1 MB, and a larger catalog is answered uncached.


def _strata_cache_key(artist_id: str) -> str:
    return valkey_key(f"explore:strata:{artist_id}")


async def _cached_strata_catalog(artist_id: str) -> Catalog | None:
    """The root's catalog from Valkey, or ``None`` on a miss, an unreadable entry, or no Valkey."""
    if not _valkey:
        return None
    cache_key = _strata_cache_key(artist_id)
    try:
        cached = await cache_get(_valkey, cache_key, cache=CACHE_STRATA)
    except Exception:
        logger.debug("⚠️ Strata cache get failed", key=cache_key)
        return None
    if not cached:
        return None
    return await asyncio.to_thread(decode_catalog, cached)


async def _store_strata_catalog(catalog: Catalog, releases: int) -> None:
    if not _valkey:
        return
    try:
        await store_within_budget(
            _valkey,
            cache=CACHE_STRATA,
            key=_strata_cache_key(catalog.root_id),
            value=encode_catalog(catalog),
            ttl=_EXPLORE_CACHE_TTL,
            cost=releases,
            min_cost=_MIN_CACHE_RELEASES,
        )
    except Exception as exc:
        record_cache_write_failure(CACHE_STRATA, exc)


def _shared_personnel_cache_key(master_ids: list[str], limit: int) -> str:
    # The edges depend on the drawn masters, in order, and the limit, and on nothing about the
    # caller, so the key is a digest of exactly those two values.
    digest = hashlib.sha256(json.dumps({"masters": master_ids, "limit": limit}, separators=(",", ":")).encode()).hexdigest()
    return valkey_key(f"explore:strata:personnel:{digest}")


async def _shared_personnel(master_ids: list[str], limit: int) -> list[dict[str, Any]]:
    """Shared-personnel edges for the drawn masters, from Valkey when this exact draw was read before.

    The graph read is the same statement whatever the caller, so its result is cached under the
    explore key family and TTL. A missing, unreadable or corrupt entry falls through to the graph.
    """
    if len(master_ids) < 2:
        return []
    cache_key = _shared_personnel_cache_key(master_ids, limit)
    if _valkey:
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_STRATA_PERSONNEL)
            if cached:
                return json.loads(cached)  # type: ignore[no-any-return]
        except Exception:
            logger.debug("⚠️ Strata personnel cache read failed", key=cache_key)
    edges = await get_shared_personnel(_neo4j_driver, master_ids, limit=limit)
    if _valkey:
        try:
            await store_within_budget(
                _valkey,
                cache=CACHE_STRATA_PERSONNEL,
                key=cache_key,
                value=json.dumps(edges, separators=(",", ":")),
                ttl=_EXPLORE_CACHE_TTL,
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_STRATA_PERSONNEL, exc)
    return edges


@router.get("/api/explore/strata")
@limiter.limit("60/minute")
async def strata(
    request: Request,  # noqa: ARG001 — required by slowapi rate limiter
    current_user: Annotated[dict[str, Any] | None, Depends(get_optional_user)],
    artist_id: str = Query(..., min_length=1, max_length=64),
    budget: str = Query(f"{DEFAULT_BUDGET.credits}/{DEFAULT_BUDGET.masters}/{DEFAULT_BUDGET.releases}", max_length=16),
    focus: str | None = Query(None, min_length=1, max_length=256),
    page: int = Query(0, ge=0, le=1_000_000),
) -> JSONResponse:
    """One artist's discography as credit, master, and release planes inside a node budget.

    The rule lives in :mod:`api.strata`. A signed-in caller also gets their collector state
    from the ``COLLECTED`` and ``WANTS`` edges the Discogs sync writes; an anonymous caller
    gets none.

    ``focus`` is an aggregate id from an earlier response, or a pressing: ``r:<release_id>``
    or ``mb:<mbid>`` returns the page of its master (or no-master lane) that holds it, with
    the pressing drawn; ``page`` is then ignored, and a pressing this artist does not hold is
    a 404. A signed-in caller's owned release nodes also carry their copy ids.

    The catalog side depends on the root alone, so it is cached in Valkey under the explore
    key family and TTL and shared by every caller. The caller's marks, and the owned copy ids
    that ride on them, are read on every request and never cached. A root with more than ``MAX_ROOT_RELEASES`` releases is
    refused with a 422 before its ladder is read.
    """
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    try:
        plane_budget = Budget.parse(budget)
    except BudgetError as exc:
        return JSONResponse(content={"error": str(exc)}, status_code=400)
    user_id = (current_user or {}).get("sub") or None

    def read_marks() -> Coroutine[Any, Any, dict[str, Mark] | None]:
        return get_strata_marks(_neo4j_driver, user_id, artist_id, _pg_pool) if user_id else _anonymous_marks()

    try:
        catalog = await _cached_strata_catalog(artist_id)
        if catalog is not None:
            marks = await read_marks()
        else:
            root = await get_strata_root(_neo4j_driver, artist_id)
            if root is None:
                return JSONResponse(content={"error": f"Artist '{artist_id}' not found"}, status_code=404)
            if root["releases"] > MAX_ROOT_RELEASES:
                logger.info("🚫 Strata root refused as too large", artist_id=artist_id, releases=root["releases"])
                return JSONResponse(
                    content={
                        "error": f"Artist '{artist_id}' has {root['releases']} releases; strata draws at most {MAX_ROOT_RELEASES}",
                        "releases": root["releases"],
                        "max_releases": MAX_ROOT_RELEASES,
                    },
                    status_code=422,
                )

            # The catalog side depends on the root alone; the caller's marks start from their
            # own edges. Neither waits on the other.
            catalog, marks = await asyncio.gather(get_strata_catalog(_neo4j_driver, _pg_pool, artist_id, root["name"], root), read_marks())
            await _store_strata_catalog(catalog, root["releases"])
        try:
            # Folding a root near the ceiling is CPU work measured in hundreds of milliseconds,
            # so it runs off the event loop.
            payload = await asyncio.to_thread(build_strata, catalog, plane_budget, focus=focus, page=page, marks=marks)
        except FocusNotFoundError as exc:
            return JSONResponse(content={"error": str(exc)}, status_code=404)
        release_ids, master_ids, artist_ids = label_targets(payload)
        (release_titles, master_titles, artist_names), edges = await asyncio.gather(
            get_strata_labels(_neo4j_driver, release_ids, master_ids, artist_ids),
            _shared_personnel(master_ids, limit=_STRATA_EDGES_PER_MASTER * len(master_ids)),
        )
    except (Neo4jClientError, QueryCanceled) as exc:
        if isinstance(exc, QueryCanceled) or "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Strata query timed out", artist_id=artist_id)
            return JSONResponse(content={"error": "Strata query timed out — try again later"}, status_code=504)
        raise

    apply_labels(payload, release_titles=release_titles, master_titles=master_titles, artist_names=artist_names, edges=edges)
    return JSONResponse(content=payload)


@router.get("/api/collaborators/{artist_id:path}")
@limiter.limit("30/minute")
async def get_collaborators(
    request: Request,  # noqa: ARG001
    artist_id: str,
    limit: int = Query(20, ge=1, le=100),
) -> JSONResponse:
    if is_refused_identifier(artist_id):
        return unknown_route()
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)

    try:
        identity = await collaborator_queries.get_artist_identity(_neo4j_driver, artist_id)
        if not identity:
            return JSONResponse(content={"error": f"Artist '{artist_id}' not found"}, status_code=404)

        collaborators, total = await asyncio.gather(
            collaborator_queries.get_collaborators(_neo4j_driver, artist_id, limit=limit),
            collaborator_queries.count_collaborators(_neo4j_driver, artist_id),
        )
    except Neo4jClientError as exc:
        if "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Collaborators query timed out", artist_id=artist_id)
            return JSONResponse(
                content={"error": "Collaborators query timed out — try again later"},
                status_code=504,
            )
        raise

    return JSONResponse(
        content={
            "artist_id": identity["artist_id"],
            "artist_name": identity["artist_name"],
            "collaborators": collaborators,
            "total": total,
            **mark_fields(identity),
        }
    )


@router.get("/api/genre-tree")
@limiter.limit("30/minute")
async def genre_tree(
    request: Request,  # noqa: ARG001
) -> JSONResponse:
    """Return the full genre/style hierarchy derived from release co-occurrence.

    Served from the tree the background refresh stores (``api/genre_tree_store.py``); no request runs a
    scan. A cold start with nothing stored yet answers 503 with ``Retry-After``.
    """
    try:
        genres = await genre_tree_store.get_genre_tree()
    except genre_tree_store.GenreTreeNotReadyError:
        return JSONResponse(
            content={"error": "The genre tree is being built — try again shortly"},
            status_code=503,
            headers={"Retry-After": "30"},
        )
    return JSONResponse(content={"genres": genres})


async def _resolve_release_media(release_id: str, formats: list[Any] | None) -> dict[str, Any]:
    """Resolve the ADR 0007 canonical ``media`` block for a release node response.

    Prefers ``releases.media`` in PostgreSQL (computed at load time by the
    Discogs SQL loader); when the row is missing or the column is NULL —
    or PostgreSQL is not configured — derives a best-effort block from the
    release's raw, deprecated ``formats`` name list so the ``media`` key is
    never omitted for a release.
    """
    media = await get_release_media(_pg_pool, release_id) if _pg_pool is not None else None
    if media is not None:
        return media
    return legacy_format_names_to_media(formats or [])


# What a release detail response carries when PostgreSQL is not configured: the three keys
# are additive and always present, so a consumer renders "no markings recorded" rather than
# branching on whether the field exists.
_NO_CATALOG_BLOCKS: dict[str, Any] = {"identifiers": [], "companies": [], "country": None}


async def _resolve_release_blocks(release_id: str) -> dict[str, Any]:
    """Resolve the ADR 0011 ``identifiers``, ``companies``, and ``country`` for a release.

    Read from ``releases.data`` in PostgreSQL exactly as :func:`_resolve_release_media`
    reads the media block, and deliberately *not* from the Neo4j ``CREDITED_TO`` edges the
    graph enricher writes: the edges are a projection of this same block, so reading the
    block is one indexed row rather than a traversal, and the two cannot disagree.
    """
    if _pg_pool is None:
        return dict(_NO_CATALOG_BLOCKS)
    return await get_release_catalog_blocks(_pg_pool, release_id)


@router.get("/api/node/{node_id:path}")
async def get_node_details(
    node_id: str,
    type: str = Query("artist"),
) -> JSONResponse:
    """Return one node's details. ``node_id`` may contain ``/`` (see :mod:`api.path_identifiers`)."""
    if is_refused_identifier(node_id):
        return unknown_route()
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    entity_type = type.lower()
    if entity_type not in DETAILS_DISPATCH:
        return JSONResponse(content={"error": f"Invalid type: {type}"}, status_code=400)
    query_func = DETAILS_DISPATCH[entity_type]
    result = await query_func(_neo4j_driver, node_id)
    if not result:
        return JSONResponse(content={"error": f"{type.capitalize()} '{node_id}' not found"}, status_code=404)
    if entity_type == "release":
        media, blocks = await asyncio.gather(
            _resolve_release_media(node_id, result.get("formats")),
            _resolve_release_blocks(node_id),
        )
        result["media"] = media
        result.update(blocks)
    return JSONResponse(content=result)


def _trends_cache_key(entity_type: str, name: str, label_id: str | None) -> str:
    """Id and name lookups use separate namespaces, so a name equal to an id can never read an id entry."""
    if label_id:
        return valkey_key(f"trends:label:id:{label_id}")
    return valkey_key(f"trends:{entity_type}:name:{name}")


@router.get("/api/trends")
@limiter.limit(limit_for("trends"), key_func=caller_key_func)
async def get_trends(
    request: Request,  # noqa: ARG001 — required by slowapi rate limiter
    name: str = Query(...),
    type: str = Query("artist"),
    id: str | None = Query(None, description="Label id; identifies one label when several share a name (type=label)"),
) -> JSONResponse:
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    entity_type = type.lower()
    label_id = id if entity_type == "label" else None
    if entity_type not in TRENDS_DISPATCH:
        return JSONResponse(content={"error": f"Invalid type: {type}. Must be artist, genre, label, or style"}, status_code=400)

    # Cache genre, style, and label trends in Valkey (data changes only on import)
    if _valkey and entity_type in ("genre", "style", "label"):
        cache_key = _trends_cache_key(entity_type, name, label_id)
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_TRENDS)
            if cached:
                payload = json.loads(cached)
                if label_id:
                    payload["name"] = name  # an id entry is shared by every caller: never serve another caller's name
                return JSONResponse(content=payload)
        except Exception:
            logger.debug("⚠️ Trends cache get failed", key=cache_key)

    query_func = TRENDS_DISPATCH[entity_type]
    try:
        results = await (query_func(_neo4j_driver, name, label_id=label_id) if label_id else query_func(_neo4j_driver, name))
    except AmbiguousLabelNameError as exc:
        return _ambiguous_label_response(exc)
    except TrendsBusyError:
        return JSONResponse(
            content={"error": "Trends for this entity are being computed — retry shortly"},
            status_code=503,
            headers={"Retry-After": str(_TRENDS_BUSY_RETRY_AFTER_SECONDS)},
        )
    response = {"name": name, "type": entity_type, "data": results}

    # An empty result is not stored: a name that does not exist would otherwise spend budget.
    if _valkey and entity_type in ("genre", "style", "label") and results:
        cache_key = _trends_cache_key(entity_type, name, label_id)
        try:
            await store_within_budget(
                _valkey,
                cache=CACHE_TRENDS,
                key=cache_key,
                value=json.dumps({**response, "name": ""} if label_id else response),  # id entries carry no caller-supplied name
                ttl=_TRENDS_CACHE_TTL,
                cost=sum(row.get("count", 0) for row in results),  # the releases the yearly counts add up to
                min_cost=_MIN_CACHE_RELEASES,
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_TRENDS, exc)

    return JSONResponse(content=response)


_TRENDS_BUSY_RETRY_AFTER_SECONDS = 10

_VALID_PATH_TYPES = frozenset(EXPLORE_DISPATCH.keys())
# _MAX_PATH_DEPTH / _DEFAULT_PATH_DEPTH are re-exported (aliased on import,
# above) from neo4j_queries — the single source of truth for shortestPath
# depth bounds, also used by the NLQ find_path tool handler.
# node_label_to_type is likewise re-exported from neo4j_queries — the single
# source of truth for normalizing raw Neo4j labels, also used by the NLQ
# find_path tool handler (api/nlq/tools.py) so the two mirror sites cannot
# diverge again.


def _removed_endpoint_response(kind: str, picked: str, removed_in_dump: str | None) -> JSONResponse:
    """The not-found answer for a path endpoint that Discogs removed, with the mark that says so."""
    return JSONResponse(
        content={
            "error": f"{kind.capitalize()} '{picked}' was removed from Discogs",
            "removed_from_discogs": True,
            "removed_in_dump": removed_in_dump,
        },
        status_code=404,
    )


def _label_id_kwargs(entity_type: str, label_id: str | None) -> dict[str, str]:
    """``label_id=`` for an explore call on one label by id; nothing for other types or a bare name."""
    return {"label_id": label_id} if entity_type == "label" and label_id else {}


@router.get("/api/path")
@limiter.limit(limit_for("path"), key_func=caller_key_func)
async def find_path(
    request: Request,  # noqa: ARG001 — required by slowapi rate limiter
    from_name: str = Query(...),
    from_type: str = Query("artist"),
    to_name: str = Query(...),
    to_type: str = Query("artist"),
    max_depth: int = Query(_DEFAULT_PATH_DEPTH, ge=1, le=_MAX_PATH_DEPTH),
    from_id: str | None = Query(None, description="Label id for from_name when from_type=label; identifies one label when several share a name"),
    to_id: str | None = Query(None, description="Label id for to_name when to_type=label; identifies one label when several share a name"),
) -> JSONResponse:
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)

    depth_cap = request_budgets.path_max_depth(_MAX_PATH_DEPTH)
    if max_depth > depth_cap:
        return JSONResponse(content={"error": f"max_depth must be at most {depth_cap}"}, status_code=422)

    from_type_lower = from_type.lower()
    to_type_lower = to_type.lower()

    if from_type_lower not in _VALID_PATH_TYPES:
        return JSONResponse(
            content={"error": f"Invalid from_type: {from_type}. Must be one of: {', '.join(sorted(_VALID_PATH_TYPES))}"},
            status_code=400,
        )
    if to_type_lower not in _VALID_PATH_TYPES:
        return JSONResponse(
            content={"error": f"Invalid to_type: {to_type}. Must be one of: {', '.join(sorted(_VALID_PATH_TYPES))}"},
            status_code=400,
        )

    from_explore = EXPLORE_DISPATCH[from_type_lower]
    to_explore = EXPLORE_DISPATCH[to_type_lower]

    try:
        from_node, to_node = await asyncio.gather(
            from_explore(_neo4j_driver, from_name, **_label_id_kwargs(from_type_lower, from_id)),
            to_explore(_neo4j_driver, to_name, **_label_id_kwargs(to_type_lower, to_id)),
        )
    except AmbiguousLabelNameError as exc:
        return _ambiguous_label_response(exc)

    if not from_node:
        return JSONResponse(
            content={"error": f"{from_type.capitalize()} '{from_name}' not found"},
            status_code=404,
        )
    if not to_node:
        return JSONResponse(
            content={"error": f"{to_type.capitalize()} '{to_name}' not found"},
            status_code=404,
        )
    # An endpoint picked by id may be a record Discogs removed. "No path" would read as a fact about the music, so it is
    # answered like a missing endpoint, with the additive mark saying why (docs/removed-records.md).
    for node, kind, picked in ((from_node, from_type, from_name), (to_node, to_type, to_name)):
        if node.get("removed_from_discogs"):
            return _removed_endpoint_response(kind, picked, node.get("removed_in_dump"))

    try:
        raw = await find_shortest_path(
            _neo4j_driver,
            str(from_node["id"]),
            str(to_node["id"]),
            max_depth=max_depth,
            from_type=from_type_lower,
            to_type=to_type_lower,
        )
    except PathEndpointRemovedError as exc:
        picked, kind = (from_name, from_type) if exc.endpoint_id == str(from_node["id"]) else (to_name, to_type)
        return _removed_endpoint_response(kind, picked, None)
    except PathTooBroadError as exc:
        logger.info("🛑 Path search refused: both endpoints are hubs", from_degree=exc.from_degree, to_degree=exc.to_degree)
        return JSONResponse(
            content={
                "error": "path search too broad",
                "detail": "Both ends are very widely connected; pick a more specific artist, label or style for one end",
            },
            status_code=422,
        )
    except Neo4jClientError as exc:
        if "TransactionTimedOut" in str(exc):
            logger.warning("⏱️ Path query timed out", from_name=from_name, to_name=to_name, max_depth=max_depth)
            return JSONResponse(
                content={"error": "path search too broad", "detail": "The search ran out of time — try a smaller max_depth or closer nodes"},
                status_code=504,
            )
        raise

    if raw is None:
        return JSONResponse(content=PathResponse(found=False, length=None, path=[]).model_dump())

    raw_nodes: list[dict[str, Any]] = raw["nodes"]
    raw_rels: list[str] = raw["rels"]

    path_nodes = [
        PathNode(
            id=str(n["id"]),
            name=str(n["name"]),
            type=node_label_to_type(n["labels"]),
            rel=raw_rels[i - 1] if i > 0 else None,
        )
        for i, n in enumerate(raw_nodes)
    ]

    return JSONResponse(
        content=PathResponse(
            found=True,
            length=len(raw_rels),
            path=path_nodes,
        ).model_dump()
    )


@router.get("/api/graph/stats")
async def graph_stats() -> JSONResponse:
    """Return aggregate node counts for each entity type in the knowledge graph."""
    if not _neo4j_driver:
        return JSONResponse(content={"error": "Service not ready"}, status_code=503)
    counts = await get_graph_stats(_neo4j_driver)
    return JSONResponse(content={"total_entities": sum(counts.values()), "counts": counts})
