"""The global daily cap on NLQ engine runs: the bound on what the Ask feature can spend in one UTC day.

Every uncached query that reaches the engine costs model calls (up to ``NLQConfig.max_iterations``
turns of up to ``NLQ_MAX_OUTPUT_TOKENS`` each). The per-caller rate limit bounds one caller; this cap
bounds all of them together, so many callers, or many accounts, cannot run up an unbounded bill.

The count lives in Valkey under ``nlq-budget:<UTC date>`` so every worker and replica shares it. The
key family is on the noeviction (auth) instance, never the evicting cache one: an evicted counter would
reset the day's spend to zero. When Valkey is missing or failing, each process keeps its own count
instead, so the cap still applies (per process) rather than switching off.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import structlog

from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

# The counter outlives its day by a day, so a clock skew between replicas cannot reuse a stale count.
_COUNTER_TTL_SECONDS = 2 * 24 * 60 * 60


def _counter_key(day: date) -> str:
    return valkey_key(f"nlq-budget:{day.isoformat()}")


def seconds_until_reset(now: datetime) -> int:
    """Whole seconds from ``now`` until the next UTC midnight, when the day's budget starts afresh (at least 1)."""
    midnight = datetime.combine(now.astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return max(1, int((midnight - now).total_seconds()))


class DailyQueryBudget:
    """Counts engine runs per UTC day against ``limit``; ``limit <= 0`` means no cap."""

    def __init__(self, limit: int, valkey: Any = None) -> None:
        self._limit = limit
        self._valkey = valkey
        self._local_day: date | None = None
        self._local_count = 0

    @property
    def limit(self) -> int:
        return self._limit

    async def try_spend(self, now: datetime | None = None) -> int | None:
        """Take one run from today's budget.

        Returns ``None`` when the run may go ahead, or the seconds until the budget resets when today's
        budget is already spent. A refused attempt is counted too, which changes nothing: the count is
        only compared with the limit.
        """
        if self._limit <= 0:
            return None
        now = now or datetime.now(UTC)
        day = now.astimezone(UTC).date()
        count = await self._shared_count(day)
        if count is None:
            count = self._local_increment(day)
        if count > self._limit:
            return seconds_until_reset(now)
        return None

    async def _shared_count(self, day: date) -> int | None:
        if self._valkey is None:
            return None
        key = _counter_key(day)
        try:
            count = int(await self._valkey.incr(key))
            if count == 1:
                await self._valkey.expire(key, _COUNTER_TTL_SECONDS)
        except Exception as exc:
            logger.warning("⚠️ NLQ daily budget counter unavailable, counting in this process", error_type=type(exc).__name__)
            return None
        return count

    def _local_increment(self, day: date) -> int:
        if self._local_day != day:
            self._local_day = day
            self._local_count = 0
        self._local_count += 1
        return self._local_count
