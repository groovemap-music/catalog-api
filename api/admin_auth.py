"""Admin authentication utilities.

Handles admin-specific JWT creation. Admin passwords are checked with ``api.auth.verify_password``, off the event loop.
Admin tokens include "type": "admin" claim and use "admin:" jti prefix
to maintain complete isolation from Discogs user tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta

from api.auth import CREDENTIAL_CLAIM, b64url_encode, credential_timestamp
from api.valkey_keys import REVOKED_FALLBACK_TTL_SECONDS


ADMIN_TOKEN_EXPIRE_MINUTES = 30


def longest_token_lifetime_seconds(jwt_expire_minutes: int) -> int:
    """The longest any token this service issues can stay valid, in seconds.

    User tokens last ``jwt_expire_minutes``, admin tokens a fixed ``ADMIN_TOKEN_EXPIRE_MINUTES``, so a
    revocation marker that must outlive every token it covers (``password_changed:{user}``) takes its TTL
    from the larger of the two, never from ``jwt_expire_minutes`` alone. The floor is the fallback TTL
    given to a ``revoked:jti`` key whose token carries no ``exp``.
    """
    return max(jwt_expire_minutes * 60, ADMIN_TOKEN_EXPIRE_MINUTES * 60, REVOKED_FALLBACK_TTL_SECONDS)


def create_admin_token(
    admin_id: str,
    email: str,
    jwt_secret: str,
    expire_minutes: int = ADMIN_TOKEN_EXPIRE_MINUTES,
    issued_at: float | None = None,
    *,
    credential: int | None = None,
) -> tuple[str, int]:
    """Create a HS256 JWT for an admin user.

    ``issued_at`` is the moment the password was read, as for user tokens: a password change that commits
    while the (slow) hash is checked must still revoke the token that check produces. ``credential`` is the
    ``password_changed_at`` the sign-in read (``api.auth.credential_version``); ``require_admin`` compares it
    with the row on every request.

    Returns (token, expires_in_seconds).
    """
    expire = datetime.now(UTC) + timedelta(minutes=expire_minutes)
    payload: dict[str, object] = {
        "sub": admin_id,
        "email": email,
        "type": "admin",
        "exp": int(expire.timestamp()),
        "iat": issued_at if issued_at is not None else credential_timestamp(),
        "jti": f"admin:{secrets.token_hex(16)}",
    }
    if credential is not None:
        payload[CREDENTIAL_CLAIM] = credential

    header = b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    signature = b64url_encode(hmac.new(jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{signature}", expire_minutes * 60
