"""The repair documents and questions must agree, or the scores mean nothing."""

from __future__ import annotations

import json
import re

import pytest

from scripts.repair_scoring import (
    Cause,
    RepairQuestion,
    contains_value,
    declined,
    judge,
    load_questions,
)
from tests.conftest import REPO_ROOT

REPAIR_DIR = REPO_ROOT / "evals" / "repair"
BUILDINGS = ("Swanvik Commons", "Swanvik Terrace")
_CODE_RE = re.compile(r"\bSW-\d{3}\b|\bunit type [A-Z]\d|\bclause \d+\.\d", re.IGNORECASE)


@pytest.fixture(scope="module")
def questions() -> list[RepairQuestion]:
    return load_questions(REPAIR_DIR / "dataset.json")


def _docs(kind: str) -> dict[str, str]:
    paths = sorted((REPAIR_DIR / "corpus" / kind).glob("*.md"))
    return {p.stem: p.read_text(encoding="utf-8") for p in paths}


def _building_text(doc: str, building: str) -> str:
    """The part of a document under one building's ## heading."""
    return "\n".join(
        part for part in re.split(r"^## ", doc, flags=re.MULTILINE) if part.startswith(building)
    )


def test_question_counts(questions: list[RepairQuestion]) -> None:
    held_back = [q for q in questions if q.held_back]
    assert len({q.id for q in questions}) == len(questions) == 40
    assert sum(q.answerable for q in questions) == 30
    assert (len(held_back), sum(q.answerable for q in held_back)) == (10, 7)


def test_every_fact_is_in_one_current_document(questions: list[RepairQuestion]) -> None:
    docs = _docs("current")
    for q in questions:
        assert bool(q.facts) is q.answerable, q.id
        if q.answerable:
            assert any(
                all(any(contains_value(text, v) for v in group) for group in q.facts)
                for text in docs.values()
            ), q.id


def test_outdated_values_are_only_in_superseded_documents(questions: list[RepairQuestion]) -> None:
    current, superseded = _docs("current"), _docs("superseded")
    for q in questions:
        for value in q.outdated:
            assert any(contains_value(t, value) for t in superseded.values()), (q.id, value)
            assert not any(contains_value(t, value) for t in current.values()), (q.id, value)
    assert sum(bool(q.outdated) for q in questions) >= 8


def test_building_questions_have_a_different_answer_in_the_other_building(
    questions: list[RepairQuestion],
) -> None:
    checked = 0
    for q in questions:
        named = [b for b in BUILDINGS if b in q.question]
        if not q.answerable or len(named) != 1:
            continue
        other = next(b for b in BUILDINGS if b not in named)
        values = q.facts[0]
        docs = [
            d
            for d in _docs("current").values()
            if any(contains_value(_building_text(d, named[0]), v) for v in values)
        ]
        assert docs, q.id
        assert not any(contains_value(_building_text(d, other), v) for d in docs for v in values)
        checked += 1
    assert checked >= 8


def test_exact_code_questions(questions: list[RepairQuestion]) -> None:
    assert sum(bool(_CODE_RE.search(q.question)) for q in questions if q.answerable) >= 6


def test_documents() -> None:
    current, superseded = _docs("current"), _docs("superseded")
    assert (len(current), len(superseded)) == (17, 3)
    assert {name.removesuffix("-2025") for name in superseded} <= set(current)
    assert all(name.endswith("-2025") for name in superseded)
    for name, text in {**current, **superseded}.items():
        assert 1300 <= len(text) <= 6000, (name, len(text))
        body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
        assert not any(b in body for b in BUILDINGS), name


@pytest.mark.parametrize("name", ["results.json", "results_held_back.json"])
def test_recorded_results_match_the_scoring_rules(
    name: str, questions: list[RepairQuestion]
) -> None:
    """Published counts must follow from the published answers and today's rules."""
    by_id = {q.id: q for q in questions}
    results = json.loads((REPAIR_DIR / name).read_text(encoding="utf-8"))
    for step in results["steps"]:
        for a in step["answers"]:
            if a["cause"] == "error":
                continue
            q = by_id[a["id"]]
            if q.answerable:
                # Without the retrieved text only these two verdicts can be worked out again.
                again = judge(q, a["answer"], a["refused"], [])
                assert (again is None) is (a["cause"] is None), a["answer"]
                assert (again is Cause.OUT_OF_DATE) is (a["cause"] == Cause.OUT_OF_DATE)
            else:
                made_up = not declined(a["answer"], a["refused"])
                assert (a["cause"] == Cause.SHOULD_HAVE_REFUSED) is made_up, a["answer"]
        for number, counts in enumerate(step["runs"], start=1):
            rows = [a for a in step["answers"] if a["run"] == number]
            right = [a for a in rows if a["cause"] is None and by_id[a["id"]].answerable]
            assert counts["correct"] == len(right)
            for key, cause in (
                ("out_of_date", Cause.OUT_OF_DATE),
                ("made_up", Cause.SHOULD_HAVE_REFUSED),
                ("wrongly_refused", Cause.WRONGLY_REFUSED),
            ):
                assert counts[key] == sum(a["cause"] == cause for a in rows)
