"""NLQ engine — Claude tool-use loop orchestration.

Runs the iterative conversation between the user's query, Claude, and the
tool runner. Handles system prompts, auth-aware tool selection, off-topic
guardrails, entity deduplication, and an optional SSE status callback.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from anthropic import APIConnectionError, APIError, APIStatusError, APITimeoutError
from common.media import family_ids as _media_family_ids

from api.nlq.config import NLQ_MAX_OUTPUT_TOKENS
from api.nlq.tools import get_action_tool_schemas, get_authenticated_tool_schemas, get_public_tool_schemas


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Awaitable, Callable

    from api.nlq.actions import Action
    from api.nlq.config import NLQConfig
    from api.nlq.tools import NLQToolRunner

logger = structlog.get_logger(__name__)

# ── System prompt ────────────────────────────────────────────────────────

_SYSTEM_PROMPT = f"""\
You are a music knowledge graph assistant for GrooveMap. You help users \
explore a graph of artists, labels, releases, genres, and styles from the \
Discogs music database.

Use the provided tools to answer questions. Always ground your answers in \
tool results — never fabricate data. If a tool returns no results, say so honestly.

When mentioning entities, use their exact names as returned by tools so the \
UI can link them. Keep responses concise (2-4 sentences for simple queries, \
up to a short paragraph for complex ones).

Supported entity types: artist, label, genre, style.
Releases are searchable but not directly explorable as graph nodes.

