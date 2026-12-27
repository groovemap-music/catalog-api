"""OpenTelemetry instruments and domain spans owned by catalog-api.

The transport, resource, and providers come from ``common.telemetry``; this module owns
only the instruments this service records, the two domain spans it opens, and the small
helpers that record them. Every instrument is created lazily from a single meter so a
process that never configures ``OTEL_EXPORTER_OTLP_ENDPOINT`` pays for one no-op instrument
per metric and nothing else, and every span is a no-op until a tracer provider is live.

Attribute sets are closed and low-cardinality by construction: the ``cache`` and ``outcome``
values are the module constants below, never a key, an id, or free text.
"""

from __future__ import annotations

import inspect
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import structlog
from common import get_meter, get_tracer


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    import valkey.asyncio as aiovalkey


logger = structlog.get_logger(__name__)

# One meter and one tracer for the whole service, named after the package they belong to.
METER_NAME = "groovemap.api"
TRACER_NAME = "groovemap.api"

# The two domain root spans this service opens. Everything else it emits — request spans,
# outbound HTTP spans, and database spans — comes from the instrumentors and the shared
# resilience wrappers without a call site here.
SPAN_NLQ = "api.nlq"
SPAN_SYNC = "api.sync"

# The single attribute a domain span carries. Its values are the closed outcome sets below.
OUTCOME_ATTRIBUTE = "outcome"

# Closed attribute vocabularies. Every recorded value comes from one of these sets.
CACHE_HIT = "hit"
CACHE_MISS = "miss"

# Logical Valkey caches. The value names the cache, never the key inside it.
CACHE_CREDITS_LEADERBOARD = "credits_leaderboard"
CACHE_CREDITS_PERSON = "credits_person"
CACHE_ENRICHMENT_STATUS = "enrichment_status"
CACHE_EXPAND = "expand"
CACHE_EXPLORE = "explore"
CACHE_INSIGHTS_COMPLETENESS = "insights_completeness"
CACHE_LABEL_DNA = "label_dna"
CACHE_LABEL_SIMILAR = "label_similar"
CACHE_NETWORK_CENTRALITY = "network_centrality"
CACHE_NETWORK_CLUSTER = "network_cluster"
CACHE_NLQ_QUERY = "nlq_query"
CACHE_NLQ_SUGGESTIONS = "nlq_suggestions"
CACHE_RECOMMEND = "recommend"
CACHE_SEARCH = "search"
CACHE_STRATA = "strata"
CACHE_STRATA_PERSONNEL = "strata_personnel"
CACHE_TRENDS = "trends"

# A failing cache write is logged at warning level at most once per logical cache per this
# many seconds, so a full Valkey rejecting every write cannot flood the logs. The counter
# still records every failure; the log line carries how many it stood in for.
WRITE_FAILURE_LOG_INTERVAL_SECONDS = 60.0

# Why an activity write did not happen. ADR 0010 keeps observability thin: the event
# tables are the analytical record and the metrics only say whether the writer is working,
# so these are the whole closed vocabulary of the `outcome` attribute on the failure
# counter — never a subject, a session, an item, or a request id.
#
# `duplicate` is the one outcome that is not a malfunction: a retried event whose
# idempotency key the subject already holds, which the schema's claim trigger skips because
# the original is already recorded. It is counted here rather than as a write so the
# written counter means rows, and kept apart from the others so an alert on failures can
# exclude it.
ACTIVITY_DUPLICATE = "duplicate"
ACTIVITY_INVALID = "invalid"
ACTIVITY_NOT_CONFIGURED = "not_configured"
ACTIVITY_NO_NATIVE_ID = "no_native_id"
ACTIVITY_NO_SUBJECT = "no_subject"
ACTIVITY_WRITE_FAILED = "write_failed"

# Impressions are rows of `activity.impressions` rather than typed events, so they have no
# `event_type` of their own. Counting them under this one extra low-cardinality value is
# what keeps the impression writer as observable as the event writer through the single
# counter ADR 0010 allows.
IMPRESSION_EVENT_LABEL = "impression"

# NLQ request outcomes.
NLQ_CACHED = "cached"
NLQ_ERROR = "error"
NLQ_INVALID = "invalid"
NLQ_OVER_BUDGET = "over_budget"
NLQ_SUCCESS = "success"
NLQ_UNAUTHENTICATED = "unauthenticated"
NLQ_UNAVAILABLE = "unavailable"

