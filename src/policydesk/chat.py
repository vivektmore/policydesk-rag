"""The website chat: its files, the header that names who may show it, and its short reply."""

from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from policydesk.config import Settings
from policydesk.models import ChatReply, ChatRequest, ChatSource
from policydesk.rag import RagResult

_STATIC = Path(__file__).resolve().parent / "static" / "chat"
_HTML = "text/html; charset=utf-8"
_JS = "text/javascript; charset=utf-8"
_CSS = "text/css; charset=utf-8"
# The script line on a client's site never changes, so browsers must look for updates.
_CACHE = "public, max-age=3600"


def _window_policy(sites: tuple[str, ...]) -> str:
    return "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            " ".join(["frame-ancestors 'self'", *sites]),
        ]
    )


def chat_reply(result: RagResult) -> ChatReply:
    """Keep what a visitor needs; leave out cost, tokens, provider, scores and chunk numbers."""
    found = {c.chunk_id: c for c in result.retrieved}
    return ChatReply(
        request_id=result.response.request_id,
        answer=result.response.answer,
        refused=result.response.refused,
        sources=[
            ChatSource(
                title=c.title.rsplit(" — ", 1)[-1],
                section=c.section.removeprefix(c.title).removeprefix(" > "),
                passage=found[c.chunk_id].content.strip(),
            )
            for c in result.response.citations
        ],
    )


def add_chat_routes(
    app: FastAPI,
    settings: Settings,
    answer: Callable[[ChatRequest, Request], ChatReply | JSONResponse],
) -> None:
    """Add the chat to the app. Without a named site there are no routes, so all answer 404."""
    if not settings.chat_allowed_sites:
        return

    def _file(path: str, name: str, media_type: str, headers: dict[str, str]) -> None:
        body = (_STATIC / name).read_text(encoding="utf-8")
        all_headers = {"X-Content-Type-Options": "nosniff", **headers}

        def _serve() -> Response:
            return Response(body, media_type=media_type, headers=all_headers)

        app.add_api_route(path, _serve, methods=["GET"], include_in_schema=False)

    window = {
        "Content-Security-Policy": _window_policy(settings.chat_allowed_sites),
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-cache",
    }
    _file("/chat", "window.html", _HTML, window)
    _file("/chat/window.js", "window.js", _JS, {"Cache-Control": _CACHE})
    _file("/chat/window.css", "window.css", _CSS, {"Cache-Control": _CACHE})
    _file("/chat.js", "button.js", _JS, {"Cache-Control": _CACHE})
    _file("/site", "site.html", _HTML, {"Cache-Control": "no-cache"})

    @app.post("/chat/ask", response_model=ChatReply)
    def chat_ask(
        body: ChatRequest, request: Request, response: Response
    ) -> ChatReply | JSONResponse:
        response.headers["Cache-Control"] = "no-store"
        return answer(body, request)
