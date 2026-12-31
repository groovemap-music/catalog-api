"""NLQ router — natural language query endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from limits import parse as parse_rate_limit
from pydantic import BaseModel, field_validator
from sse_starlette.sse import EventSourceResponse

from api.cache_budget import store_within_budget
from api.dependencies import authenticate_app_token, is_app_token, validate_token
from api.limiter import caller_key_func, limiter
from api.nlq.budget import DailyQueryBudget
from api.nlq.config import NLQConfig
from api.nlq.engine import OUTCOME_ANSWERED, ModelProviderError, NLQContext, NLQEngine, NLQResult
from api.nlq.suggestions import build_suggestions
from api.nlq.tools import get_authenticated_tool_schemas
from api.telemetry import (
    CACHE_NLQ_QUERY,
    CACHE_NLQ_SUGGESTIONS,
    NLQ_CACHED,
    NLQ_ERROR,
    NLQ_INVALID,
    NLQ_OVER_BUDGET,
    NLQ_SUCCESS,
    NLQ_UNAUTHENTICATED,
    NLQ_UNAVAILABLE,
    SPAN_NLQ,
    api_span,
    cache_get,
    record_cache_write_failure,
    record_nlq_request,
)
from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

router = APIRouter()
_SUGGESTIONS_CACHE_TTL = 300  # 5 minutes
_DEFAULT_RATE_LIMIT = NLQConfig.rate_limit
_nlq_config: NLQConfig = NLQConfig()
_engine: NLQEngine | None = None
_valkey: Any = None
_jwt_secret: str | None = None
_budget: DailyQueryBudget = DailyQueryBudget(_nlq_config.daily_query_limit, per_user_limit=_nlq_config.user_daily_query_limit)


def configure(nlq_config: NLQConfig, engine: NLQEngine | None, valkey: Any = None, jwt_secret: str | None = None) -> None:
    """Wire NLQ config, engine, Valkey, and JWT secret into the router."""
    global _nlq_config, _engine, _valkey, _jwt_secret, _budget
    _nlq_config = nlq_config
    _engine = engine
    _valkey = valkey
    _jwt_secret = jwt_secret
    _budget = DailyQueryBudget(nlq_config.daily_query_limit, valkey, per_user_limit=nlq_config.user_daily_query_limit)


def _query_rate_limit() -> str:
    """``NLQ_RATE_LIMIT`` for the query route; an unparsable value keeps the default rather than failing every request."""
    configured = str(_nlq_config.rate_limit)
    try:
        for part in configured.split(";"):
            parse_rate_limit(part.strip())
    except ValueError:
        return _DEFAULT_RATE_LIMIT
    return configured


# The entity the caller is viewing: an id or a name (mcp-server caps names at 500) and its kind.
_CONTEXT_LIMITS = {"entity_id": 500, "entity_type": 32}


class NLQQueryRequest(BaseModel):
    """Request body for NLQ query endpoint."""

    query: str
    context: dict[str, Any] | None = None

    @field_validator("context")
    @classmethod
    def bound_entity_context(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """Bound the two context values the engine copies into the model prompt and the cache key."""
        for key, limit in _CONTEXT_LIMITS.items():
            value = (v or {}).get(key)
            if value is None:
                continue
            if not isinstance(value, str | int) or len(str(value)) > limit:
                raise ValueError(f"context.{key} must be a string of at most {limit} characters")
        return v


async def _extract_user_id(request: Request) -> str | None:
    """Extract user_id from an optional Bearer token. Returns None if missing, invalid, or revoked.

    Async because revocation state lives in Valkey: a resolved user_id unlocks the
    authenticated collection tools, so a logged-out or password-changed token must
    NOT resolve here either. Any failure — bad token, Valkey
    error — fails closed to None, i.e. an anonymous/public query.
    """
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:]
    try:
        if _jwt_secret is None:
            return None
        payload = await validate_token(token, _jwt_secret, _valkey)
        return payload.get("sub")
    except Exception:
        return None


NLQ_SCOPE = "nlq:query"


async def _resolve_caller(request: Request) -> tuple[str | None, bool]:
    """``(user_id, personal_tools)``: the owner of a Bearer app token holding `nlq:query`, else the JWT user (or ``None``).

    ``personal_tools`` says whether the answer may read that user's own collection: always for a JWT, and for an
    app token only when it also holds `collection:read`, so `nlq:query` alone never widens into a read of the
    collection (the same separation `fit:read` keeps).

    Raises ``HTTPException`` (401) for an app token that is unknown, revoked or lacks the scope. The daily
    allowance keys on this id, so a delegated client spends its owner's allowance like the owner's login.
    """
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer ") and is_app_token(auth_header[7:].strip()):
        auth = await authenticate_app_token(auth_header[7:].strip(), [NLQ_SCOPE], missing_scope_status=401)
        return auth.user_id, "collection:read" in auth.scopes
    return await _extract_user_id(request), True


# Tools that read the signed-in caller's own collection. An answer that used one is about that caller
# and is never written to the public cache.
_PERSONAL_TOOLS = frozenset(schema["name"] for schema in get_authenticated_tool_schemas())


def _publicly_cacheable(result: NLQResult) -> bool:
    """Whether an answer may be served to anyone who asks the same question about the same entity.

    Only signed-in callers run queries, so their answers are what fills the public cache that
    anonymous callers read. An answer qualifies when it used no tool that reads the caller's own
    collection: it then rests on public catalog data alone.
    """
    if result.outcome != OUTCOME_ANSWERED:
        return False
    return not _PERSONAL_TOOLS.intersection(result.tools_used)


def _cache_key(query: str, context: dict[str, Any] | None = None) -> str:
    """Build a Valkey cache key from a normalized query and its entity context.

    The engine now resolves deictic references ("this artist") using
    ``current_entity_id``/``current_entity_type``, so the
    same query text can produce a different answer depending on which entity is
    focused. The cache key MUST include that context — keying on query text
    alone would serve one focused entity's cached answer to a different
    anonymous user asking the identical question about a different entity.
    """
    normalized = query.strip().lower()
    entity_id = (context or {}).get("entity_id") or ""
    entity_type = (context or {}).get("entity_type") or ""
    digest = hashlib.sha256(f"{normalized}\x00{entity_type}\x00{entity_id}".encode()).hexdigest()[:16]
    return valkey_key(f"nlq:{digest}")


# The panes graph-explorer's navigation ships (`data-pane` in explore/static/index.html). Anything else is refused with a 422
# rather than answered with the Explore defaults and cached under a key the caller chose (gm-catalog-api-53q1).
SuggestionPane = Literal[
    "explore", "trends", "path", "search", "insights", "genres", "credits", "fit", "collection", "wantlist", "recommendations", "gaps"
]

# `focus` is the open node's name, which graph-explorer sends on its own, and a Discogs name has no length limit
# the catalog can rely on. A longer value is still answered (the suggestions only use its first 120 characters) but is
# never cached, so it cannot be a 422 the visitor did not cause.
MAX_CACHED_FOCUS_LENGTH = 255
MAX_CACHED_FOCUS_TYPE_LENGTH = 32


def _suggestions_key(pane: str, focus: str | None, focus_type: str | None) -> str:
    """The cache key for one suggestions answer; the free-text parts are hashed so its length is fixed."""
    digest = hashlib.sha256(f"{(focus or '').strip()}\x00{focus_type or ''}".encode()).hexdigest()[:16]
    return valkey_key(f"nlq:suggest:{pane}:{digest}")


@router.get("/api/nlq/suggestions")
@limiter.limit("100/minute")
async def nlq_suggestions(
    request: Request,  # noqa: ARG001
    pane: SuggestionPane = "explore",
    focus: str | None = None,
    focus_type: str | None = None,
) -> JSONResponse:
    """Return dynamic suggested queries for the Ask pill."""
    cacheable = len(focus or "") <= MAX_CACHED_FOCUS_LENGTH and len(focus_type or "") <= MAX_CACHED_FOCUS_TYPE_LENGTH
    cache_key = _suggestions_key(pane, focus, focus_type)
    if _valkey is not None and cacheable:
        try:
            cached = await cache_get(_valkey, cache_key, cache=CACHE_NLQ_SUGGESTIONS)
            if cached is not None:
                return JSONResponse(content=json.loads(cached))
        except Exception:
            logger.debug("⚠️ NLQ suggestions cache read failed", key=cache_key)

    suggestions = build_suggestions(pane=pane, focus=focus, focus_type=focus_type)
    payload = {"suggestions": suggestions}

    if _valkey is not None and cacheable:
        try:
            # A caller picks `focus`, so the keys it can mint are not a fixed set: the key budget bounds them.
            await store_within_budget(
                _valkey,
                cache=CACHE_NLQ_SUGGESTIONS,
                key=cache_key,
                value=json.dumps(payload),
                ttl=_SUGGESTIONS_CACHE_TTL,
            )
        except Exception as exc:
            record_cache_write_failure(CACHE_NLQ_SUGGESTIONS, exc)

    return JSONResponse(content=payload)


@router.get("/api/nlq/status")
async def nlq_status() -> JSONResponse:
    """Return whether NLQ is enabled."""
    return JSONResponse(content={"enabled": _nlq_config.is_available})


def _refuse(outcome: str, message: str, status_code: int, headers: dict[str, str] | None = None) -> JSONResponse:
    """Answer a query the engine must never see, counting it in its own `api.nlq` span."""
    with api_span(SPAN_NLQ):
        record_nlq_request(outcome)
    return JSONResponse(content={"error": message}, status_code=status_code, headers=headers)


async def _refuse_uncached(user_id: str | None) -> JSONResponse | None:
    """The refusal for a query that would reach the model, or ``None`` when it may run.

    Running a query spends the operator's model budget, so it takes a signed-in caller (an anonymous
    caller is answered from the public cache or not at all), a place in that caller's own daily
    allowance, and a place in the global daily budget.
    """
    if user_id is None:
        return _refuse(NLQ_UNAUTHENTICATED, "Log in to ask a new question", 401, headers={"WWW-Authenticate": "Bearer"})
    refusal = await _budget.try_spend(user_id)
    if refusal is None:
        return None
    message = (
        "You have asked today's allowance of new questions; try again tomorrow"
        if refusal.scope == "user"
        else "The daily question budget is spent; try again tomorrow"
    )
    return _refuse(NLQ_OVER_BUDGET, message, 429, headers={"Retry-After": str(refusal.retry_after)})


_PROVIDER_FAILURE_MESSAGE = "The question service could not reach its model provider; try again shortly"
_PROVIDER_RETRY_AFTER = "30"


async def _give_back_allowance(exc: ModelProviderError, user_id: str | None, spent_at: datetime | None) -> None:
    """Return the caller's place in the daily budgets when the provider failed before producing any reply."""
    if exc.replied:
        return
    try:
        await _budget.refund(user_id, now=spent_at)
    except Exception as refund_exc:  # a failed refund must not hide the provider answer the caller is owed
        logger.warning("⚠️ NLQ allowance refund failed", error_type=type(refund_exc).__name__)


