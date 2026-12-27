"""Tests for FastAPI dependency functions."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.dependencies import configure, get_optional_user, require_admin, require_user


# Use a known JWT secret for tests
TEST_SECRET = "test-jwt-secret-for-unit-tests-padded"


def _make_credentials(token: str) -> MagicMock:
    """Create a mock HTTPAuthorizationCredentials."""
    creds = MagicMock()
    creds.credentials = token
    return creds


def _make_valid_token(secret: str = TEST_SECRET) -> str:
    """Create a valid HS256 JWT for testing."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps({"sub": "user-1", "email": "test@example.com", "exp": 9_999_999_999}, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def _make_token_without_sub(secret: str = TEST_SECRET) -> str:
    """Create a valid HS256 JWT that has no sub claim."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps({"email": "test@example.com", "exp": 9_999_999_999}, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def _make_admin_token_without_sub(secret: str = TEST_SECRET) -> str:
    """Create a valid admin JWT that has type=admin but no sub claim."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps({"email": "admin@test.com", "exp": 9_999_999_999, "type": "admin"}, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def _make_admin_token(
    admin_id: str = "admin-1",
    email: str = "admin@test.com",
    secret: str = TEST_SECRET,
) -> str:
    """Create a valid admin JWT for testing."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(
        json.dumps(
            {"sub": admin_id, "email": email, "exp": 9_999_999_999, "type": "admin", "jti": "admin:test123"},
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


class TestConfigure:
    @pytest.mark.asyncio
    async def test_sets_jwt_secret(self) -> None:
        configure(TEST_SECRET)
        payload = await require_user(_make_credentials(_make_valid_token()))
        assert payload["sub"] == "user-1"

    @pytest.mark.asyncio
    async def test_sets_none_secret(self) -> None:
        configure(None)

        assert await get_optional_user(_make_credentials(_make_valid_token())) is None


class TestGetOptionalUser:
    @pytest.mark.asyncio
    async def test_returns_none_when_no_credentials(self) -> None:
        configure(TEST_SECRET)
        result = await get_optional_user(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_no_secret(self) -> None:
        configure(None)
        creds = _make_credentials("some-token")
        result = await get_optional_user(creds)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_payload_for_valid_token(self) -> None:
        configure(TEST_SECRET)
        token = _make_valid_token()
        creds = _make_credentials(token)
        result = await get_optional_user(creds)
        assert result is not None
        assert result["sub"] == "user-1"
        assert result["email"] == "test@example.com"

    @pytest.mark.asyncio
    async def test_returns_none_for_invalid_token(self) -> None:
        configure(TEST_SECRET)
        creds = _make_credentials("invalid.token.here")
        result = await get_optional_user(creds)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_wrong_secret(self) -> None:
        configure(TEST_SECRET)
        token = _make_valid_token(secret="wrong-secret-key-for-testing-1234")  # noqa: S106
        creds = _make_credentials(token)
        result = await get_optional_user(creds)
        assert result is None


class TestRequireUser:
    @pytest.mark.asyncio
    async def test_raises_503_when_no_secret(self) -> None:
        configure(None)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await require_user(MagicMock())
        assert exc_info.value.status_code == 503

    @pytest.mark.asyncio
    async def test_raises_401_when_no_credentials(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await require_user(None)
        assert exc_info.value.status_code == 401
        assert "Authentication required" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_returns_payload_for_valid_token(self) -> None:
        configure(TEST_SECRET)
        token = _make_valid_token()
        creds = _make_credentials(token)
        result = await require_user(creds)
        assert result["sub"] == "user-1"

    @pytest.mark.asyncio
    async def test_raises_401_for_invalid_token(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        creds = _make_credentials("bad.token.value")
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401
        assert "Invalid or expired token" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_raises_401_for_expired_token(self) -> None:
        """Test with an expired JWT (exp in the past)."""
        import base64
        import hashlib
        import hmac
        import json

        configure(TEST_SECRET)
        from fastapi import HTTPException

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64url(json.dumps({"sub": "user-1", "exp": 1000000000}, separators=(",", ":")).encode())
        signing_input = f"{header}.{body}".encode("ascii")
        sig = b64url(hmac.new(TEST_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
        expired_token = f"{header}.{body}.{sig}"

        creds = _make_credentials(expired_token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_sub_claim_missing(self) -> None:
        """Token without sub claim is rejected."""
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_token_without_sub()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401
        assert "Invalid token" in str(exc_info.value.detail)


class TestRequireAdmin:
    """Tests for the require_admin dependency."""

    @pytest.mark.asyncio
    async def test_raises_503_when_no_secret(self) -> None:
        configure(None)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await require_admin(_make_credentials("some-token"))
        assert exc_info.value.status_code == 503

    @pytest.mark.asyncio
    async def test_raises_403_when_type_is_not_admin(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_valid_token()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_raises_401_when_no_credentials(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await require_admin(None)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raises_401_for_invalid_token(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        creds = _make_credentials("bad.token.value")
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_sub_claim_missing(self) -> None:
        """Admin token without sub claim is rejected."""
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_admin_token_without_sub()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 401
        assert "Invalid token" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_db_verified_admin_succeeds(self) -> None:
        """Valid admin token + DB confirms is_admin=True -> returns payload."""
        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchone = AsyncMock(return_value={"is_admin": True})
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        configure(TEST_SECRET, pool=mock_pool)

        token = _make_admin_token()
        creds = _make_credentials(token)
        result = await require_admin(creds)
        assert result["sub"] == "admin-1"
        assert result["type"] == "admin"

    @pytest.mark.asyncio
    async def test_db_verified_admin_rejects_non_admin(self) -> None:
        """Valid admin token but DB says is_admin=False -> 403."""
        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchone = AsyncMock(return_value={"is_admin": False})
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        configure(TEST_SECRET, pool=mock_pool)
        from fastapi import HTTPException

        token = _make_admin_token()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_db_verified_admin_rejects_missing_user(self) -> None:
        """Valid admin token but user not found in DB -> 403."""
        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchone = AsyncMock(return_value=None)
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        configure(TEST_SECRET, pool=mock_pool)
        from fastapi import HTTPException

        token = _make_admin_token()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_revoked_token_rejected(self) -> None:
        """Valid admin token but revoked in Valkey -> 401."""
        mock_valkey = AsyncMock()
        mock_valkey.get = AsyncMock(return_value="1")
        configure(TEST_SECRET, valkey=mock_valkey)
        from fastapi import HTTPException

        token = _make_admin_token()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_password_changed_revokes_admin_token(self) -> None:
        """Admin token issued before password change -> 401."""
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None  # revoked:jti:... returns None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        configure(TEST_SECRET, valkey=mock_valkey)
        from fastapi import HTTPException

        token = _make_token_with_claims({"type": "admin", "jti": "admin:pw1", "iat": 1000, "sub": "admin-1"})
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(creds)
        assert exc_info.value.status_code == 401
        assert "password change" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_password_changed_allows_newer_admin_token(self) -> None:
        """Admin token issued after password change -> allowed (proceeds to DB check)."""
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        # No pool configured, so DB check is skipped and token passes
        configure(TEST_SECRET, valkey=mock_valkey)

        token = _make_token_with_claims({"type": "admin", "jti": "admin:pw2", "iat": 3000, "sub": "admin-1"})
        creds = _make_credentials(token)
        result = await require_admin(creds)
        assert result["sub"] == "admin-1"


def _make_token_with_claims(extra_claims: dict, secret: str = TEST_SECRET) -> str:
    """Create a valid HS256 JWT with custom claims merged into the base payload."""
    import base64
    import hashlib
    import hmac
    import json

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = {"sub": "user-1", "email": "test@example.com", "exp": 9_999_999_999}
    payload.update(extra_claims)
    body = b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


class TestGetOptionalUserRevocationChecks:
    """Tests for JTI revocation and password-changed checks in get_optional_user."""

    @pytest.mark.asyncio
    async def test_revoked_jti_returns_none(self) -> None:
        """Token with a revoked JTI returns None."""
        mock_valkey = AsyncMock()
        mock_valkey.get = AsyncMock(return_value="1")
        configure(TEST_SECRET, valkey=mock_valkey)

        token = _make_token_with_claims({"jti": "test-jti-123"})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)

        assert result is None
        mock_valkey.get.assert_any_call("revoked:jti:test-jti-123")

    @pytest.mark.asyncio
    async def test_revoked_jti_no_valkey_returns_payload(self) -> None:
        """Token with a JTI but no valkey configured returns the payload normally."""
        configure(TEST_SECRET)  # no valkey

        token = _make_token_with_claims({"jti": "test-jti-123"})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)

        assert result is not None
        assert result["sub"] == "user-1"

    @pytest.mark.asyncio
    async def test_password_changed_before_token_returns_none(self) -> None:
        """Token issued before password change returns None."""
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None  # revoked:jti:... returns None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        configure(TEST_SECRET, valkey=mock_valkey)

        token = _make_token_with_claims({"iat": 1000})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)

        assert result is None

    @pytest.mark.asyncio
    async def test_password_changed_after_token_returns_payload(self) -> None:
        """Token issued after password change returns the payload."""
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        configure(TEST_SECRET, valkey=mock_valkey)

        token = _make_token_with_claims({"iat": 3000})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)

        assert result is not None
        assert result["sub"] == "user-1"


class TestRequireUserTokenChecks:
    """Tests for admin-token rejection, JTI revocation, and password-changed revocation in require_user."""

    @pytest.mark.asyncio
    async def test_rejects_admin_token_with_403(self) -> None:
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_admin_token()
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 403
        assert "Admin tokens cannot be used" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_revoked_jti_returns_401(self) -> None:
        mock_valkey = AsyncMock()
        mock_valkey.get = AsyncMock(return_value="1")
        configure(TEST_SECRET, valkey=mock_valkey)
        from fastapi import HTTPException

        token = _make_token_with_claims({"jti": "test-jti-123"})
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401
        assert "Token has been revoked" in str(exc_info.value.detail)
        mock_valkey.get.assert_any_call("revoked:jti:test-jti-123")

    @pytest.mark.asyncio
    async def test_password_changed_revocation(self) -> None:
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        configure(TEST_SECRET, valkey=mock_valkey)
        from fastapi import HTTPException

        token = _make_token_with_claims({"iat": 1000})
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401
        assert "Token invalidated by password change" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_password_changed_allows_newer_token(self) -> None:
        mock_valkey = AsyncMock()

        async def valkey_get(key: str) -> str | None:
            if key.startswith("password_changed:"):
                return "2000"
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        configure(TEST_SECRET, valkey=mock_valkey)

        token = _make_token_with_claims({"iat": 3000})
        creds = _make_credentials(token)
        result = await require_user(creds)
        assert result["sub"] == "user-1"


class TestChallengeTokenRejection:
    """A 2FA challenge token must never authenticate a protected endpoint.

    A 2FA challenge token (``type == "2fa_challenge"``) proves only the password.
    It must NEVER authenticate a protected user endpoint — otherwise an attacker
    with only the victim's password fully bypasses the TOTP second factor. Only
    the dedicated 2FA verify/recovery endpoints may consume a challenge token.
    """

    @pytest.mark.asyncio
    async def test_require_user_rejects_challenge_token(self) -> None:
        """require_user must reject a 2FA challenge token with 401, not accept it."""
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_token_with_claims({"type": "2fa_challenge", "jti": "chal-1"})
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_get_optional_user_rejects_challenge_token(self) -> None:
        """get_optional_user must resolve a 2FA challenge token to None, not a user."""
        configure(TEST_SECRET)
        token = _make_token_with_claims({"type": "2fa_challenge", "jti": "chal-2"})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)
        assert result is None

    @pytest.mark.asyncio
    async def test_get_optional_user_rejects_admin_token(self) -> None:
        """Regression: an admin JWT presented to an
        optional-auth endpoint must resolve to None (anonymous), not to a user
        session keyed by the admin's own sub — matching the admin/user token
        isolation require_user, _get_current_user, and the sync/snapshot
        routers all enforce."""
        configure(TEST_SECRET)
        token = _make_token_with_claims({"type": "admin", "jti": "admin-1"})
        creds = _make_credentials(token)
        result = await get_optional_user(creds)
        assert result is None

    @pytest.mark.asyncio
    async def test_require_user_rejects_unknown_token_type(self) -> None:
        """Allowlist: any typed token (present but not an access token) is rejected."""
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_token_with_claims({"type": "some_future_type"})
        creds = _make_credentials(token)
        with pytest.raises(HTTPException) as exc_info:
            await require_user(creds)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_require_user_rejects_refresh_token(self) -> None:
        """A refresh-purpose JWT can never authenticate an access-token endpoint."""
        configure(TEST_SECRET)
        from fastapi import HTTPException

        token = _make_token_with_claims({"type": "refresh", "jti": "refresh-1"})
        with pytest.raises(HTTPException) as exc_info:
            await require_user(_make_credentials(token))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_require_user_still_accepts_plain_access_token(self) -> None:
        """A pure access token (no ``type`` claim) is still accepted."""
        configure(TEST_SECRET)
        token = _make_token_with_claims({"jti": "access-1"})
        creds = _make_credentials(token)
        result = await require_user(creds)
        assert result["sub"] == "user-1"


def test_jwt_validation_policy_has_one_implementation() -> None:
    """Routers and application composition must delegate JWT policy."""
    from pathlib import Path

    api_root = Path(__file__).parents[1] / "api"
    policy_calls: dict[str, list[str]] = {"decode_token(": [], "token_revocation_reason(": []}
    for source in api_root.rglob("*.py"):
        relative = source.relative_to(api_root).as_posix()
        if relative == "auth.py":
            continue
        text = source.read_text()
        for marker, locations in policy_calls.items():
            if marker in text:
                locations.append(relative)

    assert policy_calls == {
        "decode_token(": ["dependencies.py"],
        "token_revocation_reason(": ["dependencies.py"],
    }


class TestUnifiedAuthTouchesLastUsedAt:
    """The unified auth path (require_user_or_app_token)
    is the ONLY path production app-token endpoints use, so it must perform the
    same last_used_at bookkeeping as require_app_token — otherwise every token
    reports 'never used' forever.
    """

    @pytest.mark.asyncio
    async def test_app_token_path_spawns_touch_last_used_at(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio
        from uuid import UUID

        from api import dependencies as deps
        from api.app_tokens import hash_token
        from api.dependencies import require_user_or_app_token

        token_id = "11111111-1111-1111-1111-111111111111"
        plaintext_token = "dscg_sometokenplaintext"
        row = {
            "id": UUID(token_id),
            "user_id": UUID("99999999-9999-9999-9999-999999999999"),
            "name": "GRUVAX kiosk",
            "scope": ["collection:read"],
            "token_hash": hash_token(plaintext_token),
        }
        monkeypatch.setattr(deps, "_lookup_active_token", AsyncMock(return_value=row))

        touched: list[str] = []

        async def fake_touch(tid: str) -> None:
            touched.append(tid)

        monkeypatch.setattr(deps, "_touch_last_used_at", fake_touch)

        dependency = require_user_or_app_token(["collection:read"])
        creds = _make_credentials(plaintext_token)
        auth = await dependency(creds)

        assert auth.via == "app_token"
        assert auth.token_id == token_id
        # Fire-and-forget task — let the loop run it, then assert bookkeeping fired.
        await asyncio.sleep(0)
        assert touched == [token_id]


class TestUnifiedAuthDefenseInDepth:
    """The app-token branch of require_user_or_app_token must
    perform the same compare_digest defense-in-depth check as require_app_token,
    against the row's own persisted token_hash — not a self-comparison."""

    @pytest.mark.asyncio
    async def test_rejects_row_hash_mismatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from uuid import UUID

        from fastapi import HTTPException

        from api import dependencies as deps
        from api.dependencies import require_user_or_app_token

        row = {
            "id": UUID("11111111-1111-1111-1111-111111111111"),
            "user_id": UUID("99999999-9999-9999-9999-999999999999"),
            "name": "GRUVAX kiosk",
            "scope": ["collection:read"],
            "token_hash": "0" * 64,  # deliberately wrong
        }
        monkeypatch.setattr(deps, "_lookup_active_token", AsyncMock(return_value=row))

        dependency = require_user_or_app_token(["collection:read"])
        creds = _make_credentials("dscg_sometokenplaintext")
        with pytest.raises(HTTPException) as exc:
            await dependency(creds)
        assert exc.value.status_code == 401


