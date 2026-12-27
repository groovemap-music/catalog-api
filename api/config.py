"""Catalog API configuration owned by the API service."""

from dataclasses import dataclass, field
from os import getenv
from typing import cast
from urllib.parse import quote

from common.config import (
    _build_neo4j_uri,
    _build_postgres_connstr,
    _coerce_port,
    get_secret,
    get_valkey_url,
    resolve_postgres_pool_sizes,
    valkey_db,
    valkey_tls_query,
)

from api.auth import decode_master_key


DEFAULT_FUSION_ALPHA = 0.8  # gm-analytics-engine-8ts dev-selected weight on the embedding cosine
DEFAULT_INSIGHTS_BASE_URL = "http://insights:8008"
DEFAULT_DISCOGS_USER_AGENT = "GrooveMap-catalog-api/1.0 +https://github.com/groovemap-music/catalog-api"


DEFAULT_JWT_EXPIRE_MINUTES = 30
"""User access-token lifetime when ``JWT_EXPIRE_MINUTES`` is unset."""


def _env_int(name: str, default: int) -> int:
    """Read an integer environment variable with a stable fallback."""
    try:
        return int(getenv(name, str(default)))
    except ValueError:
        return default


def _env_unit_float(name: str, default: float) -> float:
    """Read a float in [0, 1]; an unset variable is the default and anything else invalid is an error."""
    raw = getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number between 0 and 1, got {raw!r}") from None
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be between 0 and 1, got {raw!r}")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable; only the usual truthy spellings enable it."""
    value = getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def get_cache_valkey_url() -> str | None:
    """Build the catalog-cache Valkey URL from CATALOG_CACHE_VALKEY_HOST/PORT, or None when no host is set.

    Everything but the host and port is the main instance's: the password (the overlay shares the secret),
    the TLS settings and the database, so an operator sets two variables and nothing else.
    """
    host = getenv("CATALOG_CACHE_VALKEY_HOST", "").strip()
    if not host:
        return None
    port = getenv("CATALOG_CACHE_VALKEY_PORT", "6379").strip() or "6379"
    password = get_secret("VALKEY_PASSWORD")
    auth = f":{quote(password, safe='')}@" if password else ""
    tls = valkey_tls_query()
    scheme = "valkeys" if tls else "valkey"
    return f"{scheme}://{auth}{host}:{port}/{valkey_db()}{tls}"


JWT_SECRET_MIN_BYTES = 32
JWT_SECRET_HINT = "python -c 'import secrets; print(secrets.token_hex(32))'"  # noqa: S105 - a command, not a secret
# The example value in docs/configuration.md.
JWT_SECRET_PLACEHOLDER = "replace-with-at-least-32-random-bytes"  # noqa: S105 - a published placeholder, not a secret
# The development value deployment's base docker-compose.yml sets. It is long enough to start (refusing it would
# stop the documented quick start), so it is warned about at every start instead.
JWT_SECRET_DEV_PREFIX = "dev-secret-"  # noqa: S105


def check_jwt_secret(secret: str) -> None:
    """Refuse a signing secret that is too short or is the documented placeholder; the message never holds the value."""
    if len(secret.encode("utf-8")) < JWT_SECRET_MIN_BYTES:
        raise ValueError(f"JWT_SECRET_KEY must be at least {JWT_SECRET_MIN_BYTES} bytes long; generate one with: {JWT_SECRET_HINT}")
    if secret == JWT_SECRET_PLACEHOLDER:
        raise ValueError(f"JWT_SECRET_KEY is the placeholder from the documentation, which is public; generate a real one with: {JWT_SECRET_HINT}")


def is_published_dev_jwt_secret(secret: str) -> bool:
    """Whether ``secret`` is the throwaway development value shipped in the deployment compose file."""
    return secret.startswith(JWT_SECRET_DEV_PREFIX)


