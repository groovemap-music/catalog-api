"""Tests for the API service (api/api.py)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.config import ApiConfig
from tests.conftest import (
    TEST_USER_EMAIL,
    TEST_USER_ID,
    make_test_jwt,
)


class TestB64UrlHelpers:
    """Tests for b64url_encode and b64url_decode (from api.auth)."""

    def test_encode_decode_roundtrip(self) -> None:
        from api.auth import b64url_decode, b64url_encode

        data = b"hello world"
        encoded = b64url_encode(data)
        assert isinstance(encoded, str)
        assert "=" not in encoded  # no padding
        assert b64url_decode(encoded) == data

    def test_encode_produces_urlsafe_chars(self) -> None:
        from api.auth import b64url_encode

        # 0xFF bytes would produce '/' or '+' in standard base64
        data = bytes(range(256))
        encoded = b64url_encode(data)
        assert "+" not in encoded
        assert "/" not in encoded

    def test_decode_handles_missing_padding(self) -> None:
        from api.auth import b64url_decode

        # Standard base64 of b"a" is "YQ==" (2 padding chars)
        # urlsafe without padding is "YQ"
        result = b64url_decode("YQ")
        assert result == b"a"

    def test_decode_no_extra_padding_when_aligned(self) -> None:
        from api.auth import b64url_decode

        # "AAAA" is 4 chars, already aligned — no padding needed
        result = b64url_decode("AAAA")
        assert result == b"\x00\x00\x00"


class TestPasswordHashing:
    """Tests for _hash_password and _verify_password."""

    def test_hash_records_scheme_cost_salt_and_key(self) -> None:
        from api.auth import _hash_password

        hashed = _hash_password("mypassword")
        scheme, iterations, salt, key = hashed.split("$")
        assert scheme == "pbkdf2_sha256"
        assert int(iterations) == 1_000  # the suite's test-only cost (tests/conftest.py)
        bytes.fromhex(salt)
        bytes.fromhex(key)

    def test_production_cost_meets_owasp_minimum(self) -> None:
        import api.auth as auth

        assert auth.PBKDF2_ITERATIONS >= 600_000

    def test_legacy_hash_still_verifies_and_needs_rehash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hashlib
        import os

        import api.auth as auth
        from api.auth import _needs_rehash, _verify_password

        monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
        salt = os.urandom(32)
        legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"old-password-12", salt, 100_000).hex()
        assert _verify_password("old-password-12", legacy) is True
        assert _verify_password("nope", legacy) is False
        assert _needs_rehash(legacy) is True

    def test_current_hash_does_not_need_rehash(self) -> None:
        from api.auth import _hash_password, _needs_rehash

        assert _needs_rehash(_hash_password("whatever-long-pw")) is False

    def test_lower_cost_hash_needs_rehash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import api.auth as auth

        weak = auth._hash_password("pw-for-rehash-test")
        monkeypatch.setattr(auth, "_HASH_ITERATIONS", 2_000)
        assert auth._needs_rehash(weak) is True
        assert auth._verify_password("pw-for-rehash-test", weak) is True

    def test_hash_is_different_each_time(self) -> None:
        from api.auth import _hash_password

        h1 = _hash_password("same")
        h2 = _hash_password("same")
        assert h1 != h2  # different salts

    def test_verify_correct_password(self) -> None:
        from api.auth import _hash_password, _verify_password

        password = "correct-horse-battery-staple"
        hashed = _hash_password(password)
        assert _verify_password(password, hashed) is True

    def test_verify_wrong_password(self) -> None:
        from api.auth import _hash_password, _verify_password

        hashed = _hash_password("correct")
        assert _verify_password("wrong", hashed) is False

    def test_verify_malformed_hash_returns_false(self) -> None:
        from api.auth import _verify_password

        assert _verify_password("password", "not-a-valid-hash") is False
        assert _verify_password("password", "") is False


class TestJwtFunctions:
    """Tests for _create_access_token and _decode_access_token."""

    def test_create_access_token_format(self, test_client: TestClient) -> None:  # noqa: ARG002
        """Token should be header.body.signature format."""
        import api.api as api_module
        from api.api import _create_access_token

        token, expires_in = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        parts = token.split(".")
        assert len(parts) == 3
        assert expires_in == api_module._config.jwt_expire_minutes * 60  # type: ignore[union-attr]

    def test_create_then_decode(self, test_client: TestClient) -> None:  # noqa: ARG002
        import api.api as api_module
        from api.api import _create_access_token
        from api.auth import decode_token

        token, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        payload = decode_token(token, api_module._config.jwt_secret_key)  # type: ignore[union-attr]
        assert payload["sub"] == TEST_USER_ID
        assert payload["email"] == TEST_USER_EMAIL

    def test_decode_wrong_signature_raises(self, test_client: TestClient) -> None:  # noqa: ARG002
        from api.auth import decode_token
        from tests.conftest import TEST_JWT_SECRET

        bad_token = make_test_jwt(secret="wrong-secret")  # noqa: S106
        with pytest.raises(ValueError, match="Invalid token signature"):
            decode_token(bad_token, TEST_JWT_SECRET)

    def test_decode_expired_token_raises(self, test_client: TestClient) -> None:  # noqa: ARG002
        from api.auth import decode_token
        from tests.conftest import TEST_JWT_SECRET

        expired_token = make_test_jwt(exp=1)  # epoch 1970
        with pytest.raises(ValueError, match="expired"):
            decode_token(expired_token, TEST_JWT_SECRET)

    def test_decode_malformed_token_raises(self, test_client: TestClient) -> None:  # noqa: ARG002
        from api.auth import decode_token
        from tests.conftest import TEST_JWT_SECRET

        with pytest.raises(ValueError):
            decode_token("not.enough", TEST_JWT_SECRET)

    def test_create_requires_config(self) -> None:
        import api.api as api_module
        from api.api import _create_access_token

        original = api_module._config
        api_module._config = None
        try:
            with pytest.raises(RuntimeError, match="not initialized"):
                _create_access_token("uid", "email@example.com")
        finally:
            api_module._config = original


class TestGetHealthData:
    """Tests for get_health_data."""

    def test_healthy_when_pool_set(self, test_client: TestClient) -> None:  # noqa: ARG002
        from api.api import get_health_data

        data = get_health_data()
        assert data["status"] == "healthy"
        assert data["service"] == "api"
        assert "timestamp" in data

    def test_starting_when_no_pool(self) -> None:
        import api.api as api_module
        from api.api import get_health_data

        original = api_module._pool
        api_module._pool = None
        try:
            data = get_health_data()
            assert data["status"] == "starting"
        finally:
            api_module._pool = original


class TestHealthEndpoint:
    """Tests for GET /health."""

    def test_health_returns_200(self, test_client: TestClient) -> None:
        response = test_client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["service"] == "api"


class TestRegisterEndpoint:
    """Tests for POST /api/auth/register."""

    def test_register_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:

        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "created_at": datetime.now(UTC),
        }

        response = test_client.post(
            "/api/auth/register",
            json={"email": TEST_USER_EMAIL, "password": "Cobalt-Heron-Lantern-42"},
        )
        assert response.status_code == 201
        data = response.json()
        assert data["message"] == "Registration processed"

    def test_register_disabled_refuses_and_creates_nothing(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        test_api_config: ApiConfig,
    ) -> None:
        """REGISTRATION_ENABLED off: 403, a clear message, and no INSERT is attempted."""
        import dataclasses

        import api.routers.auth as auth_router

        original = auth_router._config
        auth_router._config = dataclasses.replace(test_api_config, registration_enabled=False)
        try:
            mock_cur.execute.reset_mock()
            response = test_client.post(
                "/api/auth/register",
                json={"email": TEST_USER_EMAIL, "password": "Cobalt-Heron-Lantern-42"},
            )
        finally:
            auth_router._config = original
        assert response.status_code == 403
        assert response.json()["detail"] == "Registration is disabled on this server"
        mock_cur.execute.assert_not_called()

    def test_register_refused_when_api_not_configured(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        """No config loaded must fail closed (503), never fall through to creating an account."""
        import api.routers.auth as auth_router

        original = auth_router._config
        auth_router._config = None
        try:
            mock_cur.execute.reset_mock()
            response = test_client.post(
                "/api/auth/register",
                json={"email": TEST_USER_EMAIL, "password": "Cobalt-Heron-Lantern-42"},
            )
        finally:
            auth_router._config = original
        assert response.status_code == 503
        assert response.json()["detail"] == "Service not ready"
        mock_cur.execute.assert_not_called()

    def test_registration_is_off_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unset REGISTRATION_ENABLED means closed; the dataclass default is closed too."""
        from api.config import _env_bool

        monkeypatch.delenv("REGISTRATION_ENABLED", raising=False)
        assert _env_bool("REGISTRATION_ENABLED") is False
        monkeypatch.setenv("REGISTRATION_ENABLED", "true")
        assert _env_bool("REGISTRATION_ENABLED") is True

    def test_register_duplicate_email_returns_201_for_anti_enumeration(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.execute.side_effect = Exception("unique constraint violation")

        response = test_client.post(
            "/api/auth/register",
            json={"email": "dup@example.com", "password": "Cobalt-Heron-Lantern-42"},
        )
        assert response.status_code == 201
        assert response.json()["message"] == "Registration processed"

    def test_register_generic_db_error_500(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.execute.side_effect = Exception("connection reset")

        response = test_client.post(
            "/api/auth/register",
            json={"email": "new@example.com", "password": "Cobalt-Heron-Lantern-42"},
        )
        assert response.status_code == 500

    def test_register_service_not_ready(self) -> None:
        """When _pool is None, register returns 503."""
        from collections.abc import AsyncGenerator
        from contextlib import asynccontextmanager

        from fastapi import FastAPI

        import api.api as api_module
        import api.routers.auth as auth_router
        from api.api import app

        @asynccontextmanager
        async def mock_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
            yield

        original_lifespan = app.router.lifespan_context
        original_pool = api_module._pool
        original_auth_pool = auth_router._pool
        app.router.lifespan_context = mock_lifespan
        api_module._pool = None
        auth_router._pool = None

        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/api/auth/register",
                    json={"email": "x@y.com", "password": "ValidPassword123!"},
                )
            assert response.status_code == 503
        finally:
            api_module._pool = original_pool
            auth_router._pool = original_auth_pool
            app.router.lifespan_context = original_lifespan

    def test_register_fetchone_none_500(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.fetchone.return_value = None

        response = test_client.post(
            "/api/auth/register",
            json={"email": "none@example.com", "password": "Cobalt-Heron-Lantern-42"},
        )
        assert response.status_code == 500

    def test_register_success_avoids_logging_email(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        """The success log must carry user_id, never the
        registrant's email (PII) — no ad-hoc emoji/log rule bypass."""
        from structlog.testing import capture_logs

        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "created_at": datetime.now(UTC),
        }

        with capture_logs() as captured:
            response = test_client.post(
                "/api/auth/register",
                json={"email": TEST_USER_EMAIL, "password": "Cobalt-Heron-Lantern-42"},
            )
        assert response.status_code == 201

        success_events = [entry for entry in captured if "registered" in entry.get("event", "")]
        assert success_events, "expected a registration-success log entry"
        for entry in success_events:
            assert entry.get("user_id") == TEST_USER_ID
            assert TEST_USER_EMAIL not in str(entry.values())


class TestLoginEndpoint:
    """Tests for POST /api/auth/login."""

    def test_login_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        from api.auth import _hash_password

        hashed = _hash_password("correctpassword")
        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "hashed_password": hashed,
        }

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "correctpassword"},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

    def test_login_wrong_password_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        from api.auth import _hash_password

        hashed = _hash_password("correctpassword")
        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "hashed_password": hashed,
        }

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "wrongpassword"},
        )
        assert response.status_code == 401

    def test_login_user_not_found_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        mock_cur.fetchone.return_value = None

        response = test_client.post(
            "/api/auth/login",
            json={"email": "notfound@example.com", "password": "somepassword"},
        )
        assert response.status_code == 401

    def test_login_inactive_user_401(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        from api.auth import _hash_password

        hashed = _hash_password("password")
        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": False,
            "hashed_password": hashed,
        }

        response = test_client.post(
            "/api/auth/login",
            json={"email": TEST_USER_EMAIL, "password": "password"},
        )
        assert response.status_code == 401

    def test_login_success_does_not_log_email(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
    ) -> None:
        """Sibling of the registration leak — the
        high-volume per-session login log must also carry user_id, not email."""
        from structlog.testing import capture_logs

        from api.auth import _hash_password

        hashed = _hash_password("correctpassword")
        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "hashed_password": hashed,
        }

        with capture_logs() as captured:
            response = test_client.post(
                "/api/auth/login",
                json={"email": TEST_USER_EMAIL, "password": "correctpassword"},
            )
        assert response.status_code == 200

        success_events = [entry for entry in captured if "logged in" in entry.get("event", "")]
        assert success_events, "expected a login-success log entry"
        for entry in success_events:
            assert entry.get("user_id") == TEST_USER_ID
            assert TEST_USER_EMAIL not in str(entry.values())


