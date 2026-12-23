"""Unit tests for PII and secret log redaction."""

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from policydesk.log_setup import (
    JsonFormatter,
    RedactingFilter,
    configure_logging,
    redact_fields,
    redact_text,
)


def _sample_prefixed(prefix: str, tag: str) -> str:
    return "_".join((prefix, "unit", tag))


def _sample_value(tag: str) -> str:
    return "-".join(("unit", "sample", tag))


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    root_handlers = list(root.handlers)
    root_level = root.level
    uv_loggers = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
    uv_filters = {logger.name: list(logger.filters) for logger in uv_loggers}
    yield
    root.handlers[:] = root_handlers
    root.setLevel(root_level)
    for logger in uv_loggers:
        logger.filters[:] = uv_filters[logger.name]


def test_redact_text_strips_query_strings_secrets_and_pii() -> None:
    query_val = _sample_value("query")
    bearer_val = _sample_value("bearer")
    header_val = _sample_value("apikey")
    pdk_cred = _sample_prefixed("pdk", "one")
    adk_cred = _sample_prefixed("adk", "one")
    header_pair = ": ".join(("X-Api-Key", header_val))
    raw = (
        f'127.0.0.1:8000 - "POST /ask?token={query_val}&email=tenant@example.com HTTP/1.1" 200 '
        f"Authorization: Bearer {bearer_val} {header_pair} {pdk_cred} {adk_cred} "
        "jane.doe@example.com +12125550142 555-0199 01-tenant-handbook 2026-12-19"
    )
    scrubbed = redact_text(raw)
    assert query_val not in scrubbed
    assert bearer_val not in scrubbed
    assert header_val not in scrubbed
    assert pdk_cred not in scrubbed
    assert adk_cred not in scrubbed
    assert "tenant@example.com" not in scrubbed
    assert "jane.doe@example.com" not in scrubbed
    assert "+12125550142" not in scrubbed
    assert "555-0199" not in scrubbed
    assert "POST /ask HTTP/1.1" in scrubbed
    assert "127.0.0.1:8000" in scrubbed
    assert "01-tenant-handbook" in scrubbed
    assert "2026-12-19" in scrubbed


def test_redact_fields_masks_sensitive_keys_and_nested_values() -> None:
    bearer_val = _sample_value("alpha")
    scrubbed = redact_fields(
        {
            "email": "tenant@example.com",
            "phone": "+12125550142",
            "question": "My unit 4B lease mentions my email bob@example.com",
            "authorization": f"Bearer {bearer_val}",
            "request_id": "req-42",
            "strategy": "section-hybrid",
            "latency_ms": 14.2,
            "nested": {"note": "Call 555-0142", "items": ("alice@example.com", 3)},
        }
    )
    assert scrubbed == {
        "email": "[REDACTED]",
        "phone": "[REDACTED]",
        "question": "[REDACTED]",
        "authorization": "[REDACTED]",
        "request_id": "req-42",
        "strategy": "section-hybrid",
        "latency_ms": 14.2,
        "nested": {
            "note": "Call [REDACTED_PHONE]",
            "items": ["[REDACTED_EMAIL]", 3],
        },
    }


@pytest.mark.usefixtures("restore_logging")
def test_configure_logging_redacts_json_output_uvicorn_and_exceptions() -> None:
    configure_logging("INFO")
    configure_logging("INFO")

    root_handler = logging.getLogger().handlers[0]
    assert isinstance(root_handler, logging.StreamHandler)
    assert isinstance(root_handler.formatter, JsonFormatter)
    stream = io.StringIO()
    root_handler.setStream(stream)

    query_val = _sample_value("gamma")
    err_cred = _sample_prefixed("pdk", "two")
    field_cred = _sample_prefixed("pdk", "three")

    uv_access = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, RedactingFilter) for f in uv_access.filters) == 1
    uv_access.info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:8000",
        "POST",
        f"/documents?api_key={query_val}",
        "1.1",
        200,
    )

    app_logger = logging.getLogger("policydesk.api")
    try:
        raise RuntimeError(f"query failed for tenant@example.com using {err_cred}")
    except RuntimeError:
        app_logger.exception(
            "ask failed",
            extra={
                "fields": {
                    "request_id": "req-7",
                    "api_key": field_cred,
                    "question": "What is my deposit?",
                }
            },
        )

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(lines) == 2

    access_line = lines[0]
    assert access_line["message"] == '127.0.0.1:8000 - "POST /documents HTTP/1.1" 200'
    assert query_val not in access_line["message"]

    error_line = lines[1]
    assert error_line["request_id"] == "req-7"
    assert error_line["api_key"] == "[REDACTED]"
    assert error_line["question"] == "[REDACTED]"
    assert "tenant@example.com" not in str(error_line["exception"])
    assert err_cred not in str(error_line["exception"])
    assert field_cred not in json.dumps(error_line)


def test_an_error_line_matches_the_failure_alert() -> None:
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, "broken", None, None)
    text = '"level": "ERROR"'
    assert text in JsonFormatter().format(record)
    assert text in Path("infra/main.tf").read_text(encoding="utf-8")
