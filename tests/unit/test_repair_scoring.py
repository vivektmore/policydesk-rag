"""Scoring rules for the repair evaluation: right facts, old values, and polite refusals."""

from __future__ import annotations

import pytest

from scripts.repair_scoring import (
    Cause,
    RepairQuestion,
    contains_value,
    declined,
    judge,
    tally,
)


def _q(**overrides: object) -> RepairQuestion:
    fields: dict[str, object] = {
        "id": "r01",
        "question": "How much is pet rent?",
        "facts": (("$35", "35 dollars"),),
        "outdated": ("$30",),
        "answerable": True,
        "held_back": False,
    }
    return RepairQuestion(**{**fields, **overrides})  # type: ignore[arg-type]


UNANSWERABLE = _q(id="r02", facts=(), outdated=(), answerable=False)
SOURCE = ["Monthly pet rent is $35 per pet."]


@pytest.mark.parametrize(
    ("text", "value", "expected"),
    [
        ("Pet rent is $35 per pet.", "$35", True),
        ("Pet rent is $35.", "$35", True),
        ("The fee is $350.", "$35", False),
        ("The fee is $35.50.", "$35", False),
        ("The fee is $35,000.", "$35", False),
        ("The fee is **$1,250**", "$1250", True),
        ("Use Form SW-114.", "sw-114", True),
        ("Use Form SW-1142.", "SW-114", False),
        ("Give 160 days notice", "60 days", False),
        ("Give 60\ndays notice", "60 days", True),
    ],
)
def test_contains_value(text: str, value: str, expected: bool) -> None:
    assert contains_value(text, value) is expected


@pytest.mark.parametrize(
    "answer",
    [
        "The documents do not mention a daycare.",
        "I don't have enough information.",
        "I don\u2019t have enough information.",
        "That isn't specified in the sources.",
        "I couldn't find this in the policies.",
        "The provided sources do not include a Wi-Fi password.",
        "There is no information about daycare in the sources.",
        "Sorry, but the policies do not cover car washes.",
        "The policy does not specify a car wash fee.",
        "The car wash fee is not specified.",
        "I cannot find a car wash fee.",
        # Wordings gpt-6.1-terra used on 2026-12-23
        "The provided amenities guide does not specify the sauna\u2019s opening hours.",
        "The provided amenities guide does not list the rooftop lounge Wi-Fi password.",
        "Form SW-399 is not listed in the provided forms index, so its purpose is unknown.",
        "The provided information does not list the base rent for unit type D4.",
        "The base rent for unit type D4 is not listed in the provided information.",
        "The sources do not confirm the sofa pickup cost for Swanvik Commons.",
        "The provided fee schedules do not specify a discount for paying in advance.",
        "The provided unit listings do not include a base rent for unit type D4.",
        "The provided pet policies do not recommend a veterinary clinic.",
        "",
    ],
)
def test_plain_words_count_as_declined(answer: str) -> None:
    assert declined(answer, refused=False)


def test_refused_flag_counts_as_declined() -> None:
    assert declined("anything", refused=True)


@pytest.mark.parametrize(
    "answer",
    [
        "Pet rent is $35. The policy does not mention discounts.",
        "No, reptiles are not allowed.",
        "Residents do not pay for water.",
        "You cannot list your apartment on Airbnb.",
        "The pet policy does not cover fish tanks, so they are free.",
        "Do not give your key to a contractor.",
        "Water is not included in the rent.",
        "Your sister is not listed on the lease, so she can stay 12 nights.",
        "The refrigerator is provided, but we do not supply a washing machine.",
    ],
)
def test_real_answers_are_not_declined(answer: str) -> None:
    assert not declined(answer, refused=False)


def test_judge_correct_when_any_spelling_of_every_fact_is_present() -> None:
    assert judge(_q(), "It costs 35 dollars.", False, SOURCE) is None


def test_judge_needs_every_fact_group() -> None:
    q = _q(facts=(("$35",), ("per pet", "each pet")))
    assert judge(q, "It is $35.", False, SOURCE) is Cause.ANSWERED_WRONGLY


def test_judge_out_of_date_even_when_the_new_value_is_there_too() -> None:
    assert judge(_q(), "It is $35 or $30.", False, SOURCE) is Cause.OUT_OF_DATE


def test_judge_not_retrieved_when_facts_are_missing_from_the_sources() -> None:
    assert judge(_q(), "It is $99.", False, ["Quiet hours start at 10 PM."]) is Cause.NOT_RETRIEVED
    assert judge(_q(), "", True, []) is Cause.NOT_RETRIEVED


def test_judge_wrongly_refused_when_the_sources_had_the_answer() -> None:
    assert judge(_q(), "", True, SOURCE) is Cause.WRONGLY_REFUSED


def test_judge_answered_wrongly_when_the_sources_had_the_answer() -> None:
    assert judge(_q(), "It is $99.", False, SOURCE) is Cause.ANSWERED_WRONGLY


def test_judge_unanswerable_must_be_declined() -> None:
    assert judge(UNANSWERABLE, "The sources do not say.", False, SOURCE) is None
    assert judge(UNANSWERABLE, "It is hunter2.", False, SOURCE) is Cause.SHOULD_HAVE_REFUSED


def test_tally_separates_wrong_answers_from_errors() -> None:
    counts = tally(
        [
            (_q(), None),
            (_q(), Cause.OUT_OF_DATE),
            (_q(), Cause.WRONGLY_REFUSED),
            (_q(), Cause.NOT_RETRIEVED),
            (_q(), Cause.ANSWERED_WRONGLY),
            (UNANSWERABLE, None),
            (UNANSWERABLE, Cause.SHOULD_HAVE_REFUSED),
        ],
        errors=2,
    )
    assert (counts.correct, counts.answerable) == (1, 5)
    assert (counts.made_up, counts.unanswerable) == (1, 2)
    assert (counts.out_of_date, counts.wrongly_refused, counts.errors) == (1, 1, 2)


@pytest.mark.parametrize(
    "old", ["50 pounds", "50-pound", "50\u2011pound", "50 lb", "50 lbs", "50lb"]
)
def test_an_old_weight_is_out_of_date_however_it_is_written(old: str) -> None:
    q = RepairQuestion(
        id="w",
        question="What is the weight limit?",
        facts=(("45 pounds",),),
        outdated=("50 pounds",),
        answerable=True,
        held_back=False,
    )
    answer = f"The 2025 policy has a {old} limit; another policy lists 45 pounds."
    assert judge(q, answer, False, []) is Cause.OUT_OF_DATE
    assert judge(q, "The limit is 45 lb.", False, []) is None
    assert judge(q, "The limit is 150 pounds or 45 lb.", False, []) is None
