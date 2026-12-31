"""GrooveMap catalog API — identity, catalog, graph, and recommendation services."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import metadata
from pathlib import Path
from typing import Annotated, Any, cast

import structlog
import uvicorn
import valkey.asyncio as aiovalkey
from common import (
    AsyncPostgreSQLPool,
    AsyncResilientNeo4jDriver,
    HealthServer,
    instrument_fastapi_app,
    instrument_httpx,
    neo4j_security_kwargs,
    parse_postgres_host_port,
    setup_logging,
    setup_telemetry,
    shutdown_telemetry,
    start_event_loop_monitor,
)
from common.health_server import HealthHandler
from common.query_debug import execute_sql
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row
from pydantic import BaseModel, Field
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

import api.activity as _activity
import api.app_tokens as _app_tokens
import api.dependencies as _dependencies
import api.explore_discovery as _explore_discovery
import api.genre_tree_store as _genre_tree_store
import api.identity as _identity
import api.routers.activity as _activity_router
import api.routers.admin as _admin_router
import api.routers.app_tokens as _app_tokens_router
import api.routers.auth as _auth_router
import api.routers.collection as _collection_router
import api.routers.credits as _credits_router
import api.routers.explore as _explore_router
import api.routers.extraction_analysis as _extraction_analysis_router
import api.routers.fit as _fit_router
import api.routers.insights as _insights_router
import api.routers.insights_compute as _insights_compute_router
import api.routers.label_dna as _label_dna_router
import api.routers.lookup as _lookup_router
import api.routers.missing as _missing_router
import api.routers.musicbrainz as _musicbrainz_router
import api.routers.network as _network_router
import api.routers.nlq as _nlq_router
import api.routers.observations as _observations_router
import api.routers.rarity as _rarity_router
import api.routers.recommend as _recommend_router
import api.routers.search as _search_router
import api.routers.snapshot as _snapshot_router
import api.routers.sync as _sync_router
import api.routers.taste as _taste_router
import api.routers.user as _user_router
import api.syncer as _syncer
from api import __version__
from api.admin_auth import longest_token_lifetime_seconds
from api.auth import CREDENTIAL_CLAIM, b64url_encode, credential_timestamp, decrypt_oauth_token, encrypt_oauth_token, get_oauth_encryption_key
from api.config import ApiConfig
from api.credential_encryption import check_credential_encryption
from api.dependency_errors import install_dependency_unavailable_handler
from api.dependency_health import STARTING, DependencyHealth, build_dependency_health, http_status_for, overall_status
from api.genre_tree_store import run_refresh_loop as run_genre_tree_loop
from api.import_cache import run_import_cache_watch
from api.ledger_refresh import run_refresh_loop
from api.limiter import default_rate_limit, limiter
from api.neo4j_gate import Neo4jGate, install_neo4j_gate
from api.neo4j_timeouts import install_neo4j_timeout_handler
from api.notifications import ResendNotificationChannel
from api.queries.rarity_queries import run_rarity_membership_refresh
from api.queries.search_queries import ALL_TYPES, background_searches, execute_search, search_pool_floor
from api.reattach_trigger import run_trigger_loop
from api.request_size import RequestSizeLimitMiddleware
from api.services.discogs import (
    DISCOGS_AUTHORIZE_URL,
    VALKEY_OAUTH_STATE_TTL,
    VALKEY_STATE_PREFIX,
    DiscogsOAuthError,
    exchange_oauth_verifier,
    fetch_discogs_identity,
    request_oauth_token,
)
from api.syncer import reconcile_stale_sync_history
from api.telemetry import instrument_valkey
from api.validation_errors import install_validation_error_handler
from api.valkey_errors import valkey_write_guard
from api.valkey_keys import configure_revocable_lifetime, prepare_legacy_keys, valkey_key
from api.valkey_routing import route_valkey


logger = structlog.get_logger(__name__)

SOURCE_REPOSITORY = "https://github.com/groovemap-music/catalog-api"


def source_url(revision: str | None) -> str:
    """Return the corresponding source tree for a full Git revision."""
    if revision is not None and re.fullmatch(r"[0-9a-f]{40}", revision):
        return f"{SOURCE_REPOSITORY}/tree/{revision}"
    return SOURCE_REPOSITORY


SOURCE_URL = source_url(os.environ.get("GROOVEMAP_SOURCE_REVISION"))

# The installed distribution's Summary is pyproject's [project].description, so the
# published API description has one source of truth and never drifts from the package.
API_DESCRIPTION = metadata("groovemap-catalog-api")["Summary"]

STARTUP_BANNER = r"""
         _        _                         _
 __ __ _| |_ __ _| |___  __ _ ___ __ _ _ __(_)
/ _/ _` |  _/ _` | / _ \/ _` |___/ _` | '_ \ |
\__\__,_|\__\__,_|_\___/\__, |   \__,_| .__/_|
                        |___/         |_|
                    GrooveMap catalog-api
