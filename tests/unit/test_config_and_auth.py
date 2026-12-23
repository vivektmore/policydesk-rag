"""Unit tests for Settings validation, API key helpers, and RateLimiter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from policydesk.auth import DailyLimit, RateLimiter, generate_key, hash_key, parse_bearer
from policydesk.config import Settings
from tests.conftest import make_test_settings


def test_settings_azure_requires_endpoint_and_key() -> None:
    with pytest.raises(ValidationError, match="AZURE_OPENAI_ENDPOINT"):
        make_test_settings(provider="azure", azure_openai_endpoint="", azure_openai_api_key=None)
    with pytest.raises(ValidationError, match="AZURE_OPENAI_API_KEY"):
        make_test_settings(
            provider="azure",
            azure_openai_endpoint="https://example.openai.azure.com",
            azure_openai_api_key=None,
        )
    ok = make_test_settings(
        provider="azure",
        azure_openai_endpoint="https://example.openai.azure.com",
        azure_openai_api_key=SecretStr("secret-key"),
    )
    assert ok.provider == "azure"


def test_settings_rejects_hybrid_floor_above_vector_threshold() -> None:
    with pytest.raises(ValidationError, match="MIN_HYBRID_VECTOR_FLOOR"):
        make_test_settings(min_vector_similarity=0.3, min_hybrid_vector_floor=0.4)


def test_settings_defaults() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.provider == "fake"
    assert cfg.embedding_dimensions == 1536


def test_production_refuses_local_defaults() -> None:
    # The read/write URLs default to the local passwords, so production must set real ones.
    with pytest.raises(ValidationError, match="DATABASE_URL_READ"):
        Settings(_env_file=None, app_env="production")  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="BOOTSTRAP_API_KEY"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            app_env="production",
            database_url_read=SecretStr("postgresql+psycopg://r:real-pw@db/policydesk"),
            database_url_write=SecretStr("postgresql+psycopg://w:real-pw@db/policydesk"),
            bootstrap_api_key=SecretStr("pdk_local_development_key_not_secret"),
        )


def test_production_starts_with_real_values() -> None:
    cfg = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="production",
        database_url_read=SecretStr("postgresql+psycopg://r:real-pw@db/policydesk"),
        database_url_write=SecretStr("postgresql+psycopg://w:real-pw@db/policydesk"),
        bootstrap_api_key=SecretStr("k" * 40),
    )
    assert cfg.app_env == "production"


def test_api_key_helpers() -> None:
    key = generate_key()
    assert key.startswith("pdk_")
    assert len(hash_key(key)) == 64
    assert hash_key(key) == hash_key(key)

    assert parse_bearer(None) is None
    assert parse_bearer("Basic abc") is None
    assert parse_bearer("Bearer   ") is None
    assert parse_bearer("Bearer tok123") == "tok123"
    assert parse_bearer("bearer tok123") == "tok123"


def test_rate_limiter_window_and_retry_after() -> None:
    limiter = RateLimiter(limit_per_minute=2)
    assert limiter.allow("1.2.3.4", now=100.0) is True
    assert limiter.allow("1.2.3.4", now=110.0) is True
    assert limiter.allow("1.2.3.4", now=120.0) is False
    assert limiter.retry_after("1.2.3.4", now=120.0) == 40
    assert limiter.retry_after("unknown-ip", now=120.0) == 60
    # After 60 seconds the window resets
    assert limiter.allow("1.2.3.4", now=161.0) is True


def test_rate_limiter_is_thread_safe() -> None:
    import threading

    limiter = RateLimiter(limit_per_minute=100)
    allowed: list[bool] = []
    lock = threading.Lock()

    def hammer() -> None:
        for _ in range(50):
            ok = limiter.allow("same-client", 1.0)
            with lock:
                allowed.append(ok)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 100


def test_settings_reject_dimensions_the_hnsw_index_cannot_hold() -> None:
    with pytest.raises(ValidationError, match="embedding_dimensions"):
        make_test_settings(embedding_dimensions=3072)
    assert make_test_settings(embedding_dimensions=2000).embedding_dimensions == 2000


def test_empty_temperature_env_means_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_TEMPERATURE", "")
    assert make_test_settings().azure_openai_temperature is None
    monkeypatch.setenv("AZURE_OPENAI_TEMPERATURE", "0.5")
    assert make_test_settings().azure_openai_temperature == 0.5


def test_chat_sites_are_off_by_default_and_read_as_a_comma_separated_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings(_env_file=None).chat_allowed_sites == ()  # type: ignore[call-arg]
    monkeypatch.setenv(
        "CHAT_ALLOWED_SITES", " https://www.Example.com/ ,https://shop.example.com:8443, "
    )
    cfg = Settings(_env_file=None)  # type: ignore[call-arg]
    assert cfg.chat_allowed_sites == ("https://www.example.com", "https://shop.example.com:8443")


@pytest.mark.parametrize(
    "site",
    [
        "https://*.example.com",
        "*",
        "https://example.com/page",
        "https://user@example.com",
        "http://example.com",
        "example.com",
        "https://example.com; script-src *",
        "https://example.com https://other.example.com",
        "https://example.com\nx",
        "https://example.com:99999",
        "https://",
    ],
)
def test_chat_site_must_be_one_exact_https_address(site: str) -> None:
    with pytest.raises(ValidationError, match="CHAT_ALLOWED_SITES"):
        make_test_settings(chat_allowed_sites=(site,))


def test_plain_http_chat_site_only_for_this_computer_and_only_locally() -> None:
    local = make_test_settings(chat_allowed_sites=("http://localhost:8000", "http://127.0.0.1"))
    assert local.chat_allowed_sites == ("http://localhost:8000", "http://127.0.0.1")
    with pytest.raises(ValidationError, match="CHAT_ALLOWED_SITES"):
        make_test_settings(
            chat_allowed_sites=("http://localhost:8000",),
            app_env="production",
            database_url_read=SecretStr("postgresql+psycopg://r:real-pw@db/policydesk"),
            database_url_write=SecretStr("postgresql+psycopg://w:real-pw@db/policydesk"),
        )


def test_daily_limit_counts_all_callers_and_restarts_at_midnight_utc() -> None:
    limit = DailyLimit(2)
    late = datetime(2026, 12, 23, 23, 59, 0, tzinfo=UTC)
    assert limit.allow(late)
    assert limit.allow(late)
    assert not limit.allow(late)
    assert limit.retry_after(late) == 60
    assert limit.allow(late + timedelta(minutes=1))


def test_empty_output_cap_means_no_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None).llm_max_output_tokens == 800  # type: ignore[call-arg]
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "")
    assert Settings(_env_file=None).llm_max_output_tokens is None  # type: ignore[call-arg]


def test_chat_site_port_takes_plain_digits_only() -> None:
    with pytest.raises(ValidationError, match="CHAT_ALLOWED_SITES"):
        make_test_settings(chat_allowed_sites=("https://example.com:\u0661\u0662",))
