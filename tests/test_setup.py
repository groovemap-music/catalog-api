"""Tests for the catalog-setup CLI tool (api/setup.py)."""

import base64
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class TestMask:
    """Tests for the _mask helper."""

    def test_empty_string(self) -> None:
        from api.setup import _mask

        assert _mask("") == "(not set)"

    def test_short_value_fully_masked(self) -> None:
        from api.setup import _mask

        assert _mask("ab") == "****"
        assert _mask("abcd") == "****"

    def test_longer_value_shows_first_and_last(self) -> None:
        from api.setup import _mask

        result = _mask("abcdefgh")
        assert result.startswith("ab")
        assert result.endswith("gh")
        assert "****" in result

    def test_mask_length_matches_original(self) -> None:
        from api.setup import _mask

        value = "1234567890"
        result = _mask(value)
        assert len(result) == len(value)


class TestBuildConninfo:
    """Tests for _build_conninfo."""

    def test_builds_conninfo_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import _build_conninfo

        monkeypatch.setenv("POSTGRES_HOST", "db")
        monkeypatch.setenv("POSTGRES_USERNAME", "user")
        monkeypatch.setenv("POSTGRES_PASSWORD", "pass")
        monkeypatch.setenv("POSTGRES_DATABASE", "mydb")

        conninfo = _build_conninfo()
        assert "host=db" in conninfo
        assert "port=5432" in conninfo
        assert "user=user" in conninfo
        assert "password=pass" in conninfo
        assert "dbname=mydb" in conninfo

    def test_address_without_port_defaults_to_5432(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import _build_conninfo

        monkeypatch.setenv("POSTGRES_HOST", "myhost")
        monkeypatch.setenv("POSTGRES_USERNAME", "u")
        monkeypatch.setenv("POSTGRES_PASSWORD", "p")
        monkeypatch.setenv("POSTGRES_DATABASE", "d")

        conninfo = _build_conninfo()
        assert "host=myhost" in conninfo
        assert "port=5432" in conninfo

    def test_missing_env_vars_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import _build_conninfo

        for var in ("POSTGRES_HOST", "POSTGRES_USERNAME", "POSTGRES_PASSWORD", "POSTGRES_DATABASE"):
            monkeypatch.delenv(var, raising=False)

        with pytest.raises(SystemExit) as exc_info:
            _build_conninfo()
        assert exc_info.value.code == 1

    def test_partial_missing_env_vars_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import _build_conninfo

        monkeypatch.setenv("POSTGRES_HOST", "db")
        monkeypatch.delenv("POSTGRES_USERNAME", raising=False)
        monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
        monkeypatch.delenv("POSTGRES_DATABASE", raising=False)

        with pytest.raises(SystemExit) as exc_info:
            _build_conninfo()
        assert exc_info.value.code == 1


class TestShowConfig:
    """Tests for show_config."""

    def test_show_prints_masked_values(self, capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import show_config

        mock_rows = [
            {"key": "discogs_consumer_key", "value": "mykey12345"},
            {"key": "discogs_consumer_secret", "value": "mysecret678"},
        ]

        mock_cur = MagicMock()
        mock_cur.__enter__ = MagicMock(return_value=mock_cur)
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall = MagicMock(return_value=mock_rows)

        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=mock_cur)

        with patch("psycopg.connect", return_value=mock_conn):
            show_config("host=localhost dbname=test")

        captured = capsys.readouterr()
        assert "discogs_consumer_key" in captured.out
        assert "discogs_consumer_secret" in captured.out
        # Values should be masked, not shown in plain text
        assert "mykey12345" not in captured.out
        assert "mysecret678" not in captured.out

    def test_show_decrypts_encrypted_values(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        import base64

        from cryptography.fernet import Fernet

        from api.auth import get_oauth_encryption_key
        from api.setup import show_config

        master_key = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")
        monkeypatch.setenv("ENCRYPTION_MASTER_KEY", master_key)

        derived_key = get_oauth_encryption_key(master_key)
        f = Fernet(derived_key.encode("ascii"))
        encrypted_key = f.encrypt(b"mykey12345").decode("ascii")
        encrypted_secret = f.encrypt(b"mysecret678").decode("ascii")

        mock_rows = [
            {"key": "discogs_consumer_key", "value": encrypted_key},
            {"key": "discogs_consumer_secret", "value": encrypted_secret},
        ]

        mock_cur = MagicMock()
        mock_cur.__enter__ = MagicMock(return_value=mock_cur)
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall = MagicMock(return_value=mock_rows)

        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=mock_cur)

        with patch("psycopg.connect", return_value=mock_conn):
            show_config("host=localhost dbname=test")

        captured = capsys.readouterr()
        # Decrypted values should be masked (first/last 2 chars visible)
        assert "my" in captured.out  # first 2 chars of "mykey12345"
        assert "45" in captured.out  # last 2 chars of "mykey12345"
        # Raw encrypted ciphertext must not appear in output
        assert encrypted_key not in captured.out
        assert encrypted_secret not in captured.out

    def test_show_handles_unset_values(self, capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import show_config

        mock_cur = MagicMock()
        mock_cur.__enter__ = MagicMock(return_value=mock_cur)
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall = MagicMock(return_value=[])  # no rows

        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=mock_cur)

        with patch("psycopg.connect", return_value=mock_conn):
            show_config("host=localhost dbname=test")

        captured = capsys.readouterr()
        assert "(not set)" in captured.out


class TestSetConfig:
    """Tests for set_config."""

    def test_refuses_to_store_without_the_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import CredentialError, set_config

        monkeypatch.delenv("ENCRYPTION_MASTER_KEY", raising=False)
        monkeypatch.delenv("ENCRYPTION_MASTER_KEY_FILE", raising=False)

        with patch("psycopg.connect") as connect, pytest.raises(CredentialError, match="ENCRYPTION_MASTER_KEY"):
            set_config("host=localhost dbname=test", "mykey", "mysecret")
        connect.assert_not_called()

    def test_a_malformed_key_is_refused_not_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import CredentialError, set_config

        monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "too-short")

        with patch("psycopg.connect") as connect, pytest.raises(CredentialError, match="32 bytes") as caught:
            set_config("host=localhost dbname=test", "mykey", "mysecret")
        assert "too-short" not in str(caught.value)
        connect.assert_not_called()

    def test_encrypts_values_when_key_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import base64

        from api.setup import set_config

        master_key = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")
        monkeypatch.setenv("ENCRYPTION_MASTER_KEY", master_key)

        mock_cur = MagicMock()
        mock_cur.__enter__ = MagicMock(return_value=mock_cur)
        mock_cur.__exit__ = MagicMock(return_value=False)

        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=mock_cur)

        with patch("psycopg.connect", return_value=mock_conn):
            set_config("host=localhost dbname=test", "mykey", "mysecret")

        calls = mock_cur.execute.call_args_list
        stored_key_val = calls[0][0][1][1]
        stored_secret_val = calls[1][0][1][1]

        # Stored values must not be the original plaintext
        assert stored_key_val != "mykey"
        assert stored_secret_val != "mysecret"

        # Stored values must decrypt back to originals using derived key
        from cryptography.fernet import Fernet

        from api.auth import get_oauth_encryption_key

        derived_key = get_oauth_encryption_key(master_key)
        f = Fernet(derived_key.encode("ascii"))
        assert f.decrypt(stored_key_val.encode("ascii")).decode("utf-8") == "mykey"
        assert f.decrypt(stored_secret_val.encode("ascii")).decode("utf-8") == "mysecret"


