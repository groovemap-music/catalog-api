"""Shared JWT authentication utilities."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pyotp
import structlog
from common.query_debug import execute_sql
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes as _hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF as _HKDF

from api.valkey_keys import get_deny_with_legacy, valkey_key


logger = structlog.get_logger(__name__)


def b64url_encode(data: bytes) -> str:
    """Base64url encode bytes without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(data: str) -> bytes:
    """Base64url decode a string, adding padding as needed."""
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding
    return base64.urlsafe_b64decode(data)


def decode_token(token: str, secret: str) -> dict[str, Any]:
    """Decode and verify a HS256 JWT. Raises ValueError on failure."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid token format")
    header_b64, body_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{body_b64}".encode("ascii")
    expected_sig = b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    # Bytes, not str: compare_digest raises TypeError on a str holding non-ASCII characters, which
    # a client controls through the Authorization header and which would surface as a 500.
    if not hmac.compare_digest(sig_b64.encode("utf-8"), expected_sig.encode("ascii")):
        raise ValueError("Invalid token signature")
    payload: dict[str, Any] = json.loads(b64url_decode(body_b64))
    exp = payload.get("exp")
    if exp and datetime.fromtimestamp(int(exp), UTC) < datetime.now(UTC):
        raise ValueError("Token has expired")
    return payload


REASON_REVOKED = "revoked"
REASON_CREDENTIALS_CHANGED = "password_changed"


async def token_revocation_reason(payload: Mapping[str, Any], valkey: Any) -> str | None:
    """Return why a decoded token is no longer valid, or None if it still stands.

    ``decode_token`` only proves signature and ``exp`` — revocation lives entirely
    in Valkey, so EVERY site that turns a decoded token into an identity must
    consult this. A site that skips it keeps accepting logged-out and
    password-changed tokens until they expire.

    Returns ``REASON_REVOKED`` (logout blacklisted the jti),
    ``REASON_CREDENTIALS_CHANGED`` (issued at or before a password change), or None.
    Callers that authenticate optionally treat any reason as "no user"; callers
    that require auth map the reason to their own 401 detail.
    """
    if not valkey:
        return None

    jti = payload.get("jti")
    if jti and await get_deny_with_legacy(valkey, valkey_key(f"revoked:jti:{jti}")):
        return REASON_REVOKED

    user_id = payload.get("sub")
    if user_id:
        pw_changed = await get_deny_with_legacy(valkey, password_changed_key(str(user_id)))
        if pw_changed and _issued_at(payload) <= _marker_time(pw_changed):
            # Inclusive: a token stamped at the very instant of the change MUST be invalidated.
            # Both sides carry microseconds (credential_timestamp), so "the same instant" is a
            # microsecond, not the whole second it used to be (a sign-in right after a change
            # was refused until the clock ticked over). api.dependencies.validate_token is the
            # single policy boundary that applies this helper to every JWT consumer.
            return REASON_CREDENTIALS_CHANGED

    return None


def credential_timestamp() -> float:
    """Now, in seconds since the epoch, to the microsecond: the clock for ``iat`` and the revocation marker.

    Both sides of the ``iat <= password_changed`` comparison use this clock. Whole seconds made every
    sign-in in the same second as a password change look older than the change, so the new password
    answered 401 until the next second (gm-catalog-api-l620). A float is a valid JWT NumericDate (RFC 7519 2).
    """
    return round(time.time(), 6)


def password_changed_key(user_id: str) -> str:
    """The Valkey key whose value ends every session of ``user_id`` issued at or before it."""
    return valkey_key(f"password_changed:{user_id}")


def password_changed_marker_value(at: float) -> str:
    """The marker's stored form: seconds with six decimals (older processes wrote whole seconds)."""
    return f"{at:.6f}"


def _issued_at(payload: Mapping[str, Any]) -> float:
    """The token's ``iat`` as seconds; a missing or malformed one counts as the oldest possible token."""
    try:
        return float(payload.get("iat", 0))
    except TypeError, ValueError:
        return 0.0


