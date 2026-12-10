"""Environment-based configuration. No secret has a usable default in production mode."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def normalize_db_url(url: str) -> str:
    """Accept plain postgresql:// URLs (v1 style) and select the psycopg3 driver for SQLAlchemy."""
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    return url


@dataclass(frozen=True)
class Settings:
    env: str = field(default_factory=lambda: os.getenv("PAYSHIELD_ENV", "development"))
    database_url: str = field(default_factory=lambda: normalize_db_url(os.getenv(
        "DATABASE_URL", "postgresql://payshield:payshield_dev_password@localhost:5432/payshield")))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    db_pool_size: int = field(default_factory=lambda: int(os.getenv("DB_POOL_SIZE", "10")))
    db_max_overflow: int = field(default_factory=lambda: int(os.getenv("DB_MAX_OVERFLOW", "20")))
    cors_origins: tuple = field(default_factory=lambda: tuple(
        o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()))

    # security
    jwt_secret: str = field(default_factory=lambda: os.getenv("JWT_SECRET", "dev-only-change-me-dev-only-change-me"))
    jwt_ttl_minutes: int = field(default_factory=lambda: int(os.getenv("JWT_TTL_MINUTES", "60")))
    rate_limit_per_minute: int = field(default_factory=lambda: int(os.getenv("RATE_LIMIT_PER_MINUTE", "600")))
    auth_rate_limit_per_minute: int = field(default_factory=lambda: int(os.getenv("AUTH_RATE_LIMIT_PER_MINUTE", "20")))
    bootstrap_admin_email: str = field(default_factory=lambda: os.getenv("BOOTSTRAP_ADMIN_EMAIL", ""))
    bootstrap_admin_password: str = field(default_factory=lambda: os.getenv("BOOTSTRAP_ADMIN_PASSWORD", ""))
    seed_demo_users: bool = field(default_factory=lambda: _bool("SEED_DEMO_USERS", False))
    allow_private_webhooks: bool = field(default_factory=lambda: _bool("ALLOW_PRIVATE_WEBHOOKS", False))
    sandbox_mode: bool = field(default_factory=lambda: _bool("SANDBOX_MODE", True))

    # payment engine
    core_binary: str = field(default_factory=lambda: os.getenv("PAYMENT_CORE_BIN", "/usr/local/bin/payment-core"))
    provider_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("PROVIDER_TIMEOUT_SECONDS", "2.0")))
    max_retries: int = field(default_factory=lambda: int(os.getenv("MAX_RETRIES", "3")))
    retry_base_seconds: float = field(default_factory=lambda: float(os.getenv("RETRY_BASE_SECONDS", "2")))
    retry_max_seconds: float = field(default_factory=lambda: float(os.getenv("RETRY_MAX_SECONDS", "60")))
    unknown_resolution_max_attempts: int = field(default_factory=lambda: int(os.getenv("UNKNOWN_RESOLUTION_MAX_ATTEMPTS", "5")))
    circuit_failure_threshold: int = field(default_factory=lambda: int(os.getenv("CIRCUIT_FAILURE_THRESHOLD", "5")))
    circuit_cooldown_seconds: float = field(default_factory=lambda: float(os.getenv("CIRCUIT_COOLDOWN_SECONDS", "30")))
    stale_payment_seconds: int = field(default_factory=lambda: int(os.getenv("STALE_PAYMENT_SECONDS", "120")))
    webhook_max_attempts: int = field(default_factory=lambda: int(os.getenv("WEBHOOK_MAX_ATTEMPTS", "6")))
    webhook_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("WEBHOOK_TIMEOUT_SECONDS", "5")))
    outbox_max_attempts: int = field(default_factory=lambda: int(os.getenv("OUTBOX_MAX_ATTEMPTS", "8")))
    approval_ttl_minutes: int = field(default_factory=lambda: int(os.getenv("APPROVAL_TTL_MINUTES", "1440")))
    celery_eager: bool = field(default_factory=lambda: _bool("CELERY_TASK_ALWAYS_EAGER", False))
    inline_processing: bool = field(default_factory=lambda: _bool("INLINE_PROCESSING", False))

    # providers: PROVIDERS_JSON can override; defaults mirror the v1 docker-compose simulators
    provider_alpha_url: str = field(default_factory=lambda: os.getenv("PROVIDER_ALPHA_URL", "http://provider-alpha:8100"))
    provider_beta_url: str = field(default_factory=lambda: os.getenv("PROVIDER_BETA_URL", "http://provider-beta:8100"))
    provider_gamma_url: str = field(default_factory=lambda: os.getenv("PROVIDER_GAMMA_URL", "http://provider-gamma:8100"))

    # AI
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", ""))
    llm_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("LLM_TIMEOUT_SECONDS", "30")))
    agent_max_iterations: int = field(default_factory=lambda: int(os.getenv("AGENT_MAX_ITERATIONS", "6")))
    langsmith_tracing: bool = field(default_factory=lambda: _bool("LANGSMITH_TRACING", False))
    langsmith_project: str = field(default_factory=lambda: os.getenv("LANGSMITH_PROJECT", "payshield-2"))

    # simulator
    sim_max_count: int = field(default_factory=lambda: int(os.getenv("SIM_MAX_COUNT", "5000")))

    @property
    def is_production(self) -> bool:
        return self.env.lower() == "production"

    def validate_for_runtime(self) -> None:
        """Fail fast on unsafe production configuration."""
        if self.is_production:
            if self.jwt_secret.startswith("dev-only") or len(self.jwt_secret) < 32:
                raise RuntimeError("JWT_SECRET must be set to a strong random value in production")
            if self.seed_demo_users:
                raise RuntimeError("SEED_DEMO_USERS must be false in production")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