class TestAnAccountThatIsNoLongerActiveHoldsNoSession:
    """Erasure and deactivation set ``is_active = false``; every access token of the account stops at once (gm-catalog-api-l620).

    Before, ``require_user`` checked signature and Valkey only, so a second session of an erased account kept
    reading, exporting and writing. The same proof against real PostgreSQL and Valkey is in
    ``tests/test_session_end_real.py``.
    """

    ACCOUNT = "00000000-0000-4000-8000-0000000000c1"

    @staticmethod
    def _pool(row: dict[str, object] | None) -> tuple[MagicMock, AsyncMock]:
        cur = AsyncMock()
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = False
        cur.fetchone.return_value = row
        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.cursor.return_value = cur
        pool = MagicMock()
        pool.connection.return_value = conn
        return pool, cur

    def _token(self, sub: str | None = None, **claims: object) -> str:
        import base64
        import hashlib
        import hmac
        import json

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        payload = {"sub": sub or self.ACCOUNT, "exp": 9_999_999_999, **claims}
        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        body = b64url(json.dumps(payload).encode())
        sig = b64url(hmac.new(TEST_SECRET.encode(), f"{header}.{body}".encode("ascii"), hashlib.sha256).digest())
        return f"{header}.{body}.{sig}"

    @pytest.mark.asyncio
    async def test_an_active_account_passes_after_one_read_of_its_row(self) -> None:
        pool, cur = self._pool({"is_active": True})
        configure(TEST_SECRET, pool=pool)

        payload = await require_user(_make_credentials(self._token()))

        assert payload["sub"] == self.ACCOUNT
        cur.execute.assert_awaited_once()
        assert cur.execute.await_args.args[1] == (self.ACCOUNT,)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row", [{"is_active": False}, None], ids=["deactivated-or-erased", "no-such-account"])
    async def test_an_inactive_or_missing_account_is_refused_everywhere(self, row: dict[str, object] | None) -> None:
        from fastapi import HTTPException

        from api.dependencies import require_user_or_app_token, validate_token

        pool, _ = self._pool(row)
        configure(TEST_SECRET, pool=pool)
        token = self._token()

        with pytest.raises(HTTPException) as required:
            await require_user(_make_credentials(token))
        with pytest.raises(HTTPException) as unified:
            await require_user_or_app_token(["collection:read"])(_make_credentials(token))
        with pytest.raises(HTTPException) as direct:
            await validate_token(token, TEST_SECRET)

        assert {required.value.status_code, unified.value.status_code, direct.value.status_code} == {401}
        assert required.value.detail == "Account is not active"
        assert await get_optional_user(_make_credentials(token)) is None, "an optional route treats it as anonymous"

    @pytest.mark.asyncio
    async def test_a_subject_that_is_not_an_account_id_is_refused_without_a_query(self) -> None:
        from fastapi import HTTPException

        pool, cur = self._pool({"is_active": True})
        configure(TEST_SECRET, pool=pool)

        with pytest.raises(HTTPException) as info:
            await require_user(_make_credentials(self._token(sub="not-a-uuid")))

        assert info.value.status_code == 401
        cur.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_tokens_keep_their_own_check(self) -> None:
        """``require_admin`` reads ``is_active`` and ``is_admin`` itself; the access-token read is not repeated."""
        pool, cur = self._pool({"is_admin": True, "is_active": True})
        configure(TEST_SECRET, pool=pool)

        await require_admin(_make_credentials(self._token(type="admin")))

        assert cur.execute.await_count == 1
        assert "is_admin" in cur.execute.await_args.args[0]