CREDENTIAL_CLAIM = "pwc"
"""The JWT claim naming the password a session was issued under.

Its value is ``users.password_changed_at`` exactly as the sign-in read it, in whole microseconds since the
epoch (0 for a password never changed): :func:`credential_version`. It is a value of the database's own clock
that the API only copies, so deciding whether a session predates a change compares two database values and
never the API's clock with PostgreSQL's (gm-catalog-api-fps4).
"""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def credential_version(password_changed_at: Any) -> int:
    """``users.password_changed_at`` as whole microseconds since the epoch; 0 when the password never changed.

    Exact (integer arithmetic on the datetime), so a value read at sign-in and the same value read again
    compare equal whatever their precision: a whole-second value from an older row stays that whole second.
    """
    if not isinstance(password_changed_at, datetime):
        return 0
    moment = password_changed_at if password_changed_at.tzinfo is not None else password_changed_at.replace(tzinfo=UTC)
    return (moment - _EPOCH) // _MICROSECOND


def session_credential_basis(payload: Mapping[str, Any]) -> int:
    """The latest ``password_changed_at`` (microseconds) the session in ``payload`` may still stand under.

    A token carrying :data:`CREDENTIAL_CLAIM` names it. One issued before the claim existed falls back to
    the old rule, ``iat <= password_changed_at`` revokes, read on the API's clock: such tokens all expire
    within one token lifetime of the release, and the Valkey marker still covers them.
    """
    claimed = payload.get(CREDENTIAL_CLAIM)
    if isinstance(claimed, int) and not isinstance(claimed, bool):
        return claimed
    return round(_issued_at(payload) * 1_000_000) - 1


def session_basis_timestamp(payload: Mapping[str, Any]) -> datetime:
    """:func:`session_credential_basis` as a timestamp, for a query to compare with ``password_changed_at``."""
    return _EPOCH + session_credential_basis(payload) * _MICROSECOND


def session_outlived_by_password_change(payload: Mapping[str, Any], password_changed_at: Any) -> bool:
    """Whether the account's password changed after the session in ``payload`` was issued.

    ``password_changed_at`` is the users row the request already reads (``validate_token``, ``require_admin``),
    so a committed change ends every earlier session on its next request, from the database alone: no marker
    lifetime has to match the API's token lifetime. A sign-in that read the row after the change names the new
    value and stands at once; one that read it before (even while the change was committing) names an older
    value and is refused.
    """
    if not isinstance(password_changed_at, datetime):
        return False  # never changed: nothing to have outlived
    return credential_version(password_changed_at) > session_credential_basis(payload)


def _marker_time(value: Any) -> float:
    """A stored marker as seconds; an unreadable one counts as "now" so it revokes rather than grants."""
    try:
        return float(value)
    except TypeError, ValueError:
        return float("inf")


# One password write, wherever it comes from (change, reset, the operator CLI): the new hash and its
# timestamp, then every app token of the account. ``password_changed_at`` ends the JWT sessions (every
# request reads it, see ``session_outlived_by_password_change``; the ``password_changed`` marker in Valkey is
# a second, earlier check); app tokens carry no expiry, so only revoking the rows themselves ends those.
# The timestamp only ever moves forward, by at least a microsecond: a session names the value it signed in
# under, so a change that wrote an equal or earlier value (a transaction that began before the previous
# change committed, or a database clock stepped back) would leave that session standing.
SET_PASSWORD_SQL = """UPDATE users
SET hashed_password = %s,
    password_changed_at = GREATEST(clock_timestamp(), password_changed_at + interval '1 microsecond'),
    updated_at = NOW()
WHERE id = %s::uuid
"""  # noqa: S105 - SQL, not a secret
REVOKE_APP_TOKENS_SQL = "UPDATE app_tokens SET revoked_at = NOW() WHERE user_id = %s::uuid AND revoked_at IS NULL"


