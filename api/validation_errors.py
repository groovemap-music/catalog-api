"""One 422 body for every route, without the submitted values (gm-catalog-api-2dks).

FastAPI's default 422 repeats each rejected value as ``input``, so a too-short password, a wrong TOTP or
recovery code or a malformed token came straight back in the response (and into any proxy log of it). The
handler keeps ``loc``, ``msg`` and ``type`` (and ``ctx``, the limit that was broken, without a validator's exception), which is what a client
needs to say which field was wrong, and drops ``input`` on every route.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


def scrub_validation_errors(errors: list[Any]) -> list[dict[str, Any]]:
    """The error list of a validation failure, minus the value each one rejected."""
    scrubbed: list[dict[str, Any]] = []
    for error in errors:
        item = {key: value for key, value in dict(error).items() if key != "input"}
        ctx = item.get("ctx")
        if isinstance(ctx, dict) and "error" in ctx:
            # A validator's own exception, whose text may quote the value it refused.
            item["ctx"] = {key: value for key, value in ctx.items() if key != "error"}
        scrubbed.append(item)
    return scrubbed


async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(scrub_validation_errors(list(exc.errors())))})


def install_validation_error_handler(application: FastAPI) -> None:
    application.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
