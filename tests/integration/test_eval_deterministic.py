"""Deterministic 40-question evaluation through real Postgres (pgvector + tsvector)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from policydesk.api import build_app
from policydesk.config import Settings
from policydesk.db import Engines, QueryLog
from policydesk.errors import ProviderError
from policydesk.eval_runner import evaluate_strategy, load_eval_dataset
from policydesk.models import QueryOutcome, Strategy
from policydesk.providers import EmbedResult, FakeEmbedder, FakeLLMProvider
from policydesk.tracing import Tracer
from tests.conftest import EVAL_DATASET_PATH

pytestmark = pytest.mark.postgres
_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def test_deterministic_40_question_eval_through_postgres(
    seeded_corpus: tuple[Settings, Engines],
) -> None:
    cfg, engines = seeded_corpus
    settings = cfg.model_copy(
        update={"min_vector_similarity": 0.20, "min_hybrid_vector_floor": 0.14}
    )
    dataset = load_eval_dataset(EVAL_DATASET_PATH)
    embedder = FakeEmbedder(settings.embedding_dimensions)

    results = {}
    with Session(engines.read) as session:
        for strategy in (Strategy.FIXED_VECTOR, Strategy.SECTION_VECTOR, Strategy.SECTION_HYBRID):
            summary = evaluate_strategy(
                session,
                dataset,
                strategy=strategy,
                settings=settings,
                embedder=embedder,
                llm=FakeLLMProvider(),
                tracer=Tracer(settings),
            )
            results[strategy] = summary
            assert summary.total_questions == 40
            assert summary.invalid_citation_rate == 0.0
            assert summary.avg_cost_usd == 0.0

    hybrid = results[Strategy.SECTION_HYBRID]
    fixed = results[Strategy.FIXED_VECTOR]
    assert hybrid.retrieval_recall_at_k >= fixed.retrieval_recall_at_k
    assert hybrid.citation_recall >= 0.5
    assert hybrid.refusal_accuracy >= 0.8


def test_ask_provider_failure_persists_error_row(
    pg_container_settings: tuple[Settings, Engine, Engines],
) -> None:
    """A 503 from /ask leaves an outcome=error audit row, written by the read role."""
    cfg, admin_engine, engines = pg_container_settings

    class DownEmbedder:
        name = "azure"
        dimensions = cfg.embedding_dimensions

        def embed(self, texts: list[str]) -> EmbedResult:
            raise ProviderError("provider unavailable after 3 attempts: HTTP 503")

    app = build_app(cfg, engines, embedder=DownEmbedder(), llm=FakeLLMProvider())
    res = TestClient(app).post("/ask", json={"question": "What are the quiet hours?"})
    assert res.status_code == 503
    request_id = res.json()["request_id"]

    # The app roles cannot read query_log back (append-only audit table), so check as admin.
    with Session(admin_engine) as s:
        row = s.execute(select(QueryLog).where(QueryLog.request_id == request_id)).scalar_one()
    assert row.outcome == QueryOutcome.ERROR
    assert row.tokens_in == 0
