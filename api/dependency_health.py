"""Per-dependency readings for ``/health`` and ``:8005/health`` (gm-catalog-api-j33m).

Health used to check only that the PostgreSQL pool object existed, so with Neo4j or Valkey down both
endpoints kept answering ``"healthy"`` while the routes that need them failed. Each dependency now gets
a cheap probe (``SELECT 1``, ``RETURN 1``, ``PING``) bounded by a timeout. The readings are cached for a
few seconds and concurrent callers share one round of probes, so a burst of health checks cannot pile
load onto a dependency that is already struggling.

How the readings become the overall status (see :func:`overall_status`):

* ``healthy``: every configured dependency answered.
* ``degraded``: PostgreSQL answered but Neo4j or Valkey did not. The service still serves what does not
  need them, so this stays HTTP 200: deployment starts the operations-console, graph-explorer and
  analytics-engine containers only on ``api: condition: service_healthy``, and turning the API unhealthy for a graph or cache outage would
  keep them from starting while restarting nothing that could help. The per-dependency detail and the
  ``degraded`` status make the outage visible to the operations console and to anyone reading the body.
* ``unhealthy``: PostgreSQL did not answer. Sign-in, accounts, search and the catalog all read it, so
  the API can serve nothing useful; this is HTTP 503.

A reading's ``error`` is ``"timeout"`` or the exception's type name, never its message, which can carry
hosts and ports.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import structlog

from api.valkey_routing import RoutedValkey


logger = structlog.get_logger(__name__)

Probe = Callable[[], Awaitable[object]]

UP: Final = "up"
DOWN: Final = "down"
NOT_CONFIGURED: Final = "not_configured"

HEALTHY: Final = "healthy"
DEGRADED: Final = "degraded"
UNHEALTHY: Final = "unhealthy"
STARTING: Final = "starting"

POSTGRES: Final = "postgres"
NEO4J: Final = "neo4j"
VALKEY: Final = "valkey"
VALKEY_CACHE: Final = "valkey_cache"

CRITICAL_DEPENDENCIES: Final = frozenset({POSTGRES})
"""Dependencies without which the API can serve nothing; losing one makes it unhealthy, not degraded."""

DEFAULT_CACHE_SECONDS: Final = 5.0
DEFAULT_PROBE_TIMEOUT_SECONDS: Final = 2.0
# How long the health server's thread waits for a round of probes on the event loop before it answers
# from the cache. Above the probe timeout, below the 5 s the deployment healthcheck allows.
THREAD_WAIT_MARGIN_SECONDS: Final = 1.0

ALERT_DEPENDENCY_DOWN: Final = "dependency_health_down"


@dataclass(frozen=True, slots=True)
class DependencyReading:
    """One probe result."""

    status: str
    checked_at: str | None = None
    latency_ms: float | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        reading: dict[str, Any] = {"status": self.status}
        if self.checked_at is not None:
            reading["checked_at"] = self.checked_at
        if self.latency_ms is not None:
            reading["latency_ms"] = self.latency_ms
        if self.error is not None:
            reading["error"] = self.error
        return reading


def overall_status(readings: Mapping[str, DependencyReading]) -> str:
    """Fold the readings into ``healthy``, ``degraded`` or ``unhealthy`` (module docstring)."""
    down = {name for name, reading in readings.items() if reading.status == DOWN}
    if down & CRITICAL_DEPENDENCIES:
        return UNHEALTHY
    if down:
        return DEGRADED
    return HEALTHY


def http_status_for(status: str) -> int:
    """HTTP code for an overall status: 200 while the API can serve (healthy or degraded), 503 otherwise."""
    return 200 if status in (HEALTHY, DEGRADED) else 503


class DependencyHealth:
    """Timeout-bounded, cached, single-flight probes of the API's backing services."""

    def __init__(
        self,
        probes: Mapping[str, Probe | None],
        *,
        cache_seconds: float = DEFAULT_CACHE_SECONDS,
        timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``probes`` maps a dependency name to its probe, or to None when that dependency is not configured."""
        self._probes = dict(probes)
        self.cache_seconds = cache_seconds
        self.timeout = timeout
        self._clock = clock
        self._readings: dict[str, DependencyReading] = {
            name: DependencyReading(status=NOT_CONFIGURED) for name, probe in self._probes.items() if probe is None
        }
        self._refreshed_at: float | None = None
        self._inflight: asyncio.Future[dict[str, DependencyReading]] | None = None

    def readings(self) -> dict[str, DependencyReading]:
        """The last readings, without probing (empty for a dependency not probed yet)."""
        return dict(self._readings)

    def _fresh(self) -> bool:
        return self._refreshed_at is not None and self._clock() - self._refreshed_at < self.cache_seconds

    async def refresh(self) -> dict[str, DependencyReading]:
        """Return readings no older than ``cache_seconds``, probing at most once for concurrent callers."""
        if self._fresh():
            return self.readings()
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.ensure_future(self._probe_all())
        # Shielded: a caller that gives up (its own timeout, a dropped connection) must not cancel the round
        # the other callers are waiting on.
        return await asyncio.shield(self._inflight)

    def refresh_from_thread(self, loop: asyncio.AbstractEventLoop) -> dict[str, DependencyReading]:
        """Refresh on ``loop`` from another thread (the dedicated health server), falling back to the cache.

        The probes use clients bound to the service's event loop, so they run there. If the loop does not
        get to them in time, or is already closed, the last readings are returned instead of blocking the
        health server's thread.
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop or loop.is_closed():
            return self.readings()
        future = asyncio.run_coroutine_threadsafe(self.refresh(), loop)
        try:
            return future.result(timeout=self.timeout + THREAD_WAIT_MARGIN_SECONDS)
        except Exception:  # TimeoutError, or the loop stopped underneath us
            future.cancel()
            return self.readings()

    async def _probe_all(self) -> dict[str, DependencyReading]:
        names = [name for name, probe in self._probes.items() if probe is not None]
        results = await asyncio.gather(*(self._probe_one(self._probes[name]) for name in names))  # type: ignore[arg-type]
        readings = dict(zip(names, results, strict=True))
        for name, reading in readings.items():
            previous = self._readings.get(name)
            if reading.status == DOWN and (previous is None or previous.status != DOWN):
                logger.error("❌ Dependency health check failed", alert=ALERT_DEPENDENCY_DOWN, dependency=name, error=reading.error)
            elif reading.status == UP and previous is not None and previous.status == DOWN:
                logger.info("✅ Dependency health check recovered", dependency=name)
        self._readings.update(readings)
        self._refreshed_at = self._clock()
        return self.readings()

    async def _probe_one(self, probe: Probe) -> DependencyReading:
        started = time.perf_counter()
        error: str | None = None
        try:
            await asyncio.wait_for(probe(), timeout=self.timeout)
        except TimeoutError:
            error = "timeout"
        except Exception as exc:  # any failure to answer is a failed probe; its message is not reported
            error = type(exc).__name__
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return DependencyReading(
            status=DOWN if error else UP,
            checked_at=datetime.now(UTC).isoformat(),
            latency_ms=latency_ms,
            error=error,
        )


def postgres_probe(pool: Any) -> Probe:
    async def probe() -> None:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

    return probe


def neo4j_probe(driver: Any) -> Probe:
    async def probe() -> None:
        async with driver.session() as session:
            result = await session.run("RETURN 1 AS ok")
            await result.consume()

    return probe


def valkey_probe(client: Any) -> Probe:
    async def probe() -> None:
        await client.ping()

    return probe


def build_dependency_health(pool: Any, valkey: Any, neo4j: Any, **kwargs: Any) -> DependencyHealth:
    """The checker for the service's runtime clients; a client that is None is reported ``not_configured``.

    With a separate catalog-cache Valkey (:class:`api.valkey_routing.RoutedValkey`), ``valkey`` is the auth
    instance and ``valkey_cache`` the cache one. A cache outage is served as misses, so it degrades the
    service the same way.
    """
    probes: dict[str, Probe | None] = {
        POSTGRES: postgres_probe(pool) if pool is not None else None,
        NEO4J: neo4j_probe(neo4j) if neo4j is not None else None,
    }
    if isinstance(valkey, RoutedValkey):
        probes[VALKEY] = valkey_probe(valkey.auth)
        probes[VALKEY_CACHE] = valkey_probe(valkey.cache)
    else:
        probes[VALKEY] = valkey_probe(valkey) if valkey is not None else None
    return DependencyHealth(probes, **kwargs)
