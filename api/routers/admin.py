"""Admin router — login, logout, session introspection, extraction history, trigger, gm_id projection, catalog re-attachment, the identity ledger, and DLQ purge and replay."""

import asyncio
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

import aio_pika
import httpx
import structlog
from aio_pika.exceptions import ChannelNotFoundEntity
from common import AsyncResilientRabbitMQ, describe_exception
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import AwareDatetime

from api import login_throttle
from api.admin_auth import create_admin_token
from api.audit_log import record_audit_entry
from api.auth import _DUMMY_HASH, credential_timestamp, credential_version, rehash_if_outdated, verify_password
from api.catalog_contract import (
    DATA_TYPES,
    MUSICBRAINZ_DATA_TYPES,
    dead_letter_queue_name,
)
from api.config import ApiConfig
from api.dependencies import require_admin
from api.identity_ledger import DEFAULT_EDITION_LIMIT, EVENT_TYPES, KINDS, MAX_EDITION_LIMIT
from api.limiter import bearer_token_key_func, limiter
from api.models import (
    AdminLoginRequest,
    AdminLoginResponse,
    AdminSessionResponse,
    AuditLogEntry,
    AuditLogResponse,
    DlqPurgeResponse,
    DlqReplayResponse,
    ExtractionHistoryResponse,
    ExtractionListResponse,
    ExtractionSource,
    ExtractionTriggerRequest,
    ExtractionTriggerResponse,
    ProjectionTriggerResponse,
    ReattachTriggerResponse,
)
from api.projection import run_gm_id_projection
from api.queries.admin_queries import (
    get_audit_log,
    get_neo4j_storage,
    get_postgres_storage,
    get_sync_activity,
    get_user_stats,
    get_valkey_storage,
)
from api.queries.identity_ledger_queries import LedgerNotRefreshed, get_ledger_density, get_ledger_work, get_ledger_works
from api.queries.media_coverage_queries import DEFAULT_LIMIT, MAX_LIMIT, get_unmapped_media, known_providers
from api.reattach import apply_with_audit, run_reattachment
from api.totp_lockout import check_totp_code, reset_totp_failures
from api.valkey_errors import valkey_write_guard
from api.valkey_keys import REVOKED_FALLBACK_TTL_SECONDS, valkey_key


logger = structlog.get_logger(__name__)

router = APIRouter()

# Module-level state (set via configure())
_pool: Any = None
_valkey: Any = None
_config: ApiConfig | None = None
_neo4j_driver: Any = None

# Background tracking tasks keyed by extraction_id
_tracking_tasks: dict[str, asyncio.Task[Any]] = {}

# Valid DLQ names (one per data type per consumer)
# Must match actual RabbitMQ queue names: {queue_prefix}-{data_type}.dlq
_DLQ_PURGE_TIMEOUT_SECONDS = 10.0
_DLQ_REPLAY_TIMEOUT_SECONDS = 120.0
_DLQ_REPLAY_MAX_LIMIT = 5000
_DLQ_SUFFIX = ".dlq"
_VALID_DLQ_NAMES: set[str] = set()
for _dt in DATA_TYPES:
    _VALID_DLQ_NAMES.add(dead_letter_queue_name("graphinator", _dt))
    _VALID_DLQ_NAMES.add(dead_letter_queue_name("tableinator", _dt))
for _dt in MUSICBRAINZ_DATA_TYPES:
    _VALID_DLQ_NAMES.add(dead_letter_queue_name("brainzgraphinator", _dt))
    _VALID_DLQ_NAMES.add(dead_letter_queue_name("brainztableinator", _dt))


def configure(pool: Any, valkey: Any, config: ApiConfig, neo4j_driver: Any = None) -> None:
    """Initialise module state — called once during app lifespan startup."""
    global _pool, _valkey, _config, _neo4j_driver
    _pool = pool
    _valkey = valkey
    _config = config
    _neo4j_driver = neo4j_driver


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------


