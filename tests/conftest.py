"""Shared pytest fixtures: in-memory retriever over Swanvik docs + Testcontainers Postgres."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from policydesk.bootstrap import ensure_login_roles, migrate, verify_embedding_dimensions
from policydesk.chunking import chunk_by_section, chunk_fixed
from policydesk.config import Settings
from policydesk.db import Engines, make_admin_engine, make_engines
from policydesk.ingest import delete_document, extract_title, ingest_directory
from policydesk.models import ChunkingMode, Strategy
from policydesk.providers import FakeEmbedder
from policydesk.scoring import RetrievedChunk, rrf_merge

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "data" / "corpus"
EVAL_DATASET_PATH = REPO_ROOT / "evals" / "dataset.json"

_WORD_RE = re.compile(r"[a-z0-9]+")


def make_test_settings(**overrides: Any) -> Settings:
    """Return a valid Settings instance for tests without reading .env."""
    defaults: dict[str, Any] = {
        "provider": "fake",
        "embedding_dimensions": 256,
        "database_url_read": "postgresql+psycopg://r:p@localhost:5432/policydesk",
        "database_url_write": "postgresql+psycopg://w:p@localhost:5432/policydesk",
        "database_url_admin": "postgresql+psycopg://a:p@localhost:5432/policydesk",
        "bootstrap_api_key": SecretStr("test-bootstrap-key"),
        "retrieval_top_k": 5,
        "min_vector_similarity": 0.22,
        "min_hybrid_vector_floor": 0.14,
        "rate_limit_per_minute": 30,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _fts_score(question: str, section: str, content: str) -> float:
    q_tokens = {t for t in _WORD_RE.findall(question.lower()) if len(t) > 2}
    if not q_tokens:
        return 0.0
    doc_tokens = set(_WORD_RE.findall(f"{section} {content}".lower()))
    overlap = len(q_tokens & doc_tokens)
    return overlap / len(q_tokens)


class InMemoryCorpusRetriever:
    """Deterministic in-memory Retriever implementing vector and hybrid RRF over corpus docs."""

    def __init__(self, embedder: FakeEmbedder, *, strategy: Strategy, rrf_k: int = 60) -> None:
        self._embedder = embedder
        self._strategy = strategy
        self._rrf_k = rrf_k
        self._chunks: dict[ChunkingMode, list[tuple[RetrievedChunk, list[float]]]] = {
            ChunkingMode.FIXED: [],
            ChunkingMode.SECTION: [],
        }
        self._load_corpus()

    def _load_corpus(self) -> None:
        next_id = 1
        for path in sorted(CORPUS_DIR.glob("*.md")):
            text_body = path.read_text(encoding="utf-8")
            source_id = path.stem
            title = extract_title(text_body, source_id)
            for mode, drafts in (
                (ChunkingMode.FIXED, chunk_fixed(text_body)),
                (ChunkingMode.SECTION, chunk_by_section(text_body)),
            ):
                vectors = self._embedder.embed([d.content for d in drafts]).vectors
                for draft, vec in zip(drafts, vectors, strict=True):
                    chunk = RetrievedChunk(
                        chunk_id=next_id,
                        source_id=source_id,
                        title=title,
                        section=draft.section,
                        content=draft.content,
                        vector_score=0.0,
                    )
                    self._chunks[mode].append((chunk, vec))
                    next_id += 1

    def retrieve(
        self,
        session: Session,
        *,
        question: str,
        query_vector: list[float],
        chunking_mode: ChunkingMode,
        top_k: int,
    ) -> list[RetrievedChunk]:
        del session
        items = self._chunks[chunking_mode]
        scored_vec = [
            RetrievedChunk(
                chunk_id=c.chunk_id,
                source_id=c.source_id,
                title=c.title,
                section=c.section,
                content=c.content,
                vector_score=_cosine(query_vector, vec),
                fts_score=0.0,
                combined_score=_cosine(query_vector, vec),
            )
            for c, vec in items
        ]
        scored_vec.sort(key=lambda c: c.vector_score, reverse=True)
        if self._strategy != Strategy.SECTION_HYBRID:
            return scored_vec[:top_k]

        vec_hits = scored_vec[: top_k * 3]
        fts_hits = []
        for c, vec in items:
            fts = _fts_score(question, c.section, c.content)
            if fts > 0.0:
                fts_hits.append(
                    RetrievedChunk(
                        chunk_id=c.chunk_id,
                        source_id=c.source_id,
                        title=c.title,
                        section=c.section,
                        content=c.content,
                        vector_score=_cosine(query_vector, vec),
                        fts_score=fts,
                        combined_score=fts,
                    )
                )
        fts_hits.sort(key=lambda c: c.fts_score, reverse=True)
        return rrf_merge(vec_hits, fts_hits[: top_k * 3], k=self._rrf_k, top_k=top_k)


@pytest.fixture
def settings() -> Settings:
    return make_test_settings()


@pytest.fixture
def now_utc() -> datetime:
    return datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="session")
def pg_container_settings() -> Iterator[tuple[Settings, Engine, Engines]]:
    """Spin up pgvector Postgres via Testcontainers for @pytest.mark.postgres tests."""
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:0.8.0-pg16") as pg:
        host = pg.get_container_host_ip()
        port = pg.get_exposed_port(5432)
        db = pg.dbname
        admin_url = f"postgresql+psycopg://{pg.username}:{pg.password}@{host}:{port}/{db}"
        read_url = f"postgresql+psycopg://policydesk_app_read:readpass@{host}:{port}/{db}"
        write_url = f"postgresql+psycopg://policydesk_app_write:writepass@{host}:{port}/{db}"

        cfg = make_test_settings(
            embedding_dimensions=64,
            database_url_admin=admin_url,
            database_url_read=read_url,
            database_url_write=write_url,
        )
        migrate(cfg)
        admin_engine = make_admin_engine(cfg)
        verify_embedding_dimensions(admin_engine, cfg.embedding_dimensions)
        ensure_login_roles(admin_engine, cfg)
        engines = make_engines(cfg)
        with admin_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        try:
            yield cfg, admin_engine, engines
        finally:
            engines.dispose()
            admin_engine.dispose()


@pytest.fixture
def seeded_corpus(
    pg_container_settings: tuple[Settings, Engine, Engines],
) -> Iterator[tuple[Settings, Engines]]:
    """Seed the Swanvik corpus for one test and remove it afterwards (the container is shared)."""
    cfg, _, engines = pg_container_settings
    embedder = FakeEmbedder(cfg.embedding_dimensions)
    with Session(engines.write) as s, s.begin():
        results = ingest_directory(
            s, embedder, CORPUS_DIR, datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        )
    try:
        yield cfg, engines
    finally:
        with Session(engines.write) as s, s.begin():
            for r in results:
                delete_document(s, r.source_id)
