"""The website chat in a real browser: a client's site on one address, Policy Desk on another.

What these check only exists in a browser: which sites may show the window, what a strict site
policy blocks, focus, and phone size. Answers come from the ``fake`` provider.
"""

from __future__ import annotations

import http.server
import json
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import Browser, ConsoleMessage, FrameLocator, Page, expect

from policydesk.api import build_app
from policydesk.config import Settings
from policydesk.db import Engines
from policydesk.providers import FakeEmbedder, FakeLLMProvider

pytestmark = pytest.mark.browser
PICTURES = Path(__file__).resolve().parents[2] / "browser-pictures"
Serve = Callable[..., str]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class ClientSite:
    """A tiny website that isn't Policy Desk. Named as ``localhost``, unnamed as ``127.0.0.1``."""

    def __init__(self) -> None:
        self.html = ""
        self.policy = ""
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if site.policy:
                    self.send_header("Content-Security-Policy", site.policy)
                self.end_headers()
                self.wfile.write(site.html.encode())

            def log_message(self, *args: object) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        port = self._server.server_address[1]
        self.named = f"http://localhost:{port}"
        self.unnamed = f"http://127.0.0.1:{port}"

    def show(self, app: str, *, attrs: str = "", head: str = "", policy: str = "") -> None:
        self.policy = policy
        line = f'<script src="{app}/chat.js" {attrs}></script>'
        # Styles a careless site might have; none of them may reach the chat.
        clash = "" if policy else "<style>*{color:red} button{width:9px} div{display:none}</style>"
        self.html = (
            f"<!DOCTYPE html><html lang=en><head><title>Client</title>{clash}{head}{line}</head>"
            "<body><h1>A client's website</h1></body></html>"
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def client_site() -> Iterator[ClientSite]:
    site = ClientSite()
    yield site
    site.close()


@pytest.fixture
def serve(seeded_corpus: tuple[Settings, Engines], client_site: ClientSite) -> Iterator[Serve]:
    cfg, engines = seeded_corpus
    servers: list[tuple[uvicorn.Server, threading.Thread]] = []

    def _serve(**overrides: Any) -> str:
        settings = cfg.model_copy(
            update={
                "min_vector_similarity": 0.20,
                "min_hybrid_vector_floor": 0.14,
                "chat_allowed_sites": (client_site.named,),
                "chat_rate_limit_per_minute": 1000,
                **overrides,
            }
        )
        app = build_app(
            settings,
            engines,
            embedder=FakeEmbedder(cfg.embedding_dimensions),
            llm=FakeLLMProvider(),
        )
        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        servers.append((server, thread))
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "the app did not start"
            time.sleep(0.02)
        return f"http://127.0.0.1:{port}"

    yield _serve
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=10)


def _button(page: Page) -> Any:
    return page.get_by_role("button", name="Ask about our policies")


def _open(page: Page, url: str) -> FrameLocator:
    page.goto(url)
    _button(page).click()
    chat = page.frame_locator("iframe[title='Policy assistant chat']")
    expect(chat.get_by_role("heading", name="Swanvik policy assistant")).to_be_visible()
    return chat


def _ask(chat: FrameLocator, question: str) -> None:
    chat.get_by_label("Your question").fill(question)
    chat.get_by_role("button", name="Send").click()


def _picture(page: Page, name: str) -> None:
    PICTURES.mkdir(exist_ok=True)
    page.screenshot(path=PICTURES / f"{name}.png")


def test_client_site_asks_a_question_and_opens_its_source(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve(), attrs="async")
    chat = _open(page, client_site.named)
    expect(chat.get_by_label("Your question")).to_be_focused()

    chat.get_by_role("button", name="What is the pet deposit?").click()
    expect(chat.locator(".asked")).to_have_text("What is the pet deposit?")
    source = chat.locator("summary", has_text="Pet Policy: Pet Deposit and Monthly Pet Rent")
    source.click()
    passage = chat.locator("details[open] p")
    expect(passage).to_contain_text("refundable pet deposit of $300 per pet")
    expect(passage).not_to_contain_text("**")
    expect(chat.locator("#starters")).to_have_count(0)