@router.post("/api/admin/auth/login")
@limiter.limit("5/minute")
async def admin_login(request: Request, body: AdminLoginRequest) -> JSONResponse:
    """Authenticate an admin and return a JWT."""
    if _pool is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    # Stamped before the password is read, so a password change committing during the check revokes this token.
    credential_issued_at = credential_timestamp()

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, email, hashed_password, is_active, is_admin, totp_enabled, password_changed_at FROM users WHERE email = %s",
            (body.email,),
        )
        admin = await cur.fetchone()

    # The same throttle as user sign-in: per account and proxy-trusted address, account-wide for new addresses.
    address = login_throttle.client_address(request)
    counted_account = await login_throttle.reserve_attempt(_valkey, body.email, address, str(admin["id"]) if admin else None)

    # Constant-time check to prevent enumeration via timing
    if admin is None:
        await verify_password(body.password, _DUMMY_HASH)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password")

    # Always verify password before checking is_active to prevent timing oracle
    password_ok = await verify_password(body.password, admin["hashed_password"])
    if not password_ok or not admin["is_active"]:
        await record_audit_entry(pool=_pool, admin_id=str(admin["id"]), action="admin.login", target=str(admin["id"]), details={"success": False})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password")

    await login_throttle.record_success(_valkey, body.email, address, counted_account=counted_account)
    await rehash_if_outdated(_pool, str(admin["id"]), body.password, admin["hashed_password"])

    if not admin.get("is_admin"):
        await record_audit_entry(
            pool=_pool, admin_id=str(admin["id"]), action="admin.login", target=str(admin["id"]), details={"success": False, "reason": "not_admin"}
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    # An admin with TOTP 2FA enabled proves the second factor here, behind the same
    # lockout as /api/auth/2fa/verify, before any admin token exists. There is no
    # challenge round-trip: the console resends the credentials with the code.
    if admin.get("totp_enabled"):
        admin_id = str(admin["id"])
        if body.totp_code is None:
            await record_audit_entry(
                pool=_pool, admin_id=admin_id, action="admin.login", target=str(admin["id"]), details={"success": False, "reason": "totp_required"}
            )
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Two-factor code required", "requires_2fa": True},
            )
        check = await check_totp_code(_pool, _valkey, admin_id, body.totp_code, _config.encryption_master_key)
        if check.failure_reason is not None:
            logger.warning("⚠️ Failed admin 2FA attempt", user_id=admin_id, reason=check.failure_reason, attempts=check.failed_attempts)
            await record_audit_entry(
                pool=_pool,
                admin_id=admin_id,
                action="admin.login",
                target=str(admin["id"]),
                details={"success": False, "reason": check.failure_reason},
            )
            check.raise_for_failure()
        await reset_totp_failures(_pool, admin_id)

    access_token, expires_in = create_admin_token(
        str(admin["id"]),
        admin["email"],
        _config.jwt_secret_key,
        issued_at=credential_issued_at,
        credential=credential_version(admin.get("password_changed_at")),
    )
    # Signed in: password, operator rights and second factor all proven.
    await login_throttle.remember_address(_valkey, str(admin["id"]), address, credential_issued_at)
    logger.info("✅ Admin logged in", user_id=str(admin["id"]))
    await record_audit_entry(pool=_pool, admin_id=str(admin["id"]), action="admin.login", target=str(admin["id"]), details={"success": True})

    return JSONResponse(
        content=AdminLoginResponse(access_token=access_token, expires_in=expires_in).model_dump(),
    )


@router.get("/api/admin/auth/session")
@limiter.limit("120/minute", key_func=bearer_token_key_func)
async def admin_session(
    request: Request,  # noqa: ARG001
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Report the live admin session behind the bearer token.

    ``require_admin`` already applied signature, expiry, revocation, password-change
    and is_admin checks, so reaching this body means the session is live. Read-only:
    no audit row and no state change, because the console polls it as an auth gate.
    """
    session = AdminSessionResponse(
        admin_id=str(current_admin["sub"]),
        email=str(current_admin.get("email", "")),
        expires_at=datetime.fromtimestamp(int(current_admin["exp"]), UTC),
    )
    return JSONResponse(content=session.model_dump(mode="json"))


_ADMIN_LOGOUT_UNAVAILABLE_DETAIL = "Logout could not be completed and your admin session is still active; please try again shortly"


@router.post("/api/admin/auth/logout")
async def admin_logout(
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Logout and revoke the current admin JWT."""
    if _valkey:
        jti: str | None = current_admin.get("jti")
        exp: int | None = current_admin.get("exp")
        if jti:
            now = int(datetime.now(UTC).timestamp())
            ttl = max((exp - now), 60) if exp else REVOKED_FALLBACK_TTL_SECONDS
            # Fail loud: an unstored revocation leaves the admin token valid, so
            # neither the client nor the audit log may record a logout.
            with valkey_write_guard(operation="admin_logout", detail=_ADMIN_LOGOUT_UNAVAILABLE_DETAIL, admin_id=current_admin.get("sub")):
                await _valkey.setex(valkey_key(f"revoked:jti:{jti}"), ttl, "1")
    admin_email = current_admin.get("email", "unknown")
    if _pool is not None:
        await record_audit_entry(pool=_pool, admin_id=current_admin["sub"], action="admin.logout", target=admin_email)
    return JSONResponse(content={"logged_out": True})


# ---------------------------------------------------------------------------
# Extraction history endpoints
# ---------------------------------------------------------------------------


def _reported_status(row: dict[str, Any]) -> str:
    """The status an extraction row is shown with.

    The extractor goes straight from Completed to Waiting, so rows written before a finished run
    was stored as ``completed`` hold ``waiting`` with ``completed_at`` set. A ``waiting`` row that
    never finished (no ``completed_at``) is a parked or never-started run and stays ``waiting``.
    """
    status_value: str = row["status"]
    if status_value == "waiting" and row.get("completed_at"):
        return "completed"
    return status_value


@router.get("/api/admin/extractions", response_model=ExtractionListResponse)
async def list_extractions(
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],  # noqa: ARG001
    offset: int = 0,
    limit: int = 20,
) -> JSONResponse:
    """List extraction history records, newest first."""
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    limit = min(max(limit, 1), 100)
    offset = max(offset, 0)

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS total FROM extraction_history")
        total_row = await cur.fetchone()
        total = total_row["total"] if total_row else 0

        await cur.execute(
            "SELECT * FROM extraction_history ORDER BY created_at DESC LIMIT %s OFFSET %s",
            (limit, offset),
        )
        rows = await cur.fetchall()

    extractions = []
    for row in rows:
        duration_seconds: float | None = None
        if row.get("started_at") and row.get("completed_at"):
            duration_seconds = (row["completed_at"] - row["started_at"]).total_seconds()
        extractions.append(
            ExtractionHistoryResponse(
                id=row["id"],
                triggered_by=row["triggered_by"],
                status=_reported_status(row),
                started_at=row.get("started_at"),
                completed_at=row.get("completed_at"),
                duration_seconds=duration_seconds,
                record_counts=row.get("record_counts"),
                error_message=row.get("error_message"),
                extractor_version=row.get("extractor_version"),
                source=row.get("source"),
                created_at=row["created_at"],
            )
        )

    return JSONResponse(
        content=ExtractionListResponse(
            extractions=extractions,
            total=total,
            offset=offset,
            limit=limit,
        ).model_dump(mode="json"),
    )


