"""Operator CLI for accounts: create or promote an operator, reset a password, demote, unlock sign-in, list.

Usage:
    catalog-admin-setup --email admin@example.com            # create an operator, or promote an account
    catalog-admin-setup --reset-password user@example.com    # new password; roles stay as they are
    catalog-admin-setup --demote admin@example.com           # remove operator rights; the account stays
    catalog-admin-setup --unlock user@example.com            # clear the account's failed-sign-in locks
    catalog-admin-setup --scrub-erased-audit                 # one-off: drop addresses left in the audit log of accounts erased earlier
    catalog-admin-setup --list

``--email`` and ``--reset-password`` prompt for the password. It may also come from the
ADMIN_PASSWORD (or ADMIN_PASSWORD_FILE) environment variable for non-interactive/scripted use.
A bare --password CLI argument is intentionally NOT offered: command-line arguments are
world-readable via /proc/*/cmdline for the life of the process and land verbatim in shell
history.

Every password this tool writes to an existing account ends every session of that account, as a
change or reset through the API does: ``password_changed_at`` is set, every app token is revoked,
and the ``password_changed`` marker is stamped in Valkey (so the CLI needs the API's VALKEY_*
settings). If Valkey cannot take the marker, nothing is changed. Granting operator rights is only
ever ``--email``: ``--reset-password`` never touches ``is_admin`` (gm-catalog-api-l620).

``--unlock`` clears every failed-sign-in lock and counter of an account (``api.login_throttle``) in the
API's Valkey, account-wide and per address. It needs only the VALKEY_* settings and works for any email.

The sessions end through ``password_changed_at``: the API compares it with every token on every request,
so they end however long the marker lives. The marker's lifetime follows JWT_EXPIRE_MINUTES; an invalid
value is refused, and an unset one is reported with the default it stands for (gm-catalog-api-fps4).
"""

from __future__ import annotations

import argparse
import getpass
import sys
from dataclasses import dataclass
from os import getenv
from typing import Any

import psycopg
import valkey
from common.config import get_secret, get_valkey_url, parse_postgres_host_port
from valkey.exceptions import ValkeyError

from api import login_throttle
from api.admin_auth import ADMIN_TOKEN_EXPIRE_MINUTES, longest_token_lifetime_seconds
from api.auth import (
    REVOKE_APP_TOKENS_SQL,
    SET_PASSWORD_SQL,
    _hash_password,
    credential_timestamp,
    password_changed_key,
    password_changed_marker_value,
)
from api.config import DEFAULT_JWT_EXPIRE_MINUTES
from api.password_policy import check_new_password


class AdminSetupError(Exception):
    """A refused operation; the message is printed for the operator and nothing was changed."""


def _build_conninfo() -> str:
    """Build PostgreSQL connection string from environment variables."""
    # POSTGRES_HOST may include an optional :port suffix (e.g. a pooler)
    default_port = int(getenv("POSTGRES_PORT", "5432") or "5432")
    host, port = parse_postgres_host_port(getenv("POSTGRES_HOST", "localhost"), default_port)
    user = get_secret("POSTGRES_USERNAME") or "postgres"
    password = get_secret("POSTGRES_PASSWORD") or "postgres"
    database = getenv("POSTGRES_DATABASE", "groovemap")
    return f"host={host} port={port} user={user} password={password} dbname={database}"


def _jwt_expire_minutes() -> int:
    """The user-token lifetime the session marker must outlive: JWT_EXPIRE_MINUTES, never a silent guess.

    A value that is not a positive whole number is refused before anything changes, rather than replaced by
    a number this tool made up. Unset, it is the API's own default, said out loud: an API run with a longer
    setting would outlive the marker. Sessions end through ``password_changed_at`` either way, but the
    operator sees which lifetime the marker got.
    """
    raw = getenv("JWT_EXPIRE_MINUTES")
    if raw is None or not raw.strip():
        print(
            f"⚠️ JWT_EXPIRE_MINUTES is not set: the session-revocation marker lasts as long as the API's default "
            f"({DEFAULT_JWT_EXPIRE_MINUTES} minutes for users, {ADMIN_TOKEN_EXPIRE_MINUTES} for operators). Sessions end through "
            "password_changed_at either way; set it to the API's value to match the marker too."
        )
        return DEFAULT_JWT_EXPIRE_MINUTES
    try:
        minutes = int(raw)
    except ValueError:
        minutes = 0
    if minutes < 1:
        raise AdminSetupError(f"JWT_EXPIRE_MINUTES={raw.strip()!r} is not a number of minutes; set it to the API's value. Nothing was changed")
    return minutes