""".strip("\n")

# Module-level state
_pool: AsyncPostgreSQLPool | None = None
_config: ApiConfig | None = None
_valkey: aiovalkey.Valkey | None = None
_neo4j: AsyncResilientNeo4jDriver | None = None
# Per-dependency health (api/dependency_health.py), built once the clients exist, and the event loop its probes
# run on: the dedicated health server calls get_health_data() from its own thread.
_dependency_health: DependencyHealth | None = None
_loop: asyncio.AbstractEventLoop | None = None
_running_syncs: dict[str, asyncio.Task[Any]] = {}
_security = HTTPBearer()


class OAuthVerifyRequest(BaseModel):
    """Request body for completing Discogs OAuth verification."""

    state: str = Field(max_length=512)  # The state token (maps to valkey key for request token)
    oauth_verifier: str = Field(max_length=256)  # Verification code from Discogs


API_PORT = 8004
API_HEALTH_PORT = 8005


def _health_payload(checker: DependencyHealth | None, readings: dict[str, Any]) -> dict[str, Any]:
    if _pool is None:
        health_status = STARTING
    elif checker is None:
        health_status = "healthy"
    else:
        health_status = overall_status(readings)
    payload: dict[str, Any] = {
        "status": health_status,
        "service": "api",
        "timestamp": datetime.now(UTC).isoformat(),
    }
    if readings:
        payload["dependencies"] = {name: reading.as_dict() for name, reading in sorted(readings.items())}
    return payload


def get_health_data() -> dict[str, Any]:
    """Return health status for the API service, with a reading per dependency.

    Called by the dedicated health server from its own thread, so the probes are handed to the service's
    event loop (api/dependency_health.py bounds and caches them). See that module for how the readings
    become ``healthy``, ``degraded`` or ``unhealthy``.
    """
    checker = _dependency_health
    if checker is None or _pool is None:
        return _health_payload(None, {})
    readings = checker.refresh_from_thread(_loop) if _loop is not None else checker.readings()
    return _health_payload(checker, readings)


async def get_health_data_async() -> dict[str, Any]:
    """:func:`get_health_data` for callers already on the event loop (the application's ``/health``)."""
    checker = _dependency_health
    if checker is None or _pool is None:
        return _health_payload(None, {})
    return _health_payload(checker, await checker.refresh())


class _ApiHealthHandler(HealthHandler):
    """The shared health handler, except that ``degraded`` answers 200 (api/dependency_health.py says why)."""

    def do_GET(self) -> None:
        if self.path != "/health":
            super().do_GET()
            return
        health_data = cast("HealthServer", self.server).get_health_data()
        self.send_response(http_status_for(str(health_data.get("status"))))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(health_data).encode())


def _create_access_token(user_id: str, email: str, issued_at: float | None = None, *, credential: int | None = None) -> tuple[str, int]:
    """Create a HS256 JWT access token. Returns (token, expires_in_seconds).

    ``issued_at`` lets a caller stamp the token with the moment the credential it
    was derived from was verified, instead of the (later) moment of minting. A
    password change committing in between must invalidate the new token, and the
    `iat <= password_changed` predicate can only see that if `iat` predates the
    change.

    ``credential`` is the account's ``password_changed_at`` as the sign-in read it
    (``api.auth.credential_version``), carried as ``api.auth.CREDENTIAL_CLAIM``: every
    request compares it with the row it reads, so a later change ends the session.
    """
    if _config is None:
        raise RuntimeError("Service not initialized")

    expire_minutes = _config.jwt_expire_minutes
    expire = datetime.now(UTC) + timedelta(minutes=expire_minutes)
    payload: dict[str, Any] = {
        "sub": user_id,
        "email": email,
        "exp": int(expire.timestamp()),
        "iat": issued_at if issued_at is not None else credential_timestamp(),
        "jti": secrets.token_hex(16),
    }
    if credential is not None:
        payload[CREDENTIAL_CLAIM] = credential

    header = b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    signature = b64url_encode(hmac.new(_config.jwt_secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest())
    token = f"{header}.{body}.{signature}"
    return token, expire_minutes * 60


async def _get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(_security)],
) -> dict[str, Any]:
    """Validate JWT token and return user payload."""
    if _config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )
    return await _dependencies.validate_token(credentials.credentials, _config.jwt_secret_key, _valkey)


# Common search terms that produce high-cardinality FTS results (~9s for "Rock").
# Pre-warming the Valkey cache on startup ensures users never wait for cold cache.
_PREWARM_SEARCH_TERMS = ["Rock", "Electronic", "Jazz", "Pop", "Punk", "Hip Hop", "Trance", "Blues", "Country", "Metal"]


async def _prewarm_search_cache() -> None:
    """Pre-warm Valkey search cache for common high-cardinality terms.

    Runs as a background task after startup. Each term is searched with
    default parameters, populating the Valkey cache (1h TTL). Errors are
    logged and swallowed — pre-warming is best-effort.

    The searches run at background priority (``background_searches``): one statement at a time, and
    only while no user search wants a slot. Right after a restart on lux they took all six search slots
    and the first user all-types search waited behind them (gm-catalog-api-0n70); finishing later is fine.
    """
    if not _pool or not _valkey:
        return
    for term in _PREWARM_SEARCH_TERMS:
        try:
            with background_searches():
                await execute_search(_pool, _valkey, term, ALL_TYPES, [], None, None, 20, 0)
            logger.debug("🔥 Search cache pre-warmed", term=term)
        except Exception:
            logger.debug("⚠️ Search pre-warm failed", term=term)


DEPLOYMENT_REPOSITORY_URL = "https://github.com/groovemap-music/deployment"


class SchemaMissingError(RuntimeError):
    """The database answered, but the schema this service reads has not been applied to it."""


