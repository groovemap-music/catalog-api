# Changelog

All notable changes to this project will be documented here by Commitizen.

## v0.22.0 (2026-12-27)

### Release notes

#### Breaking changes

Operators upgrading from v0.21.0 or older need to check two settings before the first start. Everything else needs no action.

- **`JWT_SECRET_KEY` must be at least 32 bytes and not the documentation placeholder, or the service refuses to start.** The message names the setting and never prints the value. Generate one with `python -c 'import secrets; print(secrets.token_hex(32))'`. Changing the secret signs every user and administrator out. The development value in the deployment base compose file is long enough to start; it logs a warning at every start, so replace it for anything but a throwaway stack.
- **`ENCRYPTION_MASTER_KEY` is now required to link Discogs.** It must be URL-safe base64 of exactly 32 bytes (`python -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'`). Without it the service still starts and warns, but `/api/oauth/authorize/discogs` and `/api/oauth/verify/discogs` answer `503` naming the variable, `catalog-setup --set` refuses, and nothing is stored in clear text. A malformed key stops the start. Values an earlier release stored in clear (users' Discogs tokens and secrets, the app's consumer key and secret) keep working; at the first start with a key set they are encrypted in place, and a log line says how many were rewritten. Keep the key: values encrypted with it cannot be read without it. Rolling back to v0.21.0 after that first start: v0.21.0 reads the encrypted values with the same key, but without a key it returns the stored text as it is, so Discogs calls then send the encrypted text and fail until the key is set again. See `docs/configuration.md`.

#### Other changes

- **422 answers no longer carry the submitted value.** `loc`, `msg` and `type` remain; `input` is gone.
- **Names with a slash can be asked for.** `/api/credits/person/{name}` (and its `/profile` and `/timeline`) and `/api/collaborators/{artist_id}` accept `/`, sent as `%2F` or as written, so `AC/DC` works. A name that ends in `/profile` or `/timeline` is read as that sub-route: repeat the suffix to ask for such a person. An empty value or one with a `.` or `..` segment is a `404`. A consumer must promote the registry that declares these paths (graph-explorer's `graph-explorer/v1/routes.json`, mcp-server's `mcp-server/v1/routes.json`) before it sends a slash; until then it keeps working for values without one.
- **Erasing an account removes more of it.** Erasure scrubs the account's address from the admin audit log (the row and its action stay), deletes its consent grants in the same transaction, and deletes its daily question budget in the Valkey step, which keeps the erasure open and retryable if it fails. Failed admin sign-ins now record the account id instead of the address. `catalog-admin-setup --scrub-erased-audit` cleans the rows of accounts erased earlier; run it once after upgrading, and only if accounts were erased on an earlier version.
- **Anonymous requests can no longer fill the shared store.** `GET /api/nlq/suggestions` accepts only the panes graph-explorer ships (any other `pane` is a `422`), search `q` is capped at 500 characters (a longer one is a `422`), and an over-long `focus` is answered but not cached. Every cache a request can fill now has one declared size (keys and bytes per value), and the declared maxima total about 241 MiB, under half of the default 512 MB `noeviction` store that also holds sessions, revocations and sign-in locks. Several caches are smaller than before (explore and trends 4,000 keys, strata 30 roots, expand 2,000 keys), so expect a lower cache hit rate right after the upgrade, and see `docs/configuration.md` for the table. An import resets every cache's index.

### Fix

- **api**: reset every budgeted cache's index on an import
- **api**: declare every cache's size once and keep the total under half the store
- **api**: lower the anonymous cache budgets to 1,000 keys of 32 KB
- **api**: keep anonymous requests from filling the shared store
- **security**: never store Discogs tokens in clear, refuse a weak signing secret, drop echoed input from 422s
- **erasure**: remove the address, consent and question budget with an erased account
- **api**: accept a slash in credits person and collaborators path values

## v0.21.0 (2026-12-27)

### Release notes

#### Breaking changes

Nothing breaks on upgrade, but sign-in behind a reverse proxy and a rollback both need care. Each item says what an operator must do.

- **Sign-in lockout depends on real client addresses.** Failed sign-ins are now counted per account and address (3 free wrong passwords, then locks that double from 30 seconds to 15 minutes), and also account-wide for addresses the account has not signed in from (10 free, same doubling). While the account-wide lock holds, only an address the account has signed in from within 90 days gets through, so a sign-in from a new address can wait up to 15 minutes. The API's direct peers are graph-explorer and operations-console, so leave its `FORWARDED_ALLOW_IPS` on the network they connect from (default `172.20.0.0/16`; change it only if that subnet differs). Name the reverse proxy in graph-explorer's and operations-console's own `FORWARDED_ALLOW_IPS` (graph-explorer's is `EXPLORE_FORWARDED_ALLOW_IPS` in the deployment compose file; the console has no compose variable yet). Add a proxy to the API's list only if it talks to catalog-api directly: setting the API's list to the proxy alone replaces the default, so the API stops trusting graph-explorer and every visitor shares one address, which locks everyone out together. `catalog-admin-setup --unlock EMAIL` clears every lock of an account.
- **Rolling back to v0.20.0 needs the revocation markers cleared first.** The `password_changed:{user}` marker in Valkey now holds decimal seconds (for example `1766800000.123456`). v0.20.0 reads it with `int()`, which raises `ValueError`, and v0.20.0 does not catch it, so requests that carry a token for that account fail until the marker expires. A marker lives for the longest token lifetime (`JWT_EXPIRE_MINUTES`, default 30, but never under 1 hour). Before rolling back, wait that long (at least 1 hour) after the last password change, reset or erasure, or delete the `groovemap:password_changed:*` keys (the prefix is `groovemap:` unless `VALKEY_KEY_PREFIX` sets another, for example `valkey-cli --scan --pattern 'groovemap:password_changed:*'`). Deleting them also lets older tokens of those accounts stand, so sign those accounts out another way if that matters.
- **`catalog-admin-setup` has new options and needs the API's Valkey.** `--reset-password EMAIL` sets a password and never changes roles; only `--email` grants operator rights. `--demote EMAIL` removes operator rights and keeps the account. `--unlock EMAIL` clears the account's sign-in locks. Password commands need the API's `VALKEY_*` settings and refuse an invalid `JWT_EXPIRE_MINUTES` without changing anything. An unset one is reported with the default it stands for. If Valkey cannot take the marker, nothing is changed.

#### Other changes

