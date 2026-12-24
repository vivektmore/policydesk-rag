"""Measure a deliberately faulty assistant, then the same questions after each fix.

uv run python -m scripts.repair_eval [--order a,b,c,d] [--runs 3] [--held-back] [--out FILE]

Runs in its own throwaway Postgres container (needs Docker) and never opens the app's database.
"""

import argparse
import json
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session

from policydesk.bootstrap import migrate
from policydesk.chunking import chunk_by_section, chunk_fixed
from policydesk.config import Settings, load_settings
from policydesk.db import Chunk, Document, make_admin_engine
from policydesk.errors import ProviderError
from policydesk.ingest import extract_title, sha256_text
from policydesk.models import ChunkingMode, Strategy
from policydesk.providers import Embedder, LLMProvider, build_providers
from policydesk.rag import build_user_prompt, load_system_prompt
from policydesk.retrieval import HybridRRFRetriever, VectorRetriever
from policydesk.scoring import RetrievedChunk, passes_relevance_gate, verify_citations
from scripts.repair_scoring import Cause, RepairQuestion, Tally, judge, load_questions, tally

REPAIR_DIR = Path(__file__).resolve().parents[1] / "evals" / "repair"
AS_FOUND_CHUNK_CHARS = 300
AS_FOUND_TOP_K = 2
CONCURRENCY = 4
RATE_LIMIT_ATTEMPTS = 4
RATE_LIMIT_WAIT_S = 20.0


@dataclass(frozen=True)
class RepairConfig:
    """Which fixes are in place; all False is the assistant as found."""

    current_only: bool = False  # else superseded documents are indexed too
    by_section: bool = False  # else short fixed-size chunks without overlap
    hybrid_top5: bool = False  # else vector search only, two results
    grounded: bool = False  # else no refusal rule, relevance gate or citation check


FIXES = {
    "current_only": "Index only current documents",
    "by_section": "Split by section and keep the heading",
    "hybrid_top5": "Add keyword search, return 5 results",
    "grounded": "Refuse without evidence, check citations",
}
if set(FIXES) != {f.name for f in fields(RepairConfig)}:
    raise RuntimeError("every RepairConfig field needs a label in FIXES")


def ladder(order: Sequence[str]) -> list[tuple[str, RepairConfig]]:
    """As found, then one more fix per step, in the given order."""
    if not set(order) <= set(FIXES) or len(set(order)) != len(order):
        raise ValueError(f"fixes must be different names from: {', '.join(FIXES)}")
    config = RepairConfig()
    steps = [("As found", config)]
    for name in order:
        config = replace(config, **{name: True})
        steps.append((FIXES[name], config))
    return steps


class CachedEmbedder:
    """Embeds each distinct text once; most chunks repeat from step to step."""

    def __init__(self, embedder: Embedder) -> None:
        self._embedder = embedder
        self._cache: dict[str, list[float]] = {}

    def vectors(self, texts: Sequence[str]) -> list[list[float]]:
        new = [t for t in dict.fromkeys(texts) if t not in self._cache]
        if new:
            self._cache.update(zip(new, self._embedder.embed(new).vectors, strict=True))
        return [self._cache[t] for t in texts]


def _chunking_mode(config: RepairConfig) -> ChunkingMode:
    return ChunkingMode.SECTION if config.by_section else ChunkingMode.FIXED