Releases carry a canonical media taxonomy (ADR 0007). When a question names a \
format ("on vinyl", "cassette-only", "what am I missing on CD"), pass a \
`media` filter to the relevant tool as family or medium ids — never the raw \
format word. Valid families: {", ".join(_media_family_ids())}. A family id \
matches any medium in it; use a specific medium id when the user names one \
(e.g. "cassette" -> medium `tape_cassette` or family `tape`; "CD" -> medium \
`optical_cd` or family `optical`; "vinyl" -> family `vinyl`, or a medium such \
as `vinyl_12` for a 12" specifically).

You can ONLY answer questions about music, artists, labels, releases, genres, \
and styles in the GrooveMap knowledge graph. If a question is unrelated \
to music or this database, politely decline and suggest a music-related query.

Do NOT answer general knowledge questions, even if music-adjacent (e.g., band \
member biographies, music theory, concert schedules). Your knowledge comes \
exclusively from the tools provided.

When your answer should mutate the UI, invoke the appropriate action tool(s) \
— seed_graph, switch_pane, filter_graph, ui_find_path, highlight_path, \
focus_node, show_credits, open_insight_tile, set_trend_range, or \
suggest_followups — after fetching data with the data tools. Action tools \
record the UI effect; they do not fetch data. Only emit actions that directly \
follow from the user's question."""

_AUTH_ADDENDUM = """

The user is logged in and has a Discogs collection. You can access their \
collection stats, taste fingerprint, blindspots, and gap analysis."""

# ── Off-topic refusal keywords ──────────────────────────────────────────

_REFUSAL_KEYWORDS = ("i can only help", "i can only answer", "i can't help", "i cannot help", "not able to help", "outside my scope")

# Named outcomes for a reply the model did not finish normally (Messages API stop_reason).
OUTCOME_ANSWERED = "answered"
OUTCOME_REFUSED = "refused"
OUTCOME_TRUNCATED = "truncated"

_REFUSED_MESSAGE = "The assistant declined to answer this question. Try rephrasing it or asking about a specific artist, label, or release."
_TRUNCATED_NOTICE = "The answer was cut short because it reached the length limit. Try a narrower question."

_OFF_TOPIC_REDIRECT = "I can only answer questions about the GrooveMap music database. Try asking about an artist, label, or genre!"


# ── Dataclasses ──────────────────────────────────────────────────────────


@dataclass
class NLQContext:
    """Context passed to the NLQ engine for each query."""

    user_id: str | None = None
    # False for a delegated `nlq:query` app token without `collection:read`: the question is
    # accounted to ``user_id`` but may not read that user's own collection.
    personal_tools: bool = True
    current_entity_id: str | None = None
    current_entity_type: str | None = None


@dataclass
class NLQResult:
    """Result returned by the NLQ engine."""

    summary: str
    entities: list[dict[str, Any]] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    outcome: str = OUTCOME_ANSWERED


class ModelProviderError(Exception):
    """The model provider failed the query (outage, rate limit, rejected key or model).

    ``replied`` is True when the provider had already answered an earlier turn of this query, so model
    work was spent; False when it failed before any reply, so the caller's allowance can be returned.
    ``unavailable`` is True for a failure that a later try can clear (connection, timeout, 429, 5xx).
    """

    def __init__(self, cause: APIError, *, replied: bool) -> None:
        super().__init__(type(cause).__name__)
        self.cause_type = type(cause).__name__
        self.replied = replied
        self.unavailable = isinstance(cause, APIConnectionError | APITimeoutError) or (
            isinstance(cause, APIStatusError) and (cause.status_code == 429 or cause.status_code >= 500)
        )


# ── Engine ───────────────────────────────────────────────────────────────


class NLQEngine:
    """Orchestrates the Claude tool-use loop for natural language queries.

    The engine builds the Claude API request with the system prompt and
    auth-aware tool list, then loops: send request -> if tool_use, execute
    tools and loop -> if end_turn, return result.
    """

    def __init__(self, config: NLQConfig, client: Any, tool_runner: NLQToolRunner) -> None:
        self._config = config
        self._client = client
        self._tool_runner = tool_runner

    async def run(
        self,
        query: str,
        context: NLQContext,
        on_status: Callable[[str], Awaitable[None]] | None = None,
    ) -> NLQResult:
        """Run the tool-use loop for a user query.

        Args:
            query: The user's natural language question.
            context: Auth and entity context for the query.
            on_status: Optional async callback invoked with status messages
                       (e.g. ``"Running search..."``) for SSE streaming.

        Returns:
            An ``NLQResult`` with the summary, extracted entities, and tools used.
        """
        tool_user_id = context.user_id if context.personal_tools else None
        system_prompt = _SYSTEM_PROMPT
        if tool_user_id is not None:
            system_prompt += _AUTH_ADDENDUM

        tools = get_public_tool_schemas()
        tools.extend(get_action_tool_schemas())
        if tool_user_id is not None:
            tools.extend(get_authenticated_tool_schemas())

        # Resolve references like "this artist"/"tell me more about them" to the
        # entity the user is currently viewing in the Explore pane. Prepended to
        # the user message (not appended to the static system prompt) so it reads
        # naturally as query context.
        user_content = query
        if context.current_entity_id is not None and context.current_entity_type is not None:
            user_content = (
                f'[Context: the user is currently viewing {context.current_entity_type} "{context.current_entity_id}" '
                f'in the Explore pane. Resolve references like "this artist" or "them" to it.]\n\n{query}'
            )

        messages: list[dict[str, Any]] = [{"role": "user", "content": user_content}]
        tools_used: list[str] = []
        entities: list[dict[str, Any]] = []
        actions: list[Action] = []
        response = None

        for _iteration in range(self._config.max_iterations):
            try:
                response = await self._client.messages.create(
                    model=self._config.model,
                    system=system_prompt,
                    messages=messages,
                    tools=tools,
                    max_tokens=NLQ_MAX_OUTPUT_TOKENS,
                )
            except APIError as exc:
                raise ModelProviderError(exc, replied=_iteration > 0) from exc

            if response.stop_reason == "refusal":
                logger.warning("⚠️ NLQ model refused the query", stop_reason="refusal", tools_used=len(tools_used))
                return NLQResult(
                    summary=_REFUSED_MESSAGE,
                    entities=_deduplicate_entities(entities),
                    tools_used=tools_used,
                    actions=actions,
                    outcome=OUTCOME_REFUSED,
                )

            if response.stop_reason == "max_tokens":
                # A reply cut at the limit may hold a half-written tool call, so no tool runs.
                logger.warning("⚠️ NLQ reply truncated at max_tokens", stop_reason="max_tokens", tools_used=len(tools_used))
                partial = _extract_text(response).strip()
                summary = f"{partial}\n\n{_TRUNCATED_NOTICE}" if partial else _TRUNCATED_NOTICE
                return NLQResult(
                    summary=summary,
                    entities=_deduplicate_entities(entities),
                    tools_used=tools_used,
                    actions=actions,
                    outcome=OUTCOME_TRUNCATED,
                )

            if response.stop_reason == "end_turn":
                summary = _extract_text(response)
                return self._build_result(summary, entities, tools_used, actions)

            # Execute each tool_use block
            tool_results: list[dict[str, Any]] = []
            for block in response.content:
                if block.type == "tool_use":
                    if on_status is not None:
                        await on_status(f"Running {block.name}...")

                    result = await self._tool_runner.execute(
                        block.name,
                        block.input,
                        tool_user_id,
                        action_recorder=actions,
                    )
                    tools_used.append(block.name)
                    entities.extend(self._tool_runner.extract_entities(block.name, result))
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": json.dumps(result, default=str),
                        }
                    )

            messages.append({"role": "assistant", "content": response.content})
            if not tool_results:
                # Non-tool stop (e.g., max_tokens) — treat as final response.
                summary = _extract_text(response)
                return self._build_result(summary, entities, tools_used, actions)
            messages.append({"role": "user", "content": tool_results})

        # Max iterations reached — return whatever we have
        logger.warning("⚠️ NLQ engine reached max iterations", max_iterations=self._config.max_iterations)
        summary = _extract_text(response) if response else ""
        return self._build_result(summary, entities, tools_used, actions)

    def _build_result(
        self,
        summary: str,
        entities: list[dict[str, Any]],
        tools_used: list[str],
        actions: list[Action],
    ) -> NLQResult:
        """Build an NLQResult with guardrails and entity deduplication."""
        if not tools_used:
            summary = _apply_off_topic_guardrail(summary)
        deduped = _deduplicate_entities(entities)
        return NLQResult(summary=summary, entities=deduped, tools_used=tools_used, actions=actions)


# ── Helpers ──────────────────────────────────────────────────────────────


def _extract_text(response: Any) -> str:
    """Extract concatenated text from a Claude response."""
    parts: list[str] = []
    for block in response.content:
        if block.type == "text":
            parts.append(block.text)
    return " ".join(parts) if parts else ""


def _apply_off_topic_guardrail(summary: str) -> str:
    """Replace off-topic responses with a redirect message.

    If the summary contains refusal keywords, it's Claude already declining
    — pass it through. If the summary is empty, return the redirect.
    Otherwise, pass through — a non-empty, non-refusal response without
    tools may be a valid answer from system prompt context.
    """
    if not summary.strip():
        return _OFF_TOPIC_REDIRECT
    lower = summary.lower()
    for keyword in _REFUSAL_KEYWORDS:
        if keyword in lower:
            return summary
    # Non-empty response without refusal keywords — may be a valid on-topic
    # answer from system prompt context. Pass through instead of replacing.
    return summary


def _deduplicate_entities(entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate entities by (id, type) tuple, preserving order."""
    seen: set[tuple[str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for entity in entities:
        key = (entity.get("id", ""), entity.get("type", ""))
        if key not in seen:
            seen.add(key)
            deduped.append(entity)
    return deduped
