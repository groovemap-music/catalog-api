# GrooveMap catalog API service

Repository-wide configuration, operations, and design guidance is indexed in
[`docs/README.md`](../docs/README.md).

Provides user account management, JWT authentication, and Discogs OAuth 1.0a integration for GrooveMap.

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Configuration](#configuration)
- [Operator Setup](#operator-setup)
- [API Endpoints](#api-endpoints)
  - [Authentication](#authentication)
  - [Password Reset](#password-reset)
  - [Two-Factor Authentication (TOTP 2FA)](#two-factor-authentication-totp-2fa)
  - [Discogs OAuth](#discogs-oauth)
  - [Graph Queries](#graph-queries)
  - [Discography Strata](#discography-strata)
  - [Collection Sync](#collection-sync)
  - [User Collection](#user-collection)
  - [Observations](#observations)
  - [Activity, Consent, Erasure, and Export](#activity-consent-erasure-and-export)
  - [App Tokens](#app-tokens)
  - [Collection Gap Analysis](#collection-gap-analysis)
  - [Snapshots](#snapshots)
  - [Unified Search](#unified-search)
  - [Identifier Lookup](#identifier-lookup)
  - [Path Finder](#path-finder)
  - [Collaborators](#collaborators)
  - [Collaboration Network](#collaboration-network)
  - [Recommendations](#recommendations)
  - [Genre Tree](#genre-tree)
  - [Graph Statistics](#graph-statistics)
  - [Time travel](#time-travel)
  - [Analytics results](#analytics-results)
  - [Natural Language Queries (NLQ)](#natural-language-queries-nlq)
  - [Release Rarity Scoring](#release-rarity-scoring)
  - [Label DNA](#label-dna)
  - [Taste Fingerprint](#taste-fingerprint)
  - [Taste Projection](#taste-projection)
  - [Collection Timeline](#collection-timeline)
  - [Credits & Provenance](#credits--provenance)
  - [MusicBrainz Enrichment](#musicbrainz-enrichment)
  - [Media mapping coverage](#media-mapping-coverage)
  - [The Identity Ledger](#the-identity-ledger)
  - [Internal analytics computation](#internal-analytics-computation)
  - [Health](#health)
- [Development](#development)
- [Container image](#container-image)
- [Database Schema](#database-schema)
- [Deprecations](#deprecations)
- [Security](#security)
- [Monitoring](#monitoring)

## Overview

The API service:

- Handles user registration and password-based login
- Issues and validates HS256 JWT access tokens
- Manages the Discogs OAuth 1.0a flow for users (OOB by default, registered callback when configured)
- Stores Discogs OAuth access tokens in PostgreSQL
- Reads Discogs app credentials from the `app_config` table (set via the `catalog-setup` CLI)

Catalog data arrives through independently owned
[`discogs-ingestion`](https://github.com/groovemap-music/discogs-ingestion) and
[`musicbrainz-ingestion`](https://github.com/groovemap-music/musicbrainz-ingestion) event
contracts. Their source-matching graph enrichers and SQL loaders populate the stores this API
reads; Catalog API does not schedule or coordinate those producers.

## Architecture

- **Language**: Python 3.14 (managed runtime: 3.14.7)
- **Framework**: FastAPI with async PostgreSQL (`psycopg3`)
- **Cache**: Valkey (OAuth state, graph snapshot persistence, JWT revocation blacklist)
- **Database**: PostgreSQL 18
- **Auth**: HS256 JWT with PBKDF2-SHA256 password hashing
- **Service Port**: 8004
- **Health Port**: 8005

## Configuration

Environment variables:

```bash
# PostgreSQL connection
POSTGRES_HOST=postgres
POSTGRES_USERNAME=groovemap
POSTGRES_PASSWORD=groovemap
POSTGRES_DATABASE=groovemap

# Neo4j connection (required — used by graph queries, sync, and recommendations)
NEO4J_HOST=neo4j
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=groovemap

# Valkey (OAuth state + JTI blacklist storage)
VALKEY_HOST=valkey

# JWT signing secret
JWT_SECRET_KEY=your-secret-key-here

# Discogs API
DISCOGS_USER_AGENT="GrooveMap-catalog-api/1.0 +https://github.com/groovemap-music/catalog-api"

# HKDF master encryption key (derives OAuth + TOTP keys; generate with:
# python -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
# Required to link Discogs and for TOTP 2FA. Without it the service starts with a warning, linking Discogs
# answers 503 and 2FA is disabled; nothing is stored in clear text.
ENCRYPTION_MASTER_KEY=your-base64-master-key-here

# Optional — allow public sign-ups via POST /api/auth/register (default false: refused with 403; create the first account with catalog-admin-setup)
# REGISTRATION_ENABLED=false

# Optional — Resend email for password reset notifications (when not set, no email is sent; only a "reset link generated" log line is written and the link itself is never logged)
# RESEND_API_KEY=your-resend-api-key
# RESEND_SENDER_EMAIL=noreply@yourdomain.com
# RESEND_SENDER_NAME=GrooveMap

# Optional — CORS
CORS_ORIGINS="http://localhost:8003,http://localhost:8006"  # Comma-separated allowed origins

# Optional — Snapshot settings
SNAPSHOT_TTL_DAYS=28     # Default: 28 days
SNAPSHOT_MAX_NODES=100   # Default: 100 nodes per snapshot

# Optional
JWT_EXPIRE_MINUTES=30     # Default: 30 minutes
LOG_LEVEL=INFO
```

This block is a starting point, not the full list. [`docs/configuration.md`](../docs/configuration.md)
is the complete reference, including `INSIGHTS_INTERNAL_SECRET` (required for the internal
analytics routes), `DISCOGS_OAUTH_CALLBACK_URL`, `APP_BASE_URL`, and the identity and
similar-artist settings.

### JWT Authentication

All tokens are HS256 JWTs containing:

- `sub`: User UUID (PostgreSQL `users.id`)
- `email`: User email address
- `iat`: Issued-at timestamp
- `exp`: Expiry timestamp
- `jti`: Unique token ID, used for logout revocation (blacklisted in Valkey)

The API handles JWT validation locally; `JWT_SECRET_KEY` remains inside the catalog-api boundary.
All JWT consumers delegate token-purpose allowlisting and revocation policy to
`api.dependencies.validate_token`; new routers must import that shared boundary instead of
decoding tokens locally.

### Discogs OAuth Flow

The API implements a Discogs OAuth 1.0a flow. With `DISCOGS_OAUTH_CALLBACK_URL` unset it uses
the OOB (out-of-band) verifier flow; when set it sends users through the registered callback:

1. **Start**: `GET /api/oauth/authorize/discogs` — requests a token from Discogs and returns an authorization URL and state token. State is stored in Valkey with a TTL.
1. **Authorize**: User visits the Discogs URL and approves access, receiving a PIN verifier code.
1. **Complete**: `POST /api/oauth/verify/discogs` — exchanges the verifier for a permanent access token, which is stored in the `oauth_tokens` table.

After the flow, the API uses these tokens to synchronize the user's Discogs collection and
wantlist directly. Both sync paths compute the ADR 0007 canonical `media` block from the raw
Discogs API format objects (via `common.media.map_discogs_formats`) and store it in the
`media` JSONB column on `user_collections` / `user_wantlists`, alongside the existing
(deprecated) `formats` / `format` columns, which are unchanged.

## Operator Setup

Before users can connect their Discogs accounts, an operator must configure the Discogs app credentials.

### 1. Register a Discogs Developer App

Go to <https://www.discogs.com/settings/developers> and create a new application to obtain a **Consumer Key** and **Consumer Secret**.

### 2. Store Credentials via the CLI

The `catalog-setup` CLI is included in the API container:

```bash
# Set credentials: prompts for the consumer key and secret without echoing them
docker exec -it <api-container> catalog-setup --set

# Verify (values are masked)
docker exec <api-container> catalog-setup --show
```

For non-interactive use, `--set` reads `DISCOGS_CONSUMER_KEY` and `DISCOGS_CONSUMER_SECRET`
from the container environment, or `DISCOGS_CONSUMER_KEY_FILE` and
`DISCOGS_CONSUMER_SECRET_FILE` (the usual `_FILE` secret-mount convention), and prompts only
for values that are not set. Surrounding whitespace is stripped, and an empty value is
rejected without writing anything.

The values are deliberately not accepted as command-line arguments: arguments are readable by
any process through `/proc/*/cmdline` and are saved in shell history (including your local
history when you run `ssh host 'docker exec ...'`). The former `--consumer-key` and
`--consumer-secret` options are refused with an error, and nothing is written.

The CLI upserts the values into the `app_config` table using the container's existing database connection environment variables, encrypting them first. It refuses to store them when `ENCRYPTION_MASTER_KEY` is not set. No service restart is required.

### 3. Verify

After running `--show`, output should resemble:

```
discogs_consumer_key:    ab********************cd
discogs_consumer_secret: ef********************gh
```

### Error Without Credentials

If a user attempts to start the Discogs OAuth flow before credentials are configured, the API returns `503` with:

```json
{
  "detail": "Discogs app credentials not configured. Ask an admin to run catalog-setup on the API container."
}
```

### Backfilling `media` on Existing Sync Data

Rows synced before the `media` column existed have `media IS NULL`. The `catalog-media-backfill`
CLI is a one-shot tool, included in the API container, that fills them in:

```bash
# Backfill both user_collections and user_wantlists
docker exec <api-container> catalog-media-backfill

# Only one table, or a smaller/larger batch size
docker exec <api-container> catalog-media-backfill --collection-only
docker exec <api-container> catalog-media-backfill --wantlist-only
docker exec <api-container> catalog-media-backfill --batch-size 200
```

It reads a batch of rows with `media IS NULL`, computes the media block, and writes the batch
back, repeating until none remain. `user_collections` rows are mapped from the raw Discogs API
`formats` column via `map_discogs_formats`; `user_wantlists` rows only ever kept the first
format's name (the deprecated `format` column), so they're mapped via the best-effort
`legacy_format_names_to_media` helper instead. Because only `media IS NULL` rows are ever
selected, the command is idempotent — safe to re-run, and safe to run alongside new syncs
(which always write `media` themselves).

### Projecting `gm_id` onto Neo4j Nodes

[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
demotes provider identifiers to evidence: PostgreSQL's `provider_aliases` table is the
authority for native identity, and Neo4j nodes carry an additive `gm_id` property that is
only ever a projection of it. `run_gm_id_projection` (`api/projection.py`) keeps that
projection current — for each catalog kind (artist, label, master, release) it pages the
currently-valid Discogs aliases with a keyset cursor on `external_id` and, per page, runs
one `UNWIND` Cypher statement that sets `gm_id` on the matching nodes. The job's scope is
that one property: it creates no node, writes no relationship, and touches no other
property, so a failed or lagging run leaves a stale property rather than a mutated graph.

Two ways to run it:

- **Admin API**: `POST /api/admin/identity/project` (admin JWT required) starts the job as
  a tracked background task and returns `202` immediately with a job id:

  ```bash
  curl -X POST -H "Authorization: Bearer <admin-jwt>" \
    https://api.groovemap.music/api/admin/identity/project
  # {"id": "...", "status": "running"}
  ```

- **CLI**: `catalog-identity-projection` is a one-shot tool, included in the API container,
  that runs the job once and prints the per-label counts:

  ```bash
  docker exec <api-container> catalog-identity-projection
  docker exec <api-container> catalog-identity-projection --batch-size 500
  ```

Both entry points call the same `run_gm_id_projection`, so the API trigger and the CLI stay
behaviorally identical. Re-running is safe: nodes without a currently-valid alias are simply
not matched, and a node whose `gm_id` is already correct is set to the same value again.

### Re-attaching Load-Order-Split Catalog Items

[ADR 0014 section 8](https://github.com/groovemap-music/design/blob/main/docs/adr/0014-cross-catalog-edition-candidates.md)
repairs a split the loaders cannot heal. When a MusicBrainz release, release group, artist, or
label loads before the Discogs row its `discogs_*_id` names, it mints its own native id; the
Discogs row later mints a second one, and `attach_aliases` never overwrites. `api/reattach.py`
finds every such row — its Discogs alias resolves to a different native id than its
`musicbrainz` alias — and, per item in one transaction, closes every current alias on the split
native id, re-inserts the same aliases against the Discogs native id as `source = 'catalog'`,
and sets that MusicBrainz row's `gm_item_id`.

The same transaction then merges the split item into the Discogs item, per
[ADR 0009's 2026-09-25 amendment](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md#2026-09-25-superseded-catalog-items-and-native-id-merge)
(`api/catalog_merge.py`):

1. It locks both `catalog_items` rows, in id order. The split item is locked `FOR UPDATE`, so
   no copy or artifact can be created against it mid-move. The Discogs item is locked
   `FOR NO KEY UPDATE`.
2. It opens a `catalog_item_supersessions` row (`cause = 'catalog_reattachment'`, and
   `decision_ref` is the run's `admin_audit_log` entry). It also compresses chains, so
   resolution stays one hop.
3. It re-points `artifacts.item_id` and `owned_copies.item_id` from the split item to the
   survivor, and writes every moved row to `catalog_item_moves` with its owner.
4. It recomputes the `gm_item_id` caches (the entity tables, `user_collections`, and
   `user_wantlists`) from the moved aliases.

The former native id is kept, never deleted, and `public.resolve_catalog_item` resolves it to
the survivor. A merge changes only a user-owned row's item reference: no user-authored value,
id, or owner. It emits no event. Observations and snapshots are not touched, because copies
and artifacts keep their ids. `revert_supersession` reverses a merge exactly, for the future
promotion revert: it moves back only the ledgered rows still on the survivor.

The dependents guard is gone: it was removed in the same change that added the merge. A split
item with dependents is now merged, not skipped. A skip wrote nothing, so the first run after
this change merges every item earlier runs skipped for dependents. Compare its
`merged_with_dependents` count against those runs' `guard_reasons.dependents`.

It still skips and reports, without modifying, any split native id that holds a `discogs` or
another row's alias (a real item, not an orphan), or that holds an alias whose source is not
`catalog`. A merge that cannot happen rolls the whole item back and is counted as failed: the
kinds differ, the Discogs item is itself superseded, or the split item already resolves
elsewhere. A barcode or catalogue
number the MusicBrainz side won moves to the Discogs item; if the Discogs item already holds a
current alias for the same value it is not duplicated, and the split row stays closed. The
module docstring documents the lock order and why a concurrent loader attach converges.

**Dry run is the default.** A dry run only runs the read-only census. Per kind, it reports:

- split items;
- guarded items, by reason;
- items with dependents, by table;
- `will_move`: among eligible items, how many have dependents and how many artifact and
  owned-copy rows the merge will re-point;
- identifier aliases the split items hold, and how many of those the Discogs record also
  carries;
- Discogs ids that resolve to nothing yet.

Writing needs an explicit flag. Every applying run writes one `admin_audit_log` entry under
its job id, the id its supersessions name. The entry is written first, as
`identity.reattach.started`, before any identity write; if it cannot be written, the run does
not start and changes nothing. When the run finishes, the entry becomes
`identity.reattach.apply` with per-kind outcomes: supersessions opened, chains compressed, rows
moved and caches recomputed per table, and `merged_with_dependents`. It holds counts only,
never a user id or a user-owned row id, because that table outlives erasure. A run that fails
becomes `identity.reattach.failed`. If that last update itself fails, the entry stays
`identity.reattach.started` and an error is logged, so a supersession's `decision_ref` always
names a real entry. Re-running is safe: a repaired item is no longer split, and a
guarded item is skipped again.

- **Admin API**: `POST /api/admin/identity/reattach` (admin JWT required) returns `202` with a
  job id; add `?apply=true` to write. The census and per-item outcomes are logged.

  ```bash
  curl -X POST -H "Authorization: Bearer <admin-jwt>" \
    "https://api.groovemap.music/api/admin/identity/reattach?apply=true"
  # {"id": "...", "status": "running", "apply": true}
  ```

- **CLI**: `catalog-identity-reattach` prints the census; `--apply --admin-id <uuid>` writes,
  auditing the run against that admin:

  ```bash
  docker exec <api-container> catalog-identity-reattach
  docker exec <api-container> catalog-identity-reattach --apply --admin-id <admin-uuid>
  ```

**After an applying run, trigger the `gm_id` projection** (`POST /api/admin/identity/project` or
`catalog-identity-projection`, above) so the graph follows the alias table.

### Running Both Automatically After Each Discogs Import

Set `IDENTITY_AUTO_REATTACH_ENABLED=true` and the API runs the re-attachment (apply), refreshes
the Identity Ledger, and then runs the `gm_id` projection by itself, once per completed Discogs
extraction. It is off by default;
`IDENTITY_AUTO_REATTACH_INTERVAL` (seconds, default `300`) sets how often it polls.
`api/reattach_trigger.py`'s module docstring has the full design.

- **Trigger.** It reads `public.loader_extraction_latch` (declared by `database-schema`,
  written by `discogs-sql-loader`) and writes nothing there. An extraction is complete when
  its `loader = 'discogs'` row's `signals` holds `artists`, `labels`, `masters`, and
  `releases`. Only the newest complete extraction is a candidate: both jobs cover the whole
  catalog, so one run after the latest import covers earlier ones too, and enabling the
  watcher on an already-imported deployment runs it once. Until the relation exists the
  watcher idles.
- **Exactly once, across restarts and replicas.** Each poll takes a PostgreSQL advisory lock
  (`pg_try_advisory_lock`); a replica that cannot take it skips the poll. The holder checks
  the handled marker again under the lock, writes the run's entry, runs both jobs, turns the
  entry into the marker, and unlocks. A failure, or a process that dies mid-run, leaves no
  marker, so the next poll by any
  replica retries it. Both jobs are safe to re-run.
- **Handled marker and audit.** Each run writes one `admin_audit_log` entry with
  `target = 'discogs:<version>'`. Its row id is the run's job id, which the run's
  supersessions name as `decision_ref`, so it is written before the re-attachment as
  `identity.reattach.auto.started`; if it cannot be written, the run does not start. A
  finished run updates it to `action = 'identity.reattach.auto'`, with the per-kind
  re-attachment outcomes and projection counts in `details`. That entry is the durable
  handled marker, so no new table is needed. A failed run updates it to
  `identity.reattach.auto.failed`. Neither the started nor the failed entry is the marker, so
  such a run is retried, under a new job id and entry; the earlier entry stays, and its
  supersessions' `decision_ref` still resolves.
- **System actor.** The CLI requires `--admin-id` and the endpoint uses the caller's JWT
  because there a person decides to write. Here nobody does, so automatic runs are recorded
  against a reserved system user, `identity-maintenance@system.groovemap.invalid`, that the
  watcher creates on first use with a fixed id. It is inactive, not an admin, and has a
  password hash that matches no password, so it cannot log in or call admin routes. It is
  also counted in the admin dashboard's `total_users`.

### Backfilling the Identity Ledger from the MusicBrainz Full Export

`public.identity_link_events` (declared by `database-schema`) is the Identity Ledger's dated
link history: one row per change of a MusicBrainz row's Discogs link. From the first catalog
load onward, `musicbrainz-sql-loader` records those changes exactly as it loads each dump. The
history before that comes from the `catalog-identity-ledger-backfill` CLI, a one-shot tool
included in the API container.

**When to run it: once, after the first catalog load, with the latest full export.** The
command reads the `LATEST` file in the MetaBrainz full-export directory unless `--export` names
one. It does not need to run again: the loader records every later change.

```bash
# Dry run: stream and verify the latest full export, print what would be written
docker exec <api-container> catalog-identity-ledger-backfill

# Write the events
docker exec <api-container> catalog-identity-ledger-backfill --apply

# A named export, a mirror, or a smaller/larger insert batch
docker exec <api-container> catalog-identity-ledger-backfill --export 20261024-102842 --apply
docker exec <api-container> catalog-identity-ledger-backfill --base-url https://mirror.example/fullexport
docker exec <api-container> catalog-identity-ledger-backfill --apply --batch-size 2000
```

**Its events are dated from the MusicBrainz full export. They are not GrooveMap's own
record.** Every row it writes has `dated_from = 'musicbrainz_fullexport'`, and the full-export
name as `source_ref`. A reader must keep these apart from the `groovemap_load` rows the loader
records. Only releases are dated (`entity_kind = 'release'`), one `link_added` event per
release with a current Discogs link. The date is spike `gm-design-6b8u`'s proxy 2: the
earliest creation bound of the release's Discogs links, where a link row's creation bound is
the minimum `last_updated` over every release-URL row with the same or a higher id. Out of
sample it scored precision 0.912 and recall 0.9771. About 9% of the dates belong to an older
link whose row MusicBrainz replaced, and links removed before the export are missing, so the
older months are lower bounds. A link with no timestamp at or after its row is undated and
gets no event.

- **Streamed, verified, never on disk.** Only `mbdump.tar.bz2` is read (about 7 GB). It is
  streamed over HTTPS, hashed, decompressed, and read in one pass; no byte of it is written to
  a file. Its SHA-256 must match the export's `SHA256SUMS`, and a mismatch, or a file too
  corrupt to read, stops the run before anything is written.
- **Bounded memory.** It keeps only the five tables it needs, as compact arrays: about 24
  bytes per `l_release_url` row, 20 per `release` row, 12 per Discogs release URL, and 8 per
  `link` row, plus sorting space for the Discogs links. The unit test bounds the peak at 2 MiB
  plus 96 bytes per release-URL row, release row, and Discogs release URL. Every other table
  streams through without being kept.
- **Dry run is the default.** A dry run connects to no database. It prints the release-URL
  rows read, the Discogs release links and the releases they link, the events it would write,
  the undated links, the date range, and the events per year.
- **One audit entry.** An applying run writes one `admin_audit_log` entry against the reserved
  identity-maintenance system actor (see above), with
  `target = 'musicbrainz-fullexport:<export>'`. Every event names it as `decision_ref`, so it
  is written first, as `identity.ledger.backfill.started`. It becomes
  `identity.ledger.backfill`, with counts only, when the run finishes, or
  `identity.ledger.backfill.failed`.
- **Idempotent.** A finished `identity.ledger.backfill` entry for the export is the handled
  marker: a second `--apply` of the same export finds it before downloading anything and writes
  nothing. A run that failed can be run again. Its inserts are
  `ON CONFLICT ON CONSTRAINT identity_link_events_idempotence_key DO NOTHING`, so the rows the
  failed run wrote stay, still naming its entry, and only the missing ones are added.

`api/ledger_backfill.py`'s module docstring has the full design, and
[ADR 0016's 2026-10-24 amendment](https://github.com/groovemap-music/design/blob/main/docs/adr/0016-strata-graph-view.md#2026-10-24-concept-ds-backfill-branch-and-m6)
records the decision.

### Keeping the Identity Ledger Fresh

The Identity Ledger's works list and density read four materialized views that
`database-schema` declares, and `identity_ledger_refresh(source_watermark)` rebuilds them
(see [The Identity Ledger](#the-identity-ledger)). `database-schema` never calls that function,
so catalog-api triggers every refresh, and no loader needs a change. `api/ledger_refresh.py`'s
module docstring has the full design.

- **Inline, after re-attachment and backfill runs.** Every applying re-attachment run (the
  `catalog-identity-reattach --apply` CLI, `POST /api/admin/identity/reattach?apply=true`, and
  the automatic trigger) and every applying `catalog-identity-ledger-backfill --apply` refreshes
  the views itself, after its audit entry is final and before it reports done. A failed run
  refreshes too, because its items or batches commit one at a time. The refresh adds its own
  duration to the run: on the first real catalog (2026-11-07) a refresh averaged 354 s over four
  calls, three of which ran the full rebuild (379 s each on average).
- **After loads, by change detection.** A background poll sums `n_tup_ins + n_tup_upd +
  n_tup_del` from `pg_stat_user_tables` over the ledger's sources (`provider_aliases`,
  `catalog_items`, `catalog_item_supersessions`, `identity_link_events`, `graph.derived_from`,
  and `musicbrainz.releases`). Each refresh stores that sum as its `source_watermark`. The poll
  refreshes when the sum has changed and has then stopped moving for the quiet interval, or when
  it has changed and the last refresh is older than the maximum staleness. It also builds any
  unpopulated view at once, so a new deployment answers the ledger routes after one poll
  instead of `503`. A statistics reset (crash, `pg_stat_reset`) changes the sum, which costs at
  most one extra refresh.
- **One refresh at a time.** Every refresh holds a PostgreSQL transaction-level advisory lock.
  An inline refresh waits for it. A poll only tries it, so a replica that cannot take it skips
  that poll, and the holder re-reads the stored watermark under the lock so it does not repeat
  a refresh another replica just made.
- **A failed refresh never fails a run.** It is logged at error level with
  `alert=identity_ledger_refresh_failed` and counted by the
  `groovemap.api.identity_ledger.refreshes` counter (`trigger` is `reattach`, `backfill`, or
  `poll`; `outcome` is `success` or `failed`). The views keep the previous refresh's rows, and
  `refreshed_at` shows how old they are.

| Variable | Default | Meaning |
| --- | --- | --- |
| `IDENTITY_LEDGER_REFRESH_ENABLED` | `false` | Run the change-detection poll. The inline refreshes run either way. |
| `IDENTITY_LEDGER_REFRESH_INTERVAL` | `300` | Seconds between polls (at least 1) |
| `IDENTITY_LEDGER_REFRESH_QUIET` | `600` | Seconds the source watermark must hold still after a change before the poll refreshes |
| `IDENTITY_LEDGER_MAX_STALENESS` | `21600` (6 h) | Age of the last refresh after which the poll refreshes a changed ledger even while writes continue |

**How stale the ledger can be.** With the defaults:

| After | At most | With the defaults |
| --- | --- | --- |
| A re-attachment or backfill run | Nothing beyond the refresh itself: the run returns once its changes are in the views | 0 |
| The last write of a load | Quiet interval + one poll interval + one refresh | 10 + 5 min + the refresh (about 6 min on the first real catalog, measured 2026-11-07) |
| A write during a load still writing | Maximum staleness + one poll interval + one refresh | 6 h + 5 min + the refresh |
| Any write, with the poll disabled | Until the next re-attachment or backfill run | Unbounded |

## API Endpoints

The operator console's admin routes (session, extractions, audit log, DLQ purge, and extraction
analysis) are documented in the [admin guide](../docs/admin-guide.md); this section covers
the rest.

### Authentication

| Method | Path                 | Auth Required | Rate Limit | Description                      |
| ------ | -------------------- | ------------- | ---------- | -------------------------------- |
| POST   | `/api/auth/register` | No            | 3/min      | Register a new user account      |
| POST   | `/api/auth/login`    | No            | 5/min      | Login and receive JWT token      |
| POST   | `/api/auth/logout`   | Yes           | —          | Revoke JWT token (JTI blacklist) |
| GET    | `/api/auth/me`       | Yes           | —          | Get current user details, and `client_address`, the address the service resolved for this request (`no-store`; never logged or stored) |
| POST   | `/api/auth/change-password` | Yes     | 5/min      | Change password and revoke older sessions |

### Password Reset

| Method | Path                      | Auth Required | Rate Limit | Description                         |
| ------ | ------------------------- | ------------- | ---------- | ----------------------------------- |
| POST   | `/api/auth/reset-request` | No            | 3/min      | Request a password reset email/link |
| POST   | `/api/auth/reset-confirm` | No            | 5/min      | Confirm password reset with token   |

Without `RESEND_API_KEY` no reset email can be sent, and `reset-request` answers `503` telling the
user to ask the operator. The operator resets the password with
`catalog-admin-setup --reset-password <email>`, which never changes the account's operator rights
(`--email` is the separate command that creates or promotes an operator); see the
[admin guide](../docs/admin-guide.md#operator-accounts-and-password-resets).

**Every password write ends every session of the account.** `change-password`, `reset-confirm`
and both CLI commands set `password_changed_at`, revoke every app token of the account, and stamp
`password_changed:<user id>` in Valkey with the time of the change to the microsecond. Every JWT
whose `iat` (also microseconds) is at or before it is refused. Signing in with the new password
right after the change works; a sign-in that was already checking the old hash while the change
committed answers `503` with `Retry-After: 1` and "please sign in again", never a claim that the
password is wrong.

The marker is the first check, not the one sessions depend on. Each access, admin and 2FA-challenge
token carries `pwc`, the account's `password_changed_at` as its sign-in read it (microseconds since
the epoch, 0 before any change). The `users` row that every access and admin request already reads
also gives the current `password_changed_at`, and a token naming an earlier value is refused (`401`).
The two values both come from PostgreSQL's clock, so the API's clock plays no part, and sessions end
however long the marker lives. A password write only ever moves `password_changed_at` forward.
Tokens issued before `pwc` existed fall back to `iat <= password_changed_at`.

**A token cannot be minted past a change.** `POST /api/user/app-tokens` inserts in one statement that
locks the account row (`FOR SHARE`). It creates nothing (`401`) unless the account is active and its
password is the one the session signed in with. A password write, an erasure (which soft-erases the
row before deleting the account's tokens) and a deactivation all update that row first, so whatever
the interleaving, a mint either lands before the change and is revoked by it, or waits for the change
and is refused.

**An account that is no longer active holds no session.** Every access token is checked against
its account's `users` row on each request: once `is_active` is false (account erasure, or an
operator's update by hand) every session of the account answers `401` ("Account is not active"),
its app tokens are refused, and nothing it sends writes a row.

### Two-Factor Authentication (TOTP 2FA)

Requires `ENCRYPTION_MASTER_KEY` to be configured. Setup, confirm, and disable require JWT
authentication. Verify and recovery complete a login instead: they take the short-lived
`challenge_token` that `/api/auth/login` returns for a 2FA account, not a JWT.

| Method | Path                     | Auth Required   | Rate Limit | Description                          |
| ------ | ------------------------ | --------------- | ---------- | ------------------------------------ |
| POST   | `/api/auth/2fa/setup`    | Yes             | —          | Generate TOTP secret and QR code URI |
| POST   | `/api/auth/2fa/confirm`  | Yes             | —          | Confirm 2FA setup with TOTP code     |
| POST   | `/api/auth/2fa/verify`   | Challenge token | 10/min     | Verify TOTP code during login        |
| POST   | `/api/auth/2fa/recovery` | Challenge token | 5/min      | Use a recovery code to bypass 2FA    |
| POST   | `/api/auth/2fa/disable`  | Yes             | —          | Disable 2FA for the account          |

**Each code works once.** A code is accepted for the current 30-second step and one step either
side, and every route that accepts one (verify, confirm, disable, admin login, account erasure)
also requires its step to be newer than the last step accepted for that account. Sending the same
code again, even with a new challenge token, or sending an older code after a newer one, gets the
same "Invalid TOTP code" answer as a wrong code, and on verify and admin login it counts toward the
lockout. The last accepted step is kept in the session Valkey (`totp:last_step:<user id>`, expiring
after 120 s). With that Valkey unreachable no code is accepted: the route answers `503`. Recovery
codes are one-time already.

### Discogs OAuth

| Method | Path                           | Auth Required | Description                           |
| ------ | ------------------------------ | ------------- | ------------------------------------- |
| GET    | `/api/oauth/authorize/discogs` | Yes           | Start Discogs OAuth flow              |
| POST   | `/api/oauth/verify/discogs`    | Yes           | Complete OAuth with verifier code     |
| GET    | `/api/oauth/status/discogs`    | Yes           | Check if Discogs account is connected |
| DELETE | `/api/oauth/revoke/discogs`    | Yes           | Disconnect Discogs account            |

### Graph Queries

All graph query endpoints are served by the API and consumed by
[`graph-explorer`](https://github.com/groovemap-music/graph-explorer).

| Method | Path                  | Auth Required | Rate Limit | Description                          |
| ------ | --------------------- | ------------- | ---------- | ------------------------------------ |
| GET    | `/api/autocomplete`   | No            | 30/min     | Search entities with autocomplete    |
| GET    | `/api/explore`        | No            | —          | Get center node with category counts |
| GET    | `/api/expand`         | No            | —          | Expand a category node (paginated)   |
| GET    | `/api/node/{node_id}` | No            | —          | Get full details for a node          |
| GET    | `/api/trends`         | No            | —          | Get time-series release counts       |

**Slashes in `node_id`:** `node_id` may contain `/` (a genre such as `Funk / Soul`), sent either as `%2F` or as
written. A `node_id` that is empty or has a `.` or `..` segment is refused with the `404` an unknown route gets.

**Labels sharing a name:** `/api/explore`, `/api/expand` and `/api/trends` accept `id=<label id>` with `type=label` and then
serve that one label. Without it, a name that matches exactly one label works as before; a name shared by several labels
answers `409` with `candidates` (`id`, `name`) so the caller can retry with `id`. Response shapes are unchanged.

**Labels sharing a name, paths:** `/api/path` accepts `from_id=<label id>` (with `from_type=label`) and
`to_id=<label id>` (with `to_type=label`) to name one label exactly. A bare name that matches one label works as before;
a shared name answers `409` with `candidates`, and the caller retries with the id.

The NLQ `find_path` tool takes `from_label_id` and `to_label_id` (used when the matching type is `label`) and resolves
them with the same by-id lookup. A bare shared name still answers the error with its candidates, so the model can retry with the id.

**Label (`GET /api/node/{node_id}?type=label`):** the response carries `is_placeholder` and the
longevity fields `first_year`, `last_year`, `years_active`, `total_releases` and `peak_decade`, all
computed for that label id (two labels with one name get their own values) and equal to what
`/api/insights/label-longevity` reports for it. `is_placeholder` uses the same name rule and
exceptions. Only releases with a year above 0 count towards the span, `total_releases` and
`peak_decade` (the decade with the most releases, the earlier on a tie), so `total_releases` can be
below `release_count`, which counts every release. A label with no dated release has `null` for the
year fields and `peak_decade` and `0` for `total_releases`. The graph-explorer contract promises
these fields as `node_label.response_fields`.
It also carries `longevity_rank` (the label's place, 1..M) and `longevity_rank_of` (M), both stored by
discogs-graph-enricher v0.9.0 and read in the same query as the longevity gate. They are `null` unless the
newest ExtractionCompletion is maintained with `stats_version >= 4`; there is no live fallback. A label with no
stored rank (placeholder, unnamed, undated) has `longevity_rank` `null` and `longevity_rank_of` set.

**Media (`GET /api/node/{node_id}?type=release`):** a release node response always carries a
`media` field — the ADR 0007 canonical media block. It is read from `releases.media` in
PostgreSQL (the block the Discogs SQL loader computes at load time), keyed by the same id as
the Neo4j `Release.id`. When that row does not exist yet, or its `media` column is NULL, the
API derives a best-effort block from the release's raw `formats` name list through
`common.media.legacy_format_names_to_media`, so `media` is never omitted for a release — an
unrecoverable release with no formats data gets an empty-but-valid block. The deprecated raw
`formats` list (see [Deprecations](#deprecations)) is still returned alongside it. Non-release
node responses (`artist`, `genre`, `label`, `style`) are unaffected and carry no `media` key.

### Discography Strata

One artist's discography as three planes: artist credits, masters, and releases, folded
into a per-plane node budget for graph-explorer's strata view (concept A). The rule is in
[`api/strata.py`](strata.py) and follows design spikes gm-design-1h2l (Recommendation 2)
and gm-design-on0x (Recommendation 7).

| Method | Path                  | Auth Required | Rate Limit | Description                                       |
| ------ | --------------------- | ------------- | ---------- | ------------------------------------------------- |
| GET    | `/api/explore/strata` | Optional      | 60/min     | Credit, master, and release planes for one artist |

**Query parameters:**

- `artist_id` (required): the root artist's id, as `/api/node/{node_id}` takes it.
- `budget` (default `3/12/16`): the most entries per plane, nodes plus aggregates, as
  `credits/masters/releases`. It needs at least 3 credits, at least twice as many masters
  as credits, and more releases than credits; the ceilings are 48/500/500. Anything else
  is a 400.
- `focus`: an aggregate's `id` (or a master node's `id`) from an earlier response, or a
  pressing: `r:<release_id>` for a Discogs release, `mb:<mbid>` for a MusicBrainz-only one.
  The response then draws one page of that aggregate's members; for a pressing, the page
  that holds it.
- `page` (default 0): which page of `focus`. Pages wrap. Ignored for a pressing, which
  names its own page.

**Response:** `root`, `budget`, `focus` (`null`, or `{id, plane, page, pages, page_size,
members}`), `signed_in`, `totals` (`credits`, `masters`, `releases`,
`masterless_releases`, `undated_releases`, `musicbrainz_releases`), and `planes`: three
objects with `level`, `kind` (`credit`, `master`, `release`), `nodes`, and `aggregates`.
The master plane also carries `edges`.

- **Credits** are the distinct release-level `BY` sets that hold the root, keyed
  `c:<artist ids joined by +>`. The root's own credit comes first. Credits past the budget
  fold whole into `c:other`, which counts their masters and releases; nothing of a folded
  credit is drawn on the planes below.
- **Masters** (`m:<id>`) hang under the credit of their earliest dated release. Past the
  budget they fold into `ma:<credit>:<decade>` buckets, then `ma:<credit>:all`. Masters
  holding the caller's collector state fold last.
- **Releases** (`r:<id>`, or `mb:<mbid>` for MusicBrainz-only) hang under their master or
  under their credit's no-master lane. Past the budget each master keeps its earliest
  release and its stateful releases and folds the rest into `ra:m:<id>`.
- **Two lanes are part of the contract.** Releases with no master form one aggregate per
  drawn credit, `nm:<credit>` (`kind: "no_master"`), which never folds into a master
  bucket; its releases fold into `ra:nm:<credit>:<decade>` or `ra:nm:<credit>`. A release
  with no year of its own takes its master's year (`year_source: "master"`); one with
  neither is undated: `year: null`, `undated: true`, and counted in every aggregate's
  `undated_releases`. Undated decade buckets are named `undated`.
- **Every entry is conserved.** Each credit, master, and release is drawn or held by
  exactly one aggregate, and every entry names a drawn `parent` on the plane above.
- **Focus cursors.** Every aggregate `id` names a fixed member set, independent of the
  budget and of the response it came from. Aggregates carry counts, not member lists, so
  drilling into one always takes a focus request. `focus=<id>&page=<n>` returns a full
  view, the same three planes as an unfocused read, not a list of members:
  - That page's members are drawn as ordinary nodes on their own plane. The rest of the
    set stays in one aggregate with the same `id`, so the next page is requested with the
    same cursor.
  - The other planes fold further to make room, credits included, so every drawn member's
    parents are drawn.
  - The page size is the server's: 8, fewer only when the budget cannot hold 8 or the set
    has fewer than 8 members. It depends on the focus and the budget alone, so it is the
    same on every page of a focus and the pages partition the set: paging visits each
    member exactly once. Pages wrap, so `page` past the last starts over.
  - `focus` in the response reports `{id, plane, page, pages, page_size, members}`, with
    `page` already wrapped. A master node's `id` (`m:<id>`) is accepted and resolves to its
    releases' cursor, `ra:m:<id>`. An unknown cursor is a 404.
  - **A pressing is a cursor.** `focus=r:<release_id>` or `focus=mb:<mbid>` opens a pressing
    directly, however deep it sits in a large master. It resolves to the member set the
    pressing belongs to, `ra:m:<master>` or, for a release with no master, its credit's
    whole no-master lane `ra:nm:<credit>`, and to the page of that set which holds it: the
    pressing's index in the set's order (undated first, then by year, Discogs before
    MusicBrainz, then by id), divided by the page size. The response is the usual focused
    view: `focus` reports the resolved aggregate `id` and `page`, the pressing is drawn as a
    release node, and the response shape is unchanged. A pressing that this artist does not
    hold (another artist's, a MusicBrainz-only release that joins none of this artist's
    masters, or an id that does not exist) is a 404, like any unknown cursor.
- **Edges** link two drawn masters when one person holds the same `CREDITED_ON.category`
  on releases of both (`kind: "shared_personnel"`, with `categories` and `people`). They
  never key on raw role strings.
- **MusicBrainz-only releases** come from PostgreSQL and join a master through the release
  group's `discogs_master_id` first, then through linked sibling releases that derive from
  exactly one master. They carry `provider: "musicbrainz"` and never carry collector state.
  Without PostgreSQL the planes hold Discogs releases only.

**Collector state** appears only for a signed-in caller (a first-party bearer token). It
comes from the caller's `COLLECTED` and `WANTS` edges, the ones `/api/user/collection` and
`/api/user/wantlist` read. A release carries `state` (`none`, `wanted`, `owned`, or
`wanted_owned`; Discogs keeps a want after a purchase) and `recorded_at` (`{owned,
wanted}`, the collector's own Discogs `date_added`, the earliest copy's for `owned`).
Masters and credits carry a rolled-up `state` (owned, else wanted, else none), and
aggregates carry `states` counts. Every transition is observed from a Discogs sync; this
route changes nothing. An anonymous caller, or an invalid token, gets none of these fields.

**Owned copy ids.** A signed-in caller's release nodes also carry `owned_copy_ids`, every
physical copy the collection sync minted for that release (one per Discogs instance, the
earliest acquired first), the ids "Record an observation"
(`POST /api/user/copies/{copy_id}/observations`) is called with. A release that is not
owned, owned but not yet minted, or MusicBrainz-only has `owned_copy_ids: []`. They come from `user_collections.owned_copy_id`, the same column
`/api/user/collection` reads, for the releases the caller's `COLLECTED` edges name, and
never from the catalog: an anonymous caller does not get the field. If that read fails, the
response degrades to no copy ids and logs a warning rather than failing. The field is
additive under the graph-explorer contract `"version": 1`.

**Caching.** The catalog side of a read (the root's ladder and its MusicBrainz-only
releases) depends on the root alone, so it is cached the way `/api/explore` caches: in
Valkey under `<prefix>explore:strata:<artist_id>` (`VALKEY_KEY_PREFIX`, default `groovemap:`), for the same 24 hours, because the catalog
changes only on import. Nothing else invalidates it. The key holds no `budget`, `focus`,
or `page` because the entry is the root's unfolded catalog, not a response: the fold
that applies them runs on every request, so one entry serves every caller and every
view of that root. The caller's
`COLLECTED` and `WANTS` edges are read on every request and never cached, so the shared
entry holds no caller id, state, recorded time, or copy id. A hit skips the root, ladder, and
PostgreSQL reads. Drawn labels are still read, bounded by the budget. Shared-personnel edges
are cached under `<prefix>explore:strata:personnel:<sha256>`, keyed on the ordered drawn master ids
and the edge limit, for the same 24 hours, so a repeated draw of the same masters skips that read.
The key holds no caller data. When Valkey is down or not configured, or an entry was written in an older cached
form, the read goes to the graph and the response is the same. A failed cache write is
counted under the `strata` cache and does not fail the request.

**Large roots.** A root with more than **134,051** releases (its `BY` degree) is refused
with a 422 before its ladder is read:

```json
{"error": "Artist '<artist_id>' has 1356055 releases; strata draws at most 134051", "releases": 1356055, "max_releases": 134051}
```

The size check reads the root's degree count, so it costs the same for 5 releases as for
1,356,055 (`tests/test_real_databases.py` seeds a root one past the ceiling and compares
PROFILE db hits). Why a refusal and why 134,051, from design spike gm-design-1h2l section
5 (measured server-side on the predecessor graph) and ADR 0016 section 3:

- Under 10,000 releases (2,882,089 of 2,882,133 artists) a strata read costs at most 50 ms
  warm at p95. From 10,000 releases it costs 541 ms warm at p95 and up to 2,455 ms on a
  first run, so the spike calls it GO with a cache, which this route now has. The largest
  ten roots read their ladder in 779.5 ms warm at p95.
- 134,051 releases is the largest root that was ever measured. Above it the verdict is
  DEFER: nothing was measured and nothing is extrapolated. ADR 0016 leaves the choice to
  this route: a precomputed per-artist summary, or refusing or capping those roots.
- The ceiling refuses one sampled root: GrooveMap's rank 1, a placeholder credit for
  compilations at 1,356,055 releases and 174,943 masters, ten times the largest measured
  root. Rank 2, a placeholder at 87,683, and every other sampled root (the largest at
  58,801) are served and cached.
- A refusal, not a cap. A capped ladder would break the rule that every credit, master,
  and release of the root is drawn or held by an aggregate, and its totals would be
  wrong without saying so. A refusal says what it did and why.
- Not a summary, yet. A per-artist master summary needs a precompute job and a table in
  other repositories, to serve one placeholder root whose discography is every
  compilation in the catalog. If the first-deployment check shows real demand for it, or
  shows that a root under the ceiling is too slow, that is the evidence to build one.
- On a cache hit, a root at the ceiling still costs about 0.6 s of CPU: 0.12 s to decode
  the 4.2 MB entry and 0.50 s to fold it (a synthetic 134,051-release catalog on one
  Apple-silicon core). The fold runs off the event loop.

**Bounded reads.** No caller waits on an unbounded read. Every strata graph read carries a
10 s server-side transaction timeout, and the MusicBrainz read sets a transaction-local
10 s `statement_timeout`. That is four times the slowest read the spike measured, with
room for the Bolt transfer it did not time. Either bound running out is a 504, and nothing
is cached for that root.

**Latency check on first deployment.** The numbers above come from the predecessor graph,
which holds the placeholder roots at a tenth of their size. The strata program's
[first-deployment checks](https://github.com/groovemap-music/design/blob/main/docs/programs/strata.md#first-deployment-checks)
re-run the gm-design-1h2l latency harness against the first deployed catalog. That result
confirms or moves the 134,051 ceiling and the 10 s bound, and decides whether a per-artist
summary is needed.

Errors: 400 for a bad budget, 404 for an unknown artist or focus, 422 for a root above the
release ceiling (or a malformed parameter), 503 when Neo4j is not configured, and 504 when
a graph or PostgreSQL read runs past its bound.

### Collection Sync

| Method | Path               | Auth Required | Rate Limit | Description                     |
| ------ | ------------------ | ------------- | ---------- | ------------------------------- |
| POST   | `/api/sync`        | Yes           | 10/min     | Trigger a full Discogs sync     |
| GET    | `/api/sync/status` | Yes           | —          | Get sync history (last 10 jobs) |

A per-user Valkey cooldown additionally blocks re-triggering a sync for 60 seconds after the previous one starts.

### User Collection

Personalized endpoints that return data from the user's synced Discogs collection.

| Method | Path                         | Auth Required | Description                              |
| ------ | ---------------------------- | ------------- | ---------------------------------------- |
| GET    | `/api/user/collection`       | JWT or `collection:read` token | List user's collected releases |
| GET    | `/api/user/wantlist`         | Yes           | List user's wantlist releases            |
| GET    | `/api/user/recommendations`  | Yes           | Get recommended releases                 |
| GET    | `/api/user/collection/stats` | JWT or `collection:read` token | Collection statistics summary |
| GET    | `/api/user/status`           | Optional      | Check collection/wantlist status for IDs |

**Native identity ([ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)):**
collection, wantlist, and collection-gap items carry `gm_item_id` — the native id of the
release, read from the sync-written column — and collection items additionally carry
`owned_copy_id`, the native id of the physical copy the sync minted for that row. Both are
`null` when the sync has not resolved a native id for that row yet. Search hits and every
recommendation shape (`SimilarArtist`, explore's `EntityRef`/`DiscoveryNode`, and
`EnhancedRecommendation`) carry the equivalent `gm_id` field for the same reason. See
[Native identity and first-party activity](../docs/identity-and-activity.md) for the full
resolution model, owned copies, and observations.

### Observations

User-captured evidence about a copy the caller holds — a matrix inscription, a grading, a
purchase price. Owner-scoped: a copy belonging to someone else reads as `404`, the same as an
unknown one.

| Method | Path                                      | Auth Required                     | Description                                |
| ------ | ----------------------------------------- | --------------------------------- | ------------------------------------------ |
| POST   | `/api/user/copies/{copy_id}/observations` | JWT or `observations:write` token | Record one observation about an owned copy |
| GET    | `/api/user/copies/{copy_id}/observations` | JWT or `observations:read` token  | List observations for an owned copy        |

Both accept a first-party JWT or an app token carrying the matching scope; the owner the
copy is scoped to is the session's user or the token's owner, so the `404` on someone
else's copy is the same either way.

### Activity, Consent, Erasure, and Export

First-party behavioural events, recommendation impression tracking, consent, and GDPR-style
erasure and export, per [ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md).
See [Native identity and first-party activity](../docs/identity-and-activity.md) for the
recorder's emission points (search, recommendations, sync), the erasure procedure, how an
erasure whose Neo4j or Valkey step failed stays open and is retried until it completes, and the
export's NDJSON section order.

| Method | Path                          | Auth Required                  | Description                                                      |
| ------ | ----------------------------- | ------------------------------ | ---------------------------------------------------------------- |
| POST   | `/api/activity/events`        | JWT or `activity:write` token  | Report a client-side outcome against a recommendation impression |
| GET    | `/api/user/consent`           | JWT or `consent:read` token    | Both consent purposes with their current grant/revocation state  |
| PUT    | `/api/user/consent/{purpose}` | JWT or `consent:write` token   | Grant or revoke consent for one purpose                          |
| POST   | `/api/user/erasure`           | JWT only                       | Erase everything keyed to the caller, across every store         |
| GET    | `/api/user/export`            | JWT only                       | Stream everything keyed to the caller as NDJSON                  |
| POST   | `/api/admin/erasures/retry`   | Admin JWT                      | Run the Neo4j and Valkey steps incomplete erasures still owe, now |

A delegated agent reports outcomes and reads consent with a scoped app token instead of a
session, and the recorder sees the token owner's id — so the row is identical to one the
owner wrote themselves. Erasure and export stay JWT-only on purpose: they are
account-level rights no scope reaches, and an app token presented there is a `401`.

### App Tokens

Manage third-party app tokens for the authenticated user. The plaintext token is returned exactly once, at creation; only its SHA-256 hash is persisted thereafter.

| Method | Path                          | Auth Required | Description                                     |
| ------ | ----------------------------- | ------------- | ------------------------------------------------ |
| POST   | `/api/user/app-tokens`        | Yes           | Mint a new app token (plaintext returned once)  |
| GET    | `/api/user/app-tokens`        | Yes           | List active and revoked tokens for the user     |
| DELETE | `/api/user/app-tokens/{token_id}` | Yes       | Revoke (tombstone) a token                      |

**Allowed scopes:** every scope below, and only these — an unknown scope is rejected at
mint time with a `400`.

| Scope                | Grants                                             |
| -------------------- | -------------------------------------------------- |
| `collection:read`    | `GET /api/user/collection`, `/collection/stats`, `/collection/timeline` |
| `activity:write`     | `POST /api/activity/events`                        |
| `consent:read`       | `GET /api/user/consent`                            |
| `consent:write`      | `PUT /api/user/consent/{purpose}`                  |
| `observations:read`  | `GET /api/user/copies/{copy_id}/observations`      |
| `observations:write` | `POST /api/user/copies/{copy_id}/observations`     |
| `fit:read`           | `GET /api/fit/release/{release_id}` (capped profile only; see [Recommendations](#recommendations)) |
| `nlq:query`          | `POST /api/nlq/query` (counted against the token owner's daily allowance; see [Natural language query](#natural-language-queries-nlq)) |

No scope reaches `POST /api/user/erasure` or `GET /api/user/export`.

### Collection Gap Analysis

"Complete My Collection" endpoints that find releases the user does not own.

| Method | Path                                      | Auth Required | Description                                          |
| ------ | ----------------------------------------- | ------------- | ----------------------------------------------------- |
| GET    | `/api/collection/formats`                 | Yes           | Deprecated: distinct raw format names in collection  |
| GET    | `/api/collection/media`                   | Yes           | Canonical media families/mediums in user's collection |
| GET    | `/api/collection/gaps/label/{label_id}`   | Yes           | Missing releases on a label                          |
| GET    | `/api/collection/gaps/artist/{artist_id}` | Yes           | Missing releases by an artist                        |
| GET    | `/api/collection/gaps/master/{master_id}` | Yes           | Missing editions of a master release                 |

**Query parameters (all three gap endpoints):**

- `limit` — Releases per page (1–200, default: 50)
- `offset` — Pagination offset (default: 0)
- `exclude_wantlist` — Set to `true` to leave out releases already on the caller's wantlist
  (default: `false`)
- `media` — Repeatable media filter, described below
- `formats` — Deprecated; see below

**Media filter (ADR 0007):** each gap endpoint accepts a repeatable `media` query
parameter of canonical family or medium ids (see `GET /api/collection/media` for the
ids present in the user's own collection), validated against the taxonomy — an
unknown id returns `400`. The deprecated `formats` parameter (raw Discogs format
names) is still accepted and mapped onto the same canonical ids through the shared
`legacy_format_names_to_media` helper; both filters combine, and the response's
`filters` object echoes back whatever was requested under both `media` and `formats`.

### Snapshots

Save and restore graph exploration states as shareable URLs.

| Method | Path                    | Auth Required | Description                 |
| ------ | ----------------------- | ------------- | --------------------------- |
| POST   | `/api/snapshot`         | Yes           | Save current graph snapshot |
| GET    | `/api/snapshot/{token}` | No            | Restore a saved snapshot    |

### Unified Search

Full-text search across all entity types using PostgreSQL, with facet counts and result highlighting. Results are cached in Valkey for 1 hour. The response's `facets` object carries `type`, `genre`, `decade`, and `media` — each a `{value: count}` mapping (`media` keyed by ADR 0007 family id), counted from matching releases.

| Method | Path          | Auth Required | Rate Limit | Description                                   |
| ------ | ------------- | ------------- | ---------- | --------------------------------------------- |
| GET    | `/api/search` | Optional      | 30/min     | Search artists, labels, masters, and releases |

**Query parameters:**

- `q` (required) — Search query, 3 to 500 characters (the longest title the catalog stores, and the cap mcp-server already applies). A longer value is a `422`. A search that matches nothing is not cached; the rest share a budget of 800 cached answers of at most 32 KB each.
- `types` — Comma-separated entity types to search (default: `artist,label,master,release`)
- `genres` — Comma-separated genre filter
- `media` — Repeated media family or medium id to filter release results (e.g. `?media=vinyl&media=optical_cd`). Ids come from the ADR 0007 canonical media taxonomy vendored in `common.media` (`family_ids()` / `medium_ids()`); an unrecognised id returns `400` listing the unknown id(s). Family and medium ids are OR-combined with each other and AND-combined with `genres`/`year_min`/`year_max`. Only release results carry media — the filter is a no-op for artist/label/master results.
- `country` — Repeated release country ([ADR 0011](https://github.com/groovemap-music/design/blob/main/docs/adr/0011-catalog-identifiers-and-manufacturing-credits.md)), matched exactly as the catalog stores it (Discogs writes country names). An unknown value matches nothing rather than returning `400`. Like `media`, it narrows release results only, and each release hit carries a top-level `country`.
- `year_min` — Minimum release year (1000–9999)
- `year_max` — Maximum release year (1000–9999)
- `limit` — Results per page (1–100, default: 20)
- `offset` — Pagination offset (default: 0)

A signed-in caller's search is recorded as first-party activity (ADR 0010): one `search.query`
event plus one `search.result_impression` event per hit shown. See
[Native identity and first-party activity](../docs/identity-and-activity.md) for the emission
detail, including how the `types` filter is represented in the recorded payload.

### Identifier Lookup

Resolve one catalogue identifier — printed on the record itself — to the release or releases
that carry it ([ADR 0011](https://github.com/groovemap-music/design/blob/main/docs/adr/0011-catalog-identifiers-and-manufacturing-credits.md)).
Public and rate limited like search, since the caller is standing in a shop with the record
in hand rather than signed in.

| Method | Path                             | Auth Required | Rate Limit | Description                                    |
| ------ | -------------------------------- | ------------- | ---------- | ----------------------------------------------- |
| GET    | `/api/lookup/{provider}/{value}` | Optional      | 30/min     | Resolve a barcode, catalogue number, or matrix  |

`provider` is one of `barcode`, `catalog_number`, or `matrix` — the alias namespaces ADR 0011
mints. `value` is normalized with that namespace's declared rule before it is looked up (a
barcode's grouping spaces or dashes, for instance, don't matter). An unminted namespace is
`400`; a value no alias carries, or whose alias points at no loaded release row, is `404`.
`value` may contain `/`, sent either as `%2F` or as written; an empty value, or one with a `.`
or `..` segment, is refused with the `404` an unknown route gets.

**Barcode equivalence ([ADR 0011's "UPC-A and EAN-13 are one GTIN at lookup" amendment](https://github.com/groovemap-music/design/blob/main/docs/adr/0011-catalog-identifiers-and-manufacturing-credits.md#2026-09-25-upc-a-and-ean-13-are-one-gtin-at-lookup-no-alias-is-re-keyed)):**
GS1 treats GTIN-12, GTIN-13, and GTIN-14 as one number space — a shorter GTIN is the same GTIN
zero-padded to 14 digits — and this surface applies that at lookup, without re-keying any
stored alias:

- A 12-digit value `D` is equivalent to `0D` and `00D`.
- A 13-digit value is equivalent to its own 14-digit zero-padded form, and additionally to the
  bare 12-digit form when it itself already starts with `0`.
- A 14-digit value starting with `0` is equivalent to the same value with one or two leading
  zeros removed, as far as that stays 12 or 13 digits.
- A 14-digit value starting with a nonzero indicator digit (`1`-`9`, GS1's marker for a
  different trade item such as a case), an 8-digit EAN-8/UPC-E, and every other length are
  equivalent only to themselves. The check digit is never validated.

A request for any one form probes every equivalent form in the same batched query, so a
sleeve read as `036000291452` also finds an item minted as `0036000291452` or `00036000291452`.
When the resolved rows name two or more native items, the lookup returns every one of them —
it does not pick a winner, merge them, or treat it as a split. The additive `matches` array
carries one entry per resolved row (a native id reached through two forms is not deduplicated
into one entry), each with its own `gm_id`, the stored `external_id` that resolved it, and its
`releases`; entries are ordered by an exact match to the typed value first, then by the stored
value's own length (shortest first), then by native id. The top-level `gm_id`/`releases` name
the first entry, so a single-item client keeps working unchanged. `matches` is empty for the
ordinary case where every resolved row names the same item.

### Path Finder

Find the shortest path between any two entities in the knowledge graph.

| Method | Path        | Auth Required | Description                              |
| ------ | ----------- | ------------- | ---------------------------------------- |
| GET    | `/api/path` | No            | Shortest path between two named entities |

**Query parameters:**

- `from_name` (required) — Source entity name
- `from_type` — Source entity type (default: `artist`)
- `to_name` (required) — Target entity name
- `to_type` — Target entity type (default: `artist`)
- `max_depth` — Maximum path depth (1–10, default: 6)

### Collaborators

Find artists who share releases with a given artist, with temporal collaboration data (yearly counts, first/last year).

| Method | Path                             | Auth Required | Rate Limit | Description                                          |
| ------ | -------------------------------- | ------------- | ---------- | ---------------------------------------------------- |
| GET    | `/api/collaborators/{artist_id}` | No            | 30/min     | Get collaborating artists with release overlap stats |

**Query parameters:**

- `limit` — Maximum collaborators to return (1–100, default: 20)

### Collaboration Network

Multi-hop collaborator traversal, centrality scoring, and community detection via the knowledge graph. Centrality and cluster results are cached in Valkey (1h TTL). Rate limited to 30 requests/minute.

| Method | Path                                     | Auth Required | Rate Limit | Description                                               |
| ------ | ---------------------------------------- | ------------- | ---------- | --------------------------------------------------------- |
| GET    | `/api/network/artist/{artist_id}/collaborators` | No     | 30/min     | Multi-hop collaborators via shared releases (depth 1–3)   |
| GET    | `/api/network/artist/{artist_id}/centrality`    | No     | 30/min     | Degree centrality, collaborator count, group/alias counts |
| GET    | `/api/network/cluster/{artist_id}`              | No     | 30/min     | Community detection via genre-based clustering            |

**Query parameters for `/api/network/artist/{artist_id}/collaborators`:**

- `depth` — Number of hops to traverse (1–3, default: 2; only two hops are traversed, so 3 is answered as 2)
- `limit` — Maximum collaborators to return (1–200, default: 50)

**Query parameters for `/api/network/cluster/{artist_id}`:**

- `limit` — Maximum cluster members to return (1–200, default: 50)

### Recommendations

Artist similarity and personalized graph-traversal discovery, ranked by multi-dimensional profile matching or the authenticated user's taste. Results are cached in Valkey.

| Method | Path                                          | Auth Required | Rate Limit | Description                                                    |
| ------ | ---------------------------------------------- | ------------- | ---------- | ---------------------------------------------------------------- |
| GET    | `/api/recommend/similar/artist/{artist_id}`    | Optional      | 30/min     | Artists with the closest multi-dimensional similarity           |
| GET    | `/api/recommend/explore/{entity_type}/{entity_id}` | Yes       | 30/min     | Personalized multi-hop traversal from an entity, ranked by taste |
| GET    | `/api/fit/release/{release_id}`                | JWT or `fit:read` token | 30/min | CrateFit: the decomposed fit of one candidate release for the caller |

**Query parameters for `/api/recommend/similar/artist/{artist_id}`:**

- `limit` — Number of similar artists to return (1–50, default: 20)

**Query parameters for `/api/recommend/explore/{entity_type}/{entity_id}`:**

- `entity_type` — One of `artist`, `label`, `genre`, `style`
- `hops` — Number of hops to traverse (1–3, default: 2; only two hops are traversed, so 3 is answered as 2)
- `limit` — Maximum discoveries to return (1–50, default: 10)

**Impression tracking ([ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)):**
every served item on a ranked recommendation surface carries an `impression_id`, minted after
the response body is filled so a cached response never reuses an id across viewers; it is
`null` when the candidate had no native id or the write failed. Report an outcome against it
with `POST /api/activity/events` (see [Activity, Consent, Erasure, and Export](#activity-consent-erasure-and-export)).
Each surface writes under its own policy id: `similar_artist_weighted_cosine_v1`
(`similar_artist_precomputed_fused_v1` when served from precomputed lists),
`explore_personalized_v1`, `user_recommendations_artist_v1` (`strategy=artist`, the default),
and `user_recommendations_multi_v1` (`strategy=multi`).

**CrateFit** (`/api/fit/release/{release_id}`) is a different shape from the ranked
surfaces above: one candidate, five named components with evidence, and an identity
confidence reported beside the fit rather than folded into it. It writes one impression
per request served under the `cratefit_v0` policy. See
[the CrateFit guide](../docs/cratefit.md) for the components, the v0 heuristics, and the
limits of version 0.

For a first-party session only, each component also returns `evidence_entries`: every
evidence entry, uncapped, in `evidence_items` order, with `entity_id` in the form the
Explore and Strata routes return and, beside every `entity_id`, an `entity_type`
(`artist`, `label`, `genre`, `style`, or `release`), plus `genres` on a
bridge, `master_id` on a master-linked duplicate, and `drawable`. `evidence` and the capped
`evidence_items` are unchanged. `drawable` marks what the Strata atlas can place:

| Component | Drawable | Listed beside the map |
| --- | --- | --- |
| Affinity | Shared genres and styles | Shared artists and labels |
| Novelty | Unheld genres and styles | Unheld artists and labels |
| Bridge | The bridged pair of genres (`genres`) | The heuristic caveat |
| Depth | Nothing | Every artist and label thread |
| Redundancy | A held release under the candidate's master | A masterless duplicate, and a title-only duplicate |

A `fit:read` app token never receives `evidence_entries`, whatever other scopes it carries:
its response is the capped profile, byte for byte as before the field existed. `fit:read`
lets a delegate use the collection to answer, not list it, and the uncapped entries name
held releases and every held facet the candidate touches. The two bodies are cached under
separate keys, so the cache cannot hand one caller the other's.

### Genre Tree

Full genre/style hierarchy derived from release co-occurrence in the knowledge graph.

| Method | Path              | Auth Required | Rate Limit | Description                                   |
| ------ | ----------------- | ------------- | ---------- | --------------------------------------------- |
| GET    | `/api/genre-tree` | No            | 30/min     | Genre hierarchy with nested styles and counts |

The tree is built in the background (`api/genre_tree_store.py`), never per request: a refresh rebuilds it when the
genre counts change or it is 24 hours old, keeps it in process memory and in Valkey (`genre-tree:v1`, no expiry), and
keeps serving the previous tree if a rebuild fails. A cold start with nothing stored answers `503` with `Retry-After`
until the first build finishes (about a minute on the full graph). `GENRE_TREE_REFRESH_ENABLED`,
`GENRE_TREE_REFRESH_INTERVAL` and `GENRE_TREE_MAX_AGE` tune it (see `docs/configuration.md`).

### Graph Statistics

Aggregate node counts across the knowledge graph.

| Method | Path               | Auth Required | Description                                                              |
| ------ | ------------------ | ------------- | ------------------------------------------------------------------------ |
| GET    | `/api/graph/stats` | No            | Total entity counts (artists, labels, releases, masters, genres, styles) |

### Time travel

Time-travel through the knowledge graph with year-range and genre-emergence queries.

| Method | Path                           | Auth Required | Description                                 |
| ------ | ------------------------------ | ------------- | ------------------------------------------- |
| GET    | `/api/explore/year-range`      | No            | Get min/max release years in the graph      |
| GET    | `/api/explore/genre-emergence` | No            | Get genres that emerged before a given year |

**Query parameters for `/api/explore/genre-emergence`:**

- `before_year` (required) — Year cutoff (1900–2030)

### Analytics results

These endpoints proxy precomputed music trends from
[`analytics-engine`](https://github.com/groovemap-music/analytics-engine). They return 503 when
that service is unavailable. The catalog API also owns the authenticated
`/api/internal/insights/*` wire contract used by `analytics-engine` to fetch raw Neo4j and
PostgreSQL query results.

| Method | Path                              | Auth Required | Description                         |
| ------ | --------------------------------- | ------------- | ----------------------------------- |
| GET    | `/api/insights/top-artists`       | No            | Top artists by release count        |
| GET    | `/api/insights/genre-trends`      | No            | Genre popularity trends over time   |
| GET    | `/api/insights/style-atlas`       | No            | Style lifecycle stages and atlas layout |
| GET    | `/api/insights/style-atlas/cotags` | No           | Top 25 co-tagged styles of one style (`style`, required) |
| GET    | `/api/insights/label-longevity`   | No            | Label longevity rankings; optional `limit` (1-200, default 50) and `include_placeholders` (default false) |
| GET    | `/api/insights/this-month`        | No            | Releases and trends for this month  |
| GET    | `/api/insights/data-completeness` | No            | Data quality and completeness stats |
| GET    | `/api/insights/status`            | No            | Computation status of analytics data |

### Natural Language Queries (NLQ)

Natural language query interface for the knowledge graph. Translates plain English questions into graph queries.

| Method | Path                    | Auth Required | Rate Limit | Description                                   |
| ------ | ----------------------- | ------------- | ---------- | ---------------------------------------------- |
| GET    | `/api/nlq/suggestions`  | No            | 100/min    | Dynamic suggested queries for the Ask pill    |
| GET    | `/api/nlq/status`       | No            | —          | Check NLQ service availability                |
| POST   | `/api/nlq/query`        | JWT or `nlq:query` token, unless cached | 10/min per user, else per address | Execute a natural language query (supports SSE streaming; personalized when a Bearer token is supplied) |

**Suggestions parameters.** `pane` is one of `explore`, `trends`, `path`, `search`, `insights`, `genres`, `credits`, `fit`, `collection`, `wantlist`, `recommendations`, `gaps` (the panes graph-explorer ships); any other value is a `422`. `focus` and `focus_type` have no hard maximum, because graph-explorer sends the open node's name by itself and a catalog name may be long: a `focus` over 255 characters, or a `focus_type` over 32, is answered but never cached (only the first 120 characters of `focus` are used). Cached answers are keyed by a digest of `focus` and `focus_type` and share a budget of 1,000 keys of at most 4 KB.

**Who may run a query.** A delegated client may present an app token with the `nlq:query` scope instead of a session: the query is counted against the token owner's daily allowance and the global budget exactly as the owner's own login would be, with the same `429` and `Retry-After`. A revoked, unknown or unscoped app token gets `401`, even for a question the cache could answer. A query that reaches the model spends the operator's model budget, so
`/api/nlq/query` answers an anonymous caller only from the public answer cache. An anonymous query that
is not cached gets `401` with `{"error": "Log in to ask a new question"}`; streaming clients get the
same plain status before any event stream. Signed-in queries always run, and a signed-in answer that
used only public catalog data (none of the collection tools) is written to the public cache for
anonymous callers to read; an answer that read the caller's own collection never is. Every query that
runs takes one place in the caller's own daily allowance (`NLQ_USER_DAILY_QUERY_LIMIT`, default 50
per UTC day) and one in a global daily budget shared by all workers and replicas
(`NLQ_DAILY_QUERY_LIMIT`, default 500 per UTC day). The allowance is checked first, so one account
cannot spend everyone's day. Once either is spent, uncached queries get `429` with a `Retry-After`
of the seconds until UTC midnight, while cached answers are still served. The rate limit
(`NLQ_RATE_LIMIT`) is per signed-in user, else per client address. Every `limit` (and `search`'s
`offset`) the model passes to a tool is clamped to the bounds of the matching REST route.

**Query parameters for `/api/nlq/suggestions`:**

- `pane` — The client pane asking: `explore`, `trends`, `insights`, `genres`, or `credits`;
  default `explore`, and an unknown pane gets the `explore` suggestions
- `focus` — Name of the entity in focus; with `focus_type`, returns suggestions about it
- `focus_type` — `artist`, `label`, `genre`, or `style` (anything else uses the artist templates)

**Media as a filter dimension.** Per [ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md), the model can narrow a graph filter (`ui_filter_graph` with `by: "media"`) or the `get_collection_gaps` tool to a canonical media family or medium id — e.g. "cassette-only labels" or "what am I missing on CD". The system prompt lists the valid family ids and explains how a spoken format ("cassette", "CD") maps to a medium id (`tape_cassette`, `optical_cd`) or its family (`tape`, `optical`); the `get_collection_gaps` tool's `media` parameter is validated against the same taxonomy as the REST gap endpoints (`api/queries/media_filters.py`), and an unrecognised id comes back as a tool-level error the model can read and retry. The Ask pill's suggestion set includes one media example ("Which labels released the most on cassette?").

### Release Rarity Scoring

Rarity analysis for releases based on market scarcity, media, and collector demand.

| Method | Path                             | Auth Required | Rate Limit | Description                            |
| ------ | -------------------------------- | ------------- | ---------- | --------------------------------------- |
| GET    | `/api/rarity/leaderboard`        | No            | 30/min     | Top rarest releases overall            |
| GET    | `/api/rarity/hidden-gems`        | No            | 30/min     | Underappreciated rare releases         |
| GET    | `/api/rarity/artist/{artist_id}` | No            | 30/min     | Rarity scores for an artist's releases |
| GET    | `/api/rarity/label/{label_id}`   | No            | 30/min     | Rarity scores for a label's releases   |
| GET    | `/api/rarity/{release_id}`       | No            | 30/min     | Rarity score for a specific release    |

`/api/rarity/leaderboard` pages by `page` and `page_size` (1-100). A request with `tier` also returns `next_cursor` (`null` on the
last page); send it back as `cursor` (with the same `tier`) to page the tier by keyset. A cursor page costs the same on every page
instead of growing with the offset, and a full walk returns every row exactly once even where scores tie. The cursor is made by the
server: treat it as opaque. A cursor response carries `items`, `page_size` and `next_cursor`, without `total` or `page`; a cursor
without `tier`, or one the server did not make, is a 400. The order is score descending, then release id ascending, which is the
order of `idx_release_rarity_tier_score` (`tier, rarity_score DESC, release_id`) in database-schema. A cursor is bound to the tier it
was made for and is refused (400) on another.

That index is on database-schema `main` and is not in a tagged release yet (v0.6.3 and earlier lack it, and so does lux). The
one-index-range-scan, no-sort plan needs the next schema release; without the index the same statement returns the same rows in
the same order through a sort, only slower. The integration tests never create the index themselves: the walk tests pass on any
schema, and `test_the_keyset_page_is_one_index_range_scan_with_no_sort` skips, with that reason, until catalog-api's dev pin
moves to a schema release that has the index. (Run against database-schema `main` it passes: one `idx_release_rarity_tier_score`
range scan, no Sort.)

Releases whose master id is the Discogs zero-master sentinel (`'0'` or `0`) are masterless.
The pressing and temporal queries exclude that sentinel before expanding siblings, so
unrelated masterless releases are never counted as each other's siblings.

**Query parameters:**

- `page` — Page number (minimum 1, default: 1); the four list routes
- `page_size` — Results per page (1–100, default: 20); the four list routes
- `tier` (`/leaderboard` only) — Return only releases in one tier: `ultra-rare` (score 80 and
  up), `rare` (60), `scarce` (40), `uncommon` (20), or `common`
- `min_rarity` (`/hidden-gems` only) — Lowest rarity score to consider (0–100, default: 41);
  results are ordered by `hidden_gem_score`, not by rarity score

#### Media-neutral core and per-family extensions

Per [ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md), scoring is split into a core that reasons about every medium the same way, plus extension modules keyed by canonical media family. The code lives in `api/rarity/`; `api/queries/rarity_queries.py` owns only the graph and PostgreSQL access around it.

**Core signals** (`api/rarity/core.py`) apply to every release:

| Signal                  | Weight | Meaning                                                        |
| ----------------------- | ------ | -------------------------------------------------------------- |
| `label_catalog`         | 0.10   | Label catalog size; a smaller catalog is rarer                 |
| `medium_rarity`         | 0.10   | The rarest canonical medium the release was issued on          |
| `temporal_scarcity`     | 0.20   | Age, discounted when a recent reissue exists                   |
| `graph_isolation`       | 0.15   | Graph degree; fewer connections is rarer                       |
| `collection_prevalence` | 0.20   | Inverse community ownership, with a want-over-have bonus       |

**Family extensions** (`api/rarity/families/`) contribute only where their media justify it. Today there is one:

| Module    | Families                          | Signal              | Weight |
| --------- | --------------------------------- | ------------------- | ------ |
| `grooved` | `vinyl`, `shellac`, `grooved_other` | `pressing_scarcity` | 0.25   |

Pressing scarcity counts sibling pressings of a master, which is a property of a physical grooved pressing rather than of a release. A CD, a download card, or a VHS tape has no pressings to count, so no such signal is produced for one. This is the seam a future vinyl-specific service would own: pressing plant, matrix and runout, lacquer and stamper lineage, and colour evidence all belong in this module when they arrive.

The core weights deliberately sum to 0.75, not 1.0. `compose` renormalises over the signals a release actually has, so both a lone CD and a lone LP score on a full 0-100 scale and the tier thresholds mean the same thing for both. A grooved release scores under weights identical to the pre-split table.

**Medium rarity** is a table keyed by canonical medium id (`MEDIUM_RARITY_SCORES`), with a documented default per family (`FAMILY_DEFAULT_MEDIUM_RARITY`) for a medium a later taxonomy version adds. It reads the release's media from `(:Release)-[:ISSUED_ON]->(:Medium)` edges, falling back to the `media_families` node property and then to the deprecated raw `formats` list through the shared mapper.

**Deprecated for one minor version:** `format_rarity`, which keyed on raw Discogs format names and so mixed media with descriptors. It is still computed and still appears in the breakdown, with weight `0.0`, and no longer moves the score.

#### Adding a family module

1. Write `api/rarity/families/<family>.py` with a class satisfying the `FamilySignals` protocol: `module_id`, `weights`, `queries`, `applies_to(families)`, and `signals(release_ctx)`.
2. Choose absolute weights on the same scale as the core's. There is no total to keep balanced; they are renormalised at compose time.
3. Declare any Cypher the core does not already fetch. Each query takes an `$ids` page and returns a `release_id` column, per the chunking contract in `api/queries/rarity_queries.py`. The fact name keys the row into `ReleaseContext.facts`.
4. Register it in `api/rarity/families/__init__.py` against the taxonomy family ids it serves.

Nothing in the core changes. The orchestrator discovers the module's queries, runs them per page, and folds its signals into the composite.

**Breakdown response.** `GET /api/rarity/{release_id}` returns `media_families` (the canonical families the release covers) and `family_signals` (which modules contributed and what they scored) alongside `breakdown`. Each `breakdown` entry's `weight` is the effective, renormalised weight for that release.

### Label DNA

Fingerprint and compare record labels based on their genre, style, media, and decade profiles. Rate limited to 30 requests/minute.

| Method | Path                            | Auth Required | Rate Limit | Description                                    |
| ------ | ------------------------------- | ------------- | ---------- | ---------------------------------------------- |
| GET    | `/api/label/{label_id}/dna`     | No            | 30/min     | Full DNA fingerprint for a label               |
| GET    | `/api/label/{label_id}/similar` | No            | 30/min     | Find labels with closest DNA fingerprint       |
| GET    | `/api/label/dna/compare`        | No            | 30/min     | Side-by-side DNA comparison of multiple labels (family-level media profiles) |

**Query parameters for `/api/label/{label_id}/similar`:**

- `limit` — Number of similar labels to return (1–50, default: 10)

**Query parameters for `/api/label/dna/compare`:**

- `ids` (required) — Comma-separated label IDs (2–5 labels)

**Media profile (`media`):** each DNA fingerprint carries a `media` list, grouped by canonical
media family (`vinyl`, `shellac`, `grooved_other`, `tape`, `optical`, `digital`, `video`,
`other`) with per-medium detail nested inside — e.g. a `vinyl` family entry lists its
`vinyl_12` and `vinyl_7` mediums separately, and a `tape` family entry lists its
`tape_cassette` medium. A family's `percentage` is its share of the label's total media-tagged releases; a medium's
`percentage` is its share within its own family. Counts come from `ISSUED_ON` edges to `Medium`
nodes and count each `(release, medium)` once even when both the Discogs and MusicBrainz
enrichers have asserted an edge to the same medium. A label whose releases predate the media
taxonomy cutover (no `ISSUED_ON` edges yet) falls back to the `Release.media_families` property,
which yields family-level counts only — `mediums` is empty for those families. The deprecated
`formats` list (raw Discogs format names, unweighted by family) is kept for one minor version;
new consumers should read `media` instead.

### Taste Fingerprint

Personalized taste analysis endpoints based on the authenticated user's synced collection. Requires a minimum of 10 collection items.

| Method | Path                          | Auth Required | Description                                                               |
| ------ | ----------------------------- | ------------- | ------------------------------------------------------------------------- |
| GET    | `/api/user/taste/heatmap`     | Yes           | Genre x decade heatmap of user's collection                               |
| GET    | `/api/user/taste/fingerprint` | Yes           | Full taste fingerprint (heatmap, obscurity, drift, blind spots)           |
| GET    | `/api/user/taste/blindspots`  | Yes           | Genres the user's favourite artists release in but they haven't collected |
| GET    | `/api/user/taste/card`        | Yes           | SVG taste card image (returns `image/svg+xml`)                            |

**Query parameters for `/api/user/taste/blindspots`:**

- `limit` — Number of blind spots to return (1–20, default: 5)

### Taste Projection

The caller's collection and wantlist folded to atlas ids for graph-explorer's Taste Strata
(concept C', ADR 0016 sections 4 to 6). The rule is in [`api/taste_projection.py`](taste_projection.py).

| Method | Path                         | Auth Required | Description                                                         |
| ------ | ---------------------------- | ------------- | ------------------------------------------------------------------- |
| GET    | `/api/user/taste-projection` | Yes           | Genre, style, and master aggregates of the caller's items, by state |

The route takes no parameters and has no minimum collection size. It reads only the caller's
own `COLLECTED` and `WANTS` edges (the ones `/api/user/collection` and `/api/user/wantlist`
read) and refuses an anonymous or invalid token with a 401. It is part of the
graph-explorer contract under `"version": 1`, because it only adds a route.

**Response:**

- `totals`: `items` (distinct releases held), `owned`, `wanted`, `wanted_owned` (in both
  lists), `masterless_items`, `genre_only_items` (a genre and no style, so L0 only), and
  `unplaced_items` (no genre at all).
- `recorded_at`: `{owned, wanted}`, each `null` when nothing is in that state, else
  `{first, last, undated}`.
- `genres` (L0) and `styles` (L1): `{id, items, owned, wanted, state, recorded_at}`, the
  most held first. `id` is the node name, as `/api/node/{node_id}` takes it.
- `masters` (L2): the same fields plus `year` (`null` when the master has none), `genres`,
  and `styles`, ordered by id. Graph-explorer places each master inside its dominant style
  cell with the atlas layout, so the response carries the inputs and never a position.

An item is counted once on every genre, style, and master it carries, never at a centroid, so
genre and style `items` do not add up to `totals.items`. An item with no master is counted in
`totals.masterless_items` and has no `masters` entry: it belongs to concept A's "no master"
container. `state` is `owned`, `wanted`, or `wanted_owned`, rolled up from the items (a want
is kept after a purchase). `recorded_at` holds the earliest and latest Discogs `date_added` of
that state, compared as instants; `undated` counts the edges Discogs recorded no time for. A
release owned in several copies is one item, with every copy's time in the `owned` span.

**Caching.** Never cached. The read runs on every request, the response is
`Cache-Control: no-store` with `Vary: Authorization`, and a projection is personal data that
never enters a snapshot (`POST /api/snapshot` stores only the nodes a client sends).

### Collection Timeline

Temporal analysis of the authenticated user's collection, showing how their taste has evolved over time.

| Method | Path                             | Auth Required | Description                                     |
| ------ | -------------------------------- | ------------- | ----------------------------------------------- |
| GET    | `/api/user/collection/timeline`  | JWT or `collection:read` token | Release count distribution by year or decade |
| GET    | `/api/user/collection/evolution` | Yes           | How genre, style, or label mix shifts over time |

**Query parameters for `/api/user/collection/timeline`:**

- `bucket` — Grouping bucket: `year` or `decade` (default: `year`)

**Query parameters for `/api/user/collection/evolution`:**

- `metric` — Evolution metric: `genre`, `style`, or `label` (default: `genre`)

### Credits & Provenance

Query the credited personnel (producers, engineers, mastering engineers, session musicians,
designers) behind releases. The graph data is produced by
[`discogs-graph-enricher`](https://github.com/groovemap-music/discogs-graph-enricher) from Discogs
`extraartists` records.

| Method | Path                                  | Auth Required | Rate Limit | Description                                           |
| ------ | ------------------------------------- | ------------- | ---------- | ----------------------------------------------------- |
| GET    | `/api/credits/person/{name}`          | No            | 60/min     | One page of the releases a person is credited on      |
| GET    | `/api/credits/person/{name}/timeline` | No            | 60/min     | Year-by-year credit activity for a person             |
| GET    | `/api/credits/person/{name}/profile`  | No            | 60/min     | Summary profile with role breakdown                   |
| GET    | `/api/credits/release/{release_id}`   | No            | 60/min     | Full credits breakdown for a release                  |
| GET    | `/api/credits/role/{role}/top`        | No            | 30/min     | Most prolific people in a given role category         |
| GET    | `/api/credits/shared`                 | No            | 30/min     | Releases where two people are both credited           |
| GET    | `/api/credits/connections/{name}`     | No            | 30/min     | People connected through shared releases, with best second hops |
| GET    | `/api/credits/autocomplete`           | No            | 120/min    | Search credits by person name (fulltext, min 2 chars) |

`/api/credits/role/{role}/top` is served from the indexed `Person.credit_count_<category>`
properties (distinct releases per role category) that `discogs-graph-enricher` recomputes after
each import; people with a zero count are excluded. On a graph where those properties have never
been written, it falls back to counting `CREDITED_ON` live and logs a warning once per process.
The response is identical either way.

**Role categories:** `production`, `engineering`, `mastering`, `session`, `design`, `management`, `other`

**Query parameters for `/api/credits/role/{role}/top`:**

- `limit` — Number of entries (1–100, default: 20)

**Query parameters for `/api/credits/shared`:**

- `person1` (required) — First person name
- `person2` (required) — Second person name

`{name}` (and `{artist_id}` on `/api/collaborators`) may contain `/`, sent as `%2F` or as written, so `AC/DC` can be asked for. A name ending in `/profile` or `/timeline` is read as that sub-route: repeat the suffix to ask for such a person (`/api/credits/person/x%2Fprofile/profile`). An empty value or one with a `.` or `..` segment is a 404.

**Query parameters for `/api/credits/person/{name}`:**

- `limit` — Credits per page (1–500, default: 100)
- `offset` — Credits to skip (default: 0)

The response carries `total_credits` (every distinct credit the person has: a release, role and category once, even if stored twice), `limit`, `offset` and `has_more`. Credits come
newest year first, then title, release id, role and category, so raising `offset` by `limit` until `has_more` is `false`
reaches every credit. Before pagination the whole list came back at once (60,758 rows for the busiest mastering engineer).
A page near the start is cheap; a page deep into a very long list costs more because the rows before it are ordered first.

**Query parameters for `/api/credits/connections/{name}`:**

- `depth` — `1` returns connections; `2` (default) also returns each connection's ten best second hops, ranked by shared
  releases (`second_hops: [{name, via, shared}]`). There are no third hops: `depth=3` is rejected with `422`.
- `limit` — Maximum connections (1–200, default: 50)

**Query parameters for `/api/credits/autocomplete`:**

- `q` (required) — Search query (minimum 2 characters)
- `limit` — Results to return (1–50, default: 10)

### MusicBrainz Enrichment

Endpoints exposing MusicBrainz enrichment data linked to Discogs entities. Neo4j enrichment is
owned by
[`musicbrainz-graph-enricher`](https://github.com/groovemap-music/musicbrainz-graph-enricher),
and PostgreSQL enrichment is owned by
[`musicbrainz-sql-loader`](https://github.com/groovemap-music/musicbrainz-sql-loader).

| Method | Path                                     | Auth Required | Rate Limit | Description                                                                   |
| ------ | ---------------------------------------- | ------------- | ---------- | ----------------------------------------------------------------------------- |
| GET    | `/api/artist/{artist_id}/musicbrainz`    | No            | 30/min     | MusicBrainz metadata (type, gender, dates, area, disambiguation)              |
| GET    | `/api/artist/{artist_id}/relationships`  | No            | 30/min     | MusicBrainz-sourced relationship edges (collaborations, memberships)          |
| GET    | `/api/artist/{artist_id}/external-links` | No            | 30/min     | External links (Wikipedia, Wikidata, AllMusic, Last.fm)                       |
| GET    | `/api/enrichment/status`                 | No            | 10/min     | Enrichment coverage statistics (MB entities, Discogs matches, Neo4j enriched) |

**Data sources:**

- `/musicbrainz` and `/relationships` — Neo4j, populated by `musicbrainz-graph-enricher`
- `/external-links` — PostgreSQL `musicbrainz.external_links`, populated by `musicbrainz-sql-loader`
- `/enrichment/status` — Both Neo4j and PostgreSQL

### Media mapping coverage

Admin-only observability for the [ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md)
canonical media taxonomy. Whenever a loader meets a provider format name the taxonomy does not
recognise, it keeps the raw name in the release's `media` block under `unmapped` — split into
`formats` (the provider's own format names) and `descriptions` (their qualifiers). This endpoint
ranks those names across a provider's release table, so mapping coverage is read from the stored
data rather than inferred.

| Method | Path                         | Auth Required | Description                                                    |
| ------ | ---------------------------- | ------------- | -------------------------------------------------------------- |
| GET    | `/api/admin/media/unmapped`  | Admin JWT     | Top unmapped raw media names for one provider, with coverage counts |

**Query parameters:**

| Name       | Required | Default | Description                                                              |
| ---------- | -------- | ------- | ------------------------------------------------------------------------ |
| `provider` | Yes      | —       | `discogs` (the `releases` table) or `musicbrainz` (`musicbrainz.releases`) |
| `limit`    | No       | `20`    | How many top names to return, `1`–`200`                                   |

An unrecognised `provider` returns **422**, as does a `limit` outside its range or a missing
`provider`. A request without a valid admin JWT returns **401**.

Names are ranked by how many media-tagged releases carry them, descending; `kind` distinguishes a
provider format name from a description. Because the taxonomy de-duplicates each `unmapped` list
per release, `releases` is a release count, not an occurrence count.

```console
$ curl -H "Authorization: Bearer $ADMIN_JWT" \
    "http://localhost:8004/api/admin/media/unmapped?provider=discogs&limit=3"
```

```json
{
  "provider": "discogs",
  "media_tagged_releases": 128034,
  "releases_with_unmapped": 4127,
  "unmapped_rate": 0.0322,
  "limit": 3,
  "top_unmapped": [
    { "kind": "format", "name": "Lathe Cut", "releases": 812 },
    { "kind": "description", "name": "Hand-Numbered", "releases": 640 },
    { "kind": "format", "name": "Shellac", "releases": 415 }
  ]
}
```

- `media_tagged_releases` — releases whose `media` column is populated (the denominator)
- `releases_with_unmapped` — how many of those carry at least one unmapped name
- `unmapped_rate` — `releases_with_unmapped / media_tagged_releases`, rounded to 4 places, `0.0`
  when nothing is tagged yet

### The Identity Ledger

Admin-only, read-only history of catalog identity:
[ADR 0016](https://github.com/groovemap-music/design/blob/main/docs/adr/0016-strata-graph-view.md)
section 7 (concept D) and its 2026-10-24 amendment. These are PostgreSQL reads, not Neo4j
ones, because the history lives only in `provider_aliases`, `catalog_item_supersessions`, and
`identity_link_events`; ADR 0016 section 3 records the exception. Each request runs in one
`REPEATABLE READ, READ ONLY` transaction. The rules are ported from design spike
`gm-design-loj9` (`api/identity_ledger.py`, `api/queries/identity_ledger_queries.py`).

**Freshness.** The works list and density read four materialized views that `database-schema`
declares (`identity_ledger_edition_events`, `identity_ledger_edition_parents`,
`identity_ledger_work_summary`, and `identity_ledger_density`), refreshed off the request path
by `identity_ledger_refresh()` (see
[Keeping the Identity Ledger Fresh](#keeping-the-identity-ledger-fresh)). Every ledger payload
carries `refreshed_at`, the RFC 3339 UTC instant the last refresh started
(`identity_ledger_refresh_state`), so a console can say how old the list and density are.
Writes after that instant appear at the next refresh. One work's
states, evidence, and events are read live from the base tables, because `as_of` needs the alias
history itself. Its `refreshed_at` names the list it was reached from, and is `null` before the
first refresh. Until that first refresh the views are unpopulated, and the list and density
answer `503` with `{"detail": "identity ledger not yet refreshed"}` and `Retry-After: 60`, never
an empty list. The check reads `pg_class.relispopulated`, which takes no lock, so a request that
arrives during the first build does not wait for it.

| Method | Path                                         | Auth Required | Description                                                  |
| ------ | -------------------------------------------- | ------------- | ------------------------------------------------------------ |
| GET    | `/api/admin/identity/ledger/works`           | Admin JWT     | Works whose editions carry identity events, latest event first |
| GET    | `/api/admin/identity/ledger/works/{work_id}` | Admin JWT     | One work's editions, states, evidence, and events at `as_of`   |
| GET    | `/api/admin/identity/ledger/density`         | Admin JWT     | Identity events per UTC month, by type and `dated_from`        |

**Vocabulary.** A *work* is a master-kind native item (a Discogs master or a MusicBrainz release
group). An *edition* is a release-kind native item, resolved one hop through an open
supersession. An edition is `not_recorded`, `discogs_only`, `musicbrainz_only`, `unresolved`,
`split`, or `linked`. Its events are `minted`, `linked_at_ingest`, `evidence_attached`,
`alias_closed`, `reattached`, `promoted`, `reverted`, and the dated link changes `link_added`,
`link_changed`, and `link_removed`. Each event carries the `rule` that produces it.

**Provenance.** Every event carries `dated_from`. `musicbrainz_fullexport` marks a link change
the one-time backfill dated from the MusicBrainz full export (see
[Backfilling the Identity Ledger from the MusicBrainz Full Export](#backfilling-the-identity-ledger-from-the-musicbrainz-full-export)). About 9% of those dates belong to
an older link MusicBrainz replaced, so read them as "dated from the full export", not as
recorded. `groovemap` marks GrooveMap's own tables and the link changes
`musicbrainz-sql-loader` records at load.

**Works list.** `page` and `page_size` (at most 100) page like the audit log, with no default
window. `event` (any type but `minted`), `since` (inclusive), and `until` (exclusive, both RFC
3339 with an offset) narrow the counted events. Each row has `gm_id`, the work's current
`providers`, `editions`, `evented_editions`, `repaired_editions` (re-attached, promoted, or
reverted), `work_disagreements` (editions with two work parents), and `first_event` and
`last_event`. The evented counts and the two times cover the matching events only. The page
also carries `total`, `page`, `page_size`, and `refreshed_at`.

**One work.** A superseded `work_id` answers `200` as its survivor with `requested_id`. An id
that is not a work is `404`, and a malformed one `422`. `as_of` (RFC 3339) reads states,
evidence, and events as recorded at that transaction time; omitted means now. A MusicBrainz row
keeps no history of its Discogs link, so a past `unresolved` or `split` state reads today's link.
`edition_limit` (default 100, at most 500) caps `editions`, while `edition_count` and
`truncated` report the whole. An edition with two work parents lists its Discogs master's work
first as `primary_work`, and sets `work_disagreement`.

```console
$ curl -H "Authorization: Bearer $ADMIN_JWT" \
    "http://localhost:8004/api/admin/identity/ledger/works/<work-id>?as_of=2026-09-03T00:00:00Z&edition_limit=1"
```

```json
{
  "work": {"gm_id": "…0101", "state": "linked", "providers": [{"provider": "discogs", "external_id": "900101",
           "valid_from": "2026-08-01T02:00:00Z", "valid_to": null}], "events": []},
  "as_of": "2026-09-03T00:00:00Z",
  "editions": [{
    "gm_id": "…0001", "state": "linked", "primary_work": "…0101", "works": ["…0101"], "work_disagreement": false,
    "provider_rows": [{"provider": "discogs", "external_id": "900001"},
                      {"provider": "musicbrainz", "external_id": "…9000-…0001", "names_discogs_release": "900001"}],
    "former_items": [],
    "evidence": [{"provider": "discogs", "external_id": "900001", "source": "catalog", "held_by": "…0001",
                  "valid_from": "2026-08-01T02:00:00Z", "valid_to": null, "opened_by": "mint", "closed_by": null}],
    "events": [
      {"at": "2025-11-14T00:00:00Z", "type": "link_added", "provider": "musicbrainz", "external_id": "…9000-…0001",
       "discogs_id_before": null, "discogs_id_after": "900001", "source_ref": "20261024-001001",
       "decision_ref": "…", "dated_from": "musicbrainz_fullexport", "rule": "…"},
      {"at": "2026-08-01T02:00:00Z", "type": "minted", "item": "…0001", "providers": ["discogs"],
       "dated_from": "groovemap", "rule": "…"}
    ]
  }],
  "edition_count": 5,
  "truncated": true,
  "refreshed_at": "2026-10-25T21:05:00.123456Z"
}
```

**Density.** `kind` is `release` (default), `master`, `artist`, or `label`. Each bucket is
`{month, type, dated_from, events}`, so a console can draw backfilled and recorded months apart.
The payload is `{kind, buckets, refreshed_at}`.

**Latency at catalog scale.** Until `gm-catalog-api-gorv` the list and the density strip
computed every release item's event history on each request, and the live figures were over the
2 s budget on a synthetic catalog. They now read the precomputed views. Measured on lux, the first
real catalog (PostgreSQL 18.6, schema v0.10.0, catalog-api v0.10.0), on **2026-11-07**, read-only
(`gm-catalog-api-kmlo`).

The real catalog: about 78.4M provider aliases (planner estimate), 23,588,010 release items
(every one an edition, because there are no supersessions), 6,880,002 master items (works),
12,034,568 artist and 2,622,480 label items, 1,874,658 release editions linked at ingest (1,874,658
evented editions, 1,938,932 works with an event), **0 supersessions**, **0 link events**, and
232,790 `evidence_attached` release events. Editions by parent works: 1,307,170 with one,
565,939 with two, 1,549 with three or more (567,488 in all with several).

| Case | p50 | p95 | Notes |
| --- | ---: | ---: | --- |
| Works list, no filter | 317 ms | 320 ms | 280 ms in the page read (851,630 buffers, all hits) |
| Works list, `event=linked_at_ingest` | 305 ms | 320 ms | |
| Works list, `event=evidence_attached` | 145 ms | 158 ms | |
| Works list, `event=reattached`, `promoted`, `reverted`, `alias_closed`, `link_added`, `link_changed`, `link_removed` | 3 to 4 ms | 4 ms | no such events exist yet: zero rows |
| Works list, one-month window, 2026-11 | 113 ms | 120 ms | re-measured 2026-11-11 on `identity_ledger_work_events` (24,700 buffers, no temp); was 5,058 / 5,146 ms; see below |
| Works list, window 2026-11-08 to 2026-12-01 | 1.6 ms | 1.7 ms | 2026-11-11; a window that does not hold every event (2,233 works) |
| Works list, one-month window, 2026-10 | 4 ms | 4 ms | zero rows: nothing was loaded then |
| Density, `release` / `master` / `artist` / `label` | 2 ms each | 2 ms | 3 buckets each |
| One work (the Discogs master with the most releases) | 57 ms | 58 ms | 12 statements, 33 ms in the first |

The times are 20 timed calls per case after one warm-up, as the server's planning plus execution
time summed over the statements of one call. They exclude the network, the pool and Python, because
the run went through a read-only SQL wrapper rather than the harness's own connection, so add a few
milliseconds per statement for a request. The cache was warm. The slowest unwindowed case is the
unfiltered list at 320 ms, about 2.4x the 137 ms the synthetic 50% scale measured; the filters that
match no events are as fast as before. The window case is the exception and is slow because it
scans the edition events in range and groups them per work instead of reading the summary.

**The windowed list (`gm-catalog-api-l7ek.3`).** The total needs each work counted once, and the
page needs each work's last event inside the window. Neither the edition events nor the per-day rollup
database-schema used to keep (`identity_ledger_work_summary_day`, one row per edition's previous event
day; dropped in database-schema v0.16.0) can answer that without grouping every event in range per
work. The figures below are the historical measurements that led to the work-events table. Re-measured on lux on **2026-11-10**
(read-only, warm, one `EXPLAIN ANALYZE` each), the 2026-11 window took 4,613 ms on the raw events
and 8,097 ms on the rollup (4.09M buffers, 13,728 temp blocks). It was answered in about 0.3 s only
because every one of lux's 2,085,918 edition events falls on 2026-11-07, so the window held every
event and read the unwindowed summary. One event outside November would have put it back on the
rollup, which catalog-api no longer reads (v0.15.2) and database-schema no longer creates (v0.16.0).

A window now reads `identity_ledger_work_events` (`gm-database-schema-xq8r`): one row per work,
event filter, and event instant, with the work's previous and next instants of that filter. The
total is an index-only count of the rows whose previous instant is before `since`, the page walks
the rows whose next instant is at or after `until` in page order and stops after the page, and the
evented and repaired editions are counted live for the page's works only. A window of any shape is
exact to the instant, with no day grain and no edge days. The figures it stands in for: an
index-only count over lux's 2.09M edition events takes 56 ms, and the live counts for the 50
largest works about 40 ms. Until the table exists and holds rows the window reads the raw events.
The process checks for it at most once a minute, and stops checking once it is found.

Re-measured on lux on **2026-11-11** with catalog-api v0.15.3 and database-schema v0.15.0, after a full
`identity_ledger_refresh()` (`identity_ledger_verify()` 0, 0, 0 on every relation), read-only, warm, one
`EXPLAIN ANALYZE` per run, 5 runs after one warm-up: the 2026-11 window (1,940,688 works, every event on
lux) takes 108 to 120 ms (p50 113 ms, 24,700 buffers, no temp blocks), and the window 2026-11-08 to
2026-12-01 (2,233 works, from 2026-11-10 and 2026-11-11's events) takes 1.5 to 1.7 ms. Its total matches a
count of distinct parent works over the raw edition events in the same window (2,233).

`identity_ledger_refresh()` on the real catalog: the server's function counters (cumulative, kept
since the statistics were last reset) record four calls, a mean of 354 s (5.9 min) each, of which
three included `identity_ledger_rebuild()`, a mean of 379 s. No single call's duration is recorded,
so this is a mean, and the incremental path alone was not timed apart from the rebuild. The ledger
tables hold 45.07M `item_mints` rows (7.4 GB), 3.87M item events, 2.09M edition events, 2.44M
edition parents and 4.13M work summaries.

### Internal analytics computation

Internal endpoints called by `analytics-engine` over HTTP to fetch raw query results. These wire
paths retain `/insights/` for API compatibility and are not intended for direct external use.
Every route requires the shared secret from `INSIGHTS_INTERNAL_SECRET` in the `X-Internal-Secret`
header: a missing or wrong header is `401`, and with the variable unset every route answers
`503`, so the router fails closed. Each route is limited to 5/min, and community enrichment to
1/min.

| Method | Path                                       | Auth Required | Description                           |
| ------ | ------------------------------------------ | ------------- | ------------------------------------- |
| GET    | `/api/internal/insights/artist-centrality` | Secret header | Artist centrality data from Neo4j     |
| GET    | `/api/internal/insights/genre-trends`      | Secret header | Genre trend data from Neo4j; full scan under a 300 s internal budget, a timeout is a retryable 503 |
| GET    | `/api/internal/insights/style-year-counts` | Secret header | Style and genre counts per release year, and style genre shares, from Neo4j |
| GET    | `/api/internal/insights/style-landmarks`   | Secret header | Top 25 masters per style by release count, from Neo4j; counted one style at a time to stay inside the shared transaction pool, under a 300 s internal budget, and a timeout or memory failure is a retryable 503 |
| GET    | `/api/internal/insights/style-cotags`      | Secret header | Top 25 co-tagged styles per style by shared release count, from Neo4j; counted one style at a time to stay inside the shared transaction pool, under a 300 s internal budget, and a timeout or memory failure is a retryable 503 |
| GET    | `/api/internal/insights/label-longevity`   | Secret header | Named labels ranked by years active, from Neo4j; one label at a time under a 300 s internal budget, and a timeout or memory failure is a retryable 503. Placeholder labels such as Not On Label are left out unless `include_placeholders=true`, and they never take a real label's place; each row carries `is_placeholder` |
| GET    | `/api/internal/insights/anniversaries`     | Secret header | Anniversary data from Neo4j           |
| GET    | `/api/internal/insights/data-completeness` | Secret header | Data completeness from PostgreSQL (cached in Valkey for 6 hours) |
| GET    | `/api/internal/insights/rarity-scores/quality-counts` | Secret header | First rarity pass, one keyset page: how often each quality-signal value occurs |
| POST   | `/api/internal/insights/rarity-scores/page` | Secret header | Second rarity pass, one keyset page of scored rows, ranked against the summed counts in the body |
| GET    | `/api/internal/insights/community-enrichment` | Secret header | Fetch Discogs community have/want counts for collected releases (at most 1,500 per call) |

### Health

| Method | Path      | Port | Description                                 |
| ------ | --------- | ---- | ------------------------------------------- |
| GET    | `/health` | 8004 | Health check on the main API server         |
| GET    | `/health` | 8005 | Health check on the dedicated health server |

Both report `healthy`, `degraded` (Neo4j or Valkey down, still HTTP 200) or `unhealthy` (PostgreSQL
down, HTTP 503), with a reading per dependency. See
[database resilience](../docs/database-resilience.md#health-and-observability).

## Development

### Running Locally

```bash
# Install dependencies
just setup

# Run the API service
uv run python -m api.api
```

### Running Tests

```bash
# Run the repository test suite once
just test

# Run the same suite and retain coverage.xml
just coverage

# Run the complete pre-merge gate
just check
```

## Container image

Build the repository-owned image locally:

```bash
just image
```

Runtime topology, databases, networks, and container startup are owned by
[`deployment`](https://github.com/groovemap-music/deployment).

## Database Schema

The API service uses the following tables. Their DDL and initialization image are owned by
[`database-schema`](https://github.com/groovemap-music/database-schema):

- `users` — user accounts (`id`, `email`, `hashed_password`, `is_active`, `created_at`)
- `oauth_tokens` — Discogs OAuth tokens (`user_id`, `provider`, `access_token`, `access_secret`, `provider_username`, `provider_user_id`, `updated_at`)
- `app_config` — admin key-value configuration (`key`, `value`, `updated_at`)
- `app_tokens` — revocable third-party app tokens (`id`, `user_id`, `name`, `scope`, `token_hash`, `created_at`, `last_used_at`, `revoked_at`)
- `provider_aliases` — native id mapping (`provider`, `entity_kind`, `external_id`, `native_id`, `valid_to`) — see [ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
- `owned_copies`, `observations`, `collection_snapshots` — the physical-copy and evidence tables ADR 0009 adds; see [Native identity and first-party activity](../docs/identity-and-activity.md)
- `activity.events`, `activity.impressions`, `activity.event_idempotency`, `activity.user_subjects`, `activity.consent_grants`, `activity.erasures` — the month-partitioned behavioural record, the cross-partition idempotency keys that make a retried event a no-op, and its consent/erasure bookkeeping; see [ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)

## Deprecations

Per [ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md),
raw Discogs format names are being superseded by the canonical `media` taxonomy (family and
medium ids). The following are kept for one minor version and will be removed afterward:

| Deprecated                                     | Replacement                                                                 |
| ----------------------------------------------- | ---------------------------------------------------------------------------- |
| `formats` query parameter (gap endpoints)        | `media` query parameter — see [Collection Gap Analysis](#collection-gap-analysis) |
| `GET /api/collection/formats`                    | `GET /api/collection/media`                                                  |
| `formats` field in label DNA responses           | `media` field (`MediaFamilyWeight`, family-grouped with nested mediums) — see [Label DNA](#label-dna) |
| `format_rarity` in the rarity breakdown           | `medium_rarity` (still present at weight `0.0`) — see [Release Rarity Scoring](#release-rarity-scoring) |
| `Release.formats` reads (raw Discogs format list) | `Release` media edges / `media_families` — see [Backfilling `media` on Existing Sync Data](#backfilling-media-on-existing-sync-data) |
| `formats` field in `GET /api/node/{id}?type=release` | `media` field (canonical block) — see [Graph Queries](#graph-queries) |

No endpoint or field is removed yet; all of the above remain readable and are still populated.

## Security

- **Passwords**: PBKDF2-SHA256 (600,000 iterations, random 32-byte salt), hashed and checked on a small dedicated thread pool (`api.auth.hash_password` / `verify_password`), never on the event loop, so a sign-in does not hold other requests for the ~80 ms a check takes. An unknown account is checked against a dummy hash of the same cost, so it answers in the same time. The cost is stored in the hash (`pbkdf2_sha256$<iterations>$<salt>$<key>`); a hash in the older `salt:key` format (100,000 iterations) still verifies and is upgraded in place at the next successful login, user or admin (compare-and-swap, so a concurrent password change is never overwritten).
- **Password rules** (registration, reset, change, and the `catalog-admin-setup` CLI): at least 12 characters (NIST SP 800-63B asks for 8 with a second factor, 15 without; 2FA is optional here) and not on the common-password list in `api/data/common_passwords.txt` (first-party plain data, matched case-insensitively, also with trailing digits or symbols). No composition rules. Sign-in does not apply them, so existing accounts are unaffected.
- **Login throttle** (`/api/auth/login` and `/api/admin/auth/login`, `api/login_throttle.py`): attempts are counted atomically (one Valkey script: check the locks, count, set the next lock) before the password is checked, so a parallel burst cannot get past a lock that has not landed yet. Two levels, each answered `429` with `Retry-After` while locked:
  - **Per account and client address.** The first 3 wrong passwords for an email from one address cost nothing; each later one locks that pair for 30 s, doubling to a 15 minute cap. Guesses from other addresses never touch it.
  - **Account-wide, for addresses the account has never signed in from.** Those attempts also count against the email, with 10 free and the same doubling lock. While it holds, an address the account signed in from (a token was issued, second factor and operator check included; remembered 90 days after its last use, at most 50 per account) still gets through under its own per-address limit, so strangers cannot lock the owner out of their own address. A new address waits for the lock (at most 15 minutes) or for an operator to run `catalog-admin-setup --unlock EMAIL`.
  - **What a distributed attacker gets** (many addresses, none the account signed in from): 18 guesses in the first hour, then 4 an hour. Before 2026-12-26 the lock was on the email alone: 11 guesses, then 4 an hour, and the owner was locked out all along (re-judge F2).
  - The client address is `request.client.host`, which Uvicorn rewrites from `X-Forwarded-For` only for peers in `FORWARDED_ALLOW_IPS`; a header the caller sends is never read. **This holds only when every proxy in the chain is trusted by the next hop**: `FORWARDED_ALLOW_IPS` here, `EXPLORE_FORWARDED_ALLOW_IPS` on graph-explorer, `DASHBOARD_FORWARDED_ALLOW_IPS` on operations-console, and a reverse proxy that appends to `X-Forwarded-For`. Otherwise every visitor shares one address and the per-address limit locks everybody out together; the log warning `alert=login_shared_address` (ten or more accounts attempted from one address in an hour, no email, address or hash) shows it, and the warning needs ten accounts, so a small install checks with one account instead: `GET /api/auth/me` returns `client_address`, so opening it from two networks proves the chain (see [the admin guide](../docs/admin-guide.md)). After upgrading, an IPv6 owner's known addresses (stored as full addresses before) match nothing until their next sign-in from there; IPv4 entries still match. The address is counted by its /64 when IPv6, and as IPv4 when IPv4-mapped, for the pair limit and the known addresses: one /64 gets one pair schedule (11 guesses, then 4 an hour), the account-wide schedule is unchanged. Counter and lock keys are named by unkeyed SHA-256 digests of the email (and of email plus address), so an unknown account gets the same answers as a real one and no email or address is stored in the clear (the digests are pseudonymous, and those keys expire within the hour). The known addresses are one hash per account, `login_known:{user id}`, which a password change or reset (API or CLI) deletes (and which a sign-in that raced the change cannot write to again: the remember script skips a credential issued at or before the `password_changed` marker; the change or reset then remembers the caller's own address, and the CLI's password writes clear the account's locks, so a stranger holding the account-wide lock cannot keep the owner out of the new password), so an address that signed in with the old password is a stranger again, and which account erasure deletes with the account's other Valkey keys. A correct password clears its address's counter and takes its own attempt back account-wide, but does not reset the account-wide count. State lives in Valkey (the `noeviction` instance, keys `login_fail:*`, `login_lock:*`, `login_acct_fail:*`, `login_acct_lock:*`, `login_known:*`), so it holds across workers. **If Valkey is unreachable the throttle fails open** (sign-in continues under the per-address limit, and a warning with `alert=login_throttle_unavailable` is logged at most once a minute). The per-address limit itself (slowapi) keeps its counters in each worker's memory, not Valkey.
- **Constant-time auth**: Login and registration use constant-time comparison to prevent user enumeration via timing attacks
- **Blind registration**: Duplicate email registration returns the same 201 response to prevent enumeration
- **JWT revocation**: Logout blacklists the JWT's `jti` claim in Valkey with TTL matching the token expiry
- **OAuth tokens encrypted at rest**: Discogs OAuth access tokens are encrypted with Fernet symmetric encryption using an HKDF-derived key from `ENCRYPTION_MASTER_KEY`
- **TOTP 2FA**: Optional time-based one-time password with `pyotp`, Fernet-encrypted secrets, SHA-256 hashed recovery codes, brute-force lockout
- **Password reset**: Valkey-backed tokens (15min TTL), anti-enumeration responses; every password write (API or `catalog-admin-setup`) signs out every session and revokes every app token of the account; an inactive account's sessions are refused on the next request (see [Password Reset](#password-reset))
- **Rate limiting**: per-route slowapi limits held in process memory (for example register 3/min, login 5/min, sync 10/min, autocomplete 30/min; see the tables above); per-user sync cooldown (60s) in Valkey
- **Security response headers**: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`
- **CORS**: Configurable via `CORS_ORIGINS` env var; when unset, only `http://localhost:3000` and `http://localhost:8003` are allowed
- **Snapshots require auth**: `POST /api/snapshot` requires a valid JWT
- **Container**: All endpoints run as non-root container user (UID 1000)

## Monitoring

- Health endpoint at `http://localhost:8005/health`
- Structured logging with visual emoji prefixes
- Health response includes `service`, `status`, and `timestamp` fields
