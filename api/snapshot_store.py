"""Valkey-backed snapshot store with native TTL for graph state persistence."""

import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import valkey.asyncio as aiovalkey

from api.valkey_keys import valkey_key


class SnapshotTooLargeError(ValueError):
    """Raised when a snapshot's serialized payload exceeds the size cap."""


class SnapshotQuotaExceededError(ValueError):
    """Raised when a user already has too many active (non-expired) snapshots."""


class SnapshotStore:
    """Valkey-backed store for graph snapshots with native TTL eviction."""

    # Un-namespaced stems; the stored key is always ``valkey_key(stem + id)``.
    _KEY_PREFIX = "snapshot:"
    _USER_COUNT_KEY_PREFIX = "snapshot:usercount:"

    @classmethod
    def snapshot_key(cls, token: str) -> str:
        """The namespaced Valkey key one snapshot is stored under."""
        return valkey_key(f"{cls._KEY_PREFIX}{token}")

    @classmethod
    def user_count_key(cls, user_id: str) -> str:
        """The namespaced Valkey key holding one user's live-snapshot counter."""
        return valkey_key(f"{cls._USER_COUNT_KEY_PREFIX}{user_id}")

    def __init__(
        self,
        valkey_client: aiovalkey.Valkey,
        ttl_days: int | None = None,
        max_nodes: int | None = None,
        max_payload_bytes: int | None = None,
        max_per_user: int | None = None,
    ) -> None:
        self._valkey = valkey_client
        self._ttl_days: int = ttl_days if ttl_days is not None else int(os.environ.get("SNAPSHOT_TTL_DAYS", "28"))
        self._max_nodes: int = max_nodes if max_nodes is not None else int(os.environ.get("SNAPSHOT_MAX_NODES", "100"))
        # Node-count alone doesn't bound per-node string size (SnapshotNode.id/type
        # are now Field(max_length=...) too, but this is a second, independent
        # backstop on the whole serialized payload).
        self._max_payload_bytes: int = (
            max_payload_bytes if max_payload_bytes is not None else int(os.environ.get("SNAPSHOT_MAX_PAYLOAD_BYTES", str(64 * 1024)))
        )
        # Caps the number of live (non-expired) snapshots a single user can
        # accumulate, so looping POST /api/snapshot can't mint unbounded
        # 28-day-TTL Valkey keys even with small, valid payloads.
        self._max_per_user: int = max_per_user if max_per_user is not None else int(os.environ.get("SNAPSHOT_MAX_PER_USER", "50"))
        self._ttl_seconds: int = self._ttl_days * 86400

    @property
    def ttl_days(self) -> int:
        return self._ttl_days

    @property
    def max_nodes(self) -> int:
        return self._max_nodes

    @property
    def max_payload_bytes(self) -> int:
        return self._max_payload_bytes

    @property
    def max_per_user(self) -> int:
        return self._max_per_user

    async def save(self, nodes: list[dict[str, Any]], center: dict[str, Any], user_id: str | None = None) -> tuple[str, datetime]:
        """Save a snapshot and return (token, expires_at).

        Raises:
            ValueError: if ``nodes`` exceeds ``max_nodes``. The API router also
                pre-checks this (for a friendlier error message), but this guard
                protects any direct caller of SnapshotStore that bypasses the
                router — e.g. scripts or future reuse.
            SnapshotTooLargeError: if the serialized payload exceeds
                ``max_payload_bytes``.
            SnapshotQuotaExceededError: if *user_id* has already reached
                ``max_per_user`` live snapshots.
            valkey.exceptions.OutOfMemoryError (and other Valkey errors): if
                Valkey rejects a write. The quota counter is left exactly as it
                was and no unaccounted snapshot key survives.
        """
        if len(nodes) > self._max_nodes:
            raise ValueError(f"Too many nodes: {len(nodes)} exceeds maximum of {self._max_nodes}")
        token = secrets.token_urlsafe(12)
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=self._ttl_seconds)
        # Stdlib json, not orjson: the node contents are user-submitted, and orjson
        # has unfixed out-of-bounds writes on lists (see the Justfile ``audit`` recipe).
        # Compact UTF-8, so ``max_payload_bytes`` measures the same bytes as before.
        payload = json.dumps(
            {
                "nodes": nodes,
                "center": center,
                "created_at": now.isoformat(),
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if len(payload) > self._max_payload_bytes:
            raise SnapshotTooLargeError(f"Snapshot payload is {len(payload)} bytes, maximum is {self._max_payload_bytes}")

        snapshot_key = self.snapshot_key(token)
        if not user_id:
            await self._valkey.set(snapshot_key, payload, ex=self._ttl_seconds)
            return token, expires_at

        count_key = self.user_count_key(user_id)
        # Write-free fast path for a user already at the cap: no slot is
        # reserved and nothing needs undoing. The INCR below still enforces
        # the cap under concurrency.
        current = await self._valkey.get(count_key)
        if current is not None and int(current) >= self._max_per_user:
            raise SnapshotQuotaExceededError(f"User already has {int(current)} snapshots, maximum is {self._max_per_user}")

        # Ordering matters under ``noeviction`` (gm-catalog-api-cmb6): SET and
        # INCR/DECR are all rejected once Valkey is full, but DEL is not.
        # The quota slot used to be reserved (INCR) before the SET and given
        # back with a DECR when the SET failed — and at OOM that DECR is
        # rejected too, leaking the slot until the counter's TTL. Writing the
        # snapshot FIRST means a rejected SET has reserved nothing, and a
        # rejected INCR is undone with a DEL, which Valkey always accepts.
        await self._valkey.set(snapshot_key, payload, ex=self._ttl_seconds)
        try:
            count = await self._valkey.incr(count_key)
        except Exception:
            await self._valkey.delete(snapshot_key)
            raise

        # Self-healing TTL: `nx=True` means "set the TTL only if the key
        # doesn't already have one." Normally a no-op after the first
        # save. Previously this was gated on `count == 1` — a ONE-SHOT
        # opportunity per key generation — so if that single EXPIRE call
        # failed or the process died between incr and expire, the counter
        # was left permanent (no TTL, never re-armed by any later save),
        # silently converting "live snapshots in a 28-day window" into
        # "lifetime saves, forever" and eventually locking the user out
        # permanently. `nx=True` makes every save a
        # chance to arm a missing TTL, not just the first.
        await self._valkey.expire(count_key, self._ttl_seconds, nx=True)
        if count > self._max_per_user:
            # Lost a concurrent race for the last slot. DEL first (never
            # rejected for memory) so no unaccounted snapshot survives; the
            # DECR gives the over-count back and is the only write here that
            # a full Valkey could still refuse.
            await self._valkey.delete(snapshot_key)
            await self._valkey.decr(count_key)
            raise SnapshotQuotaExceededError(f"User already has {count - 1} snapshots, maximum is {self._max_per_user}")

        return token, expires_at

    async def load(self, token: str) -> dict[str, Any] | None:
        """Load a snapshot by token, returning None if not found or expired."""
        raw = await self._valkey.get(self.snapshot_key(token))
        if raw is None:
            return None
        result: dict[str, Any] = json.loads(raw)
        return result