@contextmanager
def repair_index(
    session: Session, config: RepairConfig, embedder: Embedder | CachedEmbedder
) -> Iterator[None]:
    """Index the repair documents as this step would, and remove them afterwards."""
    cached = embedder if isinstance(embedder, CachedEmbedder) else CachedEmbedder(embedder)
    folders = ["current"] if config.current_only else ["current", "superseded"]
    paths = [p for f in folders for p in sorted((REPAIR_DIR / "corpus" / f).glob("*.md"))]
    now = datetime.now(UTC)
    for path in paths:
        text = path.read_text(encoding="utf-8").strip()
        title = extract_title(text, fallback=path.stem)
        drafts = (
            chunk_by_section(text, default_section=title)
            if config.by_section
            else chunk_fixed(text, max_chars=AS_FOUND_CHUNK_CHARS, overlap=0, default_section=title)
        )
        doc = Document(
            source_id=path.stem,
            title=title,
            content_sha256=sha256_text(text),
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        session.add(doc)
        session.flush()
        vectors = cached.vectors([d.content for d in drafts])
        for draft, vector in zip(drafts, vectors, strict=True):
            session.add(
                Chunk(
                    document_id=doc.id,
                    chunking_mode=draft.chunking_mode,
                    chunk_index=draft.chunk_index,
                    section=draft.section,
                    content=draft.content,
                    embedding=vector,
                    created_at=now,
                )
            )
    session.commit()
    try:
        yield
    finally:
        session.rollback()
        session.execute(delete(Document).where(Document.source_id.in_([p.stem for p in paths])))
        session.commit()


def _retrieve(
    session: Session, config: RepairConfig, question: str, vector: list[float], settings: Settings
) -> list[RetrievedChunk]:
    retriever = HybridRRFRetriever(settings.rrf_k) if config.hybrid_top5 else VectorRetriever()
    return retriever.retrieve(
        session,
        question=question,
        query_vector=vector,
        chunking_mode=_chunking_mode(config),
        top_k=settings.retrieval_top_k if config.hybrid_top5 else AS_FOUND_TOP_K,
    )


def _generate(
    config: RepairConfig,
    question: str,
    chunks: Sequence[RetrievedChunk],
    settings: Settings,
    llm: LLMProvider,
) -> tuple[str, bool]:
    """Return the answer and whether the assistant refused."""
    prompt = build_user_prompt(question, chunks)
    if not config.grounded:
        as_found = (REPAIR_DIR / "prompt_as_found.txt").read_text(encoding="utf-8").strip()
        raw = llm.generate(as_found, prompt).parsed
        return raw.answer, raw.refused
    if not passes_relevance_gate(
        chunks,
        Strategy.SECTION_HYBRID if config.hybrid_top5 else Strategy.SECTION_VECTOR,
        min_vector_similarity=settings.min_vector_similarity,
        min_hybrid_vector_floor=settings.min_hybrid_vector_floor,
    ):
        return "", True
    raw = llm.generate(load_system_prompt(), prompt).parsed
    answer, refused, _, _ = verify_citations(raw, chunks)
    return answer, refused


def _ask(
    config: RepairConfig,
    q: RepairQuestion,
    chunks: Sequence[RetrievedChunk],
    settings: Settings,
    llm: LLMProvider,
) -> dict[str, Any]:
    row: dict[str, Any] = {"id": q.id, "sources": [f"{c.source_id} | {c.section}" for c in chunks]}
    for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
        try:
            answer, refused = _generate(config, q.question, chunks, settings, llm)
        except ProviderError as exc:
            if "429" in str(exc) and attempt < RATE_LIMIT_ATTEMPTS:
                time.sleep(RATE_LIMIT_WAIT_S * attempt)
                continue
            failed = {"answer": None, "refused": None, "cause": "error"}
            return {**row, **failed, "reason": str(exc)}
        cause = judge(q, answer, refused, [c.content for c in chunks])
        return {**row, "answer": answer, "refused": refused, "cause": cause and cause.value}
    raise AssertionError("unreachable")


def _count(questions: Sequence[RepairQuestion], answers: Sequence[dict[str, Any]]) -> Tally:
    by_id = {q.id: q for q in questions}
    scored = [a for a in answers if a["cause"] != "error"]
    return tally(
        [(by_id[a["id"]], Cause(a["cause"]) if a["cause"] else None) for a in scored],
        errors=len(answers) - len(scored),
    )


def model_names(settings: Settings) -> tuple[str, str]:
    """Chat and embedding model names as they appear in the results."""
    if settings.provider == "azure":
        return settings.azure_openai_chat_deployment, settings.azure_openai_embed_deployment
    if settings.provider == "ollama":
        return settings.ollama_chat_model, settings.ollama_embed_model
    return "fake", "fake"


def measure(
    engine: Engine,
    settings: Settings,
    embedder: Embedder,
    llm: LLMProvider,
    *,
    steps: Sequence[tuple[str, RepairConfig]],
    runs: int,
    held_back: bool,
) -> dict[str, Any]:
    """Ask every question at every step and score the answers."""
    questions = [q for q in load_questions(REPAIR_DIR / "dataset.json") if q.held_back is held_back]
    cached = CachedEmbedder(embedder)
    vectors = cached.vectors([q.question for q in questions])
    chat_model, embedding_model = model_names(settings)
    results: dict[str, Any] = {
        "measured_on": datetime.now(UTC).date().isoformat(),
        "chat_model": chat_model,
        "embedding_model": embedding_model,
        "held_back": held_back,
        "steps": [],
    }
    for label, config in steps:
        with Session(engine) as session, repair_index(session, config, cached):
            found = [
                _retrieve(session, config, q.question, v, settings)
                for q, v in zip(questions, vectors, strict=True)
            ]
        answers: list[dict[str, Any]] = []
        tallies: list[dict[str, int]] = []
        for number in range(1, runs + 1):
            with ThreadPoolExecutor(CONCURRENCY) as pool:
                rows = list(
                    pool.map(
                        lambda qc, config=config: _ask(config, qc[0], qc[1], settings, llm),
                        zip(questions, found, strict=True),
                    )
                )
            # Printed only: a reason can hold the endpoint, and the results file is published.
            reasons = Counter(row.pop("reason") for row in rows if "reason" in row)
            if not answers and sum(reasons.values()) == len(rows):
                reason = " ".join(reasons.most_common(1)[0][0].split())
                raise SystemExit(f"Every model call failed, so nothing was saved: {reason}")
            answers += [{"run": number, **row} for row in rows]
            tallies.append(asdict(_count(questions, rows)))
            print(f"{label}, run {number}: {tallies[-1]}", flush=True)
            for reason, count in reasons.items():
                print(f"  {count} failed: {reason}", flush=True)
        results["steps"].append(
            {"step": label, "config": asdict(config), "runs": tallies, "answers": answers}
        )
    return results


def _range(values: Sequence[int]) -> str:
    low, high = min(values), max(values)
    return str(low) if low == high else f"{low}-{high}"


def format_tables(results: dict[str, Any]) -> str:
    """Scores per step (lowest-highest run), then the causes of failure over all runs."""
    first = results["steps"][0]["runs"][0]
    asked = first["answerable"] + first["unanswerable"] + first["errors"]
    lines = [
        f"{asked} questions, {len(results['steps'][0]['runs'])} run(s), "
        f"{results['chat_model']} + {results['embedding_model']}, {results['measured_on']}",
        "",
        "| Step | Correct answers | Out-of-date answers | Made-up answers "
        "| Refused with the answer in hand | Errors |",
        "|---|---|---|---|---|---|",
    ]
    keys = ("correct", "out_of_date", "made_up", "wrongly_refused", "errors")
    for step in results["steps"]:
        cells = [_range([run[key] for run in step["runs"]]) for key in keys]
        lines.append(f"| {step['step']} | " + " | ".join(cells) + " |")
    causes = [cause.value for cause in Cause]
    lines += ["", "| Step | " + " | ".join(causes) + " |", "|---" * (len(causes) + 1) + "|"]
    for step in results["steps"]:
        counts = Counter(a["cause"] for a in step["answers"])
        cells = [str(counts[cause]) for cause in causes]
        lines.append(f"| {step['step']} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


@contextmanager
def _throwaway_database(settings: Settings) -> Iterator[Engine]:
    from testcontainers.community.postgres import PostgresContainer

    try:
        container = PostgresContainer("pgvector/pgvector:0.8.0-pg16", driver="psycopg").start()
    except Exception as exc:
        raise SystemExit(
            f"Docker is needed for the throwaway database and could not start it "
            f"({type(exc).__name__})"
        ) from exc
    try:
        admin_url = SecretStr(container.get_connection_url())
        cfg = settings.model_copy(update={"database_url_admin": admin_url})
        migrate(cfg)
        engine = make_admin_engine(cfg)
        try:
            yield engine
        finally:
            engine.dispose()
    finally:
        container.stop()


def run(settings: Settings, *, order: Sequence[str], runs: int, held_back: bool, out: Path) -> None:
    if not out.parent.is_dir():
        raise SystemExit(f"The folder for the results does not exist: {out.parent}")
    steps = ladder(order)
    if held_back:
        steps = [steps[0], steps[-1]]
    with _throwaway_database(settings) as engine:
        # The published results were measured without an answer length cap.
        embedder, llm = build_providers(settings.model_copy(update={"llm_max_output_tokens": None}))
        results = measure(
            engine, settings, embedder, llm, steps=steps, runs=runs, held_back=held_back
        )
    out.write_text(json.dumps(results, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(format_tables(results))


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Measure the assistant as found and per fix.")
    parser.add_argument("--order", default=",".join(FIXES), help="fixes, in the order applied")
    parser.add_argument("--runs", type=_positive, default=3)
    parser.add_argument("--held-back", action="store_true", help="use the held-back questions")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    order = [name.strip() for name in args.order.split(",") if name.strip()]
    try:
        ladder(order)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        settings = load_settings()
    except ValidationError as exc:
        # Only the messages: pydantic's own text also prints the values, keys included.
        raise SystemExit("; ".join(e["msg"] for e in exc.errors())) from None
    name = "results_held_back.json" if args.held_back else "results.json"
    out = args.out or REPAIR_DIR / name
    run(settings, order=order, runs=args.runs, held_back=args.held_back, out=out)


if __name__ == "__main__":
    main()