class TestMain:
    """Tests for the main() entry point."""

    def test_help_exits_cleanly(self) -> None:
        from api.setup import main

        with pytest.raises(SystemExit) as exc_info, patch("sys.argv", ["catalog-setup", "--help"]):
            main()
        assert exc_info.value.code == 0

    def test_no_args_exits_with_error(self) -> None:
        from api.setup import main

        with pytest.raises(SystemExit) as exc_info, patch("sys.argv", ["catalog-setup"]):
            main()
        assert exc_info.value.code != 0

    def test_show_calls_show_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import main

        monkeypatch.setenv("POSTGRES_HOST", "db")
        monkeypatch.setenv("POSTGRES_USERNAME", "u")
        monkeypatch.setenv("POSTGRES_PASSWORD", "p")
        monkeypatch.setenv("POSTGRES_DATABASE", "d")

        with (
            patch("sys.argv", ["catalog-setup", "--show"]),
            patch("api.setup.show_config") as mock_show,
        ):
            main()

        mock_show.assert_called_once()

    def test_show_and_set_together_exits_with_error(self) -> None:
        from api.setup import main

        with pytest.raises(SystemExit) as exc_info, patch("sys.argv", ["catalog-setup", "--show", "--set"]):
            main()
        assert exc_info.value.code != 0


