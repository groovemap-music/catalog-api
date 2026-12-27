"""Tests for admin router endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pyotp
import pytest
from aio_pika.exceptions import AMQPChannelError, ChannelNotFoundEntity


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

from api.auth import _hash_password, encrypt_totp_secret, get_totp_encryption_key
from api.queries.media_coverage_queries import DEFAULT_LIMIT, MAX_LIMIT


TEST_JWT_SECRET = "test-jwt-secret-for-unit-tests-padded"
TEST_ADMIN_ID = "00000000-0000-0000-0000-000000000099"
TEST_ADMIN_EMAIL = "admin@test.com"


def _make_admin_jwt(
    admin_id: str = TEST_ADMIN_ID,
    email: str = TEST_ADMIN_EMAIL,
    exp: int = 9_999_999_999,
    secret: str = TEST_JWT_SECRET,
    token_type: str = "admin",  # noqa: S107
    jti: str | None = None,
) -> str:
    """Create an admin JWT for testing."""

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(
        json.dumps(
            {
                "sub": admin_id,
                "email": email,
                "exp": exp,
                "type": token_type,
                "jti": jti or f"admin:{secrets.token_hex(16)}",
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{body}".encode("ascii")
    sig = b64url(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def _admin_auth_headers(token: str | None = None) -> dict[str, str]:
    """Return Authorization headers with an admin JWT."""
    if token is None:
        token = _make_admin_jwt()
    return {"Authorization": f"Bearer {token}"}


def _make_admin_row(
    admin_id: str = TEST_ADMIN_ID,
    email: str = TEST_ADMIN_EMAIL,
    is_active: bool = True,
    is_admin: bool = True,
    password: str | None = None,
) -> dict[str, Any]:
    """Create a sample users DB row."""
    if password is None:
        password = "adminpassword123"
    return {
        "id": admin_id,
        "email": email,
        "hashed_password": _hash_password(password),
        "is_active": is_active,
        "is_admin": is_admin,
        "created_at": datetime.now(UTC),
    }


class TestAdminLogin:
    def test_success(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"
        assert data["expires_in"] > 0

    def test_wrong_password(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "wrongpassword"},
        )
        assert resp.status_code == 401

    def test_nonexistent_admin(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value=None)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": "nobody@test.com", "password": "anything"},
        )
        assert resp.status_code == 401

    def test_inactive_admin(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row(is_active=False)
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
        )
        assert resp.status_code == 401

    def test_non_admin_user_gets_403(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row(is_admin=False)
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
        )
        assert resp.status_code == 403

    def test_success_does_not_log_email(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        """Admin login success log must carry user_id, not email."""
        from structlog.testing import capture_logs

        admin_row = _make_admin_row()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        with capture_logs() as captured:
            resp = test_client.post(
                "/api/admin/auth/login",
                json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
            )
        assert resp.status_code == 200

        success_events = [entry for entry in captured if "logged in" in entry.get("event", "")]
        assert success_events, "expected an admin-login-success log entry"
        for entry in success_events:
            assert entry.get("user_id") == TEST_ADMIN_ID
            assert TEST_ADMIN_EMAIL not in str(entry.values())


_TEST_MASTER_KEY = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")


def _make_totp_admin() -> tuple[str, dict[str, Any], dict[str, Any]]:
    """An admin with TOTP 2FA enabled: (plaintext secret, users row, TOTP lockout row)."""
    totp_key = get_totp_encryption_key(_TEST_MASTER_KEY)
    assert totp_key is not None
    secret = pyotp.random_base32()
    admin_row = {**_make_admin_row(), "totp_enabled": True}
    totp_row = {"totp_secret": encrypt_totp_secret(secret, totp_key), "totp_failed_attempts": 0, "totp_locked_until": None}
    return secret, admin_row, totp_row


class TestAdminLoginTwoFactor:
    """POST /api/admin/auth/login must not mint an admin token on the password alone when TOTP is on."""

    @pytest.fixture(autouse=True)
    def _encryption_configured(self, test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG002
        import api.routers.admin as admin_router

        monkeypatch.setattr(admin_router, "_config", replace(admin_router._config, encryption_master_key=_TEST_MASTER_KEY))

    @staticmethod
    def _executed_sql(mock_cur: AsyncMock) -> str:
        return " ".join(str(call.args[0]) for call in mock_cur.execute.call_args_list)

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_password_alone_is_refused_without_a_token(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        _secret, admin_row, _totp_row = _make_totp_admin()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post("/api/admin/auth/login", json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"})

        assert resp.status_code == 401
        data = resp.json()
        assert data["requires_2fa"] is True
        assert "access_token" not in data
        assert mock_audit.await_args.kwargs["details"] == {"success": False, "reason": "totp_required"}

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_password_and_valid_code_returns_a_token_and_clears_failures(
        self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock, mock_conn: MagicMock
    ) -> None:
        secret, admin_row, totp_row = _make_totp_admin()
        totp_row["totp_failed_attempts"] = 3
        mock_cur.fetchone = AsyncMock(side_effect=[admin_row, totp_row])

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123", "totp_code": pyotp.TOTP(secret).now()},
        )

        assert resp.status_code == 200
        assert resp.json()["access_token"]
        executed = self._executed_sql(mock_cur)
        # The code was checked under the shared row lock, then the counter reset.
        assert "totp_enabled" in executed
        assert "FOR UPDATE" in executed
        mock_conn.set_autocommit.assert_any_call(False)
        assert "totp_failed_attempts = 0" in executed
        assert mock_audit.await_args.kwargs["details"] == {"success": True}

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_wrong_code_is_refused_and_counts_toward_the_lockout(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        _secret, admin_row, totp_row = _make_totp_admin()
        mock_cur.fetchone = AsyncMock(side_effect=[admin_row, totp_row, {"totp_failed_attempts": 1}])

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123", "totp_code": "000000"},
        )

        assert resp.status_code == 401
        assert "access_token" not in resp.json()
        executed = self._executed_sql(mock_cur)
        assert "COALESCE(totp_failed_attempts, 0) + 1" in executed
        assert "totp_failed_attempts = 0" not in executed
        assert mock_audit.await_args.kwargs["details"] == {"success": False, "reason": "totp_invalid"}

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_locked_account_is_refused_even_with_a_valid_code(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        secret, admin_row, totp_row = _make_totp_admin()
        totp_row["totp_failed_attempts"] = 5
        totp_row["totp_locked_until"] = datetime.now(UTC) + timedelta(minutes=10)
        mock_cur.fetchone = AsyncMock(side_effect=[admin_row, totp_row])

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123", "totp_code": pyotp.TOTP(secret).now()},
        )

        assert resp.status_code == 429
        assert "access_token" not in resp.json()
        assert mock_audit.await_args.kwargs["details"] == {"success": False, "reason": "totp_locked"}

    def test_wrong_password_is_refused_before_the_code_is_tried(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        secret, admin_row, totp_row = _make_totp_admin()
        mock_cur.fetchone = AsyncMock(side_effect=[admin_row, totp_row])

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "wrongpassword", "totp_code": pyotp.TOTP(secret).now()},
        )

        assert resp.status_code == 401
        assert "FOR UPDATE" not in self._executed_sql(mock_cur)

    def test_admin_without_totp_needs_no_code(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value={**_make_admin_row(), "totp_enabled": False})

        resp = test_client.post("/api/admin/auth/login", json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"})

        assert resp.status_code == 200
        assert resp.json()["access_token"]

    def test_malformed_code_is_rejected(self, test_client: TestClient) -> None:
        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123", "totp_code": "12ab"},
        )

        assert resp.status_code == 422


class TestAdminLogout:
    def test_success(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        resp = test_client.post(
            "/api/admin/auth/logout",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["logged_out"] is True
        mock_valkey.setex.assert_called_once()

    def test_no_token(self, test_client: TestClient) -> None:
        resp = test_client.post("/api/admin/auth/logout")
        assert resp.status_code in (401, 403)


class TestAdminSession:
    def test_valid_admin_returns_identity(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers(_make_admin_jwt(exp=4_102_444_800)))
        assert resp.status_code == 200
        body = resp.json()
        assert body["admin_id"] == TEST_ADMIN_ID
        assert body["email"] == TEST_ADMIN_EMAIL
        assert datetime.fromisoformat(body["expires_at"]) == datetime.fromtimestamp(4_102_444_800, UTC)

    def test_missing_token(self, test_client: TestClient) -> None:
        assert test_client.get("/api/admin/auth/session").status_code == 401

    def test_malformed_token(self, test_client: TestClient) -> None:
        assert test_client.get("/api/admin/auth/session", headers=_admin_auth_headers("not-a-jwt")).status_code == 401

    def test_expired_token(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers(_make_admin_jwt(exp=1)))
        assert resp.status_code == 401

    def test_revoked_token(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(side_effect=lambda key: "1" if key.startswith("revoked:jti:") else None)
        resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers())
        assert resp.status_code == 401
        assert "revoked" in resp.json()["detail"]

    def test_password_changed_token(self, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        mock_valkey.get = AsyncMock(side_effect=lambda key: "9999999999" if key.startswith("password_changed:") else None)
        resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers())
        assert resp.status_code == 401

    def test_non_admin_rejected(self, test_client: TestClient, mock_pool: MagicMock, mock_cur: AsyncMock) -> None:
        import api.dependencies as deps

        mock_cur.fetchone.return_value = {"is_admin": False}
        with patch.object(deps, "_pool", mock_pool):
            resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers())
        assert resp.status_code == 403

    def test_user_token_rejected(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/auth/session", headers=_admin_auth_headers(_make_admin_jwt(token_type="user")))  # noqa: S106
        assert resp.status_code in (401, 403)

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_writes_nothing(self, mock_audit: AsyncMock, test_client: TestClient, mock_valkey: AsyncMock) -> None:
        assert test_client.get("/api/admin/auth/session", headers=_admin_auth_headers()).status_code == 200
        mock_audit.assert_not_called()
        mock_valkey.setex.assert_not_called()
        mock_valkey.delete.assert_not_called()

    def test_rate_limited_per_token(self, test_client: TestClient) -> None:
        from api.limiter import limiter

        limiter.reset()
        headers = _admin_auth_headers()
        statuses = [test_client.get("/api/admin/auth/session", headers=headers).status_code for _ in range(121)]
        limiter.reset()
        assert statuses[:120] == [200] * 120
        assert statuses[120] == 429


class TestExtractionTrigger:
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_success(self, mock_client_cls: Any, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        # First fetchone returns the INSERT RETURNING row, second is the UPDATE
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})

        mock_response = AsyncMock()
        mock_response.status_code = 202
        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(return_value=mock_response)
        mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_client_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client_instance

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "running"
        assert data["id"] == extraction_id
        # Verify force_reprocess was sent in request body
        mock_client_instance.post.assert_called_once()
        call_kwargs = mock_client_instance.post.call_args
        assert call_kwargs.kwargs.get("json") == {"force_reprocess": True}

    @patch("api.routers.admin.httpx.AsyncClient")
    def test_already_running(self, mock_client_cls: Any, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})

        mock_response = AsyncMock()
        mock_response.status_code = 409
        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(return_value=mock_response)
        mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_client_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client_instance

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Extraction already in progress"

    def test_unauthorized(self, test_client: TestClient) -> None:
        resp = test_client.post("/api/admin/extractions/trigger", json={"source": "discogs"})
        assert resp.status_code in (401, 403)


class TestExtractionTriggerSourceRouting:
    """The trigger starts the requested source's own extractor and never another's."""

    @staticmethod
    def _client(mock_client_cls: Any) -> AsyncMock:
        mock_response = AsyncMock()
        mock_response.status_code = 202
        instance = AsyncMock()
        instance.post = AsyncMock(return_value=mock_response)
        instance.__aenter__ = AsyncMock(return_value=instance)
        instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = instance
        return instance

    @pytest.mark.parametrize(
        ("source", "expected_url"),
        [
            ("musicbrainz", "http://extractor-musicbrainz:8000/trigger"),
            ("discogs", "http://extractor-discogs:8000/trigger"),
        ],
    )
    @patch("api.routers.admin._track_extraction", new_callable=AsyncMock)
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_routes_to_source_extractor(
        self,
        mock_client_cls: Any,
        mock_audit: AsyncMock,
        mock_track: AsyncMock,
        source: str,
        expected_url: str,
        test_client: TestClient,
        mock_cur: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import api.routers.admin as admin_mod

        # The stubbed tracker never pops its entry, and a task bound to the TestClient's loop
        # would break lifespan shutdown in later tests.
        monkeypatch.setattr(admin_mod, "_tracking_tasks", {})
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})
        instance = self._client(mock_client_cls)

        resp = test_client.post("/api/admin/extractions/trigger", json={"source": source}, headers=_admin_auth_headers())

        assert resp.status_code == 202
        assert resp.json()["source"] == source
        instance.post.assert_called_once()
        assert instance.post.call_args.args[0] == expected_url
        assert mock_audit.call_args.kwargs["details"]["source"] == source
        # The tracker polls the same source's extractor.
        mock_track.assert_called_once_with(extraction_id, source)
        # The run's source is persisted with the pending row, not only echoed back.
        insert = next(c for c in mock_cur.execute.call_args_list if "INSERT INTO extraction_history" in c.args[0])
        assert "source" in insert.args[0]
        assert insert.args[1][-1] == source

    @pytest.mark.parametrize("body", [{}, {"source": "spotify"}, {"source": None}, None])
    def test_missing_or_unknown_source_is_422(self, body: Any, test_client: TestClient) -> None:
        with patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls:
            resp = test_client.post("/api/admin/extractions/trigger", json=body, headers=_admin_auth_headers())
        assert resp.status_code == 422
        mock_client_cls.assert_not_called()

    @pytest.mark.parametrize("source", ["discogs", "musicbrainz"])
    @patch("api.routers.admin._track_extraction", new=AsyncMock())
    @patch("api.routers.admin.record_audit_entry", new=AsyncMock())
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_sends_each_sources_own_token(
        self,
        mock_client_cls: Any,
        source: str,
        test_client: TestClient,
        mock_cur: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        import api.routers.admin as admin_mod

        monkeypatch.setattr(admin_mod, "_tracking_tasks", {})
        monkeypatch.setattr(
            admin_mod,
            "_config",
            replace(admin_mod._config, extractor_discogs_trigger_token="dg-token", extractor_musicbrainz_trigger_token="mb-token"),  # noqa: S106
        )
        mock_cur.fetchone = AsyncMock(return_value={"id": str(uuid4())})
        instance = self._client(mock_client_cls)

        resp = test_client.post("/api/admin/extractions/trigger", json={"source": source}, headers=_admin_auth_headers())

        assert resp.status_code == 202
        expected = "dg-token" if source == "discogs" else "mb-token"
        assert instance.post.call_args.kwargs["headers"] == {"Authorization": f"Bearer {expected}"}
        # A redirect must never carry the token to another host.
        assert mock_client_cls.call_args.kwargs["follow_redirects"] is False

    @patch("api.routers.admin._track_extraction", new=AsyncMock())
    @patch("api.routers.admin.record_audit_entry", new=AsyncMock())
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_no_token_sends_no_header(
        self,
        mock_client_cls: Any,
        test_client: TestClient,
        mock_cur: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        import api.routers.admin as admin_mod

        monkeypatch.setattr(admin_mod, "_tracking_tasks", {})
        monkeypatch.setattr(
            admin_mod, "_config", replace(admin_mod._config, extractor_discogs_trigger_token=None, extractor_musicbrainz_trigger_token=None)
        )
        mock_cur.fetchone = AsyncMock(return_value={"id": str(uuid4())})
        instance = self._client(mock_client_cls)

        resp = test_client.post("/api/admin/extractions/trigger", json={"source": "discogs"}, headers=_admin_auth_headers())

        assert resp.status_code == 202
        assert instance.post.call_args.kwargs["headers"] == {}

    @pytest.mark.parametrize("source", ["discogs", "musicbrainz"])
    @pytest.mark.parametrize(("refusal", "phrase"), [(401, "rejected"), (403, "rejected"), (503, "TRIGGER_TOKEN")])
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_refusal_is_a_recorded_configuration_error(
        self,
        mock_client_cls: Any,
        source: str,
        refusal: int,
        phrase: str,
        test_client: TestClient,
        mock_cur: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        import api.routers.admin as admin_mod

        secret = "s3cret-token-value"
        monkeypatch.setattr(
            admin_mod,
            "_config",
            replace(admin_mod._config, extractor_discogs_trigger_token=secret, extractor_musicbrainz_trigger_token=secret),
        )
        mock_cur.fetchone = AsyncMock(return_value={"id": str(uuid4())})
        instance = self._client(mock_client_cls)
        instance.post.return_value.status_code = refusal

        resp = test_client.post("/api/admin/extractions/trigger", json={"source": source}, headers=_admin_auth_headers())

        setting = f"EXTRACTOR_{source.upper()}_TRIGGER_TOKEN"
        assert resp.status_code == 502
        assert setting in resp.json()["detail"]
        assert phrase in resp.json()["detail"]
        assert secret not in resp.text
        # The run is not left pending: it is failed with the same message, and carries no token.
        update = next(c for c in mock_cur.execute.call_args_list if "SET status = 'failed'" in c.args[0] and "error_message = %s" in c.args[0])
        assert setting in update.args[1][0]
        assert secret not in repr(mock_cur.execute.call_args_list)

    def test_config_reads_tokens_by_value_or_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        from api.config import ApiConfig

        token_file = tmp_path / "mb-token"
        token_file.write_text("from-file\n")
        monkeypatch.setenv("EXTRACTOR_DISCOGS_TRIGGER_TOKEN", "from-env")
        monkeypatch.delenv("EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN", raising=False)
        monkeypatch.setenv("EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN_FILE", str(token_file))

        config = ApiConfig.from_env()

        assert config.extractor_discogs_trigger_token == "from-env"
        assert config.extractor_musicbrainz_trigger_token == "from-file"
        assert "from-env" not in repr(config)
        assert "from-file" not in repr(config)

    def test_per_source_urls_and_discogs_fallback_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import api.routers.admin as admin_mod
        from api.config import ApiConfig

        for name in (
            "EXTRACTOR_HOST",
            "EXTRACTOR_HEALTH_PORT",
            "EXTRACTOR_DISCOGS_HOST",
            "EXTRACTOR_DISCOGS_HEALTH_PORT",
            "EXTRACTOR_MUSICBRAINZ_HOST",
            "EXTRACTOR_MUSICBRAINZ_HEALTH_PORT",
        ):
            monkeypatch.delenv(name, raising=False)

        def build() -> ApiConfig:
            return ApiConfig.from_env()

        defaults = build()
        assert admin_mod._extractor_base_url(defaults, "discogs") == "http://extractor-discogs:8000"
        assert admin_mod._extractor_base_url(defaults, "musicbrainz") == "http://extractor-musicbrainz:8000"

        # Legacy variables remain the Discogs fallback and never move MusicBrainz.
        monkeypatch.setenv("EXTRACTOR_HOST", "legacy-host")
        monkeypatch.setenv("EXTRACTOR_HEALTH_PORT", "9100")
        legacy = build()
        assert admin_mod._extractor_base_url(legacy, "discogs") == "http://legacy-host:9100"
        assert admin_mod._extractor_base_url(legacy, "musicbrainz") == "http://extractor-musicbrainz:8000"

        # Per-source variables win over the fallback.
        monkeypatch.setenv("EXTRACTOR_DISCOGS_HOST", "dg")
        monkeypatch.setenv("EXTRACTOR_DISCOGS_HEALTH_PORT", "9200")
        monkeypatch.setenv("EXTRACTOR_MUSICBRAINZ_HOST", "mb")
        monkeypatch.setenv("EXTRACTOR_MUSICBRAINZ_HEALTH_PORT", "9300")
        explicit = build()
        assert admin_mod._extractor_base_url(explicit, "discogs") == "http://dg:9200"
        assert admin_mod._extractor_base_url(explicit, "musicbrainz") == "http://mb:9300"

    def test_extractor_base_url_rejects_unknown_source(self) -> None:
        import api.routers.admin as admin_mod
        from api.config import ApiConfig

        with pytest.raises(ValueError, match="Unknown extraction source"):
            admin_mod._extractor_base_url(ApiConfig.from_env(), "bandcamp")

    @pytest.mark.asyncio
    async def test_status_read_is_per_source(self) -> None:
        import api.routers.admin as admin_mod

        mock_config = MagicMock(
            extractor_discogs_host="dg", extractor_discogs_port=8000, extractor_musicbrainz_host="mb", extractor_musicbrainz_port=8000
        )
        mock_pool, _ = TestTrackExtractionResilience._pool()
        original_pool, original_config = admin_mod._pool, admin_mod._config
        admin_mod._pool, admin_mod._config = mock_pool, mock_config
        try:
            with (
                patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
                patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
            ):
                instance = AsyncMock()
                instance.get = AsyncMock(side_effect=RuntimeError("stop"))
                instance.__aenter__ = AsyncMock(return_value=instance)
                instance.__aexit__ = AsyncMock(return_value=False)
                mock_client_cls.return_value = instance
                await admin_mod._track_extraction("fake-id", "musicbrainz")
            assert instance.get.call_args.args[0] == "http://mb:8000/health"
        finally:
            admin_mod._pool, admin_mod._config = original_pool, original_config

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("discogs", {"artists": 100, "labels": 50, "masters": 25, "releases": 200}),
            ("musicbrainz", {"artists": 100, "labels": 50, "release_groups": 75, "releases": 200}),
        ],
    )
    async def test_record_counts_are_the_sources_own_entity_types(self, source: str, expected: dict[str, int]) -> None:
        import api.routers.admin as admin_mod

        mock_config = MagicMock(
            extractor_discogs_host="dg", extractor_discogs_port=8000, extractor_musicbrainz_host="mb", extractor_musicbrainz_port=8000
        )
        mock_pool, mock_cur = TestTrackExtractionResilience._pool()
        # The payload carries a stray key for the other source's type (0); a run must not record it.
        progress = {"artists": 100, "labels": 50, "masters": 25, "release_groups": 75, "releases": 200}
        progress[{"discogs": "release_groups", "musicbrainz": "masters"}[source]] = 0
        expected_payload = {k: v for k, v in progress.items() if k in expected}
        assert expected_payload == expected
        running = MagicMock(status_code=200)
        running.json.return_value = {"extraction_status": "running", "extraction_progress": progress}
        done = MagicMock(status_code=200)
        done.json.return_value = {"extraction_status": "completed", "extraction_progress": progress}
        original_pool, original_config = admin_mod._pool, admin_mod._config
        admin_mod._pool, admin_mod._config = mock_pool, mock_config
        try:
            with (
                patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
                patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
            ):
                instance = AsyncMock()
                instance.get = AsyncMock(side_effect=[running, done])
                instance.__aenter__ = AsyncMock(return_value=instance)
                instance.__aexit__ = AsyncMock(return_value=False)
                mock_client_cls.return_value = instance
                await admin_mod._track_extraction("fake-id", source)
        finally:
            admin_mod._pool, admin_mod._config = original_pool, original_config

        written = [json.loads(call.args[1][-2]) for call in mock_cur.execute.await_args_list if "record_counts" in call.args[0]]
        assert written
        assert all(counts == expected for counts in written)

    def test_history_reports_null_source_for_legacy_rows(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(
            return_value={
                "id": uuid4(),
                "triggered_by": TEST_ADMIN_ID,
                "status": "completed",
                "started_at": None,
                "completed_at": None,
                "record_counts": None,
                "error_message": None,
                "extractor_version": None,
                "created_at": datetime.now(UTC),
            }
        )
        resp = test_client.get(f"/api/admin/extractions/{uuid4()}", headers=_admin_auth_headers())
        assert resp.status_code == 200
        assert resp.json()["source"] is None

    def test_pinned_schema_defines_source_column(self) -> None:
        """The database-schema revision this repo pins must own the column the INSERT writes."""
        import inspect

        from groovemap_schema import postgres

        assert "extraction_history ADD COLUMN IF NOT EXISTS source" in inspect.getsource(postgres)

    def test_history_reports_stored_source(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(
            return_value={
                "id": uuid4(),
                "triggered_by": TEST_ADMIN_ID,
                "status": "completed",
                "started_at": None,
                "completed_at": None,
                "record_counts": None,
                "error_message": None,
                "extractor_version": None,
                "source": "musicbrainz",
                "created_at": datetime.now(UTC),
            }
        )
        resp = test_client.get(f"/api/admin/extractions/{uuid4()}", headers=_admin_auth_headers())
        assert resp.json()["source"] == "musicbrainz"


class TestGmIdProjectionTrigger:
    """Tests for POST /api/admin/identity/project (ADR 0009 gm_id projection)."""

    @patch("api.routers.admin.run_gm_id_projection", new_callable=AsyncMock)
    def test_success_returns_202_with_job_id(self, mock_projection: AsyncMock, test_client: TestClient) -> None:
        mock_projection.return_value = {"Artist": 0, "Label": 0, "Master": 0, "Release": 3}

        resp = test_client.post(
            "/api/admin/identity/project",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "running"
        # A valid UUID job id.
        assert UUID(data["id"])

    @patch("api.routers.admin.run_gm_id_projection", new_callable=AsyncMock)
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_success_records_audit_entry(self, mock_audit: AsyncMock, mock_projection: AsyncMock, test_client: TestClient) -> None:
        mock_projection.return_value = {"Artist": 0, "Label": 0, "Master": 0, "Release": 0}

        resp = test_client.post(
            "/api/admin/identity/project",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 202
        job_id = resp.json()["id"]

        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "identity.project.trigger"
        assert mock_audit.call_args.kwargs["details"] == {"job_id": job_id}

    def test_unauthorized(self, test_client: TestClient) -> None:
        resp = test_client.post("/api/admin/identity/project")
        assert resp.status_code in (401, 403)

    def test_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.post(
                "/api/admin/identity/project",
                headers=_admin_auth_headers(),
            )
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool


class TestRunProjectionJob:
    """Tests for _run_projection_job, the background task POST /api/admin/identity/project starts."""

    @pytest.mark.asyncio
    @patch("api.routers.admin.run_gm_id_projection", new_callable=AsyncMock)
    async def test_success_is_tracked_and_untracked(self, mock_projection: AsyncMock) -> None:
        import api.routers.admin as admin_mod

        mock_projection.return_value = {"Artist": 1, "Label": 0, "Master": 0, "Release": 2}

        original_pool, original_driver = admin_mod._pool, admin_mod._neo4j_driver
        fake_pool, fake_driver = MagicMock(), MagicMock()
        admin_mod._pool, admin_mod._neo4j_driver = fake_pool, fake_driver
        job_id = str(uuid4())
        admin_mod._projection_tasks[job_id] = MagicMock()
        try:
            await admin_mod._run_projection_job(job_id)
        finally:
            admin_mod._pool, admin_mod._neo4j_driver = original_pool, original_driver

        mock_projection.assert_awaited_once_with(fake_pool, fake_driver)
        # The job id must be dropped from the tracking dict once the run finishes.
        assert job_id not in admin_mod._projection_tasks

    @pytest.mark.asyncio
    @patch("api.routers.admin.run_gm_id_projection", new_callable=AsyncMock)
    async def test_failure_is_swallowed_and_untracked(self, mock_projection: AsyncMock) -> None:
        """A failing projection run must not raise out of the background task, and must
        still be dropped from _projection_tasks (mirrors _track_extraction's safety net)."""
        import api.routers.admin as admin_mod

        mock_projection.side_effect = RuntimeError("neo4j unreachable")

        original_pool, original_driver = admin_mod._pool, admin_mod._neo4j_driver
        admin_mod._pool, admin_mod._neo4j_driver = MagicMock(), MagicMock()
        job_id = str(uuid4())
        admin_mod._projection_tasks[job_id] = MagicMock()
        try:
            await admin_mod._run_projection_job(job_id)  # must not raise
        finally:
            admin_mod._pool, admin_mod._neo4j_driver = original_pool, original_driver

        assert job_id not in admin_mod._projection_tasks

    @pytest.mark.asyncio
    async def test_noop_when_pool_or_driver_missing(self) -> None:
        import api.routers.admin as admin_mod

        original_pool, original_driver = admin_mod._pool, admin_mod._neo4j_driver
        admin_mod._pool, admin_mod._neo4j_driver = None, None
        try:
            await admin_mod._run_projection_job(str(uuid4()))  # must not raise
        finally:
            admin_mod._pool, admin_mod._neo4j_driver = original_pool, original_driver


class TestExtractionList:
    def test_list_empty(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value={"total": 0})
        mock_cur.fetchall = AsyncMock(return_value=[])

        resp = test_client.get(
            "/api/admin/extractions",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["extractions"] == []
        assert data["total"] == 0

    def test_unauthorized(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/extractions")
        assert resp.status_code in (401, 403)


_DLQ = "groovemap-discogs-graphinator-artists.dlq"


def _fake_rabbitmq(*, message_count: int | None = 0, channel_error: Exception | None = None) -> MagicMock:
    """An ``AsyncResilientRabbitMQ`` stand-in whose queue purge reports ``message_count``."""
    amqp_queue = AsyncMock()
    amqp_queue.purge = AsyncMock(return_value=MagicMock(message_count=message_count))
    channel = AsyncMock()
    channel.get_queue = AsyncMock(return_value=amqp_queue)
    rabbitmq = MagicMock()
    rabbitmq.channel = AsyncMock(side_effect=channel_error) if channel_error else AsyncMock(return_value=channel)
    rabbitmq.close = AsyncMock()
    rabbitmq.amqp_queue = amqp_queue
    rabbitmq.amqp_channel = channel
    return rabbitmq


class TestDlqPurge:
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_valid_queue_reports_purged_count(self, mock_audit: AsyncMock, test_client: TestClient) -> None:
        rabbitmq = _fake_rabbitmq(message_count=5)
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=rabbitmq):
            resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 200
        assert resp.json() == {"queue": _DLQ, "messages_purged": 5}
        rabbitmq.amqp_channel.get_queue.assert_awaited_once_with(_DLQ, ensure=True)
        rabbitmq.amqp_queue.purge.assert_awaited_once()
        rabbitmq.close.assert_awaited_once()
        assert mock_audit.await_args.kwargs["action"] == "dlq.purge"
        assert mock_audit.await_args.kwargs["target"] == _DLQ
        assert mock_audit.await_args.kwargs["details"] == {"purged_count": 5}

    def test_empty_queue_reports_zero(self, test_client: TestClient) -> None:
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=_fake_rabbitmq(message_count=None)):
            resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 200
        assert resp.json()["messages_purged"] == 0

    def test_invalid_queue(self, test_client: TestClient) -> None:
        with patch("api.routers.admin.AsyncResilientRabbitMQ") as rabbitmq_cls:
            resp = test_client.post("/api/admin/dlq/purge/nonexistent-queue", headers=_admin_auth_headers())
        assert resp.status_code == 404
        rabbitmq_cls.assert_not_called()

    def test_unauthorized(self, test_client: TestClient) -> None:
        resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}")
        assert resp.status_code in (401, 403)

    def test_broker_unreachable_returns_502(self, test_client: TestClient) -> None:
        rabbitmq = _fake_rabbitmq(channel_error=Exception("Failed to establish RabbitMQ connection after 1 attempts"))
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=rabbitmq):
            resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 502
        rabbitmq.close.assert_awaited_once()

    def test_purge_failure_returns_502(self, test_client: TestClient) -> None:
        rabbitmq = _fake_rabbitmq()
        rabbitmq.amqp_queue.purge = AsyncMock(side_effect=AMQPChannelError("channel closed"))
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=rabbitmq):
            resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 502

    def test_purge_success_does_not_log_email(self, test_client: TestClient) -> None:
        """DLQ-purge audit log must carry admin_id, not
        the admin's email address (PII)."""
        from structlog.testing import capture_logs

        with capture_logs() as captured, patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=_fake_rabbitmq()):
            resp = test_client.post(f"/api/admin/dlq/purge/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 200

        purge_events = [entry for entry in captured if "purged" in entry.get("event", "")]
        assert purge_events, "expected a DLQ-purge log entry"
        for entry in purge_events:
            assert entry.get("admin_id") == TEST_ADMIN_ID
            assert "admin_email" not in entry
            assert TEST_ADMIN_EMAIL not in str(entry.values())


class _FakeMessage:
    def __init__(self, broker: _FakeBroker, body: bytes, headers: dict[str, Any]) -> None:
        self.broker = broker
        self.body = body
        self.headers = headers
        self.content_type = "application/json"
        self.content_encoding = None
        self.message_id = "m-" + body.decode()
        self.correlation_id = None
        self.timestamp = None
        self.type = None
        self.app_id = None
        self.acked = False

    async def ack(self) -> None:
        self.acked = True
        self.broker.unacked.remove(self)

    async def nack(self, requeue: bool = True) -> None:
        self.broker.unacked.remove(self)
        if requeue:
            self.broker.dlq.insert(0, self)


class _FakeBroker:
    """An in-memory dead-letter queue and work queue with publisher confirms that can fail."""

    def __init__(self, dead: int, *, fail_publish_at: int | None = None, work_exists: bool = True, unroutable: bool = False) -> None:
        self.dlq = [_FakeMessage(self, str(i).encode(), {"x-death": [1], "x-delivery-count": 3, "tenant": "t"}) for i in range(dead)]
        self.unacked: list[_FakeMessage] = []
        self.work: list[Any] = []
        self.publish_calls: list[dict[str, Any]] = []
        self.fail_publish_at = fail_publish_at
        self.work_exists = work_exists
        self.unroutable = unroutable

    async def get(self, *, no_ack: bool = False, **_: Any) -> _FakeMessage | None:
        assert no_ack is False
        if not self.dlq:
            return None
        message = self.dlq.pop(0)
        self.unacked.append(message)
        return message

    async def declare(self) -> Any:
        return MagicMock(message_count=len(self.dlq))

    async def publish(self, message: Any, routing_key: str, *, mandatory: bool = False) -> Any:
        assert mandatory is True
        if self.unroutable:
            return MagicMock(delivery=MagicMock())  # aio-pika hands back the Basic.Return instead of raising
        if self.fail_publish_at is not None and len(self.work) == self.fail_publish_at:
            raise AMQPChannelError("publish not confirmed")
        self.publish_calls.append({"routing_key": routing_key, "headers": message.headers})
        self.work.append(message)

    def rabbitmq(self) -> MagicMock:
        broker = self

        async def get_queue(name: str, **_: Any) -> Any:
            if name.endswith(".dlq"):
                return broker
            if not broker.work_exists:
                raise ChannelNotFoundEntity("no queue")
            return MagicMock()

        channel = MagicMock()
        channel.is_closed = False
        channel.get_queue = get_queue
        channel.default_exchange.publish = broker.publish
        connection = MagicMock()
        connection.channel = AsyncMock(return_value=channel)
        rabbitmq = MagicMock()
        rabbitmq.connect = AsyncMock(return_value=connection)
        rabbitmq.close = AsyncMock()
        rabbitmq.connection = connection
        return rabbitmq


class TestDlqReplay:
    def _post(self, test_client: TestClient, broker: _FakeBroker, query: str = "", queue: str = _DLQ) -> Any:
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=broker.rabbitmq()):
            return test_client.post(f"/api/admin/dlq/replay/{queue}{query}", headers=_admin_auth_headers())

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_replays_everything_once_and_audits(self, mock_audit: AsyncMock, test_client: TestClient) -> None:
        broker = _FakeBroker(3)
        resp = self._post(test_client, broker)
        assert resp.status_code == 200
        assert resp.json() == {"queue": _DLQ, "replayed": 3, "remaining": 0}
        assert [m.body for m in broker.work] == [b"0", b"1", b"2"]
        assert all(call["routing_key"] == _DLQ.removesuffix(".dlq") for call in broker.publish_calls)
        assert broker.unacked == []
        assert mock_audit.await_args.kwargs["action"] == "dlq.replay"
        assert mock_audit.await_args.kwargs["target"] == _DLQ
        assert mock_audit.await_args.kwargs["details"]["replayed_count"] == 3

    def test_publishes_with_confirms_and_drops_x_headers(self, test_client: TestClient) -> None:
        broker = _FakeBroker(1)
        rabbitmq = broker.rabbitmq()
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=rabbitmq):
            resp = test_client.post(f"/api/admin/dlq/replay/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 200
        rabbitmq.connection.channel.assert_awaited_once_with(publisher_confirms=True)
        assert broker.publish_calls[0]["headers"] == {"tenant": "t"}

    def test_limit_replays_part_and_reports_remaining(self, test_client: TestClient) -> None:
        broker = _FakeBroker(5)
        resp = self._post(test_client, broker, "?limit=2")
        assert resp.status_code == 200
        assert resp.json() == {"queue": _DLQ, "replayed": 2, "remaining": 3}
        assert len(broker.dlq) == 3

    def test_empty_queue(self, test_client: TestClient) -> None:
        resp = self._post(test_client, _FakeBroker(0))
        assert resp.status_code == 200
        assert resp.json() == {"queue": _DLQ, "replayed": 0, "remaining": 0}

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_confirm_failure_loses_nothing(self, mock_audit: AsyncMock, test_client: TestClient) -> None:
        broker = _FakeBroker(3, fail_publish_at=1)
        resp = self._post(test_client, broker)
        assert resp.status_code == 502
        assert len(broker.work) == 1
        assert [m.body for m in broker.dlq] == [b"1", b"2"]  # the unconfirmed message is back in the DLQ
        assert broker.unacked == []
        assert mock_audit.await_args.kwargs["details"]["replayed_count"] == 1
        assert mock_audit.await_args.kwargs["details"]["failed"] is True

    def test_unroutable_publish_loses_nothing(self, test_client: TestClient) -> None:
        broker = _FakeBroker(2, unroutable=True)
        resp = self._post(test_client, broker)
        assert resp.status_code == 502
        assert len(broker.dlq) == 2
        assert broker.unacked == []

    def test_missing_work_queue_is_conflict_and_moves_nothing(self, test_client: TestClient) -> None:
        broker = _FakeBroker(2, work_exists=False)
        resp = self._post(test_client, broker)
        assert resp.status_code == 409
        assert len(broker.dlq) == 2
        assert broker.work == []

    def test_invalid_queue(self, test_client: TestClient) -> None:
        with patch("api.routers.admin.AsyncResilientRabbitMQ") as rabbitmq_cls:
            resp = test_client.post("/api/admin/dlq/replay/nonexistent-queue", headers=_admin_auth_headers())
        assert resp.status_code == 404
        rabbitmq_cls.assert_not_called()

    def test_work_queue_name_is_not_replayable(self, test_client: TestClient) -> None:
        resp = test_client.post(f"/api/admin/dlq/replay/{_DLQ.removesuffix('.dlq')}", headers=_admin_auth_headers())
        assert resp.status_code == 404

    def test_unauthorized(self, test_client: TestClient) -> None:
        resp = test_client.post(f"/api/admin/dlq/replay/{_DLQ}")
        assert resp.status_code in (401, 403)

    def test_limit_is_bounded(self, test_client: TestClient) -> None:
        for bad in ("0", "5001"):
            resp = test_client.post(f"/api/admin/dlq/replay/{_DLQ}?limit={bad}", headers=_admin_auth_headers())
            assert resp.status_code == 422

    def test_broker_unreachable_returns_502(self, test_client: TestClient) -> None:
        rabbitmq = MagicMock()
        rabbitmq.connect = AsyncMock(side_effect=Exception("Failed to establish RabbitMQ connection after 1 attempts"))
        rabbitmq.close = AsyncMock()
        with patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=rabbitmq):
            resp = test_client.post(f"/api/admin/dlq/replay/{_DLQ}", headers=_admin_auth_headers())
        assert resp.status_code == 502
        assert resp.json()["replayed"] == 0
        assert resp.json()["remaining"] is None  # unknown, not an empty DLQ
        rabbitmq.close.assert_awaited_once()

    def test_partial_failure_502_carries_replayed_and_remaining(self, test_client: TestClient) -> None:
        broker = _FakeBroker(3, fail_publish_at=1)
        resp = self._post(test_client, broker)
        assert resp.status_code == 502
        body = resp.json()
        assert set(body) == {"detail", "replayed", "remaining"}
        assert body["replayed"] == 1
        assert body["remaining"] == 2
        assert body["detail"] == "RabbitMQ unreachable or replay failed after 1 replayed; unreplayed messages remain in the DLQ"

    def test_partial_failure_502_counts_only_what_is_left(self, test_client: TestClient) -> None:
        broker = _FakeBroker(5, fail_publish_at=2)
        resp = self._post(test_client, broker, "?limit=4")
        assert resp.status_code == 502
        assert resp.json()["replayed"] == 2
        assert resp.json()["remaining"] == len(broker.dlq) == 3


