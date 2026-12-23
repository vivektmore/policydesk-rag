"""The repair evaluation end to end on real Postgres with the fake provider."""

from __future__ import annotations

import itertools
import json
from dataclasses import astuple
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from policydesk.config import Settings
from policydesk.db import Document, Engines
from policydesk.errors import ProviderError
from policydesk.providers import FakeEmbedder, FakeLLMProvider, LLMResult
from scripts import repair_eval
from scripts.repair_eval import FIXES, RepairConfig, ladder, measure, repair_index
from tests.conftest import make_test_settings

ORDER = tuple(FIXES)


def test_ladder_adds_one_fix_per_step() -> None:
    configs = [config for _, config in ladder(ORDER)]
    assert len(configs) == 5
    assert not any(astuple(configs[0]))
    assert all(astuple(configs[-1]))
    for before, after in itertools.pairwise(configs):
        changed = [a != b for a, b in zip(astuple(before), astuple(after), strict=True)]
        assert sum(changed) == 1


def test_ladder_rejects_unknown_and_repeated_fixes() -> None:
    for order in (["reranker"], ["grounded", "grounded"]):
        with pytest.raises(ValueError, match="fixes"):
            ladder(order)


@pytest.mark.postgres
def test_index_has_superseded_documents_only_as_found(
    pg_container_settings: tuple[Settings, Engine, Engines],
) -> None:
    cfg, engine, _ = pg_container_settings
    embedder = FakeEmbedder(cfg.embedding_dimensions)

    def indexed(config: RepairConfig) -> set[str]:
        with Session(engine) as session, repair_index(session, config, embedder):
            return set(session.scalars(select(Document.source_id)))

    as_found = indexed(RepairConfig())
    assert {"pet-policy", "pet-policy-2025"} <= as_found
    fixed = indexed(RepairConfig(current_only=True))
    assert "pet-policy" in fixed
    assert not any(source.endswith("-2025") for source in fixed)
    with Session(engine) as session:
        assert "pet-policy" not in set(session.scalars(select(Document.source_id)))


@pytest.mark.postgres
def test_measure_records_every_answer_for_every_step(
    pg_container_settings: tuple[Settings, Engine, Engines], tmp_path: Path
) -> None:
    cfg, engine, _ = pg_container_settings
    results = measure(
        engine,
        cfg,
        FakeEmbedder(cfg.embedding_dimensions),
        FakeLLMProvider(),
        steps=ladder(ORDER),
        runs=1,
        held_back=False,
    )
    assert [step["step"] for step in results["steps"]] == ["As found", *FIXES.values()]
    for step in results["steps"]:
        assert len(step["answers"]) == 30
        assert {"id", "run", "answer", "refused", "sources", "cause"} <= set(step["answers"][0])
        counts = step["runs"][0]
        assert counts["answerable"] + counts["unanswerable"] + counts["errors"] == 30
    json.dumps(results)
    table = repair_eval.format_tables(results)
    assert "| As found |" in table


@pytest.mark.postgres
def test_held_back_questions_are_separate(
    pg_container_settings: tuple[Settings, Engine, Engines],
) -> None:
    cfg, engine, _ = pg_container_settings
    results = measure(
        engine,
        cfg,
        FakeEmbedder(cfg.embedding_dimensions),
        FakeLLMProvider(),
        steps=[ladder(ORDER)[-1]],
        runs=1,
        held_back=True,
    )
    assert len(results["steps"][0]["answers"]) == 10


