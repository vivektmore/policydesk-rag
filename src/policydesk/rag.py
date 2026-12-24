"""RAG orchestration: retrieve -> relevance gate -> prompt -> LLM -> citation check -> log."""

import html
import re
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from sqlalchemy import insert
from sqlalchemy.orm import Session

from policydesk.config import Settings
from policydesk.db import QueryLog
from policydesk.errors import ProviderError
from policydesk.models import AskResponse, ChunkingMode, Citation, QueryOutcome, Strategy
from policydesk.providers import Embedder, LLMProvider
from policydesk.retrieval import Retriever, retriever_for
from policydesk.scoring import (
    REFUSAL_MESSAGE,
    RetrievedChunk,
    estimate_cost_usd,
    mask_question_preview,
    passes_relevance_gate,
    verify_citations,
)
from policydesk.tracing import Tracer

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "qa_v1.txt"


@lru_cache(maxsize=1)
def load_system_prompt() -> str:
    return _PROMPT_PATH.read_text(encoding="utf-8").strip()


_SOURCE_TAG_RE = re.compile(r"<(\s*(?:/\s*)?source)", re.IGNORECASE)


def _fence_body(text: str) -> str:
    """Neutralise <source>/</source> tags so documents and questions can't fake a block.

    Only the tag is escaped; other characters reach the model unchanged, so answers that
    quote the source stay readable.
    """
    return _SOURCE_TAG_RE.sub(r"&lt;\1", text)


def _fence_attr(text: str) -> str:
    """Escape a value placed inside a tag attribute (quotes and angle brackets)."""
    return html.escape(text, quote=True)


def build_user_prompt(
    question: str, chunks: Sequence[RetrievedChunk], *, previous_question: str | None = None
) -> str:
    blocks = [
        f'<source id="{c.chunk_id}" doc="{_fence_attr(c.source_id)}" '
        f'section="{_fence_attr(c.section)}">\n{_fence_body(c.content)}\n</source>'
        for c in chunks
    ]
    joined = "\n\n".join(blocks)
    earlier = ""
    if previous_question:
        one_line = " ".join(_fence_body(previous_question).split())
        earlier = f"Earlier question, for context only: {one_line}\n\n"
    return f"Sources:\n{joined}\n\n{earlier}Question: {_fence_body(question.strip())}"


RetrieveFn = Callable[[str, list[float], ChunkingMode, int], list[RetrievedChunk]]


@dataclass(frozen=True)
class RagResult:
    """One answered query plus the chunks retrieved for it (used by the eval harness)."""

    response: AskResponse
    retrieved: list[RetrievedChunk]
    # Chunk ids the model cited before verification stripped unknown ones (empty when the
    # model was not called or refused); lets the eval measure hallucinated citations.
    raw_cited_ids: tuple[int, ...] = ()


def make_retrieve(
    session: Session | None, strategy: Strategy, settings: Settings, retriever: Retriever | None
) -> RetrieveFn:
    """Bind a retriever (default: the strategy's Postgres retriever) to a session."""
    if session is None and retriever is None:
        raise ValueError("session is required when using the default database retriever")
    active = retriever or retriever_for(strategy, rrf_k=settings.rrf_k)

    def _retrieve(
        question: str, query_vector: list[float], mode: ChunkingMode, top_k: int
    ) -> list[RetrievedChunk]:
        return active.retrieve(
            session,  # type: ignore[arg-type]
            question=question,
            query_vector=query_vector,
            chunking_mode=mode,
            top_k=top_k,
        )

    return _retrieve


def search_texts(question: str, previous_question: str | None) -> list[str]:
    """What to search for: the question, and for a follow-up also both questions together.

    "And for two cats?" finds little alone. Both searches always run, because a short
    follow-up can also match an unrelated document well enough to look like a good result.
    """
    if not previous_question:
        return [question]
    return [question, f"{previous_question}\n{question}"]