def _provider_failure_response(exc: ModelProviderError) -> JSONResponse:
    """503 when the provider is unreachable or busy (a later try can work), else 502 (it rejected the request)."""
    logger.error("❌ NLQ model provider error", error_type=exc.cause_type, replied=exc.replied)
    unavailable = exc.unavailable
    return JSONResponse(
        content={"error": _PROVIDER_FAILURE_MESSAGE},
        status_code=503 if unavailable else 502,
        headers={"Retry-After": _PROVIDER_RETRY_AFTER} if unavailable else None,
    )


@router.post("/api/nlq/query")
@limiter.limit(_query_rate_limit, key_func=caller_key_func)
async def nlq_query(request: Request, body: NLQQueryRequest) -> Any:
    """Run a natural language query against the knowledge graph.

    Anyone may read an answer from the public cache. A query that is not cached reaches the model, so
    it needs a signed-in caller, a place in that user's daily allowance (``NLQ_USER_DAILY_QUERY_LIMIT``)
    and a place in the global daily budget (``NLQ_DAILY_QUERY_LIMIT``).
    The rate limit is per signed-in user, else per address.

    Every path through this endpoint reports its outcome from inside one `api.nlq` span.
    A streaming request opens that span in the event generator rather than here, because
    the generator runs after this handler has already returned its response object.
    """
    # Validate query
    if not body.query or not body.query.strip():
        return _refuse(NLQ_INVALID, "Query must not be empty", 400)
    if len(body.query) > _nlq_config.max_query_length:
        return _refuse(NLQ_INVALID, f"Query exceeds maximum length of {_nlq_config.max_query_length} characters", 400)

    # Check availability
    if not _nlq_config.is_available or _engine is None:
        return _refuse(NLQ_UNAVAILABLE, "NLQ is not available", 503)

    # Extract optional user_id from a Bearer JWT or an `nlq:query` app token. A presented app token is
    # never silently downgraded to an anonymous caller: a revoked or unscoped one is refused outright.
    try:
        user_id, personal_tools = await _resolve_caller(request)
    except HTTPException:
        return _refuse(NLQ_UNAUTHENTICATED, "Invalid, revoked or unscoped app token", 401, headers={"WWW-Authenticate": "Bearer"})

    # Determine the response mode BEFORE consulting the cache. A streaming client
    # must ALWAYS receive an event stream — never a plain JSON cache body, which
    # its SSE parser cannot read, hanging the Ask UI.
    accept = request.headers.get("accept", "")
    wants_stream = "text/event-stream" in accept

    # Anonymous callers read the public cache. Signed-in callers always run, because
    # their answer may draw on their own collection.
    cached_data: dict[str, Any] | None = None
    if user_id is None and _valkey is not None:
        cache_k = _cache_key(body.query, body.context)
        try:
            cached = await cache_get(_valkey, cache_k, cache=CACHE_NLQ_QUERY)
            if cached is not None:
                cached_data = json.loads(cached)
                cached_data["cached"] = True
        except Exception:
            logger.debug("⚠️ NLQ cache read failed", key=cache_k)

    # Only a query the cache cannot answer reaches the model, so only that one needs a
    # signed-in caller and a place in the daily budgets. Checked here, before either
    # response mode, so a streaming client gets the refusal as a plain HTTP status.
    spent_at = datetime.now(UTC)
    if cached_data is None:
        refusal = await _refuse_uncached(user_id)
        if refusal is not None:
            return refusal

    # Streaming clients get an event stream regardless of cache state — a cache
    # hit is replayed as synthetic SSE events inside _stream_response.
    if wants_stream:
        return _stream_response(body.query, user_id, body.context, cached=cached_data, personal_tools=personal_tools, spent_at=spent_at)

    with api_span(SPAN_NLQ):
        if cached_data is not None:
            record_nlq_request(NLQ_CACHED)
            return JSONResponse(content=cached_data)

        # Build context
        ctx = NLQContext(
            user_id=user_id,
            personal_tools=personal_tools,
            current_entity_id=body.context.get("entity_id") if body.context else None,
            current_entity_type=body.context.get("entity_type") if body.context else None,
        )

        # Run engine. A raised engine error propagates to FastAPI as a 500, so the outcome is
        # counted on both sides of the call rather than only on success.
        try:
            result = await _engine.run(body.query, ctx)
        except ModelProviderError as exc:
            record_nlq_request(NLQ_ERROR)
            await _give_back_allowance(exc, user_id, spent_at)
            return _provider_failure_response(exc)
        except Exception:
            record_nlq_request(NLQ_ERROR)
            raise
        record_nlq_request(NLQ_SUCCESS)

        response_data = {
            "query": body.query,
            "summary": result.summary,
            "outcome": result.outcome,
            "entities": result.entities,
            "tools_used": result.tools_used,
            "actions": [action.model_dump(by_alias=True, mode="json") for action in result.actions],
            "cached": False,
        }

        # Cache answers built from public data only, for anonymous callers to read.
        if _valkey is not None and _publicly_cacheable(result):
            cache_k = _cache_key(body.query, body.context)
            try:
                await _valkey.setex(cache_k, _nlq_config.cache_ttl, json.dumps(response_data))
            except Exception as exc:
                record_cache_write_failure(CACHE_NLQ_QUERY, exc)

        return JSONResponse(content=response_data)


