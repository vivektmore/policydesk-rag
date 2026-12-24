"""Application settings loaded from environment variables (12-factor)."""

import re
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Values published in .env.example and the defaults below; production refuses them.
LOCAL_BOOTSTRAP_API_KEY = "pdk_local_development_key_not_secret"
LOCAL_DB_PASSWORDS = ("local-read-pw", "local-write-pw", "policydesk:policydesk@")

# One exact web address, scheme and host with an optional port. These values go into a
# security header, so nothing else (paths, wildcards, spaces, semicolons) may pass.
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HTTPS_SITE_RE = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*(?::(?P<port>[0-9]{{1,5}}))?")
_LOCAL_SITE_RE = re.compile(r"http://(?:localhost|127\.0\.0\.1)(?::(?P<port>[0-9]{1,5}))?")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["local", "production"] = "local"
    provider: Literal["fake", "ollama", "azure"] = "fake"
    # pgvector's HNSW index supports at most 2000 dimensions.
    embedding_dimensions: int = Field(default=1536, ge=64, le=2000)

    host: str = "0.0.0.0"  # noqa: S104
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    rate_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    # Questions a day across every caller of /ask and the chat, so strangers can't run up a bill.
    daily_question_limit: int = Field(default=500, ge=1, le=1_000_000)
    # Websites that may show the chat window, comma-separated. Empty turns the chat off.
    chat_allowed_sites: Annotated[tuple[str, ...], NoDecode] = ()
    chat_rate_limit_per_minute: int = Field(default=10, ge=1, le=10000)
    # Kill switch: true stops /ask from calling the model, without a redeploy.
    automation_paused: bool = False
    # Reverse proxies in front of the app that append to X-Forwarded-For (Azure Container Apps
    # ingress = 1). 0 ignores the header, so a client cannot spoof its rate-limit key.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    max_upload_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)

    retrieval_top_k: int = Field(default=5, ge=1, le=20)
    # Tuned for Azure OpenAI text-embedding-3-small on the bundled corpus (2026-12-14):
    # off-topic questions top out at 0.23 and the lowest answerable question scores 0.38.
    # The hybrid floor sits above 0.23 so a stray keyword match can't pass an off-topic query.
    min_vector_similarity: float = Field(default=0.30, ge=0.0, le=1.0)
    min_hybrid_vector_floor: float = Field(default=0.28, ge=0.0, le=1.0)
    rrf_k: int = Field(default=60, ge=1, le=200)

    database_url_read: SecretStr = Field(
        default=SecretStr(
            "postgresql+psycopg://policydesk_app_read:local-read-pw@localhost:5432/policydesk"
        )
    )
    database_url_write: SecretStr = Field(
        default=SecretStr(
            "postgresql+psycopg://policydesk_app_write:local-write-pw@localhost:5432/policydesk"
        )
    )
    database_url_admin: SecretStr | None = None
    db_wait_timeout_seconds: int = Field(default=60, ge=1, le=300)

    bootstrap_api_key: SecretStr | None = None
    bootstrap_api_key_name: str = "local-admin"

    azure_openai_endpoint: str = ""
    azure_openai_api_key: SecretStr | None = None
    azure_openai_api_version: str = "2024-10-21"
    azure_openai_chat_deployment: str = "gpt-4o-mini"
    azure_openai_embed_deployment: str = "text-embedding-3-small"
    # Some newer models refuse any temperature but their own; set it empty to send none.
    azure_openai_temperature: float | None = Field(default=0.0, ge=0.0, le=2.0)

    ollama_base_url: str = "http://ollama:11434"
    ollama_chat_model: str = "llama3.2:3b"
    ollama_embed_model: str = "nomic-embed-text"

    llm_timeout_seconds: float = Field(default=25.0, ge=1.0, le=120.0)
    llm_max_retries: int = Field(default=3, ge=1, le=6)
    # Total time one provider call may take across all retries (spec §8), so an outage
    # fails fast instead of holding a worker thread for attempts x timeout.
    llm_total_budget_seconds: float = Field(default=40.0, ge=1.0, le=300.0)

    # Longest answer the model may write. Reasoning models count their hidden thinking too, so
    # they need a higher value; set it empty to send no limit.
    llm_max_output_tokens: int | None = Field(default=800, ge=16, le=100_000)

    price_input_per_1m_usd: float = Field(default=0.15, ge=0.0)
    price_output_per_1m_usd: float = Field(default=0.60, ge=0.0)
    price_embed_per_1m_usd: float = Field(default=0.02, ge=0.0)

    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "http://localhost:3000"

    @field_validator("chat_allowed_sites", mode="before")
    @classmethod
    def _split_sites(cls, value: object) -> object:
        parts = value.split(",") if isinstance(value, str) else value
        if not isinstance(parts, list | tuple):
            return value
        cleaned = (str(p).strip(" ").removesuffix("/").lower() for p in parts)
        return tuple(p for p in cleaned if p)

    @field_validator("azure_openai_temperature", "llm_max_output_tokens", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def _validate_provider_config(self) -> "Settings":
        if self.provider == "azure":
            if not self.azure_openai_endpoint.strip():
                raise ValueError("AZURE_OPENAI_ENDPOINT is required when PROVIDER=azure")
            if (
                self.azure_openai_api_key is None
                or not self.azure_openai_api_key.get_secret_value()
            ):
                raise ValueError("AZURE_OPENAI_API_KEY is required when PROVIDER=azure")
        if self.min_hybrid_vector_floor > self.min_vector_similarity:
            raise ValueError("MIN_HYBRID_VECTOR_FLOOR must be <= MIN_VECTOR_SIMILARITY")
        for site in self.chat_allowed_sites:
            self._check_chat_site(site)
        if self.app_env == "production":
            self._refuse_public_defaults()
        return self

    def _check_chat_site(self, site: str) -> None:
        match = _HTTPS_SITE_RE.fullmatch(site)
        if match is None and self.app_env == "local":
            match = _LOCAL_SITE_RE.fullmatch(site)
        if match is None or int(match["port"] or 0) > 65535:
            raise ValueError(
                f"CHAT_ALLOWED_SITES: {site!r} must be one exact address such as "
                "https://www.example.com (no path or wildcard; accented names in their xn-- "
                "form; http only for localhost with APP_ENV=local)"
            )

    def _refuse_public_defaults(self) -> None:
        problems: list[str] = []
        key = self.bootstrap_api_key.get_secret_value() if self.bootstrap_api_key else ""
        if key == LOCAL_BOOTSTRAP_API_KEY:
            problems.append("BOOTSTRAP_API_KEY still holds the value from .env.example")
        for name, url in (
            ("DATABASE_URL_READ", self.database_url_read),
            ("DATABASE_URL_WRITE", self.database_url_write),
            ("DATABASE_URL_ADMIN", self.database_url_admin),
        ):
            if url is not None and any(pw in url.get_secret_value() for pw in LOCAL_DB_PASSWORDS):
                problems.append(f"{name} still uses a local password from .env.example")
        if problems:
            raise ValueError("APP_ENV=production: " + "; ".join(problems))


def load_settings() -> Settings:
    """Validate and return settings from environment variables."""
    return Settings()