# Identity ledger refresh outcomes (`api/ledger_refresh.py`). The counter's other attribute,
# `trigger`, is that module's closed set: reattach, backfill, or poll.
LEDGER_REFRESH_FAILED = "failed"
LEDGER_REFRESH_SUCCESS = "success"

# `db.system.name` for the Valkey client, which is not one of the shared resilient wrappers
# and therefore reports `db.client.operation.duration` itself.
VALKEY_SYSTEM = "valkey"
NEO4J_SYSTEM = "neo4j"
# The wrapper samples in the same histogram use "session"; a statement is an "execute".
NEO4J_OPERATION = "execute"

# Bucket boundaries for `db.client.operation.duration`, in seconds. The instrument records
# seconds, so the OpenTelemetry default boundaries (0, 5, 10, 25, ... meant for milliseconds)
# would put nearly every database operation in the first bucket. These run from 0.1 ms, the
# low end of a pooled-connection wait, to 60 s, past which a statement is a timeout. Each
# value is an upper bound (`le`), so a 30 ms operation lands in the 0.05 s bucket.
DB_OPERATION_DURATION_BUCKETS = (
    0.0001,
    0.00025,
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)

# Valkey client methods that manage the connection rather than issue a command. Timing them
# would put lifecycle latency into the database-operation histogram.
_UNTIMED_VALKEY_METHODS = frozenset({"aclose", "close", "disconnect", "initialize", "reset"})


@dataclass(frozen=True)
class _Instruments:
    """The service's instruments, built once against the installed MeterProvider."""

    activity_events: Any
    activity_failures: Any
    cache: Any
    cache_budget_evicted: Any
    cache_budget_full: Any
    cache_write_failures: Any
    db_operation_duration: Any
    identity_ledger_refreshes: Any
    nlq_requests: Any
    sync_duration: Any


# Built on first use, after `setup_telemetry` has installed the real provider. Tests reset
# this to rebuild against an in-memory reader.
_instruments: _Instruments | None = None


# Per logical cache: when its last cache-write warning was logged (monotonic seconds) and
# how many failures have been counted since without a log line of their own.
_write_failure_log: dict[str, tuple[float, int]] = {}


def _build_instruments() -> _Instruments:
    """Create every instrument from one meter."""
    meter = get_meter(METER_NAME)
    return _Instruments(
        activity_events=meter.create_counter(
            "groovemap.api.activity_events",
            unit="{event}",
            description="First-party activity rows written, by event type",
        ),
        activity_failures=meter.create_counter(
            "groovemap.api.activity_failures",
            unit="{event}",
            description="First-party activity rows not written, by outcome",
        ),
        cache=meter.create_counter(
            "groovemap.api.cache",
            unit="{event}",
            description="Valkey cache-aside lookups by logical cache and outcome",
        ),
        cache_budget_evicted=meter.create_counter(
            "groovemap.api.cache.budget_evictions",
            unit="{event}",
            description="Cache entries removed so a costlier result could take their slot in a full key budget",
        ),
        cache_budget_full=meter.create_counter(
            "groovemap.api.cache.budget_full",
            unit="{event}",
            description="Cache writes skipped because the logical cache already holds its key budget",
        ),
        cache_write_failures=meter.create_counter(
            "groovemap.api.cache.write_failures",
            unit="{event}",
            description="Valkey cache writes that failed, by logical cache and error type",
        ),
        db_operation_duration=meter.create_histogram(
            "db.client.operation.duration",
            unit="s",
            description="Duration of a database client operation",
            explicit_bucket_boundaries_advisory=list(DB_OPERATION_DURATION_BUCKETS),
        ),
        identity_ledger_refreshes=meter.create_counter(
            "groovemap.api.identity_ledger.refreshes",
            unit="{refresh}",
            description="Identity ledger view refreshes by trigger and outcome; a failed one is an alert",
        ),
        nlq_requests=meter.create_counter(
            "groovemap.api.nlq.requests",
            unit="{request}",
            description="Natural-language query requests by outcome",
        ),
        sync_duration=meter.create_histogram(
            "groovemap.api.sync.duration",
            unit="s",
            description="Duration of a full Discogs collection and wantlist sync",
        ),
    )


def instruments() -> _Instruments:
    """Return the service's instruments, building them on first use."""
    global _instruments

    if _instruments is None:
        _instruments = _build_instruments()
    return _instruments


def reset_instruments() -> None:
    """Drop the cached instruments so the next record rebinds to the current provider.

    Needed only by tests, which install an in-memory reader after import time.
    """
    global _instruments

    _instruments = None
    _write_failure_log.clear()