def _stream_response(
    query: str,
    user_id: str | None,
    context: dict[str, Any] | None,
    cached: dict[str, Any] | None = None,
    personal_tools: bool = True,
    spent_at: datetime | None = None,
) -> EventSourceResponse:
    """Return an SSE EventSourceResponse that streams NLQ status and result.

    When ``cached`` is provided (a prior JSON cache hit), the cached result is
    replayed as synthetic actions/result SSE events instead of re-running the
    engine — so a streaming client always receives a well-formed event stream.
    """

    async def event_generator() -> Any:
        # The span opens here rather than in the handler: this generator runs after the
        # handler has returned its response object, so a span opened there would have
        # closed before a single event was produced.
        with api_span(SPAN_NLQ):
            # Replay a cached result as synthetic SSE events so a streaming client
            # never hangs on a plain JSON cache body.
            if cached is not None:
                record_nlq_request(NLQ_CACHED)
                cached_actions = cached.get("actions", [])
                yield {"event": "actions", "data": json.dumps({"actions": cached_actions})}
                yield {
                    "event": "result",
                    "data": json.dumps(
                        {
                            "query": cached.get("query", query),
                            "summary": cached.get("summary"),
                            "entities": cached.get("entities"),
                            "tools_used": cached.get("tools_used"),
                            # Mirror the non-streaming JSON body: actions travel on the
                            # result frame too, not only the sideband event.
                            "actions": cached_actions,
                            "cached": True,
                        }
                    ),
                }
                return

            ctx = NLQContext(
                user_id=user_id,
                personal_tools=personal_tools,
                current_entity_id=context.get("entity_id") if context else None,
                current_entity_type=context.get("entity_type") if context else None,
            )

            status_queue: asyncio.Queue[str | None] = asyncio.Queue()

            async def emit_status(step: str) -> None:
                await status_queue.put(step)

            if _engine is None:  # pragma: no cover — guarded by caller
                return

            # Run engine in background so status events can be yielded as they arrive
            engine_task = asyncio.create_task(_engine.run(query, ctx, on_status=emit_status))

            try:
                # Yield status events as they arrive
                while not engine_task.done():
                    try:
                        step = await asyncio.wait_for(status_queue.get(), timeout=0.1)
                        yield {"event": "status", "data": json.dumps({"step": step})}
                    except TimeoutError:
                        continue

                # Drain any remaining status events
                while not status_queue.empty():
                    step = status_queue.get_nowait()
                    yield {"event": "status", "data": json.dumps({"step": step})}

                try:
                    result = await engine_task
                except ModelProviderError as exc:
                    record_nlq_request(NLQ_ERROR)
                    logger.error("❌ NLQ model provider error", error_type=exc.cause_type, replied=exc.replied)
                    await _give_back_allowance(exc, user_id, spent_at)
                    yield {"event": "error", "data": json.dumps({"error": _PROVIDER_FAILURE_MESSAGE})}
                    return
                except Exception as exc:
                    record_nlq_request(NLQ_ERROR)
                    logger.error("❌ NLQ engine error", error=str(exc), exc_info=True)
                    yield {"event": "error", "data": json.dumps({"error": "An internal error occurred"})}
                    return

                record_nlq_request(NLQ_SUCCESS)

                # Emit actions event before result so the client can snapshot and apply
                actions_payload = [action.model_dump(by_alias=True, mode="json") for action in result.actions]
                yield {
                    "event": "actions",
                    "data": json.dumps({"actions": actions_payload}),
                }

                # Emit final result. `actions` is repeated here on purpose: the
                # non-streaming JSON body and the Valkey cache entry both carry it on
                # the result object, and a client that only subscribes to `result`
                # would otherwise apply nothing at all.
                response_data = {
                    "query": query,
                    "summary": result.summary,
                    "outcome": result.outcome,
                    "entities": result.entities,
                    "tools_used": result.tools_used,
                    "actions": actions_payload,
                    "cached": False,
                }

                # Cache answers built from public data only — mirrors the non-streaming
                # branch. This is the only client the production UI uses (nlq.js always
                # sends Accept: text/event-stream), so without this write the query cache
                # and its cached-replay path above are permanently unpopulated. Written
                # before the "result" yield: a client disconnect raises GeneratorExit
                # at that yield, and a write placed after it would never run.
                if _valkey is not None and _publicly_cacheable(result):
                    cache_k = _cache_key(query, context)
                    try:
                        await _valkey.setex(cache_k, _nlq_config.cache_ttl, json.dumps(response_data))
                    except Exception as exc:
                        record_cache_write_failure(CACHE_NLQ_QUERY, exc)

                yield {"event": "result", "data": json.dumps(response_data)}
            finally:
                # Client disconnect raises GeneratorExit at the current yield; cancel
                # the still-running engine task so the Anthropic/Neo4j work does not
                # leak and the pending task cannot be GC'd mid-flight. gather with
                # return_exceptions swallows the resulting CancelledError.
                if not engine_task.done():
                    engine_task.cancel()
                    await asyncio.gather(engine_task, return_exceptions=True)

    return EventSourceResponse(event_generator())