def _missing_schema_error(error: UndefinedTable) -> SchemaMissingError:
    """One line naming the missing relation and where the schema comes from. Carries no connection detail."""
    found = re.search(r'relation "([^"]+)" does not exist', str(error))
    relation = f'relation "{found.group(1)}"' if found else "a required relation"
    return SchemaMissingError(
        f"the database schema is missing ({relation} does not exist): the service creates no tables. "
        f"For a local database run `just dev-up`; otherwise run schema-init from the deployment repository "
        f"({DEPLOYMENT_REPOSITORY_URL})"
    )


async def _create_pool(config: ApiConfig) -> AsyncPostgreSQLPool:
    host, port = parse_postgres_host_port(config.postgres_host)
    pool = AsyncPostgreSQLPool(
        connection_params={
            "host": host,
            "port": port,
            "dbname": config.postgres_database,
            "user": config.postgres_username,
            "password": config.postgres_password,
        },
        max_connections=config.postgres_pool_max_size,
        # One uncached search runs six statements at once. With the configured floor of two, the first search
        # after a start or a quiet spell opened four backends while the caller waited (lux, gm-catalog-api-0n70:
        # the pool sat at 2 and grew to 6 on the first search). The floor covers one search, and initialize()
        # opens it here, before the service reports healthy; the pool's health loop keeps it there after
        # lifetime recycling and never idles below it. max_connections, the shared backend budget, is unchanged.
        min_connections=search_pool_floor(config.postgres_pool_min_size, config.postgres_pool_max_size),
    )
    await pool.initialize()
    logger.info("💾 Database pool initialized", min_connections=pool.min_connections, max_connections=pool.max_connections)
    try:
        await reconcile_stale_sync_history(pool)
    except UndefinedTable as error:
        await pool.close()
        raise _missing_schema_error(error) from error
    return pool


def _host_of(url: str) -> str:
    return url.rsplit("@", maxsplit=1)[-1] if "@" in url else url.rsplit("://", maxsplit=1)[-1]


async def _create_valkey(config: ApiConfig) -> aiovalkey.Valkey:
    valkey = instrument_valkey(await aiovalkey.from_url(config.valkey_url, decode_responses=True))
    logger.info("✅ Valkey connected", host=_host_of(config.valkey_url))
    configure_revocable_lifetime(longest_token_lifetime_seconds(config.jwt_expire_minutes))
    await prepare_legacy_keys(valkey)
    if not config.cache_valkey_url:
        return valkey
    # A second, evicting instance for the catalog caches. The client connects lazily, so a cache that is down
    # at start is a miss on first use, not a failed start. Auth keys, the import-cache marker and sync
    # state stay on the first client (api/valkey_routing.py decides by key family).
    cache = instrument_valkey(await aiovalkey.from_url(config.cache_valkey_url, decode_responses=True))
    logger.info("✅ Catalog cache Valkey configured", host=_host_of(config.cache_valkey_url))
    return route_valkey(valkey, cache)


def _create_neo4j(config: ApiConfig) -> AsyncResilientNeo4jDriver | None:
    if not (config.neo4j_host and config.neo4j_username and config.neo4j_password):
        return None
    driver = AsyncResilientNeo4jDriver(
        uri=config.neo4j_host,
        auth=(config.neo4j_username, config.neo4j_password),
        max_retries=5,
        **neo4j_security_kwargs(),
    )
    logger.info("🔗 Neo4j driver initialized")
    return driver


def _notification_channel(config: ApiConfig) -> ResendNotificationChannel | None:
    """Return the mail transport, or None when none is configured.

    With no transport, password-reset email cannot be delivered, so the reset
    endpoint says so instead of claiming a link was sent.
    """
    if not config.resend_api_key:
        logger.warning(
            "⚠️ RESEND_API_KEY is not set: password-reset email is disabled and reset requests will be refused; "
            "reset an administrator with catalog-admin-setup",
            alert="password_reset_email_unconfigured",
        )
        return None
    return ResendNotificationChannel(
        api_key=config.resend_api_key,
        sender_email=config.resend_sender_email,
        sender_name=config.resend_sender_name,
    )


async def _turn_ask_off(config: ApiConfig, anthropic_client: Any) -> None:
    """Unwire Ask after the model check says its model cannot be used; the rest of the API keeps running."""
    from api.nlq.config import NLQConfig  # noqa: PLC0415

    _nlq_router.configure(replace(NLQConfig.from_env(), enabled=False), None, _valkey, jwt_secret=config.jwt_secret_key)
    _extraction_analysis_router.configure(
        discogs_root=os.environ.get("DISCOGS_DATA_ROOT"),
        musicbrainz_root=os.environ.get("MUSICBRAINZ_DATA_ROOT"),
        anthropic_client=None,
    )
    await anthropic_client.close()


