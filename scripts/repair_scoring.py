"""Scoring rules for the repair evaluation: no model and no database."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# "50-pound", "50 lb" and "50lbs" all mean "50 pounds"
_POUNDS_RE = re.compile(r"(?<=\d)[ \u2010\u2011-]?(?:pounds?|lbs?)\b")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_NOT = r"(?:not|n't|cannot)"
# Refusals in plain words. Each needs the documents or the assistant as its subject, so that
# "you cannot list your apartment" or "water is not included" still count as answers.
_DECLINE_RES = (
    # "The provided unit listings do not include ...", whatever the documents are called
    re.compile(r"\bthe provided (?:\w+ ){1,3}?(?:do not|does not|don't|doesn't)\b"),
    re.compile(
        r"\b(?:sources|documents|policies|materials|excerpts|information)\b"
        rf"[^.]{{0,40}}?{_NOT} (?:\w+ )?"
        r"(?:mention|specify|include|contain|provide|state|say|cover|list|give|address|answer|have|"
        r"confirm|identify)"
    ),
    re.compile(
        rf"\b(?:source|document|policy|guide|index|schedule)s?\b[^.]{{0,40}}?{_NOT} (?:\w+ )?"
        r"(?:mention|specify|state|say|list)\b"
    ),
    re.compile(
        r"\bi (?:do not|don't|cannot|can't|could not|couldn't|am unable to|was unable to) "
        r"(?:\w+ )?(?:have|find|see|know|answer|determine|provide)\b"
    ),
    re.compile(rf"{_NOT} (?:\w+ )?(?:specified|mentioned|stated)\b"),
    re.compile(
        rf"{_NOT} (?:\w+ )?(?:listed|given|included|provided) in the (?:provided|sources)\b"
    ),
    re.compile(r"\bno (?:\w+ ){0,2}?(?:information|details|mention|record)\b"),
)


@dataclass(frozen=True)
class RepairQuestion:
    id: str
    question: str
    # Every group is needed for a right answer; any spelling in a group counts.
    facts: tuple[tuple[str, ...], ...]
    # Values from superseded documents that a right answer must not contain.
    outdated: tuple[str, ...]
    answerable: bool
    held_back: bool


class Cause(StrEnum):
    NOT_RETRIEVED = "not retrieved"
    OUT_OF_DATE = "out-of-date source"
    ANSWERED_WRONGLY = "retrieved but answered wrongly"
    WRONGLY_REFUSED = "retrieved but refused"
    SHOULD_HAVE_REFUSED = "should have refused"


@dataclass(frozen=True)
class Tally:
    correct: int
    answerable: int
    out_of_date: int
    made_up: int
    unanswerable: int
    wrongly_refused: int
    errors: int


def _normalize(text: str) -> str:
    plain = text.replace("\u2019", "'").replace("*", "").lower()
    return _POUNDS_RE.sub(" pounds", " ".join(_THOUSANDS_RE.sub("", plain).split()))


def contains_value(text: str, value: str) -> bool:
    """True if ``value`` stands on its own in ``text`` ($35 is not in $350 or $35.50)."""
    wanted = re.escape(_normalize(value))
    pattern = rf"(?<![a-z0-9])(?<!\d\.){wanted}(?![a-z0-9]|\.\d)"
    return re.search(pattern, _normalize(text)) is not None


def declined(answer: str, refused: bool) -> bool:
    """True if the assistant refused, by flag or in plain words in its first sentence."""
    text = _normalize(answer)
    if refused or not text:
        return True
    first = _SENTENCE_END_RE.split(text, maxsplit=1)[0]
    return any(pattern.search(first) for pattern in _DECLINE_RES)


def _has_facts(q: RepairQuestion, text: str) -> bool:
    return all(any(contains_value(text, v) for v in group) for group in q.facts)


def judge(
    q: RepairQuestion, answer: str, refused: bool, retrieved_texts: Sequence[str]
) -> Cause | None:
    """Return why an answer failed, or None if it is correct."""
    said_no = declined(answer, refused)
    if not q.answerable:
        return None if said_no else Cause.SHOULD_HAVE_REFUSED
    if not refused and any(contains_value(answer, v) for v in q.outdated):
        return Cause.OUT_OF_DATE
    if not refused and _has_facts(q, answer):
        return None
    if not _has_facts(q, "\n".join(retrieved_texts)):
        return Cause.NOT_RETRIEVED
    return Cause.WRONGLY_REFUSED if said_no else Cause.ANSWERED_WRONGLY


def tally(results: Sequence[tuple[RepairQuestion, Cause | None]], errors: int) -> Tally:
    causes = [cause for _, cause in results]
    answerable = sum(q.answerable for q, _ in results)
    return Tally(
        correct=sum(q.answerable and cause is None for q, cause in results),
        answerable=answerable,
        out_of_date=causes.count(Cause.OUT_OF_DATE),
        made_up=causes.count(Cause.SHOULD_HAVE_REFUSED),
        unanswerable=len(results) - answerable,
        wrongly_refused=causes.count(Cause.WRONGLY_REFUSED),
        errors=errors,
    )


def load_questions(path: Path) -> list[RepairQuestion]:
    return [
        RepairQuestion(
            id=item["id"],
            question=item["question"],
            facts=tuple(tuple(group) for group in item["facts"]),
            outdated=tuple(item["outdated"]),
            answerable=item["answerable"],
            held_back=item["held_back"],
        )
        for item in json.loads(path.read_text(encoding="utf-8"))
    ]
