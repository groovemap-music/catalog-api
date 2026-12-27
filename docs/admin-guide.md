# catalog-api administration

This guide documents the administrative API and command-line tools owned by `catalog-api`.
The operator UI is owned by
[`operations-console`](https://github.com/groovemap-music/operations-console), while container
execution and production topology are owned by
[`deployment`](https://github.com/groovemap-music/deployment).

```mermaid
flowchart LR
    Operator[Operator] --> Console[operations-console]
    Console --> AdminAPI[catalog-api admin endpoints]
    AdminAPI --> PostgreSQL[(PostgreSQL)]
    AdminAPI --> RabbitMQ[RabbitMQ over AMQP]
    AdminAPI -->|retained trigger wire| Discogs[discogs-ingestion]
    Discogs --> DiscogsResults[Mounted Discogs results]
    MusicBrainz[musicbrainz-ingestion] --> MusicBrainzResults[Mounted MusicBrainz results]
    DiscogsResults --> Analysis[Extraction-analysis routes]
    MusicBrainzResults --> Analysis
    Analysis --> AdminAPI
```

## Operator accounts and password resets

The packaged `catalog-admin-setup` command manages accounts in PostgreSQL. It never accepts a
password as a command-line argument. Interactive use prompts without echo; automation must
supply `ADMIN_PASSWORD` or `ADMIN_PASSWORD_FILE`. The exact container invocation belongs in the
deployment runbook; run it where the API's `POSTGRES_*` and `VALKEY_*` settings apply.

```bash
catalog-admin-setup --email admin@example.com            # create an operator, or promote an account
catalog-admin-setup --reset-password user@example.com    # reset any account's password; roles unchanged
catalog-admin-setup --demote admin@example.com           # remove operator rights; the account stays
catalog-admin-setup --unlock user@example.com            # clear the account's failed-sign-in locks
catalog-admin-setup --list                               # list operators
```

| Command | Changes `is_admin` | Writes a password | Ends the account's sessions |
| --- | --- | --- | --- |
| `--email` | Sets it (creates the account if it does not exist) | Yes | Yes, for an existing account |
| `--reset-password` | Never | Yes | Yes |
| `--demote` | Clears it | No | Admin sessions only (every admin request re-reads `is_admin`) |
| `--unlock` | Never | No | No |

Granting operator rights is only ever `--email`. To reset a password, for an operator or an
ordinary user, use `--reset-password`: it refuses an email with no account, never creates one,
and leaves `is_admin` exactly as it was. This is the reset path when password-reset email is not
configured (`RESEND_API_KEY` unset), which is what `POST /api/auth/reset-request` tells the user
to ask for.

Every password the command writes to an existing account does what a change through the API
does: it sets `password_changed_at`, revokes every app token of the account, and stamps the
`password_changed` session marker in Valkey, so every session issued before the reset is refused.
The marker is stamped before the database commit; if Valkey cannot take it, the command exits 1
with "nothing was changed" and the password stays as it was. The account can sign in with the new
password straight away.

The sessions end through `password_changed_at` itself: every request compares it with the session's
token, so no session outlives the reset, however long the marker lives. The marker's lifetime comes
from `JWT_EXPIRE_MINUTES`: run the command where the API's settings apply. A value that is not a
whole number of minutes stops it before anything changes; when the variable is unset the command
says so and uses the API's default (30 minutes).

New passwords must contain at least 12 characters and must not be on the common-password list
(the same rule as registration, reset and change; see `api/README.md`).

Self-service registration is off by default (`REGISTRATION_ENABLED=false`), so on a new install
`--email` creates the first account; sign in with it, and the register endpoint stays closed
until you set `REGISTRATION_ENABLED=true`.

## Failed sign-in locks

Wrong passwords on `/api/auth/login` and `/api/admin/auth/login` lock sign-in (`429` with
`Retry-After`, at most 15 minutes) at two levels: for one account from one client address after 3
free failures, and account-wide after 10 free failures from addresses the account has never signed
in from. The account-wide lock never applies to an address the account finished signing in from
(second factor and operator check included) in the last 90 days, so a stranger guessing from many
addresses cannot lock the owner out of their usual address. A user at a new address can be refused
while it holds. A password change or reset, through the API or with `--email` / `--reset-password`,
forgets every remembered address of the account; so does account erasure. A change or reset through
the API then remembers the address it came from, and the CLI's password writes clear the account's
locks as `--unlock` does, so a stranger holding the lock cannot keep the owner out of the password they
just set.

`catalog-admin-setup --unlock EMAIL` clears every lock and failure count of the account, account-wide
and for each address, at once. It reads nothing from PostgreSQL and asks for no password; run it where
the API's `VALKEY_*` settings apply. The addresses the account signed in from stay remembered. The
client address is the one Uvicorn resolves for peers in `FORWARDED_ALLOW_IPS`, so, when every proxy
in the chain is trusted (below), it is the caller's real address, and a caller cannot choose it with a header.

**Sign-in protection needs each visitor's own address.** The throttle (and the per-address rate limit) only
tell visitors apart if their own address reaches catalog-api. If any proxy in the chain is not trusted by
the next hop, every visitor arrives as that proxy's address, and then the per-address limit locks everybody
out together and the known-address exemption protects nobody. Each hop must trust the one in front of it:

| Hop | Setting | What it must hold |
|---|---|---|
| Reverse proxy | its forwarding config (Traefik and Caddy do it by default; nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` and `X-Forwarded-Proto $scheme`) | append the address it saw to `X-Forwarded-For` |
| graph-explorer | `EXPLORE_FORWARDED_ALLOW_IPS` in the deployment `.env` (the container's `FORWARDED_ALLOW_IPS`) | the proxy's address, never `*` |
| operations-console | `DASHBOARD_FORWARDED_ALLOW_IPS` in the deployment `.env` (the container's `FORWARDED_ALLOW_IPS`) | the proxy's address, never `*` |
| catalog-api | `FORWARDED_ALLOW_IPS` (default `172.20.0.0/16`) | the network graph-explorer and operations-console reach it from, never `*` |

**Check it, with one account.** Sign in to graph-explorer (any account, yours included) and open
`/api/auth/me` through the same URL visitors use, once from your home network and once from another (a
phone off Wi-Fi). The answer carries `client_address`: the address catalog-api resolved for that very
request. It is yours only, never logged or stored, and sent `Cache-Control: no-store`. Using a token from
the sign-in response:

```bash
curl -s -H "Authorization: Bearer $TOKEN" https://groovemap.example.com/api/auth/me | jq -r .client_address
```

Each network must show its own public address (an IPv6 one shows the full address; sign-in protection
counts its /64). If both show the proxy's address (for example `172.20.0.1` or an address in the
`groovemap` subnet), a hop in the table is not trusted: fix its setting and run it again. This proves
the reverse proxy, graph-explorer and catalog-api. operations-console is its own front door: it forwards
the address it observed, so set `DASHBOARD_FORWARDED_ALLOW_IPS` as its guide says, and its sign-in goes
through the same catalog-api setting.

**The warning is for larger sites.** catalog-api also logs a warning with `alert=login_shared_address`
when **ten or more different accounts** attempt to sign in from one address within an hour (at most once
a minute, with the count and no email, address or hash). A home server with a handful of accounts never
reaches ten, so there the warning stays silent and the check above is the way to know. Where it fires,
either one source is trying many accounts or the chain is untrusted. It is in the API's JSON log
(`docker compose logs api | rg login_shared_address`). The count lives in Valkey
(`login_addr_accts:*`, a HyperLogLog of account digests named by an address digest, gone within two
hours).

Uvicorn's access log in the same `docker compose logs api` output also prints the address it resolved
for each request, as plain text, for example (Uvicorn 0.52.4 with a trusted proxy sending
`X-Forwarded-For: 203.0.113.9`):

```text
INFO:     203.0.113.9:0 - "GET /api/health HTTP/1.1" 200 OK
```

The port is always `0` once the address comes from the header. This log is on the container's stdout,
not in `/logs/api.log`. Treat it as a cross-check only: it sits at the INFO level, so `LOG_LEVEL=WARNING`
silences it.

**After upgrading.** Addresses of IPv6 owners were stored as full addresses before; they match nothing
until the next sign-in from there stores the /64, so until then that owner's address is a stranger to
the account-wide lock. IPv4 entries are unchanged and still match.

**Which address counts.** An IPv6 visitor is counted by its /64 (a home network's privacy addresses change
daily inside one /64), and an IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) as the IPv4 address. For the
sign-in throttle that means a /64 has one pair limit: an attacker who rotates through its own /64 gets 11
guesses at one account in the first hour and 4 an hour after that, not 11 per address. The account-wide
schedule (18 in the first hour, then 4 an hour, from addresses the account has never signed in from) is
unchanged, and the owner's address changing inside their /64 stays a known address. The per-address
rate limit still keys on the full address.

## Deactivating an account

There is no deactivation command. Setting `is_active = false` on a `users` row (by hand, or as
account erasure does) ends every session of the account at once: every access token is checked
against the account's row on each request, app tokens of an inactive account are refused, and
admin requests re-read `is_active` too. Sign-in refuses the account with the ordinary
`Incorrect email or password`.

## Authentication and audit

All administrative endpoints except login require an administrator bearer token.

| Method | Path | Responsibility |
| --- | --- | --- |
| `POST` | `/api/admin/auth/login` | Create an administrator session |
| `POST` | `/api/admin/auth/logout` | Revoke the current session |
| `GET` | `/api/admin/auth/session` | Validate the current session; returns `admin_id`, `email`, `expires_at` |
| `GET` | `/api/admin/audit-log` | Read the paginated 90-day audit window |
| `GET` | `/api/admin/users/stats` | Aggregate account statistics |
| `GET` | `/api/admin/users/sync-activity` | Recent user synchronization activity |
| `GET` | `/api/admin/storage` | Catalog storage summaries |

An administrator with TOTP 2FA enabled (set up through `/api/auth/2fa/setup` and
`/api/auth/2fa/confirm`) must send the current six-digit code as `totp_code` in the login body
alongside `email` and `password`. Without it, login answers `401` with
`{"detail": "Two-factor code required", "requires_2fa": true}` and issues no token. A wrong code
answers `401` and counts toward the same lockout as `/api/auth/2fa/verify`: five failures on
either route lock the account's 2FA for 15 minutes (`429`), and a successful 2FA login on either
route clears the counter. Each code is accepted once: resending a code that already signed in, or
an older one, is answered and counted like a wrong code, so wait for the next code to sign in again.

Authentication failures do not log email addresses or secrets. Administrative mutations append
an audit entry with the actor, action, target, and non-secret details.

## Extraction control and analysis

`POST /api/admin/extractions/trigger` takes a required body `{"source": "discogs" | "musicbrainz"}`,
records a pending run, calls the trigger of that source's own producer, and tracks progress
through that producer's health contract. A missing or unknown `source` is rejected with `422`.
`discogs` targets [`discogs-ingestion`](https://github.com/groovemap-music/discogs-ingestion)
(`EXTRACTOR_DISCOGS_HOST`/`EXTRACTOR_DISCOGS_HEALTH_PORT`) and `musicbrainz` targets
[`musicbrainz-ingestion`](https://github.com/groovemap-music/musicbrainz-ingestion)
(`EXTRACTOR_MUSICBRAINZ_HOST`/`EXTRACTOR_MUSICBRAINZ_HEALTH_PORT`); a trigger never reaches the
other source's producer. Each producer enforces one run at a time itself, so a `409` means that
source is already running and never blocks the other source. The `202` response and the audit
entry carry `source`. Each producer owns its extraction implementation and release schedule;
Catalog API owns the authenticated trigger, progress record, local result analysis, and failure
translation exposed to clients. Run history reports `source`, which is `null` for runs recorded
before the source was stored; it is never inferred.

| Method | Path | Responsibility |
| --- | --- | --- |
| `POST` | `/api/admin/extractions/trigger` | Request a forced ingestion run |
| `GET` | `/api/admin/extractions` | List tracked runs |
| `GET` | `/api/admin/extractions/{extraction_id}` | Read one tracked run |
| `GET` | `/api/admin/extraction-analysis/versions` | List locally visible result versions |
| `GET` | `/api/admin/extraction-analysis/{version}/summary` | Summarize validation results |
| `GET` | `/api/admin/extraction-analysis/{version}/violations` | Page through violations |
| `GET` | `/api/admin/extraction-analysis/{version}/violations/{record_id}` | Read one violation record |
| `GET` | `/api/admin/extraction-analysis/{version}/skipped` | Page through skipped records |
| `GET` | `/api/admin/extraction-analysis/{version}/parsing-errors` | Page through parsing errors |
| `GET` | `/api/admin/extraction-analysis/{version}/compare/{other_version}` | Compare two result versions |
| `POST` | `/api/admin/extraction-analysis/{version}/prompt-context` | Build bounded rule context |
| `POST` | `/api/admin/extraction-analysis/{version}/generate-ai-prompt` | Generate a bounded prompt from selected rules |

Mounted extraction result paths are a deployment choice. The API bounds file reads, validates
version and record identifiers, and caches expensive local scans for five minutes. Prompt
requests use `PromptContextRequest`: `rules` contains between 1 and 20 `{rule, entity_type}`
selections, and the API returns bounded, truncated sample context. The route identifiers consumed
by operations-console are pinned in
[`api/contracts/operations-console/v1/routes.json`](../api/contracts/operations-console/v1/routes.json).

## Media mapping coverage

| Method | Path | Responsibility |
| --- | --- | --- |
| `GET` | `/api/admin/media/unmapped` | Report bounded unmapped-media coverage for one provider |

The route accepts `provider=discogs|musicbrainz` and `limit=1..200` (default 20) and
returns the current `UnmappedMediaResponse`: tagged-release count, releases with unmapped names, a bounded rate, and
the top unmapped format or description names. It reads provider-owned loaded data; it does not
alter either producer's taxonomy or source records.

## Account erasure

| Method | Path | Responsibility |
| --- | --- | --- |
| `POST` | `/api/admin/erasures/retry` | Run the Neo4j and Valkey steps that incomplete erasures still owe, now |

An erasure whose graph or cache step failed stays open: its `activity.erasures` row keeps
`completed_at` NULL and records the owed steps in `notes`. The service retries them every
`ERASURE_RETRY_INTERVAL` seconds on its own. This route runs one pass straight away, for when you
have just brought Neo4j or Valkey back, and answers `200` with
`{"retried": n, "completed": n, "erasures": [{"erasure_id", "completed", "incomplete", "attempts"}]}`.
The response names erasures, never accounts. Each call is written to the admin audit log as
`erasure.retry`. See
[Partial cross-store failure](identity-and-activity.md#partial-cross-store-failure).

## Native identity projection

| Method | Path | Responsibility |
| --- | --- | --- |
| `POST` | `/api/admin/identity/project` | Trigger a `gm_id` projection run as a tracked background task |
| `POST` | `/api/admin/identity/reattach` | Census (default) or, with `?apply=true`, re-attach and merge load-order-split catalog items |

Returns `202` with a job id immediately; the projection itself pages the currently-valid
Discogs aliases in `provider_aliases` and sets the additive `gm_id` property on the matching
Neo4j nodes, per catalog kind. See
[Projecting `gm_id` onto Neo4j Nodes](../api/README.md#projecting-gm_id-onto-neo4j-nodes) in
the main README for the job's scope, the equivalent `catalog-identity-projection` CLI, and
[Native identity and first-party activity](identity-and-activity.md) for the identity model
this projects, per
[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md).

The re-attachment route is a dry run unless `apply=true`: it returns `202` with a job id and
logs the census. The census reports, per kind, what an applying run would merge, including the
artifact and owned-copy rows that `will_move`.

An applying run also merges each split item into its Discogs item, per ADR 0009's native-id
merge. The split item is kept as a supersession. Its artifacts and owned copies move to the
survivor, and each move is ledgered in `catalog_item_moves`. Items with dependents are no
longer skipped: the first run after the dependents guard's removal merges every item earlier
runs skipped. Compare its `merged_with_dependents` count against their
`guard_reasons.dependents`.

The run writes one audit entry, with the job id as its row id. Every supersession the run
opens names that row as its `decision_ref`, so the entry is written first, as
`identity.reattach.started`; a run whose entry cannot be written does not start. It becomes
`identity.reattach.apply` when the run finishes, holding per-kind, per-table counts only, with
no user or row ids, or `identity.reattach.failed` when it fails. An entry left at
`identity.reattach.started` means the run's last update failed (the API logs an error), or the
process stopped mid-run. Run the projection above afterwards. See
[Re-attaching Load-Order-Split Catalog Items](../api/README.md#re-attaching-load-order-split-catalog-items)
for the rule, the merge, the guards, and the `catalog-identity-reattach` CLI, per
[ADR 0014 section 8](https://github.com/groovemap-music/design/blob/main/docs/adr/0014-cross-catalog-edition-candidates.md)
and its 2026-09-25 amendment.

## Identity Ledger backfill

Run `catalog-identity-ledger-backfill --apply` once, after the first catalog load, with the
latest MusicBrainz full export. It dates each release's Discogs link from the full export and
writes one `link_added` row per release to `identity_link_events`. From then on,
`musicbrainz-sql-loader` records link changes at load, so the backfill does not need to run
again. Without `--apply` it is a dry run that prints counts and connects to no database.

Its events are labelled `dated_from = 'musicbrainz_fullexport'`: dated from the MusicBrainz
full export, not GrooveMap's own record. About 9% of the dates belong to an older link whose
row MusicBrainz replaced. The command streams `mbdump.tar.bz2` without writing it to disk,
and stops before any write if the file does not match the export's `SHA256SUMS`. An applying
run writes one audit entry, `identity.ledger.backfill`, against the identity-maintenance system
actor, and a second `--apply` of the same export writes nothing. See
[Backfilling the Identity Ledger from the MusicBrainz Full Export](../api/README.md#backfilling-the-identity-ledger-from-the-musicbrainz-full-export).

## Identity Ledger routes

| Method | Path | Responsibility |
| --- | --- | --- |
| `GET` | `/api/admin/identity/ledger/works` | Page through works whose editions carry identity events |
| `GET` | `/api/admin/identity/ledger/works/{work_id}` | Read one work's editions, states, evidence, and events at `as_of` |
| `GET` | `/api/admin/identity/ledger/density` | Count identity events per month, by type and provenance |

The identity ledger is concept D of
[ADR 0016](https://github.com/groovemap-music/design/blob/main/docs/adr/0016-strata-graph-view.md)
section 7. Its routes are read-only PostgreSQL queries, the recorded exception to Strata's
Neo4j reads: the identity history lives only in `provider_aliases`,
`catalog_item_supersessions`, and `identity_link_events`. The works list pages like the audit
log, with `page_size` at most 100, but has no default window. `event`, `since` (inclusive),
and `until` (exclusive) narrow the events it counts. A work id is answered one hop through
supersession, so a superseded id returns its survivor with `requested_id`, and an id that is
not a work is `404`. `as_of` is RFC 3339 transaction time, and `edition_limit` caps the
editions and sets `truncated`.

The works list and density read precomputed views, not the live tables, and every ledger
payload carries `refreshed_at`. It is the UTC instant the last refresh of those views started.
The list and density show every identity change committed before that instant, and none made
after it until the next refresh. Read it as "as of", not "now". Before the views' first refresh
both routes answer `503` with `Retry-After`, never an empty list. One work's states, evidence,
and events are read live, so they can be newer than the list you reached the work from, and its
`refreshed_at` names that list's age. It is `null` before the first refresh.

The views refresh:

- inline at the end of every applying re-attachment run (CLI, endpoint, or automatic) and every
  applying ledger backfill run, so that run's changes are listed when it reports done;
- after catalog loads, when `IDENTITY_LEDGER_REFRESH_ENABLED=true`: once the sources have
  stopped changing for `IDENTITY_LEDGER_REFRESH_QUIET` seconds (default 10 minutes), or once the
  last refresh is older than `IDENTITY_LEDGER_MAX_STALENESS` (default 6 hours) while a long
  load is still writing. The poll runs every `IDENTITY_LEDGER_REFRESH_INTERVAL` seconds
  (default 5 minutes).

With the defaults, a load's last write reaches the list within about 15 minutes plus one
refresh (several minutes at full catalog scale). A refresh that fails leaves the previous rows
and an older `refreshed_at`, and raises the `identity_ledger_refresh_failed` alert. See
[Keeping the Identity Ledger Fresh](../api/README.md#keeping-the-identity-ledger-fresh).

Every event carries `dated_from`. `musicbrainz_fullexport` marks a link change the one-time
backfill above dated from the MusicBrainz full export, which is wrong for about 9% of links.
`groovemap` marks GrooveMap's own record, including link changes `musicbrainz-sql-loader`
records at load. Moves are counted per table; no user, owned-copy, artifact, or admin id is
returned. See [The Identity Ledger](../api/README.md#the-identity-ledger) for the payload.

## Dead-letter queue purge

`POST /api/admin/dlq/purge/{queue}` purges one queue only when its name is generated by the
versioned catalog-event contract. A purge is permanent and creates an audit entry. The API owns
the allowlist and the AMQP `queue.purge` call; processing behavior belongs to the consumers:

- [`discogs-graph-enricher`](https://github.com/groovemap-music/discogs-graph-enricher)
- [`discogs-sql-loader`](https://github.com/groovemap-music/discogs-sql-loader)
- [`musicbrainz-graph-enricher`](https://github.com/groovemap-music/musicbrainz-graph-enricher)
- [`musicbrainz-sql-loader`](https://github.com/groovemap-music/musicbrainz-sql-loader)

Operators should diagnose and correct the consumer failure before purging or replaying.

## Dead-letter queue replay

`POST /api/admin/dlq/replay/{queue}?limit=N` (default and maximum 5000) moves dead letters back
to the queue's work queue, which is the allow-listed name without its `.dlq` suffix. Each message
is fetched unacknowledged, republished with a publisher confirm, and acknowledged only after the
confirm, so a failure leaves it in the dead-letter queue. A message may be delivered twice, never
lost, so consumers must be idempotent. Broker-set `x-*` headers are dropped so the retry count
starts over. The response is `{queue, replayed, remaining}`, an audit entry (`dlq.replay`) is
written, a missing work queue returns 409, and a broker failure returns 502. The 502 body is
`{detail, replayed, remaining}`; `remaining` is `null` when the dead-letter depth could not be read
(the broker was unreachable before the count), so `null` means unknown and `0` means empty.

The audit table definitions are owned by
[`database-schema`](https://github.com/groovemap-music/database-schema). Apply schema changes
through that repository before deploying catalog-api code that depends on them.