# OWASP Password Storage Cheat Sheet: PBKDF2-HMAC-SHA256 needs at least 600,000 iterations.
PBKDF2_ITERATIONS = 600_000
# The cost new hashes are made with. Production never changes it. The test suite lowers it (tests/conftest.py)
# so hashing stays fast; verification reads the cost from the stored hash, so it works at any value.
_HASH_ITERATIONS = PBKDF2_ITERATIONS
# Hashes written before the cost was stored in the string: "<hex_salt>:<hex_key>" at 100,000 iterations.
_LEGACY_ITERATIONS = 100_000
_SCHEME = "pbkdf2_sha256"


def _hash_password(password: str) -> str:
    """Hash a password using PBKDF2-SHA256 with a random salt.

    Returns ``pbkdf2_sha256$<iterations>$<hex_salt>$<hex_key>``; the cost travels with the hash so it
    can be raised later and old hashes still verify.
    """
    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _HASH_ITERATIONS)
    return f"{_SCHEME}${_HASH_ITERATIONS}${salt.hex()}${key.hex()}"


def _parse_hash(hashed_password: str) -> tuple[int, bytes, bytes]:
    """Split a stored hash into (iterations, salt, key); raises ValueError when it is not one."""
    if hashed_password.startswith(_SCHEME + "$"):
        _, iterations, salt_hex, key_hex = hashed_password.split("$", 3)
        return int(iterations), bytes.fromhex(salt_hex), bytes.fromhex(key_hex)
    salt_hex, key_hex = hashed_password.split(":", 1)
    return _LEGACY_ITERATIONS, bytes.fromhex(salt_hex), bytes.fromhex(key_hex)


