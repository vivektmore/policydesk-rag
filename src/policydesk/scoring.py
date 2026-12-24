"""Pure scoring, fusion, gating, citation verification, and cost calculation functions."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from policydesk.models import Citation, RawLLMAnswer, Strategy

REFUSAL_MESSAGE = (
    "I don't have enough information in the Swanvik Property Management documents to answer that."
)

# Lengths are the limits of a real address; without them, long junk makes the search slow.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,63}")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)?\d{3}[-.\s]\d{4}(?!\d)")


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    source_id: str
    title: str
    section: str
    content: str
    vector_score: float
    fts_score: float = 0.0
    combined_score: float = 0.0


def rrf_merge(
    vector_hits: Sequence[RetrievedChunk],
    fts_hits: Sequence[RetrievedChunk],
    *,
    k: int = 60,
    top_k: int = 5,
) -> list[RetrievedChunk]:
    """Merge dense vector and full-text search hits with Reciprocal Rank Fusion."""
    scores: dict[int, float] = {}
    best_vec: dict[int, float] = {}
    best_fts: dict[int, float] = {}
    by_id: dict[int, RetrievedChunk] = {}

    for rank, hit in enumerate(vector_hits, start=1):
        scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
        best_vec[hit.chunk_id] = max(best_vec.get(hit.chunk_id, 0.0), hit.vector_score)
        by_id[hit.chunk_id] = hit

    for rank, hit in enumerate(fts_hits, start=1):
        scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
        best_fts[hit.chunk_id] = max(best_fts.get(hit.chunk_id, 0.0), hit.fts_score)
        if hit.chunk_id not in by_id:
            by_id[hit.chunk_id] = hit
        else:
            best_vec[hit.chunk_id] = max(best_vec.get(hit.chunk_id, 0.0), hit.vector_score)

    ranked_ids = sorted(scores, key=lambda cid: (-scores[cid], cid))[:top_k]
    return [
        RetrievedChunk(
            chunk_id=cid,
            source_id=by_id[cid].source_id,
            title=by_id[cid].title,
            section=by_id[cid].section,
            content=by_id[cid].content,
            vector_score=best_vec.get(cid, by_id[cid].vector_score),
            fts_score=best_fts.get(cid, by_id[cid].fts_score),
            combined_score=round(scores[cid], 6),
        )
        for cid in ranked_ids
    ]


def passes_relevance_gate(
    chunks: Sequence[RetrievedChunk],
    strategy: Strategy,
    *,
    min_vector_similarity: float,
    min_hybrid_vector_floor: float,
) -> bool:
    """Return True if retrieved chunks carry enough evidence to ground an answer."""
    if not chunks:
        return False
    top_vector = max(c.vector_score for c in chunks)
    if top_vector >= min_vector_similarity:
        return True
    if strategy is Strategy.SECTION_HYBRID:
        has_fts_match = any(c.fts_score > 0.0 for c in chunks)
        if has_fts_match and top_vector >= min_hybrid_vector_floor:
            return True
    return False


def verify_citations(
    raw: RawLLMAnswer,
    retrieved: Sequence[RetrievedChunk],
    *,
    max_excerpt_chars: int = 240,
) -> tuple[str, bool, str | None, list[Citation]]:
    """Validate LLM citations against retrieved chunks; refuse if an answer is ungrounded."""
    if raw.refused:
        return REFUSAL_MESSAGE, True, "model_refused", []

    by_id = {c.chunk_id: c for c in retrieved}
    seen: set[int] = set()
    citations: list[Citation] = []
    for cid in raw.cited_chunk_ids:
        if cid in by_id and cid not in seen:
            seen.add(cid)
            chunk = by_id[cid]
            excerpt = chunk.content.strip().replace("\n", " ")
            if len(excerpt) > max_excerpt_chars:
                excerpt = excerpt[: max_excerpt_chars - 3].rstrip() + "..."
            score = chunk.combined_score if chunk.combined_score > 0 else chunk.vector_score
            citations.append(
                Citation(
                    chunk_id=chunk.chunk_id,
                    source_id=chunk.source_id,
                    title=chunk.title,
                    section=chunk.section,
                    excerpt=excerpt,
                    score=round(score, 4),
                )
            )

    if not citations or not raw.answer.strip():
        return REFUSAL_MESSAGE, True, "ungrounded_answer", []
    return raw.answer.strip(), False, None, citations


def estimate_cost_usd(
    *,
    provider: str,
    tokens_in: int,
    tokens_out: int,
    embed_tokens: int,
    price_input_per_1m: float,
    price_output_per_1m: float,
    price_embed_per_1m: float,
) -> float:
    """Estimate query cost in USD; local/fake providers always cost 0.0."""
    if provider != "azure":
        return 0.0
    cost = (
        (tokens_in * price_input_per_1m)
        + (tokens_out * price_output_per_1m)
        + (embed_tokens * price_embed_per_1m)
    ) / 1_000_000.0
    return round(cost, 6)


def mask_question_preview(question: str, *, max_chars: int = 200) -> str:
    """Mask email addresses and phone numbers before writing a question preview to query_log."""
    masked = _EMAIL_RE.sub("[redacted-email]", question.strip())
    masked = _PHONE_RE.sub("[redacted-phone]", masked)
    return masked[:max_chars]
