# catalog-api database resilience

This document covers failure behavior implemented by `catalog-api`. Database lifecycle,
maintenance windows, restart procedures, and failure injection belong to
[`deployment`](https://github.com/groovemap-music/deployment).

```mermaid
stateDiagram-v2
    [*] --> Starting
    Starting --> Serving: configuration valid and PostgreSQL pool initialized
    Starting --> StartupFailed: configuration or PostgreSQL initialization fails
    Serving --> RequestFailure: a downstream operation fails
    RequestFailure --> Serving: a later operation succeeds
    Serving --> Stopped: lifespan shutdown closes owned resources
```

## Required startup dependencies

The API initializes its PostgreSQL pool and constructs Valkey and Neo4j clients during lifespan
startup. Missing required configuration or PostgreSQL initialization failure prevents application
traffic. Valkey and Neo4j failures are surfaced when their operations run. Connection construction
and retry primitives come from the pinned shared runtime in
[`python-libraries`](https://github.com/groovemap-music/python-libraries).

- PostgreSQL stores users, tokens, audit records, sync and extraction history, and relational
  catalog data.
- Neo4j serves graph exploration, recommendations, credits, and relationship queries.
- Valkey stores short-lived OAuth state, revocations, snapshots, sync locks and cooldowns, and
  caches. Per-route request rate limits are held in each process's memory, not in Valkey.

The authoritative PostgreSQL and Neo4j definitions are owned by
[`database-schema`](https://github.com/groovemap-music/database-schema). `catalog-api` must not
create or mutate infrastructure schema during ordinary startup.

## Request failure behavior

| Dependency | API behavior |
| --- | --- |
| PostgreSQL | Database exceptions become bounded request failures; pooled connections are recycled by the shared runtime |
| Neo4j | Sessions use the resilient driver and explicit per-query timeouts for expensive paths |
| Valkey | Cache operations degrade to database work where safe; security state that cannot safely degrade fails closed |
| `analytics-engine` | `/api/insights/*` proxy requests return 503 when the service is unavailable |
| `discogs-ingestion` | The retained administrative trigger/tracker records a terminal failure when its configured endpoint cannot be reached |
| `musicbrainz-ingestion` | Not called by Catalog API; missing or stale loaded data remains visible through ordinary query/analysis results |
| RabbitMQ (AMQP) | A purge that cannot reach the broker answers 502 without stopping request serving |

Analytics computation is owned by
[`analytics-engine`](https://github.com/groovemap-music/analytics-engine), and ingestion execution is
owned independently by [`discogs-ingestion`](https://github.com/groovemap-music/discogs-ingestion)
and [`musicbrainz-ingestion`](https://github.com/groovemap-music/musicbrainz-ingestion), as
specified by ADR 0005. This repository owns only its HTTP contracts, the retained Discogs trigger
wire, and error translation; it does not coordinate the two producers.

## Data-loss boundaries

User synchronization invalidates caches only after durable writes succeed. OAuth state and JWT
revocation remain TTL-bound in Valkey. Authentication and authorization paths must never treat an
unknown dependency result as successful.

## Health and observability

`GET /health` is served on the application and dedicated health ports. It reports the API's own
dependency state; it is not a fleet-level status page. A `dependencies` object gives each backing
service a reading (`up`, `down` or `not_configured`, with `checked_at`, `latency_ms` and, when down,
`error`: `timeout` or the error type, never its message). Each probe (`SELECT 1`, `RETURN 1`,
`PING`) is bounded by a 2 s timeout, and readings are cached for 5 s and shared by concurrent
callers, so health checks cannot pile load onto a struggling dependency. With a separate
catalog-cache Valkey, it is reported as `valkey_cache`.

| `status` | when | HTTP |
|---|---|---|
| `healthy` | every configured dependency answered | 200 |
| `degraded` | PostgreSQL answered, Neo4j or Valkey did not | 200 |
| `unhealthy` | PostgreSQL did not answer | 503 |
| `starting` | the database pool is not open yet | 503 on the health port |

`degraded` stays 200 on purpose. Deployment's compose healthcheck reads `:8005/health`, and the
`operations-console`, `graph-explorer` and `analytics-engine` containers start only once `api` is
`service_healthy`. Marking the API unhealthy for a graph or cache outage would hold those services back and restart nothing that
could help. The status and the per-dependency detail still show the outage to the operations
console and to anyone reading the body. Without PostgreSQL the API can serve nothing (sign-in,
accounts, search and the catalog all read it), so that is `unhealthy`.

A request that fails because a dependency is unreachable answers `503` with
`{"detail": "A service this request needs is temporarily unavailable; please try again shortly"}`
and `Retry-After: 30`, never the error text (`api/dependency_errors.py`). That covers Neo4j
connection loss, Valkey being unreachable, timing out, full or read-only, and PostgreSQL connection
loss or a pool that cannot connect. Other errors stay 500.

**Frozen graph store.** A Neo4j that accepts connections and never answers would hold a request for
over a minute. The API probes it every second (`RETURN 1`, 2 s limit, `api/neo4j_gate.py`). Two probe
timeouts in a row, or one refused or dropped connection, shut a gate: graph requests then answer the
`503` above at once, and a warning with `alert=neo4j_gate_shut` is logged once. A frozen store shuts the
gate in about 5 s. A probe timeout while all 50 Bolt connections are lent out and sessions are still
completing counts as busy, not down. The probe keeps running while the gate is shut, so the first
answer reopens it without a restart. If the driver's own circuit breaker is open (30 s recovery
timeout, plus its 5 s reconnect cooldown), recovery takes up to about 35 s after the store is back. Sign-in checks the new token against the
same revocation lookup every request makes before returning it. With Valkey unreachable, sign-in
is therefore a 503 and issues no token, instead of a 200 with a token that every later request
rejects. Request, database, and cache timings are
pushed as OpenTelemetry metrics (see the
[configuration guide](configuration.md#opentelemetry-metrics-and-traces)); catalog-api keeps no
metric history of its own. Administrative endpoints expose its sync, storage, and extraction
records, while visualization and operator workflow belong to
[`operations-console`](https://github.com/groovemap-music/operations-console).

Connection events use the repository [logging conventions](logging-guide.md). They must not
include credentials, connection strings, tokens, or secret-file contents.

## Validation

Default tests use fakes and mocks and must not connect to live PostgreSQL, Neo4j, Valkey, RabbitMQ,
Discogs, Anthropic, or Resend services. Test production-like outage and recovery behavior only in
an isolated environment provided by `deployment`.

For schema compatibility, validate the exact promoted `database-schema` image. For graph and SQL
data-production failures, follow the runbooks in the responsible repositories:

- [`discogs-graph-enricher`](https://github.com/groovemap-music/discogs-graph-enricher)
- [`discogs-sql-loader`](https://github.com/groovemap-music/discogs-sql-loader)
- [`musicbrainz-graph-enricher`](https://github.com/groovemap-music/musicbrainz-graph-enricher)
- [`musicbrainz-sql-loader`](https://github.com/groovemap-music/musicbrainz-sql-loader)