def _configure_routers(
    config: ApiConfig,
    pool: AsyncPostgreSQLPool,
    valkey: aiovalkey.Valkey,
    neo4j: AsyncResilientNeo4jDriver | None,
) -> Any:
    """Wire concrete runtime adapters into the routers and return the optional AI client."""
    from api.nlq.config import NLQConfig as _NLQConfig  # noqa: PLC0415

    jwt_secret_for_neo4j = config.jwt_secret_key if config.neo4j_host else None
    _dependencies.configure(jwt_secret_for_neo4j, valkey, pool=pool)
    _app_tokens.configure(pool)
    _identity.configure(pool)
    _observations_router.configure(pool)
    _missing_router.configure(neo4j, pool)
    # One writer for every event and impression, and the sync's change events flow through
    # the same one: `api.syncer` holds a no-op recorder until this hands it the real thing.
    _activity.configure(pool, valkey)
    _syncer.configure(_activity.record_event)
    _activity_router.configure(pool, valkey, neo4j, config)
    _sync_router.configure(pool, neo4j, config, _running_syncs, valkey)
    _explore_router.configure(neo4j, jwt_secret_for_neo4j, valkey, pg_pool=pool)
    _user_router.configure(neo4j, jwt_secret_for_neo4j)
    _taste_router.configure(neo4j, jwt_secret_for_neo4j)
    _collection_router.configure(neo4j, pool, jwt_secret_for_neo4j)
    _credits_router.configure(neo4j, valkey)
    _label_dna_router.configure(neo4j, valkey)
    _recommend_router.configure(
        neo4j,
        jwt_secret_for_neo4j,
        valkey,
        pg_pool=pool,
        precomputed_enabled=config.similar_artists_precomputed_enabled,
        fusion_alpha=config.similar_artists_fusion_alpha,
    )
    _fit_router.configure(neo4j, pool, valkey)
    _search_router.configure(pool, valkey)
    _lookup_router.configure(pool)
    _insights_router.configure(config.insights_base_url)
    _insights_compute_router.configure(neo4j, pool, valkey, config)
    _admin_router.configure(pool, valkey, config, neo4j_driver=neo4j)
    _musicbrainz_router.configure(pool, neo4j, valkey)
    _network_router.configure(neo4j, valkey)
    _rarity_router.configure(neo4j, pool, valkey)
    _auth_router.configure(
        pool,
        valkey,
        config,
        _get_current_user,
        _create_access_token,
        notification_channel=_notification_channel(config),
    )
    _snapshot_router.configure(
        jwt_secret=config.jwt_secret_key,
        valkey_client=valkey,
        ttl_days=config.snapshot_ttl_days,
        max_nodes=config.snapshot_max_nodes,
    )

    nlq_config = _NLQConfig.from_env()
    nlq_engine = None
    anthropic_client = None
    if nlq_config.is_available:
        from anthropic import AsyncAnthropic  # noqa: PLC0415

        from api.nlq.engine import NLQEngine  # noqa: PLC0415
        from api.nlq.tools import NLQToolRunner  # noqa: PLC0415

        anthropic_client = AsyncAnthropic(api_key=nlq_config.api_key)
        tool_runner = NLQToolRunner(neo4j_driver=neo4j, pg_pool=pool, valkey=valkey)
        nlq_engine = NLQEngine(config=nlq_config, client=anthropic_client, tool_runner=tool_runner)
        logger.info("🧠 NLQ engine initialized", model=nlq_config.model)

    _nlq_router.configure(nlq_config, nlq_engine, valkey, jwt_secret=config.jwt_secret_key)
    _extraction_analysis_router.configure(
        discogs_root=os.environ.get("DISCOGS_DATA_ROOT"),
        musicbrainz_root=os.environ.get("MUSICBRAINZ_DATA_ROOT"),
        anthropic_client=anthropic_client,
        anthropic_model=nlq_config.model,
    )
    return anthropic_client


@dataclass(frozen=True, slots=True)
class _LifecycleResources:
    health_server: HealthServer
    anthropic_client: Any


async def _start_service(_app: FastAPI) -> _LifecycleResources:
    global _pool, _config, _valkey, _neo4j, _dependency_health, _loop

    logger.info("🚀 API service starting...")
    _loop = asyncio.get_running_loop()
    _app.state.event_loop_monitor = start_event_loop_monitor()
    config = ApiConfig.from_env()
    _config = config

    health_server = HealthServer(API_HEALTH_PORT, get_health_data)
    # Served per request, so swapping it before start_background() covers every connection.
    health_server.RequestHandlerClass = _ApiHealthHandler
    health_server.start_background()
    logger.info("🏥 Health server started", port=API_HEALTH_PORT)

    pool = await _create_pool(config)
    valkey = await _create_valkey(config)
    _pool = pool
    _valkey = valkey
    neo4j = _create_neo4j(config)
    if neo4j is not None:
        _neo4j = neo4j
        _app.state.neo4j_gate = install_neo4j_gate(neo4j)
        _app.state.neo4j_gate.start()
    _dependency_health = build_dependency_health(pool, valkey, _neo4j)
    await check_credential_encryption(config, pool)
    anthropic_client = _configure_routers(config, pool, valkey, _neo4j)
    if anthropic_client is not None:
        from api.nlq.config import NLQConfig  # noqa: PLC0415
        from api.nlq.model_check import ensure_model_served  # noqa: PLC0415

        if not await ensure_model_served(anthropic_client, NLQConfig.from_env().model):
            await _turn_ask_off(config, anthropic_client)
            anthropic_client = None
    logger.info("✅ API service ready", port=API_PORT)

    await _activity.ensure_startup_partitions()
    _app.state.prewarm_task = asyncio.create_task(_prewarm_search_cache())
    # Keeps the rarity by-label / by-artist membership verdict warm, so the table scan that proves it runs
    # off the request path (once per process and once per completed rarity run).
    _app.state.rarity_membership_task = asyncio.create_task(run_rarity_membership_refresh(pool))
    _start_identity_maintenance(_app, config, pool, _neo4j)
    _start_ledger_refresh(_app, config, pool)
    _start_import_cache_watch(_app, config, pool, valkey, neo4j)
    _start_explore_hubs(_app, config, valkey, _neo4j)
    _start_genre_tree_refresh(_app, config, valkey, _neo4j)
    _start_erasure_retry(_app, config)
    return _LifecycleResources(health_server=health_server, anthropic_client=anthropic_client)


