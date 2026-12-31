"""A frozen graph store answers 503 within seconds and recovers without a restart (gm-catalog-api-jarp).

"Frozen" is a peer that accepts the connection and never answers (a paused container), which is not the
same as a refused connection. The real-driver tests freeze a local TCP socket that accepts and then says
nothing, against the real ``AsyncResilientNeo4jDriver``; no Neo4j or container is involved. The fake
drivers cover the probe's decisions (busy, slow once, other dependency) without waiting on real timeouts.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from common.db_resilience import CircuitState, DatabaseUnavailableError
from common.neo4j_resilient import AsyncResilientNeo4jDriver
from neo4j.exceptions import ServiceUnavailable

from api.dependency_errors import unavailable_dependency
from api.neo4j_gate import Neo4jGate, install_neo4j_gate


class FrozenDriver:
    """Stands in for the resilient driver: ``session()`` hangs while frozen, like a paused Neo4j."""

    def __init__(self) -> None:
        self.frozen = True
        self.sessions_opened = 0

    @contextlib.asynccontextmanager
    async def session(self, **_: Any) -> AsyncIterator[Any]:
        self.sessions_opened += 1
        if self.frozen:
            await asyncio.sleep(3600)
        result = _Result()
        yield _Session(result)


class _Result:
    async def consume(self) -> None:
        return None

    async def single(self) -> dict[str, int]:
        return {"healthy": 1}


class _Session:
    def __init__(self, result: _Result) -> None:
        self._result = result

    async def run(self, *_: Any, **__: Any) -> _Result:
        return self._result


async def _wait_until(predicate: Any, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_frozen_store_is_refused_fast_and_recovers_without_a_restart() -> None:
    driver = FrozenDriver()
    gate = install_neo4j_gate(driver, interval=0.05, timeout=0.1)
    gate.start()
    try:
        await _wait_until(lambda: gate.down)

        started = time.monotonic()
        with pytest.raises(DatabaseUnavailableError) as refused:
            async with driver.session():
                pass
        assert time.monotonic() - started < 0.5
        assert unavailable_dependency(refused.value) == "neo4j"

        driver.frozen = False
        await _wait_until(lambda: not gate.down)
        async with driver.session() as session:
            assert session is not None
    finally:
        await gate.stop()


@pytest.mark.asyncio
async def test_a_session_that_cannot_reach_the_store_shuts_the_gate_for_the_next_request() -> None:
    @contextlib.asynccontextmanager
    async def refusing(**_: Any) -> AsyncIterator[Any]:
        raise ServiceUnavailable("down")
        yield  # pragma: no cover

    driver2 = FrozenDriver()
    driver2.session = refusing  # type: ignore[method-assign]
    gate2 = install_neo4j_gate(driver2, interval=3600, timeout=0.1)

    with pytest.raises(ServiceUnavailable):
        async with driver2.session():
            pass
    assert gate2.down

    with pytest.raises(DatabaseUnavailableError):
        async with driver2.session():
            pass


@pytest.mark.asyncio
async def test_a_probe_that_is_refused_shuts_the_gate_but_an_unrelated_failure_does_not() -> None:
    driver = FrozenDriver()

    @contextlib.asynccontextmanager
    async def broken(**_: Any) -> AsyncIterator[Any]:
        raise ServiceUnavailable("refused")
        yield  # pragma: no cover

    @contextlib.asynccontextmanager
    async def unrelated(**_: Any) -> AsyncIterator[Any]:
        raise ValueError("not an outage")
        yield  # pragma: no cover

    driver.session = unrelated  # type: ignore[method-assign]
    gate = install_neo4j_gate(driver, interval=3600, timeout=0.1)
    assert await gate.probe_once() is False
    assert not gate.down

    gate._session = broken  # type: ignore[method-assign]
    assert await gate.probe_once() is False
    assert gate.down


class _BusyDriver(FrozenDriver):
    """A driver whose probe hangs; ``busy`` is what its own ``_probe_timeout_is_busy`` answers."""

    def __init__(self, *, busy: bool) -> None:
        super().__init__()
        self.busy = busy

    def _probe_timeout_is_busy(self, connection: Any) -> bool:  # noqa: ARG002
        return self.busy


@pytest.mark.asyncio
async def test_a_saturated_but_progressing_pool_keeps_the_gate_open() -> None:
    gate = install_neo4j_gate(_BusyDriver(busy=True), interval=3600, timeout=0.05)
    for _ in range(5):
        assert await gate.probe_once() is True
    assert not gate.down


@pytest.mark.asyncio
async def test_one_slow_probe_on_an_unsaturated_pool_keeps_the_gate_open_but_two_shut_it() -> None:
    driver = _BusyDriver(busy=False)
    gate = install_neo4j_gate(driver, interval=3600, timeout=0.05)
    assert await gate.probe_once() is False
    assert not gate.down

    driver.frozen = False
    assert await gate.probe_once() is True  # an answer resets the count
    driver.frozen = True
    assert await gate.probe_once() is False
    assert not gate.down

    assert await gate.probe_once() is False
    assert gate.down


@pytest.mark.asyncio
async def test_a_postgres_outage_inside_a_graph_session_does_not_shut_the_gate() -> None:
    driver = FrozenDriver()
    driver.frozen = False
    gate = install_neo4j_gate(driver, interval=3600, timeout=0.1)
    with pytest.raises(DatabaseUnavailableError):
        async with driver.session():
            raise DatabaseUnavailableError("PostgreSQL pool exhausted")
    assert not gate.down

    with pytest.raises(ServiceUnavailable):
        async with driver.session():
            raise ServiceUnavailable("graph gone")
    assert gate.down


@contextlib.asynccontextmanager
async def _frozen_socket() -> AsyncIterator[int]:
    """A local TCP peer that accepts connections and never reads or answers."""
    held: list[asyncio.StreamWriter] = []

    async def hold(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        held.append(writer)
        await asyncio.sleep(3600)

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for writer in held:
            writer.close()
        server.close_clients() if hasattr(server, "close_clients") else None
        await server.wait_closed()


@pytest.mark.asyncio
async def test_the_real_driver_against_a_frozen_socket_shuts_the_gate_in_seconds_and_stops_cleanly() -> None:
    async with _frozen_socket() as port:
        driver = AsyncResilientNeo4jDriver(f"bolt://127.0.0.1:{port}", ("neo4j", "x"), max_retries=1, connection_acquisition_timeout=60.0)
        gate = install_neo4j_gate(driver)  # the defaults the API runs with
        started = time.monotonic()
        gate.start()
        try:
            await _wait_until(lambda: gate.down, seconds=15)
            assert time.monotonic() - started < 10

            asked = time.monotonic()
            with pytest.raises(DatabaseUnavailableError) as refused:
                async with driver.session():
                    pass
            assert time.monotonic() - asked < 0.5
            assert unavailable_dependency(refused.value) == "neo4j"
        finally:
            stopping = time.monotonic()
            await asyncio.wait_for(gate.stop(), timeout=5)
            assert time.monotonic() - stopping < 5
        await asyncio.wait_for(driver.close(), timeout=10)
        assert driver._open_sessions == 0


@pytest.mark.asyncio
async def test_the_probe_reopens_the_gate_once_the_drivers_circuit_breaker_lets_it_through() -> None:
    driver = AsyncResilientNeo4jDriver("bolt://127.0.0.1:1", ("neo4j", "x"), max_retries=1)
    gate = Neo4jGate(driver, interval=3600, timeout=1.0)

    breaker = driver.circuit_breaker
    breaker.state = CircuitState.OPEN
    breaker.last_failure_time = datetime.now(UTC)
    assert await gate.probe_once() is False  # rejected without an attempt: shut at once
    assert gate.down

    class _Answering:
        @contextlib.asynccontextmanager
        async def session(self, **_: Any) -> AsyncIterator[Any]:
            yield _Session(_Result())

        async def close(self) -> None:
            return None

    async def healthy_factory() -> Any:
        return _Answering()

    driver.connection_factory = healthy_factory

    assert await gate.probe_once() is False  # the breaker is still inside its 30 s recovery timeout
    assert gate.down

    breaker.last_failure_time = datetime.now(UTC) - timedelta(seconds=31)
    driver._last_failure_at = None  # type: ignore[attr-defined]
    assert await gate.probe_once() is True  # half-open: the trial call goes through and the gate reopens
    assert not gate.down
    await driver.close()
