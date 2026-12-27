"""Tests for the catalog-admin-setup CLI tool (api/admin_setup.py).

Covers connection-string construction, the create/promote, reset, demote and list
operations, and the argparse-driven ``main`` entry point. All DB and config boundaries
are mocked — no real PostgreSQL or Valkey connection is ever opened. The same CLI against
real PostgreSQL and Valkey is in ``tests/test_session_end_real.py``.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import pytest
from valkey.exceptions import ConnectionError as ValkeyConnectionError

from api import admin_setup


@contextmanager
def _cm(value: Any):
    """Minimal synchronous context manager yielding ``value``."""
    yield value


def _mock_connect(cursor: MagicMock) -> MagicMock:
    """Build a ``psycopg.connect``-style mock whose cursor() yields ``cursor``."""
    conn = MagicMock()
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    conn.cursor = MagicMock(return_value=_cm(cursor))
    connect = MagicMock(return_value=conn)
    return connect


# --------------------------------------------------------------------------- #
# _build_conninfo
# --------------------------------------------------------------------------- #
def test_build_conninfo_uses_env_and_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_HOST", "db.example.com:6432")
    monkeypatch.setenv("POSTGRES_DATABASE", "mydb")
    monkeypatch.setattr(admin_setup, "get_secret", lambda name: {"POSTGRES_USERNAME": "alice", "POSTGRES_PASSWORD": "s3cret"}[name])

    conninfo = admin_setup._build_conninfo()

    assert "host=db.example.com" in conninfo
    assert "port=6432" in conninfo
    assert "user=alice" in conninfo
    assert "password=s3cret" in conninfo
    assert "dbname=mydb" in conninfo


def test_build_conninfo_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DATABASE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(admin_setup, "get_secret", lambda _name: None)

    conninfo = admin_setup._build_conninfo()

    assert "host=localhost" in conninfo
    assert "port=5432" in conninfo
    assert "user=postgres" in conninfo
    assert "password=postgres" in conninfo
    assert "dbname=groovemap" in conninfo


def test_build_conninfo_blank_port_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PORT", "")
    monkeypatch.setenv("POSTGRES_HOST", "localhost")
    monkeypatch.setattr(admin_setup, "get_secret", lambda _name: None)

    conninfo = admin_setup._build_conninfo()

    assert "port=5432" in conninfo


class _Db:
    """A ``psycopg.connect`` stand-in: scripted ``fetchone`` answers, and one ordered log of what happened.

    The log holds each statement, each session-marker stamp and how the transaction ended (``commit`` when
    the ``with psycopg.connect(...)`` block exits cleanly, ``rollback`` when it raises), so a test can say
    that the marker was stamped inside the transaction and that a refused stamp changed nothing.
    """

    def __init__(self, *rows: Any) -> None:
        self.rows = list(rows)
        self.log: list[str] = []
        self.params: list[tuple[Any, ...]] = []
        cursor = MagicMock()
        cursor.execute.side_effect = self._execute
        cursor.fetchone.side_effect = lambda: self.rows.pop(0) if self.rows else None
        conn = MagicMock()
        conn.__enter__ = MagicMock(return_value=conn)
        conn.__exit__ = MagicMock(side_effect=self._exit)
        conn.cursor = MagicMock(return_value=_cm(cursor))
        self.connect = MagicMock(return_value=conn)

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.log.append(" ".join(sql.split()))
        self.params.append(params)

    def _exit(self, exc_type: Any, *_: Any) -> bool:
        self.log.append("rollback" if exc_type else "commit")
        return False

    def statements(self, fragment: str) -> list[str]:
        return [entry for entry in self.log if fragment in entry]


class _Revoker:
    """A ``SessionRevoker`` that logs each stamp into the database's log; ``fail`` makes Valkey refuse it."""

    def __init__(self, db: _Db, *, fail: bool = False) -> None:
        self.db = db
        self.fail = fail
        self.stamped: list[str] = []

    def stamp(self, user_id: str) -> None:
        if self.fail:
            self.db.log.append("stamp-refused")
            raise ValkeyConnectionError("connection refused")
        self.db.log.append("stamp")
        self.stamped.append(user_id)

    def clear_sign_in_locks(self, email: str) -> None:
        self.db.log.append(f"unlock {email}")


