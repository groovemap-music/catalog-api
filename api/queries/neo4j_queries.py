"""Neo4j Cypher queries for Explore service.

All database queries are defined here to keep the API layer thin.

Graph model reference:
  (Release)-[:BY]->(Artist)         Release is by Artist
  (Release)-[:ON]->(Label)          Release is on Label
  (Release)-[:IS]->(Genre)          Release is genre
  (Release)-[:IS]->(Style)          Release is style
  (Release)-[:DERIVED_FROM]->(Master)  Release derived from Master
  (Artist)-[:ALIAS_OF]->(Artist)    Artist alias
  (Artist)-[:MEMBER_OF]->(Artist)   Artist is member of group

Note: Release.year is denormalised from the release's own 'released' date at
ingest time, so queries can use r.year directly without joining to Master.
The release_year_index on Release.year makes ORDER BY year efficient.
"""

import asyncio
import re
from dataclasses import dataclass
from typing import Any

import structlog
from common import AsyncResilientNeo4jDriver

from api import request_budgets
from api.queries.helpers import run_count, run_query, run_single
from api.queries.insights_neo4j_queries import (
    PLACEHOLDER_LABEL_IDS,
    PLACEHOLDER_LABEL_NAME,
    REAL_LABELS_NAMED_LIKE_PLACEHOLDERS,
)
from api.queries.removed import MARKED_LABELS, mark_fields
from api.queries.removed import cypher as with_removed


logger = structlog.get_logger(__name__)


# Lucene special characters that must be escaped in fulltext queries
_LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}[\]^"~*?:\\/])')


def _escape_lucene_query(query: str) -> str:
    """Escape Lucene special characters in a fulltext search query."""
    return _LUCENE_SPECIAL_RE.sub(r"\\\1", query)


# Score boost for a whole-name match. Prefix (wildcard) terms are constant-score in Lucene, so without this
# every match scored 1.0 and ``ORDER BY score LIMIT n`` kept an arbitrary n (audit H15).
_EXACT_BOOST = 100


def _escape_lucene_phrase(text: str) -> str:
    """Escape what is special inside a quoted Lucene phrase: the quote and the backslash."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


# The standard analyzer splits on everything but letters, digits and apostrophes or dots inside a word, so
# "jay-z" is indexed as jay + z and "ac/dc" as ac + dc. The query is cut the same way.
_ANALYZER_TOKEN_RE = re.compile(r"\w+(?:['\u2019.]\w+)*")


def _analyzer_tokens(query: str) -> list[str]:
    # Lower-cased, as the analyzer lower-cases names: Lucene operators are upper-case words, so a typed AND, OR or NOT
    # must reach the parser as an ordinary word.
    return [token.lower() for token in _ANALYZER_TOKEN_RE.findall(query)]


def _build_autocomplete_query(query: str) -> str:
    """Build a Lucene fulltext query: names holding every typed token as a prefix, best matches boosted.

    Input is cut into tokens the way the index analyzer cuts names (``jay-z`` is ``jay`` and ``z``, ``ac/dc`` is
    ``ac`` and ``dc``) and every token is required, each as a prefix: ``jay* AND z*``. Splitting is what makes
    punctuated names findable at all (the old query matched none) and ANDing is what keeps names containing only one
    of the tokens out. Plain input matches exactly what ``t1* AND t2*`` matched before (``dav bo`` still finds
    ``David Bowie``). On top of that:

    * with two or more tokens, the whole phrase is boosted, so a name that is those words and nothing else
      outranks a longer name that merely starts with them (Lucene's length normalisation then puts the
      shorter name first);
    * with one token, a name containing that whole word is boosted over one that only starts with it.

    Input with no word characters at all falls back to the escaped terms as prefixes, which match nothing.
    """
    tokens = _analyzer_tokens(query)
    if not tokens:
        return " AND ".join(_escape_lucene_query(term) + "*" for term in query.split())
    escaped = [_escape_lucene_query(token) for token in tokens]
    if len(escaped) == 1:
        return f"({escaped[0]}^{_EXACT_BOOST} OR {escaped[0]}*)"
    required = " AND ".join(f"{token}*" for token in escaped)
    phrase = _escape_lucene_phrase(" ".join(tokens))
    return f'"{phrase}"^{_EXACT_BOOST} OR ({required})'


@dataclass(frozen=True, slots=True)
class _AutocompleteSpec:
    index: str
    id_expression: str
    rank_expression: str | None = None
    # Lucene's cut keeps the first `limit` names it scored, so a tie straddling that cut drops names that the
    # rank would have put first. A ranked spec scores a wider pool and cuts after it.
    candidate_pool: int | None = None
    # Artists and labels can be removed from Discogs (docs/removed-records.md): Lucene still holds their names, so the
    # pool is doubled and the removed ones are dropped after the index cut, which keeps ``limit`` live names available.
    marked: bool = False


async def _autocomplete(
    driver: AsyncResilientNeo4jDriver,
    spec: _AutocompleteSpec,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    # The limit goes to Lucene, which then keeps the highest-scoring names instead of scoring every match
    # ('the*' matches tens of thousands; 119 ms warm before, 4 to 7 ms now). The tie-break only orders names
    # Lucene scored equally: a name equal to what was typed, then the shorter, then the lower id.
    # A spec with a rank expression orders names Lucene scored equally by it, after the exact-name check
    # and before the length: an artist with more releases comes first. A missing property counts as 0, so
    # names without it keep the order they had.
    rank = f"{spec.rank_expression} DESC, " if spec.rank_expression else ""
    pool = max(limit, spec.candidate_pool or limit) * (2 if spec.marked else 1)
    live = "\n    WHERE LIVE(node)" if spec.marked else ""
    cypher = with_removed(f"""
    CALL db.index.fulltext.queryNodes('{spec.index}', $query, {{limit: $pool}})
    YIELD node, score{live}
    RETURN {spec.id_expression} AS id, node.name AS name, score
    ORDER BY score DESC, toLower(node.name) = $typed DESC, {rank}size(node.name), id
    LIMIT $limit
    """)
    return await run_query(driver, cypher, query=_build_autocomplete_query(query), limit=limit, pool=pool, typed=" ".join(query.split()).lower())


_ARTIST_AUTOCOMPLETE = _AutocompleteSpec(
    "artist_name_fulltext", "node.id", rank_expression="coalesce(node.release_count, 0)", candidate_pool=50, marked=True
)
_LABEL_AUTOCOMPLETE = _AutocompleteSpec("label_name_fulltext", "node.id", marked=True)
_GENRE_AUTOCOMPLETE = _AutocompleteSpec("genre_name_fulltext", "node.name")
_STYLE_AUTOCOMPLETE = _AutocompleteSpec("style_name_fulltext", "node.name")


_LABEL_MAP: dict[str, str] = {
    "artist": "Artist",
    "label": "Label",
    "genre": "Genre",
    "style": "Style",
    "master": "Master",
    "release": "Release",
}

# Known relationship types in the graph — restricting shortestPath to these
# prevents traversal of internal Neo4j edges (fulltext indexes, etc.).
_PATH_REL_TYPES = "BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM"

# shortestPath depth bounds. ``max_depth`` is interpolated as a Cypher integer
# literal (see below) so it must be clamped server-side, not merely
# int()-coerced — an unbounded value (e.g. from a model-steered NLQ tool
# call) produces an exhaustive bidirectional BFS over the whole edge set that
# runs up to the query timeout. Single source of truth for every caller
# (HTTP /api/path route, NLQ find_path tool); the HTTP route additionally
# enforces the same bound at the FastAPI layer for a clean 422.
MIN_PATH_DEPTH = 1
MAX_PATH_DEPTH = 10
DEFAULT_PATH_DEPTH = 6


class PathTooBroadError(Exception):
    """Both path endpoints are hubs: a search between them would sweep a large part of the graph."""

    def __init__(self, from_degree: int, to_degree: int, threshold: int) -> None:
        super().__init__(f"path endpoints have degree {from_degree} and {to_degree}, above {threshold}")
        self.from_degree = from_degree
        self.to_degree = to_degree
        self.threshold = threshold


class PathEndpointRemovedError(Exception):
    """An endpoint the caller picked is a record Discogs removed: a path to it would be a fact about a withdrawn record."""

    def __init__(self, endpoint_id: str) -> None:
        super().__init__(f"path endpoint {endpoint_id!r} was removed from Discogs")
        self.endpoint_id = endpoint_id


class TrendsBusyError(Exception):
    """The live trends traversal is already running at its concurrency limit."""


# Degree of both endpoints in one statement. ``COUNT { (n)--() }`` on an untyped single-hop pattern is answered
# from the node's degree store, so even Rock costs a handful of db hits, not a traversal.
_PATH_DEGREE_TIMEOUT_SECONDS = 3.0


async def _guard_path_hubs(
    driver: AsyncResilientNeo4jDriver,
    a_match: str,
    b_match: str,
    from_id: str,
    to_id: str,
) -> None:
    """Refuse a path search whose two endpoints are both hubs (degree above ``PATH_HUB_DEGREE_THRESHOLD``).

    A hub on one end alone is fine: the other end's few edges bound the first frontier. Hub to hub is the
    case that expands millions of relationships from both sides, so it is refused up front rather than
    left to run into the server timeout. A threshold of 0 disables the guard.

    The same statement reads both endpoints' removed marks: an endpoint Discogs removed raises
    :class:`PathEndpointRemovedError` rather than answering "no path", which would read as a fact about the music.
    The degrees are the degree store's, a cost guard and not a count anyone is shown.
    """
    threshold = request_budgets.path_hub_degree()
    record = await run_single(
        driver,
        with_removed(
            f"MATCH {a_match}, {b_match} RETURN COUNT {{ (a)--() }} AS from_degree, COUNT {{ (b)--() }} AS to_degree, "
            "REMOVED(a) AS from_removed, REMOVED(b) AS to_removed"
        ),
        timeout=_PATH_DEGREE_TIMEOUT_SECONDS,
        from_id=from_id,
        to_id=to_id,
    )
    if not record:
        return
    if record.get("from_removed"):
        raise PathEndpointRemovedError(from_id)
    if record.get("to_removed"):
        raise PathEndpointRemovedError(to_id)
    if threshold <= 0:
        return
    from_degree = int(record.get("from_degree") or 0)
    to_degree = int(record.get("to_degree") or 0)
    if from_degree > threshold and to_degree > threshold:
        raise PathTooBroadError(from_degree, to_degree, threshold)


async def find_shortest_path(
    driver: AsyncResilientNeo4jDriver,
    from_id: str,
    to_id: str,
    max_depth: int = DEFAULT_PATH_DEPTH,
    from_type: str = "",
    to_type: str = "",
) -> dict[str, Any] | None:
    """Find the shortest path between two nodes by their string IDs.

    Returns a dict with keys ``nodes`` (list of node property dicts) and
    ``rels`` (list of relationship type strings), or None if no path exists.
    Each node dict has: id, name, labels.

    ``max_depth`` is interpolated as an integer literal in Cypher (it cannot
    be a query parameter), so it is clamped here to
    ``[MIN_PATH_DEPTH, MAX_PATH_DEPTH]`` as a backstop regardless of what
    the caller passes — callers should still validate/clamp their own input
    (e.g. for a clean 422 at an HTTP boundary) rather than relying solely on
    this internal clamp.

    Every node on the path, endpoints included, is live (docs/removed-records.md): the path never runs through a
    record Discogs removed, and an endpoint that is itself removed raises :class:`PathEndpointRemovedError`.

    ``from_type`` and ``to_type`` (e.g. "artist", "label") allow the query
    to use label-specific indexes instead of AllNodesScan.  When a type uses
    ``name`` as its identifier (Genre, Style), ``$from_id`` / ``$to_id`` are
    matched against the ``name`` property instead of ``id``.
    """
    depth = max(MIN_PATH_DEPTH, min(int(max_depth), request_budgets.path_max_depth(MAX_PATH_DEPTH)))
    from_label = _LABEL_MAP.get(from_type, "")
    to_label = _LABEL_MAP.get(to_type, "")

    # Genre/Style nodes use 'name' as their identifier, not 'id'
    from_prop = "name" if from_type in ("genre", "style") else "id"
    to_prop = "name" if to_type in ("genre", "style") else "id"

    a_match = f"(a:{from_label} {{{from_prop}: $from_id}})" if from_label else "(a {id: $from_id})"
    b_match = f"(b:{to_label} {{{to_prop}: $to_id}})" if to_label else "(b {id: $to_id})"

    await _guard_path_hubs(driver, a_match, b_match, from_id, to_id)

    cypher = with_removed(f"""
    MATCH {a_match}, {b_match}
    MATCH p = shortestPath((a)-[:{_PATH_REL_TYPES}*..{depth}]-(b))
    WHERE all(node IN nodes(p) WHERE LIVE(node))
    RETURN [node IN nodes(p) | {{
               id: coalesce(node.id, node.name),
               name: coalesce(node.name, node.title, ''),
               labels: labels(node)
           }}] AS nodes,
           [rel IN relationships(p) | type(rel)] AS rels
    """)
    return await run_single(driver, cypher, timeout=request_budgets.path_timeout_seconds(), from_id=from_id, to_id=to_id)


# --- Autocomplete ---


async def autocomplete_artist(driver: AsyncResilientNeo4jDriver, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search artists by name using fulltext index."""
    return await _autocomplete(driver, _ARTIST_AUTOCOMPLETE, query, limit)


