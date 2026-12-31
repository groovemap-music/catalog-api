"""The global daily cap on NLQ engine runs: the bound on what the Ask feature can spend in one UTC day.

Every uncached query that reaches the engine costs model calls (up to ``NLQConfig.max_iterations``
turns of up to ``NLQ_MAX_OUTPUT_TOKENS`` each). The per-caller rate limit bounds one caller's pace;
the per-user daily allowance keeps one account from spending the whole day's budget; and the global
cap bounds all callers together, so many callers, or many accounts, cannot run up an unbounded bill.

The counts live in Valkey under ``nlq-budget:<UTC date>`` (everyone) and
``nlq-budget:<UTC date>:user:<id>`` (one user), so every worker and replica shares them. The
key family is on the noeviction (auth) instance, never the evicting cache one: an evicted counter would
reset the day's spend to zero. When Valkey is missing or failing, each process keeps its own count
instead, so the cap still applies (per process) rather than switching off.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

import structlog

from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

# The counter outlives its day by a day, so a clock skew between replicas cannot reuse a stale count.
_COUNTER_TTL_SECONDS = 2 * 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class Refusal:
    """A spent budget: ``scope`` is ``"user"`` (the caller's own allowance) or ``"all"`` (everyone's)."""

    scope: Literal["user", "all"]
    retry_after: int


def _counter_key(day: date, scope: str) -> str:
    """``nlq-budget:<day>`` for everyone's count, ``nlq-budget:<day>:user:<id>`` for one user's."""
    suffix = "" if scope == "all" else f":{scope}"
    return valkey_key(f"nlq-budget:{day.isoformat()}{suffix}")


def user_counter_keys(user_id: str, *, now: datetime | None = None) -> list[str]:
    """Every per-user budget key that can exist now: the days a counter's two-day life and clock skew allow."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    return [_counter_key(today + timedelta(days=offset), f"user:{user_id}") for offset in (-2, -1, 0, 1)]


def seconds_until_reset(now: datetime) -> int:
    """Whole seconds from ``now`` until the next UTC midnight, when the day's budget starts afresh (at least 1)."""
    midnight = datetime.combine(now.astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return max(1, int((midnight - now).total_seconds()))


class DailyQueryBudget:
    """Counts engine runs per UTC day: all callers together against ``limit``, each user against ``per_user_limit``.

    A limit ``<= 0`` turns that cap off. The per-user cap keeps one account from spending the whole
    global budget and shutting everyone else out for the rest of the day.
    """

    def __init__(self, limit: int, valkey: Any = None, *, per_user_limit: int = 0) -> None:
        self._limit = limit
        self._per_user_limit = per_user_limit
        self._valkey = valkey
        self._local_day: date | None = None
        self._local_counts: dict[str, int] = {}

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def per_user_limit(self) -> int:
        return self._per_user_limit

    async def try_spend(self, user_id: str | None = None, *, now: datetime | None = None) -> Refusal | None:
        """Take one run from ``user_id``'s and everyone's budget for today.

        Returns ``None`` when the run may go ahead, else which budget is spent and the seconds until it
        resets. The caller's own allowance is checked first, so a caller already past it takes nothing
        from the shared budget. A refused attempt is counted against the budget that refused it, which
        changes nothing: a count is only compared with its limit.
        """
        now = now or datetime.now(UTC)
        day = now.astimezone(UTC).date()
        if user_id is not None and self._per_user_limit > 0 and await self._increment(day, f"user:{user_id}") > self._per_user_limit:
            return Refusal(scope="user", retry_after=seconds_until_reset(now))
        if self._limit > 0 and await self._increment(day, "all") > self._limit:
            return Refusal(scope="all", retry_after=seconds_until_reset(now))
        return None

    async def refund(self, user_id: str | None = None, *, now: datetime | None = None) -> None:
        """Give back the run :meth:`try_spend` took, because the model produced no reply for it.

        ``now`` should be the time the run was taken, so a refund after UTC midnight returns the
        counters it took from, not today's.
        """
        day = (now or datetime.now(UTC)).astimezone(UTC).date()
        if user_id is not None and self._per_user_limit > 0:
            await self._decrement(day, f"user:{user_id}")
        if self._limit > 0:
            await self._decrement(day, "all")

    async def _decrement(self, day: date, scope: str) -> None:
        if self._valkey is not None:
            key = _counter_key(day, scope)
            try:
                count = int(await self._valkey.decr(key))
                if count >= 0:
                    return
                # Nothing was counted there (the spend fell back to this process's count): the DECR created the
                # key at -1 with no expiry, so remove it rather than leave a key without a TTL, and refund locally.
                await self._valkey.delete(key)
            except Exception as exc:
                logger.warning("⚠️ NLQ daily budget refund failed in the shared counter", error_type=type(exc).__name__)
        if self._local_day == day and self._local_counts.get(scope, 0) > 0:
            self._local_counts[scope] -= 1

    async def _increment(self, day: date, scope: str) -> int:
        count = await self._shared_increment(day, scope)
        return self._local_increment(day, scope) if count is None else count

    async def _shared_increment(self, day: date, scope: str) -> int | None:
        if self._valkey is None:
            return None
        key = _counter_key(day, scope)
        try:
            count = int(await self._valkey.incr(key))
            if count == 1:
                await self._valkey.expire(key, _COUNTER_TTL_SECONDS)
        except Exception as exc:
            logger.warning("⚠️ NLQ daily budget counter unavailable, counting in this process", error_type=type(exc).__name__)
            return None
        return count

    def _local_increment(self, day: date, scope: str) -> int:
        if self._local_day != day:
            self._local_day = day
            self._local_counts = {}
        self._local_counts[scope] = self._local_counts.get(scope, 0) + 1
        return self._local_counts[scope]
