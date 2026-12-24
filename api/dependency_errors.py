"""One 503 for any request that fails because a backing service is unreachable (gm-catalog-api-j33m).

With Neo4j down, ``/api/explore``, ``/api/graph/stats`` and ``/api/user/collection`` answered a bare
``500 text/plain``; with Valkey down, every authenticated route did. An outage is not a bug in the
request: the caller should be told the service is temporarily unavailable and when to come back.

This module recognises the errors that mean "the dependency could not be reached" and answers them
with ``503``, the API's JSON error body (``{"detail": ...}``, as :mod:`api.valkey_errors` sends for a
rejected Valkey write) and a ``Retry-After``. It never sends the exception text, which can name hosts
and ports, and it logs only the error type, never the message or a connection string.

Anything else keeps propagating as a 500, so a real bug still looks like one:

* Neo4j: the driver could not reach the server (``ServiceUnavailable``, ``SessionExpired``), the
  server reported the database unavailable (``Neo.TransientError.General.DatabaseUnavailable``), or
  the resilience layer gave up or has its circuit open (``DatabaseUnavailableError``). A
  ``ClientError`` (bad query, transaction timeout) is not an outage; :mod:`api.neo4j_timeouts` owns it.
* Valkey: the errors :data:`api.valkey_errors.VALKEY_UNAVAILABLE_ERRORS` already classifies as
  unavailability (unreachable, timing out, full, read-only).
* PostgreSQL: the pool could not hand out a connection (``DatabaseUnavailableError``), or psycopg lost
  the connection mid-request: an ``OperationalError`` with no SQLSTATE (the client lost the socket),
  SQLSTATE class 08 (connection exception), or 57P01-57P03 (server shutting down or not accepting
  connections yet). Other operational errors, such as a cancelled statement, stay 500.
"""

from __future__ import annotations

from typing import Final

import psycopg
import structlog
from common.db_resilience import DatabaseUnavailableError
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from neo4j.exceptions import DatabaseUnavailable as Neo4jDatabaseUnavailable
from neo4j.exceptions import ServiceUnavailable as Neo4jServiceUnavailable
from neo4j.exceptions import SessionExpired as Neo4jSessionExpired

from api.valkey_errors import VALKEY_UNAVAILABLE_ERRORS, VALKEY_UNAVAILABLE_RETRY_AFTER


logger = structlog.get_logger(__name__)

DEPENDENCY_UNAVAILABLE_DETAIL: Final = "A service this request needs is temporarily unavailable; please try again shortly"
"""Client-facing 503 message. Deliberately names no host, port, dependency or error text."""

DEPENDENCY_UNAVAILABLE_RETRY_AFTER: Final = VALKEY_UNAVAILABLE_RETRY_AFTER
"""``Retry-After`` seconds; the same hint every Valkey-unavailable 503 already sends."""

ALERT_DEPENDENCY_UNAVAILABLE: Final = "dependency_unavailable"
"""Stable log key for alerting on requests refused because a backing service is down."""

NEO4J_UNAVAILABLE_ERRORS: Final[tuple[type[Exception], ...]] = (
    Neo4jServiceUnavailable,
    Neo4jSessionExpired,
    Neo4jDatabaseUnavailable,
)

# SQLSTATEs that mean the server went away or is not accepting connections, not that the statement failed.
_POSTGRES_UNAVAILABLE_SQLSTATES: Final = frozenset({"57P01", "57P02", "57P03"})
_POSTGRES_CONNECTION_EXCEPTION_CLASS: Final = "08"

NEO4J: Final = "neo4j"
POSTGRES: Final = "postgres"
VALKEY: Final = "valkey"


def _resilience_dependency(exc: DatabaseUnavailableError) -> str | None:
    """Name the store a resilience-layer error came from (its message carries the wrapper's name)."""
    message = str(exc)
    if "Neo4j" in message:
        return NEO4J
    if "PostgreSQL" in message:
        return POSTGRES
    return None


def unavailable_dependency(exc: BaseException) -> str | None:
    """The dependency ``exc`` says is unreachable (``neo4j``, ``postgres``, ``valkey``), or None if it is not an outage."""
    if isinstance(exc, NEO4J_UNAVAILABLE_ERRORS):
        return NEO4J
    if isinstance(exc, VALKEY_UNAVAILABLE_ERRORS):
        return VALKEY
    if isinstance(exc, DatabaseUnavailableError):
        return _resilience_dependency(exc) or "database"
    if isinstance(exc, psycopg.OperationalError):
        sqlstate = exc.sqlstate
        if sqlstate is None or sqlstate.startswith(_POSTGRES_CONNECTION_EXCEPTION_CLASS) or sqlstate in _POSTGRES_UNAVAILABLE_SQLSTATES:
            return POSTGRES
    return None


def dependency_unavailable_response() -> JSONResponse:
    """The 503 sent when a backing service is down."""
    return JSONResponse(
        content={"detail": DEPENDENCY_UNAVAILABLE_DETAIL},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": DEPENDENCY_UNAVAILABLE_RETRY_AFTER},
    )


async def dependency_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer an outage with 503; re-raise anything else so it stays a 500."""
    dependency = unavailable_dependency(exc)
    if dependency is None:
        raise exc
    logger.error(
        "❌ A backing service is unavailable; returning 503",
        alert=ALERT_DEPENDENCY_UNAVAILABLE,
        dependency=dependency,
        error_type=type(exc).__name__,
        method=request.method,
        path=request.url.path,
    )
    return dependency_unavailable_response()


HANDLED_ERRORS: Final[tuple[type[Exception], ...]] = (
    *NEO4J_UNAVAILABLE_ERRORS,
    *VALKEY_UNAVAILABLE_ERRORS,
    DatabaseUnavailableError,
    psycopg.OperationalError,
)


def install_dependency_unavailable_handler(application: FastAPI) -> None:
    for error_type in HANDLED_ERRORS:
        application.add_exception_handler(error_type, dependency_unavailable_handler)