async def autocomplete_label(driver: AsyncResilientNeo4jDriver, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search labels by name using fulltext index."""
    return await _autocomplete(driver, _LABEL_AUTOCOMPLETE, query, limit)


async def autocomplete_genre(driver: AsyncResilientNeo4jDriver, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search genres by name using fulltext index."""
    return await _autocomplete(driver, _GENRE_AUTOCOMPLETE, query, limit)


async def autocomplete_style(driver: AsyncResilientNeo4jDriver, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search styles by name using fulltext index."""
    return await _autocomplete(driver, _STYLE_AUTOCOMPLETE, query, limit)


# --- Explore (center node + category nodes) ---


async def explore_artist(driver: AsyncResilientNeo4jDriver, name: str) -> dict[str, Any] | None:
    """Get artist center node with category counts.

    ``release_count`` and ``label_count`` are read from the Artist node's stored ``release_count``
    and ``label_count`` properties (written by discogs-graph-enricher's post-import stats, like
    Genre, Label and Style) when both are present: a property read instead of a traversal of every
    release the artist is credited on and every label of those releases (339,676 db hits for Bowie).
    An artist without them falls back to the live traversal, which defines what the stored values
    must equal: distinct releases by the artist, and distinct labels of those releases.

    alias_count is always live. It dedups across ALIAS_OF/MEMBER_OF categories the same way
    count_artist_aliases and expand_artist_aliases do, so an artist reachable
    through more than one category still contributes exactly one, and it moves with those edges
    rather than with a maintenance run.

    A name resolves only to a live artist, and only live releases, labels and related artists count
    (docs/removed-records.md); a removed artist is still reachable by id through :func:`get_artist_details`.
    The stored counts are the enricher's and may still include removed releases until it excludes them.
    """
    cypher = with_removed("""
    MATCH (a:Artist {name: $name})
    WHERE LIVE(a)
    CALL {
        WITH a
        OPTIONAL MATCH (a)-[:ALIAS_OF]->(alias:Artist) WHERE LIVE(alias)
        WITH a, collect(DISTINCT alias.id) AS alias_ids
        OPTIONAL MATCH (a)-[:MEMBER_OF]->(grp:Artist) WHERE LIVE(grp)
        WITH a, alias_ids, collect(DISTINCT grp.id) AS group_ids
        OPTIONAL MATCH (m:Artist)-[:MEMBER_OF]->(a) WHERE LIVE(m)
        WITH alias_ids, group_ids, collect(DISTINCT m.id) AS member_ids
        UNWIND (alias_ids + group_ids + member_ids) AS related_id
        WITH DISTINCT related_id WHERE related_id IS NOT NULL
        RETURN count(related_id) AS alias_count
    }
    RETURN a.id AS id, a.name AS name,
           a.release_count AS release_count,
           a.label_count AS label_count,
           alias_count
    """)
    result = await run_single(driver, cypher, name=name)
    if not result:
        return None
    if result.get("release_count") is not None and result.get("label_count") is not None:
        return result

    # Fallback: live traversal, for artists the post-import stats have not reached.
    fallback_cypher = with_removed("""
    MATCH (a:Artist {id: $id})
    RETURN COUNT { MATCH (r:Release)-[:BY]->(a) WHERE LIVE(r) RETURN DISTINCT r } AS release_count,
           COUNT { MATCH (r:Release)-[:BY]->(a), (r)-[:ON]->(l:Label) WHERE LIVE(r) AND LIVE(l) RETURN DISTINCT l } AS label_count
    """)
    counts = await run_single(driver, fallback_cypher, id=result["id"])
    return {**result, "release_count": counts["release_count"], "label_count": counts["label_count"]} if counts else result


async def explore_genre(driver: AsyncResilientNeo4jDriver, name: str) -> dict[str, Any] | None:
    """Get genre center node with pre-computed category counts.

    Reads release_count, artist_count, label_count, style_count directly
    from Genre node properties (set during graphinator post-import).
    This replaces 4 independent traversal queries (~200M DB hits for Rock)
    with a single property read (~3 DB hits).
    """
    cypher = """
    MATCH (g:Genre {name: $name})
    RETURN g.name AS id, g.name AS name,
           g.release_count AS release_count,
           g.artist_count AS artist_count,
           g.label_count AS label_count,
           g.style_count AS style_count
    """
    result = await run_single(driver, cypher, name=name)
    if not result:
        return None
    return {
        "id": result["id"],
        "name": result["name"],
        "release_count": result.get("release_count") or 0,
        "artist_count": result.get("artist_count") or 0,
        "label_count": result.get("label_count") or 0,
        "style_count": result.get("style_count") or 0,
    }


class AmbiguousLabelNameError(Exception):
    """A label name matched more than one Label node; the caller must choose one by id."""

    def __init__(self, name: str, candidates: list[dict[str, Any]]) -> None:
        super().__init__(f"Label name '{name}' matches {len(candidates)} labels")
        self.name = name
        self.candidates = candidates


_RESOLVE_LABEL_CYPHER = with_removed("MATCH (l:Label {name: $name}) WHERE LIVE(l) RETURN l.id AS id, l.name AS name ORDER BY l.id")


async def resolve_label_id(driver: AsyncResilientNeo4jDriver, name: str) -> str | None:
    """The id of the one label called ``name``; ``None`` when there is none.

    Raises :class:`AmbiguousLabelNameError` when several labels share the name (Discogs has many), so a name
    never merges their releases, counts or expansion. Only live labels count: a label Discogs removed neither
    answers to its name nor makes a live label's name ambiguous (docs/removed-records.md).
    """
    matches = await run_query(driver, _RESOLVE_LABEL_CYPHER, name=name)
    if not matches:
        return None
    if len(matches) > 1:
        raise AmbiguousLabelNameError(name, matches)
    return str(matches[0]["id"])


async def _label_id(driver: AsyncResilientNeo4jDriver, name: str, label_id: str | None) -> str | None:
    """``label_id`` when the caller has it, else the one label ``name`` resolves to."""
    return label_id if label_id is not None else await resolve_label_id(driver, name)


async def explore_label(driver: AsyncResilientNeo4jDriver, name: str, label_id: str | None = None) -> dict[str, Any] | None:
    """Get label center node with pre-computed category counts.

    Reads release_count, artist_count, genre_count directly from Label
    node properties (set during graphinator post-import).  This replaces
    a 1.2M DB-hit traversal with a single property read (~3 DB hits).
    Falls back to live traversal if pre-computed properties are absent.

    The label is identified by ``label_id`` when given, else by ``name`` when exactly one live label has it
    (:class:`AmbiguousLabelNameError` when several do). A label picked by id is answered even when Discogs
    removed it, marked with ``removed_from_discogs`` and ``removed_in_dump``; the live counts leave removed
    releases and artists out (docs/removed-records.md).
    """
    label_id = await _label_id(driver, name, label_id)
    if label_id is None:
        return None
    cypher = with_removed("""
    MATCH (l:Label {id: $id})
    RETURN l.id AS id, l.name AS name,
           l.release_count AS release_count,
           l.artist_count AS artist_count,
           l.genre_count AS genre_count,
           MARKS(l)
    """)
    result = await run_single(driver, cypher, id=label_id)
    if not result:
        return None
    marked = mark_fields(result)

    # If pre-computed stats exist, return them directly
    if result.get("release_count") is not None:
        return {
            "id": result["id"],
            "name": result["name"],
            "release_count": result["release_count"],
            "artist_count": result.get("artist_count") or 0,
            "genre_count": result.get("genre_count") or 0,
            **marked,
        }

    # Fallback: live traversal (for labels without pre-computed stats)
    fallback_cypher = with_removed("""
    MATCH (l:Label {id: $id})
    CALL (l) {
        MATCH (l)<-[:ON]-(r:Release)
        WHERE LIVE(r)
        OPTIONAL MATCH (r)-[:BY]->(a:Artist) WHERE LIVE(a)
        OPTIONAL MATCH (r)-[:IS]->(g:Genre)
        RETURN count(DISTINCT r) AS release_count,
               count(DISTINCT a) AS artist_count,
               count(DISTINCT g) AS genre_count
    }
    RETURN l.id AS id, l.name AS name,
           release_count, artist_count, genre_count
    """)
    counted = await run_single(driver, fallback_cypher, id=label_id)
    return {**counted, **marked} if counted else None


async def explore_style(driver: AsyncResilientNeo4jDriver, name: str) -> dict[str, Any] | None:
    """Get style center node with pre-computed category counts.

    Reads release_count, artist_count, label_count, genre_count directly
    from Style node properties (set during graphinator post-import).
    This replaces 4 independent traversal queries with a single property read.
    """
    cypher = """
    MATCH (s:Style {name: $name})
    RETURN s.name AS id, s.name AS name,
           s.release_count AS release_count,
           s.artist_count AS artist_count,
           s.label_count AS label_count,
           s.genre_count AS genre_count
    """
    result = await run_single(driver, cypher, name=name)
    if not result:
        return None
    return {
        "id": result["id"],
        "name": result["name"],
        "release_count": result.get("release_count") or 0,
        "artist_count": result.get("artist_count") or 0,
        "label_count": result.get("label_count") or 0,
        "genre_count": result.get("genre_count") or 0,
    }


# --- Expand (populate category children) ---
#
# Every ORDER BY below carries `id` (or, for _expand_releases, `id` after the
# year sort) as a unique, index-backed tiebreaker. SKIP/LIMIT pagination
# requires a TOTAL order to stay stable across separate query executions —
# without one, Neo4j's ordering of a tied group (e.g. many artists all with
# release_count=1) is not guaranteed identical between the offset=0 and
# offset=50 requests, so pages can duplicate and drop rows even though
# count_* reports the correct total. Same tiebreaker discipline the SQL side
# already applies (search_queries.py's `data_id`, rarity_queries.py's
# `release_id`) — expand_artist_aliases (ORDER BY id on unique item.id) was
# already safe; these were not.


def _year_filter(before_year: int | None, *, compact: bool = False, live: tuple[str, ...] = ()) -> str:
    """The WHERE clause of an expansion or count: every node in ``live`` not removed, and the year bound."""
    conditions = [f"LIVE({var})" for var in live]
    if before_year:
        conditions.append("r.year <= $before_year AND r.year > 0")
    if not conditions:
        return ""
    prefix = " " if compact else "\n    "
    return f"{prefix}WHERE {' AND '.join(conditions)}"


def _query_params(
    name: str,
    *,
    before_year: int | None = None,
    limit: int | None = None,
    offset: int | None = None,
    key: str = "name",
) -> dict[str, Any]:
    params: dict[str, Any] = {key: name}
    if limit is not None:
        params["limit"] = limit
    if offset is not None:
        params["offset"] = offset
    if before_year:
        params["before_year"] = before_year
    return params


@dataclass(frozen=True, slots=True)
class _AggregateExpandSpec:
    match_clause: str
    return_clause: str
    key: str = "name"  # the query parameter the match clause reads: "id" for a label, whose id is unique
    # The variables that must be live (docs/removed-records.md): the release, the grouped node when it can be removed,
    # and a center matched by name (by name only live nodes answer). A label center matched by id is not filtered.
    live: tuple[str, ...] = ("r",)


async def _expand_aggregate(
    driver: AsyncResilientNeo4jDriver,
    spec: _AggregateExpandSpec,
    name: str,
    limit: int,
    offset: int,
    *,
    before_year: int | None,
) -> list[dict[str, Any]]:
    cypher = with_removed(f"""
    MATCH {spec.match_clause}{_year_filter(before_year, live=spec.live)}
    RETURN {spec.return_clause}
    ORDER BY release_count DESC, id
    SKIP $offset
    LIMIT $limit
    """)
    return await run_query(driver, cypher, **_query_params(name, before_year=before_year, limit=limit, offset=offset, key=spec.key))


_ARTIST_LABELS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:BY]->(a:Artist {name: $name}), (r)-[:ON]->(l:Label)",
    "l.id AS id, l.name AS name, 'label' AS type, count(DISTINCT r) AS release_count",
    live=("r", "a", "l"),
)
_GENRE_ARTISTS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:BY]->(a:Artist)",
    "a.id AS id, a.name AS name, 'artist' AS type, count(r) AS release_count",
    live=("r", "a"),
)
_GENRE_LABELS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:ON]->(l:Label)",
    "l.id AS id, l.name AS name, 'label' AS type, count(DISTINCT r) AS release_count",
    live=("r", "l"),
)
_GENRE_STYLES_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:IS]->(s:Style)",
    "s.name AS id, s.name AS name, 'style' AS type, count(DISTINCT r) AS release_count",
)
_LABEL_ARTISTS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:ON]->(l:Label {id: $id}), (r)-[:BY]->(a:Artist)",
    "a.id AS id, a.name AS name, 'artist' AS type, count(DISTINCT r) AS release_count",
    key="id",
    live=("r", "a"),
)
_LABEL_GENRES_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:ON]->(l:Label {id: $id}), (r)-[:IS]->(g:Genre)",
    "g.name AS id, g.name AS name, 'genre' AS type, count(DISTINCT r) AS release_count",
    key="id",
)
_STYLE_ARTISTS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:BY]->(a:Artist)",
    "a.id AS id, a.name AS name, 'artist' AS type, count(r) AS release_count",
    live=("r", "a"),
)
_STYLE_LABELS_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:ON]->(l:Label)",
    "l.id AS id, l.name AS name, 'label' AS type, count(DISTINCT r) AS release_count",
    live=("r", "l"),
)
_STYLE_GENRES_EXPAND = _AggregateExpandSpec(
    "(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:IS]->(g:Genre)",
    "g.name AS id, g.name AS name, 'genre' AS type, count(DISTINCT r) AS release_count",
)


async def _expand_releases(
    driver: AsyncResilientNeo4jDriver,
    match_clause: str,
    name: str,
    limit: int,
    offset: int,
    *,
    before_year: int | None = None,
    key: str = "name",
    live: tuple[str, ...] = ("r",),
) -> list[dict[str, Any]]:
    """Get paginated live releases matching a MATCH clause (shared by artist/genre/label/style)."""
    # With before_year the filter keeps only 0 < year <= before_year, so no year is null and
    # ``year IS NULL ASC, year DESC, id`` is exactly ``r.year DESC, r.id``. Ordering by the
    # properties themselves lets Neo4j keep a bounded top-N instead of sorting every release
    # (Brass & Military: 8.6 s and 336 MB before; Rock: 336 MB).
    order_by = "r.year DESC, r.id" if before_year else "year IS NULL ASC, year DESC, id"
    cypher = with_removed(f"""
    MATCH {match_clause}{_year_filter(before_year, live=live)}
    RETURN r.id AS id, r.title AS name, 'release' AS type,
           CASE WHEN r.year > 0 THEN r.year ELSE null END AS year
    ORDER BY {order_by}
    SKIP $offset
    LIMIT $limit
    """)
    return await run_query(driver, cypher, **_query_params(name, before_year=before_year, limit=limit, offset=offset, key=key))


async def expand_artist_releases(
    driver: AsyncResilientNeo4jDriver, artist_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get releases by an artist."""
    return await _expand_releases(
        driver, "(r:Release)-[:BY]->(a:Artist {name: $name})", artist_name, limit, offset, before_year=before_year, live=("r", "a")
    )


async def expand_artist_labels(
    driver: AsyncResilientNeo4jDriver, artist_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get labels associated with an artist via their releases."""
    return await _expand_aggregate(driver, _ARTIST_LABELS_EXPAND, artist_name, limit, offset, before_year=before_year)


async def expand_artist_aliases(
    driver: AsyncResilientNeo4jDriver,
    artist_name: str,
    limit: int = 50,
    offset: int = 0,
    *,
    before_year: int | None = None,  # noqa: ARG001
) -> list[dict[str, Any]]:
    """Get aliases, group memberships, and members for an artist.

    Note: before_year is accepted for API consistency but intentionally ignored —
    aliases are timeless relationships, not bound to release years.
    """
    cypher = with_removed("""
    MATCH (a:Artist {name: $name})
    WHERE LIVE(a)
    OPTIONAL MATCH (a)-[:ALIAS_OF]->(alias:Artist) WHERE LIVE(alias)
    WITH a, collect(DISTINCT {id: alias.id, name: alias.name, type: 'artist'}) AS aliases
    OPTIONAL MATCH (a)-[:MEMBER_OF]->(grp:Artist) WHERE LIVE(grp)
    WITH a, aliases, collect(DISTINCT {id: grp.id, name: grp.name, type: 'artist'}) AS groups
    OPTIONAL MATCH (m:Artist)-[:MEMBER_OF]->(a) WHERE LIVE(m)
    WITH aliases, groups, collect(DISTINCT {id: m.id, name: m.name, type: 'artist'}) AS members
    UNWIND (aliases + groups + members) AS item
    WITH item WHERE item.id IS NOT NULL
    RETURN DISTINCT item.id AS id, item.name AS name, item.type AS type
    ORDER BY id
    SKIP $offset
    LIMIT $limit
    """)
    return await run_query(driver, cypher, name=artist_name, limit=limit, offset=offset)


async def expand_genre_releases(
    driver: AsyncResilientNeo4jDriver, genre_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get releases in a genre."""
    return await _expand_releases(driver, "(r:Release)-[:IS]->(g:Genre {name: $name})", genre_name, limit, offset, before_year=before_year)


async def expand_genre_artists(
    driver: AsyncResilientNeo4jDriver, genre_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get artists in a genre (via releases), ordered by release count."""
    return await _expand_aggregate(driver, _GENRE_ARTISTS_EXPAND, genre_name, limit, offset, before_year=before_year)


async def expand_genre_labels(
    driver: AsyncResilientNeo4jDriver, genre_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get labels associated with a genre via releases."""
    return await _expand_aggregate(driver, _GENRE_LABELS_EXPAND, genre_name, limit, offset, before_year=before_year)


async def expand_genre_styles(
    driver: AsyncResilientNeo4jDriver, genre_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get styles (subgenres) associated with a genre via releases."""
    return await _expand_aggregate(driver, _GENRE_STYLES_EXPAND, genre_name, limit, offset, before_year=before_year)


async def expand_label_releases(
    driver: AsyncResilientNeo4jDriver,
    label_name: str,
    limit: int = 50,
    offset: int = 0,
    *,
    before_year: int | None = None,
    label_id: str | None = None,
) -> list[dict[str, Any]]:
    """Get releases on ONE label: ``label_id`` when given, else the one label called ``label_name``."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return []
    return await _expand_releases(driver, "(r:Release)-[:ON]->(l:Label {id: $id})", label_id, limit, offset, before_year=before_year, key="id")


async def expand_label_artists(
    driver: AsyncResilientNeo4jDriver,
    label_name: str,
    limit: int = 50,
    offset: int = 0,
    *,
    before_year: int | None = None,
    label_id: str | None = None,
) -> list[dict[str, Any]]:
    """Get artists on ONE label (by ``label_id``, else the one label called ``label_name``)."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return []
    return await _expand_aggregate(driver, _LABEL_ARTISTS_EXPAND, label_id, limit, offset, before_year=before_year)


async def expand_label_genres(
    driver: AsyncResilientNeo4jDriver,
    label_name: str,
    limit: int = 50,
    offset: int = 0,
    *,
    before_year: int | None = None,
    label_id: str | None = None,
) -> list[dict[str, Any]]:
    """Get genres associated with ONE label via releases (by ``label_id``, else the one label called ``label_name``)."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return []
    return await _expand_aggregate(driver, _LABEL_GENRES_EXPAND, label_id, limit, offset, before_year=before_year)


async def expand_style_releases(
    driver: AsyncResilientNeo4jDriver, style_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get releases in a style."""
    return await _expand_releases(driver, "(r:Release)-[:IS]->(s:Style {name: $name})", style_name, limit, offset, before_year=before_year)


async def expand_style_artists(
    driver: AsyncResilientNeo4jDriver, style_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get artists in a style (via releases), ordered by release count."""
    return await _expand_aggregate(driver, _STYLE_ARTISTS_EXPAND, style_name, limit, offset, before_year=before_year)


async def expand_style_labels(
    driver: AsyncResilientNeo4jDriver, style_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get labels associated with a style via releases."""
    return await _expand_aggregate(driver, _STYLE_LABELS_EXPAND, style_name, limit, offset, before_year=before_year)


async def expand_style_genres(
    driver: AsyncResilientNeo4jDriver, style_name: str, limit: int = 50, offset: int = 0, *, before_year: int | None = None
) -> list[dict[str, Any]]:
    """Get genres associated with a style via releases."""
    return await _expand_aggregate(driver, _STYLE_GENRES_EXPAND, style_name, limit, offset, before_year=before_year)


# --- Expand counts (for pagination totals) ---


@dataclass(frozen=True, slots=True)
class _CountSpec:
    match_clause: str
    target: str
    compact: bool = False
    key: str = "name"  # the query parameter the match clause reads: "id" for a label, whose id is unique
    # ("Genre", "artist_count"): the node label and the enricher-written property that holds this count.
    # The stored count is the enricher's, and until it leaves removed records out it can be higher than the live list
    # (docs/removed-records.md); paging never relies on it (the expand route reads one row past the page).
    stored: tuple[str, str] | None = None
    # The variables that must be live, as in the matching _AggregateExpandSpec, so the live count equals the list.
    live: tuple[str, ...] = ("r",)


async def _count(
    driver: AsyncResilientNeo4jDriver,
    spec: _CountSpec,
    name: str,
    *,
    before_year: int | None,
) -> int:
    if before_year is None and spec.stored is not None:
        label, prop = spec.stored
        params: dict[str, Any] = {spec.key: name}
        row = await run_single(driver, f"MATCH (n:{label} {{{spec.key}: ${spec.key}}}) RETURN n.{prop} AS total", **params)
        if row is not None and row["total"] is not None:
            return int(row["total"])
        # Node absent or the property not written yet: count live, as before.
    year_filter = _year_filter(before_year, compact=spec.compact, live=spec.live)
    if spec.compact:
        cypher = with_removed(f"MATCH {spec.match_clause}{year_filter} RETURN count(DISTINCT {spec.target}) AS total")
    else:
        cypher = with_removed(f"""
    MATCH {spec.match_clause}{year_filter}
    RETURN count(DISTINCT {spec.target}) AS total
    """)
    return await run_count(driver, cypher, **_query_params(name, before_year=before_year, key=spec.key))


_ARTIST_RELEASES_COUNT = _CountSpec("(r:Release)-[:BY]->(a:Artist {name: $name})", "r", compact=True, live=("r", "a"))
_ARTIST_LABELS_COUNT = _CountSpec("(r:Release)-[:BY]->(a:Artist {name: $name}), (r)-[:ON]->(l:Label)", "l", live=("r", "a", "l"))
_GENRE_RELEASES_COUNT = _CountSpec("(r:Release)-[:IS]->(g:Genre {name: $name})", "r", compact=True, stored=("Genre", "release_count"))
_GENRE_ARTISTS_COUNT = _CountSpec(
    "(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:BY]->(a:Artist)", "a", stored=("Genre", "artist_count"), live=("r", "a")
)
_GENRE_LABELS_COUNT = _CountSpec(
    "(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:ON]->(l:Label)", "l", stored=("Genre", "label_count"), live=("r", "l")
)
_GENRE_STYLES_COUNT = _CountSpec("(r:Release)-[:IS]->(g:Genre {name: $name}), (r)-[:IS]->(s:Style)", "s", stored=("Genre", "style_count"))
_LABEL_RELEASES_COUNT = _CountSpec("(r:Release)-[:ON]->(l:Label {id: $id})", "r", compact=True, key="id", stored=("Label", "release_count"))
_LABEL_ARTISTS_COUNT = _CountSpec(
    "(r:Release)-[:ON]->(l:Label {id: $id}), (r)-[:BY]->(a:Artist)", "a", key="id", stored=("Label", "artist_count"), live=("r", "a")
)
_LABEL_GENRES_COUNT = _CountSpec("(r:Release)-[:ON]->(l:Label {id: $id}), (r)-[:IS]->(g:Genre)", "g", key="id", stored=("Label", "genre_count"))
_STYLE_RELEASES_COUNT = _CountSpec("(r:Release)-[:IS]->(s:Style {name: $name})", "r", compact=True, stored=("Style", "release_count"))
_STYLE_ARTISTS_COUNT = _CountSpec(
    "(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:BY]->(a:Artist)", "a", stored=("Style", "artist_count"), live=("r", "a")
)
_STYLE_LABELS_COUNT = _CountSpec(
    "(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:ON]->(l:Label)", "l", stored=("Style", "label_count"), live=("r", "l")
)
_STYLE_GENRES_COUNT = _CountSpec("(r:Release)-[:IS]->(s:Style {name: $name}), (r)-[:IS]->(g:Genre)", "g", stored=("Style", "genre_count"))


async def count_artist_releases(driver: AsyncResilientNeo4jDriver, artist_name: str, *, before_year: int | None = None) -> int:
    """Count total releases by an artist."""
    return await _count(driver, _ARTIST_RELEASES_COUNT, artist_name, before_year=before_year)


async def count_artist_labels(driver: AsyncResilientNeo4jDriver, artist_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct labels associated with an artist."""
    return await _count(driver, _ARTIST_LABELS_COUNT, artist_name, before_year=before_year)


async def count_artist_aliases(driver: AsyncResilientNeo4jDriver, artist_name: str, *, before_year: int | None = None) -> int:  # noqa: ARG001
    """Count total distinct aliases, group memberships, and members for an artist.

    Mirrors expand_artist_aliases's dedup: an artist reachable through more
    than one category (e.g. both ALIAS_OF and MEMBER_OF the same node) must
    contribute exactly one to this total, matching the one row expand_artist_aliases
    returns for it — otherwise pagination's `total` disagrees with the
    enumerable row count.
    """
    cypher = with_removed("""
    MATCH (a:Artist {name: $name})
    WHERE LIVE(a)
    OPTIONAL MATCH (a)-[:ALIAS_OF]->(alias:Artist) WHERE LIVE(alias)
    WITH a, collect(DISTINCT alias.id) AS alias_ids
    OPTIONAL MATCH (a)-[:MEMBER_OF]->(grp:Artist) WHERE LIVE(grp)
    WITH a, alias_ids, collect(DISTINCT grp.id) AS group_ids
    OPTIONAL MATCH (m:Artist)-[:MEMBER_OF]->(a) WHERE LIVE(m)
    WITH alias_ids, group_ids, collect(DISTINCT m.id) AS member_ids
    UNWIND (alias_ids + group_ids + member_ids) AS related_id
    WITH DISTINCT related_id WHERE related_id IS NOT NULL
    RETURN count(related_id) AS total
    """)
    return await run_count(driver, cypher, name=artist_name)


async def count_genre_releases(driver: AsyncResilientNeo4jDriver, genre_name: str, *, before_year: int | None = None) -> int:
    """Count total releases in a genre."""
    return await _count(driver, _GENRE_RELEASES_COUNT, genre_name, before_year=before_year)


async def count_genre_artists(driver: AsyncResilientNeo4jDriver, genre_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct artists in a genre."""
    return await _count(driver, _GENRE_ARTISTS_COUNT, genre_name, before_year=before_year)


async def count_genre_labels(driver: AsyncResilientNeo4jDriver, genre_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct labels associated with a genre."""
    return await _count(driver, _GENRE_LABELS_COUNT, genre_name, before_year=before_year)


async def count_genre_styles(driver: AsyncResilientNeo4jDriver, genre_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct styles associated with a genre."""
    return await _count(driver, _GENRE_STYLES_COUNT, genre_name, before_year=before_year)


async def count_label_releases(
    driver: AsyncResilientNeo4jDriver, label_name: str, *, before_year: int | None = None, label_id: str | None = None
) -> int:
    """Count total releases on ONE label (by ``label_id``, else the one label called ``label_name``)."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return 0
    return await _count(driver, _LABEL_RELEASES_COUNT, label_id, before_year=before_year)


async def count_label_artists(
    driver: AsyncResilientNeo4jDriver, label_name: str, *, before_year: int | None = None, label_id: str | None = None
) -> int:
    """Count total distinct artists on ONE label (by ``label_id``, else the one label called ``label_name``)."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return 0
    return await _count(driver, _LABEL_ARTISTS_COUNT, label_id, before_year=before_year)


async def count_label_genres(
    driver: AsyncResilientNeo4jDriver, label_name: str, *, before_year: int | None = None, label_id: str | None = None
) -> int:
    """Count total distinct genres associated with ONE label (by ``label_id``, else the one label called ``label_name``)."""
    label_id = await _label_id(driver, label_name, label_id)
    if label_id is None:
        return 0
    return await _count(driver, _LABEL_GENRES_COUNT, label_id, before_year=before_year)


async def count_style_releases(driver: AsyncResilientNeo4jDriver, style_name: str, *, before_year: int | None = None) -> int:
    """Count total releases in a style."""
    return await _count(driver, _STYLE_RELEASES_COUNT, style_name, before_year=before_year)


async def count_style_artists(driver: AsyncResilientNeo4jDriver, style_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct artists in a style."""
    return await _count(driver, _STYLE_ARTISTS_COUNT, style_name, before_year=before_year)


async def count_style_labels(driver: AsyncResilientNeo4jDriver, style_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct labels associated with a style."""
    return await _count(driver, _STYLE_LABELS_COUNT, style_name, before_year=before_year)


async def count_style_genres(driver: AsyncResilientNeo4jDriver, style_name: str, *, before_year: int | None = None) -> int:
    """Count total distinct genres associated with a style."""
    return await _count(driver, _STYLE_GENRES_COUNT, style_name, before_year=before_year)


# --- Node Details ---


_ARTIST_DETAILS_CYPHER = with_removed("""
MATCH (a:Artist {id: $id})
OPTIONAL MATCH (r:Release)-[:BY]->(a) WHERE LIVE(r)
OPTIONAL MATCH (r)-[:IS]->(g:Genre)
OPTIONAL MATCH (r)-[:IS]->(s:Style)
WITH a, count(DISTINCT r) AS release_count,
     collect(DISTINCT g.name) AS genres,
     collect(DISTINCT s.name) AS styles
OPTIONAL MATCH (a)-[:MEMBER_OF]->(grp:Artist) WHERE LIVE(grp)
RETURN a.id AS id, a.name AS name, genres, styles, release_count,
       collect(DISTINCT grp.name) AS groups, MARKS(a)
""")


async def get_artist_details(driver: AsyncResilientNeo4jDriver, node_id: str) -> dict[str, Any] | None:
    """Get full details for an artist node, by id.

    A lookup by id answers for an artist Discogs removed too, marked with ``removed_from_discogs`` and
    ``removed_in_dump``. Its counts, genres, styles and groups come from live records only.
    """
    return await run_single(driver, _ARTIST_DETAILS_CYPHER, id=node_id)


async def get_release_details(driver: AsyncResilientNeo4jDriver, node_id: str) -> dict[str, Any] | None:
    """Get full details for a release node.

    ``formats`` is the deprecated raw Discogs format name list, kept only so
    the API layer can derive a best-effort ADR 0007 ``media`` block via
    ``common.media.legacy_format_names_to_media`` when ``releases.media`` in
    PostgreSQL is unavailable or NULL.

    A lookup by id answers for a release Discogs removed too, marked with ``removed_from_discogs`` and
    ``removed_in_dump``; the artists and labels it lists are live ones.
    """
    cypher = with_removed("""
    MATCH (r:Release {id: $id})
    OPTIONAL MATCH (r)-[:BY]->(a:Artist) WHERE LIVE(a)
    WITH r, collect(DISTINCT a.name) AS artists
    OPTIONAL MATCH (r)-[:ON]->(l:Label) WHERE LIVE(l)
    WITH r, artists, collect(DISTINCT l.name) AS labels
    OPTIONAL MATCH (r)-[:IS]->(g:Genre)
    WITH r, artists, labels, collect(DISTINCT g.name) AS genres
    OPTIONAL MATCH (r)-[:IS]->(s:Style)
    WITH r, artists, labels, genres, collect(DISTINCT s.name) AS styles
    RETURN r.id AS id, r.title AS name,
           CASE WHEN r.year > 0 THEN r.year ELSE null END AS year,
           artists, labels, genres, styles, r.formats AS formats, MARKS(r)
    """)
    return await run_single(driver, cypher, id=node_id)


# One label by id: the stored release count and the placeholder verdict. The verdict is the statement
# /api/insights/label-longevity uses (same names, same parameters), so the two cannot disagree.
_LABEL_STORED_CYPHER = with_removed("""
MATCH (l:Label {id: $id})
CALL {
  OPTIONAL MATCH (m:ExtractionCompletion)
  WITH m ORDER BY m.version DESC LIMIT 1
  RETURN m.maintained_at IS NOT NULL AS maintained, m.stats_version AS stats_version,
         m.label_longevity_rank_of AS longevity_rank_of
}
RETURN l.id AS id, l.name AS name, l.release_count AS release_count,
       l.longevity_rank AS longevity_rank, longevity_rank_of,
       l.first_year AS first_year, l.last_year AS last_year, l.years_active AS years_active,
       l.total_releases AS total_releases, l.peak_decade AS peak_decade,
       maintained, stats_version,
       l.name IS NOT NULL AND (l.id IN $placeholder_ids
         OR (l.name =~ $placeholder_name AND NOT l.id IN $real_lookalike_ids)) AS is_placeholder,
       MARKS(l)
""")

# The label's releases grouped by year, matched by label id so two labels with one name never mix.
# This is the fallback for a graph the enricher has not swept (stats_version < 3): one traversal of the
# label's releases; groups are at most a few hundred rows.
_LABEL_YEARS_CYPHER = with_removed("""
MATCH (l:Label {id: $id})
CALL (l) {
  MATCH (r:Release)-[:ON]->(l)
  WHERE LIVE(r)
  RETURN r.year AS year, count(DISTINCT r) AS releases
}
RETURN year, releases
""")


# discogs-graph-enricher v0.8.0 stores the longevity fields on every Label (stats_version 3): total_releases (year > 0) is
# always present, the other four only when the label has a dated release.
_LABEL_LONGEVITY_MIN_STATS_VERSION = 3
# The enricher's global rank (v0.9.0, stats_version 4): l.longevity_rank on ranked labels, M on the newest dump node.
_LABEL_RANK_MIN_STATS_VERSION = 4
_LABEL_LONGEVITY_KEYS = ("first_year", "last_year", "years_active", "total_releases", "peak_decade")


def _stored_label_longevity(stored: dict[str, Any]) -> dict[str, Any] | None:
    """The enricher's stored longevity of a label, or ``None`` to use the live traversal.

    Trusted only when the newest ``ExtractionCompletion`` is maintained with ``stats_version`` >= 3 and the label has
    ``total_releases``; anything else (an older enricher, a label not yet swept) reads live.
    """
    if not stored.get("maintained") or (stored.get("stats_version") or 0) < _LABEL_LONGEVITY_MIN_STATS_VERSION:
        return None
    if stored.get("total_releases") is None:
        return None
    return {key: stored.get(key) for key in _LABEL_LONGEVITY_KEYS}


def _stored_label_rank(stored: dict[str, Any]) -> dict[str, int | None]:
    """``longevity_rank`` and ``longevity_rank_of`` from the graph, both ``None`` unless trusted.

    Trusted only when the newest ``ExtractionCompletion`` is maintained with ``stats_version`` >= 4. There is no live
    fallback (ranking the whole catalog per request is the cost the stored rank removes). An unranked label keeps
    ``longevity_rank`` ``None`` while ``longevity_rank_of`` is still set.
    """
    if not stored.get("maintained") or (stored.get("stats_version") or 0) < _LABEL_RANK_MIN_STATS_VERSION:
        return {"longevity_rank": None, "longevity_rank_of": None}
    rank, of = stored.get("longevity_rank"), stored.get("longevity_rank_of")
    return {"longevity_rank": None if rank is None else int(rank), "longevity_rank_of": None if of is None else int(of)}


def _label_longevity(year_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Longevity of a label from its releases per year, defined as in /api/insights/label-longevity.

    Only releases with ``year > 0`` count; ``peak_decade`` is the decade with the most of them, the
    earliest decade on a tie. A label with no dated release has no years, so its span is ``None``.
    """
    dated = {int(row["year"]): int(row["releases"]) for row in year_rows if row["year"] is not None and row["year"] > 0}
    if not dated:
        return {"first_year": None, "last_year": None, "years_active": None, "total_releases": 0, "peak_decade": None}
    by_decade: dict[int, int] = {}
    for year, releases in dated.items():
        by_decade[year // 10 * 10] = by_decade.get(year // 10 * 10, 0) + releases
    first, last = min(dated), max(dated)
    return {
        "first_year": first,
        "last_year": last,
        "years_active": last - first + 1,
        "total_releases": sum(dated.values()),
        "peak_decade": min(by_decade, key=lambda decade: (-by_decade[decade], decade)),
    }


async def get_label_details(driver: AsyncResilientNeo4jDriver, node_id: str) -> dict[str, Any] | None:
    """Get full details for a label node, by label id.

    Adds ``is_placeholder`` and the longevity fields (``first_year``, ``last_year``, ``years_active``,
    ``total_releases``, ``peak_decade``), which equal what /api/insights/label-longevity reports for the label.
    The longevity fields are read from the Label node when the newest ``ExtractionCompletion`` has
    ``stats_version`` >= 3 and the label has ``total_releases``, else computed live. ``release_count`` stays the
    enricher's stored count (every release, dated or not) and is only counted from the traversal when not stored.
    A label Discogs removed is answered, marked with ``removed_from_discogs`` and ``removed_in_dump``; the live
    traversal counts live releases only, and the stored values may still count removed ones until the enricher
    leaves them out (docs/removed-records.md).
    """
    stored = await run_single(
        driver,
        _LABEL_STORED_CYPHER,
        id=node_id,
        placeholder_ids=list(PLACEHOLDER_LABEL_IDS),
        placeholder_name=PLACEHOLDER_LABEL_NAME,
        real_lookalike_ids=list(REAL_LABELS_NAMED_LIKE_PLACEHOLDERS),
    )
    if stored is None:
        return None
    base = {key: stored[key] for key in ("id", "name", "release_count", "is_placeholder")}
    base.update(mark_fields(stored))
    base.update(_stored_label_rank(stored))
    longevity = _stored_label_longevity(stored)
    if longevity is not None and base["release_count"] is not None:
        return {**base, **longevity}  # stored: no traversal
    year_rows = await run_query(driver, _LABEL_YEARS_CYPHER, id=node_id)
    if base["release_count"] is None:
        base["release_count"] = sum(int(row["releases"]) for row in year_rows)
    return {**base, **(longevity if longevity is not None else _label_longevity(year_rows))}


async def get_genre_details(driver: AsyncResilientNeo4jDriver, node_id: str) -> dict[str, Any] | None:
    """Get full details for a genre node."""
    stored = await run_single(
        driver,
        "MATCH (g:Genre {name: $id}) RETURN g.name AS id, g.name AS name, g.artist_count AS artist_count",
        id=node_id,
    )
    if stored is None or stored["artist_count"] is not None:
        return stored  # absent, or the enricher's count: no traversal
    cypher = with_removed("""
    MATCH (g:Genre {name: $id})
    OPTIONAL MATCH (r:Release)-[:IS]->(g), (r)-[:BY]->(a:Artist) WHERE LIVE(r) AND LIVE(a)
    WITH g, count(DISTINCT a) AS artist_count
    RETURN g.name AS id, g.name AS name, artist_count
    """)
    return await run_single(driver, cypher, id=node_id)


async def get_style_details(driver: AsyncResilientNeo4jDriver, node_id: str) -> dict[str, Any] | None:
    """Get full details for a style node."""
    stored = await run_single(
        driver,
        "MATCH (s:Style {name: $id}) RETURN s.name AS id, s.name AS name, s.artist_count AS artist_count",
        id=node_id,
    )
    if stored is None or stored["artist_count"] is not None:
        return stored  # absent, or the enricher's count: no traversal
    cypher = with_removed("""
    MATCH (s:Style {name: $id})
    OPTIONAL MATCH (r:Release)-[:IS]->(s), (r)-[:BY]->(a:Artist) WHERE LIVE(r) AND LIVE(a)
    WITH s, count(DISTINCT a) AS artist_count
    RETURN s.name AS id, s.name AS name, artist_count
    """)
    return await run_single(driver, cypher, id=node_id)


# --- Trends (time-series) ---


async def trends_artist(driver: AsyncResilientNeo4jDriver, name: str) -> list[dict[str, Any]]:
    """Get release count by year for an artist."""
    cypher = with_removed("""
    MATCH (r:Release)-[:BY]->(a:Artist {name: $name})
    WHERE r.year > 0 AND LIVE(r) AND LIVE(a)
    WITH r.year AS year, count(DISTINCT r) AS count
    RETURN year, count
    ORDER BY year
    """)
    return await run_query(driver, cypher, name=name)


_live_trends_gate: asyncio.Semaphore | None = None
_live_trends_gate_size = 0


async def _run_live_trends(driver: AsyncResilientNeo4jDriver, cypher: str, **params: Any) -> list[dict[str, Any]]:
    """Run a live (non-stored) trends traversal under a short server timeout and a concurrency gate.

    These traversals cost up to 20M db hits (Rock, docs/cypher-performance-audit-2026-11-04.md), so a cold or
    stale stored series must not let repeated requests stack them: past ``TRENDS_LIVE_CONCURRENCY`` in
    flight the caller gets :class:`TrendsBusyError` (503 + Retry-After) instead of queueing, and each
    traversal is cut off after ``TRENDS_LIVE_TIMEOUT_SECONDS`` (504 through the timeout handler).
    """
    global _live_trends_gate, _live_trends_gate_size
    size = request_budgets.trends_live_concurrency()
    if _live_trends_gate is None or _live_trends_gate_size != size:
        _live_trends_gate, _live_trends_gate_size = asyncio.Semaphore(size), size
    gate = _live_trends_gate
    if gate.locked():
        raise TrendsBusyError
    async with gate:
        return await run_query(driver, cypher, timeout=request_budgets.trends_live_timeout_seconds(), **params)


async def _trends_genre_live(driver: AsyncResilientNeo4jDriver, name: str) -> list[dict[str, Any]]:
    """Get release count by year for a genre by traversing its releases.

    Uses CALL {} barrier with post-expansion year filter to force
    genre-first traversal.  The year filter is placed OUTSIDE the MATCH
    (as ``WITH year WHERE year > 0``) to prevent the planner from latching
    onto the release_year_index.  This reduces DB hits from 150M to ~16M
    for Electronic.
    """
    cypher = with_removed("""
    MATCH (g:Genre {name: $name})
    CALL {
        WITH g
        MATCH (g)<-[:IS]-(r:Release)
        WHERE LIVE(r)
        RETURN r.year AS year
    }
    WITH year WHERE year IS NOT NULL AND year > 0
    WITH year, count(*) AS count
    RETURN year, count
    ORDER BY year
    """)
    return await _run_live_trends(driver, cypher, name=name)


# One label's releases grouped by year, matched by label id so labels sharing a name never merge.
_TRENDS_LABEL_CYPHER = with_removed("""
MATCH (l:Label {id: $id})
CALL (l) {
  MATCH (r:Release)-[:ON]->(l)
  WHERE r.year > 0 AND LIVE(r)
  RETURN r.year AS year, count(DISTINCT r) AS count
}
RETURN year, count
ORDER BY year
""")


async def trends_label(driver: AsyncResilientNeo4jDriver, name: str, label_id: str | None = None) -> list[dict[str, Any]]:
    """Get release count by year for ONE label.

    The label is identified by ``label_id`` when given. Otherwise ``name`` is resolved to a label id; a name
    that matches exactly one label uses it, no match returns ``[]``, and several matches raise
    :class:`AmbiguousLabelNameError` (Discogs has many labels sharing a name) rather than merging their series.
    """
    label_id = await _label_id(driver, name, label_id)
    if label_id is None:
        return []
    return await _run_live_trends(driver, _TRENDS_LABEL_CYPHER, id=label_id)


async def _trends_style_live(driver: AsyncResilientNeo4jDriver, name: str) -> list[dict[str, Any]]:
    """Get release count by year for a style by traversing its releases.

    Uses CALL {} barrier with post-expansion year filter to force
    style-first traversal (see trends_genre for rationale).
    """
    cypher = with_removed("""
    MATCH (s:Style {name: $name})
    CALL {
        WITH s
        MATCH (s)<-[:IS]-(r:Release)
        WHERE LIVE(r)
        RETURN r.year AS year
    }
    WITH year WHERE year IS NOT NULL AND year > 0
    WITH year, count(*) AS count
    RETURN year, count
    ORDER BY year
    """)
    return await _run_live_trends(driver, cypher, name=name)


_STORED_SERIES = """
MATCH (n:%(label)s {name: $name})
CALL {
    OPTIONAL MATCH (m:ExtractionCompletion)
    WITH m ORDER BY m.version DESC LIMIT 1
    RETURN m.maintained_at IS NOT NULL AS maintained, m.stats_version AS stats_version
}
RETURN n.release_years AS years, n.release_year_counts AS counts, maintained, stats_version
"""
_MIN_STATS_VERSION = 2


async def _stored_series(driver: AsyncResilientNeo4jDriver, label: str, name: str) -> list[dict[str, Any]] | None:
    """The enricher's stored release-by-year series for a Genre or Style, or ``None`` to use the live traversal.

    The series (``release_years`` with parallel ``release_year_counts``) is only trusted when the newest
    ``ExtractionCompletion`` has ``maintained_at`` and ``stats_version`` >= 2: before that the stored values can predate the
    import. Absent series, absent node or a malformed pair all return ``None``.
    """
    record = await run_single(driver, _STORED_SERIES % {"label": label}, name=name)
    if not record or not record.get("maintained") or (record.get("stats_version") or 0) < _MIN_STATS_VERSION:
        return None
    years, counts = record.get("years"), record.get("counts")
    if years is None or counts is None or len(years) != len(counts):
        return None
    series = {int(y): int(c) for y, c in zip(years, counts, strict=True) if y is not None and int(y) > 0}
    return [{"year": y, "count": series[y]} for y in sorted(series)]


async def trends_genre(driver: AsyncResilientNeo4jDriver, name: str) -> list[dict[str, Any]]:
    """Release count by year for a genre: the stored series, else the live traversal."""
    stored = await _stored_series(driver, "Genre", name)
    return stored if stored is not None else await _trends_genre_live(driver, name)


async def trends_style(driver: AsyncResilientNeo4jDriver, name: str) -> list[dict[str, Any]]:
    """Release count by year for a style: the stored series, else the live traversal."""
    stored = await _stored_series(driver, "Style", name)
    return stored if stored is not None else await _trends_style_live(driver, name)


# --- Year range and genre emergence ---


async def get_year_range(driver: AsyncResilientNeo4jDriver) -> dict[str, int] | None:
    """Get min/max release year across all Release nodes.

    Uses two indexed seeks (ORDER BY + LIMIT 1) instead of scanning all
    releases, leveraging the release_year_index for O(1) lookups.
    """
    cypher = with_removed("""
    CALL {
        MATCH (r:Release) WHERE r.year > 0 AND LIVE(r)
        RETURN r.year AS year
        ORDER BY r.year ASC
        LIMIT 1
    }
    WITH year AS min_year
    CALL {
        MATCH (r:Release) WHERE r.year > 0 AND LIVE(r)
        RETURN r.year AS year
        ORDER BY r.year DESC
        LIMIT 1
    }
    RETURN min_year, year AS max_year
    """)
    return await run_single(driver, cypher)


async def get_genre_emergence(driver: AsyncResilientNeo4jDriver, before_year: int) -> dict[str, list[dict[str, Any]]]:
    """Get genres and styles with their first appearance year, up to before_year.

    Reads pre-computed ``first_year`` properties from Genre/Style nodes
    (populated by graphinator during data ingestion).  This avoids the
    183M+ DB-access live traversal of all IS relationships.

    Genre and style queries run in parallel via ``asyncio.gather``.
    """
    genre_cypher = """
    MATCH (g:Genre)
    WHERE g.first_year IS NOT NULL AND g.first_year <= $before_year
    RETURN g.name AS name, g.first_year AS first_year
    ORDER BY first_year
    """
    style_cypher = """
    MATCH (s:Style)
    WHERE s.first_year IS NOT NULL AND s.first_year <= $before_year
    RETURN s.name AS name, s.first_year AS first_year
    ORDER BY first_year
    """
    genres, styles = await asyncio.gather(
        run_query(driver, genre_cypher, before_year=before_year),
        run_query(driver, style_cypher, before_year=before_year),
    )
    return {"genres": genres, "styles": styles}


# --- Dispatch helpers ---

EXPLORE_DISPATCH: dict[str, Any] = {
    "artist": explore_artist,
    "genre": explore_genre,
    "label": explore_label,
    "style": explore_style,
}

_VALID_PATH_TYPES = frozenset(EXPLORE_DISPATCH.keys())


def node_label_to_type(labels: list[str]) -> str:
    """Convert a Neo4j label list to a lowercase entity type string.

    Single source of truth for normalizing raw Neo4j labels (e.g. "Artist",
    "Release") into the lowercase entity-type vocabulary the rest of the API
    uses. Both api/routers/explore.py's /api/path endpoint and the NLQ
    find_path tool (api/nlq/tools.py) build entities from the same
    find_shortest_path node shape and must not diverge.
    """
    for label in labels:
        lower = label.lower()
        if lower in _VALID_PATH_TYPES:
            return lower
    return labels[0].lower() if labels else "unknown"


AUTOCOMPLETE_DISPATCH: dict[str, Any] = {
    "artist": autocomplete_artist,
    "genre": autocomplete_genre,
    "label": autocomplete_label,
    "style": autocomplete_style,
}

EXPAND_DISPATCH: dict[str, dict[str, Any]] = {
    "artist": {
        "releases": expand_artist_releases,
        "labels": expand_artist_labels,
        "aliases": expand_artist_aliases,
    },
    "genre": {
        "releases": expand_genre_releases,
        "artists": expand_genre_artists,
        "labels": expand_genre_labels,
        "styles": expand_genre_styles,
    },
    "label": {
        "releases": expand_label_releases,
        "artists": expand_label_artists,
        "genres": expand_label_genres,
    },
    "style": {
        "releases": expand_style_releases,
        "artists": expand_style_artists,
        "labels": expand_style_labels,
        "genres": expand_style_genres,
    },
}

COUNT_DISPATCH: dict[str, dict[str, Any]] = {
    "artist": {
        "releases": count_artist_releases,
        "labels": count_artist_labels,
        "aliases": count_artist_aliases,
    },
    "genre": {
        "releases": count_genre_releases,
        "artists": count_genre_artists,
        "labels": count_genre_labels,
        "styles": count_genre_styles,
    },
    "label": {
        "releases": count_label_releases,
        "artists": count_label_artists,
        "genres": count_label_genres,
    },
    "style": {
        "releases": count_style_releases,
        "artists": count_style_artists,
        "labels": count_style_labels,
        "genres": count_style_genres,
    },
}

DETAILS_DISPATCH: dict[str, Any] = {
    "artist": get_artist_details,
    "release": get_release_details,
    "label": get_label_details,
    "genre": get_genre_details,
    "style": get_style_details,
}

TRENDS_DISPATCH: dict[str, Any] = {
    "artist": trends_artist,
    "genre": trends_genre,
    "label": trends_label,
    "style": trends_style,
}


# Which marked labels have a range index on ``removed_from_discogs``. Asked of the schema, never by trying the count: without the
# index the count is a scan of every node of the label (19M releases on lux), which is what this check exists to avoid.
_REMOVED_INDEXES_CYPHER = """
SHOW RANGE INDEXES YIELD labelsOrTypes, properties, state, entityType
WHERE entityType = 'NODE' AND state = 'ONLINE' AND properties = ['removed_from_discogs']
RETURN labelsOrTypes[0] AS label
"""
_REMOVED_COUNT_CYPHER = "MATCH (n:%(label)s) WHERE n.removed_from_discogs = true RETURN count(n) AS total"
_removed_index_warned = False


async def count_removed(driver: AsyncResilientNeo4jDriver, labels: tuple[str, ...] = MARKED_LABELS) -> dict[str, int | None]:
    """How many nodes of each label Discogs removed, ``None`` for a label with no index on the mark.

    The count store answers ``count(n)`` for a label in constant time but cannot filter, so a live total is the store's
    total minus this. Each count is an index seek over the removed nodes alone, and is run only for a label whose
    ``removed_from_discogs`` range index is online (database-schema owns the index). A label without one gets ``None``
    and the caller keeps the store's total, which then still counts removed records; that is logged once per process.
    """
    global _removed_index_warned
    try:
        indexed = {row["label"] for row in await run_query(driver, _REMOVED_INDEXES_CYPHER)}
    except Exception:  # an older server or a restricted role: same as no index
        indexed = set()
    missing = [label for label in labels if label not in indexed]
    if missing and not _removed_index_warned:
        _removed_index_warned = True
        logger.warning("⚠️ No removed_from_discogs index: node totals still count records Discogs removed", labels=missing)
    counts: dict[str, int | None] = dict.fromkeys(labels)
    for label in labels:
        if label in indexed:
            counts[label] = await run_count(driver, _REMOVED_COUNT_CYPHER % {"label": label})
    return counts


_GRAPH_STATS_LABELS = {"artists": "Artist", "labels": "Label", "releases": "Release", "masters": "Master"}


async def get_graph_stats(driver: AsyncResilientNeo4jDriver) -> dict[str, int]:
    """Return aggregate node counts for each entity type in the graph.

    Artists, labels, releases and masters count live records: the count store's total minus the records Discogs
    removed, when the ``removed_from_discogs`` index lets those be counted cheaply (see :func:`count_removed`).
    """
    cypher = """
    CALL {
        MATCH (a:Artist) WITH count(a) AS cnt RETURN 'artists' AS label, cnt
        UNION ALL
        MATCH (l:Label) WITH count(l) AS cnt RETURN 'labels' AS label, cnt
        UNION ALL
        MATCH (r:Release) WITH count(r) AS cnt RETURN 'releases' AS label, cnt
        UNION ALL
        MATCH (m:Master) WITH count(m) AS cnt RETURN 'masters' AS label, cnt
        UNION ALL
        MATCH (g:Genre) WITH count(g) AS cnt RETURN 'genres' AS label, cnt
        UNION ALL
        MATCH (s:Style) WITH count(s) AS cnt RETURN 'styles' AS label, cnt
    }
    RETURN label, cnt
    """
    records, removed = await asyncio.gather(run_query(driver, cypher), count_removed(driver))
    totals = {r["label"]: int(r["cnt"]) for r in records}
    for key, label in _GRAPH_STATS_LABELS.items():
        if key in totals and removed.get(label):
            totals[key] = max(0, totals[key] - int(removed[label] or 0))
    return totals
