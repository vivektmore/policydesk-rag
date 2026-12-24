"""FastAPI application: grounded Q&A, document ingestion, health check, and lightweight UI."""

import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from policydesk.auth import DailyLimit, RateLimiter, parse_bearer, verify_api_key
from policydesk.chat import add_chat_routes, chat_reply
from policydesk.config import Settings
from policydesk.db import Engines
from policydesk.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    PolicyDeskError,
    ProviderError,
    ValidationError,
)
from policydesk.ingest import (
    SOURCE_ID_RE,
    delete_document,
    extract_pdf_text,
    extract_title,
    ingest_document,
    list_documents,
)
from policydesk.models import (
    AskRequest,
    AskResponse,
    ChatReply,
    ChatRequest,
    ChunkingMode,
    DocumentListResponse,
    IngestRequest,
    IngestResult,
    QueryOutcome,
    Strategy,
)
from policydesk.providers import Embedder, LLMProvider, build_providers
from policydesk.rag import (
    answer_question,
    make_retrieve,
    outcome_for,
    run_rag,
    write_query_log,
)
from policydesk.retrieval import retriever_for
from policydesk.scoring import RetrievedChunk
from policydesk.tracing import Tracer

logger = logging.getLogger("policydesk.api")
_STATIC_HTML = Path(__file__).resolve().parent / "static" / "index.html"


def _status_for(exc: PolicyDeskError) -> int:
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ValidationError):
        return 422
    if isinstance(exc, PermissionDeniedError):
        return 401
    if isinstance(exc, ConflictError):
        return 409
    if isinstance(exc, ProviderError):
        return 503
    return 500


_MULTIPART_OVERHEAD_BYTES = 64 * 1024