def _start_identity_maintenance(_app: FastAPI, config: ApiConfig, pool: Any, neo4j: Any) -> None:
    """Start the automatic re-attachment + gm_id projection watcher when it is enabled."""
    _app.state.identity_maintenance_task = None
    if not config.identity_auto_reattach_enabled:
        return
    if neo4j is None:
        logger.warning("⚠️ IDENTITY_AUTO_REATTACH_ENABLED is set but Neo4j is not configured; the watcher is not started")
        return
    _app.state.identity_maintenance_task = asyncio.create_task(run_trigger_loop(pool, neo4j, config.identity_auto_reattach_interval))
    logger.info("🔗 Automatic identity maintenance watcher started", interval=config.identity_auto_reattach_interval)


def _start_import_cache_watch(_app: FastAPI, config: ApiConfig, pool: Any, valkey: Any, neo4j: Any) -> None:
    """Start the watcher that drops the Explore and trends caches when an import completes (api/import_cache.py)."""
    _app.state.import_cache_task = None
    if valkey is None:
        logger.error(
            "❌ Import cache watch is not running: there is no Valkey to hold the marker", alert="import_cache_watch_not_started", reason="no_valkey"
        )
        return
    if neo4j is None:
        # Without it the Explore and trends caches are never dropped when an import completes: counts stay stale for the whole TTL.
        logger.error(
            "❌ Import cache watch is not running: it needs Neo4j to see the graph finish, so Explore and trends caches will not be dropped after an import",
            alert="import_cache_watch_not_started",
            reason="no_neo4j",
        )
        return
    _app.state.import_cache_task = asyncio.create_task(run_import_cache_watch(pool, valkey, neo4j, config.import_cache_watch_interval))
    logger.info("🧹 Import cache watch started", interval=config.import_cache_watch_interval)


def _start_explore_hubs(_app: FastAPI, config: ApiConfig, valkey: Any, neo4j: Any) -> None:
    """Start the background computation of /api/recommend/explore discoveries for hub entities."""
    _explore_discovery.configure(valkey)
    _app.state.explore_hubs_task = None
    if not config.explore_hubs_refresh_enabled or neo4j is None:
        return
    _app.state.explore_hubs_task = asyncio.create_task(
        _explore_discovery.run_refresh_loop(neo4j, interval=config.explore_hubs_refresh_interval, max_age=config.explore_hubs_max_age)
    )
    logger.info("🌳 Explore hub refresh started", interval=config.explore_hubs_refresh_interval)


def _start_genre_tree_refresh(_app: FastAPI, config: ApiConfig, valkey: Any, neo4j: Any) -> None:
    """Start the background rebuild of the stored genre tree (api/genre_tree_store.py)."""
    _genre_tree_store.configure(valkey)
    _app.state.genre_tree_task = None
    if not config.genre_tree_refresh_enabled or neo4j is None:
        return
    _app.state.genre_tree_task = asyncio.create_task(
        run_genre_tree_loop(neo4j, interval=config.genre_tree_refresh_interval, max_age=config.genre_tree_max_age)
    )
    logger.info("🌳 Genre tree refresh started", interval=config.genre_tree_refresh_interval, max_age=config.genre_tree_max_age)


def _start_erasure_retry(_app: FastAPI, config: ApiConfig) -> None:
    """Start the loop that finishes erasures whose Neo4j or Valkey step failed (api/routers/activity.py).

    Always on: an erasure the account holder has asked for, and can no longer ask for again,
    is not something an operator should have to remember to enable.
    """
    _app.state.erasure_retry_task = asyncio.create_task(_activity_router.run_erasure_retry_loop(config.erasure_retry_interval))
    logger.info("🧹 Erasure retry loop started", interval=config.erasure_retry_interval)


def _start_ledger_refresh(_app: FastAPI, config: ApiConfig, pool: Any) -> None:
    """Start the identity ledger's change-detection poll when it is enabled (api/ledger_refresh.py)."""
    _app.state.ledger_refresh_task = None
    if not config.identity_ledger_refresh_enabled:
        return
    _app.state.ledger_refresh_task = asyncio.create_task(
        run_refresh_loop(
            pool,
            interval=config.identity_ledger_refresh_interval,
            quiet=config.identity_ledger_refresh_quiet,
            max_staleness=config.identity_ledger_max_staleness,
        )
    )
    logger.info(
        "🔄 Identity ledger refresh poll started",
        interval=config.identity_ledger_refresh_interval,
        quiet=config.identity_ledger_refresh_quiet,
        max_staleness=config.identity_ledger_max_staleness,
    )