# The domain span the current task is inside. Holding it here, rather than reading whatever
# span happens to be current, is what keeps `outcome` off the surrounding HTTP server span:
# only a block that actually opened `api.nlq` or `api.sync` can be stamped with an outcome.
_domain_span: ContextVar[Any] = ContextVar("api_domain_span", default=None)


def _fail_span(span: Any, exc: BaseException) -> None:
    """Fail a span with `error.type` only — never a message, never a stack trace."""
    try:
        from opentelemetry.trace import Status, StatusCode  # noqa: PLC0415

        span.set_attribute("error.type", type(exc).__name__)
        span.set_status(Status(StatusCode.ERROR))
    except Exception:
        logger.debug("⚠️ Could not mark the domain span as failed", span=span)


@contextmanager
def api_span(name: str) -> Iterator[Any]:
    """Open one catalog-api domain root span and yield it.

    The ``outcome`` attribute is written by whichever ``record_*`` call reports the outcome
    inside the block, so the span and its metric can never disagree about how the operation
    ended. An exception leaving the block fails the span; before ``setup_telemetry`` and with
    tracing off the whole thing is a no-op span from the library's no-op provider.

    Only :class:`Exception` fails the span. Cancellation and a closed generator are how a
    shutdown and a disconnected streaming client arrive here, and neither is a failure of the
    operation — the terminal outcome the ``record_*`` call already stamped says what happened.
    """
    with get_tracer(TRACER_NAME).start_as_current_span(name, record_exception=False, set_status_on_exception=False) as span:
        enclosing = _domain_span.get()
        _domain_span.set(span)
        try:
            yield span
        except Exception as exc:
            _fail_span(span, exc)
            raise
        finally:
            _domain_span.set(enclosing)


def _record_outcome(outcome: str) -> None:
    """Stamp an outcome on the domain span the caller is inside, if there is one."""
    span = _domain_span.get()
    if span is not None:
        span.set_attribute(OUTCOME_ATTRIBUTE, outcome)


def record_activity_event(event_type: str) -> None:
    """Count one activity row written, attributed by event type only.

    ``event_type`` is the closed version 1 vocabulary plus
    :data:`IMPRESSION_EVENT_LABEL`, so the attribute stays low-cardinality by
    construction. The write itself is what the counter reports; nothing about who it
    belonged to reaches the metric.
    """
    instruments().activity_events.add(1, {"event_type": event_type})


def record_activity_failure(outcome: str) -> None:
    """Count one activity row that was not written, attributed by outcome only."""
    instruments().activity_failures.add(1, {OUTCOME_ATTRIBUTE: outcome})


def record_cache(cache: str, *, hit: bool) -> None:
    """Count one cache-aside lookup against a named Valkey cache."""
    instruments().cache.add(1, {"outcome": CACHE_HIT if hit else CACHE_MISS, "cache": cache})


def record_cache_write_failure(cache: str, exc: BaseException) -> None:
    """Make one failed best-effort cache write visible without failing the request.

    Always counts the failure under ``cache`` and the exception class, then logs a warning
    for it unless this cache already logged one within
    :data:`WRITE_FAILURE_LOG_INTERVAL_SECONDS`; the next warning reports how many failures
    were folded into the quiet period. ``exc`` contributes only its class name, never its
    message, which can carry a key or a connection string.
    """
    error_type = type(exc).__name__
    instruments().cache_write_failures.add(1, {"cache": cache, "error.type": error_type})

    now = time.monotonic()
    last, suppressed = _write_failure_log.get(cache, (None, 0))
    if last is not None and now - last < WRITE_FAILURE_LOG_INTERVAL_SECONDS:
        _write_failure_log[cache] = (last, suppressed + 1)
        return
    _write_failure_log[cache] = (now, 0)
    logger.warning("⚠️ Cache write failed", cache=cache, error_type=error_type, suppressed=suppressed)


def record_cache_budget_evicted(cache: str) -> None:
    """Count one entry removed from ``cache`` so a costlier one could take its slot (a state of the cache, not a failure)."""
    instruments().cache_budget_evicted.add(1, {"cache": cache})


def record_cache_budget_full(cache: str) -> None:
    """Count one write skipped because ``cache`` holds its whole key budget.

    This is a state of the cache, not a failure of Valkey, so it is only counted: no warning, and
    never under ``cache.write_failures``.
    """
    instruments().cache_budget_full.add(1, {"cache": cache})