@dataclass
class SessionRevoker:
    """Stamps ``password_changed:{user}`` the way the API's password change does.

    Every JWT issued at or before the stamp is refused (``api.auth.token_revocation_reason``) before the
    request reaches PostgreSQL, where ``password_changed_at`` refuses it anyway. The TTL outlives the longest
    token the API issues when JWT_EXPIRE_MINUTES is the API's value (see ``_jwt_expire_minutes``).
    """

    client: Any
    ttl_seconds: int

    @classmethod
    def from_env(cls) -> SessionRevoker:
        """The Valkey the API uses (VALKEY_HOST, VALKEY_PORT, VALKEY_PASSWORD[_FILE], VALKEY_DB, VALKEY_TLS)."""
        return cls(client=_valkey_from_env(), ttl_seconds=longest_token_lifetime_seconds(_jwt_expire_minutes()))

    def clear_sign_in_locks(self, email: str) -> None:
        """After a password write: clear the account's failed-sign-in locks, as ``--unlock`` does.

        The write forgot every address the account signed in from, so a stranger holding the account-wide
        lock would otherwise keep the owner out of the password the operator just set. Best effort: the
        password is committed; a failure says how to finish by hand.
        """
        try:
            _clear_sign_in_locks(self.client, email)
        except (ValkeyError, OSError) as exc:
            print(f"⚠️ Could not clear the sign-in locks ({type(exc).__name__}); run --unlock {email} if sign-in is refused.")

    def stamp(self, user_id: str) -> None:
        """Stamp the marker, and forget the addresses the account signed in from, as the API's password write does."""
        self.client.setex(password_changed_key(user_id), self.ttl_seconds, password_changed_marker_value(credential_timestamp()))
        self.client.delete(login_throttle.known_key(user_id))


def _stamp_or_refuse(revoker: SessionRevoker, user_id: str) -> None:
    """Stamp before the commit: a rejected stamp raises, so the transaction rolls back and nothing changes."""
    try:
        revoker.stamp(user_id)
    except (ValkeyError, OSError) as exc:
        raise AdminSetupError(
            f"Could not reach Valkey to sign the account out everywhere ({type(exc).__name__}); nothing was changed. "
            "Run this where the API's VALKEY_* settings apply."
        ) from exc


def _restamp(revoker: SessionRevoker, user_id: str) -> None:
    """After the commit, stamp again so a sign-in that read the old hash during the commit is refused too.

    Mirrors the API's post-commit re-stamp (``_commit_password_change``). The first stamp already ended
    every earlier session, so a failure here is reported, not fatal.
    """
    try:
        revoker.stamp(user_id)
    except (ValkeyError, OSError) as exc:
        print(f"⚠️ Post-commit session re-stamp failed ({type(exc).__name__}); earlier sessions are already signed out.")


def _write_password(cur: Any, revoker: SessionRevoker, user_id: str, hashed: str) -> None:
    """The API's password write, inside the caller's transaction: hash, app tokens, session marker."""
    cur.execute(SET_PASSWORD_SQL, (hashed, user_id))
    cur.execute(REVOKE_APP_TOKENS_SQL, (user_id,))
    _stamp_or_refuse(revoker, user_id)


def add_admin(conninfo: str, email: str, password: str, revoker: SessionRevoker) -> None:
    """Create an operator account, or promote an existing account to operator and set its password.

    This is the one command that grants operator rights. For an existing account the password write
    signs out every session and revokes every app token, as any password change does.
    """
    email = email.strip().lower()
    check_new_password(password, email)
    hashed = _hash_password(password)

    user_id: str | None = None
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, is_admin, is_active FROM users WHERE email = %s FOR UPDATE", (email,))
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "INSERT INTO users (email, hashed_password, is_admin, is_active) VALUES (%s, %s, TRUE, TRUE)",
                (email, hashed),
            )
            message = f"✅ Operator account '{email}' created."
        else:
            user_id, was_admin, is_active = str(row[0]), bool(row[1]), bool(row[2])
            cur.execute("UPDATE users SET is_admin = TRUE, updated_at = NOW() WHERE id = %s::uuid", (user_id,))
            _write_password(cur, revoker, user_id, hashed)
            action = "password set" if was_admin else "promoted to operator and its password set"
            message = f"✅ Account '{email}' {action}; every session and app token of the account was revoked."
            if not is_active:
                message += " The account is deactivated, so it cannot sign in."
    if user_id is not None:
        _restamp(revoker, user_id)
        revoker.clear_sign_in_locks(email)
    print(message)