USER_ID = "00000000-0000-4000-8000-000000000001"
# password_changed_at only moves forward, so a session that names an earlier value is always outlived (gm-catalog-api-fps4).
_MONOTONIC_STAMP = "password_changed_at = GREATEST(clock_timestamp(), password_changed_at + interval '1 microsecond')"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(*rows: Any) -> _Db:
        fake = _Db(*rows)
        monkeypatch.setattr(admin_setup.psycopg, "connect", fake.connect)
        monkeypatch.setattr(admin_setup, "_hash_password", lambda pw: f"hashed:{pw}")
        return fake

    return install


# --------------------------------------------------------------------------- #
# add_admin: the one command that grants operator rights
# --------------------------------------------------------------------------- #
def test_add_admin_rejects_short_password() -> None:
    with pytest.raises(ValueError, match="at least 12 characters"):
        admin_setup.add_admin("conninfo", "admin@example.com", "short", MagicMock())


def test_add_admin_creates_a_new_operator_with_a_normalized_email(db: Any, capsys: pytest.CaptureFixture[str]) -> None:
    fake = db(None)
    revoker = _Revoker(fake)

    admin_setup.add_admin("conninfo-str", "  Admin@Example.COM  ", "longenoughpw", revoker)

    fake.connect.assert_called_once_with("conninfo-str")
    [insert] = fake.statements("INSERT INTO users")
    assert "TRUE, TRUE" in insert
    assert ("admin@example.com", "hashed:longenoughpw") in fake.params
    assert revoker.stamped == [], "a new account has no session to end"
    assert "created" in capsys.readouterr().out


def test_add_admin_promoting_an_account_signs_out_every_session_inside_the_transaction(db: Any, capsys: pytest.CaptureFixture[str]) -> None:
    fake = db((USER_ID, False, True))
    revoker = _Revoker(fake)

    admin_setup.add_admin("conninfo", "user@example.com", "longenoughpw", revoker)

    assert fake.statements("SET is_admin = TRUE")
    assert fake.log.index("stamp") < fake.log.index("commit"), "the marker is stamped before the commit"
    assert fake.log[fake.log.index("commit") + 1] == "stamp", "and again after it"
    assert fake.statements(_MONOTONIC_STAMP)
    assert fake.statements("UPDATE app_tokens SET revoked_at = NOW()")
    assert "promoted to operator" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# reset_password: a new password that never changes roles (gm-catalog-api-l620)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("is_admin", [False, True])
def test_reset_password_leaves_operator_rights_exactly_as_they_were(db: Any, capsys: pytest.CaptureFixture[str], is_admin: bool) -> None:
    fake = db((USER_ID, is_admin, True))
    revoker = _Revoker(fake)

    admin_setup.reset_password("conninfo", "  User@Example.com ", "longenoughpw", revoker)

    assert not [entry for entry in fake.log if "is_admin =" in entry or "is_admin=" in entry], "no write touches is_admin"
    assert fake.params[0] == ("user@example.com",)
    assert ("hashed:longenoughpw", USER_ID) in fake.params
    assert "role unchanged: " + ("operator" if is_admin else "user") in capsys.readouterr().out


def test_reset_password_signs_out_every_session_and_revokes_every_app_token(db: Any) -> None:
    fake = db((USER_ID, False, True))
    revoker = _Revoker(fake)

    admin_setup.reset_password("conninfo", "user@example.com", "longenoughpw", revoker)

    set_password = fake.log.index(next(iter(fake.statements("SET hashed_password"))))
    revoke_tokens = fake.log.index(next(iter(fake.statements("UPDATE app_tokens"))))
    locked = fake.log.index(next(iter(fake.statements("FOR UPDATE"))))
    assert locked < set_password < revoke_tokens < fake.log.index("stamp") < fake.log.index("commit")
    assert _MONOTONIC_STAMP in fake.log[set_password]
    assert revoker.stamped == [USER_ID, USER_ID]


def test_reset_password_changes_nothing_when_valkey_refuses_the_marker(db: Any) -> None:
    fake = db((USER_ID, False, True))

    with pytest.raises(admin_setup.AdminSetupError, match="nothing was changed"):
        admin_setup.reset_password("conninfo", "user@example.com", "longenoughpw", _Revoker(fake, fail=True))

    assert fake.log[-2:] == ["stamp-refused", "rollback"]


