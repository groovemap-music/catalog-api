"""Auth router — register, login, logout, current-user, password reset, and 2FA endpoints."""

import json
import secrets
from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from common.query_debug import execute_sql
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row
from slowapi.util import get_remote_address
from valkey.exceptions import ValkeyError

from api import login_throttle
from api.admin_auth import longest_token_lifetime_seconds
from api.auth import (
    _DUMMY_HASH,
    CREDENTIAL_CLAIM,
    REVOKE_APP_TOKENS_SQL,
    SET_PASSWORD_SQL,
    create_challenge_token,
    credential_timestamp,
    credential_version,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    get_totp_encryption_key,
    hash_password,
    hash_recovery_code,
    password_changed_key,
    password_changed_marker_value,
    rehash_if_outdated,
    verify_password,
)
from api.config import ApiConfig
from api.dependencies import JwtKind, validate_token
from api.limiter import limiter
from api.models import (
    ChangePasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetConfirmModel,
    ResetRequestModel,
    TwoFactorCodeModel,
    TwoFactorDisableModel,
    TwoFactorRecoveryModel,
    TwoFactorSetupResponse,
    TwoFactorVerifyModel,
)
from api.totp_lockout import check_totp_code, reset_totp_failures
from api.totp_replay import accept_totp_code, forget_totp_steps
from api.valkey_errors import VALKEY_UNAVAILABLE_ERRORS, valkey_write_guard, valkey_write_unavailable
from api.valkey_keys import REVOKED_FALLBACK_TTL_SECONDS, valkey_key


logger = structlog.get_logger(__name__)

router = APIRouter()

_LOGIN_UNAVAILABLE_DETAIL = "Sign-in is temporarily unavailable; please try again shortly"
_LOGOUT_UNAVAILABLE_DETAIL = "Logout could not be completed and your session is still active; please try again shortly"

# Module-level state (set via configure())
_pool: Any = None
_valkey: Any = None
_config: ApiConfig | None = None
_get_current_user_fn: Any = None
_create_access_token_fn: Any = None
_notification_channel: Any = None

ALERT_LOGIN_SESSION_UNVERIFIABLE = "login_session_unverifiable"

_security = HTTPBearer()


def configure(
    pool: Any,
    valkey: Any,
    config: ApiConfig,
    get_current_user: Any,
    create_access_token: Any,
    *,
    notification_channel: Any = None,
) -> None:
    """Initialise module state — called once during app lifespan startup."""
    global _pool, _valkey, _config, _get_current_user_fn, _create_access_token_fn, _notification_channel
    _pool = pool
    _valkey = valkey
    _config = config
    _get_current_user_fn = get_current_user
    _create_access_token_fn = create_access_token
    _notification_channel = notification_channel


async def _require_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(_security)],
) -> dict[str, Any]:
    """Validate JWT and return user payload."""
    if _get_current_user_fn is None:
        raise HTTPException(status_code=503, detail="Service not ready")
    result: dict[str, Any] = await _get_current_user_fn(credentials)
    return result


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------


@router.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
@limiter.limit("3/minute")
async def register(request: Request, body: RegisterRequest) -> JSONResponse:  # noqa: ARG001
    """Register a new user account."""
    if _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    if not _config.registration_enabled:
        logger.info("📋 Registration refused: REGISTRATION_ENABLED is off")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is disabled on this server",
        )

    if _pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    hashed_password = await hash_password(body.password)

    try:
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await execute_sql(
                cur,
                """
                    INSERT INTO users (email, hashed_password)
                    VALUES (%s, %s)
                    RETURNING id, email, is_active, created_at
                    """,
                (body.email, hashed_password),
            )
            row = await cur.fetchone()
    except Exception as exc:
        exc_str = str(exc).lower()
        if "unique" in exc_str or "duplicate" in exc_str:
            # L1: Return same response for duplicate email to prevent user enumeration
            logger.info("📋 Registration attempt for existing email (blind)")
            return JSONResponse(
                content={"message": "Registration processed"},
                status_code=status.HTTP_201_CREATED,
            )
        logger.error("❌ Registration failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registration failed",
        ) from exc

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registration failed",
        )

    logger.info("✅ User registered", user_id=str(row["id"]))
    return JSONResponse(
        content={"message": "Registration processed"},
        status_code=status.HTTP_201_CREATED,
    )


