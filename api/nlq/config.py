"""NLQ configuration — loaded from environment variables."""

from dataclasses import dataclass
from os import getenv

from common.config import get_secret


DEFAULT_NLQ_MODEL = "claude-sonnet-5-5"

# Claude's adaptive thinking counts against ``max_tokens``, so this must leave room for the reasoning
# as well as the reply. It is a ceiling, not a target: the system prompts keep replies short.
NLQ_MAX_OUTPUT_TOKENS = 16000

# How many uncached queries may reach the model in one UTC day, across every caller, worker and replica
# (api/nlq/budget.py). Each one costs up to ``max_iterations`` model turns of up to NLQ_MAX_OUTPUT_TOKENS.
DEFAULT_NLQ_DAILY_QUERY_LIMIT = 500


def _daily_query_limit() -> int:
    """``NLQ_DAILY_QUERY_LIMIT``; a malformed or negative value keeps the default rather than lifting the cap.

    ``0`` turns the cap off, which an operator has to ask for explicitly.
    """
    raw = (getenv("NLQ_DAILY_QUERY_LIMIT") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_NLQ_DAILY_QUERY_LIMIT
    return value if value >= 0 else DEFAULT_NLQ_DAILY_QUERY_LIMIT


@dataclass(frozen=True)
class NLQConfig:
    """Configuration for the NLQ engine."""

    enabled: bool = False
    api_key: str | None = None
    model: str = DEFAULT_NLQ_MODEL
    max_iterations: int = 5
    max_query_length: int = 500
    cache_ttl: int = 3600
    rate_limit: str = "10/minute"
    daily_query_limit: int = DEFAULT_NLQ_DAILY_QUERY_LIMIT

    @property
    def is_available(self) -> bool:
        """Return True if NLQ is both enabled and has a valid API key."""
        return self.enabled and self.api_key is not None

    @classmethod
    def from_env(cls) -> NLQConfig:
        """Create NLQ configuration from environment variables."""
        return cls(
            enabled=getenv("NLQ_ENABLED", "false").lower() == "true",
            api_key=get_secret("NLQ_API_KEY"),
            model=getenv("NLQ_MODEL", DEFAULT_NLQ_MODEL),
            max_iterations=int(getenv("NLQ_MAX_ITERATIONS", "5")),
            max_query_length=int(getenv("NLQ_MAX_QUERY_LENGTH", "500")),
            cache_ttl=int(getenv("NLQ_CACHE_TTL", "3600")),
            rate_limit=getenv("NLQ_RATE_LIMIT", "10/minute"),
            daily_query_limit=_daily_query_limit(),
        )