def _verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its PBKDF2-SHA256 hash (current or legacy format)."""
    try:
        iterations, salt, expected_key = _parse_hash(hashed_password)
        if iterations < 1:
            return False
        actual_key = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual_key, expected_key)
    except ValueError, TypeError:
        return False


# PBKDF2 at 600,000 iterations costs about 80 ms of CPU per call. Run inline on the service's one event loop,
# every sign-in, known account or not, held up every other request for that long (re-judge 2026-12-26 F17).
# hashlib releases the GIL inside pbkdf2_hmac, so a worker thread runs it alongside the loop. The pool is its
# own, so a burst of sign-ins queues here instead of taking every thread of the default executor that the
# rest of the service's blocking work (asyncio.to_thread) shares, and at most this many hashes run at once.
_HASH_WORKERS = max(1, min(4, os.process_cpu_count() or 1))
_hash_executor = ThreadPoolExecutor(max_workers=_HASH_WORKERS, thread_name_prefix="pbkdf2")


async def hash_password(password: str) -> str:
    """:func:`_hash_password` on the hashing pool, so the event loop keeps serving other requests."""
    return await asyncio.get_running_loop().run_in_executor(_hash_executor, _hash_password, password)


async def verify_password(plain_password: str, hashed_password: str) -> bool:
    """:func:`_verify_password` on the hashing pool, so the event loop keeps serving other requests.

    Sign-in calls this exactly once on every path, against the stored hash or ``_DUMMY_HASH`` (same cost)
    for an unknown account, so a known and an unknown account take the same time.
    """
    return await asyncio.get_running_loop().run_in_executor(_hash_executor, _verify_password, plain_password, hashed_password)


def _needs_rehash(hashed_password: str) -> bool:
    """True when the stored hash is weaker than what a new hash would get (older format or lower cost)."""
    try:
        iterations, _, _ = _parse_hash(hashed_password)
    except ValueError, TypeError:
        return False
    return iterations < _HASH_ITERATIONS


async def rehash_if_outdated(pool: Any, user_id: str, password: str, stored_hash: str) -> None:
    """Upgrade a hash made with an older format or cost, now that the password is known to be right.

    Used by both sign-in routes (user and admin). Compare-and-swap on the stored hash: a password change that
    commits meanwhile is never overwritten. ``password_changed_at`` and the session-revocation marker are
    untouched, because the password is the same. A failure is logged and ignored; the caller is signed in and
    the upgrade happens next time.
    """
    if pool is None or not _needs_rehash(stored_hash):
        return
    try:
        new_hash = await hash_password(password)
        async with pool.connection() as conn, conn.cursor() as cur:
            await execute_sql(
                cur,
                "UPDATE users SET hashed_password = %s WHERE id = %s::uuid AND hashed_password = %s",
                (new_hash, user_id, stored_hash),
            )
    except Exception:
        logger.warning("⚠️ Password hash upgrade failed; will retry at next sign-in", user_id=user_id)


# Pre-computed dummy hash for timing attack protection in login
_DUMMY_HASH: str = _hash_password("__dummy_password_for_timing__")


def encrypt_oauth_token(token: str, key: str) -> str:
    """Encrypt an OAuth token using Fernet symmetric encryption."""
    f = Fernet(key.encode("ascii"))
    return f.encrypt(token.encode("utf-8")).decode("ascii")


# A Fernet token is url-safe base64 of: version byte 0x80, 8-byte timestamp, 16-byte IV, a whole number of
# 16-byte AES blocks (at least one) and a 32-byte HMAC, so never under 73 bytes. A Discogs token or consumer
# secret is a short alphanumeric string, far below that, so the structure alone tells clear from encrypted.
_MASTER_KEY_BYTES = 32
MASTER_KEY_HINT = "python -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'"
_FERNET_VERSION = 0x80
_FERNET_MIN_BYTES = 73


def is_encrypted_token(value: str | None) -> bool:
    """Whether ``value`` is shaped like a Fernet token (as :func:`encrypt_oauth_token` writes), rather than a clear value."""
    if not value:
        return False
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except ValueError, binascii.Error:
        return False
    return len(raw) >= _FERNET_MIN_BYTES and raw[0] == _FERNET_VERSION


def decrypt_oauth_token(token: str, key: str | None) -> str:
    """Decrypt an OAuth token or app credential.

    A value stored in clear (written before a key was set, see :func:`is_encrypted_token`) is returned as it is,
    with or without a key, so an existing link keeps working until it is encrypted. An encrypted value that
    cannot be decrypted (no key, the wrong key, a damaged value) raises ValueError: a silent fallback would
    hand ciphertext or garbage to a caller.
    """
    if not token or not is_encrypted_token(token):
        return token
    if not key:
        raise ValueError("Failed to decrypt OAuth token: ENCRYPTION_MASTER_KEY is not set")

    try:
        f = Fernet(key.encode("ascii"))
        return f.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed to decrypt OAuth token: {exc}") from exc


def decode_master_key(master_key: str) -> bytes:
    """The 32 bytes behind ``ENCRYPTION_MASTER_KEY`` (url-safe base64); anything else raises ValueError, never the value."""
    try:
        raw = base64.urlsafe_b64decode(master_key.strip().encode("ascii"))
    except ValueError, binascii.Error:
        raw = b""
    if len(raw) != _MASTER_KEY_BYTES:
        raise ValueError(f"ENCRYPTION_MASTER_KEY must be url-safe base64 of exactly {_MASTER_KEY_BYTES} bytes; generate one with: {MASTER_KEY_HINT}")
    return raw


def derive_encryption_key(master_key: str, info: bytes) -> str:
    """Derive a Fernet-compatible key from a master key using HKDF-SHA256."""
    master_bytes = decode_master_key(master_key)
    hkdf = _HKDF(algorithm=_hashes.SHA256(), length=32, salt=None, info=info)
    derived = hkdf.derive(master_bytes)
    return base64.urlsafe_b64encode(derived).decode("ascii")


def get_oauth_encryption_key(master_key: str | None) -> str | None:
    """Derive the OAuth token encryption key from the master key."""
    if not master_key:
        return None
    return derive_encryption_key(master_key, b"oauth-tokens")


def get_totp_encryption_key(master_key: str | None) -> str | None:
    """Derive the TOTP secret encryption key from the master key."""
    if not master_key:
        return None
    return derive_encryption_key(master_key, b"totp-secrets")


def generate_totp_secret() -> str:
    """Generate a random TOTP secret in base32 format."""
    return pyotp.random_base32()


def encrypt_totp_secret(secret: str, key: str) -> str:
    """Encrypt a TOTP secret using Fernet symmetric encryption."""
    f = Fernet(key.encode("ascii"))
    return f.encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_totp_secret(encrypted: str, key: str) -> str:
    """Decrypt a TOTP secret."""
    try:
        f = Fernet(key.encode("ascii"))
        return f.decrypt(encrypted.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed to decrypt TOTP secret: {exc}") from exc


TOTP_VALID_WINDOW = 1
"""Clock-skew allowance, in time steps either side of the current one."""

TOTP_INTERVAL_SECONDS = 30
"""The RFC 6238 time step every authenticator app uses (pyotp's default)."""


def match_totp_step(secret: str, code: str, *, for_time: float | None = None) -> int | None:
    """Return the time step (RFC 6238 counter) ``code`` is valid for, or ``None`` when it matches none.

    Checks the current step and ``TOTP_VALID_WINDOW`` steps either side, comparing in constant time.
    Callers that ACCEPT a code must not stop here: a code stays valid for its whole window, so it must
    also be claimed with :func:`api.totp_replay.accept_totp_code`, which refuses a step already used.
    """
    totp = pyotp.TOTP(secret, interval=TOTP_INTERVAL_SECONDS)
    current = totp.timecode(time.time() if for_time is None else for_time)
    matched: int | None = None
    for step in range(current - TOTP_VALID_WINDOW, current + TOTP_VALID_WINDOW + 1):
        if hmac.compare_digest(str(code), str(totp.generate_otp(step))):
            matched = step
    return matched


def verify_totp_code(secret: str, code: str) -> bool:
    """Whether ``code`` matches ``secret`` within the ±1 step window. Says nothing about reuse (see :func:`match_totp_step`)."""
    return match_totp_step(secret, code) is not None


def generate_recovery_codes() -> tuple[list[str], list[str]]:
    """Generate 8 recovery codes. Returns (plaintext_codes, sha256_hashes)."""
    plaintext = [secrets.token_urlsafe(12) for _ in range(8)]
    hashes = [hash_recovery_code(code) for code in plaintext]
    return plaintext, hashes


def hash_recovery_code(code: str) -> str:
    """SHA-256 hash a recovery code."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def create_challenge_token(
    user_id: str,
    email: str,
    secret_key: str,
    issued_at: float | None = None,
    *,
    jti: str | None = None,
    credential: int | None = None,
) -> str:
    """Create a short-lived 2FA challenge JWT (5 min TTL).

    This token proves the password was correct but is NOT a full access token.

    ``issued_at`` lets the caller stamp the token with the moment the password
    was READ rather than the moment the token was minted. Password verification
    is deliberately slow (PBKDF2, 600k iterations), and a password change that
    commits inside that window must invalidate the credential derived from the
    old password — which only works if ``iat`` predates the change marker.

    ``credential`` is the :data:`CREDENTIAL_CLAIM` the sign-in read; the access token the challenge turns
    into carries it on.
    """
    expire = datetime.now(UTC) + timedelta(minutes=5)
    payload: dict[str, Any] = {
        "sub": user_id,
        "email": email,
        "type": "2fa_challenge",
        "exp": int(expire.timestamp()),
        "iat": issued_at if issued_at is not None else credential_timestamp(),
        "jti": jti if jti is not None else secrets.token_hex(16),
    }
    if credential is not None:
        payload[CREDENTIAL_CLAIM] = credential
    header = b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    signature = b64url_encode(hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{signature}"
