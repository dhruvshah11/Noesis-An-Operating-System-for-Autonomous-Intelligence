"""
Centralised configuration for Noesis.

All settings flow through this module: environment variables take
precedence over `.env` files via Pydantic Settings. Nothing else in
the codebase should read ``os.environ`` directly.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _parse_cors_list(v: Any) -> list[str]:
    """Parse a CORS origin value from the environment.

    Pydantic-Settings normally tries to JSON-decode ``list[...]`` env vars
    first, which fails on plain CSV strings.  We intercept *before* that
    conversion with :class:`BeforeValidator` so both JSON and CSV (and
    already-parsed lists) are accepted.
    """
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str):
        stripped = v.strip()
        if not stripped:
            return []
        # Try JSON first so ["a","b"] literals still work; fall back to CSV.
        try:
            import json

            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except (ValueError, TypeError):
            pass
        return [origin.strip() for origin in stripped.split(",") if origin.strip()]
    return list(v) if v else []


class LLMSettings(BaseSettings):
    """Provider-agnostic LLM configuration knobs."""

    # Laptop / Jetson first: a local Ollama model is the default backend.
    # Point DEFAULT_PROVIDER at openai/anthropic/gemini/openrouter (with the
    # matching API key) to use a hosted model instead.
    default_provider: Literal["openai", "anthropic", "gemini", "ollama", "openrouter", "llamacpp"] = "ollama"
    fallback_provider: Literal["openai", "anthropic", "gemini", "ollama", "openrouter", "llamacpp"] = "ollama"
    default_model: str = "qwen2.5-coder:7b"
    temperature: Annotated[float, Field(ge=0.0, le=2.0)] = 0.2
    max_tokens: Annotated[int, Field(ge=1, le=1_000_000)] = 2048
    embedding_provider: Literal["openai", "ollama"] = "ollama"
    embedding_model: str = "nomic-embed-text"
    embedding_dimensions: Annotated[int, Field(ge=64, le=16_384)] = 768
    timeout: Annotated[float, Field(ge=1.0, le=900.0)] = 300.0
    # auto: use the model when it answers a startup probe, else heuristics.
    # on:   always register the model (calls fail loudly if it is down).
    # off:  never call a model — deterministic heuristic agents only.
    llm_mode: Literal["auto", "on", "off"] = "auto"
    # In auto mode, re-check an unavailable model every N seconds (0 = never).
    llm_reprobe_s: Annotated[float, Field(ge=0.0, le=3600.0)] = 30.0


class DatabaseSettings(BaseSettings):
    """Relational / vector / cache connection settings."""

    database_url: str = "sqlite+aiosqlite:///./data/noesis.db"
    # Redis and Qdrant are optional: nothing in the core needs them (the
    # knowledge base runs on SQL). Leave the URL unset to disable a service;
    # /health/readyz then reports it as "disabled" instead of probing it.
    qdrant_url: AnyHttpUrl | None = None
    qdrant_api_key: SecretStr | None = None
    qdrant_collection_prefix: str = "noesis"
    redis_url: str | None = None

    @field_validator("database_url")
    @classmethod
    def _validate_sqlite_path(cls, v: str) -> str:
        """Validate the SQLite DATABASE_URL *shape* only.

        We deliberately avoid side effects (e.g. ``os.makedirs``) inside a
        validator: validators must be pure.  Directory creation happens in
        :func:`noesis.database.sql.init_database` once application startup is
        confirmed — this avoids spurious ``data/`` folders being created in
        tests that construct Settings objects with throwaway URLs.
        """
        if not v:
            raise ValueError("DATABASE_URL must be a non-empty string")
        return v


_DEV_INSECURE_SECRET_DEFAULT: str = "noesis-dev-insecure-default-change-me-before-production"


class SecuritySettings(BaseSettings):
    """Authentication, authorisation, and rate-limit knobs.

    ``secret_key`` intentionally carries a throwaway default so ``import noesis``
    and pytest collection never raise ``ValidationError`` in local development
    environments.  This placeholder is **explicitly rejected** by
    :class:`Settings` ``model_validator`` for ``staging`` / ``production``
    deployments, guaranteeing no real workload ever ships with a leaked
    well-known secret.
    """

    secret_key: SecretStr = SecretStr(_DEV_INSECURE_SECRET_DEFAULT)
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: Annotated[int, Field(ge=1, le=525_600)] = 1440  # 24h
    rate_limit_per_minute: Annotated[int, Field(ge=1, le=10_000)] = 60
    claim_suites_hmac_secret: SecretStr = SecretStr("dev-only-insecure-secret-change-in-prod")
    # required: every /v1 resource route needs a bearer token.
    # disabled: single-user mode for a trusted local machine (never expose it).
    auth_mode: Literal["required", "disabled"] = "required"
    # Self-registration after the first (admin) account.
    allow_registration: bool = False
    # Optional unattended admin bootstrap (e.g. a Jetson appliance).
    admin_email: str | None = None
    admin_password: SecretStr | None = None


class ProviderCredentials(BaseSettings):
    """API credentials for each supported LLM provider.

    Each credential is optional at startup so the app can boot with a
    subset of providers. The ``LLM Provider Factory`` validates that a
    credential exists *at request time* for the selected provider.
    """

    openai_api_key: SecretStr | None = None
    openai_base_url: AnyHttpUrl | None = None
    openai_org_id: str | None = None

    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: AnyHttpUrl | None = None

    google_api_key: SecretStr | None = None

    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: AnyHttpUrl = AnyHttpUrl("https://openrouter.ai/api/v1")

    ollama_base_url: AnyHttpUrl = AnyHttpUrl("http://localhost:11434")
    ollama_model: str = "llama3.1:8b"

    llamacpp_base_url: AnyHttpUrl = AnyHttpUrl("http://localhost:8080")
    llamacpp_model: str = "llama-3"


class Settings(LLMSettings, DatabaseSettings, SecuritySettings, ProviderCredentials):
    """Root settings object — merge of every domain above."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: Literal["development", "staging", "production"] = "development"
    app_name: str = "Noesis"
    app_version: str = "0.1.0"
    app_host: str = "0.0.0.0"
    app_port: Annotated[int, Field(ge=1, le=65535)] = 8000
    debug: bool = False
    eval_root: str = "docs/eval"
    # Each run gets its own sub-directory here; agents can only touch files
    # inside it (FilesTool path-traversal guard).
    workspace_root: str = "./var/workspace"
    run_timeout_s: Annotated[float, Field(ge=10.0, le=24 * 3600.0)] = 1800.0
    # One local model on one GPU: running generations in parallel only makes
    # each slower.  Raise for hosted providers.
    max_concurrent_runs: Annotated[int, Field(ge=1, le=64)] = 1
    # How much existing code the coding agent is shown per step (characters), and the largest
    # existing file it may rewrite.  Raise both together with the model's context window.
    coding_context_chars: Annotated[int, Field(ge=2000, le=400_000)] = 8000
    coding_max_file_chars: Annotated[int, Field(ge=1000, le=200_000)] = 6000
    # Hosts a repository may be cloned from (comma-separated; "*" = any https host).
    repo_clone_hosts: str = "github.com,gitlab.com,bitbucket.org,codeberg.org"
    # Refuse clones larger than this many megabytes.
    repo_max_mb: Annotated[int, Field(ge=1, le=10_000)] = 200
    # Folders on this machine whose repositories may be attached by path (comma-separated),
    # for working without the internet: mount your projects there.  Empty = none.
    repo_local_roots: str = ""
    # Accept any local path / file:// URL (development and tests only).
    repo_allow_local: bool = False
    # How generated code is run: "auto" (best isolation the host allows), "namespaces"
    # (refuse to run it without Linux namespace isolation), "limits" or "off".
    sandbox_mode: Literal["auto", "namespaces", "limits", "off"] = "auto"
    # Agent actions a person must approve first: comma-separated ``syscall:target[:operation]``
    # rules with ``*`` wildcards, e.g. "tool_invoke:web_fetch,tool_invoke:files:delete".  Empty = off.
    approval_required: str = ""
    # No answer within this many seconds counts as a denial (kept below the tool-call timeout).
    approval_timeout_s: Annotated[float, Field(ge=1.0, le=540.0)] = 300.0

    # NB: declared as ``Any`` (not ``list[str]``) so pydantic-settings EnvSource
    # skips its automatic complex-type JSON parsing attempt, which would fail on
    # plain CSV strings like ``"http://a, http://b"``.  ``_parse_cors_list``
    # normalises the value into a ``list[str]`` afterwards.
    cors_origins: Any = Field(default_factory=lambda: ["http://localhost:3000"])

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_field(cls, v: Any) -> list[str]:
        return _parse_cors_list(v)

    @field_validator("cors_origins")
    @classmethod
    def _dedupe_and_clean_cors(cls, v: Any) -> list[str]:
        raw = _parse_cors_list(v)
        seen: set[str] = set()
        result: list[str] = []
        for origin in raw:
            if origin not in seen:
                seen.add(origin)
                result.append(origin)
        return result

    @model_validator(mode="after")
    def _debug_for_dev_only(self) -> Settings:
        if self.app_env in {"staging", "production"} and self.debug:
            raise ValueError("DEBUG must be False in staging/production environments")
        # Security guard: CORS wildcard origins cannot be combined with
        # allow_credentials=True (browsers reject this anyway, but we catch
        # it here at startup with a clear error).
        cleaned = _parse_cors_list(self.cors_origins)
        if "*" in cleaned:
            raise ValueError(
                "CORS_ORIGINS cannot include '*' when allow_credentials=True. "
                "Please enumerate exact origins (e.g. http://localhost:3000) or "
                "run behind a reverse proxy that injects credentials-safe headers."
            )
        # Security guard: refuse to boot staging/production with the built-in
        # throwaway dev secret.  Operators MUST set SECRET_KEY explicitly.
        if self.app_env in {"staging", "production"}:
            actual = self.secret_key.get_secret_value()
            if actual == _DEV_INSECURE_SECRET_DEFAULT:
                raise ValueError(
                    "SECRET_KEY must be explicitly set for staging/production "
                    "environments (the dev default is not permitted).  Use a long "
                    "random string, e.g. `python -c 'import secrets; print(secrets.token_urlsafe(64))'`."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the singleton :class:`Settings` instance (cached)."""
    return Settings()