def reset_password(conninfo: str, email: str, password: str, revoker: SessionRevoker) -> None:
    """Set a new password for any existing account, leaving its roles exactly as they are.

    The reset path when password-reset email is not configured. Signs out every session and revokes every
    app token of the account. Never creates an account and never changes ``is_admin``.
    """
    email = email.strip().lower()
    check_new_password(password, email)
    hashed = _hash_password(password)

    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, is_admin, is_active FROM users WHERE email = %s FOR UPDATE", (email,))
        row = cur.fetchone()
        if row is None:
            raise AdminSetupError(f"No account '{email}'")
        user_id, is_admin, is_active = str(row[0]), bool(row[1]), bool(row[2])
        _write_password(cur, revoker, user_id, hashed)
    _restamp(revoker, user_id)
    revoker.clear_sign_in_locks(email)
    role = "operator" if is_admin else "user"
    message = f"✅ Password for '{email}' reset (role unchanged: {role}); every session and app token of the account was revoked."
    if not is_active:
        message += " The account is deactivated, so it cannot sign in."
    print(message)


def demote_admin(conninfo: str, email: str) -> None:
    """Remove operator rights from an account. The account, its password and its sessions stay.

    Admin tokens stop working at once: every admin request re-reads ``is_admin`` (``require_admin``).
    """
    email = email.strip().lower()
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET is_admin = FALSE, updated_at = NOW() WHERE email = %s AND is_admin RETURNING id", (email,))
        if cur.fetchone() is None:
            cur.execute("SELECT 1 FROM users WHERE email = %s", (email,))
            raise AdminSetupError(f"'{email}' is not an operator" if cur.fetchone() else f"No account '{email}'")
        cur.execute("SELECT count(*) FROM users WHERE is_admin AND is_active")
        remaining = cur.fetchone()
    print(f"✅ '{email}' is no longer an operator.")
    if remaining is not None and int(remaining[0]) == 0:
        print("⚠️ No active operator accounts remain; create one with --email.")


def _valkey_from_env() -> Any:
    """The Valkey the API uses (VALKEY_HOST, VALKEY_PORT, VALKEY_PASSWORD[_FILE], VALKEY_DB, VALKEY_TLS)."""
    return valkey.Valkey.from_url(get_valkey_url(), decode_responses=True, socket_connect_timeout=5, socket_timeout=5)


def _clear_sign_in_locks(client: Any, email: str) -> int:
    """Delete every failed-sign-in lock and counter key of ``email``; returns how many there were."""
    exact, patterns = login_throttle.unlock_targets(email)
    keys = list(exact)
    for pattern in patterns:
        keys.extend(client.scan_iter(match=pattern, count=500))
    return int(client.delete(*keys))


def unlock_sign_in(client: Any, email: str) -> int:
    """Clear every failed-sign-in lock and counter of ``email``: account-wide and for each address.

    The addresses the account signed in from stay known (they are not a lock). Returns how many keys were
    removed. Nothing is read from PostgreSQL, so an unknown email is cleared the same way (it has nothing).
    """
    try:
        removed = _clear_sign_in_locks(client, email)
    except (ValkeyError, OSError) as exc:
        raise AdminSetupError(
            f"Could not reach Valkey to clear the sign-in lock ({type(exc).__name__}); nothing was changed. "
            "Run this where the API's VALKEY_* settings apply."
        ) from exc
    if removed:
        print(f"✅ Sign-in for '{email.strip().lower()}' unlocked; {removed} lock and counter keys removed.")
    else:
        print(f"✅ '{email.strip().lower()}' had no sign-in lock or failure count.")
    return removed