async def _cancel_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _stop_service(_app: FastAPI, resources: _LifecycleResources) -> None:
    logger.info("🔧 API service shutting down...")
    neo4j_gate = getattr(_app.state, "neo4j_gate", None)
    if isinstance(neo4j_gate, Neo4jGate):
        await neo4j_gate.stop()
    await _cancel_tasks(list(_running_syncs.values()))
    await _cancel_tasks(list(_admin_router._tracking_tasks.values()))
    if hasattr(_app.state, "prewarm_task"):
        await _cancel_tasks([_app.state.prewarm_task])
    if hasattr(_app.state, "rarity_membership_task"):
        await _cancel_tasks([_app.state.rarity_membership_task])
    identity_maintenance_task = getattr(_app.state, "identity_maintenance_task", None)
    if isinstance(identity_maintenance_task, asyncio.Task):
        await _cancel_tasks([identity_maintenance_task])
    ledger_refresh_task = getattr(_app.state, "ledger_refresh_task", None)
    if isinstance(ledger_refresh_task, asyncio.Task):
        await _cancel_tasks([ledger_refresh_task])
    import_cache_task = getattr(_app.state, "import_cache_task", None)
    if isinstance(import_cache_task, asyncio.Task):
        await _cancel_tasks([import_cache_task])
    explore_hubs_task = getattr(_app.state, "explore_hubs_task", None)
    if isinstance(explore_hubs_task, asyncio.Task):
        await _cancel_tasks([explore_hubs_task])
    genre_tree_task = getattr(_app.state, "genre_tree_task", None)
    if isinstance(genre_tree_task, asyncio.Task):
        await _cancel_tasks([genre_tree_task])
    erasure_retry_task = getattr(_app.state, "erasure_retry_task", None)
    if isinstance(erasure_retry_task, asyncio.Task):
        await _cancel_tasks([erasure_retry_task])
    if _neo4j:
        await _neo4j.close()
    if _pool:
        await _pool.close()
    if _valkey:
        await _valkey.aclose()
    if resources.anthropic_client is not None:
        await resources.anthropic_client.close()
    resources.health_server.stop()
    shutdown_telemetry()
    logger.info("✅ API service stopped")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:  # pragma: no cover
    """Manage API service lifecycle."""
    resources = await _start_service(_app)
    yield
    await _stop_service(_app, resources)


