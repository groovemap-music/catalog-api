"""NLQ tool schemas and runner for Claude tool-use API.

Defines tool schemas for public and authenticated tools, and the NLQToolRunner
class that dispatches tool calls to existing query functions. Also defines the
UI action tool schemas — these are "write" tools that the model invokes to
signal UI mutations; the runner records each invocation into a per-request
list so the engine can ship them in ``NLQResult.actions``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from common.media import family_ids as _media_family_ids

from api.nlq.actions import Action, parse_action


logger = structlog.get_logger(__name__)


# ── Result-size bounds ────────────────────────────────────────────────────

# Every model-supplied ``limit``/``offset`` is clamped to these bounds before it reaches a query.
# The model writes tool input from the caller's question, so these values are caller-steerable, and
# the NLQ engine calls the query layer in-process, bypassing the ``Query(ge=, le=)`` validation of the
# matching HTTP route. Each ``limit`` ceiling mirrors that route: /api/search (100),
# /api/autocomplete (50), /api/collaborators (100), /api/recommend/similar/artist (50),
# /api/collection/gaps (200) and /api/taste/blindspots (20). ``search`` reads
# ``(limit + offset) * 2`` rows per table, so its offset is bounded too.
_LIMIT_BOUNDS: dict[str, tuple[int, int]] = {
    # tool name: (default, maximum); the minimum is always 1
    "search": (10, 100),
    "autocomplete": (10, 50),
    "get_collaborators": (20, 100),
    "get_similar_artists": (20, 50),
    "get_collection_gaps": (50, 200),
    "get_taste_blindspots": (5, 20),
}
MAX_SEARCH_OFFSET = 1000


def bounded_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    """``value`` as an int clamped to ``[minimum, maximum]``; ``default`` when it is missing or not a number.

    A bool is not a number here (``True`` would otherwise read as 1), and a numeric string such as
    ``"20"`` is accepted because the model sometimes quotes integers.
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        number = int(value)
    except TypeError, ValueError, OverflowError:
        return default
    return max(minimum, min(number, maximum))


def tool_limit(tool_name: str, params: dict[str, Any]) -> int:
    """The clamped ``limit`` for ``tool_name`` from the model's tool input."""
    default, maximum = _LIMIT_BOUNDS[tool_name]
    return bounded_int(params.get("limit"), default, minimum=1, maximum=maximum)


def _limit_schema(tool_name: str, noun: str) -> dict[str, Any]:
    """The ``limit`` property of a tool schema, carrying the same bounds the runner enforces."""
    default, maximum = _LIMIT_BOUNDS[tool_name]
    return {"type": "integer", "minimum": 1, "maximum": maximum, "description": f"Max {noun} to return (default: {default}, at most {maximum})"}


# ── Tool Schemas ──────────────────────────────────────────────────────────