class TestASessionEndsWhenThePasswordChangesFromTheRowItAlreadyReads:
    """``password_changed_at`` ends every earlier access and admin session, in the read each request already makes (gm-catalog-api-fps4).

    Ending sessions used to rest on the Valkey marker alone, whose lifetime the operator CLI took from its own
    environment: run elsewhere, the marker could expire before the sessions it had to end. A token now names the
    ``password_changed_at`` its sign-in read (``CREDENTIAL_CLAIM``), a value of the database's clock, so the
    comparison never involves the API's clock. The same proofs against real PostgreSQL and Valkey, with the
    interleavings forced, are in ``tests/test_credential_change_ordering_real.py``.
    """

    ACCOUNT = TestAnAccountThatIsNoLongerActiveHoldsNoSession.ACCOUNT
    _pool = staticmethod(TestAnAccountThatIsNoLongerActiveHoldsNoSession._pool)
    _token = TestAnAccountThatIsNoLongerActiveHoldsNoSession._token
    CHANGED = datetime(2026, 12, 26, 10, 0, 0, 250_000, tzinfo=UTC)

    @staticmethod
    def _version(moment: object) -> int:
        from api.auth import credential_version

        return credential_version(moment)

    async def _outcome(self, row: dict[str, object], **claims: object) -> int:
        from fastapi import HTTPException

        pool, cur = self._pool(row)
        configure(TEST_SECRET, pool=pool)
        try:
            await require_user(_make_credentials(self._token(**claims)))
        except HTTPException as exc:
            assert exc.detail == "Token invalidated by password change (revoked)"
            return exc.status_code
        else:
            return 200
        finally:
            assert cur.execute.await_count == 1, "the one read the request already made, no second round trip"
            assert "password_changed_at" in cur.execute.await_args.args[0]

    @pytest.mark.asyncio
    async def test_a_session_signed_in_before_the_change_is_refused_and_one_signed_in_after_stands(self) -> None:
        from datetime import timedelta

        from api.auth import CREDENTIAL_CLAIM

        row = {"is_active": True, "password_changed_at": self.CHANGED}
        before = self._version(self.CHANGED - timedelta(microseconds=1))

        assert await self._outcome(row, **{CREDENTIAL_CLAIM: before}) == 401
        assert await self._outcome(row, **{CREDENTIAL_CLAIM: 0}) == 401, "signed in before any change at all"
        # Signed in at once after the change: it read the new value, so it stands, whatever the second.
        assert await self._outcome(row, **{CREDENTIAL_CLAIM: self._version(self.CHANGED)}) == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "api_clock_offset", [-3600.0, -1.0, 0.0, 1.0, 3600.0], ids=["api-1h-behind", "api-1s-behind", "same", "api-1s-ahead", "api-1h-ahead"]
    )
    async def test_the_api_clock_plays_no_part(self, api_clock_offset: float) -> None:
        """``iat`` comes from the API's clock; it is ignored whenever the token names its credential."""
        from api.auth import CREDENTIAL_CLAIM

        row = {"is_active": True, "password_changed_at": self.CHANGED}
        iat = self.CHANGED.timestamp() + api_clock_offset

        assert await self._outcome(row, iat=iat, **{CREDENTIAL_CLAIM: self._version(self.CHANGED) - 1}) == 401
        assert await self._outcome(row, iat=iat, **{CREDENTIAL_CLAIM: self._version(self.CHANGED)}) == 200

    @pytest.mark.asyncio
    async def test_a_whole_second_value_from_an_older_row_compares_exactly(self) -> None:
        from api.auth import CREDENTIAL_CLAIM

        whole = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        row = {"is_active": True, "password_changed_at": whole}

        assert await self._outcome(row, **{CREDENTIAL_CLAIM: self._version(whole)}) == 200
        assert await self._outcome(row, **{CREDENTIAL_CLAIM: self._version(whole) - 1}) == 401

    @pytest.mark.asyncio
    async def test_a_token_from_before_the_claim_keeps_the_iat_rule(self) -> None:
        """Issued by the previous release: ``iat <= password_changed_at`` revokes, whole-second ``iat`` included."""
        row = {"is_active": True, "password_changed_at": self.CHANGED}
        changed = self.CHANGED.timestamp()

        assert await self._outcome(row, iat=changed) == 401, "at the very instant: revoked"
        assert await self._outcome(row, iat=int(changed)) == 401, "a whole-second iat in the same second is the older one"
        assert await self._outcome(row) == 401, "no iat counts as the oldest token"
        assert await self._outcome(row, iat=changed + 0.000_001) == 200

    @pytest.mark.asyncio
    async def test_an_account_whose_password_never_changed_refuses_nothing(self) -> None:
        assert await self._outcome({"is_active": True, "password_changed_at": None}) == 200
        assert await self._outcome({"is_active": True}) == 200

    @pytest.mark.asyncio
    async def test_admin_tokens_are_refused_from_the_same_row(self) -> None:
        from fastapi import HTTPException

        from api.auth import CREDENTIAL_CLAIM

        pool, cur = self._pool({"is_admin": True, "password_changed_at": self.CHANGED})
        configure(TEST_SECRET, pool=pool)

        with pytest.raises(HTTPException) as stale:
            await require_admin(_make_credentials(self._token(type="admin", **{CREDENTIAL_CLAIM: self._version(self.CHANGED) - 1})))
        await require_admin(_make_credentials(self._token(type="admin", **{CREDENTIAL_CLAIM: self._version(self.CHANGED)})))

        assert stale.value.status_code == 401
        assert stale.value.detail == "Token invalidated by password change (revoked)"
        assert cur.execute.await_count == 2, "one read per request"
        assert "password_changed_at" in cur.execute.await_args.args[0]
