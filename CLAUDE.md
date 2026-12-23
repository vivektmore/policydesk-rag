# Swanvik Policy Desk: notes for AI coding agents

A document Q&A service and lightweight UI for Swanvik Property Management with source citations, refusal gating, hybrid pgvector retrieval, and a Ragas evaluation harness.
Swanvik Property Management is a fictional residential property management company used as the reference business; all data is synthetic.

## Commands (Windows: no `make`; use these)
- Setup: `uv sync` (add `--extra eval` for Ragas)
- Run the stack (Postgres+pgvector, migrate/seed, HTTP on :8000): `cp .env.example .env && docker compose up --build`
- Run with local Ollama models: `PROVIDER=ollama EMBEDDING_DIMENSIONS=768 docker compose --profile ollama up --build`
- Run with local Langfuse tracing: `docker compose --profile tracing up --build`
- Run the server directly: `uv run policydesk serve` (needs `DATABASE_URL_READ/WRITE`)
- Migrate, create roles and seed corpus: `uv run policydesk bootstrap` (needs `DATABASE_URL_ADMIN`)
- Ingest a local Markdown or PDF file: `uv run policydesk ingest path/to/policy.md`
- Create an API key: `uv run policydesk create-key --name <name>`
- Run evals: `uv run policydesk eval --strategies fixed-vector,section-vector,section-hybrid` (add `--ragas` with `--extra eval` and `PROVIDER=azure` or `ollama`)
- Repair evaluation (needs Docker and `PROVIDER=azure`; paid calls; results behind `docs/rag-repair.md`): `uv run python -m scripts.repair_eval --order by_section,current_only,hybrid_top5,grounded` (add `--held-back`)
- Tests (needs Docker for Postgres tests): `uv run pytest` (coverage gate 80%)
- Unit tests only: `uv run pytest tests/unit --no-cov`
- Browser tests of the website chat (needs Docker): `uv run playwright install chromium`, then `uv run pytest -m browser tests/browser --no-cov`
- End-to-end (needs compose stack up): `POLICYDESK_URL=http://localhost:8000 POLICYDESK_API_KEY=<key> uv run pytest -m e2e tests/e2e --no-cov`
- Lint and format: `uv run ruff check .` and `uv run ruff format --check .`
- Types: `uv run mypy` (strict, `src/` only)
- Post-deploy check: `uv run python scripts/smoke.py --url <url>`

## Layout
- `src/policydesk/`: flat modules, one per concern
  - `api.py` FastAPI app, routes, `/health`, static UI; `cli.py` entry point
  - `chunking.py` and `scoring.py` pure rules (no I/O); `retrieval.py` vector + hybrid RRF
  - `providers.py` LLM & Embedder Protocols (Azure OpenAI, Ollama, Fake); `rag.py` orchestration
  - `ingest.py` Markdown/PDF idempotent ingestion; `auth.py`, `tracing.py`; `db.py`, `models.py`, `config.py`, `errors.py`, `bootstrap.py`
  - `chat.py` website chat routes and who may show it; its page, script and wording in `static/chat/` (docs/chat-window.md)
  - `prompts/qa_v1.txt` versioned prompt template; `static/index.html` lightweight UI
- `data/corpus/` 8 synthetic Swanvik Property Management policy docs; `evals/` 40-question eval dataset; `evals/followups.json` follow-up pairs; `evals/repair/` separate documents, questions and results for `scripts/repair_eval.py` (never loaded by the app; don't edit `results*.json` by hand)
- `migrations/` Alembic + pgvector schema and role grants; `tests/{unit,integration,browser,e2e}/`; `infra/` Terraform; `docs/adr/`, `docs/media/` (README GIF)

## Conventions
- Pure logic (`chunking.py`, `scoring.py`) takes plain data and does zero I/O.
- Prompts live in `src/policydesk/prompts/` and are reviewed like code; retrieved chunks are fenced as untrusted data.
- Every non-refused answer must pass citation verification against retrieved chunk IDs; uncited answers convert to refusals.
- The website chat allows no cross-site calls, shows all text as text, and returns no cost, provider or scores.
- Ingestion is idempotent by `source_id` + `content_sha256` and replaces both chunk sets atomically in one transaction.
- `/ask` never holds a DB transaction across the LLM call: retrieval uses its own short session and the `query_log` row (ok, refused or error) is written afterwards.
- Blocking work (DB, embeddings, PDF parsing) never runs on the event loop: use sync routes or `run_in_threadpool`.
- Logs are structured JSON on stderr (`log_config=None` for uvicorn); never log secrets or full personal data.
- Never call live LLMs in `pytest` CI tests; use `FakeLLMProvider` and `FakeEmbedder`.
- TODOs only as `# TODO(#<issue>): ...`; no FIXME.

## Don'ts
- No secrets in code, compose, logs or fixtures; `.env` is git-ignored.
- Seed and test data stay fictional: Swanvik Property Management, `example.com` emails, `555-01xx` phones.
- Never edit an applied migration; add a new one.
- Don't add frameworks (LangChain/LlamaIndex), extra datastores, or abstractions without a second real implementation.

## Definition of done
- `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest` all pass.
- README, the relevant ADR and this file are updated when behaviour or a decision changes.
- A bug fix comes with a regression test.
