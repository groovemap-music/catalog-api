"""Stored Discogs credentials, the signing secret and 422 bodies (gm-catalog-api-2dks)."""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from structlog.testing import capture_logs

from api.auth import decrypt_oauth_token, encrypt_oauth_token, get_oauth_encryption_key
from api.config import ApiConfig, check_jwt_secret, is_published_dev_jwt_secret
from api.credential_encryption import check_credential_encryption, encrypt_clear_credentials
from api.validation_errors import scrub_validation_errors


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

_ENV = {
    "POSTGRES_HOST": "h",
    "POSTGRES_USERNAME": "u",
    "POSTGRES_PASSWORD": "p",
    "POSTGRES_DATABASE": "d",
    "NEO4J_HOST": "bolt://n:7687",
    "NEO4J_USERNAME": "n",
    "NEO4J_PASSWORD": "p",
}
_GOOD_KEY = base64.urlsafe_b64encode(b"k" * 32).decode()


def _env(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    for name in ("ENCRYPTION_MASTER_KEY", "ENCRYPTION_MASTER_KEY_FILE", "JWT_SECRET_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**_ENV, **extra}.items():
        monkeypatch.setenv(name, value)


class TestJwtSecret:
    @pytest.mark.parametrize("secret", ["zq9", "x" * 31, "é" * 15])
    def test_short_secret_is_refused_without_printing_it(self, monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
        _env(monkeypatch, JWT_SECRET_KEY=secret)
        with pytest.raises(ValueError, match="JWT_SECRET_KEY must be at least 32 bytes") as caught:
            ApiConfig.from_env()
        assert "secrets.token_hex(32)" in str(caught.value)
        assert secret not in str(caught.value)

    def test_the_documented_placeholder_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _env(monkeypatch, JWT_SECRET_KEY="replace-with-at-least-32-random-bytes")  # noqa: S106
        with pytest.raises(ValueError, match="placeholder"):
            ApiConfig.from_env()

    @pytest.mark.parametrize("secret", ["x" * 32, "0123456789abcdef" * 4, "é" * 16])
    def test_documented_forms_start(self, monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
        _env(monkeypatch, JWT_SECRET_KEY=secret)
        assert ApiConfig.from_env().jwt_secret_key == secret

    def test_the_published_dev_value_passes_the_length_check_but_is_recognised(self) -> None:
        dev = "dev-secret-change-in-production-use-a-256-bit-random-key"
        check_jwt_secret(dev)
        assert is_published_dev_jwt_secret(dev)
        assert not is_published_dev_jwt_secret("0123456789abcdef" * 4)


class TestMasterKey:
    def test_malformed_key_stops_the_start_and_is_not_printed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _env(monkeypatch, JWT_SECRET_KEY="x" * 32, ENCRYPTION_MASTER_KEY="not-a-key")
        with pytest.raises(ValueError, match="32 bytes") as caught:
            ApiConfig.from_env()
        assert "not-a-key" not in str(caught.value)

    def test_no_key_still_starts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _env(monkeypatch, JWT_SECRET_KEY="x" * 32)
        assert ApiConfig.from_env().encryption_master_key is None

    def test_a_good_key_starts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _env(monkeypatch, JWT_SECRET_KEY="x" * 32, ENCRYPTION_MASTER_KEY=_GOOD_KEY)
        assert ApiConfig.from_env().encryption_master_key == _GOOD_KEY


class TestLinkingNeedsTheKey:
    def test_authorize_and_verify_answer_503_naming_the_variable(
        self, test_client: TestClient, test_api_config: ApiConfig, auth_headers: dict[str, str]
    ) -> None:
        import api.api as api_module

        api_module._config = replace(test_api_config, encryption_master_key=None)
        authorize = test_client.get("/api/oauth/authorize/discogs", headers=auth_headers)
        verify = test_client.post("/api/oauth/verify/discogs", headers=auth_headers, json={"state": "s", "oauth_verifier": "v"})
        for response in (authorize, verify):
            assert response.status_code == 503
            assert "ENCRYPTION_MASTER_KEY" in response.json()["detail"]


def _pool(oauth_rows: list[dict[str, Any]], config_rows: list[dict[str, Any]]) -> tuple[MagicMock, AsyncMock]:
    cur = AsyncMock()
    cur.fetchall = AsyncMock(side_effect=[oauth_rows, config_rows])
    conn = MagicMock()
    conn.cursor.return_value.__aenter__ = AsyncMock(return_value=cur)
    conn.cursor.return_value.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.connection.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.connection.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool, cur


class TestEncryptClearCredentials:
    @pytest.mark.asyncio
    async def test_clear_values_are_encrypted_and_encrypted_ones_left_alone(self) -> None:
        oauth_key = Fernet.generate_key().decode()
        already = encrypt_oauth_token("done", oauth_key)
        pool, cur = _pool(
            [
                {"id": 1, "access_token": "cleartoken123", "access_secret": "clearsecret456"},
                {"id": 2, "access_token": already, "access_secret": already},
            ],
            [{"key": "discogs_consumer_key", "value": "consumerkey"}, {"key": "discogs_consumer_secret", "value": already}],
        )

        assert await encrypt_clear_credentials(pool, oauth_key) == 2

        written = [call for call in cur.execute.await_args_list if "UPDATE" in str(call.args[0])]
        assert len(written) == 2
        token, secret = written[0].args[1][:2]
        assert decrypt_oauth_token(token, oauth_key) == "cleartoken123"
        assert decrypt_oauth_token(secret, oauth_key) == "clearsecret456"
        assert decrypt_oauth_token(written[1].args[1][0], oauth_key) == "consumerkey"

    @pytest.mark.asyncio
    async def test_second_pass_changes_nothing(self) -> None:
        oauth_key = Fernet.generate_key().decode()
        done = encrypt_oauth_token("x", oauth_key)
        pool, cur = _pool([{"id": 1, "access_token": done, "access_secret": done}], [{"key": "discogs_consumer_key", "value": done}])
        assert await encrypt_clear_credentials(pool, oauth_key) == 0
        assert not [call for call in cur.execute.await_args_list if "UPDATE" in str(call.args[0])]


class TestStartupChecks:
    @pytest.mark.asyncio
    async def test_no_key_warns_once_and_touches_nothing(self, test_api_config: ApiConfig) -> None:
        pool = MagicMock()
        with capture_logs() as logs:
            await check_credential_encryption(replace(test_api_config, encryption_master_key=None), pool)
        assert [e["alert"] for e in logs if e.get("log_level") == "warning" and "alert" in e] == ["encryption_master_key_missing"]
        assert "ENCRYPTION_MASTER_KEY" in logs[0]["event"]
        pool.connection.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_published_dev_secret_is_warned_about(self, test_api_config: ApiConfig) -> None:
        config = replace(test_api_config, encryption_master_key=None, jwt_secret_key="dev-secret-change-in-production-use-a-256-bit-random-key")  # noqa: S106
        with capture_logs() as logs:
            await check_credential_encryption(config, MagicMock())
        alerts = [e.get("alert") for e in logs]
        assert "jwt_secret_published_dev_value" in alerts
        assert all("dev-secret" not in str(e["event"]) for e in logs)

    @pytest.mark.asyncio
    async def test_with_a_key_the_pass_runs(self, test_api_config: ApiConfig) -> None:
        oauth_key = get_oauth_encryption_key(test_api_config.encryption_master_key)
        assert oauth_key
        pool, _cur = _pool([{"id": 1, "access_token": "clear", "access_secret": "clear2"}], [])
        with capture_logs() as logs:
            await check_credential_encryption(test_api_config, pool)
        assert any(e.get("rewritten") == 1 for e in logs)


class TestValidationErrorsKeepNoInput:
    def test_scrub_drops_input_and_a_validators_exception(self) -> None:
        errors = [
            {
                "type": "value_error",
                "loc": ["body", "password"],
                "msg": "bad",
                "input": "hunter2hunter2",
                "ctx": {"error": ValueError("hunter2hunter2"), "min_length": 12},
            }
        ]
        assert scrub_validation_errors(errors) == [{"type": "value_error", "loc": ["body", "password"], "msg": "bad", "ctx": {"min_length": 12}}]

    def test_register_422_names_the_field_but_not_the_password(self, test_client: TestClient) -> None:
        response = test_client.post("/api/auth/register", json={"email": "a@example.com", "password": "short-pw"})
        assert response.status_code == 422
        body = response.text
        assert "short-pw" not in body
        detail = response.json()["detail"]
        assert detail[0]["loc"][-1] == "password"
        assert detail[0]["msg"]
        assert all("input" not in item for item in detail)

    def test_admin_login_422_keeps_no_totp_code(self, test_client: TestClient) -> None:
        response = test_client.post("/api/admin/auth/login", json={"username": "x", "password": "p" * 3, "totp_code": "recovery-code-123456"})
        assert "recovery-code-123456" not in response.text
