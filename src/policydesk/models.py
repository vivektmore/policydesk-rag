"""Pydantic schemas and enums for API, ingestion, RAG, and evaluation."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints


class ChunkingMode(StrEnum):
    FIXED = "fixed"
    SECTION = "section"


class Strategy(StrEnum):
    FIXED_VECTOR = "fixed-vector"
    SECTION_VECTOR = "section-vector"
    SECTION_HYBRID = "section-hybrid"

    @property
    def chunking_mode(self) -> ChunkingMode:
        return ChunkingMode.FIXED if self is Strategy.FIXED_VECTOR else ChunkingMode.SECTION


class QueryOutcome(StrEnum):
    OK = "ok"
    REFUSED = "refused"
    ERROR = "error"


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    strategy: Strategy = Strategy.SECTION_HYBRID


class Citation(BaseModel):
    chunk_id: int
    source_id: str
    title: str
    section: str
    excerpt: str
    score: float


class AskResponse(BaseModel):
    request_id: str
    answer: str
    refused: bool
    refusal_reason: str | None = None
    strategy: Strategy
    provider: str
    citations: list[Citation]
    latency_ms: float
    tokens_in: int
    tokens_out: int
    cost_usd: float


# Trimmed before it is measured, so a question of only spaces is turned away.
ChatQuestion = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)
]


class ChatRequest(BaseModel):
    question: ChatQuestion
    previous_question: ChatQuestion | None = None


class ChatSource(BaseModel):
    title: str
    section: str
    passage: str


class ChatReply(BaseModel):
    """The website chat's reply: no cost, tokens, provider or scores."""

    request_id: str
    answer: str
    refused: bool
    sources: list[ChatSource]


class RawLLMAnswer(BaseModel):
    """Structured JSON output expected from the LLM provider."""

    answer: str
    cited_chunk_ids: list[int] = Field(default_factory=list)
    refused: bool = False


class DocumentOut(BaseModel):
    source_id: str
    title: str
    content_type: str
    fixed_chunks: int
    section_chunks: int
    updated_at: datetime


class DocumentListResponse(BaseModel):
    documents: list[DocumentOut]


class IngestRequest(BaseModel):
    source_id: str = Field(min_length=2, max_length=128, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=10, max_length=500_000)


class IngestResult(BaseModel):
    source_id: str
    status: str  # created | updated | unchanged
    fixed_chunks: int
    section_chunks: int