def get_public_tool_schemas() -> list[dict[str, Any]]:
    """Return 10 tool schemas available to all users (no auth required)."""
    return [
        {
            "name": "search",
            "description": "Full-text search across artists, labels, masters, and releases. Returns ranked results with highlights and facets.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "Search query text"},
                    "types": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["artist", "label", "master", "release"]},
                        "description": "Entity types to search (default: all)",
                    },
                    "genres": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter results by genre names",
                    },
                    "year_min": {"type": "integer", "description": "Minimum year filter"},
                    "year_max": {"type": "integer", "description": "Maximum year filter"},
                    "limit": _limit_schema("search", "results"),
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": MAX_SEARCH_OFFSET,
                        "description": f"Pagination offset (default: 0, at most {MAX_SEARCH_OFFSET})",
                    },
                },
                "required": ["q"],
            },
        },
        {
            "name": "autocomplete",
            "description": "Fast prefix-based autocomplete for entity names. Returns matching names with IDs.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["artist", "genre", "label", "style"],
                        "description": "Entity type to autocomplete",
                    },
                    "query": {"type": "string", "description": "Prefix text to match"},
                    "limit": _limit_schema("autocomplete", "suggestions"),
                },
                "required": ["type", "query"],
            },
        },
        {
            "name": "explore_entity",
            "description": "Get detailed information about an entity and its graph connections.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["artist", "genre", "label", "style"],
                        "description": "Entity type to explore",
                    },
                    "name": {"type": "string", "description": "Entity name to look up"},
                },
                "required": ["type", "name"],
            },
        },
        {
            "name": "find_path",
            "description": "Find the shortest path between two entities in the knowledge graph.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "from_id": {"type": "string", "description": "Starting entity ID or name"},
                    "to_id": {"type": "string", "description": "Target entity ID or name"},
                    "from_label_id": {
                        "type": "string",
                        "description": "Label id of the starting entity when from_type is label. Use it to pick one label when several share a name (the candidates in an ambiguous-name error)",
                    },
                    "to_label_id": {
                        "type": "string",
                        "description": "Label id of the target entity when to_type is label. Use it to pick one label when several share a name (the candidates in an ambiguous-name error)",
                    },
                    "from_type": {
                        "type": "string",
                        "enum": ["artist", "genre", "label", "style"],
                        "description": "Type of the starting entity",
                    },
                    "to_type": {
                        "type": "string",
                        "enum": ["artist", "genre", "label", "style"],
                        "description": "Type of the target entity",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum path length (default: 6, min: 1, max: 10)",
                        "minimum": 1,
                        "maximum": 10,
                    },
                },
                "required": ["from_id", "to_id"],
            },
        },
        {
            "name": "get_collaborators",
            "description": "Find artists who have collaborated with a given artist through shared releases.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "artist_id": {"type": "string", "description": "The artist ID to find collaborators for"},
                    "limit": _limit_schema("get_collaborators", "collaborators"),
                },
                "required": ["artist_id"],
            },
        },
        {
            "name": "get_similar_artists",
            "description": "Find artists with similar genre, style, label, and collaborator profiles using cosine similarity.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "artist_id": {"type": "string", "description": "The artist ID to find similar artists for"},
                    "limit": _limit_schema("get_similar_artists", "similar artists"),
                },
                "required": ["artist_id"],
            },
        },
        {
            "name": "get_label_dna",
            "description": "Get a record label's DNA fingerprint: genre/style profiles, era distribution, and artist diversity.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "label_id": {"type": "string", "description": "The label ID to profile"},
                },
                "required": ["label_id"],
            },
        },
        {
            "name": "get_trends",
            "description": "Get release count trends over time for an entity (yearly release counts).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["artist", "genre", "label", "style"],
                        "description": "Entity type",
                    },
                    "name": {"type": "string", "description": "Entity name"},
                },
                "required": ["type", "name"],
            },
        },
        {
            "name": "get_genre_tree",
            "description": "Get the full genre/style hierarchy derived from release co-occurrence data.",
            "input_schema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "get_graph_stats",
            "description": "Get aggregate node counts for each entity type in the knowledge graph.",
            "input_schema": {
                "type": "object",
                "properties": {},
            },
        },
    ]


_ENTITY_TYPES = ["artist", "label", "genre", "style", "release"]
_PANE_NAMES = ["explore", "trends", "insights", "genres", "credits"]
_FILTER_DIMENSIONS = ["year", "genre", "label", "media"]