def test_reset_password_never_creates_an_account(db: Any) -> None:
    fake = db(None)

    with pytest.raises(admin_setup.AdminSetupError, match="No account"):
        admin_setup.reset_password("conninfo", "nobody@example.com", "longenoughpw", _Revoker(fake))

    assert not fake.statements("INSERT")
    assert fake.log[-1] == "rollback"


def test_reset_password_says_a_deactivated_account_still_cannot_sign_in(db: Any, capsys: pytest.CaptureFixture[str]) -> None:
    fake = db((USER_ID, False, False))

    admin_setup.reset_password("conninfo", "user@example.com", "longenoughpw", _Revoker(fake))

    assert "deactivated" in capsys.readouterr().out
    assert not fake.statements("is_active =")


# --------------------------------------------------------------------------- #
# demote_admin
# --------------------------------------------------------------------------- #
def test_demote_removes_operator_rights_only(db: Any, capsys: pytest.CaptureFixture[str]) -> None:
    fake = db((USER_ID,), (2,))

    admin_setup.demote_admin("conninfo", " Admin@Example.com ")

    [demote] = fake.statements("SET is_admin = FALSE")
    assert "hashed_password" not in demote
    assert fake.params[0] == ("admin@example.com",)
    assert fake.log[-1] == "commit"
    assert "no longer an operator" in capsys.readouterr().out


def test_demote_warns_when_no_operator_is_left(db: Any, capsys: pytest.CaptureFixture[str]) -> None:
    db((USER_ID,), (0,))

    admin_setup.demote_admin("conninfo", "admin@example.com")

    assert "No active operator accounts remain" in capsys.readouterr().out


@pytest.mark.parametrize(("exists", "message"), [((1,), "is not an operator"), (None, "No account")])
def test_demote_refuses_an_account_that_is_not_an_operator(db: Any, exists: Any, message: str) -> None:
    fake = db(None, exists)

    with pytest.raises(admin_setup.AdminSetupError, match=message):
        admin_setup.demote_admin("conninfo", "user@example.com")

    assert fake.log[-1] == "rollback"


# --------------------------------------------------------------------------- #
# SessionRevoker: the marker the API's token check reads
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw", ["abc", "0", "-5", "1.5"])
def test_an_invalid_session_lifetime_is_refused_not_guessed(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """It used to become 30 minutes without a word, so the marker could expire before the API's sessions (gm-catalog-api-fps4)."""
    monkeypatch.setenv("JWT_EXPIRE_MINUTES", raw)
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock())

    with pytest.raises(admin_setup.AdminSetupError, match="JWT_EXPIRE_MINUTES"):
        admin_setup.SessionRevoker.from_env()


def test_an_unset_session_lifetime_is_the_apis_default_said_out_loud(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from api.admin_auth import longest_token_lifetime_seconds
    from api.config import DEFAULT_JWT_EXPIRE_MINUTES, ApiConfig

    monkeypatch.delenv("JWT_EXPIRE_MINUTES", raising=False)
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock())

    revoker = admin_setup.SessionRevoker.from_env()

    assert ApiConfig.jwt_expire_minutes == DEFAULT_JWT_EXPIRE_MINUTES, "the API's own default, not a second copy of it"
    assert revoker.ttl_seconds == longest_token_lifetime_seconds(DEFAULT_JWT_EXPIRE_MINUTES)
    out = capsys.readouterr().out
    assert "JWT_EXPIRE_MINUTES is not set" in out
    assert f"{DEFAULT_JWT_EXPIRE_MINUTES} minutes" in out


def test_main_refuses_an_invalid_session_lifetime_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], db: Any
) -> None:
    fake = db((USER_ID, False, True))
    monkeypatch.setenv("JWT_EXPIRE_MINUTES", "sixty")
    monkeypatch.setenv("ADMIN_PASSWORD", "longenoughpw")
    monkeypatch.setattr(admin_setup, "get_secret", lambda name: "longenoughpw" if name == "ADMIN_PASSWORD" else None)
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock())
    monkeypatch.setattr("sys.argv", ["catalog-admin-setup", "--reset-password", "user@example.com"])

    with pytest.raises(SystemExit) as exited:
        admin_setup.main()

    assert exited.value.code == 1
    assert "JWT_EXPIRE_MINUTES='sixty'" in capsys.readouterr().out
    fake.connect.assert_not_called()


