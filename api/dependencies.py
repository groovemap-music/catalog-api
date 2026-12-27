"""Shared FastAPI dependency functions for API routers."""

import asyncio
import hmac
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row

from api.app_tokens import (
    TOKEN_PREFIX as _APP_TOKEN_PREFIX,
)
from api.app_tokens import (
    AppTokenAuth,  # noqa: F401  — re-exported for callers
    _background_tasks,
    _lookup_active_token,
    _touch_last_used_at,
    hash_token,
    require_app_token,  # noqa: F401  — re-exported for callers
)
from api.auth import (
    REASON_CREDENTIALS_CHANGED,
    REASON_REVOKED,
    decode_token,
    session_outlived_by_password_change,
    token_revocation_reason,
)


_security = HTTPBearer(auto_error=False)
_jwt_secret: str | None = None
_valkey: Any = None
_pool: Any = None


class JwtKind(StrEnum):
    """JWT purposes recognized by the shared validation boundary."""

    ACCESS = auto()
    ADMIN = auto()
    TWO_FACTOR_CHALLENGE = auto()


def configure(jwt_secret: str | None, valkey: Any = None, pool: Any = None) -> None:
    global _jwt_secret, _valkey, _pool
    _jwt_secret = jwt_secret
    _valkey = valkey
    _pool = pool


async def validate_token(
    token: str,
    jwt_secret: str | None,
    valkey: Any = None,
    *,
    kind: JwtKind = JwtKind.ACCESS,
    expose_admin_mismatch: bool = False,
) -> dict[str, Any]:
    """Decode a JWT and apply the complete policy for its intended use.

    This is the single JWT validation boundary. Callers may choose whether an
    access endpoint exposes the admin/user distinction, or adapt an error for
    optional authentication, but must not repeat signature, token-kind,
    subject, or revocation checks locally.
    """
    if jwt_secret is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Authentication not configured")

    try:
        payload = decode_token(token, jwt_secret)
    except ValueError as exc:
        detail = "Invalid or expired challenge token" if kind is JwtKind.TWO_FACTOR_CHALLENGE else "Invalid or expired token"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    actual_type = payload.get("type")
    if kind is JwtKind.ACCESS:
        # Access tokens are allowlisted by the absence of a type claim. Every
        # typed token is reserved for another purpose and denied by default.
        if actual_type == "admin" and expose_admin_mismatch:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin tokens cannot be used for user endpoints")
        if actual_type is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )
    else:
        expected_type = "admin" if kind is JwtKind.ADMIN else "2fa_challenge"
        if actual_type != expected_type:
            detail = "Admin access required" if kind is JwtKind.ADMIN else "Invalid challenge token type"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN if kind is JwtKind.ADMIN else status.HTTP_401_UNAUTHORIZED,
                detail=detail,
            )

    user_id = payload.get("sub")
    if not user_id:
        detail = "Invalid challenge token" if kind is JwtKind.TWO_FACTOR_CHALLENGE else "Invalid token"
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})

    reason = await token_revocation_reason(payload, valkey)
    if reason == REASON_REVOKED:
        detail = "Challenge invalidated by password change" if kind is JwtKind.TWO_FACTOR_CHALLENGE else "Token has been revoked"
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})
    if reason == REASON_CREDENTIALS_CHANGED:
        _raise_password_changed(kind)

    if kind is JwtKind.ACCESS:
        await _require_current_session(payload)
    return payload


_PASSWORD_CHANGED_DETAIL = "Token invalidated by password change (revoked)"  # noqa: S105 - a message, not a secret


def _raise_password_changed(kind: JwtKind) -> None:
    detail = "Challenge invalidated by password change" if kind is JwtKind.TWO_FACTOR_CHALLENGE else _PASSWORD_CHANGED_DETAIL
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})


_SELECT_ACCOUNT_STATE = "SELECT is_active, password_changed_at FROM users WHERE id = %s::uuid"


async def _require_current_session(payload: dict[str, Any]) -> None:
    """Refuse an access token whose account is gone, no longer active, or whose password changed since.

    The token proves who signed in and when, not that the account still stands. Erasure and
    deactivation both set ``is_active = false``; a token checked only against Valkey kept working
    after either, and its holder could still read, export and write new personal data (gm-catalog-api-l620).
    Reading the account here, at the one boundary every access token passes, ends every session the
    moment that row commits, however the account was switched off (the erasure route, or an operator's
    ``UPDATE`` by hand) and whichever process holds the session.

    The same read ends every session issued before a password change (``password_changed_at``, see
    ``api.auth.session_outlived_by_password_change``), wherever the change came from: no marker lifetime
    has to match this API's token lifetime, and no clock is compared with PostgreSQL's (gm-catalog-api-fps4).

    Admin tokens are checked by ``require_admin`` (``is_active``, ``is_admin`` and the password); a 2FA
    challenge becomes an access token only through this check. A database that cannot answer is never a
    pass: its error reaches the app's dependency-outage handler (api/dependency_errors.py), a 503.
    """
    if _pool is None:
        return
    user_id = str(payload["sub"])
    try:
        UUID(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token", headers={"WWW-Authenticate": "Bearer"}) from exc
    async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_SELECT_ACCOUNT_STATE, (user_id,))
        row = await cur.fetchone()
    if row is None or not row.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is not active",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if session_outlived_by_password_change(payload, row.get("password_changed_at")):
        _raise_password_changed(JwtKind.ACCESS)


def rate_limit_subject(token: str) -> str | None:
    """The subject of a correctly signed, unexpired access token, for the rate limiter's key; else ``None``.

    Signature and expiry only (no revocation lookup, no I/O): the limiter keys a bucket with it and grants
    no access, so a revoked but signed token merely shares its real owner's bucket.
    """
    if _jwt_secret is None:
        return None
    try:
        payload = decode_token(token, _jwt_secret)
    except ValueError, UnicodeError:
        return None
    if payload.get("type") is not None:
        return None
    subject = payload.get("sub")
    return str(subject) if subject else None


