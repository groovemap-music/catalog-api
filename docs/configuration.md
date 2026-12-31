# catalog-api configuration

This reference covers only configuration read by the `catalog-api` repository. The
[`deployment` repository](https://github.com/groovemap-music/deployment) owns Compose wiring,
production secret creation, service discovery, and cross-service defaults.

```mermaid
flowchart LR
    Environment[Environment variables] --> APIConfig[ApiConfig]
    Environment --> NLQConfig[NLQConfig]
    Environment --> Analysis[Extraction-analysis roots]
    SecretFiles[NAME_FILE secret files] --> Resolver[Shared secret resolver]
    Resolver --> APIConfig
    Resolver --> NLQConfig
    APIConfig --> API[catalog-api lifespan]
    NLQConfig --> API
    Analysis --> API
```

## Required settings

The API fails fast when any required value is missing.

| Variable | Purpose |
| --- | --- |
| `POSTGRES_HOST` | PostgreSQL host or `host:port` |
| `POSTGRES_USERNAME` | PostgreSQL login |
| `POSTGRES_PASSWORD` | PostgreSQL password |
| `POSTGRES_DATABASE` | PostgreSQL database |
| `JWT_SECRET_KEY` | HS256 signing secret. At least 32 bytes; the service refuses to start with a shorter one or with the placeholder from this page. Generate one with `python -c 'import secrets; print(secrets.token_hex(32))'` |
| `NEO4J_HOST` | Neo4j host or full Bolt URI |
| `NEO4J_USERNAME` | Neo4j login |
| `NEO4J_PASSWORD` | Neo4j password |

Every secret read through the shared runtime also accepts a file path named `<NAME>_FILE`.
For example, set `POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password` instead of putting the
password in the environment. Do not set both forms to conflicting values.

## Connections and pools

| Variable | Default | Purpose |
| --- | --- | --- |
| `POSTGRES_PORT` | `5432` | PostgreSQL port when it is not embedded in `POSTGRES_HOST` |
| `POSTGRES_POOL_MIN_SIZE` | `2` | Minimum API pool size |
| `POSTGRES_POOL_MAX_SIZE` | `8` | Maximum API pool size |
| `SEARCH_STATEMENT_TIMEOUT_SECONDS` | `20` | Per-statement timeout for `/api/search`; a cancelled search answers 504 |
| `SEARCH_QUEUE_TIMEOUT_SECONDS` | `5` | How long a search statement waits for a slot before `/api/search` answers 503 with `Retry-After`. Searches share the pool size minus 2 slots, so login and token routes always have connections |
| `NEO4J_PORT` | `7687` | Bolt port used when `NEO4J_HOST` is a bare host; ignored for a full URI |
| `NEO4J_TLS_ENABLED` | `false` | Enable Bolt TLS for a host without a TLS URI scheme |
| `NEO4J_TLS_VERIFY` | `true` | Verify the Bolt certificate when TLS is enabled |
| `VALKEY_HOST` | `localhost` | Valkey hostname; supply a host, not a URL |
| `VALKEY_PORT` | `6379` | Valkey port |
| `VALKEY_PASSWORD` | unset | Optional plain password; empty disables authentication when no nonempty password-file path is set |
| `VALKEY_PASSWORD_FILE` | unset | Nonempty file path takes precedence over the plain password; unreadable files fail closed |
| `VALKEY_TLS` | `false` | Enable TLS. Accepts only `true/1/yes/on` or `false/0/no/off`; any other value fails at startup |
| `VALKEY_TLS_CA_FILE` | unset | PEM CA bundle that signs the Valkey server certificate; unset trusts the system CAs. The file must exist |
| `VALKEY_TLS_CERT_FILE` | unset | Client certificate for mutual TLS; must be set together with `VALKEY_TLS_KEY_FILE`. The file must exist |
| `VALKEY_TLS_KEY_FILE` | unset | Private key for `VALKEY_TLS_CERT_FILE`; must be set together with it. The file must exist |
| `VALKEY_TLS_VERIFY_HOSTNAME` | `true` | Check that the server certificate matches `VALKEY_HOST`. Accepts the same boolean forms as `VALKEY_TLS`; `false` still verifies the certificate chain and logs a warning |

The API uses valkey-py with its libvalkey parser and constructs a `valkey://` URL from
these component settings and `VALKEY_DB` (`common.config.get_valkey_url()`). Passwords are
percent-quoted and never printed in the startup log; that log reports the host only.

With `VALKEY_TLS=true` the URL scheme becomes `valkeys://` and carries the verification settings as
`ssl_*` query parameters, so the client verifies the server certificate (`ssl_cert_reqs=required`)
and, unless `VALKEY_TLS_VERIFY_HOSTNAME=false`, the hostname too. The plaintext URL is unchanged when
`VALKEY_TLS` is unset. Set `VALKEY_TLS_CA_FILE` when Valkey uses a private CA; use the
`VALKEY_TLS_CERT_FILE` and `VALKEY_TLS_KEY_FILE` pair only when Valkey requires client certificates.

### Valkey database, key namespace and upgrading an existing stack

| Variable | Default | Purpose |
| --- | --- | --- |
| `VALKEY_DB` | `0` | Valkey database index (`0..255`); anything else fails at startup |
| `VALKEY_KEY_PREFIX` | `groovemap:` | Namespace for every key the API writes, reads, deletes or scans. Empty disables it. Letters, digits and `_-.:` only |
| `CATALOG_CACHE_VALKEY_HOST` | unset | Host of a second, evicting Valkey (`allkeys-lru`) for catalog caches, as deployment's `docker-compose.cache-isolation.yml` runs it. Unset keeps every key on `VALKEY_HOST`, exactly as before. Password, TLS settings, database and key prefix are `VALKEY_*`'s |
| `CATALOG_CACHE_VALKEY_PORT` | `6379` | Port of that instance |
| `VALKEY_LEGACY_KEYS` | `read` | How keys written before namespacing are treated: `off`, `read` or `migrate` (below) |
| `VALKEY_LEGACY_WINDOW_SECONDS` | `86400` | Minimum time, from the first upgraded start, that `read`/`migrate` consult unprefixed deny keys; raised automatically to cover the longest revocable token lifetime |

Every key is built with `valkey_key()` and every SCAN glob with `valkey_pattern()`, so the API can
share a Valkey with other applications: it never lists, counts or deletes keys outside its
namespace. `tests/test_valkey_key_guard.py` fails if a key literal reaches the client without
those helpers. The admin storage report counts only keys inside the namespace (the keyspace total
it also shows is the whole database).

The key families are `revoked:jti:*`, `password_changed:*`, `2fa_challenge:*`,
`discogs:oauth:state:*`, `reset:*`, `snapshot:*`, `sync:lock:*`, `sync:cooldown:*` and the response
caches (`recommend:*`, `search:*`, `nlq:*`, `explore:*`, `trends:*`, `network:*`, `credits:*`,
`label-dna:*`, `label-similar:*`, and the data-completeness cache), each now stored as `<prefix><name>`. Rate limits are
held in process memory and use no Valkey keys.

**Upgrading a stack that ran before namespacing.** The long-lived keys exist unprefixed, and on a
shared Valkey an unprefixed key may belong to another application. Legacy access is therefore split
by what a foreign key could do:

- **Deny-direction checks fall back to the legacy key by default**: `revoked:jti:{jti}` (the jti
  comes from a signed JWT) and `password_changed:{user id from the token}`. A hit can only make
  access stricter, and a missing key fails open, so without the fallback an upgraded dedicated
  stack would accept logged-out tokens and pre-password-change sessions again.
- **Positive-authorization lookups keyed by a requester-supplied value are never read from a legacy
  key**: `reset:{token}`, `snapshot:{token}`, `2fa_challenge:{jti}`, `discogs:oauth:state:{state}`.
  Another application with the same key names must not be able to satisfy them. They are
  short-lived (2FA challenge 5 minutes, OAuth state 10 minutes, reset token 15 minutes), so after
  an upgrade the user requests a new one; unfinished snapshot links saved before the upgrade
  (up to 28 days old) stop resolving unless `migrate` is used.

`VALKEY_LEGACY_KEYS`:

- `off`: never touch an unprefixed key.
- `read` (default): the deny-direction fallback above, as point lookups only (never a scan), for a
  window that opens when the first upgraded process records a marker
  (`<prefix>legacy-keys:cutover`, `SET NX`) and closes after the **effective window**:
  `max(VALKEY_LEGACY_WINDOW_SECONDS, longest revocable token lifetime + 300 s)`. A legacy
  revocation must outlive the token it revokes, so the window cannot be shorter than that lifetime.
  The tokens revoked by `jti` are user JWTs (`JWT_EXPIRE_MINUTES`, default 30), admin JWTs
  (fixed 30 minutes) and any revocation written without an `exp` (3600 s); a 2FA challenge token is
  not revoked through Valkey and app tokens are revoked in PostgreSQL. The effective value is
  logged at startup (`window_seconds`). If the marker cannot be read the window stays open. Nothing unprefixed is ever written, scanned or deleted.
- `migrate`: explicit opt-in for a **dedicated** Valkey. It does what `read` does, plus a **one-time**
  migration at the upgrade that scans only the exact legacy patterns (`revoked:jti:*`, `password_changed:*`,
  `2fa_challenge:*`, `discogs:oauth:state:*`, `reset:*`, `snapshot:*`, each with an id-shaped
  remainder), copies each key to its prefixed name with its remaining TTL (`SET NX PX`), then
  deletes the legacy copy, so a `noeviction` instance is left with no orphans. Migrated keys are
  then read from their prefixed names. It is idempotent, never overwrites a newer prefixed value,
  skips keys without a TTL and keys whose copy is rejected (logged and counted), and never uses
  `FLUSH*` or `CONFIG SET`. Response caches are not migrated; they expire within 24 hours.

The migration runs only while the cutover marker is inside the effective window and until one run
has finished with no failures, which is recorded as `<prefix>legacy-keys:migrated`. Every later
start imports nothing, so an unprefixed `reset:*`, `snapshot:*`, `2fa_challenge:*` or OAuth-state key
written afterwards (for example by another application) is never imported as ours. A run that
fails is retried at the next start while the window is open. Set `migrate` at the upgrade itself:
enabling it after the window has passed imports nothing.

Every legacy name is checked against these shapes before it is read, copied or deleted.

**Account erasure and legacy keys.** Erasure always deletes the namespaced per-user keys and checks
they are gone. It deletes unprefixed per-user keys (`snapshot:usercount:{id}`, `sync:lock:{id}`,
`sync:cooldown:{id}`, `recommend:enhanced:{id}`, `recommend:explore:{id}:*`) only under
`VALKEY_LEGACY_KEYS=migrate`, because without that opt-in the Valkey may be shared and an
unprefixed key may be another application's. A dedicated stack that never opts in keeps its legacy
copies only until their TTL: sync lock 30 seconds, sync cooldown 60 seconds, the recommendation
caches at most 24 hours, and the snapshot quota counter at most `SNAPSHOT_TTL_DAYS` (28 days).
A stack that must erase within that bound sets `migrate` for the upgrade (the counter then moves to
a prefixed key that erasure covers; the short-lived caches either expire or are swept by erasure
while it stays on). Choosing the opt-in over deleting by default is deliberate: a missed 24-hour
cache entry is a bounded gap, while deleting a foreign application's key is not recoverable.
`VALKEY_KEY_PREFIX=` (empty) keeps the old key names and turns all of this off.

## PostgreSQL pooling and role privileges

**PgBouncer must run in session pool mode** (or the API must connect to PostgreSQL directly).
`api/reattach_trigger.py` takes a session-level `pg_try_advisory_lock` so exactly one replica runs
the automatic re-attachment and releases it with `pg_advisory_unlock` on the same connection. In
transaction pooling the lock and the unlock can land on different server connections: the lock is
then held by a backend that is returned to the pool and is never released, or is "released" on
a session that does not hold it, so the trigger either never runs again or runs on several
replicas. The transaction-level locks (`pg_advisory_xact_lock` in `api/ledger_refresh.py`) are
released with their transaction and are safe under any pool mode.

**Runtime role privileges.** The API needs no superuser, `CREATEROLE` or `CREATEDB`. It needs:

| Need | Why |
| --- | --- |
| `CONNECT` on the database; `USAGE` on the schemas it queries | Everything |
| `SELECT`, `INSERT`, `UPDATE`, `DELETE` on the application tables | Auth, sync, activity, identity, admin audit |
| Ownership of the four identity-ledger materialized views, or `MAINTAIN` on them (PostgreSQL 17+) | `REFRESH MATERIALIZED VIEW` inside `public.identity_ledger_refresh()` (`SECURITY INVOKER`) |
| `SELECT`, `INSERT`, `UPDATE` on `identity_ledger_refresh_state` | The refresh upserts its watermark and `ON CONFLICT DO UPDATE` reads the row |
| `EXECUTE` on `public.identity_ledger_refresh` | Granted to `PUBLIC` by default |
| Nothing extra for advisory locks | `pg_try_advisory_lock` and `pg_advisory_xact_lock` need no privilege |
| Nothing extra for `pg_stat_user_tables` | The ledger poll sums `n_tup_ins + n_tup_upd + n_tup_del`; those counters are readable by every role |

The simplest correct setup is the database-schema repository's least-privilege provisioning (the
runtime role owns the database), which `deployment` uses as the one login that owns `public`.

