"""HTTP contract tests for FastAPI routes, auth, rate limiting, and error mapping."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from policydesk.api import build_app
from policydesk.auth import RateLimiter
from policydesk.db import Engines
from policydesk.errors import ConflictError, NotFoundError, ProviderError
from policydesk.log_setup import JsonFormatter
from policydesk.models import (
    AskResponse,
    Citation,
    DocumentOut,
    IngestResult,
    QueryOutcome,
    Strategy,
)
from policydesk.providers import FakeEmbedder, FakeLLMProvider
from tests.conftest import make_test_settings


def _mock_engines(*, healthy: bool = True) -> Engines:
    read = MagicMock()
    write = MagicMock()
    if healthy:
        conn = MagicMock()
        read.connect.return_value.__enter__.return_value = conn
    else:
        read.connect.side_effect = RuntimeError("db down")
    return Engines(read=read, write=write)


def test_index_and_health_endpoints() -> None:
    cfg = make_test_settings()
    app = build_app(cfg, _mock_engines(healthy=True))
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "Swanvik Property Management" in root.text

    ok = client.get("/health")
    assert ok.status_code == 200
    assert ok.json() == {"status": "ok", "provider": "fake", "automation": "on"}

    down = TestClient(build_app(cfg, _mock_engines(healthy=False))).get("/health")
    assert down.status_code == 503
    assert down.json() == {"status": "unavailable"}


def test_ask_endpoint_success_rate_limit_and_provider_error() -> None:
    cfg = make_test_settings()
    engines = _mock_engines()
    app = build_app(
        cfg,
        engines,
        embedder=FakeEmbedder(64),
        llm=FakeLLMProvider(),
        limiter=RateLimiter(limit_per_minute=2),
    )
    client = TestClient(app)

    fake_answer = AskResponse(
        request_id="req-123",
        answer="Quiet hours are 10:00 PM to 7:00 AM.",
        refused=False,
        refusal_reason=None,
        strategy=Strategy.SECTION_HYBRID,
        provider="fake",
        citations=[
            Citation(
                chunk_id=1,
                source_id="01-tenant-handbook",
                title="Tenant Handbook",
                section="Quiet Hours",
                excerpt="Quiet hours are 10:00 PM to 7:00 AM.",
                score=0.88,
            )
        ],
        latency_ms=3.5,
        tokens_in=40,
        tokens_out=12,
        cost_usd=0.0,
    )

    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", return_value=fake_answer),
    ):
        r1 = client.post("/ask", json={"question": "What are quiet hours?"})
        assert r1.status_code == 200
        assert r1.headers["X-Request-ID"] == "req-123"
        assert r1.json()["citations"][0]["source_id"] == "01-tenant-handbook"

        r2 = client.post("/ask", json={"question": "What are quiet hours?"})
        assert r2.status_code == 200

        # 3rd request within 1 minute hits 429
        r3 = client.post("/ask", json={"question": "What are quiet hours?"})
        assert r3.status_code == 429
        assert "Retry-After" in r3.headers

    # ProviderError maps to 503
    app_err = build_app(cfg, engines, limiter=RateLimiter(limit_per_minute=10))
    err_client = TestClient(app_err)
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", side_effect=ProviderError("upstream timeout")),
    ):
        r_err = err_client.post("/ask", json={"question": "What are quiet hours?"})
        assert r_err.status_code == 503
        # The provider's own detail (which can quote model output) is logged, not returned.
        assert "upstream timeout" not in r_err.json()["error"]
        assert "provider is unavailable" in r_err.json()["error"]


def test_documents_crud_auth_and_upload_validation() -> None:
    cfg = make_test_settings(max_upload_bytes=1024)
    app = build_app(cfg, _mock_engines())
    client = TestClient(app)

    now = datetime(2026, 12, 12, tzinfo=UTC)
    docs = [
        DocumentOut(
            source_id="01-tenant-handbook",
            title="Tenant Handbook",
            content_type="text/markdown",
            fixed_chunks=4,
            section_chunks=5,
            updated_at=now,
        )
    ]
    with patch("policydesk.api.Session"), patch("policydesk.api.list_documents", return_value=docs):
        res = client.get("/documents")
        assert res.status_code == 200
        assert len(res.json()["documents"]) == 1

    # Missing Bearer key -> 401
    unauth = client.post(
        "/documents",
        json={"source_id": "new-doc", "title": "New", "content": "# New\nBody"},
    )
    assert unauth.status_code == 401
    assert unauth.headers["WWW-Authenticate"] == "Bearer"

    # Authorized JSON ingest -> 200
    ingest_res = IngestResult(
        source_id="new-doc", status="created", fixed_chunks=1, section_chunks=1
    )
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
        patch("policydesk.api.ingest_document", return_value=ingest_res),
    ):
        ok = client.post(
            "/documents",
            headers={"Authorization": "Bearer valid-key"},
            json={"source_id": "new-doc", "title": "New", "content": "# New\nBody"},
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "created"

        # Multipart Markdown upload -> 200
        up = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer valid-key"},
            data={"source_id": "policy-addendum"},
            files={"file": ("addendum.md", b"# Addendum\nClause text.", "text/markdown")},
        )
        assert up.status_code == 200

        # Invalid slug -> 422
        bad_slug = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer valid-key"},
            data={"source_id": "BAD SLUG!"},
            files={"file": ("a.md", b"hello", "text/markdown")},
        )
        assert bad_slug.status_code == 422

        # Oversized file -> 422
        too_big = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer valid-key"},
            data={"source_id": "big-doc"},
            files={"file": ("big.md", b"x" * 2048, "text/markdown")},
        )
        assert too_big.status_code == 422

        # Invalid PDF -> 422
        bad_pdf = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer valid-key"},
            data={"source_id": "bad-pdf"},
            files={"file": ("scan.pdf", b"not-pdf", "application/pdf")},
        )
        assert bad_pdf.status_code == 422

    # DELETE 204, 404, 409
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
        patch("policydesk.api.delete_document", return_value=None),
    ):
        d_ok = client.delete("/documents/new-doc", headers={"Authorization": "Bearer valid-key"})
        assert d_ok.status_code == 204

    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
        patch("policydesk.api.delete_document", side_effect=NotFoundError("missing")),
    ):
        d_404 = client.delete("/documents/nope", headers={"Authorization": "Bearer valid-key"})
        assert d_404.status_code == 404

    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
        patch("policydesk.api.delete_document", side_effect=ConflictError("conflict")),
    ):
        d_409 = client.delete("/documents/busy", headers={"Authorization": "Bearer valid-key"})
        assert d_409.status_code == 409


def test_ask_provider_failure_logs_error_row_and_returns_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class DownEmbedder:
        name = "azure"

        def embed(self, texts: list[str]) -> None:
            raise ProviderError("provider unavailable after 3 attempts: HTTP 503")

    cfg = make_test_settings()
    app = build_app(cfg, _mock_engines(), embedder=DownEmbedder(), llm=FakeLLMProvider())  # type: ignore[arg-type]
    client = TestClient(app)
    with patch("policydesk.api.Session"), patch("policydesk.api.write_query_log") as log:
        res = client.post("/ask", json={"question": "What are quiet hours?"})
    assert res.status_code == 503
    body = res.json()
    assert body["request_id"]
    assert log.call_count == 1
    assert log.call_args.kwargs["outcome"] == QueryOutcome.ERROR
    assert log.call_args.kwargs["request_id"] == body["request_id"]
    # The failure alert in infra/main.tf searches the log for this text.
    lines = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    alert = Path("infra/main.tf").read_text(encoding="utf-8")
    assert '"message": "provider error' in lines
    assert '"message": "provider error' in alert


def test_ask_success_logs_outcome_after_answer() -> None:
    cfg = make_test_settings()
    app = build_app(cfg, _mock_engines(), embedder=FakeEmbedder(64), llm=FakeLLMProvider())
    client = TestClient(app)
    refused = AskResponse(
        request_id="req-9",
        answer="no",
        refused=True,
        refusal_reason="low_relevance",
        strategy=Strategy.SECTION_HYBRID,
        provider="fake",
        citations=[],
        latency_ms=1.0,
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
    )
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", return_value=refused) as ask,
        patch("policydesk.api.write_query_log") as log,
    ):
        res = client.post("/ask", json={"question": "Mortgage pre-approval?"})
    assert res.status_code == 200
    assert ask.call_args.kwargs["record_log"] is False
    assert log.call_args.kwargs["outcome"] == QueryOutcome.REFUSED


def test_upload_file_part_read_is_bounded() -> None:
    from starlette.datastructures import UploadFile

    cfg = make_test_settings(max_upload_bytes=1024)
    client = TestClient(build_app(cfg, _mock_engines()))
    sizes: list[int] = []
    original = UploadFile.read

    async def recording_read(self: UploadFile, size: int = -1) -> bytes:
        sizes.append(size)
        return await original(self, size)

    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="local-admin"),
        patch.object(UploadFile, "read", recording_read),
    ):
        res = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer k"},
            data={"source_id": "big-doc"},
            files={"file": ("big.md", b"x" * 4096, "text/markdown")},
        )
    assert res.status_code == 422
    assert "byte limit" in res.json()["error"]
    assert sizes == [1025]


def test_rate_limit_keys_on_proxy_appended_client_ip() -> None:
    cfg = make_test_settings(rate_limit_per_minute=1, trusted_proxy_hops=1)
    app = build_app(cfg, _mock_engines(), embedder=FakeEmbedder(64), llm=FakeLLMProvider())
    client = TestClient(app)
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", return_value=_sample_response()),
        patch("policydesk.api.write_query_log"),
    ):

        def ask(xff: str) -> int:
            res = client.post(
                "/ask", json={"question": "Quiet hours?"}, headers={"X-Forwarded-For": xff}
            )
            return res.status_code

        assert ask("203.0.113.7") == 200
        # A spoofed left-most entry does not dodge the limit: the proxy appended the real IP.
        assert ask("198.51.100.99, 203.0.113.7") == 429
        # A different real client behind the same ingress has its own bucket.
        assert ask("203.0.113.8") == 200


def test_forwarded_header_ignored_without_trusted_proxy() -> None:
    cfg = make_test_settings(rate_limit_per_minute=1)
    app = build_app(cfg, _mock_engines(), embedder=FakeEmbedder(64), llm=FakeLLMProvider())
    client = TestClient(app)
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", return_value=_sample_response()),
        patch("policydesk.api.write_query_log"),
    ):
        first = client.post(
            "/ask", json={"question": "Quiet hours?"}, headers={"X-Forwarded-For": "203.0.113.1"}
        )
        second = client.post(
            "/ask", json={"question": "Quiet hours?"}, headers={"X-Forwarded-For": "203.0.113.2"}
        )
    assert first.status_code == 200
    assert second.status_code == 429


def _sample_response() -> AskResponse:
    return AskResponse(
        request_id="req-rl",
        answer="Quiet hours are 10:00 PM to 7:00 AM.",
        refused=True,
        refusal_reason="low_relevance",
        strategy=Strategy.SECTION_HYBRID,
        provider="fake",
        citations=[],
        latency_ms=1.0,
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
    )


def test_oversized_request_body_rejected_before_parsing() -> None:
    cfg = make_test_settings(max_upload_bytes=1024)
    client = TestClient(build_app(cfg, _mock_engines()))
    big = b"x" * (1024 + 70_000)

    declared = client.post(
        "/documents/upload",
        headers={"Authorization": "Bearer k"},
        data={"source_id": "big-doc"},
        files={"file": ("big.md", big, "text/markdown")},
    )
    assert declared.status_code == 413

    def chunks() -> Iterator[bytes]:
        for _ in range(80):
            yield b"y" * 1024

    streamed = client.post(
        "/documents", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert streamed.status_code == 413


def test_upload_checks_api_key_before_validating_the_file() -> None:
    cfg = make_test_settings(max_upload_bytes=1024)
    client = TestClient(build_app(cfg, _mock_engines()))
    res = client.post(
        "/documents/upload",
        data={"source_id": "big-doc"},
        files={"file": ("big.md", b"x" * 4096, "text/markdown")},
    )
    assert res.status_code == 401


def test_upload_rejects_source_id_longer_than_column() -> None:
    cfg = make_test_settings()
    client = TestClient(build_app(cfg, _mock_engines()))
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
    ):
        res = client.post(
            "/documents/upload",
            headers={"Authorization": "Bearer k"},
            data={"source_id": "a" * 129},
            files={"file": ("doc.md", b"# Doc\n\nText.", "text/markdown")},
        )
    assert res.status_code == 422


def test_json_ingest_checks_api_key_before_validating_the_body() -> None:
    client = TestClient(build_app(make_test_settings(), _mock_engines()))
    res = client.post("/documents", json={"not": "a document"})
    assert res.status_code == 401
    assert "detail" not in res.json()  # no request-schema description for anonymous callers


def test_ingest_race_on_new_source_id_maps_to_409() -> None:
    client = TestClient(build_app(make_test_settings(), _mock_engines()))
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.verify_api_key", return_value="admin"),
        patch(
            "policydesk.api.ingest_document",
            side_effect=ConflictError("document 'new-doc' is being ingested by another request"),
        ),
    ):
        res = client.post(
            "/documents",
            headers={"Authorization": "Bearer k"},
            json={"source_id": "new-doc", "title": "New", "content": "# New\nBody"},
        )
    assert res.status_code == 409


def test_upload_without_key_gets_401_even_when_form_fields_are_missing() -> None:
    client = TestClient(build_app(make_test_settings(), _mock_engines()))
    res = client.post("/documents/upload", data={"source_id": "doc"})
    assert res.status_code == 401
    assert "detail" not in res.json()


def test_kill_switch_stops_answers_but_not_reads() -> None:
    cfg = make_test_settings().model_copy(update={"automation_paused": True})
    llm = MagicMock()
    llm.name = "fake"
    client = TestClient(build_app(cfg, _mock_engines(), embedder=FakeEmbedder(64), llm=llm))

    assert client.get("/health").json()["automation"] == "paused"
    res = client.post("/ask", json={"question": "Can I keep a cat?"})
    assert res.status_code == 503
    assert "paused" in res.json()["error"]
    assert not llm.method_calls
    assert client.get("/").status_code == 200


def test_daily_limit_stops_every_caller_and_paused_calls_do_not_count() -> None:
    def client_for(**overrides: object) -> TestClient:
        cfg = make_test_settings(daily_question_limit=2, trusted_proxy_hops=1, **overrides)
        return TestClient(
            build_app(cfg, _mock_engines(), embedder=FakeEmbedder(64), llm=FakeLLMProvider())
        )

    def ask(client: TestClient, ip: str) -> httpx.Response:
        return client.post("/ask", json={"question": "Quiet?"}, headers={"X-Forwarded-For": ip})

    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.answer_question", return_value=_sample_response()) as answer,
        patch("policydesk.api.write_query_log"),
    ):
        client = client_for()
        assert [ask(client, f"203.0.113.{i}").status_code for i in (1, 2)] == [200, 200]
        full = ask(client, "203.0.113.3")
        assert full.status_code == 429
        assert full.json()["code"] == "daily_limit"
        assert 0 < int(full.headers["Retry-After"]) <= 86_400
        assert answer.call_count == 2

        # A caller stopped by its own limit must not use up everyone's day.
        client = client_for(rate_limit_per_minute=1)
        assert [ask(client, "203.0.113.1").status_code for _ in range(4)] == [200, 429, 429, 429]
        assert ask(client, "203.0.113.2").status_code == 200

    paused = client_for(automation_paused=True)
    codes = [ask(paused, f"203.0.113.{i}").json()["code"] for i in range(4)]
    assert codes == ["paused"] * 4