_cors_origins_raw = os.environ.get("CORS_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()] if _cors_origins_raw else None


_ROUTERS = (
    _activity_router.router,
    _auth_router.router,
    _sync_router.router,
    _explore_router.router,
    _insights_router.router,
    _insights_compute_router.router,
    _credits_router.router,
    _label_dna_router.router,
    _search_router.router,
    _lookup_router.router,
    _snapshot_router.router,
    _user_router.router,
    _taste_router.router,
    _collection_router.router,
    _recommend_router.router,
    _fit_router.router,
    _admin_router.router,
    _extraction_analysis_router.router,
    _nlq_router.router,
    _rarity_router.router,
    _network_router.router,
    _musicbrainz_router.router,
    _app_tokens_router.router,
    _observations_router.router,
    _missing_router.router,
)


def _create_application() -> FastAPI:
    application = FastAPI(
        title="GrooveMap API",
        version=__version__,
        description=API_DESCRIPTION,
        license_info={"name": "GNU Affero General Public License v3 only", "identifier": "AGPL-3.0-only"},
        openapi_external_docs={"description": "Corresponding source for this API revision", "url": SOURCE_URL},
        default_response_class=JSONResponse,
        dependencies=[Depends(default_rate_limit)],
        lifespan=lifespan,
    )
    application.state.limiter = limiter
    application.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
    install_neo4j_timeout_handler(application)
    install_dependency_unavailable_handler(application)
    install_validation_error_handler(application)
    # Added first so CORS wraps it and a browser can read the refusal.
    application.add_middleware(RequestSizeLimitMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins or ["http://localhost:3000", "http://localhost:8003"],
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    for application_router in _ROUTERS:
        application.include_router(application_router)
    return application


app = _create_application()


@app.middleware("http")
async def security_headers(request: Request, call_next: Any) -> Any:
    """Add security headers to all responses."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


@app.get("/health")
@limiter.exempt
async def health_check() -> JSONResponse:
    """Service health check endpoint: 200 while the API can serve (healthy or degraded), 503 otherwise."""
    data = await get_health_data_async()
    return JSONResponse(content=data, status_code=http_status_for(data["status"]))


async def _get_app_config(key: str) -> str | None:
    """Fetch a value from the app_config table."""
    if _pool is None:
        return None
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(cur, "SELECT value FROM app_config WHERE key = %s", (key,))
        row = await cur.fetchone()
    return row["value"] if row else None


def _require_oauth_key(config: ApiConfig) -> str:
    """The key Discogs tokens are encrypted with; without ``ENCRYPTION_MASTER_KEY`` nothing is stored in clear, so answer 503."""
    key = get_oauth_encryption_key(config.encryption_master_key)
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Linking Discogs is unavailable: the operator must set ENCRYPTION_MASTER_KEY so tokens can be stored encrypted.",
        )
    return key


async def _get_discogs_app_config() -> tuple[str | None, str | None]:
    """Fetch both Discogs app credentials in a single query."""
    if _pool is None:
        return None, None
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(cur, "SELECT key, value FROM app_config WHERE key IN ('discogs_consumer_key', 'discogs_consumer_secret')")
        rows = await cur.fetchall()
    config = {row["key"]: row["value"] for row in rows}
    return config.get("discogs_consumer_key"), config.get("discogs_consumer_secret")


@app.get("/api/oauth/authorize/discogs")
async def authorize_discogs(
    current_user: Annotated[dict[str, Any], Depends(_get_current_user)],
) -> JSONResponse:
    """Start the Discogs OAuth 1.0a OOB flow.

    Returns the Discogs authorization URL and a state token.
    The frontend should open the URL in a popup and ask the user to paste
    the verifier code, then call /api/oauth/verify/discogs.
    """
    if _pool is None or _valkey is None or _config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    _require_oauth_key(_config)
    consumer_key, consumer_secret = await _get_discogs_app_config()
    try:
        if consumer_key:
            consumer_key = decrypt_oauth_token(consumer_key, get_oauth_encryption_key(_config.encryption_master_key))
        if consumer_secret:
            consumer_secret = decrypt_oauth_token(consumer_secret, get_oauth_encryption_key(_config.encryption_master_key))
    except ValueError:
        logger.error("❌ Failed to decrypt Discogs app credentials — re-run catalog-setup")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Discogs app credentials could not be decrypted. Ask an admin to re-run catalog-setup on the API container.",
        ) from None

    if not consumer_key or not consumer_secret:
        logger.error(
            "❌ Discogs app credentials not configured — run catalog-setup",
            alert="discogs_app_credentials_not_configured",
            user_id=current_user.get("sub"),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Discogs app credentials not configured. Ask an admin to run catalog-setup on the API container.",
        )

    try:
        token_data = await request_oauth_token(
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            user_agent=_config.discogs_user_agent,
            callback_url=_config.discogs_oauth_callback_url,
        )
    except DiscogsOAuthError as exc:
        logger.error("❌ Failed to get Discogs request token", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to initiate Discogs OAuth",
        ) from exc

    # Store request token in Valkey (keyed by state = request_token itself)
    # This acts as both a CSRF token and a lookup key for the token secret
    state = token_data["oauth_token"]
    state_key = valkey_key(f"{VALKEY_STATE_PREFIX}{state}")
    # Store both the token secret and the initiating user_id to prevent cross-user OAuth binding
    state_data = json.dumps({"secret": token_data["oauth_token_secret"], "user_id": current_user.get("sub")})
    # Without the stored state the verify step can never succeed, so a rejected
    # write is a 503 rather than an authorize URL that is bound to fail.
    with valkey_write_guard(
        operation="discogs_oauth_state",
        detail="Connecting Discogs is temporarily unavailable; please try again shortly",
        user_id=current_user.get("sub"),
    ):
        await _valkey.setex(state_key, VALKEY_OAUTH_STATE_TTL, state_data)

    authorize_url = f"{DISCOGS_AUTHORIZE_URL}?oauth_token={state}"
    callback_mode = "callback" if _config.discogs_oauth_callback_url else "oob"
    logger.info("🔐 Discogs OAuth flow started", user_id=current_user.get("sub"), callback_mode=callback_mode)

    return JSONResponse(
        content={
            "authorize_url": authorize_url,
            "state": state,
            "expires_in": VALKEY_OAUTH_STATE_TTL,
            "callback_mode": callback_mode,
        }
    )


@app.post("/api/oauth/verify/discogs")
async def verify_discogs(
    request: OAuthVerifyRequest,
    current_user: Annotated[dict[str, Any], Depends(_get_current_user)],
) -> JSONResponse:
    """Complete the Discogs OAuth flow by exchanging the verifier code.

    The user pastes the verifier code shown on Discogs into the app.
    This exchanges the verifier for a permanent access token and stores it.
    """
    if _pool is None or _valkey is None or _config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    _require_oauth_key(_config)
    consumer_key, consumer_secret = await _get_discogs_app_config()
    try:
        if consumer_key:
            consumer_key = decrypt_oauth_token(consumer_key, get_oauth_encryption_key(_config.encryption_master_key))
        if consumer_secret:
            consumer_secret = decrypt_oauth_token(consumer_secret, get_oauth_encryption_key(_config.encryption_master_key))
    except ValueError:
        logger.error("❌ Failed to decrypt Discogs app credentials — re-run catalog-setup")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Discogs app credentials could not be decrypted. Ask an admin to re-run catalog-setup on the API container.",
        ) from None

    if not consumer_key or not consumer_secret:
        logger.error(
            "❌ Discogs app credentials not configured — run catalog-setup",
            alert="discogs_app_credentials_not_configured",
            user_id=current_user.get("sub"),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Discogs app credentials not configured",
        )

    # Atomically consume the OAuth state to prevent replay attacks.
    # OAuth 1.0a request tokens are single-use at Discogs, so retrying with
    # the same state after a failed exchange is not possible anyway.
    state_key = valkey_key(f"{VALKEY_STATE_PREFIX}{request.state}")
    raw_state_data = await _valkey.getdel(state_key)

    if not raw_state_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state not found or expired. Please restart the OAuth flow.",
        )

    # Parse state data (contains secret + initiating user_id)
    try:
        state_data = json.loads(raw_state_data)
        token_secret = state_data["secret"]
        initiating_user_id = state_data.get("user_id")
    except ValueError, KeyError, TypeError:
        # Backwards compat: raw string is just the secret
        token_secret = raw_state_data
        initiating_user_id = None

    # Verify the completing user matches the user who started the OAuth flow
    if initiating_user_id and initiating_user_id != current_user.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="OAuth flow was initiated by a different user",
        )

    try:
        access_data = await exchange_oauth_verifier(
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            oauth_token=request.state,
            oauth_token_secret=token_secret,
            oauth_verifier=request.oauth_verifier,
            user_agent=_config.discogs_user_agent,
        )
        identity = await fetch_discogs_identity(
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            access_token=access_data["oauth_token"],
            access_token_secret=access_data["oauth_token_secret"],
            user_agent=_config.discogs_user_agent,
        )
    except DiscogsOAuthError as exc:
        logger.error("❌ Discogs OAuth exchange failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth exchange failed. Please restart the OAuth flow.",
        ) from exc

    user_id = current_user.get("sub")
    discogs_username = identity.get("username", "")
    discogs_user_id = str(identity.get("id", ""))

    _oauth_key = _require_oauth_key(_config)

    # Upsert oauth_tokens record (Valkey state was already deleted after successful exchange above)
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            """
                INSERT INTO oauth_tokens (user_id, provider, access_token, access_secret,
                                          provider_username, provider_user_id, updated_at)
                VALUES (%s::uuid, 'discogs', %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id, provider) DO UPDATE SET
                    access_token = EXCLUDED.access_token,
                    access_secret = EXCLUDED.access_secret,
                    provider_username = EXCLUDED.provider_username,
                    provider_user_id = EXCLUDED.provider_user_id,
                    updated_at = NOW()
                RETURNING id
                """,
            (
                user_id,
                encrypt_oauth_token(access_data["oauth_token"], _oauth_key),
                encrypt_oauth_token(access_data["oauth_token_secret"], _oauth_key),
                discogs_username,
                discogs_user_id,
            ),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist OAuth token",
            )

    # State was already atomically consumed via getdel above

    logger.info("✅ Discogs account connected", user_id=user_id, discogs_username=discogs_username)
    return JSONResponse(
        content={
            "connected": True,
            "discogs_username": discogs_username,
            "discogs_user_id": discogs_user_id,
        }
    )


@app.get("/api/oauth/status/discogs")
async def discogs_status(
    current_user: Annotated[dict[str, Any], Depends(_get_current_user)],
) -> JSONResponse:
    """Check if the current user has a connected Discogs account."""
    if _pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    user_id = current_user.get("sub")
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            """
                SELECT provider_username, provider_user_id, updated_at
                FROM oauth_tokens
                WHERE user_id = %s::uuid AND provider = 'discogs'
                """,
            (user_id,),
        )
        token = await cur.fetchone()

    if token is None:
        return JSONResponse(content={"connected": False})

    return JSONResponse(
        content={
            "connected": True,
            "discogs_username": token["provider_username"],
            "discogs_user_id": token["provider_user_id"],
            "connected_at": token["updated_at"].isoformat(),
        }
    )


@app.delete("/api/oauth/revoke/discogs")
async def revoke_discogs(
    current_user: Annotated[dict[str, Any], Depends(_get_current_user)],
) -> JSONResponse:
    """Disconnect the current user's Discogs account."""
    if _pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    user_id = current_user.get("sub")
    async with _pool.connection() as conn, conn.cursor() as cur:
        await execute_sql(
            cur,
            "DELETE FROM oauth_tokens WHERE user_id = %s::uuid AND provider = 'discogs'",
            (user_id,),
        )

    logger.info("✅ Discogs account disconnected", user_id=user_id)
    return JSONResponse(content={"revoked": True})


def configure_telemetry() -> None:
    """Install the metrics provider and instrument inbound and outbound HTTP.

    Every step is a no-op without the OpenTelemetry extras or an
    ``OTEL_EXPORTER_OTLP_ENDPOINT``, so this never changes how the service starts or serves.
    The HTTP instrumentation runs after the provider is installed so it binds to it: inbound
    requests report ``http.server.request.duration`` keyed on the templated route, and every
    httpx client in the process — analytics-engine, Discogs, and the Anthropic SDK's own
    client — reports ``http.client.request.duration``.
    """
    setup_telemetry("api", service_version=__version__)
    instrument_fastapi_app(app)
    instrument_httpx()


def _exit_if_schema_missing() -> None:  # pragma: no cover
    """Stop with one line, not a lifespan traceback, when the database has no schema.

    uvicorn prints the full traceback of any exception raised while the app starts, so the check runs
    before it. Every other failure (bad settings, an unreachable dependency) is left to the normal start,
    which reports it as before.
    """

    async def probe() -> None:
        pool = await _create_pool(ApiConfig.from_env())
        await pool.close()

    try:
        asyncio.run(probe())
    except SchemaMissingError as error:
        sys.exit(f"catalog-api: {error}")
    except Exception:  # noqa: S110  # the real start reports it, with its own logging
        pass


def main() -> None:  # pragma: no cover
    """Entry point for the API service."""
    setup_logging("api", log_file=Path("/logs/api.log"))
    _exit_if_schema_missing()
    configure_telemetry()
    print(STARTUP_BANNER)
    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104  # nosec B104
        port=API_PORT,
        log_level=os.getenv("LOG_LEVEL", "INFO").lower(),
        # In production/dev, all real user traffic transits the explore reverse
        # proxy (and internal callers like dashboard's admin proxy) over the
        # groovemap docker network. Trust X-Forwarded-For/-Proto only from
        # that internal subnet so slowapi's IP-keyed rate limits (api/limiter.py)
        # resolve the true client instead of collapsing every request behind the
        # proxy into a single global bucket. The
        # subnet must match docker-compose.yml's `networks.groovemap.ipam`.
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "172.20.0.0/16"),
    )


if __name__ == "__main__":
    main()
