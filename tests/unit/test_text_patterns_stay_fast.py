"""Text patterns that read visitors' words must not slow down on input made to hurt them."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from policydesk.providers import FakeLLMProvider
from policydesk.rag import build_user_prompt
from policydesk.scoring import mask_question_preview

N = 40_000


@pytest.mark.parametrize(
    ("work", "hostile"),
    [
        (lambda t: build_user_prompt(t, []), "<" + " " * N + "x"),
        (mask_question_preview, "%" * N),
        (mask_question_preview, "a@" + "a." * N),
        (lambda t: FakeLLMProvider().generate("s", t), '<source id="0"' * (N // 10)),
        (lambda t: FakeLLMProvider().generate("s", t), '<source id="0">a' * (N // 10)),
    ],
    ids=["source-tag", "email-name", "email-host", "open-source", "unclosed-source"],
)
def test_hostile_text_is_handled_in_linear_time(
    work: Callable[[str], object], hostile: str
) -> None:
    started = time.perf_counter()
    work(hostile)
    assert time.perf_counter() - started < 0.5


def test_masking_still_covers_ordinary_addresses() -> None:
    text = "Write to first.last+rent@mail.swanvik.example.com, or call 555-0110."
    assert mask_question_preview(text) == "Write to [redacted-email], or call [redacted-phone]."