class TestRabbitmqUrl:
    def test_url_quotes_credentials(self) -> None:
        from api.config import ApiConfig

        config = replace(ApiConfig.from_env(), rabbitmq_host="mq", rabbitmq_port=5673, rabbitmq_username="u@x", rabbitmq_password="p/w:d")  # noqa: S106
        assert config.rabbitmq_url == "amqp://u%40x:p%2Fw%3Ad@mq:5673/%2F"


class TestGetExtraction:
    def test_success(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(
            return_value={
                "id": extraction_id,
                "triggered_by": TEST_ADMIN_ID,
                "status": "completed",
                "started_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
                "completed_at": datetime(2026, 1, 1, 0, 10, tzinfo=UTC),
                "record_counts": {"artists": 100},
                "error_message": None,
                "extractor_version": "1.0.0",
                "created_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            }
        )

        resp = test_client.get(
            f"/api/admin/extractions/{extraction_id}",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "completed"
        assert data["duration_seconds"] == 600.0

    def test_not_found(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value=None)

        resp = test_client.get(
            f"/api/admin/extractions/{uuid4()}",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 404

    def test_no_duration_when_incomplete(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(
            return_value={
                "id": extraction_id,
                "triggered_by": TEST_ADMIN_ID,
                "status": "running",
                "started_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
                "completed_at": None,
                "record_counts": None,
                "error_message": None,
                "extractor_version": None,
                "created_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            }
        )

        resp = test_client.get(
            f"/api/admin/extractions/{extraction_id}",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["duration_seconds"] is None


class TestExtractionListWithData:
    def test_list_with_rows(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"total": 1})
        mock_cur.fetchall = AsyncMock(
            return_value=[
                {
                    "id": extraction_id,
                    "triggered_by": TEST_ADMIN_ID,
                    "status": "completed",
                    "started_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
                    "completed_at": datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
                    "record_counts": {"artists": 50},
                    "error_message": None,
                    "extractor_version": "1.0.0",
                    "created_at": datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
                }
            ]
        )

        resp = test_client.get(
            "/api/admin/extractions",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert len(data["extractions"]) == 1
        assert data["extractions"][0]["duration_seconds"] == 300.0


def _extraction_row(status: str, completed_at: datetime | None) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "triggered_by": TEST_ADMIN_ID,
        "status": status,
        "started_at": datetime(2026, 11, 6, 19, 0, tzinfo=UTC),
        "completed_at": completed_at,
        "record_counts": {"artists": 50},
        "error_message": None,
        "extractor_version": "1.0.0",
        "created_at": datetime(2026, 11, 6, 19, 0, tzinfo=UTC),
    }


class TestFinishedRunsReadAsCompleted:
    """Rows stored as waiting with completed_at set are finished runs; parked ones are not."""

    FINISHED = datetime(2026, 11, 6, 20, 20, 24, tzinfo=UTC)

    def test_list_shows_stored_waiting_with_completed_at_as_completed(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value={"total": 4})
        mock_cur.fetchall = AsyncMock(
            return_value=[
                _extraction_row("waiting", self.FINISHED),
                _extraction_row("waiting", None),
                _extraction_row("pending", None),
                _extraction_row("running", None),
            ]
        )
        resp = test_client.get("/api/admin/extractions", headers=_admin_auth_headers())
        assert resp.status_code == 200
        assert [e["status"] for e in resp.json()["extractions"]] == ["completed", "waiting", "pending", "running"]

    def test_get_shows_stored_waiting_with_completed_at_as_completed(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        row = _extraction_row("waiting", self.FINISHED)
        mock_cur.fetchone = AsyncMock(return_value=row)
        resp = test_client.get(f"/api/admin/extractions/{row['id']}", headers=_admin_auth_headers())
        assert resp.json()["status"] == "completed"
        assert resp.json()["duration_seconds"] == 4824.0

    def test_get_keeps_a_parked_run_waiting(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        row = _extraction_row("waiting", None)
        mock_cur.fetchone = AsyncMock(return_value=row)
        resp = test_client.get(f"/api/admin/extractions/{row['id']}", headers=_admin_auth_headers())
        assert resp.json()["status"] == "waiting"

    def test_failed_with_completed_at_stays_failed(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        row = _extraction_row("failed", self.FINISHED)
        mock_cur.fetchone = AsyncMock(return_value=row)
        resp = test_client.get(f"/api/admin/extractions/{row['id']}", headers=_admin_auth_headers())
        assert resp.json()["status"] == "failed"


class TestExtractionTriggerEdgeCases:
    @patch("api.routers.admin.httpx.AsyncClient")
    def test_unexpected_status(self, mock_client_cls: Any, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})

        mock_response = AsyncMock()
        mock_response.status_code = 500
        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(return_value=mock_response)
        mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_client_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client_instance

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 502

    @patch("api.routers.admin.httpx.AsyncClient")
    def test_connection_error(self, mock_client_cls: Any, test_client: TestClient, mock_cur: AsyncMock) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})

        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(side_effect=httpx.ConnectError("Connection refused"))
        mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_client_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client_instance

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 503

    def test_create_record_failure(self, test_client: TestClient, mock_cur: AsyncMock) -> None:
        mock_cur.fetchone = AsyncMock(return_value=None)

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 500


class TestServiceNotReady:
    def test_login_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.post(
                "/api/admin/auth/login",
                json={"email": "a@b.com", "password": "password123"},
            )
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool

    def test_list_extractions_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.get(
                "/api/admin/extractions",
                headers=_admin_auth_headers(),
            )
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool

    def test_get_extraction_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.get(
                f"/api/admin/extractions/{uuid4()}",
                headers=_admin_auth_headers(),
            )
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool

    def test_trigger_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.post(
                "/api/admin/extractions/trigger",
                json={"source": "discogs"},
                headers=_admin_auth_headers(),
            )
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool

    def test_dlq_purge_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_config = admin_mod._config
        admin_mod._config = None
        try:
            resp = test_client.post(
                "/api/admin/dlq/purge/groovemap-discogs-graphinator-artists.dlq",
                headers=_admin_auth_headers(),
            )
            assert resp.status_code == 503
        finally:
            admin_mod._config = original_config


class TestTrackExtraction:
    @pytest.mark.asyncio
    async def test_completed_extraction(self) -> None:
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            # A run that produced records was necessarily observed
            # running first — the tracker only accepts a terminal status after that.
            running_response = MagicMock()
            running_response.status_code = 200
            running_response.json.return_value = {
                "extraction_status": "running",
                "extraction_progress": {"artists": 10, "labels": 0, "masters": 0, "releases": 0},
            }
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "completed",
                "extraction_progress": {"artists": 100, "labels": 50, "masters": 25, "releases": 200},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(side_effect=[running_response, mock_response])
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        # Tracker must write the observed status verbatim — not map "completed" elsewhere.
        executed = [call.args for call in mock_cur.execute.await_args_list]
        terminal_calls = [args for args in executed if "completed_at = NOW()" in args[0]]
        assert terminal_calls, "expected a terminal UPDATE with completed_at"
        terminal_sql, terminal_params = terminal_calls[-1]
        assert "SET status = 'completed'" in terminal_sql
        assert terminal_params[1] == extraction_id

        admin_mod._pool = original_pool
        admin_mod._config = original_config

    @pytest.mark.asyncio
    async def test_waiting_extraction(self) -> None:
        """Extractor transitions Completed → Waiting before the tracker's 10s poll
        fires, so "waiting" is the common terminal-success value. The tracker must
        accept it and store the finished run as "completed", not "waiting"."""
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            # A run that produced records was necessarily observed
            # running first — the tracker only accepts a terminal status after that.
            running_response = MagicMock()
            running_response.status_code = 200
            running_response.json.return_value = {
                "extraction_status": "running",
                "extraction_progress": {"artists": 10, "labels": 0, "masters": 0, "releases": 0},
            }
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "waiting",
                "extraction_progress": {"artists": 100, "labels": 50, "masters": 25, "releases": 200},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(side_effect=[running_response, mock_response])
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        # The terminal UPDATE stores the finished run as completed, though the extractor said waiting.
        executed = [call.args for call in mock_cur.execute.await_args_list]
        terminal_calls = [args for args in executed if "completed_at = NOW()" in args[0]]
        assert terminal_calls, "expected a terminal UPDATE with completed_at"
        terminal_sql, terminal_params = terminal_calls[-1]
        assert "SET status = 'completed'" in terminal_sql
        assert "waiting" not in terminal_sql
        assert terminal_params[1] == extraction_id

        admin_mod._pool = original_pool
        admin_mod._config = original_config

    @pytest.mark.asyncio
    async def test_parked_waiting_is_not_recorded_as_success(self) -> None:
        """The "waiting" status is also the PARKED state before a trigger
        takes effect. If the extractor consumes the trigger and then fails before the
        run starts, status stays "waiting" forever — and because extraction_progress is
        only reset inside process_*_data, the phantom run carries the PREVIOUS run's
        counts, so the false success looks entirely convincing."""
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "waiting",
                # A previous run's counters, never cleared because this run never started.
                "extraction_progress": {"artists": 100, "labels": 50, "masters": 25, "releases": 200, "total": 375},
                # ...and stale activity timestamps to match (hours old).
                "last_extraction_time": {"artists": 7200.0, "labels": 7300.0, "masters": None, "releases": 7100.0},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=mock_response)
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        executed = [call.args for call in mock_cur.execute.await_args_list]
        terminal_calls = [args for args in executed if "completed_at = NOW()" in args[0]]
        assert terminal_calls, "expected a terminal UPDATE with completed_at"
        terminal_sql, terminal_params = terminal_calls[-1]
        assert "status = 'failed'" in terminal_sql
        assert "never started" in terminal_params[0]

        admin_mod._pool = original_pool
        admin_mod._config = original_config

    @pytest.mark.asyncio
    async def test_short_run_with_cleared_counters_is_still_success(self) -> None:
        """The gate must not false-alarm on a legitimate short run. A trigger against an
        already-processed version passes running → completed → waiting entirely between
        two 10s polls; process_*_data cleared the counters as its first act, which is
        what proves the run actually began."""
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "waiting",
                "extraction_progress": {"artists": 0, "labels": 0, "masters": 0, "releases": 0, "total": 0},
                "last_extraction_time": {"artists": None, "labels": None, "masters": None, "releases": None},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=mock_response)
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        executed = [call.args for call in mock_cur.execute.await_args_list]
        terminal_calls = [args for args in executed if "completed_at = NOW()" in args[0]]
        terminal_sql, terminal_params = terminal_calls[-1]
        assert "SET status = 'completed'" in terminal_sql
        assert terminal_params[1] == extraction_id

        admin_mod._pool = original_pool
        admin_mod._config = original_config

    def test_run_has_started_accepts_fresh_activity_timestamps(self) -> None:
        """Activity newer than the tracking window belongs to THIS run, even when the
        counters are non-zero."""
        from api.routers.admin import _run_has_started

        health = {
            "extraction_progress": {"total": 375},
            "last_extraction_time": {"artists": 12.0, "labels": None},
        }
        assert _run_has_started(health, tracked_seconds=20) is True
        # Hours-old activity with stale counters is a parked extractor, not a run.
        stale = {
            "extraction_progress": {"total": 375},
            "last_extraction_time": {"artists": 7200.0},
        }
        assert _run_has_started(stale, tracked_seconds=20) is False

    @pytest.mark.asyncio
    async def test_failed_extraction(self) -> None:
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "failed",
                "error_message": "Disk full",
                "extraction_progress": {"artists": 10, "labels": 0, "masters": 0, "releases": 0},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=mock_response)
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        admin_mod._pool = original_pool
        admin_mod._config = original_config
        terminal = mock_cur.execute.await_args_list[-1].args
        assert "status = 'failed'" in terminal[0]
        assert terminal[1][0] == "Disk full"
        assert json.loads(terminal[1][1]) == {"artists": 10, "labels": 0, "masters": 0, "releases": 0}
        assert terminal[1][2] == extraction_id

    @pytest.mark.asyncio
    async def test_unreachable_extractor(self) -> None:
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(side_effect=httpx.ConnectError("Connection refused"))
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        admin_mod._pool = original_pool
        admin_mod._config = original_config
        terminal = mock_cur.execute.await_args_list[-1].args
        assert "status = 'failed'" in terminal[0]
        assert terminal[1] == ("Extractor became unreachable", extraction_id)
        assert mock_client_instance.get.await_count == 5

    @pytest.mark.asyncio
    async def test_non_200_health_response(self) -> None:
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_response = MagicMock()
            mock_response.status_code = 503
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=mock_response)
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        admin_mod._pool = original_pool
        admin_mod._config = original_config
        terminal = mock_cur.execute.await_args_list[-1].args
        assert "status = 'failed'" in terminal[0]
        assert terminal[1] == ("Extractor became unreachable", extraction_id)
        assert mock_client_instance.get.await_count == 5

    @pytest.mark.asyncio
    async def test_cancelled(self) -> None:
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config

        extraction_id = str(uuid4())
        admin_mod._tracking_tasks[extraction_id] = MagicMock()

        with patch("api.routers.admin.asyncio.sleep", side_effect=asyncio.CancelledError):
            await admin_mod._track_extraction(extraction_id, "discogs")

        assert extraction_id not in admin_mod._tracking_tasks

        admin_mod._pool = original_pool
        admin_mod._config = original_config

    @pytest.mark.asyncio
    async def test_no_pool(self) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None

        await admin_mod._track_extraction("fake-id", "discogs")

        admin_mod._pool = original_pool

    @pytest.mark.asyncio
    async def test_timeout_after_max_iterations(self) -> None:
        """Test that extraction tracking times out after _MAX_TRACKING_ITERATIONS."""
        import api.routers.admin as admin_mod

        mock_pool = MagicMock()
        mock_cur = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool.connection = MagicMock(return_value=conn_ctx)

        mock_config = MagicMock()
        mock_config.extractor_discogs_host = "localhost"
        mock_config.extractor_discogs_port = 8000

        original_pool = admin_mod._pool
        original_config = admin_mod._config
        original_max = admin_mod._MAX_TRACKING_ITERATIONS
        admin_mod._pool = mock_pool
        admin_mod._config = mock_config
        admin_mod._MAX_TRACKING_ITERATIONS = 2  # Low iteration count for test

        extraction_id = str(uuid4())

        with (
            patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
            patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
        ):
            # Return "extracting" status (non-terminal) forever
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "extraction_status": "extracting",
                "extraction_progress": {"artists": 50, "labels": 25, "masters": 10, "releases": 100},
            }
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=mock_response)
            mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client_instance

            await admin_mod._track_extraction(extraction_id, "discogs")

        # Verify the extraction was marked as failed due to timeout
        calls = mock_cur.execute.call_args_list
        final_call_sql = calls[-1][0][0]
        assert "failed" in final_call_sql
        assert "timed out" in calls[-1][0][1][0]

        admin_mod._pool = original_pool
        admin_mod._config = original_config
        admin_mod._MAX_TRACKING_ITERATIONS = original_max