class BodySizeLimitMiddleware:
    """Reject request bodies over ``max_bytes`` before the framework parses or spools them.

    Checks the declared Content-Length (servers stop reading at that length); a chunked body
    is read here up to the limit and replayed to the app.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = None
        for name, value in scope["headers"]:
            if name == b"content-length" and value.isdigit():
                declared = int(value)
        if declared is not None:
            if declared > self.max_bytes:
                await self._reject(send)
                return
            await self.app(scope, receive, send)
            return

        # No Content-Length (chunked): read the body here, bounded, then replay it.
        messages: list[Message] = []
        received = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            if received > self.max_bytes:
                await self._reject(send)
                return
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)

    async def _reject(self, send: Send) -> None:
        response = JSONResponse(
            {"error": f"request body exceeds {self.max_bytes} bytes"}, status_code=413
        )
        await response({"type": "http"}, _empty_receive, send)


async def _empty_receive() -> Message:  # pragma: no cover - never awaited by JSONResponse
    return {"type": "http.disconnect"}


def _client_key(request: Request, trusted_proxy_hops: int) -> str:
    """Rate-limit key: the client IP as seen by the outermost trusted proxy.

    Each trusted proxy appends the address it received the request from, so the entry
    ``trusted_proxy_hops`` from the right is the real client; anything further left is
    client-supplied and ignored.
    """
    peer = request.client.host if request.client else "unknown"
    if trusted_proxy_hops <= 0:
        return peer
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if len(hops) < trusted_proxy_hops:
        return peer
    return hops[-trusted_proxy_hops]


class _SessionScopedRetriever:
    """Runs one retrieval in its own short read-only session.

    /ask must not hold a database transaction open while the LLM call runs, so
    retrieval opens and closes its own session and the query_log row is written
    afterwards in a separate transaction.
    """

    def __init__(self, engines: Engines, strategy: Strategy, rrf_k: int) -> None:
        self._engines = engines
        self._inner = retriever_for(strategy, rrf_k=rrf_k)

    def retrieve(
        self,
        session: Session | None,
        *,
        question: str,
        query_vector: list[float],
        chunking_mode: ChunkingMode,
        top_k: int,
    ) -> list[RetrievedChunk]:
        with Session(self._engines.read) as scoped:
            return self._inner.retrieve(
                scoped,
                question=question,
                query_vector=query_vector,
                chunking_mode=chunking_mode,
                top_k=top_k,
            )


def build_app(
    settings: Settings,
    engines: Engines,
    *,
    embedder: Embedder | None = None,
    llm: LLMProvider | None = None,
    limiter: RateLimiter | None = None,
    tracer: Tracer | None = None,
) -> FastAPI:
    """Create the FastAPI app with explicit dependencies (no globals)."""
    default_embedder, default_llm = build_providers(settings)
    active_embedder = embedder or default_embedder
    active_llm = llm or default_llm
    active_limiter = limiter or RateLimiter(settings.rate_limit_per_minute)
    chat_limiter = RateLimiter(settings.chat_rate_limit_per_minute)
    daily_limit = DailyLimit(settings.daily_question_limit)
    active_tracer = tracer or Tracer(settings)

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        active_tracer.shutdown()

    app = FastAPI(title="Swanvik Policy Desk", version="0.2.0", lifespan=_lifespan)
    # Hard cap on every request body: the largest legitimate one is an upload plus form overhead.
    app.add_middleware(
        BodySizeLimitMiddleware, max_bytes=settings.max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
    )

    @app.exception_handler(PolicyDeskError)
    async def _domain_error_handler(_: Request, exc: PolicyDeskError) -> JSONResponse:
        status = _status_for(exc)
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
        body: dict[str, str] = {"error": str(exc)}
        if isinstance(exc, ProviderError):
            # Provider detail can quote raw model output: log it, don't show it to the public.
            logger.warning(
                "provider error",
                extra={"fields": {"request_id": exc.request_id, "detail": str(exc)}},
            )
            body = {"error": "the AI provider is unavailable, please try again shortly"}
            if exc.request_id:
                body["request_id"] = exc.request_id
                headers = {"X-Request-ID": exc.request_id}
        return JSONResponse(body, status_code=status, headers=headers)

    @app.exception_handler(Exception)
    async def _unexpected_error_handler(_: Request, exc: Exception) -> JSONResponse:
        req_id = uuid.uuid4().hex
        logger.exception("unhandled API error", extra={"fields": {"request_id": req_id}})
        return JSONResponse(
            {"error": f"internal error (request {req_id})"},
            status_code=500,
        )

    def _require_key(authorization: str | None) -> str:
        token = parse_bearer(authorization)
        if token is None:
            raise PermissionDeniedError("missing or invalid API key")
        with Session(engines.read) as session:
            actor = verify_api_key(session, token)
        if actor is None:
            raise PermissionDeniedError("missing or invalid API key")
        return actor

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_STATIC_HTML.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            with engines.read.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception as exc:
            logger.warning("health check failed", extra={"fields": {"error": type(exc).__name__}})
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse(
            {
                "status": "ok",
                "provider": active_llm.name,
                "automation": "paused" if settings.automation_paused else "on",
            }
        )

    def _why_not_now(request: Request, limiter: RateLimiter) -> JSONResponse | None:
        """Checks before any paid work: the caller's limit, the kill switch, the day's limit."""
        client_ip = _client_key(request, settings.trusted_proxy_hops)
        now_mono = time.monotonic()
        if not limiter.allow(client_ip, now_mono):
            return JSONResponse(
                {"error": "rate limit exceeded", "code": "rate_limit"},
                status_code=429,
                headers={"Retry-After": str(limiter.retry_after(client_ip, now_mono))},
            )
        if settings.automation_paused:
            # Kill switch: no retrieval, no model call, nothing logged as an answer.
            return JSONResponse(
                {
                    "error": "answers are paused; please contact the office directly",
                    "code": "paused",
                },
                status_code=503,
            )
        now = datetime.now(UTC)
        if not daily_limit.allow(now):
            logger.warning("daily question limit reached")
            return JSONResponse(
                {"error": "the daily question limit is reached", "code": "daily_limit"},
                status_code=429,
                headers={"Retry-After": str(daily_limit.retry_after(now))},
            )
        return None

    @app.post("/ask", response_model=AskResponse)
    def ask(body: AskRequest, request: Request, response: Response) -> AskResponse | JSONResponse:
        if (stopped := _why_not_now(request, active_limiter)) is not None:
            return stopped
        now = datetime.now(UTC)
        try:
            result = answer_question(
                None,
                question=body.question,
                strategy=body.strategy,
                settings=settings,
                embedder=active_embedder,
                llm=active_llm,
                tracer=active_tracer,
                now=now,
                retriever=_SessionScopedRetriever(engines, body.strategy, settings.rrf_k),
                record_log=False,
            )
        except ProviderError as exc:
            if exc.request_id is None:
                exc.request_id = uuid.uuid4().hex
            _log_query(body, exc.request_id, now, QueryOutcome.ERROR, None)
            raise
        _log_query(body, result.request_id, now, outcome_for(result), result)
        response.headers["X-Request-ID"] = result.request_id
        return result

    def _log_query(
        body: AskRequest,
        request_id: str,
        now: datetime,
        outcome: QueryOutcome,
        result: AskResponse | None,
    ) -> None:
        # A failed audit write must not lose an answer the caller already paid for.
        try:
            with Session(engines.read) as session, session.begin():
                write_query_log(
                    session,
                    request_id=request_id,
                    question=body.question,
                    strategy=body.strategy,
                    provider=active_llm.name,
                    now=now,
                    outcome=outcome,
                    response=result,
                )
        except Exception as exc:
            logger.warning(
                "query_log write failed",
                extra={"fields": {"request_id": request_id, "error": type(exc).__name__}},
            )

    def _answer_chat(body: ChatRequest, request: Request) -> ChatReply | JSONResponse:
        if (stopped := _why_not_now(request, chat_limiter)) is not None:
            return stopped
        strategy = Strategy.SECTION_HYBRID
        logged = AskRequest(question=body.question, strategy=strategy)
        now = datetime.now(UTC)
        retriever = _SessionScopedRetriever(engines, strategy, settings.rrf_k)
        try:
            result = run_rag(
                question=body.question,
                previous_question=body.previous_question,
                strategy=strategy,
                settings=settings,
                embedder=active_embedder,
                llm=active_llm,
                tracer=active_tracer,
                retrieve=make_retrieve(None, strategy, settings, retriever),
            )
        except ProviderError as exc:
            if exc.request_id is None:
                exc.request_id = uuid.uuid4().hex
            _log_query(logged, exc.request_id, now, QueryOutcome.ERROR, None)
            raise
        response = result.response
        _log_query(logged, response.request_id, now, outcome_for(response), response)
        return chat_reply(result)

    add_chat_routes(app, settings, _answer_chat)

    @app.get("/documents", response_model=DocumentListResponse)
    def get_documents() -> DocumentListResponse:
        with Session(engines.read) as session:
            return DocumentListResponse(documents=list_documents(session))

    def _key_dependency(authorization: str | None = Header(default=None)) -> None:
        # Dependencies run before body validation, so a caller without a key gets a 401,
        # not a 422 that describes the request schema.
        _require_key(authorization)

    @app.post("/documents", response_model=IngestResult, dependencies=[Depends(_key_dependency)])
    def post_document_json(body: IngestRequest) -> IngestResult:
        with Session(engines.write) as session, session.begin():
            return ingest_document(
                session,
                active_embedder,
                source_id=body.source_id,
                title=body.title,
                content=body.content,
                content_type="text/markdown",
                now=datetime.now(UTC),
            )

    @app.post(
        "/documents/upload",
        response_model=IngestResult,
        dependencies=[Depends(_key_dependency)],
    )
    async def upload_document(
        source_id: str = Form(...),
        title: str | None = Form(default=None),
        file: UploadFile = File(...),  # noqa: B008
    ) -> IngestResult:
        if not SOURCE_ID_RE.match(source_id):
            raise ValidationError("source_id must match ^[a-z0-9][a-z0-9_-]{1,127}$")
        # The middleware caps the whole body; read one byte past the file limit so the
        # file part is checked exactly without loading more of it into memory.
        raw = await file.read(settings.max_upload_bytes + 1)
        if len(raw) > settings.max_upload_bytes:
            raise ValidationError(f"file exceeds {settings.max_upload_bytes} byte limit")
        filename = (file.filename or "").lower()
        is_pdf = filename.endswith(".pdf") or file.content_type == "application/pdf"
        # PDF parsing, embedding and DB writes are blocking: keep them off the event loop.
        return await run_in_threadpool(_ingest_upload, source_id, title, raw, is_pdf)

    def _ingest_upload(source_id: str, title: str | None, raw: bytes, is_pdf: bool) -> IngestResult:
        if is_pdf:
            text_content = extract_pdf_text(raw)
            content_type = "application/pdf"
        else:
            try:
                text_content = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError("text upload must be valid UTF-8") from exc
            content_type = "text/markdown"
        resolved_title = (title or "").strip() or extract_title(text_content, fallback=source_id)
        with Session(engines.write) as session, session.begin():
            return ingest_document(
                session,
                active_embedder,
                source_id=source_id,
                title=resolved_title,
                content=text_content,
                content_type=content_type,
                now=datetime.now(UTC),
            )

    @app.delete("/documents/{source_id}", status_code=204)
    def remove_document(
        source_id: str,
        authorization: str | None = Header(default=None),
    ) -> Response:
        _require_key(authorization)
        with Session(engines.write) as session, session.begin():
            delete_document(session, source_id)
        return Response(status_code=204)

    return app