- **Credential changes end sessions and app tokens.** A password change or reset, erasure or deactivation ends every session of the account. A password write or erasure also ends its app tokens, and a deactivated account's app tokens stop authenticating. An app token cannot be minted from a session that a change like these has ended.
- **`POST /api/nlq/query` accepts an `nlq:query` app token.** The question counts against the token owner's daily allowance and the global budget, as the owner's own sign-in does. Without `collection:read` too, the answer does not read the owner's collection. A revoked, unknown or unscoped token answers `401`.
- **Refused and truncated model replies are named.** The NLQ answer carries the outcome `refused` or `truncated` with a reason instead of an empty answer, and it is never cached.
- **Records Discogs removed are left out of graph reads.** Search, name lookups, exploration, paths, recommendations and counts skip them, which needs discogs-graph-enricher v0.11.0 to mark them. Lookups by id and the caller's own collection still show them, marked `removed_from_discogs`. Known limit: discogs-graph-enricher v0.11.0 can also mark a record whose new copy was dead-lettered, so replay that service's dead-letter queues after each load; a fix is on its way. See `docs/removed-records.md`.

### Feat

- **nlq**: accept an nlq:query app token on /api/nlq/query, counted against its owner's daily cap

### Fix

- **auth**: order every credential change against the sessions and app tokens it ends
- **auth**: stop a stranger from locking an account out, and hash passwords off the event loop
- **auth**: reset a password without granting operator rights, and end every session when an account changes
- **nlq**: keep nlq:query from unlocking the owner's collection tools
- **nlq**: name refused and truncated model replies instead of returning an empty answer
- **graph**: leave records Discogs removed out of graph reads

## v0.20.0 (2026-12-26)

### Release notes

#### Breaking changes

Nothing breaks on upgrade. Each item says what an operator must set and when.

- **Extractor trigger tokens.** The administrative extraction trigger now sends `Authorization: Bearer <token>` to an extractor's `POST /trigger`. Set `EXTRACTOR_DISCOGS_TRIGGER_TOKEN` and `EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN` (or their `_FILE` forms) on the API, each equal to that extractor's `TRIGGER_TOKEN`. With neither set, no header is sent, so older extractors keep working.
- **Refusals fail the run and name the setting.** A `401`, `403` or `503` from an extractor's trigger now marks the extraction run `failed` and answers the API caller `502`, with a message naming the setting to fix. The token is never logged or stored in the extraction history, and the trigger request never follows redirects.
- **Upgrade order.** Deploy this release with or before `discogs-ingestion` v0.6.0 and `musicbrainz-ingestion` v0.6.0, which refuse `POST /trigger` without a token. Otherwise the console's extraction buttons fail.

### Feat

- **admin**: send each extractor's trigger token and report refusals

## v0.19.0 (2026-12-25)

### Release notes

#### Breaking changes

These changes need action from existing deployments and callers. Each item says what to do.

- **Anonymous queries need a user token.** An uncached `POST /api/nlq/query` from an anonymous caller now answers `401` ("Log in to ask a new question") instead of running. Cached answers are still served to anyone. Clients that ask anonymously (graph-explorer's Ask pill when logged out, mcp-server's `nlq_query` tool) must send a user token, or accept cache-only answers.
- **Self-service registration is closed by default.** `POST /api/auth/register` answers `403` unless `REGISTRATION_ENABLED=true`. Create the first account with `catalog-admin-setup`, and set the flag only on an install that should accept public sign-ups. When the API has no configuration, registration answers `503`.
- **Passwords need 12 characters and must not be common.** Registration, password reset, password change and `catalog-admin-setup` refuse a password under 12 characters or on the first-party common-password list (`api/data/common_passwords.txt`). Sign-in is not affected. Choose a longer password for any new account.
- **Logins are throttled per account.** After 3 wrong passwords for an email, further attempts answer `429` with `Retry-After`, doubling from 30 seconds to a 15 minute cap. A correct password clears the lock. Automation that retries bad credentials will be locked out; fix the credentials. The throttle fails open when Valkey is unreachable.
- **Admin login needs the TOTP code when 2FA is on.** `POST /api/admin/auth/login` without `totp_code` answers `401` with `requires_2fa: true`. Resend the email, password and six-digit `totp_code`. Five wrong codes lock 2FA for 15 minutes.
- **Each TOTP code is accepted once.** A code already used, or from an earlier time step, is refused on `/api/auth/2fa/verify` and on admin login. When Valkey is unreachable, those routes answer `503` and issue no token. Wait for the next code, and make sure Valkey is up before signing in.
- **`POST /api/sync` needs a linked Discogs account.** Without one it answers `409`, starts nothing and writes no sync history row. Connect Discogs first.
- **Request size limits apply to every route.** A body over 256 KiB answers `413`, a path plus query string over 32 KiB answers `414`, and a request string over its field limit answers `422` naming the field. Raise `MAX_REQUEST_BODY_BYTES` or `MAX_REQUEST_TARGET_BYTES` if a legitimate caller needs more. The rarity-score page endpoint takes up to 4 MiB (`MAX_RARITY_PAGE_BODY_BYTES`).
- **The NLQ model must be served.** The default `NLQ_MODEL` is now `claude-sonnet-5-5`, because `claude-sonnet-4-20250514` was retired on 15 June 2026. At startup the API checks `NLQ_MODEL` against the Models API and refuses to start when it is not served. If you pin `NLQ_MODEL`, set it to a model the key can use.
- **NLQ has a per-user and a global daily budget, and its rate limit now applies.** Each signed-in user gets `NLQ_USER_DAILY_QUERY_LIMIT` new questions a day (default 50 per UTC day), checked before the global budget. Past it, that user's uncached queries answer `429` with `Retry-After` and "You have asked today's allowance of new questions; try again tomorrow". Queries that run also share `NLQ_DAILY_QUERY_LIMIT` (default 500 per UTC day); past it, everyone's uncached queries answer `429` until UTC midnight with "The daily question budget is spent; try again tomorrow". Cached answers still work in both cases. A limit of `0` or less turns that cap off. `NLQ_RATE_LIMIT` (default `10/minute`) was parsed but never applied; it now limits each signed-in user, or each address when anonymous. Raise the budget if the default is too low for your use.
- **Dependency outages answer `503`.** Authenticated routes answer `503` while Postgres, Neo4j or Valkey is unreachable, instead of a 500 or a token no request accepts. `/health` reports each dependency and answers `503` when the API cannot serve; with Neo4j or Valkey down it is `degraded` and still `200`. Monitors should treat `503` as down.

#### Other changes