def test_session_revoker_stamps_the_marker_the_api_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    import fakeredis

    from api.auth import token_revocation_reason

    monkeypatch.setenv("JWT_EXPIRE_MINUTES", "45")
    server = fakeredis.FakeServer(server_type="valkey")
    client = fakeredis.FakeValkey(server=server, decode_responses=True)
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock(return_value=client))
    revoker = admin_setup.SessionRevoker.from_env()
    client.hset(f"login_known:{USER_ID}", "some-address", "1")
    before = time.time()

    revoker.stamp(USER_ID)

    key = f"password_changed:{USER_ID}"
    assert float(client.get(key)) >= before
    assert client.ttl(key) >= 45 * 60
    # The addresses that signed in with the old password are forgotten, as the API's password write does.
    assert not client.exists(f"login_known:{USER_ID}")

    async def reasons() -> tuple[str | None, str | None]:
        api_side = fakeredis.FakeAsyncValkey(server=server, decode_responses=True)
        old = await token_revocation_reason({"sub": USER_ID, "iat": before - 1}, api_side)
        new = await token_revocation_reason({"sub": USER_ID, "iat": time.time() + 1}, api_side)
        return old, new

    old, new = asyncio.run(reasons())
    assert (old, new) == ("password_changed", None)


# --------------------------------------------------------------------------- #
# list_admins
# --------------------------------------------------------------------------- #
def test_list_admins_no_rows(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    monkeypatch.setattr(admin_setup.psycopg, "connect", _mock_connect(cursor))

    admin_setup.list_admins("conninfo")

    assert "No admin accounts found." in capsys.readouterr().out


def test_list_admins_renders_rows(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cursor = MagicMock()
    cursor.fetchall.return_value = [
        ("a@example.com", True, "2026-01-01"),
        ("b@example.com", False, "2026-02-02"),
    ]
    monkeypatch.setattr(admin_setup.psycopg, "connect", _mock_connect(cursor))

    admin_setup.list_admins("conninfo")

    out = capsys.readouterr().out
    assert "a@example.com" in out
    assert "Yes" in out  # active account
    assert "No" in out  # inactive account
    assert "b@example.com" in out


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def _run_main(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    monkeypatch.setattr(admin_setup.sys, "argv", ["catalog-admin-setup", *argv])
    monkeypatch.setattr(admin_setup, "_build_conninfo", lambda: "fake-conninfo")


def test_main_no_args_prints_help_and_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, [])
    with pytest.raises(SystemExit) as exc:
        admin_setup.main()
    assert exc.value.code == 1


def test_main_rejects_password_as_cli_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    """--password must not exist as a CLI flag at all —
    argparse must reject it rather than silently accepting a leaky argument."""
    _run_main(monkeypatch, ["--email", "a@example.com", "--password", "longenoughpw"])
    with pytest.raises(SystemExit) as exc:
        admin_setup.main()
    assert exc.value.code == 2  # argparse's "unrecognized arguments" exit code


def test_main_short_password_from_env_exits(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _run_main(monkeypatch, ["--email", "a@example.com"])
    monkeypatch.setattr(admin_setup, "get_secret", lambda name: "short" if name == "ADMIN_PASSWORD" else None)
    with pytest.raises(SystemExit) as exc:
        admin_setup.main()
    assert exc.value.code == 1
    assert "at least 12 characters" in capsys.readouterr().out


def test_main_list_calls_list_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, ["--list"])
    with patch.object(admin_setup, "list_admins") as list_admins:
        admin_setup.main()
    list_admins.assert_called_once_with("fake-conninfo")


def test_main_add_calls_add_admin_using_env_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADMIN_PASSWORD (the get_secret convention) is honored without ever
    prompting — the scripted/non-interactive path."""
    _run_main(monkeypatch, ["--email", "a@example.com"])
    monkeypatch.setattr(admin_setup, "get_secret", lambda name: "longenoughpw" if name == "ADMIN_PASSWORD" else None)
    with (
        patch.object(admin_setup, "add_admin") as add_admin,
        patch.object(admin_setup.getpass, "getpass") as mock_getpass,
    ):
        admin_setup.main()
    add_admin.assert_called_once_with("fake-conninfo", "a@example.com", "longenoughpw", ANY)
    mock_getpass.assert_not_called()


def test_main_add_prompts_interactively_when_no_env_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ADMIN_PASSWORD set → falls back to an interactive, non-echoed prompt —
    never a CLI argument, never in shell history."""
    _run_main(monkeypatch, ["--email", "a@example.com"])
    monkeypatch.setattr(admin_setup, "get_secret", lambda _name: None)
    with (
        patch.object(admin_setup, "add_admin") as add_admin,
        patch.object(admin_setup.getpass, "getpass", return_value="longenoughpw") as mock_getpass,
    ):
        admin_setup.main()
    mock_getpass.assert_called_once()
    add_admin.assert_called_once_with("fake-conninfo", "a@example.com", "longenoughpw", ANY)


def test_main_reset_password_resets_and_never_calls_add_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, ["--reset-password", "u@example.com"])
    monkeypatch.setattr(admin_setup, "get_secret", lambda name: "longenoughpw" if name == "ADMIN_PASSWORD" else None)
    with patch.object(admin_setup, "add_admin") as add_admin, patch.object(admin_setup, "reset_password") as reset:
        admin_setup.main()
    add_admin.assert_not_called()
    assert reset.call_args.args[:3] == ("fake-conninfo", "u@example.com", "longenoughpw")
    assert isinstance(reset.call_args.args[3], admin_setup.SessionRevoker)


def test_main_demote_asks_for_no_password(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, ["--demote", "a@example.com"])
    with patch.object(admin_setup, "demote_admin") as demote, patch.object(admin_setup.getpass, "getpass") as mock_getpass:
        admin_setup.main()
    assert [c.args for c in demote.call_args_list] == [("fake-conninfo", "a@example.com")]
    assert not mock_getpass.called, "demoting writes no password, so none is asked for"


def test_main_refuses_two_actions_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, ["--email", "a@example.com", "--reset-password", "a@example.com"])
    with pytest.raises(SystemExit) as exc:
        admin_setup.main()
    assert exc.value.code == 2


