"""Application settings loaded from environment variables (12-factor)."""

from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Values published in .env.example and the defaults below; production refuses them.
LOCAL_BOOTSTRAP_API_KEY = "pdk_local_development_key_not_secret"
LOCAL_DB_PASSWORDS = ("local-read-pw", "local-write-pw", "policydesk:policydesk@")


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

    price_input_per_1m_usd: float = Field(default=0.15, ge=0.0)
    price_output_per_1m_usd: float = Field(default=0.60, ge=0.0)
    price_embed_per_1m_usd: float = Field(default=0.02, ge=0.0)

    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "http://localhost:3000"

    @field_validator("azure_openai_temperature", mode="before")
    @classmethod
    def _empty_temperature_is_unset(cls, value: object) -> object:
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
        if self.app_env == "production":
            self._refuse_public_defaults()
        return self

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