`DB_PROFILING=true` (with debug logging) logs `EXPLAIN (ANALYZE, BUFFERS, VERBOSE)` for `SELECT`
statements; it needs no extra privilege beyond the `SELECT` the statement already requires, and it
does **not** read `pg_stat_statements`, so that extension and the `pg_read_all_stats` /
`pg_monitor` roles are not needed. Note that `EXPLAIN ANALYZE` runs the query a second time.

What was verified: the code was searched for `SUPERUSER`-only operations (`CREATE EXTENSION`,
`CREATE ROLE`, `ALTER SYSTEM`, `pg_terminate_backend`, `pg_stat_statements`, `pg_stat_activity`) and
the API issues none of them at runtime. `just test-integration` now creates an unprivileged
`catalog_runtime` role (`NOSUPERUSER NOCREATEDB NOCREATEROLE`, owner of the database), asserts it
is unprivileged, and runs the whole real-PostgreSQL integration suite as that role, including the
advisory-lock, ledger-refresh and re-attachment tests. The grants in the table above for a
role that does not own the database are taken from database-schema's own integration suite, which
shows that grant set is sufficient; they are not exercised by this repository's tests.

Use `neo4j+s://...` in `NEO4J_HOST` for a managed Neo4j endpoint that already expresses its
TLS policy. Deployment-specific certificate and network guidance belongs in `deployment`.