# ---------------------------------------------------------------------------
# Phase 2 endpoint tests — User Stats, Sync Activity, Storage
# ---------------------------------------------------------------------------


class TestUserStatsEndpoint:
    """Tests for GET /api/admin/users/stats."""

    def test_returns_200_with_admin_token(self, test_client: TestClient) -> None:
        with patch("api.routers.admin.get_user_stats", new_callable=AsyncMock) as mock_fn:
            mock_fn.return_value = {
                "total_users": 10,
                "active_7d": 5,
                "active_30d": 8,
                "oauth_connection_rate": 0.5,
                "registrations": {"daily": [], "weekly": [], "monthly": []},
            }
            resp = test_client.get("/api/admin/users/stats", headers=_admin_auth_headers())
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_users"] == 10

    def test_rejects_without_token(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/users/stats")
        assert resp.status_code == 401

    def test_rejects_user_token(self, test_client: TestClient, valid_token: str) -> None:
        resp = test_client.get(
            "/api/admin/users/stats",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert resp.status_code in (401, 403)

    def test_user_stats_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.get("/api/admin/users/stats", headers=_admin_auth_headers())
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool


class TestSyncActivityEndpoint:
    """Tests for GET /api/admin/users/sync-activity."""

    def test_returns_200_with_admin_token(self, test_client: TestClient) -> None:
        with patch("api.routers.admin.get_sync_activity", new_callable=AsyncMock) as mock_fn:
            period = {
                "total_syncs": 10,
                "syncs_per_day": 1.4,
                "avg_items_synced": 50.0,
                "failure_rate": 0.1,
                "total_failures": 1,
            }
            mock_fn.return_value = {"period_7d": period, "period_30d": period}
            resp = test_client.get("/api/admin/users/sync-activity", headers=_admin_auth_headers())
            assert resp.status_code == 200

    def test_rejects_without_token(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/users/sync-activity")
        assert resp.status_code == 401

    def test_sync_activity_not_ready(self, test_client: TestClient) -> None:
        import api.routers.admin as admin_mod

        original_pool = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.get("/api/admin/users/sync-activity", headers=_admin_auth_headers())
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original_pool


class TestStorageEndpoint:
    """Tests for GET /api/admin/storage."""

    def test_returns_200_with_all_sources(self, test_client: TestClient) -> None:
        with (
            patch("api.routers.admin.get_neo4j_storage", new_callable=AsyncMock) as mock_neo4j,
            patch("api.routers.admin.get_postgres_storage", new_callable=AsyncMock) as mock_pg,
            patch("api.routers.admin.get_valkey_storage", new_callable=AsyncMock) as mock_valkey,
        ):
            mock_neo4j.return_value = {"status": "ok", "nodes": [], "relationships": [], "store_sizes": None}
            mock_pg.return_value = {"status": "ok", "tables": [], "total_size": "10 MB"}
            mock_valkey.return_value = {"status": "ok", "memory_used": "1M", "memory_peak": "2M", "total_keys": 5, "keys_by_prefix": {}}
            resp = test_client.get("/api/admin/storage", headers=_admin_auth_headers())
            assert resp.status_code == 200
            data = resp.json()
            assert data["neo4j"]["status"] == "ok"
            assert data["postgresql"]["status"] == "ok"
            assert data["valkey"]["status"] == "ok"

    def test_partial_failure(self, test_client: TestClient) -> None:
        with (
            patch("api.routers.admin.get_neo4j_storage", new_callable=AsyncMock) as mock_neo4j,
            patch("api.routers.admin.get_postgres_storage", new_callable=AsyncMock) as mock_pg,
            patch("api.routers.admin.get_valkey_storage", new_callable=AsyncMock) as mock_valkey,
        ):
            mock_neo4j.side_effect = Exception("connection refused")
            mock_pg.return_value = {"status": "ok", "tables": [], "total_size": "10 MB"}
            mock_valkey.return_value = {"status": "ok", "memory_used": "1M", "memory_peak": "2M", "total_keys": 0, "keys_by_prefix": {}}
            resp = test_client.get("/api/admin/storage", headers=_admin_auth_headers())
            assert resp.status_code == 200
            data = resp.json()
            assert data["neo4j"]["status"] == "error"
            assert data["postgresql"]["status"] == "ok"

    def test_rejects_without_token(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/storage")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Media mapping coverage endpoint tests
# ---------------------------------------------------------------------------


_UNMAPPED_PATH = "/api/admin/media/unmapped"


def _unmapped_payload(provider: str, **overrides: Any) -> dict[str, Any]:
    """A representative get_unmapped_media() return value."""
    payload = {
        "provider": provider,
        "media_tagged_releases": 500,
        "releases_with_unmapped": 125,
        "unmapped_rate": 0.25,
        "limit": 20,
        "top_unmapped": [
            {"kind": "format", "name": "Lathe Cut", "releases": 80},
            {"kind": "description", "name": "Hand-Numbered", "releases": 45},
        ],
    }
    payload.update(overrides)
    return payload


class TestUnmappedMedia:
    @patch("api.routers.admin.get_unmapped_media")
    def test_discogs_success(self, mock_query: Any, test_client: TestClient) -> None:
        mock_query.return_value = _unmapped_payload("discogs")
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers())

        assert resp.status_code == 200
        data = resp.json()
        assert data["provider"] == "discogs"
        assert data["media_tagged_releases"] == 500
        assert data["releases_with_unmapped"] == 125
        assert data["top_unmapped"][0] == {"kind": "format", "name": "Lathe Cut", "releases": 80}
        assert mock_query.call_args[0][1] == "discogs"

    @patch("api.routers.admin.get_unmapped_media")
    def test_musicbrainz_success(self, mock_query: Any, test_client: TestClient) -> None:
        mock_query.return_value = _unmapped_payload(
            "musicbrainz",
            media_tagged_releases=40,
            releases_with_unmapped=10,
            top_unmapped=[{"kind": "format", "name": "DAT", "releases": 7}],
        )
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=musicbrainz", headers=_admin_auth_headers())

        assert resp.status_code == 200
        data = resp.json()
        assert data["provider"] == "musicbrainz"
        assert data["top_unmapped"] == [{"kind": "format", "name": "DAT", "releases": 7}]
        assert mock_query.call_args[0][1] == "musicbrainz"

    @patch("api.routers.admin.get_unmapped_media")
    def test_response_matches_the_published_model(self, mock_query: Any, test_client: TestClient) -> None:
        """The body must validate against UnmappedMediaResponse, which forbids extra keys."""
        from api.models import UnmappedMediaResponse

        mock_query.return_value = _unmapped_payload("discogs")
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers())

        assert resp.status_code == 200
        model = UnmappedMediaResponse.model_validate(resp.json())
        assert model.provider == "discogs"
        assert model.top_unmapped[0].name == "Lathe Cut"

    @patch("api.routers.admin.get_unmapped_media")
    def test_empty_result(self, mock_query: Any, test_client: TestClient) -> None:
        mock_query.return_value = _unmapped_payload(
            "musicbrainz",
            media_tagged_releases=0,
            releases_with_unmapped=0,
            unmapped_rate=0.0,
            top_unmapped=[],
        )
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=musicbrainz", headers=_admin_auth_headers())

        assert resp.status_code == 200
        data = resp.json()
        assert data["media_tagged_releases"] == 0
        assert data["unmapped_rate"] == 0.0
        assert data["top_unmapped"] == []

    @patch("api.routers.admin.get_unmapped_media")
    def test_unknown_provider_returns_422(self, mock_query: Any, test_client: TestClient) -> None:
        from api.queries.media_coverage_queries import UnknownProviderError

        mock_query.side_effect = UnknownProviderError("bandcamp")
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=bandcamp", headers=_admin_auth_headers())

        assert resp.status_code == 422
        assert "bandcamp" in resp.json()["detail"]

    def test_unknown_provider_returns_422_end_to_end(self, test_client: TestClient) -> None:
        """Unpatched: the real query function rejects the provider before any DB access."""
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=bandcamp", headers=_admin_auth_headers())
        assert resp.status_code == 422

    def test_missing_provider_returns_422(self, test_client: TestClient) -> None:
        resp = test_client.get(_UNMAPPED_PATH, headers=_admin_auth_headers())
        assert resp.status_code == 422

    @patch("api.routers.admin.get_unmapped_media")
    def test_limit_is_forwarded(self, mock_query: Any, test_client: TestClient) -> None:
        mock_query.return_value = _unmapped_payload("discogs", limit=5)
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs&limit=5", headers=_admin_auth_headers())

        assert resp.status_code == 200
        assert mock_query.call_args[0][2] == 5

    @patch("api.routers.admin.get_unmapped_media")
    def test_limit_defaults_when_omitted(self, mock_query: Any, test_client: TestClient) -> None:
        mock_query.return_value = _unmapped_payload("discogs")
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers())

        assert resp.status_code == 200
        assert mock_query.call_args[0][2] == DEFAULT_LIMIT

    @pytest.mark.parametrize("limit", [0, -1, MAX_LIMIT + 1])
    def test_out_of_range_limit_returns_422(self, test_client: TestClient, limit: int) -> None:
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs&limit={limit}", headers=_admin_auth_headers())
        assert resp.status_code == 422

    def test_no_token_returns_401_or_403(self, test_client: TestClient) -> None:
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs")
        assert resp.status_code in (401, 403)

    def test_invalid_token_is_rejected(self, test_client: TestClient) -> None:
        resp = test_client.get(
            f"{_UNMAPPED_PATH}?provider=discogs",
            headers=_admin_auth_headers("not-a-jwt"),
        )
        assert resp.status_code == 401

    def test_token_signed_with_the_wrong_secret_is_rejected(self, test_client: TestClient) -> None:
        forged = _make_admin_jwt(secret="attacker-secret")  # noqa: S106
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers(forged))
        assert resp.status_code == 401

    def test_user_token_is_rejected(self, test_client: TestClient) -> None:
        """A non-admin token type must not reach an admin aggregation."""
        user_token = _make_admin_jwt(token_type="access")  # noqa: S106
        resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers(user_token))
        assert resp.status_code in (401, 403)


