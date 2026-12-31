"""Fail fast while the graph store is known to be down (gm-catalog-api-jarp).

A frozen Neo4j (paused container, stalled host) accepts connections and then never answers, so the
driver waits out its 60 s connection-acquisition deadline, and its own retries and backoff stretch that to
over a minute per request. ``/health`` already says ``neo4j: down`` within seconds; the requests did not
listen.

The gate must not turn a BUSY store into an outage. A probe waits its turn when every Bolt connection is
lent out, so one probe timeout proves nothing. The driver already tells busy from hung
(``_probe_timeout_is_busy``: pool saturated AND sessions still completing): a timeout it calls busy is
ignored, and an unexplained one counts, shutting the gate after ``TIMEOUTS_TO_SHUT`` in a row. A
refused or dropped connection (an error ``unavailable_dependency`` calls a Neo4j outage) shuts it at once.
With the defaults a frozen store shuts the gate in about 5 s.

Recovery: the probe keeps running while the gate is shut, so the gate reopens on the first answer. When
the driver's own circuit breaker (30 s recovery timeout) is open, probes fail fast with
``DatabaseUnavailableError`` until it half-opens (and the driver's 5 s reconnect cooldown has passed), so recovery takes up to ~35 s plus one probe interval
after the store is back; with the breaker closed it is one interval.

:func:`install_neo4j_gate` wraps the driver's ``session()`` so that, while a background probe has
found the store unreachable, a request is refused at once with :class:`DatabaseUnavailableError`, which
:mod:`api.dependency_errors` answers as a JSON 503 with ``Retry-After``. The probe keeps running while
the gate is shut, so the first answer from the store opens it again: no restart. A session that fails
because the store is unreachable also shuts the gate, so the next request does not wait for the probe.

The probe bypasses the gate (it uses the driver's own ``session``), is bounded by a timeout, and reads
only ``RETURN 1``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any, Final

import structlog
from common.db_resilience import DatabaseUnavailableError

from api.dependency_errors import NEO4J, unavailable_dependency


logger = structlog.get_logger(__name__)

DEFAULT_PROBE_INTERVAL_SECONDS: Final = 1.0
DEFAULT_PROBE_TIMEOUT_SECONDS: Final = 2.0
TIMEOUTS_TO_SHUT: Final = 2
ALERT_GATE_SHUT: Final = "neo4j_gate_shut"


class Neo4jGate:
    """Whether the graph store is known to be down, kept by a probe loop."""

    def __init__(self, driver: Any, *, interval: float = DEFAULT_PROBE_INTERVAL_SECONDS, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS) -> None:
        self._driver = driver
        self._session = driver.session  # the driver's own, ungated
        self.interval = interval
        self.timeout = timeout
        self.down = False
        self._timeouts = 0
        self._task: asyncio.Task[None] | None = None

    def mark_down(self, reason: str) -> None:
        if not self.down:
            self.down = True
            logger.error("❌ Neo4j is down; graph requests answer 503 until it answers again", alert=ALERT_GATE_SHUT, reason=reason)

    def mark_up(self) -> None:
        if self.down:
            self.down = False
            logger.info("✅ Neo4j answered again; graph requests resume")

    async def probe_once(self) -> bool:
        """Ask the store ``RETURN 1`` within ``timeout`` and update the gate; True when it answered."""

        async def ask() -> None:
            async with self._session() as session:
                result = await session.run("RETURN 1 AS ok")
                await result.consume()

        try:
            await asyncio.wait_for(ask(), timeout=self.timeout)
        except TimeoutError:
            if self._driver_says_busy():
                self._timeouts = 0
                logger.warning("⚠️ Neo4j probe unanswered but the pool is saturated and progressing; not an outage")
                return not self.down
            self._timeouts += 1
            if self._timeouts >= TIMEOUTS_TO_SHUT:
                self.mark_down("timeout")
            return False
        except Exception as exc:
            if unavailable_dependency(exc) == NEO4J:
                self.mark_down(type(exc).__name__)
            else:
                logger.warning("⚠️ Neo4j probe failed for a reason that is not an outage", error_type=type(exc).__name__)
            return False
        self._timeouts = 0
        self.mark_up()
        return True

    def _driver_says_busy(self) -> bool:
        busy = getattr(self._driver, "_probe_timeout_is_busy", None)
        return bool(busy(None)) if callable(busy) else False

    async def run(self) -> None:
        """Probe until cancelled."""
        while True:
            await self.probe_once()
            await asyncio.sleep(self.interval)

    def start(self) -> asyncio.Task[None]:
        self._task = asyncio.create_task(self.run())
        return self._task

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def install_neo4j_gate(driver: Any, **kwargs: Any) -> Neo4jGate:
    """Make ``driver.session()`` refuse at once while the gate is shut; returns the gate (call ``start``)."""
    gate = Neo4jGate(driver, **kwargs)
    ungated = gate._session

    @contextlib.asynccontextmanager
    async def session(*args: Any, **session_kwargs: Any) -> AsyncIterator[Any]:
        if gate.down:
            raise DatabaseUnavailableError("Neo4j is known to be down")
        try:
            async with ungated(*args, **session_kwargs) as opened:
                yield opened
        except Exception as exc:
            if unavailable_dependency(exc) == NEO4J:
                gate.mark_down("session_failed")
            raise

    driver.session = session
    return gate