@router.get("/api/admin/extractions/{extraction_id}", response_model=ExtractionHistoryResponse)
async def get_extraction(
    extraction_id: UUID,
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],  # noqa: ARG001
) -> JSONResponse:
    """Get a single extraction history record."""
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM extraction_history WHERE id = %s", (str(extraction_id),))
        row = await cur.fetchone()

    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Extraction not found")

    duration_seconds: float | None = None
    if row.get("started_at") and row.get("completed_at"):
        duration_seconds = (row["completed_at"] - row["started_at"]).total_seconds()

    return JSONResponse(
        content=ExtractionHistoryResponse(
            id=row["id"],
            triggered_by=row["triggered_by"],
            status=_reported_status(row),
            started_at=row.get("started_at"),
            completed_at=row.get("completed_at"),
            duration_seconds=duration_seconds,
            record_counts=row.get("record_counts"),
            error_message=row.get("error_message"),
            extractor_version=row.get("extractor_version"),
            source=row.get("source"),
            created_at=row["created_at"],
        ).model_dump(mode="json"),
    )


# ---------------------------------------------------------------------------
# Phase 2 — User Activity & Storage endpoints
# ---------------------------------------------------------------------------


@router.get("/api/admin/users/stats")
async def admin_user_stats(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """User registration stats, active users, and OAuth connection rate."""
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    data = await get_user_stats(_pool)
    return JSONResponse(content=data)


@router.get("/api/admin/users/sync-activity")
async def admin_sync_activity(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Sync activity stats for 7d and 30d windows."""
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    data = await get_sync_activity(_pool)
    return JSONResponse(content=data)


@router.get("/api/admin/storage")
async def admin_storage(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Storage utilization for Neo4j, PostgreSQL, and Valkey."""
    results = await asyncio.gather(
        get_neo4j_storage(_neo4j_driver),
        get_postgres_storage(_pool),
        get_valkey_storage(_valkey),
        return_exceptions=True,
    )

    def _wrap(result: Any, name: str) -> dict[str, Any]:
        if isinstance(result, BaseException):
            logger.warning("⚠️ Storage query failed", source=name, error=str(result))
            return {"status": "error", "error": str(result)}
        return dict(result)

    valkey_storage = _wrap(results[2], "valkey")
    return JSONResponse(
        content={
            "neo4j": _wrap(results[0], "neo4j"),
            "postgresql": _wrap(results[1], "postgresql"),
            "valkey": valkey_storage,
        }
    )


# ---------------------------------------------------------------------------
# Media mapping coverage (ADR 0007)
# ---------------------------------------------------------------------------


@router.get("/api/admin/media/unmapped")
async def admin_unmapped_media(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
    provider: Annotated[str, Query(description=f"Provider whose releases to aggregate: {' or '.join(known_providers())}.")],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT, description="How many top unmapped names to return.")] = DEFAULT_LIMIT,
) -> JSONResponse:
    """Media-mapping coverage for one provider: the most common unmapped raw names.

    Ranks the raw format names and descriptions the ADR 0007 taxonomy did not map,
    by how many releases carry each, alongside the counts that give them scale.
    """
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    try:
        data = await get_unmapped_media(_pool, provider, limit)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    return JSONResponse(content=data)


# ---------------------------------------------------------------------------
# Extraction trigger
# ---------------------------------------------------------------------------


_MAX_TRACKING_ITERATIONS = 8640  # 10s * 8640 = 24 hours max tracking time

# How many 10s polls a triggered run gets to actually leave the parked "waiting" state
# before the tracker gives up on it. The extractor picks the trigger flag up within
# 500ms and sets Running as the first statement of process_*_data, so 5 minutes is
# enormously generous; it exists only so a slow container start is not called a failure.
_MAX_STARTUP_POLLS = 30


def _run_has_started(health: dict[str, Any], tracked_seconds: float) -> bool:
    """Decide, from a health payload alone, whether THIS run actually began.

    A short run (e.g. a trigger on an already-processed version) can pass through
    running → completed → waiting entirely between two 10s polls, so "never observed
    running" is not by itself proof that nothing happened. Two signatures distinguish
    it from a parked extractor whose trigger was consumed but never took effect:

    * ``process_*_data`` clears ``extraction_progress`` and ``last_extraction_time`` as
      its first act, so all-zero counters mean the run started (and had nothing to do).
      A parked extractor still carries the PREVIOUS run's counts — which is what made
      the phantom success so convincing.
    * Any per-type activity timestamp newer than the tracking window belongs to this
      run.
    """
    progress = health.get("extraction_progress") or {}
    total = progress.get("total")
    if total is None:
        total = sum(v for v in progress.values() if isinstance(v, int | float))
    if not total:
        return True

    last_times = [v for v in (health.get("last_extraction_time") or {}).values() if isinstance(v, int | float)]
    # +30s of slack for the tracker's own scheduling jitter.
    return any(elapsed <= tracked_seconds + 30 for elapsed in last_times)