def test_main_reports_a_refused_operation_and_exits_1(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _run_main(monkeypatch, ["--demote", "a@example.com"])
    with (
        patch.object(admin_setup, "demote_admin", side_effect=admin_setup.AdminSetupError("'a@example.com' is not an operator")),
        pytest.raises(SystemExit) as exc,
    ):
        admin_setup.main()
    assert exc.value.code == 1
    assert "❌ 'a@example.com' is not an operator." in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# --unlock: clear an account's failed-sign-in locks
# --------------------------------------------------------------------------- #
def _locked_account(client: Any, email: str, addresses: list[str], known: str) -> None:
    """Write the keys a locked account has, exactly as ``api.login_throttle`` names them."""
    from api import login_throttle

    for address in addresses:
        pair_fail, pair_lock, acct_fail, acct_lock = login_throttle._keys(email, address)
        client.set(pair_fail, "5", ex=3600)
        client.set(pair_lock, str(time.time() + 900), ex=900)
    client.set(acct_fail, "14", ex=3600)
    client.set(acct_lock, str(time.time() + 900), ex=900)
    client.hset(login_throttle.known_key(known), login_throttle._known_field(known, "198.51.100.7"), "1")


def test_unlock_clears_every_lock_and_counter_of_the_account_only(capsys: pytest.CaptureFixture[str]) -> None:
    import fakeredis

    from api import login_throttle

    client = fakeredis.FakeValkey(server=fakeredis.FakeServer(server_type="valkey"), decode_responses=True)
    _locked_account(client, "victim@example.com", ["203.0.113.1", "203.0.113.2"], known="victim-user-id")
    _locked_account(client, "bystander@example.com", ["203.0.113.1"], known="bystander-user-id")
    legacy = f"login_lock:{login_throttle._account_digest('victim@example.com')}"  # the account-only key of v0.20.0
    client.set(legacy, str(time.time() + 900), ex=900)
    bystander = sorted(k for k in client.keys("*") if login_throttle._account_digest("bystander@example.com") in k)

    removed = admin_setup.unlock_sign_in(client, " Victim@Example.com ")

    victim = login_throttle._account_digest("victim@example.com")
    assert removed == 7  # two addresses x (counter, lock), the account counter and lock, the legacy lock
    assert not [k for k in client.keys("*") if victim in k]
    assert client.exists(login_throttle.known_key("victim-user-id"))  # known addresses stay known
    assert sorted(k for k in client.keys("*") if login_throttle._account_digest("bystander@example.com") in k) == bystander
    assert "✅ Sign-in for 'victim@example.com' unlocked; 7 lock and counter keys removed." in capsys.readouterr().out


def test_unlock_says_so_when_there_was_nothing_to_clear(capsys: pytest.CaptureFixture[str]) -> None:
    import fakeredis

    client = fakeredis.FakeValkey(server=fakeredis.FakeServer(server_type="valkey"), decode_responses=True)
    assert admin_setup.unlock_sign_in(client, "nobody@example.com") == 0
    assert "had no sign-in lock or failure count" in capsys.readouterr().out


def test_unlock_reports_valkey_being_unreachable() -> None:
    client = MagicMock()
    client.scan_iter = MagicMock(side_effect=ValkeyConnectionError("down"))
    with pytest.raises(admin_setup.AdminSetupError, match="Could not reach Valkey to clear the sign-in lock"):
        admin_setup.unlock_sign_in(client, "victim@example.com")


def test_main_unlock_uses_the_apis_valkey_and_needs_no_password_or_database(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch, ["--unlock", "victim@example.com"])
    client = MagicMock()
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock(return_value=client))
    build = MagicMock(side_effect=AssertionError("--unlock must not need PostgreSQL"))
    monkeypatch.setattr(admin_setup, "_build_conninfo", build)
    with patch.object(admin_setup, "unlock_sign_in") as unlock, patch.object(admin_setup.getpass, "getpass") as mock_getpass:
        admin_setup.main()
    assert [c.args for c in unlock.call_args_list] == [(client, "victim@example.com")]
    assert not mock_getpass.called