_DB_ENV = {"POSTGRES_HOST": "db", "POSTGRES_USERNAME": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DATABASE": "d"}


@pytest.fixture
def db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide DB connection env vars and clear any Discogs credential env vars."""
    for name, value in _DB_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii"))
    for name in ("DISCOGS_CONSUMER_KEY", "DISCOGS_CONSUMER_SECRET"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)


@pytest.mark.usefixtures("db_env")
class TestSetMode:
    """Tests for `catalog-setup --set` credential resolution and the argument policy."""

    def test_prompts_hidden_for_both_values(self) -> None:
        from api.setup import main

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", side_effect=["  mykey \n", "\tmysecret  "]) as mock_getpass,
            patch("api.setup.set_config") as mock_set,
        ):
            main()

        assert mock_getpass.call_count == 2
        assert "key" in mock_getpass.call_args_list[0][0][0]
        assert "secret" in mock_getpass.call_args_list[1][0][0]
        mock_set.assert_called_once()
        _, call_key, call_secret = mock_set.call_args[0]
        assert call_key == "mykey"
        assert call_secret == "mysecret"

    def test_reads_values_from_env_without_prompting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import main

        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "envkey")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "envsecret")

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass") as mock_getpass,
            patch("api.setup.set_config") as mock_set,
        ):
            main()

        mock_getpass.assert_not_called()
        _, call_key, call_secret = mock_set.call_args[0]
        assert (call_key, call_secret) == ("envkey", "envsecret")

    def test_reads_values_from_file_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from api.setup import main

        key_file = tmp_path / "key"
        secret_file = tmp_path / "secret"
        key_file.write_text("filekey\n")
        secret_file.write_text("filesecret\n")
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY_FILE", str(key_file))
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET_FILE", str(secret_file))

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass") as mock_getpass,
            patch("api.setup.set_config") as mock_set,
        ):
            main()

        mock_getpass.assert_not_called()
        _, call_key, call_secret = mock_set.call_args[0]
        assert (call_key, call_secret) == ("filekey", "filesecret")

    def test_prompts_only_for_unset_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from api.setup import main

        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "envkey")

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", return_value="typedsecret") as mock_getpass,
            patch("api.setup.set_config") as mock_set,
        ):
            main()

        mock_getpass.assert_called_once()
        _, call_key, call_secret = mock_set.call_args[0]
        assert (call_key, call_secret) == ("envkey", "typedsecret")

    @pytest.mark.parametrize("answers", [["", "mysecret"], ["mykey", "   "], ["\t\n", "mysecret"]])
    def test_empty_prompt_input_rejected_and_nothing_written(self, answers: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", side_effect=answers),
            patch("api.setup.set_config") as mock_set,
            patch("psycopg.connect") as mock_connect,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_set.assert_not_called()
        mock_connect.assert_not_called()
        err = capsys.readouterr().err
        assert "empty" in err
        assert "Nothing was written" in err

    def test_empty_env_value_rejected(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "  ")

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass") as mock_getpass,
            patch("api.setup.set_config") as mock_set,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_getpass.assert_not_called()
        mock_set.assert_not_called()
        assert "DISCOGS_CONSUMER_KEY is empty" in capsys.readouterr().err

    def test_unreadable_secret_file_rejected(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from api.setup import main

        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET_FILE", f"{tmp_path}/missing")

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", return_value="mykey"),
            patch("api.setup.set_config") as mock_set,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_set.assert_not_called()

    def test_no_tty_input_rejected(self, capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", side_effect=EOFError),
            patch("api.setup.set_config") as mock_set,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_set.assert_not_called()
        assert "-it" in capsys.readouterr().err

    def test_set_writes_through_set_config_without_echoing(self, capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        mock_cur = MagicMock()
        mock_cur.__enter__ = MagicMock(return_value=mock_cur)
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor = MagicMock(return_value=mock_cur)

        with (
            patch("sys.argv", ["catalog-setup", "--set"]),
            patch("api.setup.getpass.getpass", side_effect=["mykey12345", "mysecret678"]),
            patch("psycopg.connect", return_value=mock_conn),
        ):
            main()

        calls = mock_cur.execute.call_args_list
        from api.auth import decrypt_oauth_token, get_oauth_encryption_key

        oauth_key = get_oauth_encryption_key(os.environ["ENCRYPTION_MASTER_KEY"])
        assert calls[0][0][1][0] == "discogs_consumer_key"
        assert calls[1][0][1][0] == "discogs_consumer_secret"
        assert decrypt_oauth_token(calls[0][0][1][1], oauth_key) == "mykey12345"
        assert decrypt_oauth_token(calls[1][0][1][1], oauth_key) == "mysecret678"
        assert calls[0][0][1][1] != "mykey12345"
        captured = capsys.readouterr()
        for secret in ("mykey12345", "mysecret678"):
            assert secret not in captured.out
            assert secret not in captured.err

    @pytest.mark.parametrize(
        "argv",
        [
            ["--consumer-key", "leakedkey", "--consumer-secret", "leakedsecret"],
            ["--consumer-key=leakedkey"],
            ["--consumer-secret", "leakedsecret"],
            ["--set", "--consumer-secret", "leakedsecret"],
            ["--show", "--consumer-key", "leakedkey"],
            ["--consumer=leakedkey"],
            ["--consumer-k", "leakedkey"],
            ["--set", "--", "--consumer-secret=leakedsecret"],
        ],
    )
    def test_secret_arguments_refused_without_echo(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        with (
            patch("sys.argv", ["catalog-setup", *argv]),
            patch("api.setup.getpass.getpass") as mock_getpass,
            patch("api.setup.set_config") as mock_set,
            patch("api.setup.show_config") as mock_show,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 2
        mock_getpass.assert_not_called()
        mock_set.assert_not_called()
        mock_show.assert_not_called()
        captured = capsys.readouterr()
        assert "no longer accepted" in captured.err
        for leaked in ("leakedkey", "leakedsecret"):
            assert leaked not in captured.out
            assert leaked not in captured.err

    @pytest.mark.parametrize(
        "argv",
        [
            ["--set", "leakedvalue"],
            ["--set=leakedvalue"],
            ["--se=leakedvalue"],
            ["--secret=leakedvalue"],
            ["--show", "--set", "leakedvalue"],
        ],
    )
    def test_unknown_arguments_refused_without_echo(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        from api.setup import main

        with (
            patch("sys.argv", ["catalog-setup", *argv]),
            patch("api.setup.set_config") as mock_set,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 2
        mock_set.assert_not_called()
        captured = capsys.readouterr()
        assert "values not shown" in captured.err
        assert "leakedvalue" not in captured.out
        assert "leakedvalue" not in captured.err