def _extractor_base_url(config: ApiConfig, source: str) -> str:
    """Base URL of the extractor that owns ``source`` (ADR 0005: one producer per source)."""
    if source == "discogs":
        return f"http://{config.extractor_discogs_host}:{config.extractor_discogs_port}"
    if source == "musicbrainz":
        return f"http://{config.extractor_musicbrainz_host}:{config.extractor_musicbrainz_port}"
    raise ValueError(f"Unknown extraction source: {source!r}")


def _extractor_token_setting(source: str) -> str:
    """Name of the setting that holds ``source``'s extractor trigger token."""
    return f"EXTRACTOR_{source.upper()}_TRIGGER_TOKEN"


def _extractor_trigger_headers(config: ApiConfig, source: str) -> dict[str, str]:
    """Authorization header for ``source``'s extractor, or none when no token is configured.

    Extractors released before trigger tokens existed take no header, so an unset token sends
    none. The token is never logged, stored or put in an error.
    """
    token = getattr(config, f"extractor_{source}_trigger_token", None)
    return {"Authorization": f"Bearer {token}"} if token else {}


def _trigger_refusal(source: str, status_code: int) -> str | None:
    """Configuration error for an extractor's refusal of POST /trigger, or None if it is not one."""
    setting = _extractor_token_setting(source)
    if status_code in (401, 403):
        return f"The {source} extractor rejected the trigger token. Set {setting} (or {setting}_FILE) to the extractor's TRIGGER_TOKEN."
    if status_code == 503:
        return (
            f"The {source} extractor has its trigger disabled because it has no TRIGGER_TOKEN. "
            f"Set TRIGGER_TOKEN on the extractor and the same value as {setting} (or {setting}_FILE) here."
        )
    return None


# Entity types each source's extractor reports in its /health extraction_progress, named as
# that payload names them. Each extractor reports only its own types, and a run records exactly
# its source's types, so this list also decides which payload keys a run reads.
_SOURCE_ENTITY_TYPES: dict[str, tuple[str, ...]] = {
    "discogs": ("artists", "labels", "masters", "releases"),
    "musicbrainz": ("artists", "labels", "release_groups", "releases"),
}