class TestUnmappedMediaServiceUnavailable:
    def test_returns_503_when_pool_is_none(self, test_client: TestClient) -> None:
        """The aggregation returns 503 when _pool is not configured."""
        import api.routers.admin as admin_mod

        original = admin_mod._pool
        admin_mod._pool = None
        try:
            resp = test_client.get(f"{_UNMAPPED_PATH}?provider=discogs", headers=_admin_auth_headers())
            assert resp.status_code == 503
        finally:
            admin_mod._pool = original


class TestAdminTokenIsolation:
    def test_admin_token_rejected_on_user_endpoint(self, test_client: TestClient) -> None:
        """Admin tokens must not work on user endpoints."""
        admin_token = _make_admin_jwt()
        resp = test_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 401


class TestRequireAdminRevocation:
    @pytest.mark.asyncio
    async def test_revoked_token(self) -> None:
        import api.dependencies as deps

        mock_valkey = AsyncMock()
        mock_valkey.get = AsyncMock(return_value="1")  # Token is revoked
        deps.configure(TEST_JWT_SECRET, mock_valkey)

        from fastapi import HTTPException
        from fastapi.security import HTTPAuthorizationCredentials

        token = _make_admin_jwt(jti="admin:revoked-jti")
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        with pytest.raises(HTTPException) as exc_info:
            await deps.require_admin(creds)
        assert exc_info.value.status_code == 401
        assert "revoked" in exc_info.value.detail.lower()


