# Records Discogs removed

discogs-graph-enricher v0.11.0 never deletes an Artist, Label, Master or Release that a complete Discogs dump no
longer contains. It sets two properties on the node instead:

| property | value |
|---|---|
| `removed_from_discogs` | `true` |
| `removed_in_dump` | the dump's version, `YYYYMMDD` |

When the record comes back in a later dump, the enricher REMOVEs both properties. Graphs written by older enrichers
have neither property. So an **absent property means the record is live**, and only `true` marks a node removed.

This page lists every catalog-api read over those four labels and what it does with a removed record. The shared
predicate is in [`api/queries/removed.py`](../api/queries/removed.py). Tests:
[`tests/test_removed_records.py`](../tests/test_removed_records.py), and against a real Neo4j,
[`tests/test_removed_records_integration.py`](../tests/test_removed_records_integration.py).

## The rule

| read | what a removed record does |
|---|---|
| Search, autocomplete, lookup **by name**, exploration, expansion, paths, recommendations, similarity, analytics computations, rarity, counts and totals | **Left out.** It is not found, not listed, not counted and not a step in a path. |
| Lookup **by id** (a label by id, a release's fit, a gap's entity, network identity, MusicBrainz metadata, a strata root) | **Shown, marked.** The answer carries `removed_from_discogs: true` and `removed_in_dump`. |
| The caller's **own** items: collection, wantlist, owned or wanted strata releases, the collection side of taste, fit and recommendations | **Shown, marked**, and counted. A user's item never disappears without an explanation. |