async def _track_extraction(extraction_id: str, source: ExtractionSource) -> None:
    """Background task: poll the source's extractor /health and update extraction record."""
    if _pool is None or _config is None:
        return

    url = f"{_extractor_base_url(_config, source)}/health"
    consecutive_failures = 0
    max_failures = 5
    iterations = 0
    # "waiting" is overloaded: it means both "finished, back on the periodic schedule"
    # AND "parked, the trigger has not taken effect yet". Accepting it as terminal on
    # the first poll recorded a run that never started as a success — and since
    # extraction_progress is only reset INSIDE process_*_data, the phantom run was
    # stamped with the PREVIOUS run's record counts, so nothing looked wrong. Only
    # honor a terminal "waiting"/"completed" after the run was observed running.
    has_seen_running = False
    startup_polls = 0

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            while iterations < _MAX_TRACKING_ITERATIONS:
                iterations += 1
                await asyncio.sleep(10)
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        consecutive_failures = 0
                        data = resp.json()
                        extraction_status = data.get("extraction_status", "")
                        progress = data.get("extraction_progress", {})
                        record_counts = {entity: progress.get(entity, 0) for entity in _SOURCE_ENTITY_TYPES[source]}

                        # Update progress
                        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                            await cur.execute(
                                "UPDATE extraction_history SET record_counts = %s WHERE id = %s",
                                (json.dumps(record_counts), extraction_id),
                            )

                        if extraction_status == "running":
                            has_seen_running = True

                        # A terminal-looking status that was never preceded by "running"
                        # is ambiguous, because "waiting" means BOTH "finished, back on
                        # the periodic schedule" and "parked, the trigger has not taken
                        # effect". _run_has_started disambiguates from the health payload;
                        # when it cannot, keep polling for a bounded grace period rather
                        # than recording a run that never started as a success.
                        if not has_seen_running and extraction_status != "failed" and not _run_has_started(data, iterations * 10):
                            startup_polls += 1
                            if startup_polls > _MAX_STARTUP_POLLS:
                                async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                                    await cur.execute(
                                        "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s",
                                        ("Extraction never started (extractor never left the parked state)", extraction_id),
                                    )
                                logger.error(
                                    "❌ Extraction never started",
                                    extraction_id=extraction_id,
                                    last_status=extraction_status,
                                    polls=startup_polls,
                                )
                                return
                            continue

                        # "completed" is the transient state set inside process_*_data at
                        # the end of a successful run. The surrounding run_*_loop immediately
                        # transitions Completed → Waiting before sleeping until the next
                        # periodic check, so "waiting" is the dominant terminal-success value
                        # the tracker observes. Either way the run finished, so it is stored
                        # as completed: "waiting" is also the parked state, and storing it
                        # made every successful run read as unfinished.
                        if extraction_status in ("completed", "waiting"):
                            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                                await cur.execute(
                                    "UPDATE extraction_history SET status = 'completed', completed_at = NOW(), record_counts = %s WHERE id = %s",
                                    (json.dumps(record_counts), extraction_id),
                                )
                            logger.info(
                                "✅ Extraction finished",
                                extraction_id=extraction_id,
                                status="completed",
                                observed_status=extraction_status,
                                record_counts=record_counts,
                            )
                            return

                        if extraction_status == "failed":
                            error_msg = data.get("error_message", "Extraction failed")
                            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                                await cur.execute(
                                    "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s, record_counts = %s WHERE id = %s",
                                    (error_msg, json.dumps(record_counts), extraction_id),
                                )
                            logger.error("❌ Extraction failed", extraction_id=extraction_id, error=error_msg)
                            return
                    else:
                        consecutive_failures += 1
                        logger.warning("⚠️ Extractor health check returned non-200", status_code=resp.status_code)
                except httpx.ConnectError, httpx.RequestError:
                    consecutive_failures += 1
                    logger.warning("⚠️ Extractor unreachable", extraction_id=extraction_id, attempt=consecutive_failures)
                except Exception as exc:
                    # Any other per-iteration fault — a non-JSON 200 body
                    # (resp.json()) or a transient PG error on the progress
                    # UPDATE — must not kill the tracker. Count it as a failure
                    # and let the max_failures gate below write a terminal status.
                    consecutive_failures += 1
                    logger.warning(
                        "⚠️ Extraction tracking iteration failed",
                        extraction_id=extraction_id,
                        attempt=consecutive_failures,
                        error=describe_exception(exc),
                    )

                if consecutive_failures >= max_failures:
                    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s",
                            ("Extractor became unreachable", extraction_id),
                        )
                    logger.error("❌ Extraction tracking failed — extractor unreachable after %d attempts", max_failures, extraction_id=extraction_id)
                    return

        # Wall-clock timeout reached
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s",
                ("Extraction tracking timed out after 24 hours", extraction_id),
            )
        logger.error("❌ Extraction tracking timed out", extraction_id=extraction_id)
    except asyncio.CancelledError:
        logger.info("🛑 Extraction tracking cancelled", extraction_id=extraction_id)
        # Attempt to mark the extraction as cancelled so the record doesn't stay stuck in 'running'
        try:
            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s AND status = 'running'",
                    ("Tracking task cancelled", extraction_id),
                )
        except Exception:
            logger.warning("⚠️ Could not mark cancelled extraction as failed", extraction_id=extraction_id)
    except Exception as exc:
        # Final safety net — an unexpected crash must never leave the record
        # stuck in 'running' forever. Mirror the CancelledError handler and mark
        # it failed so the admin dashboard shows a terminal state.
        logger.error("❌ Extraction tracking crashed", extraction_id=extraction_id, error=str(exc), exc_info=True)
        try:
            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s AND status = 'running'",
                    ("Tracking task crashed", extraction_id),
                )
        except Exception:
            logger.warning("⚠️ Could not mark crashed extraction as failed", extraction_id=extraction_id)
    finally:
        _tracking_tasks.pop(extraction_id, None)