class _BrokenOnce(FakeLLMProvider):
    def __init__(self, message: str) -> None:
        self.message = message
        self.calls = 0

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult:
        self.calls += 1
        if self.calls == 1:
            raise ProviderError(self.message)
        return super().generate(system_prompt, user_prompt)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("message", "errors"),
    [("model returned invalid JSON response", 1), ("unavailable after retries: HTTP 429", 0)],
)
def test_failed_call_is_an_error_not_a_wrong_answer(
    pg_container_settings: tuple[Settings, Engine, Engines],
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    errors: int,
) -> None:
    """A rate limit is retried; any other failure is counted apart from the scores."""
    monkeypatch.setattr(repair_eval, "RATE_LIMIT_WAIT_S", 0.0)
    cfg, engine, _ = pg_container_settings
    results = measure(
        engine,
        cfg,
        FakeEmbedder(cfg.embedding_dimensions),
        _BrokenOnce(message),
        steps=ladder(ORDER)[:1],
        runs=1,
        held_back=False,
    )
    counts = results["steps"][0]["runs"][0]
    assert counts["errors"] == errors
    assert counts["answerable"] + counts["unanswerable"] == 30 - errors


class _AlwaysBroken(FakeLLMProvider):
    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult:
        raise ProviderError("provider request failed with status 400")


@pytest.mark.postgres
def test_stops_with_the_reason_when_every_first_call_fails(
    pg_container_settings: tuple[Settings, Engine, Engines],
) -> None:
    cfg, engine, _ = pg_container_settings
    with pytest.raises(SystemExit, match="status 400") as stopped:
        measure(
            engine,
            cfg,
            FakeEmbedder(cfg.embedding_dimensions),
            _AlwaysBroken(),
            steps=ladder(ORDER),
            runs=3,
            held_back=False,
        )
    assert "\n" not in str(stopped.value)


@pytest.mark.postgres
def test_failure_reason_is_printed_but_not_saved(
    pg_container_settings: tuple[Settings, Engine, Engines],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Provider messages can hold the endpoint, and the results file is published."""
    cfg, engine, _ = pg_container_settings
    results = measure(
        engine,
        cfg,
        FakeEmbedder(cfg.embedding_dimensions),
        _BrokenOnce("no answer from https://private-name.example"),
        steps=ladder(ORDER)[:1],
        runs=1,
        held_back=False,
    )
    assert "1 failed: no answer from https://private-name.example" in capsys.readouterr().out
    assert "private-name" not in json.dumps(results)


def test_missing_output_folder_stops_before_any_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_database(*_: object) -> None:
        raise AssertionError("no work may start without a place for the results")

    monkeypatch.setattr(repair_eval, "_throwaway_database", no_database)
    with pytest.raises(SystemExit, match="folder"):
        repair_eval.run(
            make_test_settings(),
            order=ORDER,
            runs=1,
            held_back=False,
            out=tmp_path / "missing" / "r.json",
        )


def test_missing_docker_stops_before_any_model_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_docker(*_: object, **__: object) -> None:
        raise RuntimeError("Error while fetching server API version")

    def no_calls(*_: object) -> None:
        raise AssertionError("no provider may be used without a database")

    monkeypatch.setattr("testcontainers.community.postgres.PostgresContainer", no_docker)
    monkeypatch.setattr(repair_eval, "measure", no_calls)
    with pytest.raises(SystemExit, match="Docker") as stopped:
        repair_eval.run(
            make_test_settings(), order=ORDER, runs=1, held_back=False, out=tmp_path / "r.json"
        )
    assert "\n" not in str(stopped.value)
    assert not (tmp_path / "r.json").exists()


def test_missing_azure_settings_stop_without_printing_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROVIDER", "azure")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "do-not-print-me")
    with pytest.raises(SystemExit, match="AZURE_OPENAI_ENDPOINT") as stopped:
        repair_eval.main([])
    assert "do-not-print-me" not in str(stopped.value)


def test_results_name_the_models_but_not_the_endpoint() -> None:
    cfg = make_test_settings(
        provider="azure",
        azure_openai_endpoint="https://private-name.openai.azure.com",
        azure_openai_api_key=SecretStr("k"),
        azure_openai_chat_deployment="chat-model",
    )
    assert repair_eval.model_names(cfg) == ("chat-model", "text-embedding-3-small")