class TestMeEndpoint:
    """Tests for GET /api/auth/me."""

    def test_get_me_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:

        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "created_at": datetime.now(UTC),
        }

        response = test_client.get("/api/auth/me", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["email"] == TEST_USER_EMAIL

    def test_get_me_user_not_found_404(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        mock_cur.fetchone.return_value = None

        response = test_client.get("/api/auth/me", headers=auth_headers)
        assert response.status_code == 404

    def test_get_me_no_auth(self, test_client: TestClient) -> None:
        response = test_client.get("/api/auth/me")
        assert response.status_code in (401, 403)

    def test_get_me_invalid_token_401(self, test_client: TestClient) -> None:
        response = test_client.get(
            "/api/auth/me",
            headers={"Authorization": "Bearer not.a.valid.token"},
        )
        assert response.status_code == 401


class TestDiscogsOAuthEndpoints:
    """Tests for Discogs OAuth authorize/verify/status/revoke endpoints."""

    def test_authorize_discogs_no_credentials_503(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """When Discogs keys are not in app_config, returns 503 and logs why."""
        from structlog.testing import capture_logs

        mock_cur.fetchone.return_value = None  # no config rows

        with capture_logs() as captured:
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
        assert response.status_code == 503
        assert response.json()["detail"] == ("Discogs app credentials not configured. Ask an admin to run catalog-setup on the API container.")

        events = [e for e in captured if e.get("alert") == "discogs_app_credentials_not_configured"]
        assert len(events) == 1
        assert events[0]["log_level"] == "error"
        assert events[0]["event"] == "❌ Discogs app credentials not configured — run catalog-setup"
        assert events[0]["user_id"] == TEST_USER_ID

    def test_verify_discogs_no_credentials_503(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """When Discogs keys are not in app_config, verify returns 503 and logs why."""
        from structlog.testing import capture_logs

        mock_cur.fetchall.return_value = []  # no config rows

        with capture_logs() as captured:
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "tok", "oauth_verifier": "verif"},
            )
        assert response.status_code == 503
        assert response.json()["detail"] == "Discogs app credentials not configured"

        events = [e for e in captured if e.get("alert") == "discogs_app_credentials_not_configured"]
        assert len(events) == 1
        assert events[0]["log_level"] == "error"
        assert events[0]["event"] == "❌ Discogs app credentials not configured — run catalog-setup"
        assert events[0]["user_id"] == TEST_USER_ID
        # No credential material may appear in the log entry.
        assert "consumer" not in str(events[0]).lower()

    def test_authorize_discogs_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002
        auth_headers: dict[str, str],
    ) -> None:
        from unittest.mock import patch

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "consumer_key_value"},
            {"key": "discogs_consumer_secret", "value": "consumer_secret_value"},
        ]

        with patch(
            "api.api.request_oauth_token",
            new=AsyncMock(return_value={"oauth_token": "reqtok", "oauth_token_secret": "reqsec"}),
        ):
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert "authorize_url" in data
        assert data["state"] == "reqtok"

    def test_authorize_discogs_oauth_error_502(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        from api.services.discogs import DiscogsOAuthError

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]

        with patch(
            "api.api.request_oauth_token",
            new=AsyncMock(side_effect=DiscogsOAuthError("failed")),
        ):
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)

        assert response.status_code == 502

    def test_authorize_discogs_passes_configured_callback_url(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002
        auth_headers: dict[str, str],
    ) -> None:
        """When DISCOGS_OAUTH_CALLBACK_URL is set, the endpoint forwards it to request_oauth_token."""
        import dataclasses

        import api.api as api_module

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "consumer_key_value"},
            {"key": "discogs_consumer_secret", "value": "consumer_secret_value"},
        ]

        callback = "https://example.com/oauth-discogs-callback.html"
        original_config = api_module._config
        api_module._config = dataclasses.replace(api_module._config, discogs_oauth_callback_url=callback)

        mock_request = AsyncMock(return_value={"oauth_token": "reqtok", "oauth_token_secret": "reqsec"})
        try:
            with patch("api.api.request_oauth_token", new=mock_request):
                response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
        finally:
            api_module._config = original_config

        assert response.status_code == 200
        assert mock_request.await_args.kwargs.get("callback_url") == callback

    def test_authorize_discogs_omits_callback_when_unset(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002
        auth_headers: dict[str, str],
    ) -> None:
        """When DISCOGS_OAUTH_CALLBACK_URL is None, the OOB fallback (callback_url=None) is used."""
        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "consumer_key_value"},
            {"key": "discogs_consumer_secret", "value": "consumer_secret_value"},
        ]

        mock_request = AsyncMock(return_value={"oauth_token": "reqtok", "oauth_token_secret": "reqsec"})
        with patch("api.api.request_oauth_token", new=mock_request):
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)

        assert response.status_code == 200
        assert mock_request.await_args.kwargs.get("callback_url") is None

    def test_authorize_discogs_response_signals_callback_mode(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,  # noqa: ARG002
        auth_headers: dict[str, str],
    ) -> None:
        """The authorize response includes callback_mode so the frontend knows which flow to use."""
        import dataclasses

        import api.api as api_module

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]

        # With callback URL configured → "callback" mode
        original_config = api_module._config
        api_module._config = dataclasses.replace(api_module._config, discogs_oauth_callback_url="https://example.com/cb.html")
        try:
            with patch(
                "api.api.request_oauth_token",
                new=AsyncMock(return_value={"oauth_token": "reqtok", "oauth_token_secret": "reqsec"}),
            ):
                response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
            assert response.status_code == 200
            assert response.json()["callback_mode"] == "callback"
        finally:
            api_module._config = original_config

        # Without callback URL → "oob" mode
        with patch(
            "api.api.request_oauth_token",
            new=AsyncMock(return_value={"oauth_token": "reqtok2", "oauth_token_secret": "reqsec2"}),
        ):
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["callback_mode"] == "oob"

    def test_verify_discogs_success(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]
        mock_cur.fetchone.return_value = {"id": 1}

        def _valkey_get(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return "reqsecret"
            return None

        mock_valkey.get = AsyncMock(side_effect=_valkey_get)
        mock_valkey.delete = AsyncMock(return_value=1)

        with (
            patch(
                "api.api.exchange_oauth_verifier",
                new=AsyncMock(return_value={"oauth_token": "acctok", "oauth_token_secret": "accsec"}),
            ),
            patch(
                "api.api.fetch_discogs_identity",
                new=AsyncMock(return_value={"username": "discogs_user", "id": 12345}),
            ),
        ):
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "reqtok", "oauth_verifier": "verif123"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["connected"] is True
        assert data["discogs_username"] == "discogs_user"

    def test_verify_discogs_state_not_found_400(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]
        mock_valkey.getdel.return_value = None  # state expired

        response = test_client.post(
            "/api/oauth/verify/discogs",
            headers=auth_headers,
            json={"state": "expired_state", "oauth_verifier": "verif"},
        )
        assert response.status_code == 400

    def test_discogs_status_connected(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:

        mock_cur.fetchone.return_value = {
            "provider_username": "discogs_user",
            "provider_user_id": "12345",
            "updated_at": datetime.now(UTC),
        }

        response = test_client.get("/api/oauth/status/discogs", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["connected"] is True
        assert data["discogs_username"] == "discogs_user"

    def test_discogs_status_not_connected(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        mock_cur.fetchone.return_value = None

        response = test_client.get("/api/oauth/status/discogs", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["connected"] is False

    def test_revoke_discogs_success(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        response = test_client.delete("/api/oauth/revoke/discogs", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["revoked"] is True

    def test_authorize_discogs_service_not_ready_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        """Returns 503 when Valkey is None."""
        import api.api as api_module

        original_valkey = api_module._valkey
        api_module._valkey = None
        try:
            response = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
            assert response.status_code == 503
        finally:
            api_module._valkey = original_valkey

    def test_verify_discogs_service_not_ready_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        """Returns 503 when Valkey is None."""
        import api.api as api_module

        original_valkey = api_module._valkey
        api_module._valkey = None
        try:
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "tok", "oauth_verifier": "verif"},
            )
            assert response.status_code == 503
        finally:
            api_module._valkey = original_valkey

    def test_verify_discogs_exchange_error_400(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Returns 400 when exchange_oauth_verifier raises DiscogsOAuthError."""
        from api.services.discogs import DiscogsOAuthError

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]

        def _valkey_get_exchange(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return "reqsecret"
            return None

        mock_valkey.get = AsyncMock(side_effect=_valkey_get_exchange)
        mock_valkey.delete = AsyncMock(return_value=1)

        with patch(
            "api.api.exchange_oauth_verifier",
            new=AsyncMock(side_effect=DiscogsOAuthError("bad verifier")),
        ):
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "tok", "oauth_verifier": "bad"},
            )
        assert response.status_code == 400

    def test_discogs_status_service_not_ready_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        import api.api as api_module

        original_pool = api_module._pool
        api_module._pool = None
        try:
            response = test_client.get("/api/oauth/status/discogs", headers=auth_headers)
            assert response.status_code == 503
        finally:
            api_module._pool = original_pool

    def test_revoke_discogs_service_not_ready_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        import api.api as api_module

        original_pool = api_module._pool
        api_module._pool = None
        try:
            response = test_client.delete("/api/oauth/revoke/discogs", headers=auth_headers)
            assert response.status_code == 503
        finally:
            api_module._pool = original_pool


class TestGetCurrentUser:
    """Tests for the _get_current_user dependency."""

    def test_get_current_user_config_none_503(self) -> None:
        """When _config is None, protected endpoint returns 503."""
        from collections.abc import AsyncGenerator
        from contextlib import asynccontextmanager

        from fastapi import FastAPI

        import api.api as api_module
        from api.api import app

        @asynccontextmanager
        async def mock_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
            yield

        original_lifespan = app.router.lifespan_context
        original_config = api_module._config
        app.router.lifespan_context = mock_lifespan
        api_module._config = None
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(
                    "/api/auth/me",
                    headers={"Authorization": "Bearer a.b.c"},
                )
            assert response.status_code in (401, 503)
        finally:
            api_module._config = original_config
            app.router.lifespan_context = original_lifespan

    def test_get_current_user_no_sub_in_token_401(
        self,
        test_client: TestClient,
    ) -> None:
        """A valid-signature token with no 'sub' claim returns 401."""
        import base64
        import hashlib
        import hmac
        import json

        from tests.conftest import TEST_JWT_SECRET

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64url(json.dumps({"email": "x@y.com", "exp": 9_999_999_999}, separators=(",", ":")).encode())
        signing_input = f"{header}.{body}".encode("ascii")
        sig = b64url(hmac.new(TEST_JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
        token = f"{header}.{body}.{sig}"

        response = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401

    def test_get_current_user_challenge_token_401(
        self,
        test_client: TestClient,
    ) -> None:
        """Regression: a 2FA challenge token must NOT authenticate _get_current_user endpoints."""
        import base64
        import hashlib
        import hmac
        import json

        from tests.conftest import TEST_JWT_SECRET

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64url(
            json.dumps(
                {"sub": "user-1", "email": "x@y.com", "exp": 9_999_999_999, "type": "2fa_challenge", "jti": "chal:me-test"},
                separators=(",", ":"),
            ).encode()
        )
        signing_input = f"{header}.{body}".encode("ascii")
        sig = b64url(hmac.new(TEST_JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
        token = f"{header}.{body}.{sig}"

        response = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401


class TestLoginServiceNotReady:
    """Test login 503 when pool/config is None."""

    def test_login_pool_none_503(self) -> None:
        from collections.abc import AsyncGenerator
        from contextlib import asynccontextmanager

        from fastapi import FastAPI

        import api.api as api_module
        import api.routers.auth as auth_router
        from api.api import app

        @asynccontextmanager
        async def mock_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
            yield

        original_lifespan = app.router.lifespan_context
        original_pool = api_module._pool
        original_auth_pool = auth_router._pool
        app.router.lifespan_context = mock_lifespan
        api_module._pool = None
        auth_router._pool = None
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/api/auth/login",
                    json={"email": "x@y.com", "password": "password"},
                )
            assert response.status_code == 503
        finally:
            api_module._pool = original_pool
            auth_router._pool = original_auth_pool
            app.router.lifespan_context = original_lifespan


class TestGetAppConfig:
    """Tests for _get_app_config."""

    @pytest.mark.asyncio
    async def test_returns_none_when_pool_is_none(self) -> None:
        """Line 404: _get_app_config returns None when _pool is None."""
        import api.api as api_module
        from api.api import _get_app_config

        original = api_module._pool
        api_module._pool = None
        try:
            result = await _get_app_config("any_key")
            assert result is None
        finally:
            api_module._pool = original


class TestVerifyDiscogsNoCredentials:
    """Test verify_discogs 503 when app credentials not configured."""

    def test_verify_discogs_no_credentials_503(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Line 487: verify_discogs raises 503 when consumer_key/secret not in app_config."""
        mock_cur.fetchone.return_value = None  # _get_app_config returns None

        response = test_client.post(
            "/api/oauth/verify/discogs",
            headers=auth_headers,
            json={"state": "reqtok", "oauth_verifier": "verif123"},
        )
        assert response.status_code == 503


class TestGetMeNoSub:
    """Test get_me line 373: raises 401 when current_user has no sub."""

    def test_get_me_no_sub_401(self, test_client: TestClient) -> None:
        """Line 373: get_me raises 401 when current_user lacks 'sub'."""
        from api.api import app
        from api.routers.auth import _require_user

        async def override_no_sub() -> dict[str, str]:
            return {"email": "x@y.com"}

        app.dependency_overrides[_require_user] = override_no_sub
        try:
            response = test_client.get("/api/auth/me")
            assert response.status_code == 401
        finally:
            del app.dependency_overrides[_require_user]


class TestGetMeServiceEdgeCases:
    """Additional get_me edge cases."""

    def test_get_me_pool_none_503(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
    ) -> None:
        import api.api as api_module
        import api.routers.auth as auth_router

        original_pool = api_module._pool
        original_auth_pool = auth_router._pool
        api_module._pool = None
        auth_router._pool = None
        try:
            response = test_client.get("/api/auth/me", headers=auth_headers)
            assert response.status_code == 503
        finally:
            api_module._pool = original_pool
            auth_router._pool = original_auth_pool

    def test_get_me_no_sub_in_valid_token_401(
        self,
        test_client: TestClient,
    ) -> None:
        """Token valid signature but missing 'sub' → 401."""
        import base64
        import hashlib
        import hmac
        import json

        from tests.conftest import TEST_JWT_SECRET

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64url(json.dumps({"email": "x@y.com", "exp": 9_999_999_999}, separators=(",", ":")).encode())
        signing_input = f"{header}.{body}".encode("ascii")
        sig = b64url(hmac.new(TEST_JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
        token = f"{header}.{body}.{sig}"
        response = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401


class TestLogoutEndpoint:
    """Tests for POST /api/auth/logout."""

    def test_logout_no_auth_returns_401(self, test_client: TestClient) -> None:
        response = test_client.post("/api/auth/logout")
        assert response.status_code in (401, 403)

    def test_logout_success(self, test_client: TestClient, auth_headers: dict[str, str]) -> None:
        response = test_client.post("/api/auth/logout", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["logged_out"] is True

    def test_logout_revokes_jti_in_valkey(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        from api.api import _create_access_token

        token, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        response = test_client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        mock_valkey.setex.assert_awaited_once()
        assert mock_valkey.setex.call_args[0][0].startswith("revoked:jti:")

    def test_logout_valkey_none_succeeds_gracefully(self, test_client: TestClient, auth_headers: dict[str, str]) -> None:
        import api.api as api_module

        original = api_module._valkey
        api_module._valkey = None
        try:
            response = test_client.post("/api/auth/logout", headers=auth_headers)
            assert response.status_code == 200
        finally:
            api_module._valkey = original


class TestJtiBlacklist:
    """Tests for JTI blacklist check in _get_current_user."""

    def test_revoked_jti_returns_401(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        from api.api import _create_access_token

        token, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        mock_valkey.get.return_value = "1"  # jti is revoked
        response = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401

    def test_non_revoked_jti_allows_access(
        self, test_client: TestClient, mock_valkey: AsyncMock, mock_cur: AsyncMock, auth_headers: dict[str, str]
    ) -> None:
        from datetime import UTC, datetime

        mock_valkey.get.return_value = None  # not revoked
        mock_cur.fetchone.return_value = {
            "id": TEST_USER_ID,
            "email": TEST_USER_EMAIL,
            "is_active": True,
            "created_at": datetime.now(UTC),
        }
        response = test_client.get("/api/auth/me", headers=auth_headers)
        assert response.status_code == 200

    def test_create_access_token_includes_jti(self, test_client: TestClient) -> None:  # noqa: ARG002
        import api.api as api_module
        from api.api import _create_access_token
        from api.auth import decode_token

        token, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        payload = decode_token(token, api_module._config.jwt_secret_key)  # type: ignore[union-attr]
        assert "jti" in payload
        assert isinstance(payload["jti"], str)
        assert len(payload["jti"]) > 0

    def test_jti_is_unique_per_token(self, test_client: TestClient) -> None:  # noqa: ARG002
        import api.api as api_module
        from api.api import _create_access_token
        from api.auth import decode_token

        t1, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        t2, _ = _create_access_token(TEST_USER_ID, TEST_USER_EMAIL)
        assert decode_token(t1, api_module._config.jwt_secret_key)["jti"] != decode_token(t2, api_module._config.jwt_secret_key)["jti"]  # type: ignore[union-attr]


class TestSecurityHeaders:
    """Tests for security headers middleware."""

    def test_x_content_type_options_nosniff(self, test_client: TestClient) -> None:
        response = test_client.get("/health")
        assert response.headers.get("x-content-type-options") == "nosniff"

    def test_x_frame_options_deny(self, test_client: TestClient) -> None:
        response = test_client.get("/health")
        assert response.headers.get("x-frame-options") == "DENY"

    def test_referrer_policy(self, test_client: TestClient) -> None:
        response = test_client.get("/health")
        assert response.headers.get("referrer-policy") == "strict-origin-when-cross-origin"

    def test_permissions_policy(self, test_client: TestClient) -> None:
        response = test_client.get("/health")
        assert "geolocation=()" in response.headers.get("permissions-policy", "")


class TestVerifyDiscogsOAuthErrorPreservesValkeyState:
    """Test that DiscogsOAuthError during verify preserves Valkey state for retry."""

    def test_exchange_error_preserves_valkey_state(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """On exchange failure, state stays in Valkey so user can retry the callback."""
        from api.services.discogs import DiscogsOAuthError

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]

        def _valkey_get_cleanup(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return "reqsecret"
            return None

        mock_valkey.get = AsyncMock(side_effect=_valkey_get_cleanup)
        mock_valkey.delete = AsyncMock(return_value=1)

        with patch(
            "api.api.exchange_oauth_verifier",
            new=AsyncMock(side_effect=DiscogsOAuthError("bad verifier")),
        ):
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "reqtok", "oauth_verifier": "bad"},
            )
        assert response.status_code == 400
        # Verify valkey.delete was NOT called — state preserved for retry
        mock_valkey.delete.assert_not_awaited()


class TestVerifyDiscogsUpsertFetchoneNone:
    """Test that verify_discogs raises 500 when INSERT RETURNING returns no row."""

    def test_fetchone_none_raises_500(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Lines 597-602: fetchone() returns None after upsert raises 500."""
        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]

        def _valkey_get_upsert(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return "reqsecret"
            return None

        mock_valkey.get = AsyncMock(side_effect=_valkey_get_upsert)
        mock_cur.fetchone.return_value = None  # INSERT RETURNING fails

        with (
            patch(
                "api.api.exchange_oauth_verifier",
                new=AsyncMock(return_value={"oauth_token": "acctok", "oauth_token_secret": "accsec"}),
            ),
            patch(
                "api.api.fetch_discogs_identity",
                new=AsyncMock(return_value={"username": "user", "id": 1}),
            ),
        ):
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "reqtok", "oauth_verifier": "verif"},
            )

        assert response.status_code == 500
        assert "persist" in response.json()["detail"].lower()


class TestBlindRegistration:
    """Tests for L1: blind registration (no user enumeration)."""

    def test_duplicate_email_returns_201_not_409(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.execute.side_effect = Exception("unique constraint violation")
        response = test_client.post("/api/auth/register", json={"email": "dup@example.com", "password": "Cobalt-Heron-Lantern-42"})
        assert response.status_code == 201

    def test_duplicate_and_success_return_same_body(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        from datetime import UTC, datetime

        # Success case
        mock_cur.execute.side_effect = None
        mock_cur.fetchone.return_value = {"id": TEST_USER_ID, "email": TEST_USER_EMAIL, "is_active": True, "created_at": datetime.now(UTC)}
        r1 = test_client.post("/api/auth/register", json={"email": "a@b.com", "password": "Cobalt-Heron-Lantern-42"})

        # Duplicate case
        mock_cur.execute.side_effect = Exception("duplicate key value violates unique constraint")
        r2 = test_client.post("/api/auth/register", json={"email": "a@b.com", "password": "Cobalt-Heron-Lantern-42"})

        assert r1.status_code == r2.status_code == 201
        assert r1.json() == r2.json()

    def test_register_response_no_user_details(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        from datetime import UTC, datetime

        mock_cur.fetchone.return_value = {"id": TEST_USER_ID, "email": TEST_USER_EMAIL, "is_active": True, "created_at": datetime.now(UTC)}
        response = test_client.post("/api/auth/register", json={"email": TEST_USER_EMAIL, "password": "Cobalt-Heron-Lantern-42"})
        data = response.json()
        assert "id" not in data
        assert "hashed_password" not in data


class TestVerifyDiscogsOAuthStateBinding:
    """Tests for OAuth state user_id binding (lines 538-548 of api.py)."""

    def test_verify_discogs_rejects_different_user(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Returns 403 when the OAuth state was initiated by a different user."""
        import json as _json

        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]
        # State data with a different user_id than TEST_USER_ID
        state_data = _json.dumps({"secret": "reqsecret", "user_id": "different-user-id"})

        def _valkey_getdel_state(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return state_data
            return None

        mock_valkey.getdel = AsyncMock(side_effect=_valkey_getdel_state)

        response = test_client.post(
            "/api/oauth/verify/discogs",
            headers=auth_headers,
            json={"state": "reqtok", "oauth_verifier": "verif123"},
        )
        assert response.status_code == 403
        assert "different user" in response.json()["detail"].lower()

    def test_verify_discogs_backwards_compat_raw_secret(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        auth_headers: dict[str, str],
    ) -> None:
        """Raw string (not JSON) in Valkey is treated as secret with no user binding."""
        mock_cur.fetchall.return_value = [
            {"key": "discogs_consumer_key", "value": "ckey"},
            {"key": "discogs_consumer_secret", "value": "csecret"},
        ]
        mock_cur.fetchone.return_value = {"id": 1}

        # Raw string — not JSON, triggers backwards compat path
        def _valkey_getdel_compat(key: str) -> str | None:
            if key.startswith("discogs:oauth:state:"):
                return "plain-secret-string"
            return None

        mock_valkey.getdel = AsyncMock(side_effect=_valkey_getdel_compat)

        with (
            patch(
                "api.api.exchange_oauth_verifier",
                new=AsyncMock(return_value={"oauth_token": "acctok", "oauth_token_secret": "accsec"}),
            ),
            patch(
                "api.api.fetch_discogs_identity",
                new=AsyncMock(return_value={"username": "discogs_user", "id": 12345}),
            ),
        ):
            response = test_client.post(
                "/api/oauth/verify/discogs",
                headers=auth_headers,
                json={"state": "reqtok", "oauth_verifier": "verif123"},
            )

        # Should succeed — raw string backwards compat skips user_id check
        assert response.status_code == 200
        data = response.json()
        assert data["connected"] is True


class TestLifespanShutdownClosesAnthropicClient:
    """The lifespan-created AsyncAnthropic client must be
    closed on shutdown, mirroring the existing _neo4j/_pool/_valkey cleanup."""

    @staticmethod
    def _make_config() -> ApiConfig:
        return ApiConfig(
            postgres_host="localhost:5432",
            postgres_username="u",
            postgres_password="p",  # nosec B106  # noqa: S106  # test fixture value, not a real credential
            postgres_database="db",
            jwt_secret_key="x" * 32,
            neo4j_host="bolt://localhost:7687",
            neo4j_username="neo4j",
            neo4j_password="pw",  # nosec B106  # noqa: S106  # test fixture value, not a real credential
            resend_api_key=None,
        )

    @pytest.mark.asyncio
    async def test_shutdown_closes_anthropic_client_when_nlq_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import api.api as api_module
        from api.api import lifespan

        monkeypatch.setenv("NLQ_ENABLED", "true")
        monkeypatch.setenv("NLQ_API_KEY", "test-anthropic-key")

        mock_health = MagicMock()
        mock_health.start_background = MagicMock()
        mock_health.stop = MagicMock()

        mock_pool = MagicMock()
        mock_pool.initialize = AsyncMock()
        mock_pool.close = AsyncMock()

        mock_valkey = AsyncMock()
        mock_valkey.aclose = AsyncMock()

        mock_neo4j = MagicMock()
        mock_neo4j.close = AsyncMock()

        mock_anthropic_client = AsyncMock()
        mock_anthropic_client.close = AsyncMock()

        with (
            patch("api.api.ApiConfig.from_env", return_value=self._make_config()),
            patch("api.api.HealthServer", return_value=mock_health),
            patch("api.api.AsyncPostgreSQLPool", return_value=mock_pool),
            patch("api.api.reconcile_stale_sync_history", new_callable=AsyncMock),
            patch("api.api.aiovalkey.from_url", new_callable=AsyncMock, return_value=mock_valkey),
            patch("api.api.AsyncResilientNeo4jDriver", return_value=mock_neo4j),
            patch("anthropic.AsyncAnthropic", return_value=mock_anthropic_client),
            patch("api.api._prewarm_search_cache", new_callable=AsyncMock),
        ):
            async with lifespan(MagicMock()):
                pass  # trigger shutdown on exit

        mock_anthropic_client.close.assert_awaited_once()
        # The other lifespan-owned clients must still be closed too.
        mock_neo4j.close.assert_awaited_once()
        mock_pool.close.assert_awaited_once()
        mock_valkey.aclose.assert_awaited_once()
        mock_health.start_background.assert_called_once()
        mock_health.stop.assert_called_once()

        # Restore module globals lifespan mutated, so later tests in this
        # file see the fixture-provisioned state again.
        api_module._pool = None
        api_module._config = None
        api_module._valkey = None
        api_module._neo4j = None

    @pytest.mark.asyncio
    async def test_startup_survives_and_turns_ask_off_when_the_nlq_model_is_not_served(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from anthropic import NotFoundError

        import api.api as api_module
        from api.api import lifespan

        monkeypatch.setenv("NLQ_ENABLED", "true")
        monkeypatch.setenv("NLQ_API_KEY", "test-anthropic-key")
        monkeypatch.setenv("NLQ_MODEL", "claude-sonnet-4-20250514")

        mock_pool = MagicMock()
        mock_pool.initialize = AsyncMock()
        mock_pool.close = AsyncMock()
        mock_anthropic_client = AsyncMock()
        mock_anthropic_client.close = AsyncMock()
        mock_anthropic_client.models.retrieve.side_effect = NotFoundError("model not found", response=MagicMock(status_code=404), body=None)

        with (
            patch("api.api.ApiConfig.from_env", return_value=self._make_config()),
            patch("api.api.HealthServer"),
            patch("api.api.AsyncPostgreSQLPool", return_value=mock_pool),
            patch("api.api.reconcile_stale_sync_history", new_callable=AsyncMock),
            patch("api.api.aiovalkey.from_url", new_callable=AsyncMock),
            patch("api.api.AsyncResilientNeo4jDriver", return_value=MagicMock(close=AsyncMock())),
            patch("anthropic.AsyncAnthropic", return_value=mock_anthropic_client),
            patch("api.api._prewarm_search_cache", new_callable=AsyncMock),
        ):
            async with lifespan(MagicMock()):
                import api.routers.nlq as nlq_router

                assert nlq_router._nlq_config.is_available is False
                assert nlq_router._engine is None

        mock_anthropic_client.close.assert_awaited_once()

        api_module._pool = None
        api_module._config = None
        api_module._valkey = None
        api_module._neo4j = None

    @pytest.mark.asyncio
    async def test_shutdown_skips_anthropic_close_when_nlq_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No client was ever created — shutdown must not error trying to close one."""
        import api.api as api_module
        from api.api import lifespan

        monkeypatch.setenv("NLQ_ENABLED", "false")
        monkeypatch.delenv("NLQ_API_KEY", raising=False)

        mock_health = MagicMock()
        mock_health.start_background = MagicMock()
        mock_health.stop = MagicMock()

        mock_pool = MagicMock()
        mock_pool.initialize = AsyncMock()
        mock_pool.close = AsyncMock()

        mock_valkey = AsyncMock()
        mock_valkey.aclose = AsyncMock()

        mock_neo4j = MagicMock()
        mock_neo4j.close = AsyncMock()

        with (
            patch("api.api.ApiConfig.from_env", return_value=self._make_config()),
            patch("api.api.HealthServer", return_value=mock_health),
            patch("api.api.AsyncPostgreSQLPool", return_value=mock_pool),
            patch("api.api.reconcile_stale_sync_history", new_callable=AsyncMock),
            patch("api.api.aiovalkey.from_url", new_callable=AsyncMock, return_value=mock_valkey),
            patch("api.api.AsyncResilientNeo4jDriver", return_value=mock_neo4j),
            patch("api.api._prewarm_search_cache", new_callable=AsyncMock),
            patch("anthropic.AsyncAnthropic") as anthropic_constructor,
        ):
            async with lifespan(MagicMock()):
                pass  # Should not raise

        anthropic_constructor.assert_not_called()
        mock_neo4j.close.assert_awaited_once()
        mock_pool.close.assert_awaited_once()
        mock_valkey.aclose.assert_awaited_once()
        mock_health.start_background.assert_called_once()
        mock_health.stop.assert_called_once()

        api_module._pool = None
        api_module._config = None
        api_module._valkey = None
        api_module._neo4j = None