@router.post("/api/admin/extractions/trigger", status_code=status.HTTP_202_ACCEPTED, response_model=ExtractionTriggerResponse)
async def trigger_extraction(
    body: ExtractionTriggerRequest,
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Trigger a new extraction run on the requested source's extractor.

    Each source has its own extractor, which enforces one run at a time itself (409), so a
    running Discogs extraction never blocks a MusicBrainz one.
    """
    if _pool is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    admin_id = current_admin.get("sub")
    source = body.source
    trigger_url = f"{_extractor_base_url(_config, source)}/trigger"

    # Create a pending extraction record
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO extraction_history (triggered_by, status, source) VALUES (%s::uuid, 'pending', %s) RETURNING id",
            (admin_id, source),
        )
        row = await cur.fetchone()

    if not row:
        # Update any dangling 'pending' record to 'failed' to avoid orphans
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = 'Failed to create extraction record' "
                "WHERE triggered_by = %s::uuid AND status = 'pending'",
                (admin_id,),
            )
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create extraction record")

    extraction_id = str(row["id"])

    # Call extractor /trigger
    try:
        # Never follow a redirect: httpx would not carry the bearer token to another host,
        # and a trigger has no business being answered from somewhere else.
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.post(trigger_url, json={"force_reprocess": True}, headers=_extractor_trigger_headers(_config, source))

        if resp.status_code == 202:
            # Update to running
            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "UPDATE extraction_history SET status = 'running', started_at = NOW() WHERE id = %s",
                    (extraction_id,),
                )
            # Spawn background tracking task
            task = asyncio.create_task(_track_extraction(extraction_id, source))
            _tracking_tasks[extraction_id] = task

            logger.info("🚀 Extraction triggered", extraction_id=extraction_id, source=source, admin_id=admin_id)
            await record_audit_entry(
                pool=_pool, admin_id=str(admin_id), action="extraction.trigger", details={"extraction_id": extraction_id, "source": source}
            )
            return JSONResponse(
                content=ExtractionTriggerResponse(id=UUID(extraction_id), status="running", source=source).model_dump(mode="json"),
                status_code=status.HTTP_202_ACCEPTED,
            )

        if resp.status_code == 409:
            # Already running — delete the orphan pending record
            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "DELETE FROM extraction_history WHERE id = %s",
                    (extraction_id,),
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Extraction already in progress",
            )

        refusal = _trigger_refusal(source, resp.status_code)
        if refusal is not None:
            async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "UPDATE extraction_history SET status = 'failed', completed_at = NOW(), error_message = %s WHERE id = %s",
                    (refusal, extraction_id),
                )
            logger.error("❌ Extractor refused the trigger", extraction_id=extraction_id, source=source, status_code=resp.status_code)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=refusal)

        # Unexpected status
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "UPDATE extraction_history SET status = 'failed', error_message = %s WHERE id = %s",
                (f"Extractor returned {resp.status_code}", extraction_id),
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Extractor returned unexpected status {resp.status_code}",
        )
    except (httpx.ConnectError, httpx.RequestError) as exc:
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "UPDATE extraction_history SET status = 'failed', error_message = 'Extractor unreachable' WHERE id = %s",
                (extraction_id,),
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Extractor service unavailable",
        ) from exc


# ---------------------------------------------------------------------------
# gm_id projection (ADR 0009 "Graph projection")
# ---------------------------------------------------------------------------

# Background tracking tasks for in-flight projection runs, keyed by job id — mirrors
# _tracking_tasks above so a task's own reference doesn't need to survive anywhere else
# for the event loop to keep running it.
_projection_tasks: dict[str, asyncio.Task[Any]] = {}


async def _run_projection_job(job_id: str) -> None:
    """Background task: run the gm_id projection job once and log the outcome.

    Never raises out of the task — a failure is logged and the job id is dropped from
    _projection_tasks either way, mirroring _track_extraction's safety-net shape.
    """
    if _pool is None or _neo4j_driver is None:
        return
    try:
        counts = await run_gm_id_projection(_pool, _neo4j_driver)
        logger.info("✅ gm_id projection finished", job_id=job_id, counts=counts)
    except Exception as exc:
        logger.error("❌ gm_id projection failed", job_id=job_id, error=describe_exception(exc), exc_info=True)
    finally:
        _projection_tasks.pop(job_id, None)


@router.post("/api/admin/identity/project", status_code=status.HTTP_202_ACCEPTED)
async def trigger_gm_id_projection(
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Trigger a gm_id projection run as a tracked background task.

    Returns 202 with a job id immediately; the projection itself (paging
    provider_aliases per catalog kind and setting gm_id on the matching Neo4j nodes,
    see api/projection.py) runs in the background, the same way trigger_extraction
    tracks its own run in _tracking_tasks above.
    """
    if _pool is None or _neo4j_driver is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    admin_id = current_admin.get("sub")
    job_id = str(uuid4())

    task = asyncio.create_task(_run_projection_job(job_id))
    _projection_tasks[job_id] = task

    logger.info("🚀 gm_id projection triggered", job_id=job_id, admin_id=admin_id)
    await record_audit_entry(pool=_pool, admin_id=str(admin_id), action="identity.project.trigger", details={"job_id": job_id})

    return JSONResponse(
        content=ProjectionTriggerResponse(id=UUID(job_id), status="running").model_dump(mode="json"),
        status_code=status.HTTP_202_ACCEPTED,
    )


# ---------------------------------------------------------------------------
# Catalog re-attachment of load-order-split items (ADR 0014 section 8)
# ---------------------------------------------------------------------------

_reattach_tasks: dict[str, asyncio.Task[Any]] = {}


async def _run_reattach_job(job_id: str, admin_id: str, apply: bool) -> None:
    """Background task: run the re-attachment once, log the report, and audit an applying run.

    Never raises out of the task, mirroring _run_projection_job. A dry run only logs the
    census. An applying run goes through `apply_with_audit`: its admin_audit_log entry, under
    the job id as its row id, is created before any identity write (every supersession the run
    opens names it as its decision_ref) and finalized with the per-kind outcomes, or as failed.
    If the entry cannot be created, the run does not start.
    """
    if _pool is None:
        return
    try:
        if apply:
            report = await apply_with_audit(_pool, admin_id=admin_id, job_id=job_id)
        else:
            report = await run_reattachment(_pool, apply=False)
        logger.info("✅ Catalog re-attachment finished", job_id=job_id, apply=apply, census=report["census"], outcomes=report.get("outcomes"))
    except Exception as exc:
        logger.error("❌ Catalog re-attachment failed", job_id=job_id, apply=apply, error=describe_exception(exc), exc_info=True)
    finally:
        _reattach_tasks.pop(job_id, None)


@router.post("/api/admin/identity/reattach", status_code=status.HTTP_202_ACCEPTED)
async def trigger_catalog_reattach(
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
    apply: Annotated[bool, Query(description="Write the re-attachment; the default is a read-only dry run (census only)")] = False,
) -> JSONResponse:
    """Trigger a catalog re-attachment run (see api/reattach.py) as a tracked background task.

    Dry run unless `apply=true`: a dry run only computes and logs the census. Returns 202 with
    a job id immediately. After an applying run, trigger POST /api/admin/identity/project so
    the graph's gm_id follows the alias table.
    """
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    admin_id = str(current_admin.get("sub"))
    job_id = str(uuid4())

    task = asyncio.create_task(_run_reattach_job(job_id, admin_id, apply))
    _reattach_tasks[job_id] = task

    logger.info("🚀 Catalog re-attachment triggered", job_id=job_id, admin_id=admin_id, apply=apply)
    await record_audit_entry(pool=_pool, admin_id=admin_id, action="identity.reattach.trigger", details={"job_id": job_id, "apply": apply})

    return JSONResponse(
        content=ReattachTriggerResponse(id=UUID(job_id), status="running", apply=apply).model_dump(mode="json"),
        status_code=status.HTTP_202_ACCEPTED,
    )


# ---------------------------------------------------------------------------
# Identity ledger (ADR 0016 section 7, concept D): read-only PostgreSQL
# ---------------------------------------------------------------------------

# Until the precomputed views' first refresh the list and density have nothing true to say, so
# they answer 503 rather than an empty list. A console retrying after a minute catches a first
# build, which takes minutes at catalog scale (api/README.md, "Latency at catalog scale").
LEDGER_NOT_REFRESHED_RETRY_AFTER = "60"


def _ledger_not_refreshed() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="identity ledger not yet refreshed",
        headers={"Retry-After": LEDGER_NOT_REFRESHED_RETRY_AFTER},
    )


