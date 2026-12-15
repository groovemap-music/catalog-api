"""Startup check that the configured NLQ model is one the Anthropic API serves."""

from typing import Any

import structlog
from anthropic import APIError, NotFoundError


logger = structlog.get_logger(__name__)

# Seconds per attempt, so an unreachable provider cannot hold startup for the client's ten-minute default.
_TIMEOUT_SECONDS = 10.0


async def ensure_model_served(client: Any, model: str) -> None:
    """Refuse to start when the provider does not serve ``model``.

    A retired or misspelled id answers 404 on every request, so it is a configuration error. Any other
    failure (network, outage, rejected key) says nothing about the model and must not stop the catalog
    API, so it is logged and startup continues.

    Raises:
        RuntimeError: the provider reports that ``model`` does not exist.
    """
    try:
        await client.models.retrieve(model, timeout=_TIMEOUT_SECONDS)
    except NotFoundError as exc:
        raise RuntimeError(
            f"NLQ_MODEL {model!r} is not served by the Anthropic API (retired or misspelled); set NLQ_MODEL to a current model id"
        ) from exc
    except APIError as exc:
        logger.error("❌ Could not verify the NLQ model; continuing without the check", model=model, error_type=type(exc).__name__)