def record_identity_ledger_refresh(trigger: str, outcome: str) -> None:
    """Count one refresh of the precomputed identity ledger, by what started it and how it ended."""
    instruments().identity_ledger_refreshes.add(1, {"trigger": trigger, OUTCOME_ATTRIBUTE: outcome})


def record_nlq_request(outcome: str) -> None:
    """Count one natural-language query request, and stamp its `api.nlq` span."""
    instruments().nlq_requests.add(1, {"outcome": outcome})
    _record_outcome(outcome)


def record_sync_duration(seconds: float, outcome: str) -> None:
    """Record how long a full Discogs sync ran, and stamp its `api.sync` span."""
    instruments().sync_duration.record(seconds, {"outcome": outcome})
    _record_outcome(outcome)


def record_valkey_operation(operation: str, seconds: float, error_type: str | None = None) -> None:
    """Record one Valkey command as `db.client.operation.duration`."""
    attributes: dict[str, str] = {"db.system.name": VALKEY_SYSTEM, "db.operation.name": operation}
    if error_type is not None:
        attributes["error.type"] = error_type
    instruments().db_operation_duration.record(seconds, attributes)


def record_neo4j_query(query: str, seconds: float, error_type: str | None = None) -> None:
    """Record one named Cypher statement as `db.client.operation.duration`.

    ``query`` is the code name of the query function that issued the statement, so the
    attribute set is fixed by the code and never carries a parameter value or the Cypher text.
    """
    attributes: dict[str, str] = {
        "db.system.name": NEO4J_SYSTEM,
        "db.operation.name": NEO4J_OPERATION,
        "db.query.summary": query,
    }
    if error_type is not None:
        attributes["error.type"] = error_type
    instruments().db_operation_duration.record(seconds, attributes)


async def cache_get(valkey: Any, key: str, *, cache: str) -> Any:
    """Read one cache-aside key and count the hit or the miss.

    Returns whatever the client returns, so a caller keeps its own deserialization and its
    own error handling: a failing read counts as a miss and the exception is re-raised for
    the caller's existing ``except`` block to swallow.
    """
    if valkey is None:
        return None
    try:
        value = await valkey.get(key)
    except Exception:
        record_cache(cache, hit=False)
        raise
    record_cache(cache, hit=value is not None)
    return value


async def _timed_valkey_call(operation: str, awaitable: Awaitable[Any]) -> Any:
    """Await one Valkey command, recording its duration and any error type."""
    start = time.perf_counter()
    try:
        result = await awaitable
    except Exception as exc:
        record_valkey_operation(operation, time.perf_counter() - start, type(exc).__name__)
        raise
    record_valkey_operation(operation, time.perf_counter() - start)
    return result


class _InstrumentedValkey:
    """Transparent proxy that times every Valkey command the service issues.

    Valkey is the one backing store catalog-api reaches without a `groovemap-runtime`
    resilient wrapper, so `db.client.operation.duration` has to come from somewhere. Wrapping
    the single client the service builds records every call site at once, including the ones
    inside third-party code, instead of asking each caller to remember.

    Commands that return a coroutine are timed; everything else (attributes, pipelines,
    connection lifecycle) is passed straight through untouched.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        if name.startswith("_") or name in _UNTIMED_VALKEY_METHODS or not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            result = attribute(*args, **kwargs)
            # A command is a coroutine function, so the call itself does no work and the
            # timer belongs around the await. The test is deliberately `iscoroutine` and not
            # "is awaitable": `pipeline()` returns an awaitable Pipeline that callers use as
            # an async context manager, and wrapping that would break `async with`.
            if inspect.iscoroutine(result):
                return _timed_valkey_call(name, result)
            return result

        # Cache the wrapper on the instance so later lookups skip __getattr__ entirely.
        self.__dict__[name] = call
        return call


def instrument_valkey(client: aiovalkey.Valkey) -> aiovalkey.Valkey:
    """Wrap a Valkey client so its commands report `db.client.operation.duration`.

    The returned proxy forwards every attribute to the client, so it stands in for it
    everywhere the real client is used. It is typed as the client it wraps because that is
    what every caller sees; the cast is the one place that fact is asserted.
    """
    return cast("aiovalkey.Valkey", _InstrumentedValkey(client))


def timer() -> Callable[[], float]:
    """Start a monotonic timer; the returned callable gives elapsed seconds."""
    start = time.perf_counter()

    def elapsed() -> float:
        return time.perf_counter() - start

    return elapsed
