"""Valkey cache for recommendation results.

Uses cache-aside pattern with configurable TTL per key type.
All operations are safe — Valkey failures fall through silently.
"""

import json
from typing import Any

import structlog

from api.cache_budget import store_within_budget
from api.telemetry import CACHE_RECOMMEND, cache_get, record_cache_write_failure
from api.valkey_keys import valkey_pattern, with_legacy_patterns


logger = structlog.get_logger(__name__)


class RecommendCache:
    """Valkey cache for recommendation and similarity results."""

    def __init__(self, valkey: Any, default_ttl: int = 3600, cache: str = CACHE_RECOMMEND) -> None:
        self._valkey = valkey
        self._default_ttl = default_ttl
        # Names this cache in `groovemap.api.cache`; it is a fixed label, never a key.
        self._cache = cache

    async def get(self, key: str) -> dict[str, Any] | None:
        """Get cached value. Returns None on miss or Valkey error."""
        try:
            raw = await cache_get(self._valkey, key, cache=self._cache)
            if raw is None:
                return None
            result: dict[str, Any] = json.loads(raw)
            return result
        except Exception:
            logger.debug("⚠️ Cache get failed", key=key)
            return None

    async def set(self, key: str, value: dict[str, Any], ttl: int | None = None) -> None:
        """Cache a value with TTL. Best-effort: a failure is counted and warned about, never raised."""
        try:
            await self._valkey.set(key, json.dumps(value, default=str), ex=ttl or self._default_ttl)
        except Exception as exc:
            record_cache_write_failure(self._cache, exc)

    async def set_within_budget(self, key: str, value: dict[str, Any], ttl: int | None = None, *, cost: int | None = None) -> None:
        """Like :meth:`set`, for a key an anonymous caller can mint: the write is skipped once the key budget is spent.

        ``cost`` is the deterministic size of the work behind the value (see :func:`store_within_budget`): without it
        every entry weighs 0, so whoever fills the budget first keeps heavier results out until the TTL ends.
        """
        try:
            await store_within_budget(
                self._valkey,
                cache=self._cache,
                key=key,
                value=json.dumps(value, default=str),
                ttl=ttl or self._default_ttl,
                cost=cost,
            )
        except Exception as exc:
            record_cache_write_failure(self._cache, exc)

    async def invalidate_user(self, user_id: str) -> None:
        """Delete user-scoped recommendation cache keys via SCAN."""
        patterns = with_legacy_patterns(
            [
                valkey_pattern(f"recommend:explore:{user_id}:*"),
                valkey_pattern(f"recommend:enhanced:{user_id}"),
            ]
        )
        try:
            for pattern in patterns:
                cursor: str | int = "0"
                while True:
                    cursor, keys = await self._valkey.scan(cursor=int(cursor), match=pattern, count=100)
                    if keys:
                        await self._valkey.delete(*keys)
                    if str(cursor) == "0":
                        break
        except Exception:
            logger.debug("⚠️ Cache invalidation failed", user_id=user_id)