## Authentication and public URLs

| Variable | Default | Purpose |
| --- | --- | --- |
| `JWT_ALGORITHM` | `HS256` | Only `HS256` is accepted |
| `JWT_EXPIRE_MINUTES` | `30` | Access-token lifetime |
| `DISCOGS_USER_AGENT` | `GrooveMap-catalog-api/1.0 +https://github.com/groovemap-music/catalog-api` | Discogs request identity |
| `DISCOGS_OAUTH_CALLBACK_URL` | unset | Registered public Discogs callback; unset retains the OOB flow |
| `APP_BASE_URL` | `http://localhost:8006` | Public browser origin used in email links |
| `CORS_ORIGINS` | unset | Comma-separated allowed origins; unset allows only the local development origins `http://localhost:3000` and `http://localhost:8003` |
| `ENCRYPTION_MASTER_KEY` | unset | URL-safe base64 of exactly 32 bytes; HKDF input for OAuth and TOTP encryption. Required to link Discogs, run `catalog-setup --set` or enable two-factor sign-in. A malformed value stops the start |

### Before upgrading: signing secret and encryption key

- `JWT_SECRET_KEY` must be at least 32 bytes, and must not be the placeholder shown in the example below.
  The service refuses to start otherwise; the message names the setting and never prints the value.
  Generate one with `python -c 'import secrets; print(secrets.token_hex(32))'` (64 hex characters). Changing it
  signs every user and administrator out. The development value in the deployment base compose file is long
  enough to start, and is logged as a warning at every start: replace it for anything but a throwaway stack.
- `ENCRYPTION_MASTER_KEY` is no longer optional for Discogs. Without it the service still starts and warns
  once, but linking a Discogs account (`/api/oauth/authorize/discogs`, `/api/oauth/verify/discogs`) answers
  503 naming the variable, and `catalog-setup --set` refuses; nothing is stored in clear text. Generate a key with
  `python -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'`. A value that is not
  URL-safe base64 of 32 bytes stops the start; it never falls back to clear text.
- Values an earlier release stored in clear (users' Discogs tokens and secrets, the app's consumer key and
  secret) keep working with or without a key. At the first start with a key set, the service encrypts them in
  place (idempotent: values already encrypted are left alone, and a log line says how many were rewritten).
  Without a key they stay readable and an existing link keeps working, but they stay in clear text.
  Keep the key: values encrypted with it cannot be read without it, and the service then refuses to use them.
- 422 answers no longer carry the submitted value (`input`); `loc`, `msg` and `type` remain.

`APP_BASE_URL` is a user-facing origin, not an internal API address. Set it to the real HTTPS
origin in production so password-reset links do not point at localhost.

## Repository integrations