def get_action_tool_schemas() -> list[dict[str, Any]]:
    """Return 10 UI action tool schemas.

    These tools record the model's intent to mutate the UI. Their handlers
    do not touch any database — the actual UI effect is applied client-side
    by the Explore front-end's ``NlqActionApplier``. All action tools are
    prefixed with ``ui_`` to keep them visually distinct from data tools and
    to avoid collisions with data tool names of the same stem.
    """
    return [
        {
            "name": "ui_seed_graph",
            "description": (
                "Seed the Explore graph pane with one or more entities. Use when the user asks to "
                "visualize, see, show, or explore specific entities on the graph. Set replace=true "
                "to clear the graph first; false to add to the existing graph."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "entities": {
                        "type": "array",
                        "description": "Entities to add to the graph.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Exact entity name as returned by a data tool."},
                                "entity_type": {"type": "string", "enum": _ENTITY_TYPES},
                            },
                            "required": ["name", "entity_type"],
                        },
                    },
                    "replace": {
                        "type": "boolean",
                        "description": "If true, clear the current graph before seeding. Defaults to false.",
                    },
                },
                "required": ["entities"],
            },
        },
        {
            "name": "ui_highlight_path",
            "description": "Highlight a sequence of node names already on the graph to emphasize a connection.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "nodes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered list of node names to highlight.",
                    },
                },
                "required": ["nodes"],
            },
        },
        {
            "name": "ui_focus_node",
            "description": "Focus the Explore pane on a specific entity (loads its detail view).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact entity name."},
                    "entity_type": {"type": "string", "enum": _ENTITY_TYPES},
                },
                "required": ["name", "entity_type"],
            },
        },
        {
            "name": "ui_filter_graph",
            "description": "Filter the current graph view by a dimension (year, genre, label, or media).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "by": {
                        "type": "string",
                        "enum": _FILTER_DIMENSIONS,
                        "description": "The dimension to filter by.",
                    },
                    "value": {
                        "type": "string",
                        "description": (
                            "Filter value (e.g., '1995', 'Techno', 'Warp Records', or a media "
                            "family/medium id such as 'vinyl' or 'tape_cassette' when by='media')."
                        ),
                    },
                },
                "required": ["by", "value"],
            },
        },
        {
            "name": "ui_find_path",
            "description": (
                "Trigger the graph find-path visualization between two named entities in the UI. "
                "Distinct from the data tool ``find_path`` which computes the path. Call the data "
                "tool first to verify a path exists."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "description": "Starting entity name."},
                    "to": {"type": "string", "description": "Target entity name."},
                    "from_type": {"type": "string", "enum": _ENTITY_TYPES},
                    "to_type": {"type": "string", "enum": _ENTITY_TYPES},
                },
                "required": ["from", "to", "from_type", "to_type"],
            },
        },
        {
            "name": "ui_show_credits",
            "description": "Open the credits pane for an entity.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact entity name."},
                    "entity_type": {"type": "string", "enum": _ENTITY_TYPES},
                },
                "required": ["name", "entity_type"],
            },
        },
        {
            "name": "ui_switch_pane",
            "description": (
                "Switch the active UI pane. Use when the user's question is best answered on a "
                "different pane (e.g., trends for a release-count question)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pane": {"type": "string", "enum": _PANE_NAMES},
                },
                "required": ["pane"],
            },
        },
        {
            "name": "ui_open_insight_tile",
            "description": "Open a specific insights tile by its identifier.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "tile_id": {"type": "string", "description": "The tile identifier to open."},
                },
                "required": ["tile_id"],
            },
        },
        {
            "name": "ui_set_trend_range",
            "description": "Set the trends pane year range.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "description": "Start year (e.g., '1990')."},
                    "to": {"type": "string", "description": "End year (e.g., '2020')."},
                },
                "required": ["from", "to"],
            },
        },
        {
            "name": "ui_suggest_followups",
            "description": "Propose follow-up queries for the user to click next. Use sparingly (1-3 suggestions).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Follow-up query strings.",
                    },
                },
                "required": ["queries"],
            },
        },
    ]


def get_authenticated_tool_schemas() -> list[dict[str, Any]]:
    """Return 4 tool schemas that require user authentication."""
    return [
        {
            "name": "get_collection_gaps",
            "description": (
                "Find releases on a label or by an artist that the user does not own. "
                "Optionally narrow the search to specific media, e.g. 'cassette-only gaps' "
                "or 'what am I missing on CD'."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "entity_type": {
                        "type": "string",
                        "enum": ["label", "artist"],
                        "description": "Whether to find gaps for a label or artist",
                    },
                    "entity_id": {"type": "string", "description": "The label or artist ID"},
                    "limit": _limit_schema("get_collection_gaps", "gaps"),
                    "media": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Canonical media family or medium ids to narrow the gap search to "
                            "(ADR 0007 taxonomy). A family id (e.g. 'vinyl', 'tape', 'optical') "
                            "matches any medium in that family; a medium id (e.g. 'vinyl_12', "
                            f"'tape_cassette', 'optical_cd') matches only that medium. Valid "
                            f"families: {', '.join(_media_family_ids())}."
                        ),
                    },
                },
                "required": ["entity_type", "entity_id"],
            },
        },
        {
            "name": "get_taste_fingerprint",
            "description": "Get the user's genre x decade heatmap showing their collection distribution.",
            "input_schema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "get_taste_blindspots",
            "description": "Find genres the user's favourite artists release in but the user hasn't collected.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "limit": _limit_schema("get_taste_blindspots", "blind spots"),
                },
            },
        },
        {
            "name": "get_collection_stats",
            "description": "Get the total number of releases in the user's collection.",
            "input_schema": {
                "type": "object",
                "properties": {},
            },
        },
    ]


