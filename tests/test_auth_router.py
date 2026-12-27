"""Tests for auth router — password reset and 2FA endpoints."""

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pyotp
import pytest
from fastapi.testclient import TestClient

import api.routers.auth as auth_router
from api.auth import (
    create_challenge_token,
    encrypt_totp_secret,
    generate_recovery_codes,
    get_totp_encryption_key,
    hash_recovery_code,
)
from tests.conftest import TEST_JWT_SECRET, TEST_USER_EMAIL, TEST_USER_ID, make_sample_user_row, make_test_jwt


_TEST_MASTER_KEY = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")


def _make_challenge_token() -> str:
    """Create a valid 2FA challenge token for the test user."""
    return create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)


def _make_encrypted_totp_secret() -> tuple[str, str]:
    """Create an encrypted TOTP secret and return (plaintext_secret, encrypted_secret)."""
    totp_key = get_totp_encryption_key(_TEST_MASTER_KEY)
    assert totp_key is not None
    secret = pyotp.random_base32()
    encrypted = encrypt_totp_secret(secret, totp_key)
    return secret, encrypted


def _challenge_only_get(value: str = TEST_USER_ID) -> AsyncMock:
    """Build a valkey.get mock that answers ONLY the 2fa_challenge key.

    A blanket truthy get() also answers `revoked:jti:*` and
    `password_changed:*`, which the challenge-staleness guard
    then (correctly) treats as an invalidated challenge.
    """

    async def _get(key: str) -> str | None:
        return value if key.startswith("2fa_challenge:") else None

    return AsyncMock(side_effect=_get)


