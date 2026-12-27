"""Startup checks for the keys that protect stored credentials (gm-catalog-api-2dks).

Discogs access tokens, access secrets and the app's consumer key and secret are stored encrypted with a key
derived from ``ENCRYPTION_MASTER_KEY``. Without the key nothing new is stored (the routes answer 503 and
``catalog-setup`` refuses), but the service still starts, so a quick-start install keeps working.
Values an earlier release stored in clear keep working, and are encrypted by :func:`encrypt_clear_credentials`
at the first start with a key. The pass is idempotent and touches only values that are not already encrypted
(:func:`api.auth.is_encrypted_token`).
"""

from __future__ import annotations

from typing import Any

import structlog
from common.query_debug import execute_sql
from psycopg.rows import dict_row

from api.auth import encrypt_oauth_token, get_oauth_encryption_key, is_encrypted_token
from api.config import ApiConfig, is_published_dev_jwt_secret


logger = structlog.get_logger(__name__)

_APP_CONFIG_KEYS = ("discogs_consumer_key", "discogs_consumer_secret")


async def encrypt_clear_credentials(pool: Any, oauth_key: str) -> int:
    """Encrypt every Discogs credential stored in clear; returns how many values were rewritten.

    Each update names the clear value it read, so a concurrent writer's newer value is never overwritten.
    """
    rewritten = 0
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(cur, "SELECT id, access_token, access_secret FROM oauth_tokens")
        for row in await cur.fetchall():
            token, secret = row["access_token"], row["access_secret"]
            if not (token and not is_encrypted_token(token)) and not (secret and not is_encrypted_token(secret)):
                continue
            await execute_sql(
                cur,
                "UPDATE oauth_tokens SET access_token = %s, access_secret = %s WHERE id = %s AND access_token = %s AND access_secret = %s",
                (
                    token if is_encrypted_token(token) or not token else encrypt_oauth_token(token, oauth_key),
                    secret if is_encrypted_token(secret) or not secret else encrypt_oauth_token(secret, oauth_key),
                    row["id"],
                    token,
                    secret,
                ),
            )
            rewritten += 1
        await execute_sql(cur, "SELECT key, value FROM app_config WHERE key = ANY(%s)", (list(_APP_CONFIG_KEYS),))
        for row in await cur.fetchall():
            value = row["value"]
            if not value or is_encrypted_token(value):
                continue
            await execute_sql(
                cur,
                "UPDATE app_config SET value = %s, updated_at = NOW() WHERE key = %s AND value = %s",
                (encrypt_oauth_token(value, oauth_key), row["key"], value),
            )
            rewritten += 1
    return rewritten


async def check_credential_encryption(config: ApiConfig, pool: Any) -> None:
    """Warn about a missing key or a published dev secret, and encrypt stored clear credentials when a key is set."""
    if is_published_dev_jwt_secret(config.jwt_secret_key):
        logger.warning(
            "⚠️ JWT_SECRET_KEY is the published development value: anyone can forge a login token. Set a random one before real use",
            alert="jwt_secret_published_dev_value",
        )
    oauth_key = get_oauth_encryption_key(config.encryption_master_key)
    if oauth_key is None:
        logger.warning(
            "⚠️ ENCRYPTION_MASTER_KEY is not set: linking Discogs and catalog-setup are refused, and two-factor setup is unavailable. "
            "Credentials already stored in clear keep working and are encrypted at the first start with the key set",
            alert="encryption_master_key_missing",
        )
        return
    rewritten = await encrypt_clear_credentials(pool, oauth_key)
    if rewritten:
        logger.info("🔐 Encrypted stored Discogs credentials that were in clear", rewritten=rewritten)