# ── Tool names requiring authentication ───────────────────────────────────

_AUTH_TOOLS = {"get_collection_gaps", "get_taste_fingerprint", "get_taste_blindspots", "get_collection_stats"}

# ── Action tool names ─────────────────────────────────────────────────────
#
# Action tools are named with a ``ui_`` prefix to keep them visually distinct
# from data tools in the model's tool list and to avoid collisions with data
# tool names (e.g., the data tool ``find_path`` vs the UI action ``ui_find_path``).
# Client wire types (``NLQResult.actions[i].type``) stay unprefixed so the
# frontend applier contract is unchanged.

_ACTION_TOOLS: set[str] = {
    "ui_seed_graph",
    "ui_highlight_path",
    "ui_focus_node",
    "ui_filter_graph",
    "ui_find_path",
    "ui_show_credits",
    "ui_switch_pane",
    "ui_open_insight_tile",
    "ui_set_trend_range",
    "ui_suggest_followups",
}

_ACTION_TOOL_TO_TYPE: dict[str, str] = {
    "ui_seed_graph": "seed_graph",
    "ui_highlight_path": "highlight_path",
    "ui_focus_node": "focus_node",
    "ui_filter_graph": "filter_graph",
    "ui_find_path": "find_path",
    "ui_show_credits": "show_credits",
    "ui_switch_pane": "switch_pane",
    "ui_open_insight_tile": "open_insight_tile",
    "ui_set_trend_range": "set_trend_range",
    "ui_suggest_followups": "suggest_followups",
}


# ── NLQToolRunner ─────────────────────────────────────────────────────────