# ---------------------------------------------------------------------------
# Phase 4 — Audit Log endpoint tests
# ---------------------------------------------------------------------------


class TestAuditLog:
    @patch("api.routers.admin.get_audit_log")
    def test_list_audit_log(self, mock_get_audit_log: Any, test_client: TestClient) -> None:
        mock_get_audit_log.return_value = {
            "entries": [
                {
                    "id": "00000000-0000-0000-0000-000000000001",
                    "admin_id": TEST_ADMIN_ID,
                    "admin_email": TEST_ADMIN_EMAIL,
                    "action": "admin.login",
                    "target": TEST_ADMIN_EMAIL,
                    "details": {"success": True},
                    "created_at": datetime.now(UTC).isoformat(),
                },
            ],
            "total": 1,
            "page": 1,
            "page_size": 50,
        }

        resp = test_client.get(
            "/api/admin/audit-log",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert len(data["entries"]) == 1
        assert data["entries"][0]["action"] == "admin.login"

    def test_audit_log_requires_admin(self, test_client: TestClient) -> None:
        resp = test_client.get("/api/admin/audit-log")
        assert resp.status_code in (401, 403)

    @patch("api.routers.admin._pool", None)
    def test_audit_log_503_when_pool_none(self, test_client: TestClient) -> None:
        resp = test_client.get(
            "/api/admin/audit-log",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 503

    @patch("api.routers.admin.get_audit_log")
    def test_audit_log_passes_pagination_params(self, mock_get_audit_log: Any, test_client: TestClient) -> None:
        """Verify page and page_size are forwarded to the query function."""
        mock_get_audit_log.return_value = {"entries": [], "total": 0, "page": 3, "page_size": 25}

        resp = test_client.get(
            "/api/admin/audit-log?page=3&page_size=25",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        mock_get_audit_log.assert_called_once()
        call_kwargs = mock_get_audit_log.call_args
        assert call_kwargs.kwargs.get("page") == 3 or call_kwargs[1].get("page") == 3
        assert call_kwargs.kwargs.get("page_size") == 25 or call_kwargs[1].get("page_size") == 25

    @patch("api.routers.admin.get_audit_log")
    def test_audit_log_passes_action_filter(self, mock_get_audit_log: Any, test_client: TestClient) -> None:
        """Verify action filter is forwarded to the query function."""
        mock_get_audit_log.return_value = {"entries": [], "total": 0, "page": 1, "page_size": 50}

        resp = test_client.get(
            "/api/admin/audit-log?action=dlq.purge",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        call_kwargs = mock_get_audit_log.call_args
        assert call_kwargs.kwargs.get("action_filter") == "dlq.purge" or call_kwargs[1].get("action_filter") == "dlq.purge"

    @patch("api.routers.admin.get_audit_log")
    def test_audit_log_clamps_page_size(self, mock_get_audit_log: Any, test_client: TestClient) -> None:
        """Verify page_size is clamped to max 100."""
        mock_get_audit_log.return_value = {"entries": [], "total": 0, "page": 1, "page_size": 100}

        resp = test_client.get(
            "/api/admin/audit-log?page_size=500",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        call_kwargs = mock_get_audit_log.call_args
        page_size = call_kwargs.kwargs.get("page_size") or call_kwargs[1].get("page_size")
        assert page_size == 100


class TestAuditLogging:
    """Verify audit entries are recorded for all admin write actions."""

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_login_success_records_audit(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
        )
        assert resp.status_code == 200
        # Verify audit entry was recorded for successful login
        mock_audit.assert_called()
        # Find the success=True call (there may be multiple calls)
        calls = mock_audit.call_args_list
        success_call = [c for c in calls if c.kwargs.get("details", {}).get("success") is True]
        assert len(success_call) == 1
        assert success_call[0].kwargs["action"] == "admin.login"
        assert success_call[0].kwargs["target"] == TEST_ADMIN_ID, "the account id, never the address"

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_login_failure_records_audit(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row()
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "wrongpassword"},
        )
        assert resp.status_code == 401
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "admin.login"
        assert mock_audit.call_args.kwargs["details"]["success"] is False
        assert mock_audit.call_args.kwargs["target"] == TEST_ADMIN_ID, "the account id, never the address"

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_login_for_an_address_with_no_account_writes_no_audit_row(
        self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock
    ) -> None:
        """No account means no admin_id to attribute a row to, so the typed address is stored nowhere."""
        mock_cur.fetchone = AsyncMock(return_value=None)

        resp = test_client.post("/api/admin/auth/login", json={"email": "nobody@example.test", "password": "wrongpassword"})

        assert resp.status_code == 401
        mock_audit.assert_not_called()

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_login_non_admin_records_audit(self, mock_audit: AsyncMock, test_client: TestClient, mock_cur: AsyncMock) -> None:
        admin_row = _make_admin_row(is_admin=False)
        mock_cur.fetchone = AsyncMock(return_value=admin_row)

        resp = test_client.post(
            "/api/admin/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "adminpassword123"},
        )
        assert resp.status_code == 403
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "admin.login"
        assert mock_audit.call_args.kwargs["details"]["reason"] == "not_admin"

    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_logout_records_audit(self, mock_audit: AsyncMock, test_client: TestClient) -> None:
        resp = test_client.post(
            "/api/admin/auth/logout",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "admin.logout"
        assert mock_audit.call_args.kwargs["target"] == TEST_ADMIN_EMAIL

    @patch("api.routers.admin.httpx.AsyncClient")
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_extraction_trigger_records_audit(
        self, mock_audit: AsyncMock, mock_client_cls: Any, test_client: TestClient, mock_cur: AsyncMock
    ) -> None:
        extraction_id = str(uuid4())
        mock_cur.fetchone = AsyncMock(return_value={"id": extraction_id})

        mock_response = AsyncMock()
        mock_response.status_code = 202
        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(return_value=mock_response)
        mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_client_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client_instance

        resp = test_client.post(
            "/api/admin/extractions/trigger",
            json={"source": "discogs"},
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 202
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "extraction.trigger"
        assert mock_audit.call_args.kwargs["details"]["extraction_id"] == extraction_id

    @patch("api.routers.admin.AsyncResilientRabbitMQ", return_value=_fake_rabbitmq())
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_dlq_purge_records_audit(self, mock_audit: AsyncMock, _mock_rabbitmq: MagicMock, test_client: TestClient) -> None:
        resp = test_client.post(
            "/api/admin/dlq/purge/groovemap-discogs-graphinator-artists.dlq",
            headers=_admin_auth_headers(),
        )
        assert resp.status_code == 200
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["action"] == "dlq.purge"
        assert mock_audit.call_args.kwargs["target"] == "groovemap-discogs-graphinator-artists.dlq"


class TestAdminAuthSecurity:
    """Security tests for admin authentication."""

    def test_forged_admin_jwt_rejected_by_db_verification(self, test_client: TestClient) -> None:
        """A token with type=admin is rejected when DB says user is not an admin."""
        import api.dependencies as deps

        # Create a mock pool that returns is_admin=False
        reject_pool = MagicMock()
        reject_cur = AsyncMock()
        reject_cur.fetchone = AsyncMock(return_value={"is_admin": False})
        reject_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=reject_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        reject_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=reject_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        reject_pool.connection = MagicMock(return_value=conn_ctx)

        original_pool = deps._pool
        deps._pool = reject_pool
        try:
            token = _make_admin_jwt()
            resp = test_client.get(
                "/api/admin/audit-log",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 403
        finally:
            deps._pool = original_pool


class TestTrackExtractionResilience:
    """The tracker polls every 10s for up to 24h and does
    resp.json() + PG writes inside the loop. A transient error (non-JSON body,
    PG disconnect) that is not an httpx.RequestError must NOT kill the task and
    leave the extraction_history row stuck in 'running' forever.
    """

    @staticmethod
    def _pool(execute_side_effect: Any = None) -> tuple[MagicMock, AsyncMock]:
        mock_cur = AsyncMock()
        if execute_side_effect is not None:
            mock_cur.execute = AsyncMock(side_effect=execute_side_effect)
        else:
            mock_cur.execute = AsyncMock()
        mock_conn = AsyncMock()
        cur_ctx = AsyncMock()
        cur_ctx.__aenter__ = AsyncMock(return_value=mock_cur)
        cur_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=cur_ctx)
        conn_ctx = AsyncMock()
        conn_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        conn_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_pool = MagicMock()
        mock_pool.connection = MagicMock(return_value=conn_ctx)
        return mock_pool, mock_cur

    @pytest.mark.asyncio
    async def test_non_json_body_does_not_kill_tracker(self) -> None:
        """A 200 body that isn't valid JSON is counted as a failure; after the
        consecutive-failure gate trips, a terminal 'failed' status is written —
        the row never stays 'running'."""
        import api.routers.admin as admin_mod

        mock_pool, mock_cur = self._pool()
        mock_config = MagicMock(extractor_discogs_host="localhost", extractor_discogs_port=8000)
        original_pool, original_config = admin_mod._pool, admin_mod._config
        admin_mod._pool, admin_mod._config = mock_pool, mock_config

        try:
            with (
                patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
                patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
            ):
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.side_effect = ValueError("not json")
                mock_client = AsyncMock()
                mock_client.get = AsyncMock(return_value=mock_response)
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=False)
                mock_client_cls.return_value = mock_client

                await admin_mod._track_extraction(str(uuid4()), "discogs")
        finally:
            admin_mod._pool, admin_mod._config = original_pool, original_config

        executed = [call.args[0] for call in mock_cur.execute.await_args_list]
        terminal = [sql for sql in executed if "status = 'failed'" in sql and "completed_at = NOW()" in sql]
        assert terminal, "tracker must write a terminal 'failed' status, not leave the row running"

    @pytest.mark.asyncio
    async def test_unexpected_crash_triggers_safety_net(self) -> None:
        """If an unexpected exception escapes the poll loop entirely, the final
        safety net marks the record 'failed' ('Tracking task crashed')."""
        import api.routers.admin as admin_mod

        executed_params: list[Any] = []

        def flaky_execute(_sql: str, params: Any = None, *_args: Any, **_kwargs: Any) -> None:
            executed_params.append(params)
            # The max-failures terminal write blows up (e.g. transient PG error),
            # escaping the loop and reaching the outer safety net.
            if params and "Extractor became unreachable" in tuple(params):
                raise RuntimeError("pool exhausted")
            return None

        mock_pool, _ = self._pool(execute_side_effect=flaky_execute)
        mock_config = MagicMock(extractor_discogs_host="localhost", extractor_discogs_port=8000)
        original_pool, original_config = admin_mod._pool, admin_mod._config
        admin_mod._pool, admin_mod._config = mock_pool, mock_config

        try:
            with (
                patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
                patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
            ):
                mock_client = AsyncMock()
                # Unexpected (non-httpx) error on every poll → drives consecutive
                # failures to the gate, whose terminal write then raises.
                mock_client.get = AsyncMock(side_effect=RuntimeError("boom"))
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=False)
                mock_client_cls.return_value = mock_client

                # Must not raise — the safety net swallows and records the crash.
                await admin_mod._track_extraction(str(uuid4()), "discogs")
        finally:
            admin_mod._pool, admin_mod._config = original_pool, original_config

        assert any(p and "Tracking task crashed" in tuple(p) for p in executed_params), "safety net must mark the crashed extraction failed"

    @pytest.mark.asyncio
    async def test_safety_net_db_failure_is_swallowed(self) -> None:
        """If the outer safety net's own 'Tracking task crashed' UPDATE also fails
        (e.g. the pool is still down), the error must be logged and swallowed — the
        tracker must never propagate an exception out of _track_extraction."""
        import api.routers.admin as admin_mod

        executed_params: list[Any] = []

        def flaky_execute(_sql: str, params: Any = None, *_args: Any, **_kwargs: Any) -> None:
            executed_params.append(params)
            # Both the max-failures terminal write AND the safety-net recovery
            # write blow up, exercising the inner except of the safety net.
            if params and ("Extractor became unreachable" in tuple(params) or "Tracking task crashed" in tuple(params)):
                raise RuntimeError("pool exhausted")
            return None

        mock_pool, _ = self._pool(execute_side_effect=flaky_execute)
        mock_config = MagicMock(extractor_discogs_host="localhost", extractor_discogs_port=8000)
        original_pool, original_config = admin_mod._pool, admin_mod._config
        admin_mod._pool, admin_mod._config = mock_pool, mock_config

        try:
            with (
                patch("api.routers.admin.asyncio.sleep", new_callable=AsyncMock),
                patch("api.routers.admin.httpx.AsyncClient") as mock_client_cls,
            ):
                mock_client = AsyncMock()
                mock_client.get = AsyncMock(side_effect=RuntimeError("boom"))
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=False)
                mock_client_cls.return_value = mock_client

                # Must not raise even though every recovery write fails.
                await admin_mod._track_extraction(str(uuid4()), "discogs")
        finally:
            admin_mod._pool, admin_mod._config = original_pool, original_config

        # The safety net still attempted the recovery write before it failed.
        assert any(p and "Tracking task crashed" in tuple(p) for p in executed_params)
