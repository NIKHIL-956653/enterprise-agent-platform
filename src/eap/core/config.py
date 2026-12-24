"""
Settings - one object, read once from the environment / .env.

pydantic-settings validates types at startup, so a bad DATABASE_URL fails loudly at boot
instead of at the first request. Nothing else in the codebase reads os.environ directly.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"
    app_name: str = "eap"
    log_level: str = "INFO"

    database_url: PostgresDsn = Field(default="postgresql+asyncpg://eap:eap@localhost:5432/eap")
    redis_url: RedisDsn = Field(default="redis://localhost:6379/0")

    # The RUNNING APP connects as a restricted role that owns no tables, so every RLS
    # policy applies to it. database_url stays the owner, used by migrations and seeds.
    # Superusers bypass RLS entirely - if the app used database_url, isolation would be
    # switched off in production while every isolation test still passed.
    app_database_url: PostgresDsn | None = None
    # Auth (M1). The default is a dev placeholder; production must override it.
    jwt_secret: str = "dev-only-insecure-secret-replace-in-every-real-environment"
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 30

    # Agents (M2). v1 runs synchronously, so this is also the request's worst case. When
    # M4 moves runs onto a Redis queue this becomes the worker's budget instead.
    agent_run_timeout_seconds: int = 60

    # Temporal (EAP-43). Dev runs the auto-setup container from docker-compose; production
    # points this at a real cluster or Temporal Cloud. The task queue name is an API
    # contract between the worker and whoever enqueues - change it and runs silently stop
    # being picked up, so it lives here, not inline.
    temporal_address: str = "localhost:7233"
    temporal_task_queue: str = "eap-agent-runs"

    # CORS (EAP-51, for the M5 admin UI). Browsers block a cross-origin fetch unless the
    # API names the caller's origin, so the Vite dev server must be listed here. JSON list
    # in env: CORS_ALLOW_ORIGINS=["https://app.example.com"]. The token travels in the
    # Authorization header, never a cookie, so credentialed CORS stays off.
    cors_allow_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )

    # Rate limiting (M4). Per tenant, per minute, on the run endpoint. 0 disables it.
    # Per-tenant overrides belong on the tenant row later; one global default is enough
    # while every tenant is a demo tenant.
    rate_limit_runs_per_minute: int = 60
    # Document ingest (EAP-69): per tenant, per minute. Each call is an embedding bill, and
    # the daily token budget covers runs only. 60 is one a second sustained - the PDF script
    # posts about one every two seconds, so a whole course library fits under it.
    rate_limit_documents_per_minute: int = 60
    # Login (EAP-69). Per (tenant, email): a targeted guess gets ten argon2 verifications a
    # minute. Per source IP: looser, because a college sits behind one NAT; it exists to stop
    # one password being sprayed across every account from one place. 0 disables either.
    rate_limit_login_per_account_per_minute: int = 10
    rate_limit_login_per_ip_per_minute: int = 300

    # Daily token budget (EAP-64). The budget itself is per tenant, on the tenants row
    # (daily_token_budget); this names the day. Spend is counted per calendar day in this
    # zone, because "today" is a question about where the users are, not where the server
    # is - a UTC midnight would reset the pilot's budget at 05:30 in the afternoon class.
    token_budget_timezone: str = "Asia/Kolkata"

    # LLM APIs (used from M2)
    google_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    llm_timeout_seconds: int = 30
    # EAP-45 resilience. Retry absorbs one dropped delivery; the breaker absorbs a down
    # provider. Both are per worker process - the global version needs shared state.
    llm_retry_attempts: int = 3
    llm_retry_base_delay_ms: int = 200
    breaker_failure_threshold: int = 5
    breaker_cooldown_seconds: int = 30
    # One tenant's queued backlog executes this many at a time per worker, so a burst from
    # one customer cannot occupy every stove.
    tenant_max_concurrent_runs: int = 4
    worker_max_concurrent_activities: int = 20

    # EAP-50 provider selection. Completions switch per deployment; embeddings stay
    # Gemini regardless of this setting - Anthropic has no embeddings API.
    llm_provider: Literal["gemini", "anthropic"] = "gemini"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5"
    # EAP-77: the model that grades answers in `run_eval.py --judge`. Deliberately a stronger
    # model than anthropic_model - a model grading its own answers shares its blind spots.
    # Only the eval script reads this; no request path does.
    eval_judge_model: str = "claude-sonnet-5-6"
    # EAP-47: where per-tenant secrets live. "env" reads TENANT_<SLUG>_<NAME> from the
    # process environment and the .env file. Vault would be a new branch, not a rewrite.
    secret_backend: Literal["env"] = "env"
    # Embeddings (M3). embedding_dimensions is written into the vector(N) column by
    # migration 0007 — changing it later is a migration AND a re-embed of every chunk, so
    # the column and the client read one value instead of agreeing by hand.
    embedding_model: str = "gemini-embedding-001"
    embedding_dimensions: int = 768
    # Which service turns text into vectors. "gemini" is the hosted default; "ollama" is a
    # local server with no quota, for re-embedding a corpus many times (EAP-49, EAP-81).
    # Vectors from the two are not comparable, so switching means re-ingesting everything.
    embedding_provider: Literal["gemini", "ollama"] = "gemini"
    ollama_base_url: str = "http://localhost:11434"
    ollama_embedding_model: str = "nomic-embed-text"
    # One HTTP call per chunk makes ingesting a document feel broken. Batch — but not
    # unboundedly, since a huge request is one timeout away from losing all of it.
    embedding_batch_size: int = 100

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    @model_validator(mode="after")
    def _check_secrets(self) -> "Settings":
        # HS256 signs with the raw secret, so a short one is brute-forceable offline from a
        # single captured token - and whoever cracks it can mint a token for any tenant.
        if len(self.jwt_secret.encode()) < 32:
            raise ValueError("jwt_secret must be at least 32 bytes")
        if self.is_prod and self.jwt_secret.startswith("dev-only"):
            raise ValueError("jwt_secret must be set explicitly in production")
        if self.is_prod and not self.google_api_key:
            raise ValueError("google_api_key must be set in production")
        if self.is_prod and any("localhost" in o or "127.0.0.1" in o for o in self.cors_allow_origins):
            # The default exists for dev boxes. Shipped to production it would let any
            # localhost page a user visits call the API with that user's token.
            raise ValueError("cors_allow_origins must be set explicitly in production")
        return self


@lru_cache
def get_settings() -> Settings:
    """Cached so every request shares one parsed Settings; tests clear the cache to override."""
    return Settings()
