# Native identity and first-party activity

This guide covers the native-identity and first-party-events program:
[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
(native identity, owned copies, observations, and the `gm_id` graph projection) and
[ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)
(the activity recorder, consent, erasure, and export). Endpoint auth and rate limits for
everything below live with the rest of the API in [`api/README.md`](../api/README.md#api-endpoints);
this page is the "what it does and why" companion.

## Native identity resolution

Every catalog entity — artist, label, master, release — is keyed by a native UUID version 7
that `provider_aliases` maps a provider's id onto. `common.identity.resolve_aliases` is the
only thing that mints one, and it runs on the write side only: the Discogs collection sync
(`api/syncer.py`) calls it once per page, inside the sync's own transaction, for every item it
writes.

Read paths never mint. `api/identity.py` offers the lookup half alone:

- `lookup_native_ids(conn, refs)` — one `SELECT` over the currently-valid alias rows for a
  batch of `AliasRef`s, joined through `unnest`. A ref with no valid alias is simply absent
  from the result.
- `resolve_native_ids` / `native_ids_for` / `native_ids_for_pairs` — the same lookup through
  the configured pool, degrading to `{}` (and logging a warning) on any failure so a native id
  is never the reason a response fails.
- `NativeIdCache` — memoizes both hits and misses for the life of one request, so a response
  that names the same entity more than once (a recommendation set and the gap rows behind it,
  for example) resolves it once.
- `lookup_owned_copy_ids(user_id, release_ids)` — maps a user's Discogs release ids onto the
  owned copy they hold, read from `user_collections.owned_copy_id` rather than the alias table,
  since an owned copy identifies one user's physical object and no provider ever named it.

Provider ids are never dropped from a response; the native id is additive.

**Response fields:**

| Field | Added to | Meaning |
| --- | --- | --- |
| `gm_id` | Search hits, `SimilarArtist`, `EntityRef`/`DiscoveryNode` (explore), `EnhancedRecommendation` | The catalog entity's native id, or `null` when no alias currently resolves it |
| `gm_item_id` | Collection, wantlist, and gap items | The native id of the release the row is about |
| `owned_copy_id` | Collection items only | The native id of the physical copy the user owns for that row, when one has been minted |

### Owned copies and observations

The sync mints one `owned_copies` row per `user_collections` row (`item_id` = the release's
native id, `collection_row_id` = the collection row, `acquired_at` = the Discogs `date_added`)
and links it back through `user_collections.owned_copy_id`. Removing a collection row leaves the
copy in place; `collection_row_id` becomes `NULL` through the foreign key rather than the copy
being deleted, because the copy is evidence the user once owned it.

After a successful sync, one `collection_snapshots` row is written: `taken_at`, `item_count`,
and a sorted `copy_ids` array whose `content_hash` is the SHA-256 of that sorted list.

An observation is user-captured evidence about a copy the caller holds — a matrix inscription,
a grading, a purchase price — asserted by the user rather than derived from a provider listing:

| Method | Path | Auth Required | Description |
| --- | --- | --- | --- |
| GET | `/api/user/items/{native_item_id}/copies` | First-party JWT | List the caller's physical copies of a native catalog item (bounded, with truncation metadata) |
| POST | `/api/user/copies/{copy_id}/observations` | JWT or `observations:write` token | Record one observation about a copy the caller owns |
| GET | `/api/user/copies/{copy_id}/observations` | JWT or `observations:read` token | List observations for a copy the caller owns, newest first |

Both endpoints are owner-scoped: the ownership check travels with the query rather than
preceding it, so a copy that belongs to someone else reads exactly like an unknown one — `404`,
with no hint that the id names a real row. `kind` and `value` are free text; `source` is
validated against the identity vocabulary's alias sources (who or what asserted the fact);
`confidence` is an optional `0.0`–`1.0` float.

`GET /api/user/items/{native_item_id}/copies` returns
`{"item_id":"<native UUID>","copies":[...],"truncated":false}`. Its `limit` query parameter
defaults to 50 and accepts 1–100; the API fetches one extra row to set `truncated`. The native
item ID is distinct from each copy's `id`. Copies remain separate even when they refer to the
same native item, ordered by `acquired_at ASC NULLS LAST, id ASC`. Ownership comes only from the
first-party JWT; there is no owner query parameter and app tokens cannot call this route. A
foreign item therefore returns the same empty list as an item with no copies. The selected copy
id is then passed to the existing owner-scoped observation reader; unknown, malformed, and
foreign copy ids remain the same 404.

Observation timelines sort by `observed_at DESC, id DESC`: `observed_at` is when the user says
the evidence applied, while `created_at` is when the row was stored. They are distinct timestamps;
no correction or supersession relationship is inferred.

### The `gm_id` graph projection job

PostgreSQL's `provider_aliases` table is the authority; Neo4j only ever holds a projection of
it. See [Projecting `gm_id` onto Neo4j Nodes](../api/README.md#projecting-gm_id-onto-neo4j-nodes)
in the main README for the job itself, its admin trigger (`POST /api/admin/identity/project`),
and its CLI entry point (`catalog-identity-projection`).

### Catalog re-attachment of load-order-split items

`api/reattach.py` repairs MusicBrainz rows that name a Discogs counterpart but minted their own
native id because they loaded first (ADR 0014 section 8). It is the only path outside ingestion
that writes `source = 'catalog'`, and only to re-insert aliases the provider already asserted.
In the same transaction it merges the split item into the Discogs item (ADR 0009's 2026-09-25
amendment, `api/catalog_merge.py`). The split item is kept and resolves to the survivor through
`public.resolve_catalog_item`. Its artifacts and owned copies are re-pointed, with each move
ledgered in `catalog_item_moves`, and the `gm_item_id` caches are recomputed. Activity rows
are never rewritten: readers resolve their `item_id` at read time. See [Re-attaching Load-Order-Split Catalog Items](../api/README.md#re-attaching-load-order-split-catalog-items);
run the `gm_id` projection after an applying run.

## Deploy order with `database-schema` v0.7.0

`database-schema` v0.7.0 turns the four `identity_ledger_*` materialized views into plain tables
with the same names, columns and indexes, and adds `idx_release_rarity_tier_score` for the rarity
tier page. catalog-api reads the ledger by name whatever its relkind, and "not refreshed yet" is
the absence of the `identity_ledger_refresh_state` row, which holds on both shapes (the poller
and the routes both require it). The order is therefore:

1. Deploy this catalog-api release (pinned to v0.7.0) first. It runs on the v0.6.x views and on
   the v0.7.0 tables.
2. Only then apply the v0.7.0 schema on lux. A catalog-api older than the relkind change would
   filter `relkind = 'm'`, find nothing, and answer 503 on the ledger routes until it is replaced.
3. The first refresh after the schema upgrade rebuilds the tables from the base tables.

Rollback is the schema's `IDENTITY_LEDGER_ROLLBACK_STATEMENTS` plus the previous schema apply and
one refresh; this catalog-api still works on the views.

## The activity recorder (ADR 0010)

`api/activity.py` is the one writer for every first-party event and recommendation impression,
following the same never-raise-into-the-request shape as `api/audit_log.py`. A caller passes a
user id, an event type, and a payload; it never sees a subject id, a partition, or an exception.

Each write:

1. Resolves the user to a pseudonymous **subject** (`activity.user_subjects`, get-or-create,
   cached per process) — events and impressions reference the subject only, never the account,
   which is what lets the behavioural tables be read without carrying identity and lets erasure
   make the pseudonym unre-associable by deleting one row.
2. Snapshots the **consent purposes** active at that moment (`product_analytics`,
   `model_training`) onto the row, so an old row stays interpretable without reconstructing the
   grant history.
3. Validates the payload against the published, closed vocabulary — every payload schema
   declares `additionalProperties: false`, so an unnamed key is a rejected write, not an ignored
   extra — and builds the envelope through `common.events`.
4. Ensures the month partition the row lands in (`activity.ensure_month_partition`, cached per
   process per month; also run for the current and next month at startup).
5. Inserts, and counts the result on one of two OTEL counters: `groovemap.api.activity_events`
   (attribute `event_type`) for what was written, and `groovemap.api.activity_failures`
   (attribute `outcome`: `duplicate`, `invalid`, `not_configured`, `no_native_id`,
   `no_subject`, or `write_failed`) for what was not. `duplicate` is not a malfunction: it is
   a retry the schema skipped because the original is already recorded (see below).

### Retried events are recorded once

Every event carries an `idempotency_key`, and a second write under a key the subject already
holds is skipped rather than stored, however much later it arrives. `activity.events` is
partitioned by month on `occurred_at`, so its own `UNIQUE (occurred_at, idempotency_key)` has to
include the partition column and only sees a retry stamped with the original's exact instant;
an `occurred_at` that defaults to now gives a retry a second, a minute, or a month later a
different key, in a possibly different partition. The deduplication is therefore the schema's
(`database-schema` from v0.5.0): `activity.event_idempotency`, a non-partitioned table keyed
`(subject_id, idempotency_key)`, is claimed by a `BEFORE INSERT` trigger on `activity.events`,
which skips the row when the key is held by a stored event. Concurrent retries are serialised on
that primary key, so racing copies of one report still produce one row.

A skipped row returns no `RETURNING` row and raises nothing, so the recorder reads the insert's
result to tell a write from a retry: `record_event` from its one statement, and `record_events`
from one result per statement (`executemany(..., returning=True)` — without it psycopg reports
only the batch total, and with it `rowcount` is the last statement's alone). The recorded row
keeps the original's `occurred_at`; the retry does not move it.

Only an emission point with a natural key benefits. The outcome endpoint keys on
`{event_type}:{impression_id}`; search and lookup key on their request id; the erasure and
export events key on the id minted for the request and carried in their payload
(`account.erasure_requested:{erasure_id}`, `account.export_requested:{export_id}`), so a second
write of one request's event is skipped and a new request is a new event; and the consent events
key on the request's timestamp, so those never collide. An event with no key passed gets a fresh
id: safe to write, never deduplicated.

**No key names the account.** `activity.events` carries the pseudonymous `subject_id` and never
the user id, and the claim trigger copies every key into `activity.event_idempotency` beside that
subject — so a user id in a key would name the pseudonym's owner in both tables in plain text. A
key is built from the event type and a request, impression, or purpose, never from the caller.
The erasure and export keys use the request id rather than the subject: the request id needs no
lookup, which on export can fail, and no subject link, which erasure deletes moments later.
`tests/test_activity_request_keys_integration.py` reads back every column of both stored rows
for each event and asserts the user id is in none of them.

**Rows written before this rule.** Earlier builds keyed these two events
`{event_type}:{user_id}:{timestamp}`. Nothing rewrites such a row in place: `activity.events`
rejects an UPDATE outside the erasure bypass, and `activity.event_idempotency` rejects one while
the key's event is stored. What removes them is erasure. An `account.erasure_requested` row is
deleted by the very erasure it announced (with every other event for the subject, the release
trigger following with its key); one survives only if that erasure's PostgreSQL transaction
rolled back, and the next successful erasure removes it. An `account.export_requested` row
persists, user id and all, until the account is erased or its month partition is dropped by
retention (after which `activity.purge_idempotency_keys` removes the key). Rewriting the
surviving rows sooner is a data migration under the bypass, and belongs to `database-schema`.

### Where the vocabulary the implementation resolved differs from a casual reading

The published schemas are narrower than the ADR's prose reads at a glance, and the
implementation follows the schema:

- **Propensity is `1.0` for every policy in production today.** The impression schema requires
  `propensity` and bounds it to `(0, 1]`, so it can never be `null`. Every ranking policy this
  service runs is deterministic — it scores candidates and returns the top slice — so the
  probability the policy assigned to showing an item is `DETERMINISTIC_PROPENSITY = 1.0`, a
  true statement about these policies rather than a placeholder. It stops being true, and a call
  site should pass its own, the moment a sampled policy ships.
- **`search.query`'s `types` filter travels inside `filters`.** The published payload is closed
  over `query`, `filters`, `result_count`, and `request_id`; the entity-type restriction has
  nowhere of its own to go, so it is folded into `filters` under a `type:` prefix beside the
  genre, media, and year-bound entries (e.g. `type:release`, `genre:techno`, `year_min:1990`).
- **`search.result_impression` is one event per result, not one event with an ordered list.**
  The published payload is closed over `impression_id`, `item_id`, `position`, and `request_id`
  and describes a single result at a single position, so a twenty-hit page emits twenty events
  (batched into one round trip via `record_events`).
- **`recommendation.shown` is never emitted.** The epic design considered logging a candidate
  with no native id as a `recommendation.shown` event carrying the provider id, but that
  payload's closed key set (`impression_id`, `candidate_set_id`, `policy_id`, `item_count`) has
  nowhere to put a provider id. Such a candidate is skipped and counted on the
  `ACTIVITY_NO_NATIVE_ID` failure outcome instead, which keeps the gap visible without inventing
  a key the vocabulary doesn't carry.
- **The outcome endpoint requires `item_id`.** The published `impression_outcome` payload
  requires both `impression_id` and `item_id` and is closed over them; `POST
  /api/activity/events` therefore takes both in its request body rather than looking the item
  up from the stored impression (which is partitioned by occurrence time, not keyed for that
  lookup).
- **`account.export_requested` and `account.erasure_requested` carry `export_id`/`format` and
  `erasure_id`.** Each is minted fresh at request time and put in the event payload, ahead of
  (and independent from) the ids the endpoints return in their HTTP response. The same id is
  the event's idempotency key, after the event type.

### Emission points

| Surface | Event type(s) | Where |
| --- | --- | --- |
| Search | `search.query`, `search.result_impression` | `GET /api/search` — one query event plus one impression event per hit shown |
| Identifier lookup | `search.query` | `GET /api/lookup/{provider}/{value}` — signed-in callers only, with `lookup:{provider}` in `filters` |
| Recommendations | impressions under `SURFACE_RECOMMENDATION` | The ranked endpoints below |
| Recommendation outcome | `recommendation.opened`, `recommendation.saved`, `recommendation.dismissed`, `recommendation.hidden` | `POST /api/activity/events`, client-reported |
| CrateFit | one impression under `SURFACE_FIT` (policy `cratefit_v0`) | `GET /api/fit/release/{release_id}` — see [CrateFit](cratefit.md#the-impression) |
| CrateFit outcome | `fit.opened`, `fit.saved`, `fit.dismissed`, `fit.hidden` | `POST /api/activity/events`, client-reported |
| Collection sync | `collection.item_added`, `collection.item_removed`, `collection.item_updated`, `wantlist.item_added`, `wantlist.item_removed` | The sync diff, from `api/syncer.py` |
| Consent | `consent.granted`, `consent.revoked` | `PUT /api/user/consent/{purpose}` |
| Erasure / export | `account.erasure_requested`, `account.export_requested` | `POST /api/user/erasure`, `GET /api/user/export` |

**Recommendation impressions.** Every served candidate on a ranked surface is recorded as one
impression via `stamp_recommendation_impressions`, which mints impression ids *after* the
response body is filled (two of the three surfaces cache their body in Valkey, and an impression
records a list having been *shown* — reusing ids from the request that populated the cache would
misattribute every later cache hit to the request that built it). Every served item gets an
`impression_id` key: `null` when the candidate had no native id (counted, never recorded) or
when the write itself failed, so a client can never report an outcome against a row that does
not exist.

| Policy id | Endpoint |
| --- | --- |
| `similar_artist_weighted_cosine_v1` | `GET /api/recommend/similar/artist/{artist_id}` |
| `similar_artist_precomputed_fused_v1` | the same endpoint, when `SIMILAR_ARTISTS_PRECOMPUTED_ENABLED` and a current list served the request |
| `explore_personalized_v1` | `GET /api/recommend/explore/{entity_type}/{id}` |
| `user_recommendations_artist_v1` | `GET /api/user/recommendations?strategy=artist` (default) |
| `user_recommendations_multi_v1` | `GET /api/user/recommendations?strategy=multi` |

**Reporting an outcome:**

| Method | Path | Auth Required | Description |
| --- | --- | --- | --- |
| POST | `/api/activity/events` | JWT or `activity:write` token | Record one client-reported outcome against an impression |

The body carries `event_type` (one of the eight outcomes above: four `recommendation.*`, four
`fit.*`), `impression_id`, and `item_id`; any other `event_type` is rejected as a `422` by the
request model before it reaches the recorder. The write is idempotent on
`{event_type}:{impression_id}` per user, so a retried report is a no-op whenever it arrives —
the same second or a later month — and still returns `202` (see
[Retried events are recorded once](#retried-events-are-recorded-once)). Returns `202` — the row is
written before the response, but the caller is told the outcome was accepted, not that an
analysis has consumed it.

## Consent

Two purposes, `product_analytics` and `model_training`, each independently grantable and
revocable:

| Method | Path | Auth Required | Description |
| --- | --- | --- | --- |
| GET | `/api/user/consent` | JWT or `consent:read` token | Both purposes with their current grant/revocation state |
| PUT | `/api/user/consent/{purpose}` | JWT or `consent:write` token | Grant or revoke consent for one purpose |

`GET` always reports both purposes, granted or not, so a client renders the same two controls
before and after the first decision. `PUT` is idempotent in both directions — granting what is
already granted, or revoking what is already revoked, both succeed and change nothing — and
emits `consent.granted` / `consent.revoked` only when the state actually changed, since a
repeated request is not a second decision.

## Delegated access (app-token scopes)

An agent acting for a collector — the GRUVAX kiosk, `mcp-server` — has no session, so the
outcome, consent, and observation endpoints accept either a first-party JWT or a revocable
app token minted under `POST /api/user/app-tokens` and carrying the matching scope:

| Scope | Route |
| --- | --- |
| `activity:write` | `POST /api/activity/events` |
| `consent:read` | `GET /api/user/consent` |
| `consent:write` | `PUT /api/user/consent/{purpose}` |
| `fit:read` | `GET /api/fit/release/{release_id}`, without the session-only `evidence_entries` |
| `nlq:query` | `POST /api/nlq/query`, counted against the token owner's daily allowance; a missing scope answers `401` |
| `observations:read` | `GET /api/user/copies/{copy_id}/observations` |
| `observations:write` | `POST /api/user/copies/{copy_id}/observations` |

Owned-copy enumeration (`GET /api/user/items/{native_item_id}/copies`) remains first-party JWT
only and is not included in the delegated observation scopes.

`require_user_or_app_token` routes on the credential's `dscg_` prefix and resolves either
path to the same `UnifiedAuth`, from which the handler reads `user_id` — the session's user
or the token's owner. Both paths therefore write and read the same rows for the same person,
and an event reported by a delegate is indistinguishable in the record from one the person
reported themselves. A valid token missing the route's scope is a `403`; a revoked one, or
one belonging to a deactivated account, is a `401`. Structured logs on these routes carry
`via` (`jwt` or `app_token`) and never the credential.

**Erasure and export take no scope.** `POST /api/user/erasure` and `GET /api/user/export`
stay on `require_user`, so an app token presented there is rejected as a `401`. They are
account-level rights — destroying the account, and taking the whole account in one file — and
a delegated credential that could exercise them would be handing over more than the user
meant to delegate.

## Erasure

`POST /api/user/erasure` (require current password; a TOTP code as well when the account has
2FA enabled — the same re-authentication `POST /api/auth/2fa/disable` requires, because a
leaked bearer token should not be enough to destroy an account) erases everything keyed to the
caller, across every store, in this order:

1. **PostgreSQL, one transaction**, under `SET LOCAL groovemap.erasure = 'on'` (the bypass the
   immutability trigger on `activity.events`/`activity.impressions` requires, scoped to this
   transaction only so it cannot leak to the next statement on a pooled connection):
   - Count the subject's `activity.event_idempotency` keys, then delete `activity.events` and
     `activity.impressions` by subject id, then `activity.user_subjects` — so the pseudonym can
     never be re-associated with the account even if a row survived somewhere else. The keys
     are not deleted by name: the schema releases a key when its event is deleted and the
     subject's remaining keys when the subject link goes, which is why they are counted first.
   - Insert one `activity.erasures` row carrying the three counts (`events_deleted`,
     `impressions_deleted`, `idempotency_keys_deleted`) and `model_versions_before = []` until
     a model registry exists — deleting rows does not retrain a model already trained on them.
     The row is written with `completed_at` NULL and `notes` naming the Neo4j and Valkey steps
     as still owed; it is completed only once those steps clear (see below).
   - Soft-erase the `users` row in place: `email` becomes `erased+<id>@invalid.groovemap`,
     `hashed_password` a fresh unusable random hash, `is_active = false`, every TOTP column
     cleared. The row is not deleted — two foreign keys to `users` carry no cascade rule, and
     erasing in place needs no constraint change and cannot orphan an unrelated audit trail.
     It comes before the deletions because it locks the row an app-token mint also locks: a
     mint that got there first has committed, so the deletion below removes its token, and a
     later one finds the account inactive and creates nothing (gm-catalog-api-fps4).
   - Scrub the address from the admin audit log: every `admin_audit_log` row whose `target`
     equals the account's address (compared trimmed and lower-cased, the way sign-in
     normalises one) gets `target = 'erased-account'` and `details.target_erased = true`. The
     row, its `admin_id`, its `action` and its time stay, so the log still shows that the event
     happened; no row about another account matches. It runs before the soft-erase, which
     replaces the address it reads.
   - Delete `catalog_item_moves` (the native-id merge's ledger of the user's re-pointed copies
     and artifacts), `observations`, `collection_snapshots`, `owned_copies`,
     `user_collections`, `user_wantlists`, `sync_history`, `app_tokens`, and OAuth tokens, in
     that dependency order (leaves before the rows they reference).
   - Delete the account's `activity.consent_grants` rows (not revoke: a revoked row still says
     who once consented). A missing row means no consent for every reader: the analytics
     engine only selects subjects with an unrevoked grant. A grant racing the erasure cannot
     survive it: the grant statement takes the `users` row `FOR SHARE` and writes only while
     the account is active, and the soft-erase holds that row until commit, so the grant
     either finds the account inactive and writes nothing, or commits first and is deleted here.
2. **Neo4j**: `DETACH DELETE` the user's node.
3. **Valkey**: `RecommendCache.invalidate_user`, plus the snapshot user-count key and any sync
   lock/cooldown keys, and the per-user daily question budget keys
   (`nlq-budget:<day>:user:<id>`, for every day one can still exist), then a verification scan for surviving per-user recommendation keys — an
   erasure is not a request path, so a survivor is reported and the step is owed and retried
   (below), never passed over in silence.
4. **Revoke the caller's own token.**

### What an erasure keeps, and why

After a complete erasure no table or key holds the account's address, and the id survives only here:

| Where | Why it stays |
|---|---|
| `users.id`, and `users.email` as the marker `erased+<id>@invalid.groovemap` (the row is soft-erased in place) | Two foreign keys point at it with no cascade, and the row is what refuses the account's old tokens. |
| `admin_audit_log.admin_id` and `.action`, `.created_at` | The audit trail of what happened must show that the event did; the id is a foreign key. |
| `admin_audit_log.target` holding the id | Failed admin sign-ins now record the account id, not the address. |
| Valkey `password_changed:<id>` | The session-revocation marker that ends every token the account holds; it expires with the longest token lifetime. |
| `activity.erasures` | The durable record that the erasure happened; its `notes` lose the id once nothing is owed. |

Failed admin sign-ins record the account id as `target`. A sign-in for an address with no
account writes no audit row at all (an audit row needs an `admin_id`), so a mistyped or probed
address is stored nowhere; repeated attempts are visible in the sign-in throttle and the request
log, not in this table. The address of an account is not changeable by any route or command, so
there is no earlier address to scrub.

Rows written before this change hold the address in `target`. A later erasure of a live account
scrubs them. Accounts **already erased** can no longer be matched by address, but their rows still
carry the account's `admin_id`, so the operator runs the one-off command (never run at startup,
safe to repeat) once per deployment:

    catalog-admin-setup --scrub-erased-audit

It sets `target = 'erased-account'` on the rows whose `admin_id` is an erased account and whose
`target` holds an `@`.

Erasure is reported complete only once the cross-store steps, including the budget keys, have
cleared; a failed step is listed in `incomplete`, the `activity.erasures` row stays open, and
the retry loop finishes it. Every step is idempotent, so running it again is safe.

Consent revocation is not a prerequisite; erasure implies it. `account.erasure_requested` is
emitted *before* the procedure runs (so a concurrent reader sees the request in the stream),
keyed on its `erasure_id` rather than on the account, and
is then itself deleted along with every other event for the subject — the durable record of the
erasure is the `activity.erasures` row, which survives.

### Partial cross-store failure

The relational transaction commits first; a failure in Neo4j or Valkey after that point cannot
be rolled back, so each of those two steps is verified independently and reported rather than
hidden. The response is `202`:

```json
{
  "erasure_id": "...",
  "events_deleted": 42,
  "impressions_deleted": 17,
  "incomplete": []
}
```

`incomplete` is a list of human-readable failure descriptions — one entry per store step that
did not complete cleanly (e.g. `"Neo4j deletion failed: ServiceUnavailable"`, or `"Valkey
deletion incomplete: 2 recommendation key(s) survived"`) — empty when every step succeeded. The
PostgreSQL half is never reported as incomplete: if it failed, the transaction rolled back and
the whole request raised instead of returning `202`.

An erasure with a non-empty `incomplete` is **not complete, and the service finishes it**. The
caller cannot ask again (their token is revoked and the soft-erase removed their login), so the
follow-up cannot be theirs:

- The `activity.erasures` row keeps `completed_at` NULL, and `notes` records what is owed:

  ```json
  {"user_id": "...", "pending": ["neo4j"], "incomplete": ["Neo4j deletion failed: ServiceUnavailable"], "attempts": 1}
  ```

  When every step clears, `completed_at` is set and `notes` becomes
  `{"pending": [], "incomplete": [], "attempts": n}`. A clean erasure completes on its first
  attempt the same way.
- A background loop, always on, retries the owed steps every `ERASURE_RETRY_INTERVAL` seconds
  (default `300`). It runs only the steps still owed: both are safe to run again, since
  `DETACH DELETE` of a node that is gone matches nothing and deleting a key that is gone deletes
  nothing. Each row is locked (`FOR UPDATE SKIP LOCKED`) for its attempt, so replicas running the
  loop at once never take the same erasure, and a pass takes at most 50 rows.
- An operator can run a pass straight away with `POST /api/admin/erasures/retry` (admin JWT),
  for example after bringing Neo4j back. See the [admin guide](admin-guide.md#account-erasure).
- The account id sits in `notes` **only while a step is owed**. The retry needs it to reach the
  graph node and the cache keys, and nothing else names it once the subject link is gone. It
  sits beside the pseudonym only while another store still holds the account's data, and it is
  removed when the last step clears. An erasure still owed after 12 attempts (about an hour at
  the default interval) is logged at error level with `alert="erasure_incomplete"` and its
  erasure id. A store failing that long needs an operator, and the log never names the account.
- If the process stops between the relational commit and recording the outcome, the row still
  carries the insert's notes (both steps owed), so the retry runs both again. It does not trust a
  completion that was never recorded.

## Export

`GET /api/user/export` streams everything keyed to the caller as `application/x-ndjson`, one
JSON object per line, each shaped `{"kind": "...", "record": {...}}`. Sections come in a stable
order over one PostgreSQL connection, so two exports of unchanged data are byte-identical:

1. `event` — every `activity.events` row for the subject
2. `impression` — every `activity.impressions` row for the subject
3. `collection_item` — `user_collections` rows
4. `wantlist_item` — `user_wantlists` rows
5. `owned_copy` — `owned_copies` rows
6. `observation` — `observations` rows
7. `catalog_item_move` — the user's `catalog_item_moves` rows: each owned copy or artifact a
   native-id merge re-pointed, with the supersession, and the from and to item ids as recorded
8. `collection_snapshot` — snapshot ids and shape only (`id`, `taken_at`, `item_count`) — the
   `copy_ids` array is not repeated here since the owned copies it names are already exported in
   full in section 5
9. `consent_grant` — `activity.consent_grants` rows

`account.export_requested` is emitted before streaming begins, keyed on its `export_id` (see
[Retried events are recorded once](#retried-events-are-recorded-once)). The response carries
`Content-Disposition: attachment; filename="groovemap-export.ndjson"`.

## See also

- [`api/README.md`](../api/README.md) — auth requirements, rate limits, and the `gm_id`
  projection job's admin trigger and CLI.
- [Architecture decisions](architecture-decisions.md) — the accepted-decisions summary.