async def get_optional_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> dict[str, Any] | None:
    if credentials is None or _jwt_secret is None:
        return None
    try:
        return await validate_token(credentials.credentials, _jwt_secret, _valkey)
    except HTTPException:
        return None


async def require_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> dict[str, Any]:
    if _jwt_secret is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Personalized endpoints not enabled")
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
    return await validate_token(credentials.credentials, _jwt_secret, _valkey, expose_admin_mismatch=True)


@dataclass(frozen=True, slots=True)
class UnifiedAuth:
    """Resolved authentication context — populated by either JWT or app-token path.

    Endpoints that accept both first-party and third-party tokens consume this
    so they don't need to branch on auth path in the handler body.
    """

    user_id: str
    via: Literal["jwt", "app_token"]
    token_id: str | None  # set only when via == "app_token"
    scopes: list[str]  # empty for JWT (no scope vocabulary on first-party auth)


def is_app_token(credential: str) -> bool:
    """Whether a Bearer credential is an app token (the ``dscg_`` prefix), rather than a JWT."""
    return credential.startswith(_APP_TOKEN_PREFIX)


async def authenticate_app_token(
    raw_token: str,
    required_scopes: list[str],
    *,
    missing_scope_status: int = status.HTTP_403_FORBIDDEN,
) -> UnifiedAuth:
    """Resolve an app token to its owner, or raise ``HTTPException``.

    An unknown, revoked or deactivated-owner token is always 401. A token that lacks a required scope is
    ``missing_scope_status`` (403 by default; the NLQ route answers 401, which the mcp-server contract pins).
    """
    token_hash = hash_token(raw_token)
    row = await _lookup_active_token(token_hash)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked app token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Defense in depth: mirrors require_app_token's check against the
    # row's own persisted token_hash, so the two app-token entry
    # points stay in lockstep instead of silently diverging.
    if not hmac.compare_digest(row["token_hash"], token_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid app token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    granted = list(row.get("scope") or [])
    missing = [s for s in required_scopes if s not in granted]
    if missing:
        raise HTTPException(
            status_code=missing_scope_status,
            detail=f"App token missing required scope(s): {', '.join(missing)}",
            headers={"WWW-Authenticate": "Bearer"} if missing_scope_status == status.HTTP_401_UNAUTHORIZED else None,
        )
    # Fire-and-forget last_used_at bookkeeping — mirrors require_app_token
    # so tokens authenticated through the unified path are also audited.
    # A slow PG round trip never blocks the request; the reference is held
    # in _background_tasks so the loop does not GC the coroutine mid-flight.
    task = asyncio.create_task(_touch_last_used_at(str(row["id"])))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return UnifiedAuth(
        user_id=str(row["user_id"]),
        via="app_token",
        token_id=str(row["id"]),
        scopes=granted,
    )


def require_user_or_app_token(scopes: list[str]) -> Any:
    """Dependency factory that accepts EITHER a first-party JWT OR an app token.

    Used by endpoints exposed to third-party apps (GRUVAX, MCP) where the same
    behavior should be reachable via the user's own login session OR via a
    delegated, scoped app token.

    Routing rule: if the Bearer credential starts with the app-token prefix
    (`dscg_`), it goes through app-token auth + scope check. Otherwise it goes
    through the existing `require_user` flow. This keeps the JWT path
    1:1 with the existing behavior — no surprise drift for existing clients.

    Returns a `UnifiedAuth` so the handler reads `auth.user_id` regardless of path.
    """
    required_scopes = list(scopes)

    async def dependency(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
    ) -> UnifiedAuth:
        # ─── App-token path ─────────────────────────────────────────────────
        # Only routes here when the caller explicitly presents an app token.
        # No credentials, JWT, or anything else falls through to require_user
        # so the JWT path's 503/401 ordering and revocation checks are preserved
        # byte-for-byte for existing clients.
        if credentials is not None and credentials.credentials.startswith(_APP_TOKEN_PREFIX):
            return await authenticate_app_token(credentials.credentials, required_scopes)

        # ─── JWT path ───────────────────────────────────────────────────────
        # Delegated entirely to require_user so behavior is identical to before:
        # _jwt_secret is None → 503; missing credentials → 401; invalid → 401;
        # admin token → 403; jti / password-changed revocation → 401.
        payload = await require_user(credentials)
        user_id_value = payload.get("sub")
        if not user_id_value:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return UnifiedAuth(
            user_id=str(user_id_value),
            via="jwt",
            token_id=None,
            scopes=[],
        )

    return dependency


async def require_admin(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> dict[str, Any]:
    """Require a valid admin JWT token. Rejects non-admin tokens with 403."""
    if _jwt_secret is None:
        raise HTTPException(status_code=503, detail="Admin endpoints not configured")
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    payload = await validate_token(credentials.credentials, _jwt_secret, _valkey, kind=JwtKind.ADMIN)
    # DB verification: the account exists, is active and is still an operator, and its password has not
    # changed since this token was issued (the same read, so no extra round trip).
    if _pool is not None:
        async with _pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT is_admin, password_changed_at FROM users WHERE id = %s AND is_active = true",
                (payload["sub"],),
            )
            row = await cur.fetchone()
        if row is None or not row["is_admin"]:
            raise HTTPException(status_code=403, detail="Admin access required")
        if session_outlived_by_password_change(payload, row.get("password_changed_at")):
            _raise_password_changed(JwtKind.ADMIN)
    return payload
