"""Refuse a request that is too large before anything reads, validates, or stores it (gm-catalog-api-wqq8).

Field limits in the request models say what each value may be; this bounds what the process will hold in
memory to find that out. It is a plain ASGI middleware because the check has to run before FastAPI reads the
body, and a ``Content-Length`` header alone does not cover a chunked request.
"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.request_budgets import max_rarity_page_body_bytes, max_request_body_bytes, max_request_target_bytes


RARITY_PAGE_PATH = "/api/internal/insights/rarity-scores/page"


def _body_limit(path: str) -> int:
    return max_rarity_page_body_bytes() if path == RARITY_PAGE_PATH else max_request_body_bytes()


def _declared_length(scope: Scope) -> int:
    for name, value in scope["headers"]:
        if name == b"content-length" and value.isdigit():
            return int(value)
    return 0


class RequestSizeLimitMiddleware:
    """Answer 414 for an over-long request target and 413 for an over-large body.

    The body is read here, up to the limit, and handed to the application as one message, so a request
    that grows past the limit never reaches a route.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        target_limit = max_request_target_bytes()
        raw_path = scope.get("raw_path") or scope["path"].encode()
        if len(raw_path) + len(scope.get("query_string", b"")) > target_limit:
            await JSONResponse({"detail": f"Request URL exceeds {target_limit} bytes"}, status_code=414)(scope, receive, send)
            return

        limit = _body_limit(scope["path"])
        too_large = JSONResponse({"detail": f"Request body exceeds {limit} bytes"}, status_code=413)
        if _declared_length(scope) > limit:
            await too_large(scope, receive, send)
            return

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away before sending the whole body
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            if len(body) > limit:
                await too_large(scope, receive, send)
                return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