@router.get("/api/admin/identity/ledger/works")
async def list_identity_ledger_works(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
    page: int = 1,
    page_size: int = 50,
    event: Annotated[str | None, Query(description=f"Keep only this event type: {', '.join(EVENT_TYPES)}.")] = None,
    since: Annotated[AwareDatetime | None, Query(description="Events at or after this RFC 3339 instant.")] = None,
    until: Annotated[AwareDatetime | None, Query(description="Events before this RFC 3339 instant.")] = None,
) -> JSONResponse:
    """Works whose editions carry identity events, most recent event first.

    Paged like the audit log (page_size at most 100), but with no default window: the
    ledger's history spans every month, including the full-export backfill's. Read from the
    precomputed views as of ``refreshed_at``; 503 with Retry-After before their first refresh.
    """
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    if event is not None and event not in EVENT_TYPES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown event type: {event}")

    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)

    try:
        data = await get_ledger_works(_pool, event=event, since=since, until=until, page=page, page_size=page_size)
    except LedgerNotRefreshed as exc:
        raise _ledger_not_refreshed() from exc
    return JSONResponse(content=data)


@router.get("/api/admin/identity/ledger/works/{work_id}")
async def get_identity_ledger_work(
    work_id: UUID,
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
    as_of: Annotated[AwareDatetime | None, Query(description="Transaction time to read the ledger at (RFC 3339); omitted means now.")] = None,
    edition_limit: Annotated[int, Query(ge=1, le=MAX_EDITION_LIMIT, description="How many editions to return.")] = DEFAULT_EDITION_LIMIT,
) -> JSONResponse:
    """One work's works, editions, and evidence planes at ``as_of``.

    A superseded work id answers 200 as its survivor, with ``requested_id``; an id that is not
    a work is 404. There are no redirects.
    """
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    data = await get_ledger_work(_pool, str(work_id), as_of=as_of, edition_limit=edition_limit)
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Work not found")
    return JSONResponse(content=data)


@router.get("/api/admin/identity/ledger/density")
async def get_identity_ledger_density(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
    kind: Annotated[str, Query(description=f"Catalog kind whose events to count: {', '.join(KINDS)}.")] = "release",
) -> JSONResponse:
    """Identity events per UTC month, by type and by where their dates come from.

    Read from the precomputed view as of ``refreshed_at``; 503 with Retry-After before its
    first refresh.
    """
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    if kind not in KINDS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown catalog kind: {kind}")

    try:
        data = await get_ledger_density(_pool, kind)
    except LedgerNotRefreshed as exc:
        raise _ledger_not_refreshed() from exc
    return JSONResponse(content=data)


# ---------------------------------------------------------------------------
# DLQ purge
# ---------------------------------------------------------------------------


@router.post("/api/admin/dlq/purge/{queue}")
async def purge_dlq(
    queue: str,
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
) -> JSONResponse:
    """Purge a dead-letter queue over AMQP ``queue.purge``."""
    if _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    if queue not in _VALID_DLQ_NAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown DLQ: {queue}")

    rabbitmq = AsyncResilientRabbitMQ(_config.rabbitmq_url, max_retries=1)
    try:
        async with asyncio.timeout(_DLQ_PURGE_TIMEOUT_SECONDS):
            channel = await rabbitmq.channel()
            amqp_queue = await channel.get_queue(queue, ensure=True)
            purged = await amqp_queue.purge()
            messages_purged = purged.message_count or 0
    except Exception as exc:  # the shared client wraps connect failures in a bare Exception
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="RabbitMQ unreachable or purge failed",
        ) from exc
    finally:
        await rabbitmq.close()

    admin_id = current_admin.get("sub", "unknown")
    logger.info("🗑️ DLQ purged", queue=queue, messages_purged=messages_purged, admin_id=admin_id)
    if _pool is not None:
        await record_audit_entry(
            pool=_pool, admin_id=current_admin["sub"], action="dlq.purge", target=queue, details={"purged_count": messages_purged}
        )

    return JSONResponse(
        content=DlqPurgeResponse(queue=queue, messages_purged=messages_purged).model_dump(),
    )


# ---------------------------------------------------------------------------
# DLQ replay
# ---------------------------------------------------------------------------