# Audit rows written before the audit log stopped holding addresses, for accounts erased before erasure scrubbed
# them. Erasure can no longer find them by address (the users row holds a marker), but the row's `admin_id` still
# names the erased account, and only an address (an '@') is removed: ids, queue names and the like stay.
_SCRUB_ERASED_AUDIT_SQL = """
UPDATE admin_audit_log AS log
SET target = %s,
    details = COALESCE(log.details, '{}'::jsonb) || '{"target_erased": true}'::jsonb
FROM users
WHERE users.id = log.admin_id
  AND users.is_active = FALSE
  AND users.email LIKE 'erased+%%@invalid.groovemap'
  AND log.target LIKE '%%@%%'
"""


def scrub_erased_audit(conninfo: str) -> int:
    """Remove the addresses still held in the audit log rows of accounts that are already erased.

    A one-off for deployments that erased accounts before erasure scrubbed the log. Never run at startup;
    safe to run again (a scrubbed row no longer holds an '@'). Returns the rows changed.
    """
    from api.routers.activity import ERASED_AUDIT_TARGET  # noqa: PLC0415 - only this command needs the router module

    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute(_SCRUB_ERASED_AUDIT_SQL, (ERASED_AUDIT_TARGET,))
        changed = cur.rowcount
    print(f"✅ {changed} audit log row(s) of erased accounts scrubbed.")
    return changed


def list_admins(conninfo: str) -> None:
    """List all admin accounts (email + active status)."""
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute("SELECT email, is_active, created_at FROM users WHERE is_admin = TRUE ORDER BY created_at")
        rows = cur.fetchall()

    if not rows:
        print("No admin accounts found.")
        return

    print(f"{'Email':<40} {'Active':<8} {'Created'}")
    print("-" * 70)
    for email, is_active, created_at in rows:
        status = "Yes" if is_active else "No"
        print(f"{email:<40} {status:<8} {created_at}")


def _resolve_password() -> str:
    """Resolve the new password WITHOUT ever accepting it as a CLI argument.

    Command-line arguments are world-readable via /proc/*/cmdline for the life
    of the process (`ps aux`, `docker container top`) and land verbatim in
    shell history — an unconditional credential leak on every invocation.
    ADMIN_PASSWORD / ADMIN_PASSWORD_FILE (via the repo's standard `get_secret`
    Docker-secrets convention) covers scripted/non-interactive use; an
    interactive getpass prompt (never echoed, never in argv or history)
    covers everything else.
    """
    return get_secret("ADMIN_PASSWORD") or getpass.getpass("New password (min 12 chars): ")


def main() -> None:
    """Entry point for the catalog-admin-setup CLI tool."""
    parser = argparse.ArgumentParser(
        prog="catalog-admin-setup",
        description="Manage catalog-api accounts: operators, password resets, sign-in locks.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--email", metavar="EMAIL", help="Create an operator account, or promote an existing account to operator; sets its password")
    action.add_argument("--reset-password", metavar="EMAIL", help="Set a new password for an existing account; its roles stay unchanged")
    action.add_argument("--demote", metavar="EMAIL", help="Remove operator rights from an account")
    action.add_argument("--unlock", metavar="EMAIL", help="Clear the account's failed-sign-in locks (every address)")
    action.add_argument(
        "--scrub-erased-audit", action="store_true", help="One-off: remove addresses left in the audit log by accounts erased earlier"
    )
    action.add_argument("--list", action="store_true", help="List existing operator accounts")

    args = parser.parse_args()

    if not (args.list or args.email or args.reset_password or args.demote or args.unlock or args.scrub_erased_audit):
        parser.print_help()
        sys.exit(1)

    if args.unlock:
        try:
            unlock_sign_in(_valkey_from_env(), args.unlock)
        except AdminSetupError as exc:
            print(f"❌ {exc}.")
            sys.exit(1)
        return

    conninfo = _build_conninfo()

    try:
        if args.list:
            list_admins(conninfo)
            return
        if args.scrub_erased_audit:
            scrub_erased_audit(conninfo)
            return
        if args.demote:
            demote_admin(conninfo, args.demote)
            return

        email = args.email or args.reset_password
        password = _resolve_password()
        check_new_password(password, email)
        if args.email:
            add_admin(conninfo, email, password, SessionRevoker.from_env())
        else:
            reset_password(conninfo, email, password, SessionRevoker.from_env())
    except (AdminSetupError, ValueError) as exc:
        print(f"❌ {exc}.")
        sys.exit(1)


if __name__ == "__main__":
    main()