def test_follow_up_question_uses_the_one_before(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    _ask(chat, "Can I pay rent by credit card?")
    expect(chat.locator("summary")).to_have_count(1)
    with page.expect_request("**/chat/ask") as sent:
        _ask(chat, "How much extra is that?")
    assert sent.value.post_data_json == {
        "question": "How much extra is that?",
        "previous_question": "Can I pay rent by credit card?",
    }
    expect(chat.locator(".reply").last).to_contain_text("Credit Card: 2.95% processing fee")


def test_question_outside_the_policies_gets_the_office_not_a_guess(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    _ask(chat, "What is the cryptocurrency staking yield?")
    sorry = chat.locator(".sorry")
    expect(sorry).to_contain_text("I couldn't find that in our policies")
    expect(sorry.get_by_role("link", name="555-0110")).to_be_visible()
    expect(chat.locator("details")).to_have_count(0)
    expect(chat.get_by_role("link", name="555-0142")).to_be_visible()  # emergency, always


def test_keyboard_only(page: Page, serve: Serve, client_site: ClientSite) -> None:
    client_site.show(serve())
    page.goto(client_site.named)
    page.keyboard.press("Tab")
    expect(_button(page)).to_be_focused()
    page.keyboard.press("Enter")
    chat = page.frame_locator("iframe")
    expect(chat.get_by_label("Your question")).to_be_focused()
    page.keyboard.type("What are the quiet hours?")
    page.keyboard.press("Enter")
    expect(chat.locator("summary")).to_have_count(1)
    page.keyboard.press("Escape")
    expect(page.locator("iframe")).to_be_hidden()
    expect(_button(page)).to_be_focused()
    # Opening again keeps the conversation.
    page.keyboard.press("Enter")
    expect(chat.locator(".asked")).to_have_count(1)
    expect(chat.get_by_label("Your question")).to_be_focused()


def test_enter_that_confirms_a_japanese_word_does_not_send(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    box = chat.get_by_label("Your question")
    box.fill("ペット")
    box.dispatch_event("keydown", {"key": "Enter", "isComposing": True, "bubbles": True})
    expect(chat.locator(".asked")).to_have_count(0)
    box.dispatch_event("keydown", {"key": "Enter", "isComposing": False, "bubbles": True})
    expect(chat.locator(".asked")).to_have_count(1)


def test_phone_fills_the_screen_and_keeps_the_keyboard_away(browser: Browser, serve: Serve) -> None:
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        is_mobile=True,
        device_scale_factor=2,
    )
    page = context.new_page()
    chat = _open(page, f"{serve()}/site")
    box = page.locator("iframe").bounding_box()
    assert box == {"x": 0, "y": 0, "width": 390, "height": 844}
    expect(chat.get_by_label("Your question")).not_to_be_focused()
    expect(_button(page)).to_be_hidden()
    _picture(page, "phone-1-open")
    chat.get_by_role("button", name="What is the pet deposit?").click()
    chat.locator("summary").click()
    _picture(page, "phone-2-answer")
    wide = chat.locator("html").evaluate("e => [e.scrollWidth, e.clientWidth]")
    assert wide[0] == wide[1]
    chat.get_by_role("button", name="Close chat").click()
    expect(_button(page)).to_be_visible()
    context.close()


def test_phone_on_its_side_uses_the_whole_screen(browser: Browser, serve: Serve) -> None:
    context = browser.new_context(
        viewport={"width": 844, "height": 390}, has_touch=True, is_mobile=True
    )
    page = context.new_page()
    chat = _open(page, f"{serve()}/site")
    box = page.locator("iframe").bounding_box()
    assert box == {"x": 0, "y": 0, "width": 844, "height": 390}
    expect(chat.get_by_role("button", name="Close chat")).to_be_visible()
    context.close()


def test_resident_website_at_desktop_size(browser: Browser, serve: Serve) -> None:
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    app = serve()
    page.goto(f"{app}/site")
    expect(_button(page)).to_be_visible()
    _picture(page, "desktop-1-site")
    chat = _open(page, f"{app}/site")
    _picture(page, "desktop-2-open")
    chat.get_by_role("button", name="When is rent considered late?").click()
    chat.locator("summary").first.click()
    _picture(page, "desktop-3-answer")
    _ask(chat, "What is the cryptocurrency staking yield?")
    expect(chat.locator(".sorry")).to_be_visible()
    _picture(page, "desktop-4-not-in-policies")
    page.close()


@pytest.mark.parametrize(
    ("overrides", "questions", "says"),
    [
        ({"chat_rate_limit_per_minute": 1}, 2, "a lot of questions at once"),
        ({"daily_question_limit": 1}, 2, "all the questions it can today"),
        ({"automation_paused": True}, 1, "switched off for now"),
    ],
)
def test_limits_and_the_pause_switch_say_what_to_do(
    overrides: dict[str, Any],
    questions: int,
    says: str,
    page: Page,
    serve: Serve,
    client_site: ClientSite,
) -> None:
    client_site.show(serve(**overrides))
    chat = _open(page, client_site.named)
    for number in range(questions):
        _ask(chat, "What are the quiet hours?")
        expect(chat.locator(".asked")).to_have_count(number + 1)
        expect(chat.get_by_role("button", name="Send")).to_be_enabled()
    sorry = chat.locator(".sorry")
    expect(sorry).to_contain_text(says)
    expect(sorry.get_by_role("link", name="555-0110")).to_be_visible()
    # The question is still in the box, ready to send again.
    expect(chat.get_by_label("Your question")).to_have_value("What are the quiet hours?")


def test_lost_connection_and_too_short_question(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    _ask(chat, "     ")
    expect(chat.locator(".sorry")).to_contain_text("at least 3 characters")
    page.route("**/chat/ask", lambda route: route.abort())
    _ask(chat, "What are the quiet hours?")
    expect(chat.locator(".sorry").last).to_contain_text("isn't answering right now")
    page.unroute("**/chat/ask")
    chat.get_by_role("button", name="Send").click()
    expect(chat.locator("summary")).to_have_count(1)


def test_site_that_is_not_named_gets_a_message_instead_of_the_chat(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    blocked: list[str] = []
    page.on("console", lambda m: blocked.append(m.text) if "frame-ancestors" in m.text else None)
    page.goto(client_site.unnamed)
    _button(page).click()
    expect(page.get_by_text("Opening the chat...")).to_be_visible()
    expect(page.get_by_text("taking longer than usual")).to_be_visible(timeout=15_000)
    expect(page.locator("iframe")).to_be_hidden()
    assert blocked, "the browser should have refused to show the window"
    page.get_by_role("button", name="Close").click()
    expect(page.get_by_text("taking longer than usual")).to_be_hidden()
    expect(_button(page)).to_be_focused()


def test_line_added_twice_in_the_head_gives_one_button(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    app = serve()
    client_site.show(app, head=f'<script src="{app}/chat.js"></script>')
    page.goto(client_site.named)
    expect(_button(page)).to_have_count(1)


def test_strict_site_policy_and_clashing_styles_leave_the_button_alone(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    app = serve()
    problems: list[ConsoleMessage] = []
    page.on("console", lambda m: problems.append(m) if m.type == "error" else None)
    policy = f"default-src 'self'; script-src 'self' {app}; frame-src {app}; style-src 'self'"
    looks = """b => { const s = getComputedStyle(b), r = b.getBoundingClientRect();
        return [s.position, s.backgroundColor, r.width, r.height, innerWidth - r.right] }"""
    expected = ["fixed", "rgb(29, 78, 216)", 60, 60, 20]

    client_site.show(app, policy=policy)
    chat = _open(page, client_site.named)
    assert _button(page).evaluate(looks) == expected
    assert [m.text for m in problems if "favicon" not in str(m.location)] == []
    _ask(chat, "What are the quiet hours?")
    expect(chat.locator("summary")).to_have_count(1)

    client_site.show(app)
    page.goto(client_site.named)
    assert _button(page).evaluate(looks) == expected


def test_pale_color_gets_dark_text_and_left_side_works(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve(), attrs='data-color="#ffe08a" data-side="left"')
    chat = _open(page, client_site.named)
    colors = "e => { const s = getComputedStyle(e); return [s.backgroundColor, s.color] }"
    assert chat.locator("header").evaluate(colors) == ["rgb(255, 224, 138)", "rgb(0, 0, 0)"]
    assert chat.get_by_role("button", name="Send").evaluate(colors)[1] == "rgb(0, 0, 0)"
    box = _button(page).bounding_box()
    assert box is not None and box["x"] == 20


def test_nothing_from_a_visitor_or_a_document_is_run_as_html(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    trick = "<img src=x onerror=alert(1)><b>hi</b>"
    reply = {
        "request_id": "r",
        "answer": trick,
        "refused": False,
        "sources": [{"title": trick, "section": trick, "passage": trick}],
    }
    page.route(
        "**/chat/ask",
        lambda route: route.fulfill(content_type="application/json", body=json.dumps(reply)),
    )
    _ask(chat, trick)
    expect(chat.locator(".reply").last).to_contain_text(trick)
    expect(chat.locator(".asked")).to_have_text(trick)
    expect(chat.locator("img, b")).to_have_count(0)


def test_window_stores_nothing_in_the_browser(
    page: Page, serve: Serve, client_site: ClientSite
) -> None:
    client_site.show(serve())
    chat = _open(page, client_site.named)
    _ask(chat, "What are the quiet hours?")
    expect(chat.locator("summary")).to_have_count(1)
    assert page.context.cookies() == []
    stored = chat.locator("html").evaluate("() => [localStorage.length, sessionStorage.length]")
    assert stored == [0, 0]
    expect(chat.locator("#log")).to_have_text(re.compile("quiet hours", re.IGNORECASE))