def test_main_unlock_reports_a_failure_and_exits_1(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _run_main(monkeypatch, ["--unlock", "victim@example.com"])
    monkeypatch.setattr(admin_setup.valkey.Valkey, "from_url", MagicMock(return_value=MagicMock()))
    with (
        patch.object(admin_setup, "unlock_sign_in", side_effect=admin_setup.AdminSetupError("Could not reach Valkey")),
        pytest.raises(SystemExit) as exc,
    ):
        admin_setup.main()
    assert exc.value.code == 1
    assert "❌ Could not reach Valkey." in capsys.readouterr().out


@pytest.mark.parametrize("command", ["reset", "promote"])
def test_a_cli_password_write_clears_the_accounts_sign_in_locks_after_the_commit(db: Any, command: str) -> None:
    """The write forgets every known address; clearing the locks keeps a stranger from holding the owner out."""
    fake = db((USER_ID, False, True))
    revoker = _Revoker(fake)
    if command == "reset":
        admin_setup.reset_password("conninfo", "Owner@Example.com", "cobalt-heron-lantern-42", revoker)  # type: ignore[arg-type]
    else:
        admin_setup.add_admin("conninfo", "Owner@Example.com", "cobalt-heron-lantern-42", revoker)  # type: ignore[arg-type]
    assert fake.log.index("commit") < fake.log.index("unlock owner@example.com")


def test_the_revoker_clears_locks_and_reports_a_failure_without_raising(capsys: pytest.CaptureFixture[str]) -> None:
    import fakeredis

    from api import login_throttle

    client = fakeredis.FakeValkey(server=fakeredis.FakeServer(server_type="valkey"), decode_responses=True)
    _locked_account(client, "owner@example.com", ["203.0.113.1"], known="owner-id")
    admin_setup.SessionRevoker(client=client, ttl_seconds=60).clear_sign_in_locks("owner@example.com")
    assert not [k for k in client.keys("*") if login_throttle._account_digest("owner@example.com") in k]

    broken = MagicMock()
    broken.scan_iter = MagicMock(side_effect=ValkeyConnectionError("down"))
    admin_setup.SessionRevoker(client=broken, ttl_seconds=60).clear_sign_in_locks("owner@example.com")
    assert "run --unlock owner@example.com if sign-in is refused" in capsys.readouterr().out