| Variable | Default | Purpose |
| --- | --- | --- |
| `INSIGHTS_INTERNAL_SECRET` | unset | Shared secret for the internal Analytics router; unset fails closed |
| `INSIGHTS_BASE_URL` | `http://insights:8008` | Base URL of the analytics-engine that `/api/insights/*` requests are proxied to; a trailing slash is ignored |
| `REGISTRATION_ENABLED` | `false` | Allow `POST /api/auth/register` to create accounts; off answers `403` and creates nothing (see below) |
| `RESEND_API_KEY` | unset | Transactional-email API key; without it password-reset email is off (see below) |
| `RESEND_SENDER_EMAIL` | `noreply@groovemap.music` | Transactional-email sender |
| `RESEND_SENDER_NAME` | `GrooveMap` | Transactional-email display name |
| `EXTRACTOR_DISCOGS_HOST` | `EXTRACTOR_HOST` or `extractor-discogs` | Host of the Discogs producer's trigger and health endpoints |
| `EXTRACTOR_DISCOGS_HEALTH_PORT` | `EXTRACTOR_HEALTH_PORT` or `8000` | Port of the Discogs producer's trigger and health endpoints |
| `EXTRACTOR_MUSICBRAINZ_HOST` | `extractor-musicbrainz` | Host of the MusicBrainz producer's trigger and health endpoints |
| `EXTRACTOR_MUSICBRAINZ_HEALTH_PORT` | `8000` | Port of the MusicBrainz producer's trigger and health endpoints |
| `EXTRACTOR_DISCOGS_TRIGGER_TOKEN` | unset | Bearer token sent to the Discogs producer's `POST /trigger`; must equal its `TRIGGER_TOKEN`. `EXTRACTOR_DISCOGS_TRIGGER_TOKEN_FILE` reads it from a file. Unset sends no header |
| `EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN` | unset | Same for the MusicBrainz producer; `EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN_FILE` reads it from a file |
| `EXTRACTOR_HOST` | unset | Deprecated Discogs fallback for `EXTRACTOR_DISCOGS_HOST`; remove after one release |
| `EXTRACTOR_HEALTH_PORT` | unset | Deprecated Discogs fallback for `EXTRACTOR_DISCOGS_HEALTH_PORT`; remove after one release |
| `DISCOGS_DATA_ROOT` | unset | Mounted Discogs validation-result root exposed by extraction-analysis routes |
| `MUSICBRAINZ_DATA_ROOT` | unset | Mounted MusicBrainz validation-result root exposed by extraction-analysis routes |
| `RABBITMQ_HOST` | `rabbitmq` | RabbitMQ AMQP host; used only for DLQ purge |
| `RABBITMQ_PORT` | `5672` | RabbitMQ AMQP port; used only for DLQ purge |
| `RABBITMQ_USERNAME` | `groovemap` | RabbitMQ AMQP login; used only for DLQ purge |
| `RABBITMQ_PASSWORD` | `groovemap` | RabbitMQ AMQP password; used only for DLQ purge |
| `IDENTITY_AUTO_REATTACH_ENABLED` | `false` | Run the catalog re-attachment then the `gm_id` projection after each completed Discogs extraction (see `api/README.md`) |
| `IDENTITY_AUTO_REATTACH_INTERVAL` | `300` | How often that watcher polls `loader_extraction_latch`, in seconds |
| `IDENTITY_LEDGER_REFRESH_ENABLED` | `false` | Refresh the Identity Ledger's precomputed views after loads, by polling the sources' write counts; re-attachment and backfill runs refresh inline either way (see `api/README.md`, "Keeping the Identity Ledger Fresh") |
| `IDENTITY_LEDGER_REFRESH_INTERVAL` | `300` | How often that poll runs, in seconds |
| `IDENTITY_LEDGER_REFRESH_QUIET` | `600` | Seconds the sources must stop changing before the poll refreshes |
| `IDENTITY_LEDGER_MAX_STALENESS` | `21600` | Seconds after the last refresh at which the poll refreshes changed sources even while writes continue |
| `EXPLORE_HUBS_REFRESH_ENABLED` | `true` | Compute `/api/recommend/explore` discoveries for hub genres, styles and labels in the background (see `docs/explore-discoveries.md`) |
| `EXPLORE_HUBS_REFRESH_INTERVAL` | `3600` | Seconds between checks for missing or changed hubs |
| `EXPLORE_HUBS_MAX_AGE` | `604800` | Seconds after which a hub is recomputed even if its release count did not change |
| `GENRE_TREE_REFRESH_ENABLED` | `true` | Rebuild the stored `/api/genre-tree` in the background; off means the route answers 503 until a tree is stored by another replica |
| `GENRE_TREE_REFRESH_INTERVAL` | `3600` | How often the refresh checks the genre counts (one 46-hit statement), in seconds |
| `GENRE_TREE_MAX_AGE` | `86400` | Seconds after which the tree is rebuilt even when the counts did not change |
| `ERASURE_RETRY_INTERVAL` | `300` | How often the always-on erasure retry runs the Neo4j and Valkey steps an erasure still owes, in seconds (see `docs/identity-and-activity.md`, "Partial cross-store failure") |
| `SIMILAR_ARTISTS_PRECOMPUTED_ENABLED` | `false` | Serve `/api/recommend/similar/artist/{id}` from the current release of the precomputed `artist_similar_artists` lists; the heuristic path serves whenever this is off or no list is usable (see `docs/similar-artists-precomputed.md`) |
| `SIMILAR_ARTISTS_FUSION_ALPHA` | `0.8` | Weight on the embedding cosine in `alpha * cosine + (1 - alpha) * heuristic`; `1.0` ranks by the precomputed list alone. Must be within 0 and 1 |

Registration is closed by default: with `REGISTRATION_ENABLED` unset or false,
`POST /api/auth/register` answers `403` ("Registration is disabled on this server") and creates no
account, because registration has no email verification and anyone who can reach the API would
otherwise get an account. Create the first account with `catalog-admin-setup` (see the admin
guide). Set `REGISTRATION_ENABLED=true` (`1`, `yes` and `on` also count) only for an install that
should accept public sign-ups.