class NLQToolRunner:
    """Dispatches NLQ tool calls to existing query functions.

    Each tool handler is a thin wrapper that validates params and calls
    the appropriate query function with the correct arguments. Action tools
    are dispatched through :meth:`execute_action`, which validates the payload
    via pydantic and appends the resulting :class:`Action` to a per-request
    recorder list supplied by the caller.
    """

    def __init__(self, neo4j_driver: Any, pg_pool: Any, valkey: Any) -> None:
        self._driver = neo4j_driver
        self._pool = pg_pool
        self._valkey = valkey

    async def execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        user_id: str | None = None,
        action_recorder: list[Action] | None = None,
    ) -> dict[str, Any]:
        """Execute a tool by name with the given parameters.

        Returns the tool result as a dict, or ``{"error": "..."}`` on failure.
        Auth-required tools check that ``user_id is not None``. Action tools
        validate their payload and append to ``action_recorder`` when supplied.
        """
        if tool_name in _ACTION_TOOLS:
            return self.execute_action(tool_name, params, action_recorder)

        if tool_name in _AUTH_TOOLS and user_id is None:
            return {"error": "Authentication required for this tool"}

        handler = self._get_handler(tool_name)
        if handler is None:
            return {"error": f"Unknown tool: {tool_name}"}

        try:
            result: dict[str, Any] = await handler(params, user_id)
            return result
        except Exception:
            logger.exception("❌ Tool execution failed", tool=tool_name)
            return {"error": f"Tool '{tool_name}' failed"}

    def execute_action(
        self,
        tool_name: str,
        params: dict[str, Any],
        recorder: list[Action] | None,
    ) -> dict[str, Any]:
        """Validate a UI action tool call and append it to ``recorder``.

        Returns ``{"ok": True}`` on success so the model's tool loop continues
        cleanly. On validation failure, returns an error dict and skips the
        recorder — the model sees the error and can retry or ignore.
        """
        action_type = _ACTION_TOOL_TO_TYPE.get(tool_name)
        if action_type is None:
            return {"error": f"Unknown action tool: {tool_name}"}

        raw: dict[str, Any] = {"type": action_type, **(params or {})}
        try:
            action = parse_action(raw)
        except Exception as exc:
            logger.warning("⚠️ NLQ action tool invoked with invalid payload", tool=tool_name, error=str(exc))
            return {"error": f"Invalid {action_type} payload: {exc}"}

        if recorder is not None:
            recorder.append(action)
        return {"ok": True}

    def _get_handler(self, tool_name: str) -> Any:
        """Return the async handler for a tool name, or None."""
        handlers: dict[str, Any] = {
            "search": self._handle_search,
            "autocomplete": self._handle_autocomplete,
            "explore_entity": self._handle_explore_entity,
            "find_path": self._handle_find_path,
            "get_collaborators": self._handle_get_collaborators,
            "get_similar_artists": self._handle_get_similar_artists,
            "get_label_dna": self._handle_get_label_dna,
            "get_trends": self._handle_get_trends,
            "get_genre_tree": self._handle_get_genre_tree,
            "get_graph_stats": self._handle_get_graph_stats,
            "get_collection_gaps": self._handle_get_collection_gaps,
            "get_taste_fingerprint": self._handle_get_taste_fingerprint,
            "get_taste_blindspots": self._handle_get_taste_blindspots,
            "get_collection_stats": self._handle_get_collection_stats,
        }
        return handlers.get(tool_name)

    def extract_entities(self, tool_name: str, result: dict[str, Any], entity_type: str = "") -> list[dict[str, str]]:
        """Extract ``{id, name, type}`` entity dicts from a tool result.

        Returns an empty list for error results or unrecognized structures.
        ``entity_type`` is used by ``explore_entity`` to tag the flat result.
        """
        if "error" in result:
            return []

        entities: list[dict[str, str]] = []

        if tool_name == "search":
            for item in result.get("results", []):
                entities.append({"id": item.get("id", ""), "name": item.get("name", ""), "type": item.get("type", "")})

        elif tool_name == "autocomplete":
            # AUTOCOMPLETE_DISPATCH handlers never return a "type" key on
            # their result items, so this branch used to hardcode "unknown"
            # unconditionally — discarding the requested type even though
            # _handle_autocomplete knows it. Mirror the explore_entity
            # convention: read the propagated _entity_type from the tool
            # result.
            etype = entity_type or result.get("_entity_type", "")
            for item in result.get("results", []):
                entity: dict[str, str] = {"id": item.get("id", ""), "name": item.get("name", "")}
                entity["type"] = item.get("type") or etype
                entities.append(entity)

        elif tool_name == "explore_entity":
            # explore handlers return a flat dict with id/name (no "center" wrapper)
            etype = entity_type or result.get("_entity_type", "")
            if result.get("id") and result.get("name"):
                entities.append({"id": result.get("id", ""), "name": result.get("name", ""), "type": etype})

        elif tool_name == "find_path":
            from api.queries.neo4j_queries import node_label_to_type  # noqa: PLC0415

            # find_shortest_path only ever returns raw Neo4j "labels"
            # (never "type"). Normalize through the same lowercase
            # vocabulary /api/path uses (node_label_to_type) so this mirror
            # site cannot diverge from it again — the raw-label fallback
            # this replaced shipped mixed-case types like "Artist" that
            # broke (id, type) dedup against every other producer, which
            # always emits lowercase.
            for node in result.get("nodes", []):
                entities.append(
                    {
                        "id": node.get("id", ""),
                        "name": node.get("name", ""),
                        "type": node.get("type") or node_label_to_type(node.get("labels", [])),
                    }
                )

        return entities

    # ── Tool handlers ─────────────────────────────────────────────────────

    async def _handle_search(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import search_queries  # noqa: PLC0415

        return await agent_tools.search(
            pool=self._pool,
            valkey=self._valkey,
            q=params.get("q", ""),
            types=params.get("types", ["artist", "label", "master", "release"]),
            genres=params.get("genres", []),
            year_min=params.get("year_min"),
            year_max=params.get("year_max"),
            limit=tool_limit("search", params),
            offset=bounded_int(params.get("offset"), 0, minimum=0, maximum=MAX_SEARCH_OFFSET),
            search_fn=search_queries.execute_search,
        )

    async def _handle_autocomplete(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        from api.queries import neo4j_queries  # noqa: PLC0415

        entity_type = params.get("type", "artist")
        query = params.get("query", "")
        limit = tool_limit("autocomplete", params)
        handler = neo4j_queries.AUTOCOMPLETE_DISPATCH.get(entity_type)
        if handler is None:
            return {"error": f"Unknown autocomplete type: {entity_type}"}
        results = await handler(self._driver, query, limit)
        # Propagate the requested type for extract_entities to fall back to
        # (mirrors the explore_entity "_entity_type" convention) — the
        # autocomplete handlers never return a "type" key on their result
        # items.
        return {"results": results, "_entity_type": entity_type}

    async def _handle_explore_entity(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import neo4j_queries  # noqa: PLC0415

        entity_type = params.get("type", "artist")
        handler = neo4j_queries.EXPLORE_DISPATCH.get(entity_type)
        if handler is None:
            return {"error": f"Unknown explore type: {entity_type}"}

        tool_fn = {
            "artist": agent_tools.get_artist_details,
            "label": agent_tools.get_label_details,
            "genre": agent_tools.get_genre_details,
            "style": agent_tools.get_style_details,
            "release": agent_tools.get_release_details,
        }.get(entity_type)
        if tool_fn is None:
            return {"error": f"Unknown explore type: {entity_type}"}

        try:
            return await tool_fn(driver=self._driver, name=params.get("name", ""), handler=handler)
        except neo4j_queries.AmbiguousLabelNameError as exc:
            return {"error": f"Label name '{exc.name}' is ambiguous: {len(exc.candidates)} labels share it", "candidates": exc.candidates}

    async def _handle_find_path(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import neo4j_queries  # noqa: PLC0415

        async def resolve_name(driver: Any, name: str, entity_type: str) -> dict[str, Any] | None:
            if name and name.isdigit():
                return {"id": name}
            if not entity_type:
                # No type provided — treat the value as a raw node ID
                return {"id": name}
            handler = neo4j_queries.EXPLORE_DISPATCH.get(entity_type)
            if handler is None:
                return None
            result: dict[str, Any] | None = await handler(driver, name)
            return result

        async def resolve_label_by_id(driver: Any, label_id: str) -> dict[str, Any] | None:
            # The same by-id lookup /api/path uses (explore_label with label_id=); the name is not consulted.
            result: dict[str, Any] | None = await neo4j_queries.explore_label(driver, "", label_id=label_id)
            return result

        # Clamp the model-supplied max_depth to the same bound the HTTP
        # /api/path route enforces (FastAPI Query(ge=1, le=MAX_PATH_DEPTH)).
        # find_shortest_path also clamps internally as a backstop, but the
        # NLQ engine calls it in-process (bypassing that HTTP validation
        # layer entirely), so a user-steerable value must not reach it
        # unbounded — an unclamped max_depth produces an exhaustive
        # shortestPath BFS that runs up to the query timeout.
        try:
            raw_max_depth = int(params.get("max_depth", neo4j_queries.DEFAULT_PATH_DEPTH))
        except TypeError, ValueError:
            raw_max_depth = neo4j_queries.DEFAULT_PATH_DEPTH
        max_depth = max(neo4j_queries.MIN_PATH_DEPTH, min(raw_max_depth, neo4j_queries.MAX_PATH_DEPTH))

        try:
            return await agent_tools.find_path(
                driver=self._driver,
                from_name=params.get("from_id", ""),
                from_type=params.get("from_type", ""),
                to_name=params.get("to_id", ""),
                to_type=params.get("to_type", ""),
                max_depth=max_depth,
                resolve_name=resolve_name,
                find_shortest_path_fn=neo4j_queries.find_shortest_path,
                from_label_id=params.get("from_label_id") or None,
                to_label_id=params.get("to_label_id") or None,
                resolve_label_id=resolve_label_by_id,
            )
        except neo4j_queries.AmbiguousLabelNameError as exc:
            return {"error": f"Label name '{exc.name}' is ambiguous: {len(exc.candidates)} labels share it", "candidates": exc.candidates}
        except neo4j_queries.PathTooBroadError:
            return {"error": "path search too broad: both ends are very widely connected, pick a more specific one"}
        except neo4j_queries.PathEndpointRemovedError as exc:
            return {"error": f"'{exc.endpoint_id}' was removed from Discogs, so no path is searched to it", "removed_from_discogs": True}

    async def _handle_get_collaborators(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import collaborator_queries  # noqa: PLC0415

        return await agent_tools.get_collaborators(
            driver=self._driver,
            artist_id=params.get("artist_id", ""),
            limit=tool_limit("get_collaborators", params),
            collaborators_fn=collaborator_queries.get_collaborators,
        )

    async def _handle_get_similar_artists(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        from api.queries.recommend_queries import compute_similar_artists, get_artist_profile, get_candidate_artists  # noqa: PLC0415

        artist_id = params.get("artist_id", "")
        limit = tool_limit("get_similar_artists", params)

        target_profile, candidates = await asyncio.gather(
            get_artist_profile(self._driver, artist_id),
            get_candidate_artists(self._driver, artist_id),
        )
        ranked = compute_similar_artists(target_profile, candidates, limit=limit)
        return {"artist_id": artist_id, "similar": ranked}

    async def _handle_get_label_dna(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        from api.queries import label_dna_queries  # noqa: PLC0415

        label_id = params.get("label_id", "")
        result = await label_dna_queries.get_label_full_profile(self._driver, label_id)
        if result is None:
            return {"error": f"Label '{label_id}' not found"}
        return result

    async def _handle_get_trends(self, params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import neo4j_queries  # noqa: PLC0415

        entity_type = params.get("type", "artist")
        handler = neo4j_queries.TRENDS_DISPATCH.get(entity_type)
        try:
            return await agent_tools.get_trends(
                driver=self._driver,
                entity_type=entity_type,
                name=params.get("name", ""),
                handler=handler,
            )
        except neo4j_queries.AmbiguousLabelNameError as exc:
            return {"error": f"Label name '{exc.name}' is ambiguous: {len(exc.candidates)} labels share it", "candidates": exc.candidates}

    async def _handle_get_genre_tree(self, _params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api import genre_tree_store  # noqa: PLC0415

        try:
            return await agent_tools.get_genre_tree(driver=self._driver, tree_fn=genre_tree_store.get_genre_tree)
        except genre_tree_store.GenreTreeNotReadyError:
            return {"error": "The genre tree is being built — try again shortly"}

    async def _handle_get_graph_stats(self, _params: dict[str, Any], _user_id: str | None) -> dict[str, Any]:
        import common.agent_tools as agent_tools  # noqa: PLC0415

        from api.queries import neo4j_queries  # noqa: PLC0415

        return await agent_tools.get_graph_stats(driver=self._driver, stats_fn=neo4j_queries.get_graph_stats)

    async def _handle_get_collection_gaps(self, params: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        from api.queries import gap_queries  # noqa: PLC0415
        from api.queries.media_filters import UnknownMediaIdsError, resolve_media_filter  # noqa: PLC0415

        entity_type = params.get("entity_type", "label")
        entity_id = params.get("entity_id", "")
        limit = tool_limit("get_collection_gaps", params)

        try:
            # No legacy `formats` alias here — the NLQ tool schema only ever
            # offers the canonical `media` parameter to the model.
            families, mediums = resolve_media_filter(params.get("media"), None)
        except UnknownMediaIdsError as exc:
            return {"error": str(exc)}

        if entity_type == "label":
            gaps, total = await gap_queries.get_label_gaps(
                self._driver,
                user_id,  # type: ignore[arg-type]
                entity_id,
                limit=limit,
                families=families,
                mediums=mediums,
            )
        elif entity_type == "artist":
            gaps, total = await gap_queries.get_artist_gaps(
                self._driver,
                user_id,  # type: ignore[arg-type]
                entity_id,
                limit=limit,
                families=families,
                mediums=mediums,
            )
        else:
            return {"error": f"Unknown gap entity type: {entity_type}"}
        return {"gaps": gaps, "total": total}

    async def _handle_get_taste_fingerprint(self, _params: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        from api.queries import taste_queries  # noqa: PLC0415

        cells, total = await taste_queries.get_taste_heatmap(self._driver, user_id)  # type: ignore[arg-type]
        return {"heatmap": cells, "total": total}

    async def _handle_get_taste_blindspots(self, params: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        from api.queries import taste_queries  # noqa: PLC0415

        limit = tool_limit("get_taste_blindspots", params)
        spots = await taste_queries.get_blind_spots(self._driver, user_id, limit=limit)  # type: ignore[arg-type]
        return {"blind_spots": spots}

    async def _handle_get_collection_stats(self, _params: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        from api.queries import taste_queries  # noqa: PLC0415

        count = await taste_queries.get_collection_count(self._driver, user_id)  # type: ignore[arg-type]
        return {"collection_count": count}