@dataclass(frozen=True)
class ApiConfig:
    """Configuration for the catalog API."""

    postgres_host: str
    postgres_username: str
    postgres_password: str = field(repr=False)
    postgres_database: str
    jwt_secret_key: str = field(repr=False)
    neo4j_host: str
    neo4j_username: str
    neo4j_password: str = field(repr=False)
    postgres_pool_min_size: int = 2
    postgres_pool_max_size: int = 8
    valkey_url: str = "valkey://valkey:6379/0"
    # The evicting instance for catalog caches (deployment's docker-compose.cache-isolation.yml); None keeps
    # every key on `valkey_url`. Same credentials, TLS settings and database as `valkey_url`.
    cache_valkey_url: str | None = None
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = DEFAULT_JWT_EXPIRE_MINUTES
    discogs_user_agent: str = DEFAULT_DISCOGS_USER_AGENT
    discogs_oauth_callback_url: str | None = None
    app_base_url: str = "http://localhost:8006"
    cors_origins: list[str] | None = None
    snapshot_ttl_days: int = 28
    snapshot_max_nodes: int = 100
    encryption_master_key: str | None = field(default=None, repr=False)
    insights_internal_secret: str | None = field(default=None, repr=False)
    insights_base_url: str = DEFAULT_INSIGHTS_BASE_URL
    registration_enabled: bool = False
    resend_api_key: str | None = field(default=None, repr=False)
    resend_sender_email: str = "noreply@groovemap.music"
    resend_sender_name: str = "GrooveMap"
    extractor_discogs_host: str = "extractor-discogs"
    extractor_discogs_port: int = 8000
    extractor_discogs_trigger_token: str | None = field(default=None, repr=False)
    extractor_musicbrainz_host: str = "extractor-musicbrainz"
    extractor_musicbrainz_port: int = 8000
    extractor_musicbrainz_trigger_token: str | None = field(default=None, repr=False)
    rabbitmq_host: str = "rabbitmq"
    rabbitmq_port: int = 5672
    rabbitmq_username: str = "groovemap"
    rabbitmq_password: str = field(default="groovemap", repr=False)
    identity_auto_reattach_enabled: bool = False
    identity_auto_reattach_interval: int = 300
    identity_ledger_refresh_enabled: bool = False
    identity_ledger_refresh_interval: int = 300
    identity_ledger_refresh_quiet: int = 600
    identity_ledger_max_staleness: int = 21600
    import_cache_watch_interval: int = 300
    erasure_retry_interval: int = 300
    explore_hubs_refresh_enabled: bool = True
    explore_hubs_refresh_interval: int = 3600
    explore_hubs_max_age: int = 604800
    genre_tree_refresh_enabled: bool = True
    genre_tree_refresh_interval: int = 3600
    genre_tree_max_age: int = 86400
    similar_artists_precomputed_enabled: bool = False
    similar_artists_fusion_alpha: float = DEFAULT_FUSION_ALPHA

    @property
    def rabbitmq_url(self) -> str:
        """AMQP URL for the default vhost, with credentials percent-encoded."""
        return (
            f"amqp://{quote(self.rabbitmq_username, safe='')}:{quote(self.rabbitmq_password, safe='')}@{self.rabbitmq_host}:{self.rabbitmq_port}/%2F"
        )

    @classmethod
    def from_env(cls) -> ApiConfig:
        """Create configuration from environment variables."""
        postgres_username = get_secret("POSTGRES_USERNAME")
        postgres_password = get_secret("POSTGRES_PASSWORD")
        postgres_database = getenv("POSTGRES_DATABASE")
        jwt_secret_key = get_secret("JWT_SECRET_KEY")
        neo4j_username = get_secret("NEO4J_USERNAME")
        neo4j_password = get_secret("NEO4J_PASSWORD")
        missing_vars = [
            name
            for name, value in (
                ("POSTGRES_HOST", getenv("POSTGRES_HOST")),
                ("POSTGRES_USERNAME", postgres_username),
                ("POSTGRES_PASSWORD", postgres_password),
                ("POSTGRES_DATABASE", postgres_database),
                ("JWT_SECRET_KEY", jwt_secret_key),
                ("NEO4J_HOST", getenv("NEO4J_HOST")),
                ("NEO4J_USERNAME", neo4j_username),
                ("NEO4J_PASSWORD", neo4j_password),
            )
            if not value
        ]
        if missing_vars:
            raise ValueError(f"Missing required environment variables: {', '.join(missing_vars)}")

        check_jwt_secret(cast("str", jwt_secret_key))
        encryption_master_key = get_secret("ENCRYPTION_MASTER_KEY") or None
        if encryption_master_key is not None:
            decode_master_key(encryption_master_key)  # a malformed key stops the start: it never falls back to clear text

        jwt_algorithm = getenv("JWT_ALGORITHM", "HS256")
        if jwt_algorithm != "HS256":
            raise ValueError(f"Unsupported JWT algorithm: {jwt_algorithm}. Only HS256 is supported.")
        cors_origins_raw = getenv("CORS_ORIGINS")
        cors_origins = [origin.strip() for origin in cors_origins_raw.split(",") if origin.strip()] if cors_origins_raw else None
        pool_min, pool_max = resolve_postgres_pool_sizes(default_min=2, default_max=8)
        return cls(
            postgres_host=_build_postgres_connstr(),
            postgres_username=cast("str", postgres_username),
            postgres_password=cast("str", postgres_password),
            postgres_database=cast("str", postgres_database),
            jwt_secret_key=cast("str", jwt_secret_key),
            neo4j_host=_build_neo4j_uri(),
            neo4j_username=cast("str", neo4j_username),
            neo4j_password=cast("str", neo4j_password),
            postgres_pool_min_size=pool_min,
            postgres_pool_max_size=pool_max,
            valkey_url=get_valkey_url(),
            cache_valkey_url=get_cache_valkey_url(),
            jwt_algorithm=jwt_algorithm,
            jwt_expire_minutes=_env_int("JWT_EXPIRE_MINUTES", DEFAULT_JWT_EXPIRE_MINUTES),
            discogs_user_agent=getenv("DISCOGS_USER_AGENT", DEFAULT_DISCOGS_USER_AGENT),
            discogs_oauth_callback_url=getenv("DISCOGS_OAUTH_CALLBACK_URL") or None,
            app_base_url=getenv("APP_BASE_URL", "http://localhost:8006").rstrip("/"),
            cors_origins=cors_origins,
            snapshot_ttl_days=_env_int("SNAPSHOT_TTL_DAYS", 28),
            snapshot_max_nodes=_env_int("SNAPSHOT_MAX_NODES", 100),
            encryption_master_key=encryption_master_key,
            insights_internal_secret=get_secret("INSIGHTS_INTERNAL_SECRET") or None,
            insights_base_url=(getenv("INSIGHTS_BASE_URL") or DEFAULT_INSIGHTS_BASE_URL).strip().rstrip("/"),
            registration_enabled=_env_bool("REGISTRATION_ENABLED"),
            resend_api_key=get_secret("RESEND_API_KEY") or None,
            resend_sender_email=getenv("RESEND_SENDER_EMAIL", "noreply@groovemap.music"),
            resend_sender_name=getenv("RESEND_SENDER_NAME", "GrooveMap"),
            # EXTRACTOR_HOST / EXTRACTOR_HEALTH_PORT predate per-source extractors and
            # are the Discogs fallback for one release.
            extractor_discogs_host=getenv("EXTRACTOR_DISCOGS_HOST", getenv("EXTRACTOR_HOST", "extractor-discogs")),
            extractor_discogs_port=_coerce_port(getenv("EXTRACTOR_DISCOGS_HEALTH_PORT", getenv("EXTRACTOR_HEALTH_PORT", "8000")), 8000),
            extractor_discogs_trigger_token=get_secret("EXTRACTOR_DISCOGS_TRIGGER_TOKEN") or None,
            extractor_musicbrainz_host=getenv("EXTRACTOR_MUSICBRAINZ_HOST", "extractor-musicbrainz"),
            extractor_musicbrainz_port=_coerce_port(getenv("EXTRACTOR_MUSICBRAINZ_HEALTH_PORT", "8000"), 8000),
            extractor_musicbrainz_trigger_token=get_secret("EXTRACTOR_MUSICBRAINZ_TRIGGER_TOKEN") or None,
            rabbitmq_host=getenv("RABBITMQ_HOST", "rabbitmq"),
            rabbitmq_port=_coerce_port(getenv("RABBITMQ_PORT", "5672"), 5672),
            rabbitmq_username=get_secret("RABBITMQ_USERNAME", "groovemap"),
            rabbitmq_password=get_secret("RABBITMQ_PASSWORD", "groovemap"),
            identity_auto_reattach_enabled=_env_bool("IDENTITY_AUTO_REATTACH_ENABLED"),
            identity_auto_reattach_interval=max(1, _env_int("IDENTITY_AUTO_REATTACH_INTERVAL", 300)),
            explore_hubs_refresh_enabled=_env_bool("EXPLORE_HUBS_REFRESH_ENABLED", True),
            explore_hubs_refresh_interval=max(1, _env_int("EXPLORE_HUBS_REFRESH_INTERVAL", 3600)),
            explore_hubs_max_age=max(1, _env_int("EXPLORE_HUBS_MAX_AGE", 604800)),
            genre_tree_refresh_enabled=_env_bool("GENRE_TREE_REFRESH_ENABLED", True),
            genre_tree_refresh_interval=max(1, _env_int("GENRE_TREE_REFRESH_INTERVAL", 3600)),
            genre_tree_max_age=max(1, _env_int("GENRE_TREE_MAX_AGE", 86400)),
            identity_ledger_refresh_enabled=_env_bool("IDENTITY_LEDGER_REFRESH_ENABLED"),
            identity_ledger_refresh_interval=max(1, _env_int("IDENTITY_LEDGER_REFRESH_INTERVAL", 300)),
            identity_ledger_refresh_quiet=max(0, _env_int("IDENTITY_LEDGER_REFRESH_QUIET", 600)),
            identity_ledger_max_staleness=max(0, _env_int("IDENTITY_LEDGER_MAX_STALENESS", 21600)),
            import_cache_watch_interval=max(1, _env_int("IMPORT_CACHE_WATCH_INTERVAL", 300)),
            erasure_retry_interval=max(1, _env_int("ERASURE_RETRY_INTERVAL", 300)),
            similar_artists_precomputed_enabled=_env_bool("SIMILAR_ARTISTS_PRECOMPUTED_ENABLED"),
            similar_artists_fusion_alpha=_env_unit_float("SIMILAR_ARTISTS_FUSION_ALPHA", DEFAULT_FUSION_ALPHA),
        )