_SIGN_IN_RACED_DETAIL = "The account's password or status changed while you were signing in; please sign in again"


async def _issue_access_token(user_id: str, email: str, issued_at: float | None, *, address: str, credential: Any) -> tuple[str, int]:
    """Mint an access token and prove it will be accepted before handing it out.

    Once it will be, ``address`` is remembered as one the account signs in from (``api.login_throttle``): only
    a finished sign-in, second factor included, exempts an address from the account-wide lock.

    ``credential`` is the ``password_changed_at`` the sign-in read (``api.auth.credential_version``), which the
    token carries so that every request can tell whether the password changed since.

    Every request checks a token's revocation state in Valkey (``validate_token``), and refuses when it
    cannot. With Valkey unreachable, sign-in used to answer 200 with a token that every later request
    rejected (gm-catalog-api-j33m). The new token now goes through the same check first: if Valkey cannot
    answer, sign-in is a 503 and no token leaves.

    A token refused here was revoked while this sign-in ran: a password change (or a deactivation)
    committed between the moment the password was read and now. The password the caller sent may well
    be the new one, so "invalidated by password change" would tell them their new password does not
    work (gm-catalog-api-l620). They are told to sign in again instead: a 503 with ``Retry-After: 1``, after
    which the old password gets the ordinary 401 and the new one a token.
    """
    if _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    access_token, expires_in = _create_access_token_fn(
        user_id, email, issued_at=issued_at, credential=credential if isinstance(credential, int) else None
    )
    try:
        await validate_token(access_token, _config.jwt_secret_key, _valkey)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_401_UNAUTHORIZED:
            raise
        logger.info("🔄 Sign-in raced a credential change; asking the client to sign in again", user_id=user_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_SIGN_IN_RACED_DETAIL,
            headers={"Retry-After": "1"},
        ) from exc
    except VALKEY_UNAVAILABLE_ERRORS as exc:
        raise valkey_write_unavailable(
            exc,
            operation="login_session_check",
            detail=_LOGIN_UNAVAILABLE_DETAIL,
            alert=ALERT_LOGIN_SESSION_UNVERIFIABLE,
            event="❌ Valkey cannot verify sessions; refusing to issue a token it would reject",
            user_id=user_id,
        ) from exc
    await login_throttle.remember_address(_valkey, user_id, address, issued_at)
    return access_token, expires_in


@router.post("/api/auth/login")
@limiter.limit("5/minute")
async def login(request: Request, body: LoginRequest) -> JSONResponse:
    """Authenticate and receive a JWT access token."""
    if _pool is None or _config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    # Stamped BEFORE the password is read, and used as the `iat` of whatever
    # credential this login mints. The password check is deliberately slow
    # (PBKDF2, 600k iterations, on the hashing pool); a password change committing inside that window
    # must invalidate this login, which the `iat <= password_changed` predicate
    # can only see if `iat` predates the marker.
    credential_issued_at = credential_timestamp()

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT id, email, hashed_password, is_active, totp_enabled, password_changed_at FROM users WHERE email = %s",
            (body.email,),
        )
        user = await cur.fetchone()

    # Backoff per account and client address, plus account-wide for addresses the account never signed in from,
    # before any hashing work. Keyed on the submitted email, so an unknown account is answered exactly like a
    # real one. The address is the proxy-trusted one (api/login_throttle.py).
    address = login_throttle.client_address(request)
    counted_account = await login_throttle.reserve_attempt(_valkey, body.email, address, str(user["id"]) if user else None)

    # H4: Constant-time check to prevent user enumeration via timing
    if user is None:
        await verify_password(body.password, _DUMMY_HASH)  # consume same time as real verify
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    password_ok = await verify_password(body.password, user["hashed_password"])
    if not password_ok or not user["is_active"]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await login_throttle.record_success(_valkey, body.email, address, counted_account=counted_account)
    await rehash_if_outdated(_pool, str(user["id"]), body.password, user["hashed_password"])

    # If TOTP 2FA is enabled, return a challenge instead of an access token
    if user.get("totp_enabled"):
        if _valkey is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service not ready (Valkey required for 2FA)",
            )
        jti = secrets.token_hex(16)
        challenge = create_challenge_token(
            str(user["id"]),
            user["email"],
            _config.jwt_secret_key,
            issued_at=credential_issued_at,
            jti=jti,
            credential=credential_version(user.get("password_changed_at")),
        )
        # Store challenge JTI in Valkey with 5 min TTL. Without it the
        # challenge can never be verified, so a rejected write is a 503 —
        # nothing was issued and the user simply signs in again.
        with valkey_write_guard(operation="login_2fa_challenge", detail=_LOGIN_UNAVAILABLE_DETAIL, user_id=str(user["id"])):
            await _valkey.setex(valkey_key(f"2fa_challenge:{jti}"), 300, str(user["id"]))
        return JSONResponse(
            content={
                "requires_2fa": True,
                "challenge_token": challenge,
                "message": "TOTP verification required",
            }
        )

    access_token, expires_in = await _issue_access_token(
        str(user["id"]), user["email"], credential_issued_at, address=address, credential=credential_version(user.get("password_changed_at"))
    )
    logger.info("✅ User logged in", user_id=str(user["id"]))

    return JSONResponse(
        content={
            "access_token": access_token,
            "token_type": "bearer",  # nosec B105
            "expires_in": expires_in,
        }
    )