async def _replay_messages(channel: Any, source: Any, work_queue: str, limit: int, progress: list[int]) -> None:
    """Move up to ``limit`` dead letters back to ``work_queue``, losing none.

    Each message is fetched unacknowledged, republished with a publisher confirm and only then
    acknowledged. A failure at any step leaves it in the dead-letter queue (it may be delivered
    twice, never zero times). Broker-set ``x-*`` headers (``x-death`` and the delivery counters)
    are dropped so the retry count starts over; application headers and properties are kept.
    """
    while progress[0] < limit:
        message = await source.get(no_ack=False, fail=False)
        if message is None:
            break
        try:
            headers = {k: v for k, v in (message.headers or {}).items() if not str(k).startswith("x-")}
            confirmation = await channel.default_exchange.publish(
                aio_pika.Message(
                    body=message.body,
                    headers=headers,
                    content_type=message.content_type,
                    content_encoding=message.content_encoding,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    message_id=message.message_id,
                    correlation_id=message.correlation_id,
                    timestamp=message.timestamp,
                    type=message.type,
                    app_id=message.app_id,
                ),
                routing_key=work_queue,
                mandatory=True,
            )
            if getattr(confirmation, "delivery", None) is not None:
                # a mandatory publish the broker returned is confirmed but unroutable; it is not a replay
                raise RuntimeError(f"Replay of a dead letter was unroutable to {work_queue}")
        except BaseException:
            try:
                await message.nack(requeue=True)
            except Exception:  # the channel is already gone; closing it requeues the message
                logger.warning("⚠️ DLQ replay could not nack after a failed republish", queue=work_queue)
            raise
        await message.ack()
        progress[0] += 1


@router.post("/api/admin/dlq/replay/{queue}", response_model=DlqReplayResponse)
async def replay_dlq(
    queue: str,
    current_admin: Annotated[dict[str, Any], Depends(require_admin)],
    limit: Annotated[int, Query(ge=1, le=_DLQ_REPLAY_MAX_LIMIT)] = _DLQ_REPLAY_MAX_LIMIT,
) -> JSONResponse:
    """Replay a dead-letter queue's messages onto its work queue, with publisher confirms."""
    if _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    if queue not in _VALID_DLQ_NAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown DLQ: {queue}")

    work_queue = queue.removesuffix(_DLQ_SUFFIX)
    progress = [0]
    remaining: int | None = None  # None until the DLQ depth is read; a failure before that leaves it unknown
    failed = False
    missing_work_queue = False
    rabbitmq = AsyncResilientRabbitMQ(_config.rabbitmq_url, max_retries=1)
    try:
        async with asyncio.timeout(_DLQ_REPLAY_TIMEOUT_SECONDS):
            connection = await rabbitmq.connect()
            channel = await connection.channel(publisher_confirms=True)
            try:
                await channel.get_queue(work_queue, ensure=True)
            except ChannelNotFoundEntity:
                missing_work_queue = True
            else:
                source = await channel.get_queue(queue, ensure=True)
                try:
                    await _replay_messages(channel, source, work_queue, limit, progress)
                finally:
                    # a failed replay left its message in the DLQ; count what is still there
                    # aio-pika's robust channel caches queues, so re-issue the passive declare for a live count
                    remaining = None if channel.is_closed else (await source.declare()).message_count or 0
    except Exception:  # the shared client wraps connect failures in a bare Exception
        failed = True
    finally:
        await rabbitmq.close()

    replayed = progress[0]
    admin_id = current_admin.get("sub", "unknown")
    if missing_work_queue:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Work queue does not exist: {work_queue}")
    logger.info("♻️ DLQ replayed", queue=queue, replayed=replayed, remaining=remaining, failed=failed, admin_id=admin_id)
    if _pool is not None:
        await record_audit_entry(
            pool=_pool,
            admin_id=current_admin["sub"],
            action="dlq.replay",
            target=queue,
            details={"replayed_count": replayed, "remaining": remaining, "limit": limit, "failed": failed},
        )
    if failed or remaining is None:  # a replay that finished without a readable depth is also unknown, not empty
        # the partial count rides in the body so the console reads it without parsing the detail text
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "detail": f"RabbitMQ unreachable or replay failed after {replayed} replayed; unreplayed messages remain in the DLQ",
                "replayed": replayed,
                "remaining": remaining,  # null: the DLQ depth was not read, so it is unknown rather than empty
            },
        )

    return JSONResponse(content=DlqReplayResponse(queue=queue, replayed=replayed, remaining=remaining).model_dump())


# ---------------------------------------------------------------------------
# Phase 4 — Audit Log
# ---------------------------------------------------------------------------


@router.get("/api/admin/audit-log")
async def list_audit_log(
    _admin: Annotated[dict[str, Any], Depends(require_admin)],
    page: int = 1,
    page_size: int = 50,
    action: str | None = None,
    admin_id: str | None = Query(None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
) -> JSONResponse:
    """Paginated admin audit log (last 90 days by default)."""
    if _pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)

    data = await get_audit_log(_pool, page=page, page_size=page_size, action_filter=action, admin_id_filter=admin_id)
    entries = [AuditLogEntry(**e) for e in data["entries"]]
    response = AuditLogResponse(entries=entries, total=data["total"], page=data["page"], page_size=data["page_size"])
    return JSONResponse(content=response.model_dump(mode="json"))
