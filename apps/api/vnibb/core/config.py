"""
Application Configuration using Pydantic Settings.

Environment variables are loaded from .env file and validated at startup.
Supports both local development and Supabase production environments.

CRITICAL: This module validates configuration on import. Missing required
environment variables in production will cause the application to fail fast.
"""

import logging
import os
import re
import sys
from pathlib import Path
from datetime import date
from functools import lru_cache
from typing import Annotated, Any, List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)
_IMAGE_RELEASE_REVISION_PATH = Path("/app/.release-revision")


class Settings(BaseSettings):
    """
    Application settings with environment variable support.

    Required variables (production):
    - DATABASE_URL: PostgreSQL connection string

    Optional variables with sensible defaults:
    - CORS_ORIGINS: Allowed origins for CORS
    - LOG_LEVEL: Logging verbosity
    - REDIS_URL: Redis connection (cache disabled if not set)
    """

    model_config = SettingsConfigDict(
        env_file=("../../../.env", "../.env", ".env", "apps/api/.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ==========================================================================
    # Application Settings
    # ==========================================================================
    app_name: str = "VNIBB"
    app_version: str = "0.1.0"
    release_revision: str = "unknown"
    debug: bool = False
    environment: str = "development"  # development, staging, production

    # ==========================================================================
    # API Server
    # ==========================================================================
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_prefix: str = "/api/v1"
    api_request_timeout_seconds: int = Field(default=30, gt=1)
    websocket_max_connections: int = Field(default=100, ge=1, le=10_000)
    websocket_max_symbols_per_connection: int = Field(default=10, ge=1, le=100)
    websocket_max_active_symbols: int = Field(default=20, ge=1, le=500)
    websocket_fetch_concurrency: int = Field(default=4, ge=1, le=20)
    websocket_broadcast_concurrency: int = Field(default=20, ge=1, le=100)
    websocket_cycle_timeout_seconds: float = Field(default=4.5, gt=0, le=5)
    websocket_send_timeout_seconds: float = Field(default=2, gt=0, le=5)
    admin_api_key: Optional[str] = None
    admin_user_ids: str = ""
    admin_revoked_session_ids: str = ""
    # Must be >= the issuer's GOTRUE_JWT_EXP; the issuer lifetime is operator-configurable.
    admin_session_max_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    active_session_max_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    apps_script_api_key: Optional[str] = Field(default=None, validation_alias="VNIBB_APPS_SCRIPT_KEY")
    vnibb_mcp_host: str = "0.0.0.0"
    vnibb_mcp_port: int = 8001
    vnibb_mcp_transport: str = "stdio"
    vnibb_mcp_url: Optional[str] = None
    vnibb_mcp_timeout_seconds: int = 20
    vnibb_mcp_shared_bearer_token: Optional[str] = None
    vnibb_mcp_allowed_hosts: Annotated[List[str], NoDecode] = []
    vnibb_mcp_allowed_origins: Annotated[List[str], NoDecode] = []
    cors_origins: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:3002",
        "http://127.0.0.1:3002",
        "http://localhost:4000",
        "http://127.0.0.1:4000",
        "https://vnibb-web.vercel.app",
        "https://vnibb.vercel.app",
        "https://web.vnibb.xyz",
        "https://script.google.com",
        "https://googleusercontent.com",
        "https://accounts.google.com",
        "https://sheets.googleapis.com",
    ]
    cors_origin_regex: str = (
        # Localhost dev + this project's own Vercel deployments only.
        # Any *.vercel.app would let third-party Vercel apps send credentialed requests.
        r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$|^https://vnibb[a-z0-9-]*\.vercel\.app$"
        r"|^https://script\.google\.com$|^https://[a-z0-9-]*\.googleapis\.com$"
    )

    # ==========================================================================
    # Database (PostgreSQL / Supabase)
    # ==========================================================================
    # Connection string format: postgresql+asyncpg://user:password@host:port/database
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/vnibb"
    database_url_sync: Optional[str] = None  # For Alembic migrations (psycopg2)
    database_pool_size: int = 5
    database_max_overflow: int = 10
    database_pool_timeout: int = 30  # Seconds to wait for connection
    database_pool_recycle: int = 1800  # Recycle connections after 30 min
    database_echo: Optional[bool] = None  # Override debug for SQL logging
    database_ssl_mode: str = "prefer"  # disable, allow, prefer, require, verify-ca, verify-full

    # ==========================================================================
    # Server-side Postgres timeouts (milliseconds)
    # ==========================================================================
    # Applied via connect_args on the async + sync engine. Bounds long-running
    # queries, lock waits, and dangling transactions so a single bad request
    # can't starve the pool.
    db_statement_timeout_ms: int = 25000          # Cancel any query over 25s
    db_lock_timeout_ms: int = 5000                # Bail out of lock waits after 5s
    db_idle_in_tx_timeout_ms: int = 60000         # Close idle-in-tx connections after 60s

    # ==========================================================================
    # Supabase specific (if using Supabase hosted)
    # ==========================================================================
    supabase_url: Optional[str] = None
    supabase_anon_key: Optional[str] = None
    supabase_service_role_key: Optional[str] = None
    supabase_jwt_secret: Optional[str] = None  # For JWT validation
    allow_anonymous_dashboard_writes: bool = True

    # ==========================================================================
    # Cache Backend Selection
    # ==========================================================================
    cache_backend: str = "auto"  # auto, redis, memory
    data_backend: str = "postgres"  # Postgres is the only data backend

    # ==========================================================================
    # MongoDB Analytical Source
    # ==========================================================================
    mongodb_url: Optional[str] = None
    mongodb_database: str = "vnibb-market"
    mongodb_enabled: bool = True
    mongodb_timeout_ms: int = Field(default=10000, ge=1)

    # ==========================================================================
    # Redis Cache
    # ==========================================================================
    redis_url: Optional[str] = "redis://localhost:6379/0"
    redis_host: Optional[str] = "localhost"  # Extracted for rate limiter
    redis_port: int = 6379
    redis_password: Optional[str] = None
    redis_cache_ttl: int = 300  # Default TTL in seconds (5 minutes)
    redis_max_connections: int = 10
    redis_ssl: bool = False  # Enable SSL for production Redis
    rate_limit_mode: str = "off"
    rate_limit_key_prefix: str = "vnibb:rate-limit"
    rate_limit_key_version: str = "v1"
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    scheduler_role: str = "api"
    scheduler_lock_enabled: bool = True
    scheduler_lock_mode: str = "best_effort"
    scheduler_lock_key_prefix: str = "vnibb:scheduler-lock"
    scheduler_lock_ttl_margin_seconds: int = Field(default=60, ge=1, le=3600)
    prediction_market_populate_on_startup: bool = True
    realtime_streaming_lease_seconds: int = Field(default=8 * 60 * 60, ge=60, le=24 * 60 * 60)
    realtime_streaming_stop_timeout_seconds: int = Field(default=15, ge=1, le=300)

    # ==========================================================================
    # VNStock Provider
    # ==========================================================================
    vnstock_api_key: Optional[str] = Field(default=None, repr=False, exclude=True)
    vnstock_runtime_tier: str = "free"
    vnstock_source: str = "VCI"
    vnstock_timeout: int = Field(default=25, ge=1)  # Request timeout in seconds
    vnstock_rate_limit_rps: float = 18 / 60  # Guest allowance: 20/min shared with reinforcement
    vnstock_reinforcement_rps: float = 2 / 60
    vnstock_calls_per_minute: Optional[int] = 20  # Per-operation ceiling; global budgets still apply
    big_order_threshold_vnd: float = 10_000_000_000
    # DNSE LightSpeed API. Off by default: #232 records DNSE's data-use rights as
    # unknown, so acquisition stays off until an operator records permission that
    # covers storage and public redisplay. DNSE_ENABLED is not an authorization
    # override; the provider and operator entrypoint refuse without that record.
    # No scheduler wiring or new operator setting is introduced for DNSE.
    dnse_enabled: bool = False
    dnse_api_key: Optional[str] = Field(default=None, repr=False, exclude=True)
    dnse_api_secret: Optional[str] = Field(default=None, repr=False, exclude=True)
    dnse_api_version: str = "2026-07-23"
    intraday_limit: int = 500
    intraday_symbols_per_run: int = 200
    derivatives_symbols: Optional[str] = None  # Comma-separated override
    warrant_symbols: List[str] = []
    intraday_backoff_seconds: int = 10
    intraday_backoff_max_seconds: int = 60
    intraday_require_market_hours: bool = True
    intraday_allow_out_of_hours_in_prod: bool = False
    intraday_market_tz: str = "Asia/Ho_Chi_Minh"
    intraday_market_open: str = "09:00"
    intraday_market_close: str = "15:00"
    intraday_break_start: Optional[str] = "11:30"
    intraday_break_end: Optional[str] = "13:00"
    orderflow_at_close_only: bool = True
    orderbook_at_close_only: bool = True
    # Price depth (order book) is a paid VCI entitlement. On the free tier the
    # provider answers every symbol with "Price depth is unavailable in free
    # VCI", which is a capability that is absent, not a run that failed. Left
    # True, that response is scored as an error for every symbol and the whole
    # daily trading job is marked failed. Set False while running free.
    orderbook_enabled: bool = True
    store_intraday_trades: bool = False
    progress_checkpoint_every: int = 50
    cache_chunk_size: int = 200
    cache_foreign_trading_chunked: bool = True
    cache_foreign_trading_per_symbol: bool = False
    cache_order_flow_chunked: bool = True
    cache_order_flow_per_symbol: bool = False
    scheduler_live_symbols_per_run: int = 60
    scheduler_supplemental_symbols_per_run: int = 120
    scheduler_weekend_symbols_per_run: int = 300
    scheduler_company_news_limit: int = 10

    # ==========================================================================
    # Data Retention
    # ==========================================================================
    price_backfill_start_date: Optional[str] = "2019-01-01"
    price_history_years: int = 5
    news_retention_days: int = 7
    screener_retention_days: int = 365
    order_flow_retention_years: int = 3
    foreign_trading_retention_years: int = 3
    intraday_retention_days: int = 7
    orderbook_retention_days: int = 30
    block_trades_retention_days: int = 365

    # ==========================================================================
    # Timezone & Regional Settings
    # ==========================================================================
    vn_timezone: str = "Asia/Ho_Chi_Minh"
    market_holiday_dates: Annotated[List[str], NoDecode] = []
    data_quality_sustained_breach_runs: int = Field(default=2, ge=2, le=30)

    # ==========================================================================
    # Data Freshness Thresholds (in hours)
    # ==========================================================================
    freshness_threshold_fresh: int = 6
    freshness_threshold_recent: int = 24
    freshness_threshold_stale: int = 72

    # ==========================================================================
    # LLM Configuration (AI Copilot)
    # ==========================================================================
    openrouter_api_key: Optional[str] = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_site_url: Optional[str] = None
    openrouter_app_name: str = "VNIBB"
    openai_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    llm_provider: str = (
        "openrouter"  # openrouter, openai_compatible (legacy values normalize to openrouter)
    )
    llm_model: str = "openai/gpt-4o-mini"
    llm_timeout: int = 30
    llm_max_tokens: int = 1024
    enable_ai_sentiment_analysis: bool = False  # Keep news sentiment paused until runtime is stable

    # ==========================================================================
    # Scraper Settings
    # ==========================================================================
    scraper_enabled: bool = True
    scraper_timeout: int = 60
    scraper_max_retries: int = 3
    scraper_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    # ==========================================================================
    # Logging Configuration
    # ==========================================================================
    log_level: str = "INFO"
    log_format: str = "text"  # "text" or "json"
    log_include_timestamp: bool = True
    log_request_body: bool = False  # Log request bodies (careful with PII)
    log_response_body: bool = False  # Log response bodies (careful with size)

    # ==========================================================================
    # Monitoring & Observability (Sentry)
    # ==========================================================================
    sentry_dsn: Optional[str] = None  # Sentry Data Source Name
    sentry_traces_sample_rate: float = 0.1  # Sample 10% of transactions
    sentry_profiles_sample_rate: float = 0.1  # Profile 10% of requests
    sentry_environment: Optional[str] = None  # Override environment name for Sentry

    # ==========================================================================
    # Validators
    # ==========================================================================

    @model_validator(mode="before")
    @classmethod
    def prefer_image_release_revision(cls, data: Any) -> Any:
        try:
            image_revision = _IMAGE_RELEASE_REVISION_PATH.read_text(encoding="utf-8")
        except OSError:
            return data
        return {**data, "release_revision": image_revision}

    @field_validator("release_revision")
    @classmethod
    def normalize_release_revision(cls, v: str | None) -> str:
        value = (v or "").strip()
        if not value:
            return "unknown"
        if len(value) > 128 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@/+\-]*", value):
            raise ValueError("RELEASE_REVISION must be a non-secret revision identifier")
        return value.lower() if re.fullmatch(r"[0-9A-Fa-f]{7,64}", value) else value

    @field_validator("rate_limit_mode")
    @classmethod
    def validate_rate_limit_mode(cls, v: str) -> str:
        mode = v.strip().lower()
        if mode not in {"off", "shadow", "enforce"}:
            raise ValueError("RATE_LIMIT_MODE must be off, shadow, or enforce")
        return mode

    @field_validator("scheduler_role")
    @classmethod
    def validate_scheduler_role(cls, v: str) -> str:
        role = v.strip().lower()
        if role not in {"api", "scheduler"}:
            raise ValueError("SCHEDULER_ROLE must be api or scheduler")
        return role

    @field_validator("scheduler_lock_mode")
    @classmethod
    def validate_scheduler_lock_mode(cls, v: str) -> str:
        mode = v.strip().lower()
        if mode not in {"best_effort", "required"}:
            raise ValueError("SCHEDULER_LOCK_MODE must be best_effort or required")
        return mode

    @field_validator("rate_limit_key_prefix", "rate_limit_key_version", "scheduler_lock_key_prefix")
    @classmethod
    def validate_rate_limit_key_part(cls, v: str) -> str:
        value = v.strip()
        if not value or not re.fullmatch(r"[A-Za-z0-9:_-]+", value):
            raise ValueError("rate limit key values may only contain letters, digits, :, _, and -")
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        """Validate database URL format."""
        if not v:
            raise ValueError("DATABASE_URL is required")

        valid_prefixes = (
            "postgresql://",
            "postgresql+asyncpg://",
            "postgres://",
            "sqlite://",
            "sqlite+aiosqlite://",
        )
        if not v.startswith(valid_prefixes):
            raise ValueError(
                f"Invalid DATABASE_URL format. Must start with one of: {valid_prefixes}"
            )
        return v

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Any) -> List[str]:
        """Parse CORS origins from string or list."""
        if isinstance(v, str):
            v_clean = v.strip()
            # Handle JSON array string: '["http://localhost:3000"]'
            if v_clean.startswith("[") and v_clean.endswith("]"):
                import json

                try:
                    return json.loads(v_clean)
                except json.JSONDecodeError:
                    # Fallback: manually parse pseudo-JSON list
                    # Remove brackets and split by comma
                    inner = v_clean[1:-1]
                    # Split by comma, then strip quotes from each item
                    items = []
                    for item in inner.split(","):
                        item = item.strip()
                        # Strip single or double quotes
                        if (item.startswith('"') and item.endswith('"')) or (
                            item.startswith("'") and item.endswith("'")
                        ):
                            item = item[1:-1]
                        if item:
                            items.append(item)
                    return items

            # Handle comma-separated string: "http://localhost:3000,http://example.com"
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v or []

    @field_validator("market_holiday_dates", mode="before")
    @classmethod
    def parse_market_holiday_dates(cls, v: Any) -> List[str]:
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("[") and value.endswith("]"):
                import json

                try:
                    return [str(item).strip() for item in json.loads(value) if str(item).strip()]
                except json.JSONDecodeError:
                    value = value[1:-1]
            return [item.strip().strip("\"'") for item in value.split(",") if item.strip()]
        return v or []

    @field_validator("market_holiday_dates")
    @classmethod
    def validate_market_holiday_dates(cls, v: List[str]) -> List[str]:
        try:
            return sorted({date.fromisoformat(value).isoformat() for value in v})
        except ValueError as exc:
            raise ValueError("MARKET_HOLIDAY_DATES must contain ISO-8601 dates") from exc

    @field_validator("vnibb_mcp_allowed_hosts", "vnibb_mcp_allowed_origins", mode="before")
    @classmethod
    def parse_mcp_allowlists(cls, v: Any) -> List[str]:
        """Parse MCP host/origin allowlists from a JSON array or comma-separated string."""
        if isinstance(v, str):
            v_clean = v.strip()
            if not v_clean:
                return []
            if v_clean.startswith("[") and v_clean.endswith("]"):
                import json

                try:
                    return [str(item).strip() for item in json.loads(v_clean) if str(item).strip()]
                except json.JSONDecodeError:
                    v_clean = v_clean[1:-1]
            return [item.strip().strip("\"'") for item in v_clean.split(",") if item.strip()]
        return v or []

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, v: List[str]) -> List[str]:
        """Validate CORS origin URLs."""
        validated = []
        for origin in v:
            origin = origin.strip()
            if not origin:
                continue
            # Allow wildcard
            if origin == "*":
                validated.append(origin)
                continue
            # Validate URL format
            if not origin.startswith(("http://", "https://")):
                raise ValueError(
                    f"Invalid CORS origin '{origin}'. Must start with http:// or https://"
                )
            # Remove trailing slash for consistency
            validated.append(origin.rstrip("/"))

        # Log the validated origins for debugging
        import logging

        logger = logging.getLogger(__name__)
        logger.info(f"Allowed CORS Origins: {validated}")

        return validated

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level."""
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        v_upper = v.upper()
        if v_upper not in valid_levels:
            raise ValueError(f"Invalid LOG_LEVEL '{v}'. Must be one of: {valid_levels}")
        return v_upper

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, v: str) -> str:
        """Validate environment name."""
        valid_envs = {"development", "staging", "production", "test"}
        v_lower = v.lower()
        if v_lower not in valid_envs:
            raise ValueError(f"Invalid ENVIRONMENT '{v}'. Must be one of: {valid_envs}")
        return v_lower

    @field_validator("cache_backend")
    @classmethod
    def validate_cache_backend(cls, v: str) -> str:
        """Validate selected cache backend."""
        valid_backends = {"auto", "redis", "memory"}
        backend = v.lower().strip()
        if backend not in valid_backends:
            raise ValueError(f"Invalid CACHE_BACKEND '{v}'. Must be one of: {valid_backends}")
        return backend

    @field_validator("data_backend")
    @classmethod
    def validate_data_backend(cls, v: str) -> str:
        """Validate selected primary data backend."""
        valid_backends = {"postgres"}
        backend = v.lower().strip()
        if backend not in valid_backends:
            raise ValueError(f"Invalid DATA_BACKEND '{v}'. Must be one of: {valid_backends}")
        return backend

    @field_validator("vnibb_mcp_transport")
    @classmethod
    def validate_vnibb_mcp_transport(cls, v: str) -> str:
        """Validate supported MCP transports for the dedicated VNIBB server."""
        valid_transports = {"stdio", "streamable-http"}
        transport = (v or "stdio").strip().lower()
        if transport not in valid_transports:
            raise ValueError(
                f"Invalid VNIBB_MCP_TRANSPORT '{v}'. Must be one of: {valid_transports}"
            )
        return transport

    @field_validator("vnstock_runtime_tier")
    @classmethod
    def validate_vnstock_runtime_tier(cls, v: str) -> str:
        tier = (v or "free").strip().lower()
        if tier not in {"free", "golden"}:
            raise ValueError("VNSTOCK_RUNTIME_TIER must be 'free' or 'golden'")
        return tier

    @field_validator("vnstock_source")
    @classmethod
    def validate_vnstock_source(cls, v: str) -> str:
        """Accept only the approved VCI source at the configuration boundary."""
        normalized = (v or "VCI").strip().upper()
        if normalized != "VCI":
            raise ValueError("VNSTOCK_SOURCE must be 'VCI'; alternate sources are disabled")
        return normalized

    @model_validator(mode="after")
    def validate_request_deadlines(self) -> "Settings":
        api_timeout_ms = self.api_request_timeout_seconds * 1000
        errors = []
        if self.vnstock_timeout >= self.api_request_timeout_seconds:
            errors.append("VNSTOCK_TIMEOUT must be below API_REQUEST_TIMEOUT_SECONDS")
        if self.db_statement_timeout_ms >= api_timeout_ms:
            errors.append("DB_STATEMENT_TIMEOUT_MS must be below API_REQUEST_TIMEOUT_SECONDS")
        if self.mongodb_timeout_ms >= api_timeout_ms:
            errors.append("MONGODB_TIMEOUT_MS must be below API_REQUEST_TIMEOUT_SECONDS")
        if errors:
            raise ValueError("Unsafe request deadline configuration: " + "; ".join(errors))
        return self

    @model_validator(mode="after")
    def validate_production_requirements(self) -> "Settings":
        """Validate production-specific requirements."""
        if self.environment == "production":
            errors = []

            # Database URL should not be localhost in production
            if "localhost" in self.database_url or "127.0.0.1" in self.database_url:
                errors.append("DATABASE_URL contains localhost - use production database URL")

            # CORS should not allow all origins in production
            if "*" in self.cors_origins:
                logger.warning("CORS_ORIGINS contains '*' in production - consider restricting")

            # Debug should be disabled in production
            if self.debug:
                logger.warning("DEBUG=true in production - consider disabling")

            # Warn if no Redis configured
            if not self.redis_url:
                logger.warning("REDIS_URL not configured - caching and rate limiting disabled")

            if self.scheduler_role == "scheduler":
                if not self.redis_url:
                    errors.append("SCHEDULER_ROLE=scheduler requires REDIS_URL in production")
                if not self.scheduler_lock_enabled or self.scheduler_lock_mode != "required":
                    errors.append(
                        "SCHEDULER_ROLE=scheduler requires SCHEDULER_LOCK_ENABLED=true and "
                        "SCHEDULER_LOCK_MODE=required in production"
                    )
            else:
                # One authorized daily owner: a non-scheduler role may not start
                # APScheduler, else two processes acquire the same session.
                #
                # This must follow the consumer's rule, not a list of false
                # spellings. `vnibb/api/main.py:_env_flag` reads any present value
                # outside {1,true,yes,on} as false - including '' and 'no' - so the
                # API process starts a producer for those. Absent means "skip" for
                # a non-scheduler role, which stays the safe default.
                requested = os.getenv("SKIP_SCHEDULER_STARTUP")
                if requested is not None and requested.strip().lower() not in {
                    "1",
                    "true",
                    "yes",
                    "on",
                }:
                    errors.append(
                        f"SCHEDULER_ROLE={self.scheduler_role} must not start the scheduler in "
                        "production; SKIP_SCHEDULER_STARTUP must be truthy (1/true/yes/on) or "
                        "unset (the default skip), and exactly one producer runs as "
                        "SCHEDULER_ROLE=scheduler"
                    )

            if errors:
                raise ValueError(
                    "Production configuration errors:\n" + "\n".join(f"  - {e}" for e in errors)
                )

        return self

    # ==========================================================================
    # Computed Properties
    # ==========================================================================

    @property
    def sync_database_url(self) -> str:
        """Select the declared psycopg2 sync driver without changing URL credentials."""
        url = self.database_url_sync or self.database_url
        return re.sub(r"^postgresql(?:\+asyncpg)?://", "postgresql+psycopg2://", url)

    @property
    def is_production(self) -> bool:
        """Check if running in production environment."""
        return self.environment == "production"

    @property
    def is_development(self) -> bool:
        """Check if running in development environment."""
        return self.environment == "development"

    @property
    def should_echo_sql(self) -> bool:
        """Determine if SQL should be echoed to logs."""
        if self.database_echo is not None:
            return self.database_echo
        return self.debug and not self.is_production

    @property
    def resolved_data_backend(self) -> str:
        """Postgres is the sole data backend."""
        return "postgres"

    @property
    def resolved_cache_backend(self) -> str:
        """Resolve active cache backend from explicit selection + available config."""
        if self.cache_backend != "auto":
            return self.cache_backend

        if self.redis_url:
            return "redis"

        return "memory"

    @property
    def log_format_string(self) -> str:
        """Get the logging format string based on configuration."""
        if self.log_format == "json":
            return "%(message)s"  # JSON formatter handles structure

        parts = []
        if self.log_include_timestamp:
            parts.append("%(asctime)s")
        parts.extend(["%(name)s", "%(levelname)s", "%(message)s"])
        return " - ".join(parts)


def _validate_startup_config(settings: Settings) -> None:
    """
    Validate critical configuration at startup.

    This function is called when the settings module is imported.
    It will cause the application to fail fast if critical configuration is missing.
    """
    errors = []
    warnings = []

    # Check database connectivity hint
    if "localhost" in settings.database_url and settings.is_production:
        errors.append("DATABASE_URL points to localhost in production")

    # Check for common misconfigurations
    if settings.is_production:
        if not settings.cors_origins:
            errors.append("CORS_ORIGINS is empty in production")

        if settings.debug:
            warnings.append("DEBUG mode is enabled in production")

        if not settings.redis_url:
            warnings.append("REDIS_URL not set - caching disabled")


    # Log warnings
    for warning in warnings:
        logger.warning(f"Configuration warning: {warning}")

    # Fail on errors
    if errors:
        error_msg = "Configuration validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        logger.error(error_msg)
        if settings.is_production:
            # In production, fail fast
            sys.exit(1)


@lru_cache
def get_settings() -> Settings:
    """Cached settings instance for dependency injection."""
    return Settings()


# Global settings instance
settings = get_settings()

# Validate on import (fail fast)
_validate_startup_config(settings)