@router.post("/api/auth/logout")
async def logout(
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
) -> JSONResponse:
    """Logout and revoke the current JWT token."""
    if _valkey:
        jti: str | None = current_user.get("jti")
        exp: int | None = current_user.get("exp")
        if jti:
            now = int(datetime.now(UTC).timestamp())
            ttl = max((exp - now), 60) if exp else REVOKED_FALLBACK_TTL_SECONDS
            # Fail loud: if the revocation is not stored the token stays valid,
            # so the client must not be told it was logged out.
            with valkey_write_guard(operation="logout", detail=_LOGOUT_UNAVAILABLE_DETAIL, user_id=current_user.get("sub")):
                await _valkey.setex(valkey_key(f"revoked:jti:{jti}"), ttl, "1")
    return JSONResponse(content={"logged_out": True})


@router.get("/api/auth/me")
async def get_me(
    request: Request,
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
) -> JSONResponse:
    """Get the current authenticated user's information.

    ``client_address`` is the address this service resolved for THIS request (``request.client.host`` after
    Uvicorn's proxy-header handling). Opened from two networks it shows whether every proxy in the chain is
    trusted, with a single account (docs/admin-guide.md). It goes only to the signed-in caller, is never
    logged or stored, and the response is marked ``no-store``.
    """
    if _pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready",
        )

    user_id = current_user.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT id, email, is_active, created_at, totp_enabled FROM users WHERE id = %s::uuid",
            (user_id,),
        )
        user = await cur.fetchone()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    return JSONResponse(
        content={
            "id": str(user["id"]),
            "email": user["email"],
            "is_active": user["is_active"],
            "created_at": user["created_at"].isoformat(),
            "totp_enabled": bool(user.get("totp_enabled", False)),
            "client_address": get_remote_address(request),
        },
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Password reset endpoints
# ---------------------------------------------------------------------------


_RESET_TOKEN_TTL_SECONDS = 900  # 15 min
_RESET_EMAIL_UNAVAILABLE_DETAIL = "Password reset email is not available on this server; ask the server operator to reset your password"


async def _process_reset_request(user: dict[str, Any] | None) -> None:
    """Mint the reset token, write it to Valkey, and send the email — OFF the request path.

    Scheduled unconditionally by the caller (whether or not the account
    exists) and only does real work when ``user`` is truthy. This means the
    HTTP response for reset-request returns after nothing but the initial
    SELECT on both branches, so response timing carries no signal about
    account existence — the Valkey `setex` and the outbound Resend HTTP call
    (the actual timing oracle) both happen after the client already has the
    response.

    Because the client has already been told "a reset link has been sent",
    nothing raised here can reach the user. A failure (e.g. Valkey rejecting
    the token write with OOM under ``noeviction``) would otherwise surface only
    as Starlette's generic background-task traceback, so every failure is
    logged here at error level under one stable event name
    (``password_reset_request_failed``) with the failing stage, so it can be
    alerted on (gm-catalog-api-yf7b).
    """
    if not user or _valkey is None or _config is None or _notification_channel is None:
        return
    user_id = str(user["id"])
    stage = "store_reset_token"
    try:
        token = secrets.token_urlsafe(32)
        await _valkey.setex(
            valkey_key(f"reset:{token}"),
            _RESET_TOKEN_TTL_SECONDS,
            json.dumps({"user_id": user_id, "email": user["email"]}),
        )
        # Must be absolute: this link is emailed, and a mail client has no base
        # URL to resolve a relative href against.
        reset_url = f"{_config.app_base_url}/?reset_token={token}"
        stage = "send_reset_email"
        await _notification_channel.send_password_reset(user["email"], reset_url)
    except Exception as exc:
        logger.error(
            "❌ Password reset request failed; user was told a link was sent but none will arrive",
            alert="password_reset_request_failed",
            stage=stage,
            user_id=user_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )


_CREDENTIAL_CHANGE_UNAVAILABLE_DETAIL = (
    "Password could not be changed right now because session revocation is unavailable; nothing was changed, please try again shortly"
)


async def _write_password_changed_marker(user_id: str) -> None:
    """Stamp ``password_changed:{user_id}`` with the current time, to the microsecond.

    Every JWT with ``iat <= marker`` is rejected by ``token_revocation_reason``.
    """
    if _valkey is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    await _valkey.setex(
        password_changed_key(user_id),
        longest_token_lifetime_seconds(_config.jwt_expire_minutes),
        password_changed_marker_value(credential_timestamp()),
    )


async def _commit_password_change(user_id: str, hashed_password: str, *, operation: str, address: str, reset_token_key: str | None = None) -> None:
    """Change the password, revoke app tokens and invalidate sessions — all or nothing.

    The ``password_changed`` marker used to be written AFTER the Postgres
    change committed, so a rejected Valkey write (OOM under ``noeviction``)
    left the password changed, the reset token burned and every previously
    issued session still valid (gm-catalog-api-yf7b). Ordering is now:

    1. inside ONE Postgres transaction: update the password + revoke app tokens
       (row lock held, nothing visible yet);
    2. write the marker — if Valkey rejects it, raise 503 so the transaction
       rolls back: the password is unchanged and (for a reset) the token was
       never consumed, so the user can simply retry;
    3. for a reset, atomically consume the token with GETDEL (never rejected
       for memory) — losing a concurrent race rolls back with 400;
    4. commit;
    5. best-effort re-stamp the marker with a post-commit timestamp. Step 2's
       marker already invalidates every pre-existing session; the re-stamp only
       closes the commit-latency window in which a login could read the OLD
       hash with an ``iat`` one second past the first stamp. Its failure is
       logged, not raised — the change is committed and sessions are revoked.

    If the commit itself fails after step 2, sessions are invalidated without a
    password change — the fail-safe direction (users sign in again).

    The account's known sign-in addresses (``api.login_throttle``) are forgotten with the old password, and
    then ``address``, the caller's, is remembered: they have just proven the current password (change) or
    control of the mailbox (reset), and without it a stranger holding the account-wide sign-in lock would
    keep the owner out of the password they just set. The account-wide failure count is left as it is, so
    the change hands a stranger no fresh allowance.
    """
    if _pool is None or _valkey is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    async with _pool.connection() as conn:
        await conn.set_autocommit(False)
        async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await execute_sql(cur, SET_PASSWORD_SQL, (hashed_password, user_id))
            # Bulk-revoke third-party app tokens too. password_changed:{user_id} only
            # gates JWT validation and TTLs out after the longest token lifetime, so it can
            # never durably revoke app tokens (which carry no expiry by design) —
            # revoking the rows themselves is the only correct fix.
            await execute_sql(cur, REVOKE_APP_TOKENS_SQL, (user_id,))
            with valkey_write_guard(
                operation=operation,
                detail=_CREDENTIAL_CHANGE_UNAVAILABLE_DETAIL,
                alert="password_changed_marker_write_failed",
                event="❌ Session-revocation marker write rejected; password change rolled back",
                user_id=user_id,
            ):
                await _write_password_changed_marker(user_id)
                # Addresses that signed in with the old password are strangers to the new one (api/login_throttle.py).
                await _valkey.delete(login_throttle.known_key(user_id))
            # Atomically consume the token to prevent concurrent reuse (TOCTOU).
            if reset_token_key is not None and not await _valkey.getdel(reset_token_key):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset token")

    try:
        await _write_password_changed_marker(user_id)
        # A sign-in that read the old hash during the commit may have remembered its address again.
        await _valkey.delete(login_throttle.known_key(user_id))
    except ValkeyError as exc:
        logger.warning(
            "⚠️ Post-commit password_changed re-stamp failed; pre-commit marker still revokes prior sessions",
            operation=operation,
            user_id=user_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
    # Stamped after the re-stamp, so the remember script's password_changed gate lets it through.
    await login_throttle.remember_address(_valkey, user_id, address, credential_timestamp())


@router.post("/api/auth/reset-request")
@limiter.limit("3/minute")
async def reset_request(request: Request, body: ResetRequestModel, background_tasks: BackgroundTasks) -> JSONResponse:  # noqa: ARG001
    """Request a password reset. Same response whether email exists or not."""
    if _pool is None or _valkey is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    if _notification_channel is None:
        # No mail transport: nothing can be delivered, so do not mint a token or
        # claim a link was sent. Decided before any account lookup, so the answer
        # is identical for every email and reveals nothing about which exist.
        logger.error(
            "❌ Password reset requested but email is not configured (RESEND_API_KEY unset); nothing was sent",
            alert="password_reset_email_unconfigured",
        )
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_RESET_EMAIL_UNAVAILABLE_DETAIL)

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(cur, "SELECT id, email FROM users WHERE email = %s", (body.email,))
        user = await cur.fetchone()

    # Scheduled on BOTH branches — see _process_reset_request docstring.
    background_tasks.add_task(_process_reset_request, user)

    return JSONResponse(content={"message": "If an account exists for that email, a reset link has been sent"})


@router.post("/api/auth/reset-confirm")
@limiter.limit("5/minute")
async def reset_confirm(request: Request, body: ResetConfirmModel) -> JSONResponse:
    """Confirm a password reset with a valid token and new password."""
    if _pool is None or _valkey is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    # Read (do NOT consume) the token: it is consumed with GETDEL only once the
    # session-revocation marker is safely written, so a rejected marker write
    # leaves the token usable for a retry (see _commit_password_change).
    token_key = valkey_key(f"reset:{body.token}")
    raw = await _valkey.get(token_key)
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset token")

    token_data = json.loads(raw)
    user_id = token_data["user_id"]
    hashed_password = await hash_password(body.new_password)

    await _commit_password_change(
        user_id, hashed_password, operation="reset_confirm", address=login_throttle.client_address(request), reset_token_key=token_key
    )

    logger.info("✅ Password reset completed", user_id=user_id)
    return JSONResponse(content={"message": "Password has been reset"})


@router.post("/api/auth/change-password")
@limiter.limit("5/minute")
async def change_password(
    request: Request,
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
    body: ChangePasswordRequest,
) -> JSONResponse:
    """Change password for the currently authenticated user."""
    if _pool is None or _valkey is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    user_id = current_user.get("sub")

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT hashed_password FROM users WHERE id = %s::uuid",
            (user_id,),
        )
        user = await cur.fetchone()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not await verify_password(body.current_password, user["hashed_password"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect current password")

    hashed_password = await hash_password(body.new_password)

    # Same all-or-nothing ordering as reset-confirm (see _commit_password_change).
    await _commit_password_change(str(user_id), hashed_password, operation="change_password", address=login_throttle.client_address(request))

    logger.info("✅ Password changed", user_id=user_id)
    return JSONResponse(content={"message": "Password has been changed"})


# ---------------------------------------------------------------------------
# Two-Factor Authentication (2FA) endpoints
# ---------------------------------------------------------------------------


@router.post("/api/auth/2fa/setup")
async def twofa_setup(
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
) -> JSONResponse:
    """Set up TOTP 2FA for the current user — returns secret, QR URI, and recovery codes."""
    if _pool is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    totp_key = get_totp_encryption_key(_config.encryption_master_key)
    if not totp_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Encryption not configured")

    user_id = current_user.get("sub")
    email = current_user.get("email", "")

    # Refuse to overwrite a LIVE 2FA configuration. When totp_enabled is already
    # TRUE, regenerating totp_secret / totp_recovery_codes would silently orphan
    # the user's authenticator app and printed recovery codes while login still
    # demands 2FA — a permanent lockout. Require an explicit disable first
    # (mirrors the totp_enabled guard in twofa_disable).
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT totp_enabled FROM users WHERE id = %s::uuid",
            (user_id,),
        )
        existing = await cur.fetchone()

    if existing and existing.get("totp_enabled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA is already enabled — disable it first before setting up again",
        )

    # Generate TOTP secret and encrypt it
    secret = generate_totp_secret()
    encrypted_secret = encrypt_totp_secret(secret, totp_key)

    # Generate recovery codes
    plaintext_codes, hashed_codes = generate_recovery_codes()

    # Store encrypted secret and hashed recovery codes (but do NOT enable TOTP yet).
    # Guarded WHERE totp_enabled IS NOT TRUE so a concurrent enable cannot be raced.
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            """
            UPDATE users
            SET totp_secret = %s, totp_recovery_codes = %s, updated_at = NOW()
            WHERE id = %s::uuid AND totp_enabled IS NOT TRUE
            """,
            (encrypted_secret, json.dumps(hashed_codes), user_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="2FA is already enabled — disable it first before setting up again",
            )

    # A new secret starts a fresh step history. Without this, re-enabling within ~90 s of a disable
    # would refuse the new secret's first code as "older" than the old secret's last one. Safe because
    # the guarded UPDATE above only matched with 2FA off, so no live secret's codes are re-admitted.
    await forget_totp_steps(_valkey, str(user_id))

    otpauth_uri = f"otpauth://totp/GrooveMap:{email}?secret={secret}&issuer=GrooveMap"

    logger.info("🔐 2FA setup initiated", user_id=user_id)
    return JSONResponse(
        content=TwoFactorSetupResponse(
            secret=secret,
            otpauth_uri=otpauth_uri,
            recovery_codes=plaintext_codes,
        ).model_dump()
    )


@router.post("/api/auth/2fa/confirm")
async def twofa_confirm(
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
    body: TwoFactorCodeModel,
) -> JSONResponse:
    """Confirm 2FA setup by verifying a TOTP code — enables TOTP on the account."""
    if _pool is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    totp_key = get_totp_encryption_key(_config.encryption_master_key)
    if not totp_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Encryption not configured")

    user_id = current_user.get("sub")

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT totp_secret FROM users WHERE id = %s::uuid",
            (user_id,),
        )
        row = await cur.fetchone()

    if not row or not row.get("totp_secret"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="2FA not set up — call /api/auth/2fa/setup first")

    # Accepting the code claims its time step (api/totp_replay.py): a replayed code is refused like a wrong one.
    secret = decrypt_totp_secret(row["totp_secret"], totp_key)
    if not await accept_totp_code(_valkey, str(user_id), secret, body.code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid TOTP code")

    # Enable TOTP — guarded on the EXACT secret whose code was just verified
    # (bound as `row["totp_secret"]`, read above), not a blind write. Without
    # this guard, a concurrent twofa_disable committing between our SELECT and
    # this UPDATE would land as totp_enabled=TRUE with totp_secret/
    # totp_recovery_codes NULLed — login demands 2FA but neither twofa_verify
    # nor twofa_recovery can ever satisfy it, a permanent lockout.
    # rowcount 0 means the setup state changed
    # underneath us (disabled, or re-setup with a new secret) — treat that as
    # a conflict rather than silently reporting success.
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "UPDATE users SET totp_enabled = TRUE, updated_at = NOW() WHERE id = %s::uuid AND totp_secret = %s",
            (user_id, row["totp_secret"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="2FA setup state changed — restart 2FA setup",
            )

    logger.info("✅ 2FA enabled", user_id=user_id)
    return JSONResponse(content={"message": "2FA has been enabled"})


@router.post("/api/auth/2fa/verify")
@limiter.limit("10/minute")
async def twofa_verify(request: Request, body: TwoFactorVerifyModel) -> JSONResponse:
    """Verify a TOTP code during login using a challenge token."""
    if _pool is None or _config is None or _valkey is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    payload = await validate_token(body.challenge_token, _config.jwt_secret_key, _valkey, kind=JwtKind.TWO_FACTOR_CHALLENGE)

    jti = payload.get("jti")
    if not jti:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid challenge token")

    # Verify challenge exists (without consuming) before checking lockout,
    # so locked-out users don't waste their challenge token.
    challenge_key = valkey_key(f"2fa_challenge:{jti}")
    challenge_data = await _valkey.get(challenge_key)
    if not challenge_data:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Challenge expired or already used")

    user_id = payload["sub"]
    email = payload.get("email", "")

    # The shared gate (api/totp_lockout.py) holds the row lock across the lockout
    # check and the failed-attempt increment, and commits before we raise. The
    # challenge is intentionally NOT consumed until AFTER a successful
    # verification (below): consuming it first would burn the challenge on a
    # single mistyped digit, forcing a full re-login for every typo. A correct
    # code is also accepted only once: the gate claims its time step, so the same
    # code sent with a second challenge token is refused like a wrong code.
    check = await check_totp_code(_pool, _valkey, user_id, body.code, _config.encryption_master_key)
    if check.failure_reason == "totp_invalid":
        logger.warning("⚠️ Failed 2FA attempt", user_id=user_id, attempts=check.failed_attempts)
    check.raise_for_failure()

    # Success — consume the challenge NOW (only after a correct code) to prevent
    # replay. getdel is atomic, so concurrent requests replaying the same valid
    # challenge race here and exactly one wins; the loser gets None -> 401.
    consumed = await _valkey.getdel(challenge_key)
    if not consumed:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Challenge expired or already used")

    await reset_totp_failures(_pool, user_id)

    # Issue access token, stamped with the CHALLENGE's iat: the credential this
    # token derives from is the password proven at login, so a password change
    # after that moment must invalidate it too.
    access_token, expires_in = await _issue_access_token(
        user_id, email, payload.get("iat"), address=login_throttle.client_address(request), credential=payload.get(CREDENTIAL_CLAIM)
    )
    logger.info("✅ 2FA verification successful", user_id=user_id)
    return JSONResponse(
        content={
            "access_token": access_token,
            "token_type": "bearer",  # nosec B105
            "expires_in": expires_in,
        }
    )


@router.post("/api/auth/2fa/recovery")
@limiter.limit("5/minute")
async def twofa_recovery(request: Request, body: TwoFactorRecoveryModel) -> JSONResponse:
    """Use a recovery code to complete 2FA login."""
    if _pool is None or _config is None or _valkey is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    payload = await validate_token(body.challenge_token, _config.jwt_secret_key, _valkey, kind=JwtKind.TWO_FACTOR_CHALLENGE)

    jti = payload.get("jti")
    if not jti:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid challenge token")

    # Verify the challenge EXISTS (without consuming) before validating the code,
    # so a mistyped recovery code does not burn the challenge token. The challenge
    # is consumed only after the recovery code is successfully redeemed below.
    challenge_key = valkey_key(f"2fa_challenge:{jti}")
    challenge_data = await _valkey.get(challenge_key)
    if not challenge_data:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Challenge expired or already used")

    user_id = payload["sub"]
    email = payload.get("email", "")

    submitted_hash = hash_recovery_code(body.code)

    # Consume the recovery code ATOMICALLY in a single guarded statement. Recovery
    # codes are one-time by contract; a Python read-modify-write across two
    # autocommit round-trips loses updates under concurrency, letting a used code
    # be resurrected (last-writer-wins) or the same code be redeemed twice.
    #
    # `totp_recovery_codes ? %s` guards that the hash is still present, and
    # `totp_recovery_codes - %s` removes it in the same UPDATE. Under Postgres
    # row locking, concurrent redemptions serialize and the WHERE qual is
    # re-evaluated against the committed row, so only one redemption of a given
    # code can ever match (rowcount 1); the rest match nothing (rowcount 0).
    # Recovery is an equally strong proof of account control as a correct TOTP
    # code (password + a one-time recovery code), so its success path must
    # reset the failed-attempt/lockout columns exactly like twofa_verify's
    # success path does — folded into this same guarded UPDATE so it only
    # fires when the code actually matched. Without
    # this, stale lockout state from before the recovery login survives it
    # and can 429 a CORRECT TOTP code on the very next login.
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            """
            UPDATE users
            SET totp_recovery_codes = totp_recovery_codes - %s,
                totp_failed_attempts = 0,
                totp_locked_until = NULL,
                updated_at = NOW()
            WHERE id = %s::uuid
              AND totp_recovery_codes IS NOT NULL
              AND totp_recovery_codes ? %s
            RETURNING totp_recovery_codes
            """,
            (submitted_hash, user_id, submitted_hash),
        )
        updated = await cur.fetchone()

    if not updated:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid recovery code")

    remaining: list[str] = (
        json.loads(updated["totp_recovery_codes"]) if isinstance(updated["totp_recovery_codes"], str) else (updated["totp_recovery_codes"] or [])
    )

    # Recovery code redeemed — now consume the challenge so it cannot be replayed.
    # getdel is atomic, so concurrent requests replaying the same challenge
    # (with different recovery codes) race here and exactly one wins; the
    # loser must be rejected — mirrors twofa_verify's identical check.
    # The recovery code redeemed above is *not*
    # un-spent on this path; that's an accepted, bounded trade (same one
    # twofa_verify's loser already takes on its TOTP code).
    consumed = await _valkey.getdel(challenge_key)
    if not consumed:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Challenge expired or already used")

    # Issue access token, stamped with the CHALLENGE's iat (see twofa_verify).
    access_token, expires_in = await _issue_access_token(
        user_id, email, payload.get("iat"), address=login_throttle.client_address(request), credential=payload.get(CREDENTIAL_CLAIM)
    )
    logger.info("✅ 2FA recovery code used", user_id=user_id, remaining_codes=len(remaining))

    content: dict[str, Any] = {
        "access_token": access_token,
        "token_type": "bearer",  # nosec B105
        "expires_in": expires_in,
    }

    if len(remaining) == 0:
        content["warning"] = "This was your last recovery code. Please set up new recovery codes."

    return JSONResponse(content=content)


@router.post("/api/auth/2fa/disable")
async def twofa_disable(
    current_user: Annotated[dict[str, Any], Depends(_require_user)],
    body: TwoFactorDisableModel,
) -> JSONResponse:
    """Disable 2FA — requires both password and current TOTP code."""
    if _pool is None or _config is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")

    user_id = current_user.get("sub")

    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            "SELECT hashed_password, totp_secret, totp_enabled FROM users WHERE id = %s::uuid",
            (user_id,),
        )
        user = await cur.fetchone()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Verify password
    if not await verify_password(body.password, user["hashed_password"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect password")

    # Verify TOTP code
    if not user.get("totp_enabled") or not user.get("totp_secret"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="2FA is not enabled")

    totp_key = get_totp_encryption_key(_config.encryption_master_key)
    if not totp_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Encryption not configured")

    secret = decrypt_totp_secret(user["totp_secret"], totp_key)
    if not await accept_totp_code(_valkey, str(user_id), secret, body.code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid TOTP code")

    # Clear all TOTP fields
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(
            cur,
            """
            UPDATE users
            SET totp_secret = NULL, totp_enabled = FALSE, totp_recovery_codes = NULL,
                totp_failed_attempts = 0, totp_locked_until = NULL, updated_at = NOW()
            WHERE id = %s::uuid
            """,
            (user_id,),
        )

    logger.info("🔐 2FA disabled", user_id=user_id)
    return JSONResponse(content={"message": "2FA has been disabled"})
