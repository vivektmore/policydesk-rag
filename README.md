# Swanvik Policy Desk

[![CI](https://github.com/vivektmore/policydesk-rag/actions/workflows/ci.yml/badge.svg)](https://github.com/vivektmore/policydesk-rag/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Grounded document Q&A over property management policies with exact chunk citations, explicit refusal on unsupported questions, hybrid `pgvector` + full-text retrieval, and a 40-question evaluation harness.

*Swanvik Property Management is a fictional residential property management company used as the reference business; all data is synthetic.*

[![A tenant asks for the pet deposit and pet rent for two cats and gets "$600 refundable, $70 a month" with a citation that expands to the exact Pet Policy text; then asks for the rooftop lounge Wi-Fi password, which the policies don't contain, and the assistant refuses instead of guessing](docs/media/ask-and-refuse.gif)](https://youtu.be/glAZVies8Yc)

▶ **[Watch the 2.5-minute walkthrough](https://youtu.be/glAZVies8Yc)**: cited answers and refusals in the live app, then how it works, how accurate it is, and how it runs and deploys.

Recorded against the deployed service on Azure (Azure OpenAI `gpt-4o-mini`, `section-hybrid` retrieval; the two model waits are sped up 3x, and the latency shown in the UI is real). The hosted instance is private, so the recording stands in for a live link.

**Jump to:** [Architecture](#architecture) · [Quick start](#quick-start) · [Production readiness](#production-readiness) · [Deploy](#deploy-to-azure) · [Hire me](#hire-me)

## What it does

- **Grounded answers with verifiable citations:** Every answer cites the exact `document`, `section`, `chunk_id`, and verbatim excerpt retrieved from Postgres. Post-generation verification strips invented chunk IDs and converts uncited claims into an explicit refusal.
- **Explicit refusal when evidence is missing:** Queries below the retrieval relevance floor skip the LLM call completely (`cost_usd = 0.0`) and return a structured refusal instead of guessing from parametric memory.
- **Three comparable retrieval strategies in one database:** Switch live between `fixed-vector`, `section-vector`, and `section-hybrid` (`pgvector` cosine similarity + Postgres `tsvector` merged via Reciprocal Rank Fusion, `k = 60`).
- **Idempotent document ingestion:** Content-hash (`SHA-256`) diffing skips unchanged files and atomically replaces chunks in one transaction when a Markdown or text-based PDF document changes.
- **Swappable model providers:** Clean `LLMProvider` and `Embedder` protocols support Azure OpenAI, local Ollama (no API keys required), and a deterministic `fake` provider for instant local startup and CI.
- **Least-privilege Postgres roles & observability:** Read/write/admin role separation, append-only `query_log`, structured JSON logs with latency/tokens/USD cost, and optional self-hosted Langfuse tracing via `--profile tracing`.
- **A chat window for any website:** one script line adds it. Visitors see the policy text behind each answer and can ask follow-ups like "And for two cats?". Only the websites you list can show it, and questions are limited per visitor and per day. To try it, start the app and open `/site` ([how to add it](docs/chat-window.md)).
- **Repairs measured one at a time:** [a deliberately faulty version of this assistant](docs/rag-repair.md) goes from 14 to 23 right answers out of 23 in two fixes, by fixed scoring rules and with every answer recorded.

![On the sample website, a visitor opens the chat and asks when rent is due, then what happens if they pay late, opens the policy text behind the answer, and asks for the rooftop lounge Wi-Fi password, which the policies don't have, so the chat gives the leasing office's contacts](docs/media/website-chat.gif)

The website chat on the sample page `/site`: an answer, a follow-up, the policy text behind it, and a question the policies don't cover. Recorded locally with the keyless `fake` provider, which quotes the closest policy line; a real model writes its own answers (see [Numbers](#numbers)).

## Architecture

```mermaid
flowchart LR
    UI["Web UI / HTTP Client"] --> API["FastAPI (api.py)"]
    API -->|"POST /ask"| RAG["RAG Pipeline (rag.py)"]
    API -->|"POST / DELETE /documents\n(Bearer API key)"| ING["Idempotent Ingest (ingest.py)"]
    RAG --> RET["Retriever\n(fixed-vector | section-vector | section-hybrid)"]
    RET --> PG[("Postgres 16\npgvector HNSW + tsvector GIN")]
    ING --> PG
    RAG --> GATE["Relevance Gate & Citation Verifier (scoring.py)"]
    GATE --> PROV["LLMProvider & Embedder\n(Azure OpenAI | Ollama | Fake)"]
    RAG --> TRACE["JSON Logs + Optional Langfuse (tracing.py)"]
    RAG --> LOG[("query_log\n(append-only)")]
```

## Tech stack

- **API & Runtime:** Python 3.12, FastAPI, Uvicorn, Pydantic v2, `pydantic-settings`
- **Data & Search:** PostgreSQL 16, `pgvector` (HNSW cosine index), Postgres `tsvector` (GIN index), SQLAlchemy 2.0, Alembic
- **LLM & Ingestion:** `httpx`, `tenacity`, `pypdf`, Azure OpenAI / Ollama / Fake protocols
- **Evaluation & Tracing:** Custom deterministic harness, optional Ragas (`--extra eval`), structured JSON logging, optional Langfuse
- **Quality & Infra:** `uv` (`uv.lock`), `ruff`, `mypy --strict`, `pytest` + `pytest-cov` + Testcontainers, `gitleaks`, Docker, GitHub Actions, Terraform (Azure Container Apps)

## Design decisions

- [ADR 0001 — Postgres `pgvector` and hybrid RRF search](docs/adr/0001-postgres-pgvector-and-hybrid-search.md)
- [ADR 0002 — Swappable `LLMProvider` and `Embedder` protocols (Azure OpenAI, Ollama, Fake)](docs/adr/0002-provider-protocol-azure-and-ollama.md)
- [ADR 0003 — Section-aware chunking and idempotent SHA-256 re-ingestion](docs/adr/0003-chunking-and-idempotent-reingestion.md)
- [ADR 0004 — Relevance threshold gate and post-generation citation verification](docs/adr/0004-citation-verification-and-refusal-gate.md)
- [ADR 0005 — Self-hosted Langfuse local profile and lean Azure Container Apps sidecar](docs/adr/0005-langfuse-local-profile-and-azure-sidecar.md)
- [ADR 0006 — Website chat in a frame served by this app](docs/adr/0006-website-chat-in-a-frame.md)

## Project structure

```text
policydesk-rag/
├── data/corpus/               # 8 synthetic Swanvik Property Management policy docs
├── docs/
│   ├── adr/                   # 6 Architecture Decision Records
│   ├── chat-window.md         # How to add the chat to a website
│   ├── media/                 # README GIF
│   └── rag-repair.md          # A faulty assistant repaired, with scores per fix
├── evals/dataset.json         # 40 curated Q&A pairs (30 answerable, 10 unanswerable)
├── evals/followups.json       # 10 follow-up questions for the chat
├── evals/repair/              # Documents, questions and results of the repair evaluation
├── infra/                     # Terraform for Azure Container Apps (scale to zero)
├── migrations/                # Alembic schema + pgvector/tsvector + Postgres roles
├── scripts/smoke.py           # Post-deploy /health and /ask smoke check
├── src/policydesk/               # Flat application package (config, chunking, scoring, rag, api, cli)
├── tests/
│   ├── unit/                  # Pure logic, providers, auth, pipeline, CLI tests
│   ├── integration/           # API contract, 40-question eval through Postgres, roles and grants
│   ├── browser/               # The chat window in a real browser
│   └── e2e/                   # Live docker compose smoke tests
├── compose.yaml               # Postgres + migrate + app (+ optional ollama & tracing profiles)
├── Dockerfile                 # Multi-stage non-root Python 3.12 image
└── pyproject.toml             # uv, ruff, mypy --strict, pytest-cov configuration
```

## Quick start

Requires Docker with Compose v2. Zero API keys needed — defaults to the deterministic `fake` provider so the full stack boots in seconds:

```bash
cp .env.example .env
docker compose up --build
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) to ask questions, switch retrieval strategies, and inspect citations.

### Optional profiles

- **Local Ollama models (no API keys):** the first run pulls `llama3.2:3b` and `nomic-embed-text` (a few GB) before the app starts; later runs reuse the cached volume. Use a fresh database volume (`docker compose down -v`) when switching from 1536-dim to 768-dim embeddings.
  ```bash
  PROVIDER=ollama EMBEDDING_DIMENSIONS=768 docker compose --profile ollama up --build
  ```
- **Local Langfuse tracing UI (`http://127.0.0.1:3000`):** Langfuse gets its own `langfuse` database on the same Postgres. Sign up locally, create a project, put its keys in `.env` as `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`, then `docker compose up -d app` to restart the app with tracing on. Inside compose the app always sends traces to `http://langfuse:3000`; to use another Langfuse (for example Langfuse Cloud), set `COMPOSE_LANGFUSE_HOST`, because compose overrides `LANGFUSE_HOST` from `.env`.
  ```bash
  docker compose --profile tracing up --build
  ```
- **Local development & verification (`uv`):**
  ```bash
  uv sync
  uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
  ```

## API

| Method & path | Auth | What it does |
|---|---|---|
| `GET /` | none | Web UI |
| `GET /health` | none | `200` when the database answers, else `503` |
| `POST /ask` | none (rate-limited per IP) | `{"question": "...", "strategy": "section-hybrid"}` → answer, citations, cost and latency |
| `GET /site` | none | A sample website with the chat window |
| `POST /chat/ask` | none (rate-limited per IP) | `{"question": "...", "previous_question": "..."}` → answer and sources, for the chat window |
| `GET /documents` | none | Lists ingested documents with chunk counts |
| `POST /documents` | `Authorization: Bearer <key>` | JSON `{"source_id", "title", "content"}` (Markdown) |
| `POST /documents/upload` | `Authorization: Bearer <key>` | Multipart `source_id`, optional `title`, `file` (`.md` or text-based `.pdf`) |
| `DELETE /documents/{source_id}` | `Authorization: Bearer <key>` | Removes a document and its chunks |

`source_id` must match `^[a-z0-9][a-z0-9_-]{1,127}$`. Interactive docs are at `/docs`.

## What breaks & how it's handled

| Failure mode | Detection | System behavior |
|---|---|---|
| Question outside the corpus | Retrieval score below `MIN_VECTOR_SIMILARITY` / `MIN_HYBRID_VECTOR_FLOOR` | Skips LLM call, returns `refused: true`, `citations: []`, `cost_usd: 0.0` |
| On-topic question the documents don't answer (e.g. "Wi-Fi password for the rooftop lounge") | Passes the gate (it scores like a real question); the model is told to refuse when the sources don't contain the answer | Returns `refused: true`; all 10 such eval questions refused with Azure OpenAI |
| Model hallucinates or omits citations | Post-generation `verify_citations()` against retrieved chunk IDs; the eval reports the share of cited IDs that were never retrieved | Strips invalid IDs; converts uncited or empty answers to `refused: true` (`ungrounded_answer`) |
| Prompt injection inside a document | Chunks wrapped in `<source>` data delimiters with an untrusted-data system rule; `<source>` tags inside document text and headings are escaped so a document can't close its block | Instructions inside policy text are treated as data, not commands |
| Re-ingesting an updated policy doc | `SHA-256` hash of the document's text, stored per `source_id` | Unchanged files are skipped; changed files replace both chunk sets (fixed and section) atomically in one transaction |
| Over-long headings or titles | Section paths and titles clipped to the 255-character column width | Ingested normally instead of failing with a database error |
| Scanned / image-only, password-protected, damaged or oversized PDF | `pypdf` empty-text and password checks; `MAX_UPLOAD_BYTES` checked on the file part, and every request body capped before parsing | Unreadable or too-large files get `422`; bodies over the cap get `413` before anything is written to disk; the API key is checked first |
| Embedding dimension mismatch across providers | `policydesk bootstrap` inspects `pg_attribute` vector dimension | Fails fast with exact current vs. configured dimensions and recovery steps |
| Upstream LLM / embedding 429 or timeout | `tenacity` retry with exponential backoff, capped by attempts (`LLM_MAX_RETRIES`) and total time (`LLM_TOTAL_BUDGET_SECONDS`); embeddings sent in batches of 64 | Retries transient errors within budget; persistent failures and malformed provider responses return a generic `503` with `request_id` (details go to the log) and an `outcome=error` row in `query_log` |
| Public `/ask` abuse | In-memory fixed-window (60 s) rate limiter per client IP (`RATE_LIMIT_PER_MINUTE`); behind a proxy the IP comes from `X-Forwarded-For` (`TRUSTED_PROXY_HOPS`, 1 on Azure) | Returns `429 Too Many Requests` without hitting upstream providers |
| Two first-time uploads of the same `source_id` at once | Unique constraint on `documents.source_id` | The second gets `409 Conflict` and can retry |
| Slow LLM call during `/ask` | Retrieval uses its own short read session; the audit row is written after the answer | No database transaction is held open while the model generates |

## Numbers

Measured on `2026-12-13` through real Postgres (pgvector + `tsvector`, Testcontainers) with the deterministic `fake` provider over all 40 questions in `evals/dataset.json` (30 answerable, 10 unanswerable) and the `.env.example` thresholds:

- **Automated test suite:** 75 unit, contract and Testcontainers Postgres tests (Postgres tests need Docker; 2 Ragas wiring tests skip without `--extra eval`), plus 2 compose e2e tests in CI
- **Branch coverage (`src/policydesk`):** about 92% in CI (enforced floor: 80%)

### Retrieval & refusal evaluation (`evals/dataset.json`, 40 questions, `PROVIDER=fake`)

| Strategy | Retrieval Recall@5 | Citation Recall | False Refusals | Refusal Accuracy | Invalid Citations | Median Latency (ms) |
|---|---|---|---|---|---|---|
| `fixed-vector` | 96.7% | 50.0% | 50.0% | 100.0% | 0.0% | 2.9 |
| `section-vector` | 96.7% | 53.3% | 46.7% | 90.0% | 0.0% | 3.2 |
| `section-hybrid` | 100.0% | 86.7% | 13.3% | 90.0% | 0.0% | 8.9 |

How to read it: **Retrieval Recall@5** counts answerable questions where an expected document is among the 5 retrieved chunks (the corpus has only 8 documents, so this is easy). **Citation Recall** counts answerable questions that were answered with a citation to an expected document, and **False Refusals** counts answerable questions the pipeline refused (relevance gate, model refusal or missing citation). **Invalid Citations** is the share of chunk IDs the model cited that were never retrieved, measured before verification strips them; the `fake` model only cites what it was given, so it is 0% here, and it is the column to watch with a real model. The `fake` embedder is a hashing bag-of-words, so these numbers show the pipeline's behaviour, not real model quality; cost is $0 because nothing calls a paid model. The table is from 1536-dim embeddings with the `.env.example` thresholds (0.20 / 0.10); the CI test runs the same harness at 64 dims and checks floors rather than these exact values.

### With Azure OpenAI (`gpt-4o-mini` + `text-embedding-3-small`, measured `2026-12-14`)

Same 40 questions, same Postgres retrieval, with the real models and the default thresholds (`MIN_VECTOR_SIMILARITY=0.30`, `MIN_HYBRID_VECTOR_FLOOR=0.28`):

| Strategy | Citation Recall | False Refusals | Refusal Accuracy | Invalid Citations | Faithfulness | Answer Relevancy | Context Recall | Median Latency | Avg Cost / Query |
|---|---|---|---|---|---|---|---|---|---|
| `fixed-vector` | 100.0% | 0.0% | 100.0% | 0.0% | 0.967 | 0.906 | 1.000 | 6.5 s | $0.00019 |
| `section-vector` | 100.0% | 0.0% | 100.0% | 0.0% | 0.962 | 0.845 | 1.000 | 6.3 s | $0.00012 |
| `section-hybrid` | 100.0% | 0.0% | 100.0% | 0.0% | 0.958 | 0.877 | 1.000 | 5.3 s | $0.00013 |

Retrieval Recall@5 is 100% for all three. Ragas scores are means over the 30 answered questions minus the rows the judge couldn't score because it hit the deployment's rate limit (7, 4 and 6 rows). Latency is end to end from a client in India to Azure OpenAI in East US 2, mostly model generation.

How the thresholds were chosen: the gate only sees retrieval scores, so they were tuned on those. With `text-embedding-3-small`, off-topic questions ("capital of France", "reset my iPhone", a prompt-injection attempt) score at most 0.23 cosine similarity against the corpus, and the lowest answerable question scores 0.38, so 0.30 sits in the gap. The 10 unanswerable questions are about Swanvik (Wi-Fi password, penthouse rent, the CEO's salary) and score 0.34–0.63, as high as real questions, so no threshold separates them; the model's refusal rule and citation verification refuse them. The gate's job is to drop clearly off-topic questions before paying for a model call.

To compute LLM-judge Ragas metrics (**Faithfulness**, **Answer Relevancy**, **Context Recall**) and write `evals/latest_results.json`, set `PROVIDER=azure` or `PROVIDER=ollama`; the judge uses that same provider's chat and embedding models. Ragas scores only the answered questions, with the full retrieved chunk texts as context. Rows the judge can't score (bad JSON, `NaN`) are skipped and counted in the table. Set `RAGAS_DO_NOT_TRACK=true` to turn off Ragas usage telemetry.

```bash
uv sync --extra eval
uv run policydesk eval --strategies fixed-vector,section-vector,section-hybrid --ragas
```

### Chat follow-ups with Azure OpenAI (`gpt-6.1-terra` + `text-embedding-3-small`, measured `2026-12-24`)

**10 of 10 answered correctly**, each citing the expected section, in 3.2 to 4.5 s. This is one run of the ten pairs in [`evals/followups.json`](evals/followups.json), judged by reading each answer against its reference. One answer was thinner than its reference: it said the pet deposit is refundable but left out that the $150 pet fee isn't.

## Production readiness

| Quality | What's in place | Where to look |
|---|---|---|
| **Security** | Admin routes need a hashed API key; separate read, write and admin database roles; document text is treated as untrusted; CI scans for secrets, known vulnerabilities and code issues (CodeQL) and lists every dependency (SBOM); a [security policy](SECURITY.md) explains how to report a problem | [`auth.py`](src/policydesk/auth.py), [`migrations/`](migrations/), [`ci.yml`](.github/workflows/ci.yml) |
| **Resilience** | Retries within a total time budget; rate limiting; refuses rather than guesses when the answer or its citation is missing | [What breaks](#what-breaks--how-its-handled), [`providers.py`](src/policydesk/providers.py) |
| **Observability** | Latency, tokens and cost of every question, in JSON logs and an append-only table; optional Langfuse tracing | [`tracing.py`](src/policydesk/tracing.py), [`log_setup.py`](src/policydesk/log_setup.py) |
| **Scalability** | Scales to zero when idle and up to **one replica**, by design: the database runs beside the app and is temporary. Growing past it needs a managed Postgres and a shared rate limit | [`main.tf`](infra/main.tf) |
| **Maintainability** | Strict types, about 92% branch coverage, 40 evaluation questions on every pull request, and a record of each major decision | [Numbers](#numbers), [Design decisions](#design-decisions) |
| **Operational ownership** | A kill switch pauses the automation without a redeploy; a guide for health checks, logs, common faults, rollback and key changes; releases wait for CI; failure and budget alerts | [Operating the service](docs/operations.md), [Kill switch](docs/operations.md#pause-automation-kill-switch), [`deploy.yml`](.github/workflows/deploy.yml) |

Also in place:

- **Log redaction:** query strings, auth headers, API keys, emails and phone numbers are removed before a log line is written ([`test_logging.py`](tests/unit/test_logging.py)).
- **Grounding defenses:** document text is wrapped in escaped delimiters, weak matches are dropped, citations are checked after the answer is written ([`scoring.py`](src/policydesk/scoring.py)), uploads have a size limit, and the rate limit works behind a proxy.
- **CI on every pull request:** ruff, `mypy --strict`, pytest with an 80% branch coverage floor on Postgres with pgvector, 40 retrieval and refusal checks, end-to-end tests on Docker Compose ([`tests/e2e/`](tests/e2e/)), gitleaks, pip-audit, a banned-word check, a Trivy image scan and Terraform checks ([`ci.yml`](.github/workflows/ci.yml)).
- **Keyless Azure delivery:** local ports bind to `127.0.0.1`; deploys use pinned actions and Azure OIDC with no stored keys, then run a smoke test ([`infra/`](infra/), [`deploy.yml`](.github/workflows/deploy.yml), [`smoke.py`](scripts/smoke.py)).

## Deploy to Azure

You need an Azure subscription, an Azure OpenAI resource with chat and embedding deployments, and the image published to GHCR first.

1. **Publish the image.** Push a version tag (`git tag v0.1.0 && git push --tags`) or run **Deploy** manually. The workflow runs every CI check first, then pushes `ghcr.io/vivektmore/policydesk-rag`. Make the GHCR package public: the Container App pulls it without registry credentials. A tag only builds and pushes the image until you turn deploys on in step 3, so this first run doesn't touch Azure.
2. **Provision with Terraform** (scale-to-zero Container App `ca-policydesk-rag` in `rg-policydesk-rag`, plus an OIDC identity for GitHub Actions). Pass your own values on the command line or in an untracked `*.tfvars` file (git-ignored), never in the repo:
   ```bash
   cd infra
   terraform init
   terraform apply \
     -var="subscription_id=<your-subscription-id>" \
     -var="image=ghcr.io/vivektmore/policydesk-rag:<sha-tag>" \
     -var="bootstrap_api_key=<new-random-key>" \
     -var="azure_openai_endpoint=https://<your-resource>.openai.azure.com/" \
     -var="azure_openai_api_key=<key>"
   ```
   Put `budget_contact_emails = ["you@example.com"]` and `monthly_budget_amount`, in your subscription's billing currency, in that tfvars file; alerts go out at 50% and 100% of it. The app runs with `APP_ENV=production` and refuses to start with the sample values from `.env.example`.
3. **Configure GitHub.** Create a `production` environment with the secrets `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (from the Terraform outputs) and `POLICYDESK_APP_URL`. Then set the repository variable `AZURE_DEPLOY` to `true` (Settings → Secrets and variables → Actions → Variables). Later tags build, roll out a new revision and verify `/health` and `/ask` via `scripts/smoke.py`. Without the variable, a tag only publishes the image.

The default refusal thresholds are tuned for Azure OpenAI `text-embedding-3-small` (see [Numbers](#numbers)); re-tune them with `policydesk eval` if you change the embedding model or the corpus.

## Possible next steps

- Tune `MIN_VECTOR_SIMILARITY` / `MIN_HYBRID_VECTOR_FLOOR` for Ollama `nomic-embed-text` (the defaults are tuned for Azure `text-embedding-3-small`), and add off-topic questions to `evals/dataset.json` so the gate's refusals are scored, not only the model's
- Raise the Azure OpenAI rate limit or lower Ragas concurrency so every answered row gets judged
- Cross-encoder reranker over top-20 hybrid candidates for higher precision on dense multi-clause policies
- Chat memory longer than the previous question
- OCR pipeline for scanned/image-only PDF leases and addenda
- Server-Sent Events (SSE) token streaming in `/ask` and the web UI
- Document-level RBAC / multi-tenant property isolation
- **Data retention:** the query log keeps the first 200 characters of each question, which can include a tenant's own details. Before real use, agree a retention period with the client (for example 30 days, in line with GDPR or India's DPDP Act) and add a scheduled purge of old `query_log` rows.

## Adapting this for your team

This RAG service is built to swap directly onto your internal policies, SOPs, legal/HR handbooks, or customer knowledge base: ingest your Markdown/PDF corpus, re-tune refusal thresholds with `policydesk eval` for your embedding model, connect Azure OpenAI or self-hosted Ollama, add SSO/document-level RBAC if needed, and deploy into your Azure subscription via `infra/`.

## Hire me

If you're looking for an engineer to build reliable, testable AI systems and backend services:

- Upwork: [Hire me on Upwork](https://www.upwork.com/freelancers/~01415381fb8bfbf8bb)
- LinkedIn: [linkedin.com/in/vivektmore](https://www.linkedin.com/in/vivektmore/)
- Email: [vivektmore@gmail.com](mailto:vivektmore@gmail.com)
