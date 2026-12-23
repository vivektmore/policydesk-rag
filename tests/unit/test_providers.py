"""Unit tests for Fake, Azure OpenAI, and Ollama providers."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from policydesk.errors import ProviderError
from policydesk.providers import (
    AzureOpenAIEmbedder,
    AzureOpenAILLM,
    FakeEmbedder,
    FakeLLMProvider,
    OllamaEmbedder,
    OllamaLLM,
    build_providers,
)
from tests.conftest import make_test_settings


def test_fake_embedder_deterministic_and_normalized() -> None:
    emb = FakeEmbedder(dimensions=64)
    res = emb.embed(["quiet hours 10 PM", "quiet hours 10 PM", ""])
    assert len(res.vectors) == 3
    assert len(res.vectors[0]) == 64
    assert res.vectors[0] == res.vectors[1]
    assert all(v == 0.0 for v in res.vectors[2])
    assert res.tokens_used > 0


def test_fake_llm_extractive_answer_and_refusal() -> None:
    llm = FakeLLMProvider()
    prompt = (
        "Sources:\n"
        '<source id="7" doc="Tenant Handbook" section="Quiet Hours">\n'
        "Quiet hours are 10:00 PM to 7:00 AM Sunday through Thursday.\n"
        "</source>\n\nQuestion: What are quiet hours?"
    )
    res = llm.generate("sys", prompt)
    assert res.parsed.refused is False
    assert res.parsed.cited_chunk_ids == [7]
    assert "10:00 PM" in res.parsed.answer

    no_overlap = (
        "Sources:\n"
        '<source id="7" doc="Tenant Handbook" section="Quiet Hours">\n'
        "Quiet hours are 10:00 PM to 7:00 AM.\n"
        "</source>\n\nQuestion: What is the rooftop helipad schedule?"
    )
    refused = llm.generate("sys", no_overlap)
    assert refused.parsed.refused is True
    assert refused.parsed.cited_chunk_ids == []

    no_sources = llm.generate("sys", "Question: Anything?")
    assert no_sources.parsed.refused is True


def test_build_providers_selects_expected_types() -> None:
    e_fake, l_fake = build_providers(make_test_settings(provider="fake"))
    assert isinstance(e_fake, FakeEmbedder)
    assert isinstance(l_fake, FakeLLMProvider)

    e_oll, l_oll = build_providers(make_test_settings(provider="ollama"))
    assert isinstance(e_oll, OllamaEmbedder)
    assert isinstance(l_oll, OllamaLLM)

    e_az, l_az = build_providers(
        make_test_settings(
            provider="azure",
            azure_openai_endpoint="https://example.openai.azure.com",
            azure_openai_api_key=SecretStr("test-key"),
        )
    )
    assert isinstance(e_az, AzureOpenAIEmbedder)
    assert isinstance(l_az, AzureOpenAILLM)


def _mock_response(status: int, payload: dict[str, Any]) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


def test_azure_providers_success_and_errors() -> None:
    cfg = make_test_settings(
        provider="azure",
        azure_openai_endpoint="https://example.openai.azure.com/",
        azure_openai_api_key=SecretStr("k"),
        provider_max_retries=1,
    )
    embedder = AzureOpenAIEmbedder(cfg)
    llm = AzureOpenAILLM(cfg)

    emb_payload = {
        "data": [{"index": 1, "embedding": [0.2, 0.3]}, {"index": 0, "embedding": [0.1, 0.4]}],
        "usage": {"total_tokens": 12},
    }
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, emb_payload)):
        out = embedder.embed(["a", "b"])
    assert out.vectors == [[0.1, 0.4], [0.2, 0.3]]
    assert out.tokens_used == 12

    chat_payload = {
        "choices": [
            {
                "message": {
                    "content": (
                        '```json\n{"answer":"Due on 1st.",'
                        '"cited_chunk_ids":[1],"refused":false}\n```'
                    )
                }
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 15},
    }
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, chat_payload)):
        ans = llm.generate("sys", "user")
    assert ans.parsed.answer == "Due on 1st."
    assert ans.parsed.cited_chunk_ids == [1]
    assert ans.tokens_in == 50
    assert ans.tokens_out == 15

    # Permanent 400 error raises ProviderError
    with (
        patch(
            "policydesk.providers.httpx.post", return_value=_mock_response(400, {"error": "bad"})
        ),
        pytest.raises(ProviderError, match="status 400"),
    ):
        llm.generate("sys", "user")

    # Malformed JSON inside content raises ProviderError
    bad_chat = {"choices": [{"message": {"content": "not json"}}], "usage": {}}
    with (
        patch("policydesk.providers.httpx.post", return_value=_mock_response(200, bad_chat)),
        pytest.raises(ProviderError, match="invalid JSON"),
    ):
        llm.generate("sys", "user")


def test_ollama_providers_success_and_errors() -> None:
    cfg = make_test_settings(provider="ollama", provider_max_retries=1)
    embedder = OllamaEmbedder(cfg)
    llm = OllamaLLM(cfg)

    with patch(
        "policydesk.providers.httpx.post",
        return_value=_mock_response(200, {"embeddings": [[0.5, 0.5]]}),
    ):
        res = embedder.embed(["hello"])
    assert res.vectors == [[0.5, 0.5]]

    chat_payload = {
        "message": {"content": '{"answer":"Yes","cited_chunk_ids":[2],"refused":false}'},
        "prompt_eval_count": 30,
        "eval_count": 10,
    }
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, chat_payload)):
        out = llm.generate("sys", "user")
    assert out.parsed.cited_chunk_ids == [2]
    assert out.tokens_in == 30
    assert out.tokens_out == 10

    with (
        patch("policydesk.providers.httpx.post", side_effect=httpx.ConnectError("down")),
        pytest.raises(ProviderError, match="provider unavailable"),
    ):
        embedder.embed(["hello"])


def _azure_cfg() -> Any:
    return make_test_settings(
        provider="azure",
        azure_openai_endpoint="https://example.openai.azure.com/",
        azure_openai_api_key=SecretStr("k"),
        llm_max_retries=1,
    )


def test_azure_embed_batches_requests() -> None:
    texts = [f"text {i}" for i in range(130)]

    def fake_post(url: str, json: dict[str, Any], **_: Any) -> MagicMock:
        batch = json["input"]
        data = [{"index": i, "embedding": [float(texts.index(t))]} for i, t in enumerate(batch)]
        return _mock_response(200, {"data": data, "usage": {"total_tokens": len(batch)}})

    with patch("policydesk.providers.httpx.post", side_effect=fake_post) as post:
        out = AzureOpenAIEmbedder(_azure_cfg()).embed(texts)
    assert post.call_count == 3
    assert [len(c.kwargs["json"]["input"]) for c in post.call_args_list] == [64, 64, 2]
    assert [v[0] for v in out.vectors] == [float(i) for i in range(130)]
    assert out.tokens_used == 130


def test_ollama_embed_batches_requests() -> None:
    texts = [f"t{i}" for i in range(65)]

    def fake_post(url: str, json: dict[str, Any], **_: Any) -> MagicMock:
        return _mock_response(200, {"embeddings": [[1.0] for _ in json["input"]]})

    with patch("policydesk.providers.httpx.post", side_effect=fake_post) as post:
        out = OllamaEmbedder(make_test_settings(provider="ollama")).embed(texts)
    assert post.call_count == 2
    assert len(out.vectors) == 65


def test_malformed_provider_responses_raise_provider_error() -> None:
    not_json = MagicMock(spec=httpx.Response)
    not_json.status_code = 200
    not_json.json.side_effect = ValueError("no json")
    with (
        patch("policydesk.providers.httpx.post", return_value=not_json),
        pytest.raises(ProviderError),
    ):
        AzureOpenAILLM(_azure_cfg()).generate("s", "u")

    with (
        patch(
            "policydesk.providers.httpx.post", return_value=_mock_response(200, {"choices": [{}]})
        ),
        pytest.raises(ProviderError),
    ):
        AzureOpenAILLM(_azure_cfg()).generate("s", "u")

    bad_embed = {"data": [{"index": 0}]}
    with (
        patch("policydesk.providers.httpx.post", return_value=_mock_response(200, bad_embed)),
        pytest.raises(ProviderError),
    ):
        AzureOpenAIEmbedder(_azure_cfg()).embed(["a"])

    with (
        patch(
            "policydesk.providers.httpx.post",
            return_value=_mock_response(200, {"embeddings": [1]}),
        ),
        pytest.raises(ProviderError),
    ):
        OllamaEmbedder(make_test_settings(provider="ollama")).embed(["a"])


def test_post_json_stops_retrying_when_the_time_budget_runs_out() -> None:
    from policydesk.providers import _post_json

    # Scripted app clock: start, then 5 s and 11 s elapsed at the 2nd and 3rd attempts.
    clock = iter([0.0, 0.0, 5.0, 11.0])
    with (
        patch("policydesk.providers._clock", side_effect=lambda: next(clock, 11.0)),
        patch("policydesk.providers.httpx.post", side_effect=httpx.ConnectError("down")) as post,
        patch("tenacity.nap.time.sleep"),
        pytest.raises(ProviderError, match="budget exhausted") as err,
    ):
        _post_json(
            "https://example.invalid", {}, headers={}, timeout_s=25.0, max_retries=6, budget_s=10.0
        )
    # Two attempts ran (6 were allowed); the third found the 10 s budget spent.
    assert post.call_count == 2
    # Each attempt's timeout was capped to what was left of the budget.
    assert [c.kwargs["timeout"] for c in post.call_args_list] == [10.0, 5.0]
    assert isinstance(err.value.__cause__, httpx.ConnectError)


def _azure_payload_sent(**overrides: Any) -> dict[str, Any]:
    cfg = make_test_settings(
        provider="azure",
        azure_openai_endpoint="https://example.openai.azure.com",
        azure_openai_api_key=SecretStr("k"),
        **overrides,
    )
    reply = {"choices": [{"message": {"content": '{"answer":"ok"}'}}]}
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, reply)) as post:
        AzureOpenAILLM(cfg).generate("sys", "user")
    payload: dict[str, Any] = post.call_args.kwargs["json"]
    return payload


def test_azure_llm_sends_zero_temperature_by_default() -> None:
    assert _azure_payload_sent()["temperature"] == 0.0


def test_azure_llm_omits_temperature_when_unset() -> None:
    assert "temperature" not in _azure_payload_sent(azure_openai_temperature=None)


def test_azure_llm_caps_the_answer_length_unless_unset() -> None:
    assert _azure_payload_sent()["max_completion_tokens"] == 800
    assert "max_completion_tokens" not in _azure_payload_sent(llm_max_output_tokens=None)


def test_ollama_llm_caps_the_answer_length_unless_unset() -> None:
    reply = {"message": {"content": '{"answer":"ok"}'}}
    for cap, expected in ((300, 300), (None, None)):
        cfg = make_test_settings(provider="ollama", llm_max_output_tokens=cap)
        with patch(
            "policydesk.providers.httpx.post", return_value=_mock_response(200, reply)
        ) as post:
            OllamaLLM(cfg).generate("sys", "user")
        assert post.call_args.kwargs["json"]["options"].get("num_predict") == expected


def test_answer_cut_off_by_the_cap_is_a_refusal_not_an_outage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    half = '{"answer":"The deposit is $3'
    azure = {
        "choices": [{"finish_reason": "length", "message": {"content": half}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 800},
    }
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, azure)):
        res = AzureOpenAILLM(_azure_cfg()).generate("sys", "user")
    assert res.parsed.refused is True
    assert res.parsed.answer == ""
    assert res.tokens_out == 800  # still counted in the cost

    ollama = {"done_reason": "length", "message": {"content": half}, "eval_count": 800}
    with patch("policydesk.providers.httpx.post", return_value=_mock_response(200, ollama)):
        res = OllamaLLM(make_test_settings(provider="ollama")).generate("sys", "user")
    assert res.parsed.refused is True
    assert sum("LLM_MAX_OUTPUT_TOKENS" in r.getMessage() for r in caplog.records) == 2
