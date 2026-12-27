"""CLI tool for configuring Discogs app credentials in the database.

Run via docker exec on the API container:
    docker exec -it <container> catalog-setup --set   # prompts (hidden) for key and secret
    docker exec <container> catalog-setup --show      # prints the stored values, masked

For non-interactive use, --set reads DISCOGS_CONSUMER_KEY and
DISCOGS_CONSUMER_SECRET (or DISCOGS_CONSUMER_KEY_FILE /
DISCOGS_CONSUMER_SECRET_FILE) from the environment and prompts only for the
values that are not set. The values are intentionally NOT accepted as
command-line arguments: arguments are world-readable via /proc/*/cmdline for
the life of the process and land verbatim in shell history (including the
operator's local history when run through ``ssh host 'docker exec ...'``).
"""

import argparse
import getpass
import os
import sys
from typing import NoReturn

import psycopg
from common.config import get_secret, parse_postgres_host_port
from psycopg.rows import dict_row

from api.auth import decrypt_oauth_token, encrypt_oauth_token, get_oauth_encryption_key


def _build_conninfo() -> str:
    """Build a psycopg conninfo string from environment variables."""
    address = os.environ.get("POSTGRES_HOST", "")
    username = get_secret("POSTGRES_USERNAME") or ""
    password = get_secret("POSTGRES_PASSWORD") or ""
    database = os.environ.get("POSTGRES_DATABASE", "")

    missing = []
    if not address:
        missing.append("POSTGRES_HOST")
    if not username:
        missing.append("POSTGRES_USERNAME")
    if not password:
        missing.append("POSTGRES_PASSWORD")
    if not database:
        missing.append("POSTGRES_DATABASE")

    if missing:
        print(f"❌ Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    # POSTGRES_HOST may include an optional :port suffix (e.g. a pooler)
    default_port = int(os.getenv("POSTGRES_PORT", "5432") or "5432")
    host, port = parse_postgres_host_port(address, default_port)

    return f"host={host} port={port} user={username} password={password} dbname={database}"


def _mask(value: str) -> str:
    """Mask a credential value for display, preserving first/last two chars."""
    if not value:
        return "(not set)"
    if len(value) <= 4:
        return "****"
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def show_config(conninfo: str) -> None:
    """Print current Discogs credentials (masked)."""
    encryption_key = get_oauth_encryption_key(get_secret("ENCRYPTION_MASTER_KEY"))
    with psycopg.connect(conninfo) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT key, value FROM app_config WHERE key IN ('discogs_consumer_key', 'discogs_consumer_secret')")
        rows = {row["key"]: row["value"] for row in cur.fetchall()}

    key_val = decrypt_oauth_token(rows.get("discogs_consumer_key", ""), encryption_key)
    secret_val = decrypt_oauth_token(rows.get("discogs_consumer_secret", ""), encryption_key)
    print(f"discogs_consumer_key:    {_mask(key_val)}")
    print(f"discogs_consumer_secret: {_mask(secret_val)}")


def _require_encryption_key() -> str:
    """The key the credentials are encrypted with. Without it nothing is stored: the operator sets it and runs this again."""
    try:
        key = get_oauth_encryption_key(get_secret("ENCRYPTION_MASTER_KEY"))
    except ValueError as exc:
        raise CredentialError(str(exc)) from exc
    if not key:
        raise CredentialError("ENCRYPTION_MASTER_KEY (or ENCRYPTION_MASTER_KEY_FILE) is not set; Discogs credentials are only stored encrypted")
    return key


def set_config(conninfo: str, consumer_key: str, consumer_secret: str) -> None:
    """Upsert Discogs credentials into the app_config table."""
    encryption_key = _require_encryption_key()
    consumer_key = encrypt_oauth_token(consumer_key, encryption_key)
    consumer_secret = encrypt_oauth_token(consumer_secret, encryption_key)

    upsert_sql = """
        INSERT INTO app_config (key, value, updated_at)
        VALUES (%s, %s, NOW())
        ON CONFLICT (key) DO UPDATE SET
            value = EXCLUDED.value,
            updated_at = NOW()
    """
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute(upsert_sql, ("discogs_consumer_key", consumer_key))
        cur.execute(upsert_sql, ("discogs_consumer_secret", consumer_secret))

    print("✅ Discogs credentials updated successfully.")


_CREDENTIALS = (
    ("DISCOGS_CONSUMER_KEY", "Discogs consumer key: "),
    ("DISCOGS_CONSUMER_SECRET", "Discogs consumer secret: "),
)

# Prefix of the former --consumer-key/--consumer-secret options. Any token that
# starts with it is refused before argparse sees it: argparse's own errors
# (e.g. "ambiguous option: --consumer=VALUE") would echo the secret to stderr.
_REMOVED_ARG_PREFIX = "--consumer"


class _NoEchoArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose errors never repeat command-line values.

    argparse quotes the offending token in several messages (unrecognized
    arguments, ambiguous or explicit option values), which here could be a
    secret passed by mistake. Replace every such message with a fixed one.
    """

    def error(self, message: str) -> NoReturn:  # noqa: ARG002 - message may contain argv values
        self.fail("invalid arguments (values not shown); see --help")

    def fail(self, message: str) -> NoReturn:
        """Print usage and a caller-supplied message that contains no argv values, then exit 2."""
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


class CredentialError(Exception):
    """A credential could not be resolved; the message never contains the value."""


def _resolve_credential(env_var: str, prompt: str) -> str:
    """Resolve one credential WITHOUT ever accepting it as a CLI argument.

    Uses ``get_secret(env_var)`` (``<VAR>_FILE`` or ``<VAR>``) for scripted use,
    else a getpass prompt (never echoed, never in argv or shell history).
    Surrounding whitespace is stripped; an empty value is rejected.
    """
    try:
        value = get_secret(env_var)
    except ValueError as exc:
        raise CredentialError(f"cannot read {env_var}_FILE") from exc
    source = env_var
    if value is None:
        source = "input"
        try:
            value = getpass.getpass(prompt)
        except EOFError as exc:
            raise CredentialError(f"no input for {env_var} (run with -it, or set {env_var} / {env_var}_FILE)") from exc
    value = value.strip()
    if not value:
        raise CredentialError(f"{env_var} is empty ({source})")
    return value


def _resolve_credentials() -> tuple[str, str]:
    """Resolve the consumer key and secret, in that order."""
    key, secret = (_resolve_credential(env_var, prompt) for env_var, prompt in _CREDENTIALS)
    return key, secret


def main() -> None:
    """Entry point for the catalog-setup CLI tool."""
    parser = _NoEchoArgumentParser(
        prog="catalog-setup",
        allow_abbrev=False,
        description="Configure Discogs app credentials in the database.",
        epilog=(
            "--set reads DISCOGS_CONSUMER_KEY / DISCOGS_CONSUMER_SECRET (or their _FILE variants) from the "
            "environment and prompts, without echo, for any that are unset. "
            "Reads DB connection from environment variables: POSTGRES_HOST, POSTGRES_USERNAME, POSTGRES_PASSWORD, POSTGRES_DATABASE"
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--set",
        action="store_true",
        help="Store the consumer key and secret (from the environment or hidden prompts)",
    )
    mode.add_argument(
        "--show",
        action="store_true",
        help="Print current credential values (masked)",
    )
    argv = sys.argv[1:]
    if any(arg.startswith(_REMOVED_ARG_PREFIX) for arg in argv):
        # Never echo the value: it is already exposed in argv, do not copy it to logs too.
        parser.fail(
            "--consumer-key/--consumer-secret are no longer accepted: command-line arguments expose the secret "
            "(/proc/*/cmdline, shell history). Use --set, which reads DISCOGS_CONSUMER_KEY(_FILE) / "
            "DISCOGS_CONSUMER_SECRET(_FILE) or prompts without echo. Nothing was written."
        )

    args = parser.parse_args(argv)

    if not args.set and not args.show:
        parser.fail("one of --set or --show is required")

    conninfo = _build_conninfo()

    if args.show:
        show_config(conninfo)
        return

    try:
        _require_encryption_key()
        consumer_key, consumer_secret = _resolve_credentials()
    except CredentialError as exc:
        print(f"❌ {exc}. Nothing was written.", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n❌ Cancelled. Nothing was written.", file=sys.stderr)
        sys.exit(130)

    set_config(conninfo, consumer_key, consumer_secret)


if __name__ == "__main__":
    main()