- **Login and password costs rise.** New password hashes use PBKDF2-SHA256 at 600,000 iterations (was 100,000). Older hashes still verify and are upgraded on the next successful login. Expect each sign-in to take longer.
- **Password changes end every older token.** The `password_changed` marker now lives as long as the longest-lived token, including admin tokens with their fixed 30-minute life.
- **Malformed `Authorization` headers answer `401`** on required-auth routes, or are treated as anonymous on optional-auth routes, instead of a 500.
- **Identifiers may contain `/`.** Lookup and node routes accept values such as `Funk / Soul` whether the slash is sent as `/` or `%2F`. A `.` or `..` segment answers `404`.
- **Erasure stays open until it is complete.** An erasure whose Neo4j or Valkey step fails stays open, and its owed steps are retried until it completes.
- **Password reset does not claim a link was sent** when no mail transport is configured. It answers `503` and mints no token, with a message that the reset email is not available on this server.
- **OpenAPI publishes the package version and description.**
- **The database schema pin is `groovemap-database-schema==0.16.1`** (it was declared as 0.7.0 while the lock installed 0.16.1). The API stops with a one-line message when the schema is missing; `just dev-up` and `just dev-down` run the local stack.
- **JSON is written with meteorjson, not orjson.** The snapshot store (`api/snapshot_store.py`) and the JSON log renderer in groovemap-runtime's `setup_logging` (`common/config.py`) both use the patched `meteorjson` (3.13.0 in the lock). The service no longer imports orjson, and `just audit` runs pip-audit with no ignored advisories.
- **Source distributions contain only tracked project files**, checked by `scripts/check_sdist.py`. This is a release-build change; it does not change the running service.

### BREAKING CHANGE

