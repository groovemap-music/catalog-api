"""Startup check that the configured NLQ model is one the Anthropic API still serves."""

from datetime import datetime
from typing import Any

import structlog
from anthropic import APIError, NotFoundError


logger = structlog.get_logger(__name__)

# Seconds per attempt, so an unreachable provider cannot hold startup for the client's ten-minute default.
_TIMEOUT_SECONDS = 10.0

ALERT_MODEL_UNAVAILABLE = "nlq_model_unavailable"


async def ensure_model_served(client: Any, model: str) -> bool:
    """Say whether Ask may stay on with ``model``, logging why not.

    The Models API keeps a retired model in its catalogue with ``lifecycle: retired`` (retrieving it
    succeeds), a deprecated one still answers and carries ``retires_at``, and an id it has never heard of
    answers 404. So:

    * ``active``: on.
    * ``deprecated``: on, with a warning that names the retirement date.
    * ``retired`` or unknown (404): off. Every question would fail, and Ask is an optional feature, so the
      rest of the API (sign-in, search, the admin console) stays up.
    * any other failure (network, outage, rejected key) says nothing about the model: on, with an error
      logged.

    Returns:
        ``False`` when Ask must be turned off, else ``True``.
    """
    try:
        info = await client.models.retrieve(model, timeout=_TIMEOUT_SECONDS)
    except NotFoundError:
        logger.error(
            "❌ NLQ is turned off: the model is not served by the Anthropic API (misspelled or retired); set NLQ_MODEL to a current model id",
            alert=ALERT_MODEL_UNAVAILABLE,
            model=model,
            reason="unknown",
        )
        return False
    except APIError as exc:
        logger.error("❌ Could not verify the NLQ model; continuing without the check", model=model, error_type=type(exc).__name__)
        return True

    lifecycle = getattr(info, "lifecycle", None)
    if lifecycle == "retired":
        logger.error(
            "❌ NLQ is turned off: the model is retired; set NLQ_MODEL to a current model id",
            alert=ALERT_MODEL_UNAVAILABLE,
            model=model,
            reason="retired",
        )
        return False
    if lifecycle == "deprecated":
        retires_at = getattr(info, "retires_at", None)
        logger.warning(
            "⚠️ The NLQ model is deprecated and will be retired; move NLQ_MODEL to a current model id",
            model=model,
            retires_at=retires_at.isoformat() if isinstance(retires_at, datetime) else retires_at,
        )
    return True