class TestResetRequest:
    """Tests for POST /api/auth/reset-request."""

    def test_reset_request_known_email(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        response = test_client.post("/api/auth/reset-request", json={"email": TEST_USER_EMAIL})
        assert response.status_code == 200
        assert "message" in response.json()
        mock_valkey.setex.assert_called()

    def test_reset_request_unknown_email_same_response(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.fetchone = AsyncMock(return_value=None)
        response = test_client.post("/api/auth/reset-request", json={"email": "unknown@example.com"})
        assert response.status_code == 200
        assert "message" in response.json()

    def test_reset_request_normalizes_email(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.fetchone = AsyncMock(return_value=None)
        response = test_client.post("/api/auth/reset-request", json={"email": " Test@Example.COM "})
        assert response.status_code == 200

    def test_reset_request_defers_valkey_and_email_off_the_request_path(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The SELECT must be the only DB/network work done
        BEFORE the response is built. `_process_reset_request` (Valkey setex +
        notification send) is scheduled as a FastAPI background task so its
        cost never leaks into response timing and never diverges between the
        known-email and unknown-email branches."""
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        channel = AsyncMock()
        original_channel = auth_router._notification_channel
        auth_router._notification_channel = channel
        try:
            response = test_client.post("/api/auth/reset-request", json={"email": TEST_USER_EMAIL})
        finally:
            auth_router._notification_channel = original_channel

        assert response.status_code == 200
        # Background task must have actually run (TestClient awaits background
        # tasks before returning) and performed the Valkey + notification work.
        mock_valkey.setex.assert_called_once()
        channel.send_password_reset.assert_called_once()

    @pytest.mark.parametrize("known", [True, False])
    def test_reset_request_without_mail_transport_does_not_claim_sent(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        known: bool,
    ) -> None:
        """With no mail transport the endpoint must say so (same for every email),
        mint no token, and log an operator alert that carries no email or link."""
        from structlog.testing import capture_logs

        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row() if known else None)
        email = TEST_USER_EMAIL if known else "unknown@example.com"
        original_channel = auth_router._notification_channel
        auth_router._notification_channel = None
        try:
            with capture_logs() as captured:
                response = test_client.post("/api/auth/reset-request", json={"email": email})
        finally:
            auth_router._notification_channel = original_channel

        assert response.status_code == 503
        assert "not available" in response.json()["detail"]
        assert "has been sent" not in response.text
        mock_valkey.setex.assert_not_called()
        alerts = [e for e in captured if e.get("alert") == "password_reset_email_unconfigured"]
        assert len(alerts) == 1
        assert email not in str(captured)

    def test_reset_request_unknown_email_does_not_touch_valkey_or_notify(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The no-op branch for a nonexistent email must genuinely do nothing —
        confirms the background task is a no-op rather than a disguised no-op
        that still leaks timing via a dummy Valkey round-trip."""
        mock_cur.fetchone = AsyncMock(return_value=None)
        channel = AsyncMock()
        original_channel = auth_router._notification_channel
        auth_router._notification_channel = channel
        try:
            response = test_client.post("/api/auth/reset-request", json={"email": "unknown@example.com"})
        finally:
            auth_router._notification_channel = original_channel

        assert response.status_code == 200
        mock_valkey.setex.assert_not_called()
        channel.send_password_reset.assert_not_called()

    def test_reset_link_is_absolute_and_uses_app_base_url(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002  # required so setex is stubbed
    ) -> None:
        """The emailed link must be absolute — a mail client cannot resolve a relative href."""
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        channel = AsyncMock()
        original_config = auth_router._config
        original_channel = auth_router._notification_channel
        auth_router._config = replace(original_config, app_base_url="https://groovemap.example")
        auth_router._notification_channel = channel
        try:
            response = test_client.post("/api/auth/reset-request", json={"email": TEST_USER_EMAIL})
        finally:
            auth_router._config = original_config
            auth_router._notification_channel = original_channel

        assert response.status_code == 200
        sent_url = channel.send_password_reset.call_args.args[1]
        assert sent_url.startswith("https://groovemap.example/?reset_token=")
        # Guard the regression directly: a bare relative path is what broke this.
        assert not sent_url.startswith("/")

    def test_reset_link_tolerates_trailing_slash_in_base_url(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002  # required so setex is stubbed
    ) -> None:
        """A trailing slash on the configured base must not produce a double slash."""
        from api.config import ApiConfig

        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        channel = AsyncMock()
        original_config = auth_router._config
        original_channel = auth_router._notification_channel
        # from_env() strips the trailing slash on load, so go through it rather
        # than constructing the field directly.
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("APP_BASE_URL", "https://groovemap.example/")
            mp.setenv("JWT_SECRET_KEY", "x" * 32)
            loaded = ApiConfig.from_env()
        auth_router._config = replace(original_config, app_base_url=loaded.app_base_url)
        auth_router._notification_channel = channel
        try:
            test_client.post("/api/auth/reset-request", json={"email": TEST_USER_EMAIL})
        finally:
            auth_router._config = original_config
            auth_router._notification_channel = original_channel

        sent_url = channel.send_password_reset.call_args.args[1]
        assert sent_url.startswith("https://groovemap.example/?reset_token=")


class TestResetConfirm:
    """Tests for POST /api/auth/reset-confirm."""

    def test_reset_confirm_valid_token(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        token_payload = json.dumps({"user_id": TEST_USER_ID, "email": TEST_USER_EMAIL})
        mock_valkey.get = AsyncMock(return_value=token_payload)
        mock_valkey.getdel = AsyncMock(return_value=token_payload)
        response = test_client.post(
            "/api/auth/reset-confirm",
            json={"token": "valid-token", "new_password": "cobalt-heron-lantern-42"},
        )
        assert response.status_code == 200
        assert "reset" in response.json()["message"].lower()
        mock_valkey.getdel.assert_called()

    def test_reset_confirm_invalid_token(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        mock_valkey.getdel = AsyncMock(return_value=None)
        response = test_client.post(
            "/api/auth/reset-confirm",
            json={"token": "invalid-token", "new_password": "cobalt-heron-lantern-42"},
        )
        assert response.status_code == 400

    def test_reset_confirm_short_password(self, test_client: TestClient) -> None:
        response = test_client.post(
            "/api/auth/reset-confirm",
            json={"token": "some-token", "new_password": "short"},
        )
        assert response.status_code == 422  # Pydantic validation

    def test_reset_confirm_revokes_app_tokens(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A password reset must bulk-revoke the user's
        app tokens — the password_changed Valkey marker alone never covers
        them (it only gates JWTs and it TTLs out; app tokens carry no
        expiry)."""
        token_payload = json.dumps({"user_id": TEST_USER_ID, "email": TEST_USER_EMAIL})
        mock_valkey.get = AsyncMock(return_value=token_payload)
        mock_valkey.getdel = AsyncMock(return_value=token_payload)
        response = test_client.post(
            "/api/auth/reset-confirm",
            json={"token": "valid-token", "new_password": "cobalt-heron-lantern-42"},
        )
        assert response.status_code == 200

        revoke_calls = [call for call in mock_cur.execute.call_args_list if "UPDATE app_tokens" in call.args[0]]
        assert len(revoke_calls) == 1
        query, params = revoke_calls[0].args
        assert "revoked_at = NOW()" in query
        assert "revoked_at IS NULL" in query
        assert params == (TEST_USER_ID,)


class TestTwoFactorSetup:
    """Tests for POST /api/auth/2fa/setup."""

    def test_setup_returns_secret_and_qr_uri(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        import base64
        from dataclasses import replace

        import api.routers.auth as auth_router

        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        mock_valkey.get = AsyncMock(return_value=None)
        # Temporarily set encryption master key for 2FA setup
        test_key = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")
        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=test_key)
        try:
            response = test_client.post("/api/auth/2fa/setup", headers=auth_headers)
        finally:
            auth_router._config = original_config
        assert response.status_code == 200
        data = response.json()
        assert "secret" in data
        assert "otpauth_uri" in data
        assert "recovery_codes" in data
        assert len(data["recovery_codes"]) == 8
        assert "otpauth://totp/" in data["otpauth_uri"]


class TestTwoFactorVerify:
    """Tests for POST /api/auth/2fa/verify."""

    def test_verify_invalid_challenge_token(self, test_client: TestClient) -> None:
        response = test_client.post(
            "/api/auth/2fa/verify",
            json={"challenge_token": "invalid.token.here", "code": "123456"},
        )
        assert response.status_code == 401


class TestTwoFactorDisable:
    """Tests for POST /api/auth/2fa/disable."""

    def test_disable_requires_auth(self, test_client: TestClient) -> None:
        response = test_client.post(
            "/api/auth/2fa/disable",
            json={"code": "123456", "password": "testpassword"},
        )
        assert response.status_code in (401, 403)


class TestPasswordChangedRevocation:
    """Tests for password_changed_at session revocation in _get_current_user."""

    def test_token_revoked_after_password_change(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """Token issued before password change should be rejected."""
        import base64
        import hashlib
        import hmac
        import time

        from tests.conftest import TEST_JWT_SECRET, TEST_USER_ID

        # Create a JWT with an explicit iat in the past
        old_iat = int(time.time()) - 120

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64url(
            json.dumps(
                {
                    "sub": TEST_USER_ID,
                    "email": "test@example.com",
                    "exp": int(time.time()) + 3600,
                    "iat": old_iat,
                },
                separators=(",", ":"),
            ).encode()
        )
        sig = b64url(hmac.new(TEST_JWT_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest())
        token = f"{header}.{body}.{sig}"

        # password_changed timestamp is AFTER iat
        pw_changed_ts = str(int(time.time()) - 60)

        async def valkey_get_side_effect(key: str) -> str | None:
            if "password_changed:" in key:
                return pw_changed_ts
            return None  # jti not revoked

        mock_valkey.get = AsyncMock(side_effect=valkey_get_side_effect)
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())

        response = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401

    def test_token_valid_when_no_password_change(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """Token should work when no password change recorded."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())

        response = test_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {make_test_jwt()}"},
        )
        assert response.status_code == 200

    def test_me_tells_the_caller_the_address_the_service_resolved_for_it(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """One account is enough to see whether the proxy chain is trusted; the answer is for the caller only."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        client = TestClient(test_client.app, client=("2001:db8:7:7::9", 50000))
        response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {make_test_jwt()}"})
        assert response.status_code == 200
        assert response.json()["client_address"] == "2001:db8:7:7::9"
        assert response.headers["cache-control"] == "no-store"

    def test_a_forged_forwarded_for_is_not_the_address_it_reports(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        mock_valkey.get = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        client = TestClient(test_client.app, client=("198.51.100.4", 50000))
        response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {make_test_jwt()}", "X-Forwarded-For": "192.0.2.99"})
        assert response.json()["client_address"] == "198.51.100.4"


class TestTwoFactorRecovery:
    """Tests for POST /api/auth/2fa/recovery."""

    def test_recovery_invalid_challenge(self, test_client: TestClient) -> None:
        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": "bad.token.here", "code": "some-recovery-code"},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Login with 2FA enabled (lines 182-187)
# ---------------------------------------------------------------------------


class TestLoginWith2FA:
    """Tests for the 2FA challenge flow triggered during login."""

    def test_login_with_totp_enabled_returns_challenge(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Login with totp_enabled=True should return challenge token, not access token."""
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = True
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.setex = AsyncMock()

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "testpassword"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data.get("requires_2fa") is True
        assert "challenge_token" in data
        assert "message" in data
        # Verify challenge JTI was stored in Valkey
        mock_valkey.setex.assert_called()
        call_args = mock_valkey.setex.call_args
        assert "2fa_challenge:" in call_args[0][0]

    def test_login_with_totp_enabled_but_no_valkey_returns_503(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        """Login with totp_enabled=True but Valkey unavailable should return 503."""
        import api.routers.auth as _auth_router

        user_row = make_sample_user_row()
        user_row["totp_enabled"] = True
        mock_cur.fetchone = AsyncMock(return_value=user_row)

        original_valkey = _auth_router._valkey
        _auth_router._valkey = None
        try:
            response = test_client.post(
                "/api/auth/login",
                json={"email": TEST_USER_EMAIL, "password": "testpassword"},
            )
            assert response.status_code == 503
            assert "Valkey required for 2FA" in response.json()["detail"]
        finally:
            _auth_router._valkey = original_valkey

    def test_login_without_totp_returns_access_token(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Login without totp_enabled should return access token directly."""
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = False
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "testpassword"},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "requires_2fa" not in data


# ---------------------------------------------------------------------------
# 2FA Setup — encryption not configured (line 342)
# ---------------------------------------------------------------------------


class TestTwoFactorSetupEncryption:
    """Additional tests for POST /api/auth/2fa/setup."""

    def test_setup_returns_503_when_encryption_not_configured(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        """Setup should fail with 503 if encryption_master_key is not set."""
        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=None)
        try:
            response = test_client.post("/api/auth/2fa/setup", headers=auth_headers)
        finally:
            auth_router._config = original_config
        assert response.status_code == 503
        assert "Encryption" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 2FA Confirm (lines 420-430)
# ---------------------------------------------------------------------------


class TestTwoFactorConfirm:
    """Tests for POST /api/auth/2fa/confirm."""

    def test_confirm_happy_path_enables_totp(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Valid TOTP code confirms setup and enables totp_enabled=TRUE."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret})
        mock_valkey.get = AsyncMock(return_value=None)

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": valid_code},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        assert "enabled" in response.json()["message"].lower()

    def test_confirm_invalid_code_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Invalid TOTP code should return 400."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret})
        mock_valkey.get = AsyncMock(return_value=None)

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 400
        assert "Invalid TOTP" in response.json()["detail"]

    def test_confirm_no_setup_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Confirm without prior setup (no totp_secret) should return 400."""
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": None})
        mock_valkey.get = AsyncMock(return_value=None)

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": "123456"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 400
        assert "2FA not set up" in response.json()["detail"]

    def test_confirm_no_row_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """No DB row at all should also return 400."""
        mock_cur.fetchone = AsyncMock(return_value=None)
        mock_valkey.get = AsyncMock(return_value=None)

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": "123456"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 400

    def test_confirm_no_encryption_returns_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Confirm without encryption key should return 503."""
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": "some_encrypted_secret"})
        mock_valkey.get = AsyncMock(return_value=None)

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=None)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": "123456"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 503

    def test_confirm_refuses_on_concurrent_disable_race(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """If a concurrent twofa_disable commits between
        confirm's SELECT and its enable UPDATE, the guarded
        `AND totp_secret = %s` matches zero rows — confirm must reject with
        409 rather than landing totp_enabled=TRUE against a NULLed secret
        (which would permanently lock the account out: login demands 2FA but
        neither twofa_verify nor twofa_recovery could ever satisfy it)."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret})
        mock_valkey.get = AsyncMock(return_value=None)
        # The code is verified against the secret read above, but a concurrent
        # disable clears totp_secret before the enable UPDATE runs, so the
        # guarded WHERE matches no row.
        mock_cur.rowcount = 0

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": valid_code},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 409

    def test_confirm_enable_update_is_guarded_on_secret(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The enable UPDATE must bind the exact secret read at the top of the
        handler, not perform a blind write."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret})
        mock_valkey.get = AsyncMock(return_value=None)
        mock_cur.rowcount = 1

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/confirm",
                headers=auth_headers,
                json={"code": valid_code},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        enable_calls = [call for call in mock_cur.execute.call_args_list if "totp_enabled = TRUE" in call.args[0]]
        assert len(enable_calls) == 1
        query, params = enable_calls[0].args
        assert "AND totp_secret = %s" in query
        assert params == (TEST_USER_ID, encrypted_secret)


# ---------------------------------------------------------------------------
# 2FA Verify — TOTP login verification (lines 433-499)
# ---------------------------------------------------------------------------


class TestTwoFactorVerifyFull:
    """Additional tests for POST /api/auth/2fa/verify."""

    def test_verify_happy_path_returns_access_token(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Valid challenge token and valid TOTP code should return access token."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_valkey.delete = AsyncMock()
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": valid_code},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"
        # Only now, with the second factor proven, is the address remembered as one the account signs in from.
        from api import login_throttle

        remembered = [c for c in mock_valkey.eval.await_args_list if c.args[0] == login_throttle._REMEMBER_ADDRESS]
        assert [c.args[2:4] for c in remembered] == [(login_throttle.known_key(TEST_USER_ID), f"password_changed:{TEST_USER_ID}")]

    def test_verify_invalid_totp_code_returns_401_and_increments_attempts(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Invalid TOTP code should return 401 and increment failed attempts."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        assert "Invalid TOTP" in response.json()["detail"]
        # DB update should have been called to increment attempts
        mock_cur.execute.assert_called()

    def test_verify_account_locked_returns_429(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Account locked due to too many failed attempts should return 429."""
        from datetime import UTC, datetime, timedelta

        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        # locked_until is in the future
        locked_until = datetime.now(UTC) + timedelta(minutes=10)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 5,
                "totp_locked_until": locked_until,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "123456"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 429
        assert "locked" in response.json()["detail"].lower()

    def test_verify_challenge_expired_returns_401(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        """Missing challenge token in Valkey should return 401."""
        challenge_token = _make_challenge_token()
        # Valkey returns None — challenge expired or not found
        mock_valkey.get = AsyncMock(return_value=None)
        mock_valkey.getdel = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/verify",
            json={"challenge_token": challenge_token, "code": "123456"},
        )
        assert response.status_code == 401
        assert "expired" in response.json()["detail"].lower() or "used" in response.json()["detail"].lower()

    def test_verify_five_failures_triggers_lockout(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """5th failed attempt should trigger 15-minute lockout via SQL update."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 4,  # This is the 5th attempt
                "totp_locked_until": None,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        # The SQL executed should include the lockout interval
        executed_sqls = [str(call) for call in mock_cur.execute.call_args_list]
        assert any("15 minutes" in sql for sql in executed_sqls)

    def test_verify_wrong_token_type_returns_401(
        self,
        test_client: TestClient,
    ) -> None:
        """Challenge token with wrong type claim should return 401."""
        # Use a regular access token (not a 2fa_challenge type)
        regular_token = make_test_jwt()
        response = test_client.post(
            "/api/auth/2fa/verify",
            json={"challenge_token": regular_token, "code": "123456"},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# 2FA Recovery (lines 521-579)
# ---------------------------------------------------------------------------


class TestTwoFactorRecoveryFull:
    """Additional tests for POST /api/auth/2fa/recovery."""

    def _make_recovery_setup(self) -> tuple[list[str], list[str]]:
        """Generate recovery codes and return (plaintext_codes, hashed_codes)."""
        plaintext_codes, hashed_codes = generate_recovery_codes()
        return plaintext_codes, hashed_codes

    def test_recovery_happy_path_returns_access_token(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Valid challenge + valid recovery code should return access token and remove used code."""
        plaintext_codes, hashed_codes = self._make_recovery_setup()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_valkey.delete = AsyncMock()
        mock_cur.fetchone = AsyncMock(return_value={"totp_recovery_codes": json.dumps(hashed_codes)})

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": plaintext_codes[0]},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

    def test_recovery_success_resets_totp_lockout_state(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A successful recovery must reset
        totp_failed_attempts/totp_locked_until in the same UPDATE that redeems
        the code — otherwise stale lockout state survives the recovery login
        and can 429 a subsequent CORRECT TOTP code."""
        plaintext_codes, hashed_codes = self._make_recovery_setup()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_valkey.delete = AsyncMock()
        mock_cur.fetchone = AsyncMock(return_value={"totp_recovery_codes": json.dumps(hashed_codes)})

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": plaintext_codes[0]},
        )
        assert response.status_code == 200

        executed = " ".join(str(call) for call in mock_cur.execute.call_args_list)
        assert "totp_failed_attempts = 0" in executed
        assert "totp_locked_until = NULL" in executed

    def test_recovery_getdel_race_returns_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A concurrent request that already consumed the
        challenge (getdel -> None) must reject this one with 401, mirroring
        twofa_verify's identical check. Previously the getdel return value was
        discarded entirely, so a single challenge token backed by two
        recovery codes could mint two independent access tokens."""
        plaintext_codes, hashed_codes = self._make_recovery_setup()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        # getdel returns None — another concurrent request already consumed
        # this challenge (e.g. via a parallel twofa_verify or twofa_recovery
        # call) between the existence check and this consume.
        mock_valkey.getdel = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(return_value={"totp_recovery_codes": json.dumps(hashed_codes)})

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": plaintext_codes[0]},
        )
        assert response.status_code == 401
        assert "Challenge expired or already used" in response.json()["detail"]

    def test_recovery_invalid_code_returns_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Invalid recovery code should return 401."""
        _plaintext_codes, _hashed_codes = self._make_recovery_setup()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        # The atomic UPDATE ... WHERE totp_recovery_codes ? %s matches no row for
        # an unknown code, so RETURNING yields nothing (fetchone -> None).
        mock_cur.fetchone = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": "invalid-recovery-code-xyz"},
        )
        assert response.status_code == 401
        assert "Invalid recovery code" in response.json()["detail"]
        # A rejected code must NOT burn the challenge — getdel is only called on success.
        mock_valkey.getdel.assert_not_called()

    def test_recovery_last_code_includes_warning(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Using the last recovery code should include a warning in the response."""
        # Only one recovery code remaining
        plaintext_codes, _ = self._make_recovery_setup()
        last_code = plaintext_codes[0]
        last_hashed = [hash_recovery_code(last_code)]
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_valkey.delete = AsyncMock()
        # After the atomic UPDATE removes the last code, RETURNING yields an empty array.
        _ = last_hashed
        mock_cur.fetchone = AsyncMock(return_value={"totp_recovery_codes": json.dumps([])})

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": last_code},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "warning" in data
        assert "last recovery code" in data["warning"].lower()

    def test_recovery_no_codes_available_returns_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """No recovery codes stored should return 401."""
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        # No stored codes -> the guarded UPDATE matches no row -> RETURNING None.
        mock_cur.fetchone = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": "some-code"},
        )
        assert response.status_code == 401

    def test_recovery_no_user_row_returns_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """No user row should return 401."""
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": "some-code"},
        )
        assert response.status_code == 401

    def test_recovery_wrong_token_type_returns_401(
        self,
        test_client: TestClient,
    ) -> None:
        """Regular access token (not 2fa_challenge type) should return 401."""
        regular_token = make_test_jwt()
        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": regular_token, "code": "some-recovery-code"},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# 2FA Disable (lines 588-634)
# ---------------------------------------------------------------------------


class TestTwoFactorDisableFull:
    """Additional tests for POST /api/auth/2fa/disable."""

    def test_disable_happy_path(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Valid TOTP code + correct password should disable 2FA."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        # Build user row with hashed password matching "testpassword"
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = True
        user_row["totp_secret"] = encrypted_secret
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/disable",
                headers=auth_headers,
                json={"code": valid_code, "password": "testpassword"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        assert "disabled" in response.json()["message"].lower()

    def test_disable_wrong_password_returns_401(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Wrong password should return 401."""
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = True
        user_row["totp_secret"] = "some-encrypted-secret"
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/disable",
            headers=auth_headers,
            json={"code": "123456", "password": "wrongpassword"},
        )
        assert response.status_code == 401
        assert "Incorrect password" in response.json()["detail"]

    def test_disable_wrong_totp_code_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Wrong TOTP code should return 400."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = True
        user_row["totp_secret"] = encrypted_secret
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/disable",
                headers=auth_headers,
                json={"code": "000000", "password": "testpassword"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 400
        assert "Invalid TOTP" in response.json()["detail"]

    def test_disable_totp_not_enabled_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Trying to disable 2FA when it's not enabled should return 400."""
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = False
        user_row["totp_secret"] = None
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/disable",
            headers=auth_headers,
            json={"code": "123456", "password": "testpassword"},
        )
        assert response.status_code == 400
        assert "not enabled" in response.json()["detail"].lower()

    def test_disable_user_not_found_returns_404(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """If user not found in DB, should return 404."""
        mock_cur.fetchone = AsyncMock(return_value=None)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/disable",
            headers=auth_headers,
            json={"code": "123456", "password": "testpassword"},
        )
        assert response.status_code == 404

    @pytest.mark.parametrize("totp_enabled,totp_secret", [(True, None), (False, "some-secret")])
    def test_disable_inconsistent_state_returns_400(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        totp_enabled: bool,
        totp_secret: str | None,
    ) -> None:
        """Inconsistent state (enabled but no secret, or secret but not enabled) returns 400."""
        user_row = make_sample_user_row()
        user_row["totp_enabled"] = totp_enabled
        user_row["totp_secret"] = totp_secret
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/disable",
            headers=auth_headers,
            json={"code": "123456", "password": "testpassword"},
        )
        assert response.status_code == 400


class TestTwoFactorVerifyEdgeCases:
    """Edge cases for 2FA verify that aren't covered."""

    def test_verify_challenge_missing_from_valkey(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        """Challenge token is valid JWT but not in Valkey (expired/used)."""

        token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)

        # Valkey returns None for the challenge key (expired)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/verify",
            json={
                "challenge_token": token,
                "code": "123456",
            },
        )
        assert response.status_code == 401

    def test_verify_user_2fa_not_configured(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """User found but totp_enabled is False."""
        import json

        token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)

        async def valkey_get(valkey_key: str) -> str | None:
            if "2fa_challenge:" in valkey_key:
                return json.dumps({"user_id": TEST_USER_ID})
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        mock_valkey.getdel = AsyncMock(side_effect=valkey_get)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": None,
                "totp_enabled": False,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        response = test_client.post(
            "/api/auth/2fa/verify",
            json={
                "challenge_token": token,
                "code": "123456",
            },
        )
        assert response.status_code in (400, 401)

    def test_verify_lockout_preserves_challenge(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """Locked-out user should get 429 without consuming the challenge token."""
        import json

        token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)

        async def valkey_get(valkey_key: str) -> str | None:
            if "2fa_challenge:" in valkey_key:
                return json.dumps({"user_id": TEST_USER_ID})
            return None

        mock_valkey.get = AsyncMock(side_effect=valkey_get)
        # getdel should NOT be called when account is locked
        mock_valkey.getdel = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": "encrypted_secret",
                "totp_failed_attempts": 5,
                "totp_locked_until": datetime.now(UTC) + timedelta(minutes=10),
            }
        )

        response = test_client.post(
            "/api/auth/2fa/verify",
            json={"challenge_token": token, "code": "123456"},
        )
        assert response.status_code == 429
        # Challenge was NOT atomically consumed — getdel should not have been called
        mock_valkey.getdel.assert_not_called()

    def test_verify_getdel_race_returns_401(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
        mock_cur: AsyncMock,
    ) -> None:
        """A CORRECT code whose challenge is consumed by a concurrent request before getdel returns 401.

        The challenge is now consumed only after a successful verification
        (verify-then-consume), so this race is only reachable on the success path.
        """
        secret, encrypted_secret = _make_encrypted_totp_secret()
        token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        # getdel returns None — another request consumed the challenge between the
        # existence check and this success-path consume.
        mock_valkey.getdel = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        valid_code = pyotp.TOTP(secret).now()

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": token, "code": valid_code},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        assert "expired" in response.json()["detail"].lower() or "used" in response.json()["detail"].lower()


class TestTwoFactorRecoveryEdgeCases:
    """Edge cases for 2FA recovery."""

    def test_recovery_challenge_missing_from_valkey(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        """Challenge token valid but expired in Valkey."""
        token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)
        mock_valkey.get = AsyncMock(return_value=None)

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={
                "challenge_token": token,
                "code": "some-code",
            },
        )
        assert response.status_code == 401


class TestTwoFactorStateMachineRegressions:
    """Regression tests for the 2FA state-machine fixes: setup races, challenge consumption, and lockout counting."""

    @staticmethod
    def _executed_sql(mock_cur: AsyncMock) -> list[str]:
        return [str(call) for call in mock_cur.execute.call_args_list]

    def test_setup_refuses_when_already_enabled(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Setup must refuse to overwrite a live secret while 2FA is enabled."""
        mock_valkey.get = AsyncMock(return_value=None)
        # SELECT totp_enabled -> TRUE; the guarded UPDATE also matches no row (rowcount 0).
        mock_cur.fetchone = AsyncMock(return_value={"totp_enabled": True})
        mock_cur.rowcount = 0

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post("/api/auth/2fa/setup", headers=auth_headers)
        finally:
            auth_router._config = original_config

        assert response.status_code == 400
        assert "already enabled" in response.json()["detail"].lower()
        # The live secret/recovery-code columns must NOT have been overwritten.
        assert not any("SET totp_secret" in sql for sql in self._executed_sql(mock_cur))

    def test_setup_refuses_on_concurrent_enable_race(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The SELECT sees 2FA disabled, but a concurrent enable wins the race so
        the guarded UPDATE matches zero rows — setup must then reject with 400 rather
        than returning a secret it never persisted."""
        mock_valkey.get = AsyncMock(return_value=None)
        # SELECT totp_enabled -> FALSE (first guard passes), but the guarded UPDATE
        # matches no row because a concurrent request enabled 2FA in between.
        mock_cur.fetchone = AsyncMock(return_value={"totp_enabled": False})
        mock_cur.rowcount = 0

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post("/api/auth/2fa/setup", headers=auth_headers)
        finally:
            auth_router._config = original_config

        assert response.status_code == 400
        assert "already enabled" in response.json()["detail"].lower()
        # The UPDATE was attempted (the race is only detectable post-UPDATE).
        assert any("SET totp_secret" in sql for sql in self._executed_sql(mock_cur))

    def test_setup_update_is_guarded_by_totp_enabled(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The setup UPDATE carries a `totp_enabled IS NOT TRUE` guard against races."""
        mock_valkey.get = AsyncMock(return_value=None)
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        mock_cur.rowcount = 1

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post("/api/auth/2fa/setup", headers=auth_headers)
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        update_sqls = [sql for sql in self._executed_sql(mock_cur) if "SET totp_secret" in sql]
        assert update_sqls, "expected an UPDATE that writes totp_secret"
        assert all("totp_enabled IS NOT TRUE" in sql for sql in update_sqls)

    def test_verify_wrong_code_preserves_challenge(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A wrong TOTP code must NOT consume the challenge (verify-then-consume)."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret, "totp_failed_attempts": 0, "totp_locked_until": None})

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        # The challenge must survive so the user can retry with the same token.
        mock_valkey.getdel.assert_not_called()

    def test_verify_failure_increments_counter_atomically(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The failure counter is incremented in SQL with RETURNING, not read-then-blind-write."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret, "totp_failed_attempts": 0, "totp_locked_until": None})

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        executed = " ".join(self._executed_sql(mock_cur))
        assert "COALESCE(totp_failed_attempts, 0) + 1" in executed
        assert "RETURNING totp_failed_attempts" in executed

    def test_verify_lockout_gate_is_atomic_with_increment(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        mock_conn: AsyncMock,
    ) -> None:
        """The lockout SELECT must take a row lock (FOR
        UPDATE) inside an explicit transaction, so concurrent verify attempts
        for the same user serialize instead of all reading a stale
        pre-increment snapshot."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret, "totp_failed_attempts": 0, "totp_locked_until": None})

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        executed = " ".join(self._executed_sql(mock_cur))
        assert "FOR UPDATE" in executed
        mock_conn.set_autocommit.assert_any_call(False)
        mock_conn.transaction.assert_called()

    def test_verify_failure_resets_counter_after_lock_expiry(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A wrong code after an expired lock window starts the counter fresh, not at 5+1."""
        _secret, encrypted_secret = _make_encrypted_totp_secret()
        challenge_token = _make_challenge_token()

        past = datetime.now(UTC) - timedelta(minutes=1)
        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted_secret, "totp_failed_attempts": 5, "totp_locked_until": past})

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": "000000"},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        executed = " ".join(self._executed_sql(mock_cur))
        # The reset CASE keys off an elapsed lock window.
        assert "totp_locked_until <= NOW()" in executed

    def test_recovery_consumes_code_atomically(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Recovery-code consumption is a single guarded atomic UPDATE."""
        plaintext_codes, _hashed_codes = generate_recovery_codes()
        challenge_token = _make_challenge_token()

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        # RETURNING yields the array after the used code was removed atomically.
        mock_cur.fetchone = AsyncMock(return_value={"totp_recovery_codes": json.dumps([])})

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": plaintext_codes[0]},
        )

        assert response.status_code == 200
        executed = " ".join(self._executed_sql(mock_cur))
        # Set-based removal guarded by membership, in one statement with RETURNING.
        assert "totp_recovery_codes - %s" in executed
        assert "totp_recovery_codes ? %s" in executed
        assert "RETURNING totp_recovery_codes" in executed


class TestChangePassword:
    """Tests for POST /api/auth/change-password."""

    def test_change_password_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Happy path: correct current password, valid new password."""
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "testpassword", "new_password": "cobalt-heron-lantern-42"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Password has been changed"
        assert mock_cur.execute.call_count >= 2
        mock_valkey.setex.assert_called()
        valkey_call_args = mock_valkey.setex.call_args
        assert valkey_call_args[0][0].startswith("password_changed:")
        # The addresses that signed in with the old password are forgotten, inside the change and after it.
        forgotten = [c for c in mock_valkey.delete.await_args_list if c.args == (f"login_known:{TEST_USER_ID}",)]
        assert len(forgotten) == 2
        # ...and then the caller's own address is remembered: they just proved the current password.
        from api import login_throttle

        remembered = [c for c in mock_valkey.eval.await_args_list if c.args[0] == login_throttle._REMEMBER_ADDRESS]
        assert [c.args[2] for c in remembered] == [login_throttle.known_key(TEST_USER_ID)]

    def test_change_password_revokes_app_tokens(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002  # required so setex is stubbed
        auth_headers: dict[str, str],
    ) -> None:
        """Same bulk-revoke contract as reset-confirm."""
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "testpassword", "new_password": "cobalt-heron-lantern-42"},
            headers=auth_headers,
        )
        assert response.status_code == 200

        revoke_calls = [call for call in mock_cur.execute.call_args_list if "UPDATE app_tokens" in call.args[0]]
        assert len(revoke_calls) == 1
        query, params = revoke_calls[0].args
        assert "revoked_at = NOW()" in query
        assert "revoked_at IS NULL" in query
        assert params == (TEST_USER_ID,)

    def test_change_password_wrong_current(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Wrong current password returns 401."""
        mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row())
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "wrongpassword", "new_password": "cobalt-heron-lantern-42"},
            headers=auth_headers,
        )
        assert response.status_code == 401
        assert "Incorrect" in response.json()["detail"]

    def test_change_password_too_short(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        """New password shorter than the minimum returns 422 (validation error)."""
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "testpassword", "new_password": "short"},
            headers=auth_headers,
        )
        assert response.status_code == 422

    def test_change_password_unauthenticated(
        self,
        test_client: TestClient,
    ) -> None:
        """No auth token returns 401."""
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "testpassword", "new_password": "cobalt-heron-lantern-42"},
        )
        assert response.status_code == 401

    def test_change_password_user_not_found(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """User not in DB returns 404."""
        mock_cur.fetchone = AsyncMock(return_value=None)
        response = test_client.post(
            "/api/auth/change-password",
            json={"current_password": "testpassword", "new_password": "cobalt-heron-lantern-42"},
            headers=auth_headers,
        )
        assert response.status_code == 404
        assert response.json()["detail"] == "User not found"


class TestChallengeSurvivesPasswordChange:
    """Regression tests: a 2FA challenge must not outlive a password reset."""

    @staticmethod
    def _valkey_with_password_change(changed_at: int) -> AsyncMock:
        """valkey.get answering both the challenge key and password_changed."""

        async def _get(key: str) -> str | None:
            if key.startswith("2fa_challenge:"):
                return TEST_USER_ID
            if key == f"password_changed:{TEST_USER_ID}":
                return str(changed_at)
            return None

        valkey = AsyncMock()
        valkey.get = AsyncMock(side_effect=_get)
        valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        valkey.setex = AsyncMock()
        valkey.delete = AsyncMock()
        return valkey

    def test_verify_rejects_stale_challenge(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """A challenge minted before a password reset must not mint a token.

        The attacker knows the old password (the exact scenario a reset
        remediates) and holds a phished TOTP code. Before the fix, the challenge
        stayed redeemable for its full 5-minute TTL and the token it minted had
        an `iat` AFTER the password_changed marker, so it validated forever.
        """
        secret, encrypted_secret = _make_encrypted_totp_secret()
        issued_at = int(datetime.now(UTC).timestamp()) - 60
        challenge_token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET, issued_at=issued_at)

        stale = self._valkey_with_password_change(issued_at + 10)
        mock_valkey.get = stale.get
        mock_valkey.getdel = stale.getdel
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": pyotp.TOTP(secret).now()},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401
        assert response.json()["detail"] == "Challenge invalidated by password change"
        mock_valkey.getdel.assert_not_awaited()

    def test_verify_rejects_same_second_change(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """Inclusive comparison: same-second change still invalidates (CLAUDE.md)."""
        secret, encrypted_secret = _make_encrypted_totp_secret()
        issued_at = int(datetime.now(UTC).timestamp()) - 30
        challenge_token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET, issued_at=issued_at)

        stale = self._valkey_with_password_change(issued_at)
        mock_valkey.get = stale.get
        mock_valkey.getdel = stale.getdel
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": pyotp.TOTP(secret).now()},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 401

    def test_recovery_rejects_pre_change_challenge(
        self,
        test_client: TestClient,
        mock_valkey: AsyncMock,
    ) -> None:
        """The recovery-code path carries the identical defect and fix."""
        issued_at = int(datetime.now(UTC).timestamp()) - 60
        challenge_token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET, issued_at=issued_at)

        stale = self._valkey_with_password_change(issued_at + 10)
        mock_valkey.get = stale.get
        mock_valkey.getdel = stale.getdel

        response = test_client.post(
            "/api/auth/2fa/recovery",
            json={"challenge_token": challenge_token, "code": "AAAA-BBBB"},
        )

        assert response.status_code == 401
        assert response.json()["detail"] == "Challenge invalidated by password change"

    def test_verify_token_uses_challenge_iat(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
    ) -> None:
        """The minted access token carries the challenge's iat, not `now`.

        Otherwise a password change landing between the staleness check and the
        mint would produce a token the marker can never invalidate.
        """
        from api.auth import decode_token

        secret, encrypted_secret = _make_encrypted_totp_secret()
        issued_at = int(datetime.now(UTC).timestamp()) - 120
        challenge_token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET, issued_at=issued_at)

        mock_valkey.get = _challenge_only_get()
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "totp_secret": encrypted_secret,
                "totp_failed_attempts": 0,
                "totp_locked_until": None,
            }
        )

        original_config = auth_router._config
        auth_router._config = replace(original_config, encryption_master_key=_TEST_MASTER_KEY)
        try:
            response = test_client.post(
                "/api/auth/2fa/verify",
                json={"challenge_token": challenge_token, "code": pyotp.TOTP(secret).now()},
            )
        finally:
            auth_router._config = original_config

        assert response.status_code == 200
        minted = decode_token(response.json()["access_token"], TEST_JWT_SECRET)
        assert minted["iat"] == issued_at
        assert "pwc" not in minted, "a challenge naming no credential mints a token naming none (the iat rule applies)"

    def test_login_token_iat_precedes_password_read(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        """The login mint is stamped before hashed_password is read.

        PBKDF2 verification takes ~100ms; a password change committing inside
        that window must invalidate the token it produces. The reference
        instant is captured inside the mocked cursor, i.e. at the moment the
        router actually reads the user row, rather than before the request is
        even sent — the router mints `iat` before that read (see
        `credential_issued_at` in api/routers/auth.py), so real-time ordering
        guarantees `iat <= read_at` regardless of which side of a second
        boundary either timestamp lands on. A fixed pre-request snapshot has
        no such guarantee and can tick over a second between capture and mint.
        """
        from api.auth import _hash_password, decode_token

        read_at: list[float] = []

        async def _fetchone() -> dict[str, object]:
            read_at.append(datetime.now(UTC).timestamp())
            return {
                "id": TEST_USER_ID,
                "email": TEST_USER_EMAIL,
                "hashed_password": _hash_password("testpassword"),
                "is_active": True,
                "totp_enabled": False,
            }

        mock_cur.fetchone = AsyncMock(side_effect=_fetchone)

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "testpassword"},
        )

        assert response.status_code == 200
        minted = decode_token(response.json()["access_token"], TEST_JWT_SECRET)
        assert len(read_at) == 1
        assert minted["iat"] <= read_at[0]

    @pytest.mark.parametrize("totp_enabled", [False, True], ids=["access-token", "2fa-challenge"])
    def test_sign_in_names_the_password_changed_at_it_read(self, test_client: TestClient, mock_cur: AsyncMock, totp_enabled: bool) -> None:
        """The token carries the row's ``password_changed_at`` (database clock), which every request compares (gm-catalog-api-fps4)."""
        from api.auth import CREDENTIAL_CLAIM, _hash_password, credential_version, decode_token

        changed = datetime(2026, 12, 1, 9, 30, 0, 123_456, tzinfo=UTC)
        mock_cur.fetchone = AsyncMock(
            return_value={
                "id": TEST_USER_ID,
                "email": TEST_USER_EMAIL,
                "hashed_password": _hash_password("testpassword"),
                "is_active": True,
                "totp_enabled": totp_enabled,
                "password_changed_at": changed,
            }
        )

        response = test_client.post("/api/auth/login", json={"email": TEST_USER_EMAIL, "password": "testpassword"})

        assert response.status_code == 200, response.text
        token = response.json()["challenge_token" if totp_enabled else "access_token"]
        assert decode_token(token, TEST_JWT_SECRET)[CREDENTIAL_CLAIM] == credential_version(changed) == 1_796_117_400_123_456
        sql = str(mock_cur.execute.await_args_list[0].args[0])
        assert "password_changed_at" in sql, "read in the sign-in's own SELECT, not a second query"