A record that returns needs no other work. Every read tests the property when it runs. The caches that could still
hold the old answer are dropped by the next import (see [Caches](#caches)).

## The predicate

Queries never write the condition out by hand. They use three markers, and `api.queries.removed.cypher()` (imported
as `with_removed`) expands them where the statement is defined:

| marker | expands to | use |
|---|---|---|
| `LIVE(x)` | `coalesce(x.removed_from_discogs, false) = false` | filter |
| `REMOVED(x)` | `coalesce(x.removed_from_discogs, false)` | a boolean column |
| `MARKS(x)` | `removed_from_discogs` and `removed_in_dump` columns, `removed_in_dump` null unless removed | marked answers |

The condition is null-safe, so an unmarked node is live. A node of any other label (Genre, Style, Person, User,
Medium) has no property and is always live, so `LIVE(x)` is safe on a node of unknown label too. A marker left
unexpanded reaches Neo4j as an unknown function and fails loudly. `tests/test_removed_records.py` fails if a
module-level statement in `api/queries/` still holds one.

`api.queries.removed.mark_fields(row)` turns a marked row into the two response fields. Every marked response
carries both fields, `false` and `null` for a live record. **Both fields are additive**: no field was removed or
renamed.

## Totals that can still be too high

Some totals are discogs-graph-enricher's stored statistics, which it computes over every node, removed ones
included. Until the enricher leaves removed records out of them (see [Findings](#findings-for-other-repositories)),
these can be higher than the live lists:

- `Artist.release_count`, `label_count`; `Label.release_count`, `artist_count`, `genre_count`; `Genre` and `Style`
  `release_count`, `artist_count`, `label_count`, `style_count`, `genre_count`
- `HAS_STYLE.release_count` (label similarity candidates)
- the stored `release_years` series (trends) and label longevity (`first_year`, `last_year`, `longevity_rank`)
- `Person.credit_count_<category>` (credits leaderboard)

They are used where the live count is too slow on a large node, as before. Where a reader can tell, it does not trust
them:

- **Paging never depends on a stored total.** `GET /api/expand` reads one row past the page, and `has_more` is true
  only when that row exists. A page never promises an empty next page and never skips a live child because a total
  is too high. Its `total` field can still be too high; the route's description says so.
- **Graph totals** (`get_graph_stats`: artists, labels, releases, masters) are the count store's totals minus a count
  of removed nodes. The count store is constant time but cannot filter, so the removed nodes are counted with an
  index seek on `removed_from_discogs`. That runs only for a label whose RANGE index on the property is ONLINE, found
  with `SHOW RANGE INDEXES`, never by running the slow count first. Without the index the store total is kept, so it
  still counts removed nodes, and the absence is logged once per process. The same subtraction gives rarity's
  coverage check its live release total.

When the lists themselves are computed live (fallbacks, gaps, collaborators, network, label DNA, recommendations),
their counts are live too and agree with the lists.

## Caches

Marking and unmarking happen during an import and its maintenance pass. The import-cache watcher
([`api/import_cache.py`](../api/import_cache.py)) already drops the Explore caches when an import completes. Now it
also:

- includes the read rules in its marker state (`|removed-1`). The first poll after this release deploys flushes
  every cache filled under the old rules, even with no new import.
- drops more families with an import: `credits:*`, `label-dna:*`, `label-similar:*`, `recommend:similar:*`,
  `network:*`, `recommend:explore:*` (personal recommendations and fit) and `nlq:*` (answers quote graph reads).
- records the state it last saw in each process (`import_cache.observed_state()`). Results built in a process or in
  the background are tied to that state, so every replica retires them on its next poll **without a restart**:
  - the autocomplete in-process cache key
  - Explore hubs: each hub records the state it was built under, and completed hub stages are reused only under the
    same state. The hub key is `explore-hub:v2:`.
  - the genre tree: the state is part of the signature it compares. The snapshot key is `genre-tree:v2`.
- The strata catalog cache format is 2: releases and the root carry the flag. A format-1 entry is a miss.

Results stored outside catalog-api are replaced by their own jobs. analytics-engine deletes its stored release rarity
and refills it from the release-id pages, which skip removed releases. So a removed release drops out on the next run,
and a returned one is scored again. Its other stored results are replaced by their next computation over the filtered
reads below.

## Query plans

Every changed statement keeps the plan it had. Base and patched plans were compared on a throwaway Neo4j (the pinned
`neo4j:2026-community` image) seeded with the pinned database-schema indexes and a realistic shape: 395,345 nodes
(300,000 releases, 60,000 masters, 20,000 artists, 5,000 labels, 10,000 people, 5 users, 15 genres, 300 styles), with
**2 % of each marked label removed**, the real case. Of 222 statements, 43 operator trees changed. Every change adds
`Filter` or `CacheProperties` operators on rows already reached through the same index seeks. There were no new label
scans, no lost index seeks, and no exhaustive shortest-path fallback: the path filter
`all(node IN nodes(p) WHERE LIVE(node))` is evaluated inside `ShortestPath`. With the RANGE index in place, counting
the 6,000 removed releases is one `NodeIndexSeek` (6,001 db hits) and the live totals were exact for all four labels.

## Every read, and its decision

L: left out. M: shown, marked. U: unchanged, with the reason.

### `api/queries/neo4j_queries.py`

| read | decision |
|---|---|
| `autocomplete_artist`, `autocomplete_label` | L. Filtered after the fulltext YIELD, with twice the candidate pool so the limit is still reached. |
| `autocomplete_genre`, `autocomplete_style` | U: not marked labels. |
| `find_shortest_path` | L for every node in the path. A removed endpoint raises `PathEndpointRemovedError`: the route answers `404` with `removed_from_discogs: true`, never "no path", which would read as a fact about the music. The endpoint check rides on the hub-degree guard's statement, which now always runs. |
| `explore_artist` (name lookup, aliases, groups, members, fallback counts) | L |
| `explore_label`, `_RESOLVE_LABEL_CYPHER` | L by name; M by id. Fallback counts are live. |
| `explore_genre`, `explore_style` | U: stored totals, see above. |
| all `expand_*` (releases, labels, artists, aliases; artist, genre, label, style) and their `count_*` | L on the release and on the expanded artist or label. The count specs filter the same nodes as the expansions. |
| `get_artist_details` | M for the artist; its releases and groups are live. |
| `get_release_details` | M for the release; its artists and labels are live. |
| `get_label_details` | M; the year series is over live releases. |
| `get_genre_details`, `get_style_details` | U for stored totals; the live fallbacks are L. |
| `trends_*` | L in the live reads; the stored series is a stored total. |
| `get_year_range` | L |
| `get_graph_stats`, `count_removed` | L as described under totals. |

### Other query modules

| module | reads | decision |
|---|---|---|
| `collaborator_queries` | identity; collaborators and their count | M; L (release and collaborator) |
| `credits_queries` | person credits, count, timeline, shared credits, connections (1 and 2 hops), profile, role breakdown, live leaderboard | L on releases and on the `SAME_AS` artist. The stored leaderboard is a stored total. |
| `credits_queries` | release credits | the release is looked up by id; the `SAME_AS` artist is L |
| `fit_queries` | `_COLLECTION_CYPHER` | U: the caller's own holdings |
| `fit_queries` | `_RELEASE_CONTEXT_CYPHER` | M for the candidate; its artists, labels, master and sibling pressings are L |
| `gap_queries` | label, artist and master gaps and their counts | L: a removed release is never a gap |
| `gap_queries` | gap summaries | `total` = live releases + owned releases that are removed, `owned` = all owned, `missing` = `total - owned`, equal to the gap list's total |
| `gap_queries` | metadata by id | M |
| `genre_tree_queries` | genre count, genre styles | L |
| `insights_neo4j_queries` | genre trends (2), style year, style genre, style total, genre year, style landmarks, label longevity, monthly anniversaries, style co-tags | L |
| `insights_neo4j_queries` | artist centrality | L on the artist ranked. The degree is the degree store's, so an edge to a removed node still counts: recounting live neighbours of every artist would be a whole-graph traversal. |
| `label_dna_queries` | identity | M (stored counts, or live counts when absent) |
| `label_dna_queries` | genre, style, genre-style, year, format, media and medium profiles; similar-label candidates (stored and live); candidates' genre vectors and counts | L. A removed label is never a similar label. |
| `musicbrainz_queries` | artist metadata by id | M |
| `musicbrainz_queries` | relationships | L on the related artist |
| `musicbrainz_queries` | enrichment status `mbid` counts | L |
| `musicbrainz_queries` | MusicBrainz-sourced relationship counts | U: a coverage figure about what the enricher wrote |
| `network_queries` | identity | M |
| `network_queries` | collaborator page, cluster neighbours, primary genre | L |
| `network_queries` | centrality | M for the artist; the degree counts edges to live neighbours, collaborators, groups and aliases are live |
| `rarity_queries` | release-id pages, keyset ids, members of a graph node | L |
| `rarity_queries` | per-release signals for a page of live ids: title and artist, temporal siblings, pressing siblings (`grooved.PRESSING_QUERY`), labels and artists | L on siblings, artists and labels |
| `rarity_queries` | media, degree, artist degree, label size, genre counts | U: signals about a live release; degrees and label sizes are degree-store or stored counts |
| `rarity_queries` | release count (coverage) | L via `count_removed` when indexed |
| `recommend_queries` | identity | M; the release count is live |
| `recommend_queries` | profiles (single and batch), candidates, profiled-artist summary, label affinity, blind spots | L. A precomputed similar list can name an artist removed since; it is omitted like an unknown one. |
| `recommend_queries` | collector counts | U: counts the users holding given releases |
| `strata_queries` | root | M |
| `strata_queries` | ladder | flagged for every release; `api.strata` drops a removed release unless the caller owns or wants it, then draws it marked. Masters and co-credits are live; the root stays in its own credit. |
| `strata_queries` | marks, labels by id | U: the caller's own edges; titles of drawn entries |
| `strata_queries` | shared personnel, sibling masters | L |
| `taste_queries` | collection count, heatmap, obscurity, drift, top labels, taste projection | U: the caller's own collection |
| `taste_queries` | blind spots | L on the evidence releases |
| `user_queries` | collection, wantlist | M per row; counts unchanged |
| `user_queries` | recommendations | L |
| `user_queries` | collection stats, timeline, evolution, release status | U: the caller's own collection |

### Outside `api/queries`

| module | reads | decision |
|---|---|---|
| `explore_discovery` | start node, frontier expansion, hub listing, hub releases, artist and label hub members, witnesses | L. A removed label is not a hub. |
| `explore_discovery` | popularity | U: degree-store ranking of candidates already live |
| `missing_preview` | catalog page and co-credits | L: a removed release is never missing |
| `nlq/tools` | find path | a removed endpoint is answered as removed, like the route |
| `routers/insights_compute`, `syncer` | writes | U |

## Findings for other repositories

catalog-api only reads. These changes belong elsewhere and are not filed from here.

- **discogs-graph-enricher**: leave removed records out of the stored statistics listed above, and bump
  `STATS_VERSION`. Then the stored totals agree with the lists.
- **database-schema**: a RANGE index on `removed_from_discogs` for Artist, Label, Master and Release, so graph totals
  can subtract removed nodes in constant-ish time.
- **graph-explorer** and **mcp-server**: show the additive marks, and treat the removed-endpoint `404` on paths as
  "removed from Discogs". The graph-explorer contract's `node_label` `response_fields` gained the two fields.