- an anonymous uncached POST /api/nlq/query now returns
401 instead of running. Clients that ask anonymously (graph-explorer's
Ask pill when logged out, mcp-server's nlq_query tool) get answers only
from the cache until they send a user token.

### Feat

- **auth**: add REGISTRATION_ENABLED, closing self-service registration by default

### Fix

- **deps**: regenerate uv.lock at lock revision 5
- **security**: reject a bare carriage return in workflow files read by the automation pin check
- **security**: scan .yaml workflows for automation pins too
- **security**: verify the automation pin is the release tag its comment names
- **deps**: declare the database-schema version the lock installs, and check it
- **auth**: accept each TOTP code once, refusing replayed and older steps
- **api**: stop with a one-line message when the schema is missing; add dev-up/dev-down
- **tests**: keep the evaluation snapshot test out of the committed golden file
- **api**: answer dependency outages with 503 and report each dependency in health
- **sync**: refuse POST /api/sync with 409 when no Discogs account is linked
- **auth**: outlive every token with the password_changed marker
- **auth**: make the login throttle atomic and upgrade admin hashes too
- **auth**: throttle logins per account, refuse common passwords, raise PBKDF2 cost
- **api**: publish the package version and description in OpenAPI
- **auth**: answer 401 or anonymous for a malformed Authorization header
- **auth**: refuse registration when the API is not configured
- **packaging**: promote patched runtime dependency metadata
- **security**: use patched JSON codec and retain dependency contracts
- **api**: carry identifiers with a slash in the lookup and node routes
- **auth**: stop claiming a reset link was sent when no mail transport is configured
- **build**: pack only tracked project files into the sdist
- **api**: bound request bodies, URLs and every request string
- **erasure**: keep an erasure open until Neo4j and Valkey clear, and retry the owed steps
- **nlq**: give each user a daily allowance inside the global budget
- **nlq**: require login and a daily budget before a query reaches the model
- **nlq**: clamp every model-supplied tool limit to its route's bounds
- **nlq**: replace the retired default model and refuse an unserved one
- **security**: serialize snapshots and logs without orjson
- **admin**: require the TOTP code at admin login when 2FA is enabled

## v0.18.0 (2026-12-08)

### BREAKING CHANGE

- --consumer-key/--consumer-secret are no longer accepted;
use `docker exec -it <api> catalog-setup --set`. The deployment repo's
docs/configuration.md catalog-setup example needs updating once this
ships in a pinned image.

### Fix

- **setup**: read Discogs credentials from env/_FILE or hidden prompts
- **oauth**: log why Discogs authorize and verify return 503 when credentials are missing

## v0.17.1 (2026-12-07)

### Release notes

This is a runtime dependency update and nothing else: `anthropic` moves from 2.12.0 to 2.14.0, `httpx` from 0.28.1 to 0.29.0, and `pyotp` from 2.12.1 to 2.12.2. The service code, its configuration and its API are unchanged.

This release publishes a `linux/amd64` and `linux/arm64` image index for each release image, and the release workflow attests that index. Operators should pin the index digest, not a per-platform digest, when deploying.

## v0.17.0 (2026-12-01)

### Release notes

This release publishes a `linux/amd64` and `linux/arm64` image index for each release image, and the release workflow attests that index. Operators should pin the index digest, not a per-platform digest, when deploying.

### Fix

- **image**: fail loudly when the isolated docker config cannot see buildx
- **image**: keep buildx discoverable in the credential-isolated docker config

## v0.16.1 (2026-11-16)

### Release notes

- **Fix: a genre filter returns only releases tagged with a chosen genre** (gm-catalog-api-9vdz). Searching with `genres=` used to pad the results, and the total, with releases that have no genres at all. Those releases no longer match, and the total counts only what the results return. Artists, labels and masters have no genres and still match as before. No schema dependency.

The persistence contract copy matches database-schema v0.16.1, which retires the unread free-text key lookup indexes. This release reads none of the changed fields.

### Fix

- **search**: genre filter returns only releases tagged with a chosen genre

## v0.16.0 (2026-11-15)

### Release notes

The expensive graph routes are rate-limited and the path and live-trends work is bounded (gm-catalog-api-8fou).
- Every route without its own limit gets `RATE_LIMIT_DEFAULT` (300/minute). `/api/explore`, `/api/expand`, `/api/trends` and `/api/path` get 30, 60, 10 and 6 per minute (`RATE_LIMIT_EXPLORE`, `_EXPAND`, `_TRENDS`, `_PATH`). These four are keyed by the signed-in user when the request carries a valid access token, and by client IP otherwise. Every other route keeps the IP key. Past a limit the API answers `429` with `Retry-After`.
- `/api/path` runs at most `PATH_SEARCH_TIMEOUT_SECONDS` (10 s, previously 120 s), refusing `max_depth` above `PATH_SEARCH_MAX_DEPTH` (8). When both endpoints have more than `PATH_HUB_DEGREE_THRESHOLD` (500,000) edges, it is refused before running. Both answer "path search too broad".
- `/api/trends` already reads the stored per-year series when the latest extraction maintained them (`stats_version` 2 or later). The live fallback now has an 8 s budget (`TRENDS_LIVE_TIMEOUT_SECONDS`) and one traversal at a time per process (`TRENDS_LIVE_CONCURRENCY`, `503` with `Retry-After` beyond it). On a cold series, Rock answers in 8 s at most instead of 17.5 s.

The persistence contract copy matches database-schema v0.16.0: `identity_ledger_work_summary_day` is retired (gm-catalog-api-vgyp). This release doesn't read it, and neither did v0.15.2. OpenTelemetry moves to 1.45.2 / 0.66b2 (`traceparent` parsing denial of service, Dependabot #4). All limits are documented in `docs/configuration.md`, and nothing needs configuring to take the defaults.

### Feat

- **api**: rate-limit the expensive graph routes and bound path and live trends work

### Fix

- **api**: key only the expensive read routes by user, keep IP for everything else

## v0.15.3 (2026-11-10)

### Release notes

The database-latency histograms now have seconds-scale buckets (0.1 ms to 60 s), so their percentiles mean something: `db.client.operation.duration` for Valkey and Neo4j from catalog-api itself (gm-catalog-api-b13y), and `db.client.operation.duration` (PostgreSQL), `db.client.connection.wait_time` and `messaging.client.operation.duration` from the runtime. Before, every observation landed in the first default bucket, which is meant for milliseconds. The python-libraries pin moves from f0964cc to c440b6f for both groovemap-runtime and groovemap-agent-tools (gm-catalog-api-0feh). The only change between them is the bucket fix (gm-python-libraries-ggkm), so there is no other runtime behaviour change. Metric names and units are unchanged. A dashboard's quantiles for these series change scale at the deploy, because the new buckets don't line up with the old ones. No schema dependency.

### Fix

- **telemetry**: give db.client.operation.duration seconds-scale buckets

## v0.15.2 (2026-11-10)

### Release notes

The Identity Ledger works list with a `since`/`until` window reads database-schema v0.15.0's `identity_ledger_work_events` (gm-catalog-api-l7ek.3, gm-database-schema-xq8r). It counts each work once and pages each work's last event in the window from one index, instead of grouping every edition event in range per work. On lux, a one-month window that does not hold every event took 4.6 s (raw) to 8.1 s (per-day rollup) against the 2 s budget; the expected time is 0.2 to 0.4 s, measured after deploy. Until the table exists and holds rows (database-schema v0.15.0 applied and `identity_ledger_refresh()` run), windowed reads fall back to the raw aggregation, checked at most once a minute, so this release is safe on an older schema. catalog-api no longer reads `identity_ledger_work_summary_day`. The database-schema pin moves to v0.15.0 (974c0b7). Apply database-schema v0.15.0 and its refresh first for the speed-up.

### Perf

- **ledger**: read windowed works from the work-level events

## v0.15.1 (2026-11-10)

### Release notes

The first search after a restart or a quiet spell no longer waits behind connection setup or the startup prewarm (gm-catalog-api-0n70). The PostgreSQL pool now opens one search's width of connections (6, capped by `POSTGRES_POOL_MAX_SIZE`; a larger configured minimum is kept) before `/health` reports healthy, and keeps them open instead of idling back to 2. Search statements run with `jit=off`, scoped to their transaction: on a new backend JIT cost about 400 ms of the genre and media facets. The startup search prewarm runs at background priority, one statement at a time and only while no user search is waiting, so user searches go first and the prewarm finishes later. On lux the first all-types `love` after a restart was 961 ms with the old prewarm (target 1 s) and the first master `love` 82 ms (target 100 ms). Expect about 4 more idle `groovemap` connections per api replica on the shared PostgreSQL. A search whose pages are out of the PostgreSQL cache still pays its disk reads. No schema dependency.

### Perf

- **search**: run the startup prewarm at background priority so user searches go first
- **search**: open one search's worth of pool connections before ready; run search statements without JIT

## v0.15.0 (2026-11-10)

### Release notes

The NLQ `find_path` tool takes `from_label_id` and `to_label_id`, so a label that shares a name can be picked by id. A bare ambiguous name still returns its candidates (gm-catalog-api-p4hv, with gm-python-libraries-od04). The python-libraries pin moves from 5f35c03 to f0964cc for both groovemap-runtime and groovemap-agent-tools. That runtime code is the same as 89811f4, which discogs-sql-loader v0.6.0 already runs on lux against the shared PostgreSQL. Behavior catalog-api now gets from the runtime:

- **PostgreSQL pool:** the checkout probe is skipped on connections verified in the last 30 s. Idle connections above `min_connections` close after 300 s, and connections recycle after 1800 s. Every connection gets TCP keepalives (idle 30 s, interval 10 s, count 3, `tcp_user_timeout` 90 s). Expect the open-connection count to settle lower between bursts.
- **Neo4j driver:** a probe timeout on a saturated pool counts as busy rather than dead, so a saturated pool is no longer torn down. `ServiceUnavailable` and `SessionExpired` clear the healthy verdict.
- **Probes:** health probes run once as a shared task outside the handle lock, with a 5 s timeout, so callers no longer queue behind a slow probe.
- **Metrics:** new `db.client.connection.{count,max,pending_requests,wait_time}` and `groovemap.pipeline.pool.connections_closed`.

No schema dependency. Deploy on its own and watch the PostgreSQL connection count and pool wait time.

### Feat

- **nlq**: find_path takes from_label_id / to_label_id

## v0.14.2 (2026-11-10)

### Release notes

Label explore, expand, the label counts and path match labels by id, so labels that share a name no longer merge (gm-catalog-api-ntnw, gm-catalog-api-jjuh). `/api/explore` and `/api/expand` accept `id=` for type=label (expand's `node_id` stays a name). `/api/path` accepts `from_id` and `to_id` for type=label. A bare name resolves when exactly one label has it. An ambiguous name returns 409 with the candidate ids, on explore, expand, path and the NLQ explore and find_path tools. Explore cache keys are namespaced by id vs name, so the explore cache starts cold once after deploy. The NLQ find_path tool can't retry by label id yet; that waits on an agent-tools change (gm-python-libraries-od04, then gm-catalog-api-p4hv). Deploy graph-explorer v0.7.0 first or together. On lux, 2 names are shared by 4 labels. No schema dependency.

### Fix

- **explore**: keep labels that share a name apart in label explore, expand and counts
- **path**: resolve labels that share a name by from_id / to_id

## v0.14.1 (2026-11-10)

### Release notes

Label trends (`/api/trends?type=label`) match the label by id, so two labels that share a name no longer merge their counts (gm-catalog-api-1whr). `id` identifies the label. A bare name resolves when exactly one label has it. An ambiguous name returns 409 with the candidate ids, and the NLQ trends tool returns the same. Cache keys are namespaced by id vs name for every trends type, so the trends cache starts cold once after deploy. Entries keyed by id no longer store a caller-supplied name. graph-explorer v0.6.0 sends the id; deploy it first or together. On lux, 2 names are shared by 4 labels. No schema dependency.

### Fix

- **trends**: keep labels that share a name apart in label trends
- **trends**: namespace id and name cache keys for label trends

## v0.14.0 (2026-11-10)

### Release notes

Label details (`GET /api/node/{id}?type=label`) add `longevity_rank` and `longevity_rank_of`. They are read in the existing stored-stats query, so there's no extra round trip. Both are `null` until the newest ExtractionCompletion is maintained with `stats_version >= 4`, which discogs-graph-enricher v0.9.0 stamps after its rank phase. No live fallback, and no schema dependency. graph-explorer consumes the fields in gm-graph-explorer-ugpg.

### Feat

- **label**: label details (`GET /api/node/{id}?type=label`) add `longevity_rank` and `longevity_rank_of` (int or null), read from discogs-graph-enricher v0.9.0's `Label.longevity_rank` and the newest ExtractionCompletion's `label_longevity_rank_of` in the same query as the stats_version gate. Both are null unless the newest node is maintained with `stats_version >= 4` (no live fallback); a label with no stored rank has `longevity_rank` null and `longevity_rank_of` set. Published in the graph-explorer v1 contract (`node_label`).

## v0.13.0 (2026-11-09)

### Release notes

First release cut from main since v0.11.1. It carries everything in v0.12.0 plus:

- **Fix: label details for a fresh install** (gm-catalog-api-adq2). The stored-longevity gate in label details, and the same gate in genre/style trends, used a non-optional `MATCH` on `ExtractionCompletion`, so a database with no completion node returned no label (and no trends). Both gates now always yield one row and fall back to the live traversal. v0.12.0 has the bug; do not deploy v0.12.0.
- **Missing previews and owned-copy listing** (gm-catalog-api-t3e9 / 8t16, operator-authorized for release 2026-11-09): bounded, session-owned scope previews (GM06) and an owner-scoped copy listing (GM10), published in the graph-explorer producer contract. graph-explorer's Missing and copy-selection UI needs this release.
- **Prototype cores** (gm-catalog-api-ifqv): offline/bounded evaluation modules (runout interpreter, NLQ baseline evaluator, discovery policies, pursuit preview, crate coverage, pressing comparison, authority-separated evidence readers, copy selection reader), with baselines in docs/prototypes/README.md. They add no new public behaviour beyond the routes above.

No schema change; runs on database-schema 0.12.0 or later (lux runs 0.13.0).

### Feat

- **label**: add is_placeholder and longevity fields to label details
- **admin**: add POST /api/admin/dlq/replay/{queue}
- **contract**: publish Missing and copy routes
- **missing**: serve bounded session-owned scope previews
- **observations**: expose owner-scoped copy listing
- **evidence**: add authority-separated readers
- **pressing**: compare known release candidates
- **crate**: compare bounded joint coverage against fit and popularity
- **observations**: add bounded copy selection reader
- **evaluation**: add replayable discovery policies
- **scope**: add transient pursuit preview core
- **nlq**: add offline baseline evaluator
- **runout**: add pure interpreter and fixture evaluator

### Fix

- **label**: lint fixup
- **label**: always return the label row when no ExtractionCompletion exists
- **admin**: return partial DLQ replay count as fields on 502

### Refactor

- **search**: split decade facet into masters and releases fragments

### Perf

- **trends**: read the stored genre/style release series, live traversal as fallback
- **search**: skip release facets for searches that exclude releases
- **search**: count every match in the release facets
- **search**: serve facets and filtered release branches from release_search
- **search**: read the decade facet's masters half from public.master_search
- **search**: rank master matches from public.master_search

## v0.12.0 (2026-11-09)

### Release notes

Three additions, cut on the release branch `release/v0.11.x-search` (v0.11.4 plus gm-catalog-api-axbs, gm-catalog-api-vflb and gm-catalog-api-3uvj only), so it still carries none of the unreleased prototype or Missing/copy serving source on main.

- **Dead-letter replay** (`POST /api/admin/dlq/replay/{queue}?limit=N`, 1..5000): the same admin auth and queue allow-list as purge. Each message is fetched unacked, republished to its work queue with a publisher confirm and `mandatory`, and acked only after the confirm; an unroutable return or a failed confirm leaves it in the DLQ and stops the replay; `x-*` headers are dropped. It returns `{queue, replayed, remaining}` and writes a `dlq.replay` audit row. On a partial failure the 502 body carries `{detail, replayed, remaining}`, where `remaining` is null when the depth is unknown and 0 when the queue is empty. Published in the operations-console v1 contract (`admin_dlq_replay`, with `error_fields`).
- **Label longevity on label details** (`GET /api/node/{id}?type=label`): `is_placeholder`, `first_year`, `last_year`, `years_active`, `total_releases` and `peak_decade`, computed by label id and matching `/api/insights/label-longevity`. They are read from the fields discogs-graph-enricher v0.8.0 stores on Label nodes when the newest ExtractionCompletion has `stats_version >= 3`, and computed live otherwise. Published in the graph-explorer v1 contract (`node_label`).

No schema change; runs on database-schema 0.12.0 or later, like v0.11.2.

### Feat

- **label**: add is_placeholder and longevity fields to label details
- **admin**: add POST /api/admin/dlq/replay/{queue}

### Fix

- **admin**: return partial DLQ replay count as fields on 502

## v0.11.4 (2026-11-09)

### Release notes

Genre and style trends read the per-year release series that discogs-graph-enricher v0.7.0 stores on each Genre and Style node (`release_years`, `release_year_counts`) instead of traversing every release on request: one point read, about 9 database hits instead of about 20.7M for Rock, with results equal to the live traversal row for row (checked for Rock and Trance on lux). The stored series is used only when the newest ExtractionCompletion has `maintained_at` and `stats_version >= 2`; otherwise, or when a node has no series, the unchanged live traversal answers, so it is safe on an older enricher. Cut on the release branch `release/v0.11.x-search` (gm-catalog-api-2hrn only), so it still carries none of the unreleased prototype or Missing/copy source on main.

### Perf

- **trends**: read the stored genre/style release series, live traversal as fallback

## v0.11.3 (2026-11-09)

### Release notes

A search restricted to types that exclude releases (for example `types=master`) no longer computes the genre and media facets, or the releases half of the decade facet, over every matching release. Those queries ran concurrently and set a ~0.6 s floor on master search (584 ms for "love" on lux after v0.11.2) although the master query and count take ~40 ms and ~15 ms. For such searches `facets.genre` and `facets.media` are now empty, and the decade facet counts only the requested types (it previously also counted releases the search did not return). Mixed-type searches, results, totals and pagination are unchanged. Same requirement as v0.11.2: database-schema 0.12.0 or later. Cut on the release branch `release/v0.11.x-search` (gm-catalog-api-zi2r only), so it still carries none of the unreleased prototype or Missing/copy source on main.

### Perf

- **search**: skip release facets for searches that exclude releases

## v0.11.2 (2026-11-09)

### Release notes

Search reads the side tables database-schema v0.12.0 maintains instead of the full documents. The genre, decade and media facets and every filtered release branch (year, genre, media, country) read `public.release_search`, and master search, its count, its year filter and the masters half of the decade facet read `public.master_search`. The release facets now count every match instead of the first 10,000 (exact counts; about 0.5-0.8 s per facet for the most common terms on lux). Results are otherwise unchanged. On lux: the "love" genre facet went from 365 ms to 112 ms capped (580 ms uncapped and exact), decade 686 to 209 ms, media 192 to 103 ms, the "love" + Jazz + 1970 + vinyl filtered results 10.4 s to 0.67 s, and ranked master search 140 to 39 ms. Requires database-schema 0.12.0 with `release_search_drift()` and `master_search_drift()` both `(0,0,0)`; on an older schema these queries fail. Cut from v0.11.1 on the release branch `release/v0.11.x-search` with only the search commits (gm-catalog-api-2jka, gm-catalog-api-4asm), so it carries none of the unreleased prototype or Missing/copy serving source on main.

### Refactor

- **search**: split decade facet into masters and releases fragments

### Perf

- **search**: count every match in the release facets
- **search**: serve facets and filtered release branches from release_search
- **search**: read the decade facet's masters half from public.master_search
- **search**: rank master matches from public.master_search

## v0.11.1 (2026-11-08)

### Release notes

The ledger works read with a time window now reads the unwindowed per-work summary when the window holds every event of the filter, which gives an identical result: 2.73 s down to 0.28 s on lux for 2026-11. Otherwise it reads full days from `public.identity_ledger_work_summary_day` and only the edge days from raw events. No new schema floor: this release runs on database-schema v0.11.0, and the rollup path needs a filled `work_summary_day`, which database-schema v0.12.0 requests as a rebuild. Results are unchanged.

### Perf

- **ledger**: read windowed works from the per-day rollup

## v0.11.0 (2026-11-07)

### Release notes

Deploy after database-schema v0.11.0 is applied and `public.release_search` is backfilled: `SELECT * FROM public.release_search_drift()` must return `(0,0,0)`. Unfiltered release search now ranks from that table, so on lux the first `love` search fell from 16.7 s to 0.58 s with identical results. The graph-explorer contract gains `insights_label_longevity` with `include_placeholders` and `limit` (1-200). Label DNA and ledger routes do less work per request. No API shape changes for existing callers.

### Feat

- **insights**: declare label-longevity parameters in the graph-explorer contract

### Perf

- **search**: rank release matches from public.release_search
- **label-dna**: read media family and medium counts in one pass
- **ledger**: compute the windowed works aggregation once

## v0.10.0 (2026-11-07)

This release was first prepared as v1.0.0 because Commitizen took the breaking change past 0.x without major_version_zero. Going to 1.0 is a product decision, so it ships as v0.10.0 and 0.x bumps now stay below 1.0.

### Release notes

No schema change. Breaking for internal callers only: GET /api/internal/insights/rarity-scores is removed, and internal-insights v2 is published while v1 stays frozen for analytics-engine, which no longer calls the route. The rarity membership check runs once per completed run, in the background. The rarity integration tests no longer interfere, so CI is green.

### Feat

- **contracts**: remove the whole-catalog rarity-scores route in internal-insights v2

## v0.9.1 (2026-11-07)

### Release notes

No schema change. The rarity membership check runs once per completed rarity run, in the background, instead of a 4 to 6 s table scan on one request every 15 minutes.

### Perf

- **rarity**: take the membership table scan off the request path

## v0.9.0 (2026-11-06)

### Release notes

Deploy after analytics-engine v0.6.2 and graph-explorer v0.3.3: artists and labels now return a null completeness_pct. Rarity by label and artist runs inside PostgreSQL, about 0.7 s instead of 15.7 s for the largest label. Autocomplete ranks established artists first among equal matches. No schema change.

### Feat

- **explore**: rank established artists first among equal autocomplete matches

### Fix

- **insights**: report null completeness for artists and labels

### Perf

- **rarity**: filter by label and artist inside PostgreSQL

## v0.8.0 (2026-11-06)

### Release notes

No schema change and no required deploy order; deploy catalog-api alone.

- The internal-insights contract is 1.10.0: 1.8.0 gives genre-trends a published 300 s processing budget, 1.9.0 does the same for label-longevity, and 1.10.0 adds `include_placeholders` to label-longevity. analytics-engine's default 900 s read timeout is above every one of these budgets, so no analytics-engine release is needed.
- style-landmarks, style-cotags and label-longevity now complete on the full catalog: each counts one group at a time instead of in one pass. Label-longevity runs under a 300 s budget, and a Neo4j timeout or memory failure on any of the three is a retryable 503, never empty data. Genre-trends does the same.
- The label-longevity route leaves Discogs placeholder labels (such as Not On Label) out by default; `include_placeholders=true` brings them back and every row carries `is_placeholder`.
- `CATALOG_CACHE_VALKEY_HOST` is optional. Unset, the single Valkey client is used exactly as before; set, catalog caches go to a second allkeys-lru instance.

### Feat

- **insights**: leave placeholder labels out of label longevity by default
- **contracts**: pin the MusicBrainz relationship types through the enricher's contract
- **cache**: send catalog caches to a dedicated evicting Valkey

### Fix

- **insights**: count landmarks, co-tags and label longevity one group at a time
- **insights**: run genre trends under a long read budget and fail retryably on timeout
- **admin**: record a finished extraction as completed, not waiting
- **extraction-analysis**: list extraction versions that have no violations
- **cache**: fail an erasure or an invalidation when the cache instance is down

### Perf

- **explore**: label the target of the hub witness query so the planner starts from the indexed node

## v0.7.0 (2026-11-05)

### Release notes

Deploy order: **catalog-api v0.7.0 first, then database-schema v0.7.0 on lux, then analytics-engine v0.6.0.**

- This release pins database-schema v0.7.0 and reads the Identity Ledger by relation name, whatever its kind, so it runs on the v0.6.x materialized views and on the v0.7.0 tables. A catalog-api older than this one answers 503 on the ledger routes once the schema is applied. Applying the schema first is therefore wrong; the first ledger refresh after the schema upgrade rebuilds the tables.
- analytics-engine v0.6.0 writes `label_ids` and `artist_ids` into `insights.release_rarity` and needs contract 1.7.0 (this release) and schema v0.7.0. Run before the schema is live and every rarity run fails with `UndefinedColumn`.
- The rarity table stays empty, and the rarity routes return no rows, until one complete analytics-engine rarity run finishes after both upgrades. The previous table is replaced in one transaction, so nothing partial is ever visible.

### Feat

- **schema**: pin database-schema v0.7.0 and treat the ledger state row as "refreshed"
- **rarity**: emit label_ids and artist_ids in the rarity rows
- **rarity**: page a tier on the leaderboard by an opaque server-made keyset cursor
- **cache**: let a costlier entry evict the lightest one when a cache budget is full
- **insights**: serve the rarity walk as stateless pages, contract 1.6.0
- **import-cache**: alert when a version waits hours on the enricher's maintenance pass
- **telemetry**: time each Cypher statement by its query function name
- **search**: bound search slots and statement time so cold searches cannot starve logins

### Fix

- **rarity**: bind the leaderboard cursor to its tier and reject values Postgres would refuse
- **rarity**: page a tier by keyset with the score bound as REAL
- **autocomplete**: keep a prefix on every token so plain input matches what it did before
- **autocomplete**: lower-case tokens so a typed AND, OR or NOT is a word, not an operator
- **autocomplete**: cut input into analyzer tokens and require all of them
- **cache**: admit on the entity's release count, not on measured latency
- **cache**: keep cheap results from taking cache budget slots
- **recommend**: start label hub paths at the label name and release hub locks by token
- **recommend**: masters in hub scans, placeholder demotion, resumable hub build, lock, one row per neighbour
- **collection**: break gap-page ties on release id
- **credits**: page over distinct credits so every credit appears exactly once; record limit/offset in the contract
- **import-cache**: reset budget indexes, wait for enricher maintenance, make a watcher that cannot start loud
- **insights**: leave the always-zero image field out of the completeness percentage
- **cache**: bound the budgeted caches in bytes as well as keys
- **cache**: apply a key budget to the Explore, trends and strata caches
- **ledger**: find the identity ledger views by name, whatever their relkind
- **telemetry**: name a statement by its first public caller and tag its operation
- **expand**: import time for the cache budget after the genre tree cache left explore.py
- **insights**: stream rarity-scores instead of holding a row per release
- **genre-tree**: retry the first build on a short backoff while no tree exists
- **expand**: cap the number of live expand cache keys globally
- **expand**: write only bounded, expensive expand pages to the shared Valkey
- **explore**: invalidate only once the graph's own extraction latch is complete too
- **explore**: drop Explore and trends caches when a Discogs import completes
- **neo4j**: give every request-path read a 30 s server timeout and map timeouts to 504
- **network**: bound the direct expansion of a hub root and flag the result truncated

### Perf

- **autocomplete**: boost whole-name matches in the Lucene query and pass the limit to Lucene
- **label-dna**: stored identity counts, one year read, one genre and style pass, HAS_STYLE for similar labels behind a completeness marker
- **label-dna**: stored identity counts, one year read, one genre and style pass, HAS_STYLE for similar labels
- **recommend**: exact genres and styles and a stable nearest-100 of artists and labels in explore
- **musicbrainz**: count enrichment status one relationship type at a time, and cache it
- **collection**: cut the page before enriching it in collection, wantlist and gap queries
- **credits**: paginate /api/credits/person with a total and rank second hops before the slice
- **explore**: read an artist's release and label counts from stored stats
- **rarity**: answer by-label and by-artist from an empty rarity table without reading ids from Neo4j
- **network**: skip the live genre read for artists the enricher already swept
- **network**: rank cluster neighbours first, then read primary genre
- **insights**: read each document once in the data-completeness counts
- **explore**: read the enricher's stored counts for node details and expand totals
- **strata**: cache shared-personnel edges by the drawn masters and limit
- **graph**: count each label with a bare aggregation so get_graph_stats uses the count store
- **musicbrainz**: type the artist relationships query on the enricher's types
- **genre-tree**: serve /api/genre-tree from a stored tree rebuilt in the background
- **expand**: order before_year pages by index and cache expand pages in Valkey
- **network**: collect the collaborator set once and return page and total from one statement
- **search**: count totals without ranking or sorting
- **search**: rank before reading documents so common terms stop taking seconds

## v0.6.0 (2026-10-30)

### Feat

- **valkey**: adopt shared Valkey TLS settings from python-libraries
- **valkey**: namespace every key and keep pre-namespace security keys working across the upgrade
- **admin**: refresh the precomputed Identity Ledger after identity runs and loads
- **admin**: read the Identity Ledger list and density from the precomputed views
- **admin**: purge dead-letter queues over AMQP instead of the management API
- **admin**: serve the Identity Ledger as three read-only admin_identity_ledger_* routes
- **identity**: backfill the Identity Ledger's link history from the MusicBrainz full export
- **admin**: persist the extraction source on extraction_history
- **insights**: publish style co-tag pairs and proxy the per-style read, contract 1.5.0
- **insights**: publish landmark masters per style, contract 1.4.0
- **metrics**: read queue history from RabbitMQ /metrics/detailed
- **admin**: add GET /api/admin/auth/session and publish it as admin_session
- **strata**: accept pressing focus cursors and add owned copy ids to signed-in release nodes
- **fit**: add session-only evidence_entries with typed entity ids
- **taste**: add GET /api/user/taste-projection for Taste Strata
- **insights**: add genre_years to style-year-counts, contract 1.3.0
- **insights**: proxy GET /api/insights/style-atlas and add it to the graph-explorer contract
- **insights**: add internal style-year-counts endpoint, contract 1.2.0
- **explore**: cache strata catalogs, refuse roots above 134,051 releases, bound every read
- **explore**: add the strata builder, reads, and GET /api/explore/strata
- **recommend**: serve similar artists from precomputed lists behind a switch
- **telemetry**: make Valkey cache-write failures visible

### Fix

- **valkey**: size the legacy deny window to token lifetimes and run migration once
- **rarity**: exclude zero-master hubs before sibling expansion (#37)
- **rarity**: exclude zero-master sentinel siblings
- **deps**: upgrade msgpack past CVE-2026-114613
- **rarity**: exclude zero-master hubs before sibling expansion
- **activity**: key erasure and export request events on the request, not the account
- **erasure**: record how many idempotency keys an erasure removed
- **activity**: count a retry the schema skipped as a duplicate, not a write
- **insights**: make the analytics-engine client URL configurable
- **performance**: send /api/expand the entity name and flag empty results
- **deps**: regenerate the dependency license inventory after the uv-version bump (#29)
- **admin**: record the extraction run's own source entity types
- **admin**: require explicit extraction source, reject unknown in _extractor_base_url
- **admin**: dispatch extraction triggers to the requested source's extractor
- **deps**: upgrade filelock to 4.2.1 past CVE-2026-112940
- **deps**: upgrade certifi and opentelemetry past PYSEC-2026-4320 and CVE-2026-114603
- **syncer**: keep stored date_added when a synced item omits it
- **valkey**: return 503 and keep state consistent when Valkey rejects writes
- **auth**: write password_changed marker before committing password changes
- **licenses**: synchronize locked dependency notice versions

### Refactor

- **identity**: expose the identity-maintenance system actor helper
- **admin**: retire the PostgreSQL metrics collector and history routes

### Perf

- **credits**: serve the role leaderboard from precomputed credit counts
- **admin**: add a deterministic Identity Ledger scale generator and harness

## v0.5.0 (2026-10-05)

### Feat

- **valkey**: migrate catalog client preserving security and compatibility (#20)
- **valkey**: migrate catalog client and operator names preserving security contracts
- **lookup**: resolve UPC-A, EAN-13, and zero-led GTIN-14 barcodes as one GTIN (#15)
- **lookup**: resolve barcode UPC-A and EAN-13 forms as one GTIN
- **lookup**: add LookupMatch and an additive matches field
- **lookup**: add batched multi-form provider_alias resolution
- **recommend**: score every shared-signal artist for similar-artist candidates
- **identity**: merge re-attached items and remove the dependents guard
- **identity**: add the native-id merge steps and their exact revert
- **privacy**: erase and export the catalog-item merge ledger
- **identity**: re-attach and project gm_id on a completed Discogs extraction latch
- **identity**: re-attach load-order-split catalog items to their Discogs native id
- **identity**: add a read-only census of load-order-split catalog items
- **explore**: add PostgreSQL exploration query family
- **recommendations**: move fit and recommendation reads to postgres
- **collection**: move read families to postgres
- **label-dna**: add postgres backend family
- **credits**: route the credits router through the graph-backend seam
- **graph-backend**: register the credits family behind a protocol
- **credits**: answer the credits family from postgres
- **paths**: serve bounded traversals from postgres
- **musicbrainz**: serve enrichment reads from postgres
- **insights**: serve graph computations from postgres
- **graph**: register the rarity family in the backend seam
- **rarity**: answer the rarity signal batch from postgres
- **graph-backend**: register the vertex-lookup and store-statistics families
- **admin**: add the postgres storage-panel query, replacing apoc.meta.stats
- **catalog**: add postgres year-range and graph-stats lookups
- **gap**: add postgres label/artist/master metadata lookups
- **collaborators**: add the postgres artist-identity lookup for the Explore endpoint
- **explore**: apply the backend-neutral error mapping to one_hop_collaborators
- **api**: serve autocomplete through the graph-backend seam
- **autocomplete**: answer the name searches from the trigram indexes
- **nlq**: route the get_collaborators tool through the graph-backend seam
- **explore**: route get_collaborators/count through the graph-backend seam
- **graph**: register the one_hop_collaborators family on the seam
- **collaborators**: add the one-hop GRAPH_TABLE backend over graph.catalog
- **graph**: map PostgreSQL statement timeouts to the same 504 as Neo4j
- **network**: serve the collaborators family from graph.catalog with GRAPH_TABLE
- **graph**: introduce GRAPH_BACKEND setting and a per-family backend selector

### Fix

- **parity**: reinstate the wpku family registrations dropped by the main refresh
- **identity**: write the re-attachment run's audit entry before its identity writes (#14)
- **identity**: write the re-attachment run's audit entry before its identity writes
- **build**: merge the duplicated ruff per-file-ignores table
- **recommend**: restore the min-releases floor and measure realistic latency
- **explore**: follow alias-to-primary edge direction
- **network**: serve artist centrality through selected backend
- **explore**: route REST and NLQ through selected backend
- **tests**: remove catalog integration volumes
- **credits**: cover the backend error mapping, and stop it colliding
- **rarity**: allow postgres mode without neo4j
- **rarity**: call every family function with the family handle
- **explore**: patch the identity lookup's actual backend after 91a.2
- **graph**: separate backend unavailability from query timeouts

### Refactor

- **graph**: remove the SQL PGQ backend
- **rarity**: drive the signal batch off a backend-neutral walk

### Perf

- **recommend**: cap and parallelize similar-artist candidate profiling

## v0.4.0 (2026-09-15)

### Feat

- **activity**: record fit impressions against the literal fit surface
- **fit**: add structured evidence_items beside each component's sentences

## v0.3.0 (2026-09-15)

### Feat

- **search**: add the country facet and identifiers, companies, and country on release detail
- **lookup**: resolve barcodes, catalogue numbers, and matrix inscriptions through provider_aliases
- **fit**: serve GET /api/fit/release/{release_id} with caching and impressions
- **fit**: implement the CrateFit v0 scoring with evidence and confidence
- **fit**: add the collection id-set and release-context queries
- **evaluation**: add the time split, metrics, report recipe, and snapshot
- **evaluation**: freeze the heuristic weights as a versioned baseline
- **evaluation**: answer the query shapes from an in-memory golden graph
- **evaluation**: add the format-balanced synthetic golden set

## v0.2.0 (2026-09-14)

### Feat

- **auth**: accept scoped app tokens on the activity, consent, and observation routes
- **contracts**: publish the identity and activity consumer contracts
- **api**: add the erasure and export endpoints with cross-store closure
- **api**: add the consent endpoints
- **api**: log search events, recommendation impressions, and outcomes
- **activity**: add the in-process activity recorder
- **sync**: resolve native ids, mint owned copies and snapshots, and emit change events
- **api**: expose native ids on responses and add copy observations
- **identity**: add the gm_id projection job with admin trigger and CLI
- **telemetry**: open the api.sync and api.nlq spans and sample event-loop lag
- **contracts**: declare the unmapped media route for the console
- **admin**: aggregate unmapped media names per provider
- **node**: attach the canonical media block to release node responses
- **contracts**: publish media-aware consumer contracts and media-neutral docs
- **nlq**: expose media as a filter dimension and gap-tool parameter
- **collection**: add media filters and the collection media endpoint
- **rarity**: split scoring into a media-neutral core and per-family extensions
- **search**: add a media facet and filter to search
- **sync**: store canonical media on collection and wantlist sync
- **label-dna**: report media profiles by family and medium
- **telemetry**: export OpenTelemetry metrics from catalog-api

### Fix

- **sync**: conform change event payloads to the published schemas
- **contracts**: correct audit provenance and docs
- **ci**: accept commitizen's no-eligible-commits bump-preview state
- **build**: use uv run python for check-contracts in source-check
- **ci**: use public python libraries

### Refactor

- **auth**: centralize JWT validation policy
- **ci**: normalize validation recipes
- **api**: clarify composition lifecycle
- **extraction**: separate routing policy
- **queries**: consolidate neo4j templates

## v0.1.1 (2026-08-31)

### Fix

- **ci**: accept release-boundary bump states

## v0.1.0 (2026-08-31)

The `v0.1.0` workflow failed before publishing artifacts or images. The tag is retained as an immutable record of that release attempt.