def run_rag(
    *,
    question: str,
    strategy: Strategy,
    settings: Settings,
    embedder: Embedder,
    llm: LLMProvider,
    tracer: Tracer,
    retrieve: RetrieveFn,
    previous_question: str | None = None,
) -> RagResult:
    """Answer one question without writing to the database.

    ``previous_question`` helps with a follow-up: it widens the search and is shown to the
    model as context.

    Raises ProviderError (with ``request_id`` set) if the embedder or LLM fails.
    """
    request_id = uuid.uuid4().hex
    started = time.perf_counter()
    try:
        texts = search_texts(question, previous_question)
        embed_res = embedder.embed(texts)
        searches = [
            retrieve(text, vector, strategy.chunking_mode, settings.retrieval_top_k)
            for text, vector in zip(texts, embed_res.vectors, strict=True)
        ]
        chunks = list({c.chunk_id: c for hits in searches for c in hits}.values())
        tokens_in = 0
        tokens_out = 0
        raw_cited_ids: tuple[int, ...] = ()
        if not any(
            passes_relevance_gate(
                hits,
                strategy,
                min_vector_similarity=settings.min_vector_similarity,
                min_hybrid_vector_floor=settings.min_hybrid_vector_floor,
            )
            for hits in searches
        ):
            answer = REFUSAL_MESSAGE
            refused = True
            refusal_reason: str | None = "low_relevance"
            citations: list[Citation] = []
        else:
            llm_res = llm.generate(
                load_system_prompt(),
                build_user_prompt(question, chunks, previous_question=previous_question),
            )
            tokens_in = llm_res.tokens_in
            tokens_out = llm_res.tokens_out
            if not llm_res.parsed.refused:
                raw_cited_ids = tuple(llm_res.parsed.cited_chunk_ids)
            answer, refused, refusal_reason, citations = verify_citations(llm_res.parsed, chunks)
    except ProviderError as exc:
        exc.request_id = request_id
        raise

    latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
    cost_usd = estimate_cost_usd(
        provider=llm.name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        embed_tokens=embed_res.tokens_used,
        price_input_per_1m=settings.price_input_per_1m_usd,
        price_output_per_1m=settings.price_output_per_1m_usd,
        price_embed_per_1m=settings.price_embed_per_1m_usd,
    )
    tracer.record_query(
        request_id=request_id,
        strategy=strategy.value,
        provider=llm.name,
        question_preview=mask_question_preview(question),
        answer_preview=answer[:200],
        refused=refused,
        citation_count=len(citations),
        latency_ms=latency_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
    )
    response = AskResponse(
        request_id=request_id,
        answer=answer,
        refused=refused,
        refusal_reason=refusal_reason,
        strategy=strategy,
        provider=llm.name,
        citations=citations,
        latency_ms=latency_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
    )
    return RagResult(response=response, retrieved=list(chunks), raw_cited_ids=raw_cited_ids)


def write_query_log(
    session: Session,
    *,
    request_id: str,
    question: str,
    strategy: Strategy,
    provider: str,
    now: datetime,
    outcome: QueryOutcome,
    response: AskResponse | None = None,
) -> None:
    """Append one masked row to query_log (error rows carry zero tokens and cost)."""
    # inline() skips RETURNING id so the append-only read role needs only INSERT on query_log.
    session.execute(
        insert(QueryLog)
        .inline()
        .values(
            at=now,
            request_id=request_id,
            strategy=strategy,
            provider=provider,
            question_preview=mask_question_preview(question),
            refused=response.refused if response else False,
            citation_count=len(response.citations) if response else 0,
            latency_ms=response.latency_ms if response else 0.0,
            tokens_in=response.tokens_in if response else 0,
            tokens_out=response.tokens_out if response else 0,
            cost_usd=response.cost_usd if response else 0.0,
            outcome=outcome,
        )
    )


def outcome_for(response: AskResponse) -> QueryOutcome:
    return QueryOutcome.REFUSED if response.refused else QueryOutcome.OK


def answer_question(
    session: Session | None,
    *,
    question: str,
    strategy: Strategy,
    settings: Settings,
    embedder: Embedder,
    llm: LLMProvider,
    tracer: Tracer,
    now: datetime,
    retriever: Retriever | None = None,
    record_log: bool = True,
) -> AskResponse:
    """Execute one grounded RAG query and, if asked, append an ok/refused query_log row.

    Provider failures propagate as ProviderError with ``request_id`` set. Error rows are the
    caller's job (see the /ask route): a row written here would roll back with the caller's
    transaction when the exception unwinds it.
    """
    retrieve = make_retrieve(session, strategy, settings, retriever)
    result = run_rag(
        question=question,
        strategy=strategy,
        settings=settings,
        embedder=embedder,
        llm=llm,
        tracer=tracer,
        retrieve=retrieve,
    )
    if record_log and session is not None:
        write_query_log(
            session,
            request_id=result.response.request_id,
            question=question,
            strategy=strategy,
            provider=llm.name,
            now=now,
            outcome=outcome_for(result.response),
            response=result.response,
        )
    return result.response
