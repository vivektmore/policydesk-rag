"""HTTP contract of the website chat: who may show it, what it returns, and its limits."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from policydesk.api import build_app
from policydesk.db import Engines
from policydesk.errors import ProviderError
from policydesk.models import AskResponse, Citation, QueryOutcome, Strategy
from policydesk.providers import FakeEmbedder, FakeLLMProvider
from policydesk.rag import RagResult
from policydesk.scoring import RetrievedChunk
from tests.conftest import make_test_settings

SITES = ("https://www.example.com", "https://shop.example.com:8443")
CHAT_FILES = ("/chat", "/chat.js", "/chat/window.js", "/chat/window.css", "/site")
PASSAGE = (
    "Approved pets require a **refundable pet deposit of $300 per pet**. " + "More text. " * 40
)


def _client(**overrides: Any) -> TestClient:
    cfg = make_test_settings(**{"chat_allowed_sites": SITES, **overrides})
    engines = Engines(read=MagicMock(), write=MagicMock())
    return TestClient(build_app(cfg, engines, embedder=FakeEmbedder(64), llm=FakeLLMProvider()))


def _result(*, refused: bool = False) -> RagResult:
    title = "Swanvik Property Management — Pet Policy"
    chunk = RetrievedChunk(7, "03-pet-policy", title, f"{title} > Pet Deposit", PASSAGE, 0.9)
    citation = Citation(
        chunk_id=7,
        source_id="03-pet-policy",
        title=title,
        section=chunk.section,
        excerpt=PASSAGE[:20],
        score=0.9,
    )
    return RagResult(
        response=AskResponse(
            request_id="req-1",
            answer="no" if refused else "The deposit is $300.",
            refused=refused,
            refusal_reason="low_relevance" if refused else None,
            strategy=Strategy.SECTION_HYBRID,
            provider="azure",
            citations=[] if refused else [citation],
            latency_ms=1.0,
            tokens_in=10,
            tokens_out=5,
            cost_usd=0.0001,
        ),
        retrieved=[chunk],
    )


@pytest.fixture
def run_rag() -> Iterator[MagicMock]:
    with (
        patch("policydesk.api.Session"),
        patch("policydesk.api.write_query_log"),
        patch("policydesk.api.run_rag", return_value=_result()) as mock,
    ):
        yield mock


def test_chat_is_off_until_a_site_is_named(run_rag: MagicMock) -> None:
    client = _client(chat_allowed_sites=())
    assert {path: client.get(path).status_code for path in CHAT_FILES} == dict.fromkeys(
        CHAT_FILES, 404
    )
    assert client.post("/chat/ask", json={"question": "Pets allowed?"}).status_code == 404
    run_rag.assert_not_called()


def test_only_named_sites_may_show_the_window() -> None:
    client = _client()
    for path in CHAT_FILES:
        res = client.get(path)
        assert res.status_code == 200, path
        assert res.headers["X-Content-Type-Options"] == "nosniff"
    policy = client.get("/chat").headers["Content-Security-Policy"].split("; ")
    assert f"frame-ancestors 'self' {SITES[0]} {SITES[1]}" in policy
    # Nothing inline and nothing from elsewhere, so text that slips into the page can't run.
    assert "default-src 'none'" in policy
    assert "script-src 'self'" in policy
    assert "unsafe" not in " ".join(policy)


def test_other_websites_get_no_cross_site_access(run_rag: MagicMock) -> None:
    client = _client()
    preflight = client.options(
        "/chat/ask",
        headers={
            "Origin": SITES[0],
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert "access-control-allow-origin" not in preflight.headers
    # A page elsewhere can send plain text without a preflight; it must not cost a model call.
    plain = client.post(
        "/chat/ask", content='{"question":"Pets?"}', headers={"Content-Type": "text/plain"}
    )
    assert plain.status_code == 422
    run_rag.assert_not_called()


def test_reply_holds_only_what_a_visitor_needs(run_rag: MagicMock) -> None:
    res = _client().post(
        "/chat/ask",
        json={"question": " And for two cats? ", "previous_question": "What is the pet deposit?"},
    )
    assert res.status_code == 200
    assert res.json() == {
        "request_id": "req-1",
        "answer": "The deposit is $300.",
        "refused": False,
        "sources": [{"title": "Pet Policy", "section": "Pet Deposit", "passage": PASSAGE.strip()}],
    }
    assert res.headers["Cache-Control"] == "no-store"
    call = run_rag.call_args.kwargs
    assert call["question"] == "And for two cats?"
    assert call["previous_question"] == "What is the pet deposit?"
    assert call["strategy"] is Strategy.SECTION_HYBRID


def test_refusal_has_no_sources(run_rag: MagicMock) -> None:
    run_rag.return_value = _result(refused=True)
    body = _client().post("/chat/ask", json={"question": "Wi-Fi password?"}).json()
    assert body["refused"] is True
    assert body["sources"] == []


@pytest.mark.parametrize("question", ["     ", "\n\n\n", "x" * 301, "", None])
def test_unusable_question_is_turned_away_before_any_work(
    question: str | None, run_rag: MagicMock
) -> None:
    client = _client(daily_question_limit=1)
    assert client.post("/chat/ask", json={"question": question}).status_code == 422
    too_long = {"question": "Pets allowed?", "previous_question": "x" * 301}
    assert client.post("/chat/ask", json=too_long).status_code == 422
    run_rag.assert_not_called()
    # And it didn't use up the day.
    assert client.post("/chat/ask", json={"question": "Pets allowed?"}).status_code == 200


def test_chat_has_its_own_visitor_limit_and_shares_the_daily_one(run_rag: MagicMock) -> None:
    client = _client(chat_rate_limit_per_minute=2, daily_question_limit=3)
    ask = {"question": "Pets allowed?"}
    codes = [client.post("/chat/ask", json=ask) for _ in range(3)]
    assert [r.status_code for r in codes] == [200, 200, 429]
    assert codes[2].json()["code"] == "rate_limit"
    with patch("policydesk.api.answer_question", return_value=_result().response):
        assert client.post("/ask", json=ask).status_code == 200  # the day's third
        full = client.post("/ask", json=ask)
    assert full.json()["code"] == "daily_limit"


def test_kill_switch_stops_the_chat_but_not_its_page(run_rag: MagicMock) -> None:
    client = _client(automation_paused=True)
    res = client.post("/chat/ask", json={"question": "Pets allowed?"})
    assert res.status_code == 503
    assert res.json()["code"] == "paused"
    run_rag.assert_not_called()
    assert client.get("/chat").status_code == 200


def test_provider_failure_is_logged_and_shows_no_detail(run_rag: MagicMock) -> None:
    run_rag.side_effect = ProviderError("secret upstream detail")
    with patch("policydesk.api.write_query_log") as log:
        res = _client().post("/chat/ask", json={"question": "Pets allowed?"})
    assert res.status_code == 503
    assert "secret" not in res.text
    assert log.call_args.kwargs["outcome"] == QueryOutcome.ERROR