Without `RESEND_API_KEY`, password-reset email is disabled: the API logs a startup warning
(`password_reset_email_unconfigured`), and `POST /api/auth/reset-request` answers `503` for every
email address instead of claiming a link was sent. The operator resets any account's password,
an ordinary user's or an operator's, with `catalog-admin-setup --reset-password <email>`. It keeps
the account's role, signs out every session and revokes every app token of the account, and needs
the API's `POSTGRES_*` and `VALKEY_*` settings (see the admin guide). Do not use `--email` for a
reset: it grants operator rights.


The internal Analytics secret and RabbitMQ credentials support their corresponding `_FILE`
forms. [`discogs-ingestion`](https://github.com/groovemap-music/discogs-ingestion) and
[`musicbrainz-ingestion`](https://github.com/groovemap-music/musicbrainz-ingestion) independently
own source acquisition and the result trees mounted at the two data roots. The administrative
extraction trigger dispatches by `source` to the per-source `EXTRACTOR_<SOURCE>_HOST` and
`EXTRACTOR_<SOURCE>_HEALTH_PORT` endpoints. The legacy `EXTRACTOR_HOST`/`EXTRACTOR_HEALTH_PORT`
pair is honored as the Discogs fallback for one release; it never affects MusicBrainz.

Current producers require `Authorization: Bearer <TRIGGER_TOKEN>` on `POST /trigger` and answer
`503` when they have no token. Set each source's `EXTRACTOR_<SOURCE>_TRIGGER_TOKEN` to that
producer's `TRIGGER_TOKEN`. With none set, no header is sent, so older producers keep working.
When a producer answers `401`/`403` or `503`, the run is recorded as failed and the API answers
`502` naming the setting to fix. The token is never logged or stored in the extraction history,
and the trigger request never follows redirects. Catalog
API does not schedule or coordinate ingestion.

## Snapshots, NLQ, and runtime

| Variable | Default | Purpose |
| --- | --- | --- |
| `SNAPSHOT_TTL_DAYS` | `28` | Snapshot lifetime |
| `SNAPSHOT_MAX_NODES` | `100` | Maximum nodes per snapshot |
| `SNAPSHOT_MAX_PAYLOAD_BYTES` | `65536` | Maximum serialized snapshot size |
| `SNAPSHOT_MAX_PER_USER` | `50` | Maximum retained snapshots per user |
| `NLQ_ENABLED` | `false` | Enable natural-language queries |
| `NLQ_API_KEY` | unset | Provider key; `NLQ_API_KEY_FILE` is supported |
| `NLQ_MODEL` | `claude-sonnet-5-5` | Provider model identifier |
| `NLQ_MAX_ITERATIONS` | `5` | Tool-loop limit |
| `NLQ_MAX_QUERY_LENGTH` | `500` | Input length limit |
| `NLQ_CACHE_TTL` | `3600` | NLQ cache lifetime in seconds |
| `NLQ_RATE_LIMIT` | `10/minute` | Query rate limit per signed-in user, else per client address; an unparsable value keeps the default |
| `NLQ_DAILY_QUERY_LIMIT` | `500` | Uncached queries that may reach the model per UTC day, across all workers and replicas (counted in Valkey); `0` turns the cap off, a malformed or negative value keeps the default |
| `NLQ_USER_DAILY_QUERY_LIMIT` | `50` | Uncached queries one signed-in user may run per UTC day, checked before `NLQ_DAILY_QUERY_LIMIT` so one account cannot spend everyone's day; `0` turns it off, a malformed or negative value keeps the default |
| `LOG_LEVEL` | `INFO` | API and server log level |
| `ENVIRONMENT` | `development` | Deployment name written as the `environment` field of every log record |
| `LOG_FILE` | `/logs/api.log` | Log file path; empty disables the file. An unwritable path falls back to console logging with one warning |
| `PROFILING_LOG_FILE` | `/logs/profiling.log` | Query-profiling log path; empty disables it. An unwritable path logs one warning and profiling output is dropped (no console fallback) |
| `LOG_FILE_MAX_BYTES` | `104857600` | Size in bytes at which the log file rolls over |
| `LOG_FILE_BACKUP_COUNT` | `5` | Number of rotated log file backups retained |
| `FORWARDED_ALLOW_IPS` | `172.20.0.0/16` | Trusted proxy addresses for Uvicorn |
| `GROOVEMAP_SOURCE_REVISION` | build revision | Exact source revision linked from OpenAPI metadata |

When NLQ is enabled and has a key, startup asks the Anthropic Models API about `NLQ_MODEL` and reads
its `lifecycle`:

- `active`: Ask stays on.
- `deprecated`: Ask stays on and a warning names the `retires_at` date. Move `NLQ_MODEL` before then.
- `retired`, or an id the provider does not know (404): Ask and the admin extraction-analysis AI prompt
  are turned off, an error with `alert=nlq_model_unavailable` is logged, and the API stays up. Set
  `NLQ_MODEL` to a current model id and restart.
- The check itself cannot run (network failure, provider outage, rejected key): it logs an error and
  Ask stays on.

When the provider fails a question after startup, `/api/nlq/query` answers JSON `502` (the provider
rejected the request, for example a bad key) or `503` with `Retry-After: 30` (unreachable, timed out,
rate limited or overloaded), and the streaming form sends an `error` event. A question the model never
answered is not counted against the caller's daily allowance (per-user and global); one it had already
answered a turn of stays counted.

See the [logging guide](logging-guide.md) for the API's logging behavior.

## Rate limits and graph work budgets

Every route has a rate limit. A caller is keyed by the signed-in user when the request carries a valid
access JWT, otherwise by the client IP. The IP is the socket peer, which Uvicorn takes from
`X-Forwarded-For` only for peers in `FORWARDED_ALLOW_IPS`; a forged header or a forged token never
gets a fresh bucket. Past a limit the API answers `429` with `Retry-After`. A limit is a
[`limits`](https://limits.readthedocs.io/) string such as `10/minute`, or several joined by `;`
(`10/minute;100/hour`). An unparsable value is ignored and the default stays. `/health` is exempt.

| Variable | Default | Meaning |
|---|---|---|
| `RATE_LIMIT_DEFAULT` | `300/minute` | Every route that sets no limit of its own |
| `RATE_LIMIT_EXPLORE` | `30/minute` | `/api/explore` |
| `RATE_LIMIT_EXPAND` | `60/minute` | `/api/expand` |
| `RATE_LIMIT_TRENDS` | `10/minute` | `/api/trends` |
| `RATE_LIMIT_PATH` | `6/minute` | `/api/path` |
| `PATH_SEARCH_TIMEOUT_SECONDS` | `10` | Server-side budget of one shortest-path statement; a timeout is a `504` "path search too broad" |
| `PATH_SEARCH_MAX_DEPTH` | `8` | Deepest `max_depth` `/api/path` accepts (`422` above it); never above 10 |
| `PATH_HUB_DEGREE_THRESHOLD` | `500000` | A search whose two endpoints both have more edges than this is refused with `422` "path search too broad" before it runs. `0` disables the guard |
| `TRENDS_LIVE_TIMEOUT_SECONDS` | `8` | Budget of the live trends traversal (see below) |
| `TRENDS_LIVE_CONCURRENCY` | `1` | Live trends traversals allowed at once per process; more get `503` with `Retry-After` |

`/api/trends` for a genre or style reads the series the enricher stores on the node. It falls back to a
live traversal of the node's releases (17 s and 20.7 M db hits for Rock) when the newest
`ExtractionCompletion` has no `maintained_at`, has a `stats_version` below 2, or the node has no
series. Label trends have no stored series and always run live. The live traversal is the part the
trends limit, the timeout and the concurrency gate exist for, and Valkey caches what it returns.

## Request size limits

A request too large for any route is refused before it is read into a model, for signed-in and
anonymous callers alike. A value that is not a positive integer is ignored and the default stays.

| Variable | Default | Meaning |
|---|---|---|
| `MAX_REQUEST_BODY_BYTES` | `262144` (256 KiB) | Largest request body; a larger one, declared or chunked, is a `413` |
| `MAX_RARITY_PAGE_BODY_BYTES` | `4194304` (4 MiB) | The same limit for the internal `rarity-scores/page` route, whose body carries catalog-wide counts |
| `MAX_REQUEST_TARGET_BYTES` | `32768` (32 KiB) | Longest path plus query string; a longer one is a `414` |

Within that, request body strings have their own bounds, and a value over one is a `422` naming the
field:

| Field | Longest |
|---|---|
| `email` (register, login, admin login, reset request) | 255 characters after trimming and lower-casing, the width of `users.email` |
| `password`, `current_password`, `new_password` | 1024 characters |
| Reset `token`, 2FA `challenge_token` | 4096 characters |
| 2FA recovery `code` | 128 characters |
| Observation `value` | 4096 characters (`kind` 100, `source` 32) |
| NLQ `context.entity_id` / `context.entity_type` | 500 / 32 characters (`query` is `NLQ_MAX_QUERY_LENGTH`) |
| App token `name`, `scopes` | 255 characters; 32 scopes of 64 characters |

A password longer than 1024 characters that was set before this limit can no longer be used to sign
in; the account owner sets a new one through the password reset.

## OpenTelemetry metrics and traces

The API pushes metrics and spans over OTLP HTTP/protobuf and exposes no Prometheus scrape
endpoint of its own. Only the standard OpenTelemetry variables are read, all of them by the
SDK inside `groovemap-runtime`; there is no GrooveMap-specific telemetry variable. With
`OTEL_EXPORTER_OTLP_ENDPOINT` unset the service installs a no-op meter provider and a no-op
tracer provider and runs exactly as it did before, so telemetry can never fail startup or
change behavior. The two signals are independent: metrics can export while tracing is off,
and the other way round. Only the endpoint is shared.

| Variable | Default | Purpose |
| --- | --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Collector base URL, for example `http://otel-collector:4318`; unset disables export |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | falls back to the base URL | Metrics-only endpoint override |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | falls back to the base URL | Traces-only endpoint override |
| `OTEL_METRICS_EXPORTER` | `otlp` | `none` forces metric export off |
| `OTEL_TRACES_EXPORTER` | `otlp` | `none` forces span export off; no span is created at all |
| `OTEL_TRACES_SAMPLER` | `parentbased_traceidratio` | Sampler name; a sampled parent always keeps its children |
| `OTEL_TRACES_SAMPLER_ARG` | `1.0` | Sampling ratio; deployment keeps `1.0` in dev and turns it down in production |
| `OTEL_SDK_DISABLED` | `false` | `true` makes the SDK itself a no-op |
| `OTEL_METRIC_EXPORT_INTERVAL` | `60000` | Push interval in milliseconds; the OpenTelemetry SDK default |
| `OTEL_SERVICE_NAME` | `api` | `service.name`; the compose service key |
| `OTEL_RESOURCE_ATTRIBUTES` | unset | Extra resource attributes, for example `service.namespace=groovemap,deployment.environment.name=dev` |

Trace context travels as W3C `traceparent`. Every outbound HTTP call the service makes
inside a request or a sync carries it, so analytics-engine, Discogs, and Anthropic calls
join the trace that caused them.

The API records these metrics. `service.version` is the packaged version, and no attribute
ever carries an identifier, a cache key, or free text.

| Metric | Attributes |
| --- | --- |
| `http.server.request.duration` | `http.request.method`, `http.route` (the templated path), `http.response.status_code`; `/health` and `/ready` are excluded |
| `http.client.request.duration` | `http.request.method`, `server.address`, `http.response.status_code`; covers analytics-engine, Discogs, and Anthropic |
| `db.client.operation.duration` | `db.system.name` (`postgresql`, `neo4j`, or `valkey`), `db.operation.name`, `error.type` on failure |
| `groovemap.api.sync.duration` | `outcome` (`completed`, `failed`, `cancelled`) |
| `groovemap.api.cache` | `outcome` (`hit`, `miss`), `cache` (the logical Valkey cache) |
| `groovemap.api.cache.budget_evictions` | `cache`. An entry removed so a costlier result could take its slot in a full budget. A state of the cache, not a failure: a steady rate means the cache is churning toward heavier entries, and a rate that stays high means callers keep arriving with results heavier than what is stored |
| `groovemap.api.cache.budget_full` | `cache` (the logical Valkey cache). A write skipped because that cache already holds its key budget (the cache's entry in the table below). A state of the cache, not a Valkey failure: it is never counted under `write_failures` and never logged. An entity with fewer than 500 releases is not stored and never counts here, so a sustained rate means the budget is full of entities that are expensive to recompute: alert when it stays above zero for 15 minutes |
| `groovemap.api.cache.write_failures` | `cache` (the logical Valkey cache), `error.type` (the exception class) |
| `groovemap.api.nlq.requests` | `outcome` (`success`, `cached`, `error`, `invalid`, `unavailable`) |
| `groovemap.api.activity_events` | `event_type` (the version 1 event vocabulary, plus `impression`) |
| `groovemap.api.activity_failures` | `outcome` (`duplicate`, `invalid`, `not_configured`, `no_native_id`, `no_subject`, `write_failed`) |
| `groovemap.api.identity_ledger.refreshes` | `trigger` (`reattach`, `backfill`, `poll`), `outcome` (`success`, `failed`) |

Explore, trends and strata store a result only for an entity with at least 500 releases (its release count, or for trends the releases its yearly counts add up to; never a measured latency, which a client could raise with load), so a client walking cheap names cannot spend the slots: without the rule one client walking
100 cheap artist ids held every strata slot for 24 h and left heavy roots recomputed on every request.

Every cache a request can fill is declared once, in `BUDGETS` in `api/cache_budget.py`, and writes through this budget. The default store is `--maxmemory 512mb`, `noeviction`, shared with sessions, revocations, 2FA challenges and the login lock, so the declared maxima (keys × value bytes, plus 1 KiB of key and index overhead per key) add up to about 241 MiB, under a ceiling of half the store. `tests/test_cache_budget_total.py` fails if the sum passes the ceiling, if a call sets its own limit, or if a direct `set`/`setex` appears in `api/` outside its commented allowlist of fixed keys, auth state and signed-in-only writes.

| Cache | Keys | Bytes per value | Before |
| --- | --- | --- | --- |
| Explore | 4,000 | 10 KB | 10,000 × 10 KB |
| Trends | 4,000 | 10 KB | 10,000 × 10 KB |
| Strata catalogs | 30 | 1 MB | 100 × 1 MB |
| Strata shared personnel | 500 | 32 KB | unbounded |
| Expand | 2,000 | 10 KB | 10,000 keys, no byte cap |
| Search | 800 | 32 KB | unbounded |
| Credits person | 500 | 32 KB | unbounded |
| Credits role leaderboard | 1,000 | 10 KB | unbounded |
| Label DNA | 500 | 16 KB | unbounded |
| Similar labels | 500 | 8 KB | unbounded |
| Network centrality, cluster (each) | 500 | 8 KB | unbounded |
| Similar artists | 500 | 16 KB | unbounded |
| NLQ suggestions | 1,000 | 4 KB | unbounded |

Search pages and their slots (gm-catalog-api-5w36). `/api/search` takes an `offset` of 0 to 1000; a larger one is a `422`, and `has_more` is `false` on the last page the cap allows (`total` stays true), so a client that disables its Next button on `has_more` never requests a refused page. Only a page the clients really send is stored: `limit` 20 (graph-explorer's search page, the MCP server's default) or 8 (the fit pane's probe), an `offset` on a page boundary, one of the first three pages, with at least one row. Every other page is answered uncached. One query text therefore holds at most 6 keys for each set of entity types (3 pages of each of the 2 sizes), and a set of types is one of 15 (the four types, repeated or reordered, are one key), so at most 90 of the 800 slots, about 11%, however many limits and offsets a caller walks. A page weighs the query's total hits divided by its page number, so a deeper page of a popular query is displaced by the first page of another query with fewer hits. Filters (genre, year, media, country) multiply the keys of one query text, and nothing but weight bounds them: a filtered page weighs a quarter of the same unfiltered page, so any unfiltered page with more than a quarter of its hits takes its slot, and the search rate limit (30 per minute per caller) bounds how fast they arrive. Network cluster and centrality, and similar artists, weigh by the artist's release count (centrality: its collaboration releases), never by the `limit` the caller chose.

The 30 strata slots hold the 30 heaviest roots (a heavier root evicts the lightest held one, below). A strata catalog over 1 MB is answered uncached, as before. Fixed-key writes, auth state and signed-in-only writes are not budgeted.

Each cache keeps its live keys scored by expiry and, in a second sorted set (`<prefix>budget:<cache>:cost`), by that same cost. When the key budget is full, a write whose cost is strictly greater than the lightest live entry's removes that entry and takes its slot (`groovemap.api.cache.budget_evictions`); a write of equal or lower cost is skipped as before (`budget_full`). So a client that fills the 30 strata slots with real roots of 500+ releases cannot keep a heavy root such as Bowie out for the rest of the 24 h TTL, and a cheaper root can never push out a heavier one. The key budget, the value size cap and the worst-case bytes are unchanged; concurrent writers can overshoot by about their own number, as before, because the claim on the lightest entry is a single `ZREM` and only one writer wins it. An import's invalidation drops the cost set with the index. The response is the same either way; only the cache hit rate differs.

Cache writes are best-effort: a failed write never fails the request. Each one increments
`groovemap.api.cache.write_failures` and logs a `Cache write failed` warning, at most once a
minute per logical cache, carrying a `suppressed` count of the failures folded into the quiet
period. A full or unreachable Valkey is therefore visible directly rather than only through
the `ValkeyMemoryHigh` alert and a falling hit ratio.

PostgreSQL and Neo4j report `db.client.operation.duration` through the `groovemap-runtime`
resilient wrappers. Valkey is reached without one, so its client is wrapped at startup and
reports the same metric itself. The collector, VictoriaMetrics, Grafana dashboards, and the
canonical metric catalog are owned by the
[`deployment` repository](https://github.com/groovemap-music/deployment).

### Runtime metrics

The `otel` extra installs the system-metrics instrumentation, so `setup_telemetry` reports
the process view with no call site in this service. Only process-scoped instruments are
collected: a host is scraped once by node-exporter, and a service reporting host numbers
would multiply them by however many containers share the machine.

| Instrument | Attributes |
| --- | --- |
| `process.cpu.time` | `type` (`user`, `system`) |
| `process.cpu.utilization` | none |
| `process.memory.usage` | none |
| `process.memory.virtual` | none |
| `process.thread.count` | none |
| `process.open_file_descriptor.count` | none |
| `process.context_switches` | `type` (`involuntary`, `voluntary`) |
| `cpython.gc.collections` | `generation`, `cpython.gc.generation` |
| `groovemap.runtime.event_loop.lag` | none |

`groovemap.runtime.event_loop.lag` is the one runtime signal no library provides. The
FastAPI lifespan starts the sampler with `start_event_loop_monitor()` once there is a
running loop, and it records how much longer each one-second sleep actually took, which is
the time the loop could not run a ready callback. It is not started when metrics are not
being exported, and `shutdown_telemetry()` cancels it on the way out.

### Spans

Every span name is low-cardinality, and a span attribute never carries an identifier, a
statement, a file name, or free text. A failure sets status `ERROR` with `error.type` only:
no message, no stack trace, no span event carrying a payload.

| Span | Kind | Attributes | Opened by |
| --- | --- | --- | --- |
| `{method} {http.route}` | `SERVER` | `http.request.method`, `http.route`, `http.response.status_code` | the FastAPI instrumentation; `/health` and `/ready` are excluded |
| `{method}` | `CLIENT` | `http.request.method`, `server.address`, `http.response.status_code` | the httpx instrumentation, for analytics-engine, Discogs, and Anthropic |
| `{db.operation.name} {db.system.name}` | `CLIENT` | `db.system.name`, `db.operation.name`, `error.type` on failure | the `groovemap-runtime` PostgreSQL and Neo4j wrappers |
| `api.sync` | `INTERNAL` | `outcome` (`completed`, `failed`, `cancelled`) | `run_full_sync`, one per Discogs collection and wantlist sync |
| `api.nlq` | `INTERNAL` | `outcome` (`success`, `cached`, `error`, `invalid`, `unavailable`) | the `/api/nlq/query` endpoint, one per request in both the JSON and the streaming mode |

`api.sync` and `api.nlq` are the two domain root spans this service owns; every other span
above arrives from an instrumentor or a shared wrapper without a call site here. Their
`outcome` is written by the same call that records the matching metric, so a span and its
metric can never disagree about how the operation ended. Span metrics (call counts and
durations per span name) are derived by the collector, never emitted by this service.

## Minimal local example

Use disposable local credentials only; do not commit this file.

```bash
POSTGRES_HOST=localhost
POSTGRES_USERNAME=groovemap
POSTGRES_PASSWORD=local-only
POSTGRES_DATABASE=groovemap
NEO4J_HOST=localhost
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=local-only
VALKEY_HOST=localhost
JWT_SECRET_KEY=replace-with-at-least-32-random-bytes
DISCOGS_USER_AGENT="GrooveMap-catalog-api/1.0 +https://github.com/groovemap-music/catalog-api"
APP_BASE_URL=http://localhost:8006
LOG_LEVEL=INFO
```

The test suite uses fakes and does not require live PostgreSQL, Neo4j, Valkey, RabbitMQ, Discogs,
Anthropic, or Resend connections.

## Operator-owned credentials

Discogs application credentials are stored in PostgreSQL rather than environment variables.
Use the packaged `catalog-setup` CLI from the deployed API container; its output masks values.
The [API service guide](../api/README.md#operator-setup) documents that operation.

For runtime secret mounts, container topology, and environment promotion, follow the
[`deployment` documentation](https://github.com/groovemap-music/deployment/tree/main/docs).

### Catalog cache Valkey

With `CATALOG_CACHE_VALKEY_HOST` set, `api/valkey_routing.py` sends each command to an instance by key. Explore, trends, strata, expand, search, credits, label DNA, network, NLQ, enrichment status, recommendations, the data-completeness entry and the cache budget's index and cost sets (`budget:`) go to the cache instance. Everything else stays on `VALKEY_HOST`, whose policy stays `noeviction`: revoked-token and password-change keys, reset, 2FA, OAuth-state and snapshot tokens, sync lock and cooldown, the import-cache marker and the genre-tree snapshot. A name without the key prefix is a legacy key and only ever goes to `VALKEY_HOST`.

- A cache instance that is down, full, read-only or timing out gives misses: reads return nothing, writes are not stored, scans are empty, and a warning with `alert=valkey_cache_unavailable` is logged at most once a minute. An auth command that fails still raises, and still answers 503 where it does today.
- A budget index that was evicted counts as empty. If its cost set was evicted while it survived, the index is forgotten so writes are not refused until it expires.
- Import invalidation clears the cache instance. Cache entries written to `VALKEY_HOST` before the overlay was turned on are not read any more and expire with their TTL.
- The account erasure and the import-cache invalidation do not treat an unreachable cache instance as an empty one: they raise, so an erasure reports `Valkey deletion failed` instead of complete (ADR 0010 verifies deletion) and the import is not recorded as handled until the next poll succeeds.
- `/api/admin` Valkey storage statistics keep the main instance's figures at the top level and add the cache instance under `cache_instance`, with its eviction policy, evicted-key count, memory and key distribution; an unreachable cache shows `{"status": "unavailable"}`.
- A new key family has to be added to `CACHE_FAMILIES` or `AUTH_FAMILIES`; `tests/test_valkey_routing.py` fails on a family in the source that is in neither.
