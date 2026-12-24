"""Swappable LLM and Embedding providers (Azure OpenAI, Ollama, and deterministic Fake)."""

import hashlib
import itertools
import json
import logging
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    stop_before_delay,
    wait_exponential,
)

from policydesk.config import Settings
from policydesk.errors import ProviderError
from policydesk.models import RawLLMAnswer

logger = logging.getLogger("policydesk.providers")

_TOKEN_RE = re.compile(r"[a-z0-9]+")
EMBED_BATCH_SIZE = 64
_SHAPE_ERRORS = (KeyError, IndexError, TypeError, ValueError, AttributeError)
_SOURCE_OPEN_RE = re.compile(r'<source id="(?P<id>[0-9]{1,18})"[^<>]*>')
_EARLIER_RE = re.compile(r"\nEarlier question, for context only: (?P<text>.*)\n")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "with",
        "that",
        "this",
        "from",
        "what",
        "when",
        "where",
        "how",
        "can",
        "does",
        "have",
        "there",
        "into",
        "your",
        "about",
        "before",
        "after",
        "not",
        "you",
        "any",
        "per",
    }
)


@dataclass(frozen=True)
class EmbedResult:
    vectors: list[list[float]]
    tokens_used: int


@dataclass(frozen=True)
class LLMResult:
    parsed: RawLLMAnswer
    tokens_in: int
    tokens_out: int


class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    def embed(self, texts: Sequence[str]) -> EmbedResult: ...


class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult: ...


def _parse_llm_json(raw_text: str) -> RawLLMAnswer:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    try:
        data = json.loads(cleaned)
        return RawLLMAnswer.model_validate(data)
    except Exception as exc:
        raise ProviderError(f"model returned invalid JSON response: {exc}") from exc


def _cut_off_answer(tokens_in: int, tokens_out: int) -> LLMResult:
    """An answer that hit the length cap is incomplete, so it counts as a refusal."""
    logger.warning(
        "answer cut off by LLM_MAX_OUTPUT_TOKENS", extra={"fields": {"tokens_out": tokens_out}}
    )
    return LLMResult(
        parsed=RawLLMAnswer(answer="", refused=True), tokens_in=tokens_in, tokens_out=tokens_out
    )


def _token_hash_vector(text: str, dims: int) -> list[float]:
    """Deterministic unit-normalized hashed bag-of-words + bigram embedding."""
    vec = [0.0] * dims
    tokens = [t for t in _TOKEN_RE.findall(text.lower()) if len(t) > 1 and t not in _STOPWORDS]
    if not tokens:
        return vec
    features = list(tokens) + [f"{a}_{b}" for a, b in itertools.pairwise(tokens)]
    for feat in features:
        digest = hashlib.sha256(feat.encode()).digest()
        bucket = int.from_bytes(digest[:4], "big") % dims
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[bucket] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [v / norm for v in vec]


class FakeEmbedder:
    """Deterministic local embedder for CI and zero-key quick start."""

    def __init__(self, dimensions: int = 1536) -> None:
        self._dims = dimensions

    @property
    def name(self) -> str:
        return "fake"

    def embed(self, texts: Sequence[str]) -> EmbedResult:
        vectors = [_token_hash_vector(t, self._dims) for t in texts]
        tokens = sum(max(1, len(t.split())) for t in texts)
        return EmbedResult(vectors=vectors, tokens_used=tokens)


def _read_sources(prompt: str) -> list[tuple[int, str]]:
    """The (id, text) of each source block that ``build_user_prompt`` wrote."""
    sources = []
    for part in prompt.split("</source>")[:-1]:
        opening = _SOURCE_OPEN_RE.search(part)
        if opening:
            sources.append((int(opening["id"]), part[opening.end() :].strip()))
    return sources


class FakeLLMProvider:
    """Deterministic extractive responder for CI and zero-key quick start."""

    @property
    def name(self) -> str:
        return "fake"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult:
        sources = _read_sources(user_prompt)
        if not sources:
            return LLMResult(
                parsed=RawLLMAnswer(answer="", cited_chunk_ids=[], refused=True),
                tokens_in=len(system_prompt.split()) + len(user_prompt.split()),
                tokens_out=12,
            )

        # The question is always the prompt's last line; a "Question:" line inside a
        # document must not be mistaken for it.
        _, sep, question = user_prompt.strip().rpartition("\nQuestion:")
        question = question.strip() if sep else ""
        boilerplate = _STOPWORDS | {
            "swanvik",
            "commons",
            "terrace",
            "property",
            "properties",
            "management",
            "policy",
            "policies",
            "resident",
            "residents",
            "tenant",
            "tenants",
            "apartment",
            "apartments",
            "unit",
            "units",
            "building",
            "buildings",
            "allowed",
            "allow",
            "offer",
            "provide",
            "charge",
            "cost",
            "much",
            "many",
            "long",
            "does",
            "there",
        }

        def _terms(text: str) -> set[str]:
            found = _TOKEN_RE.findall(text.lower())
            return {t for t in found if len(t) > 2 and t not in boilerplate}

        new_terms = _terms(question)
        earlier = _EARLIER_RE.search(user_prompt)
        q_terms = new_terms | (_terms(earlier["text"]) if earlier else set())

        best_id = sources[0][0]
        best_sentence = sources[0][1].splitlines()[0]
        best_overlap = 0
        best_score = 0
        best_has_new_term = False
        for cid, body in sources:
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", body):
                clean = sentence.strip().lstrip("-* ").strip()
                if len(clean) < 15:
                    continue
                s_terms = set(_TOKEN_RE.findall(clean.lower()))
                overlap = len(q_terms & s_terms)
                # In a follow-up, words of the new question count half as much again.
                score = 2 * overlap + len(new_terms & s_terms)
                if score > best_score:
                    best_score = score
                    best_has_new_term = bool(new_terms & s_terms)
                    best_overlap = overlap
                    best_id = cid
                    best_sentence = clean

        min_overlap = 2 if len(q_terms) >= 3 else 1
        # The earlier question alone must not answer a new, unrelated one.
        unrelated = len(new_terms) >= 2 and not best_has_new_term
        if q_terms and (best_overlap < min_overlap or unrelated):
            return LLMResult(
                parsed=RawLLMAnswer(answer="", cited_chunk_ids=[], refused=True),
                tokens_in=len(system_prompt.split()) + len(user_prompt.split()),
                tokens_out=12,
            )

        answer = f"Based on Swanvik Property Management policy: {best_sentence}"
        return LLMResult(
            parsed=RawLLMAnswer(answer=answer, cited_chunk_ids=[best_id], refused=False),
            tokens_in=len(system_prompt.split()) + len(user_prompt.split()),
            tokens_out=len(answer.split()),
        )


def _batches(texts: Sequence[str]) -> list[list[str]]:
    items = list(texts)
    return [items[i : i + EMBED_BATCH_SIZE] for i in range(0, len(items), EMBED_BATCH_SIZE)]


class _RetryableHTTP(Exception):
    pass


def _clock() -> float:
    return time.monotonic()


def _post_json(
    url: str,
    payload: dict[str, object],
    *,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    budget_s: float | None = None,
) -> dict[str, object]:
    """POST with retries, bounded by attempts and (if given) a total wall-clock budget."""
    deadline = _clock() + budget_s if budget_s is not None else None
    last_error: list[Exception] = []

    def _once() -> dict[str, object]:
        attempt_timeout = timeout_s
        if deadline is not None:
            remaining = deadline - _clock()
            if remaining <= 0:
                cause = last_error[-1] if last_error else None
                raise ProviderError("provider unavailable: retry time budget exhausted") from cause
            # httpx applies this per phase (connect/read/write), so it bounds each phase.
            attempt_timeout = min(timeout_s, remaining)
        try:
            resp = httpx.post(url, json=payload, headers=headers, timeout=attempt_timeout)
        except httpx.HTTPError as exc:
            last_error.append(exc)
            raise _RetryableHTTP(str(exc)) from exc
        if resp.status_code in {429, 500, 502, 503, 504}:
            raise _RetryableHTTP(f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise ProviderError(f"provider request failed with status {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("provider returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise ProviderError("provider returned unexpected non-object JSON")
        return data

    try:
        for attempt in Retrying(
            stop=(
                stop_after_attempt(max_retries)
                | stop_before_delay(budget_s if budget_s is not None else math.inf)
            ),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
            retry=retry_if_exception_type(_RetryableHTTP),
            reraise=True,
        ):
            with attempt:
                return _once()
    except _RetryableHTTP as exc:
        raise ProviderError(f"provider unavailable after retries: {exc}") from exc
    raise ProviderError("provider request failed")


class AzureOpenAIEmbedder:
    def __init__(self, settings: Settings) -> None:
        self._endpoint = settings.azure_openai_endpoint.rstrip("/")
        self._key = (
            settings.azure_openai_api_key.get_secret_value()
            if settings.azure_openai_api_key
            else ""
        )
        self._version = settings.azure_openai_api_version
        self._deployment = settings.azure_openai_embed_deployment
        self._timeout = settings.llm_timeout_seconds
        self._retries = settings.llm_max_retries
        self._budget = settings.llm_total_budget_seconds

    @property
    def name(self) -> str:
        return "azure"

    def embed(self, texts: Sequence[str]) -> EmbedResult:
        url = (
            f"{self._endpoint}/openai/deployments/{self._deployment}/embeddings"
            f"?api-version={self._version}"
        )
        vectors: list[list[float]] = []
        tokens = 0
        for batch in _batches(texts):
            data = _post_json(
                url,
                {"input": batch},
                headers={"api-key": self._key, "Content-Type": "application/json"},
                timeout_s=self._timeout,
                max_retries=self._retries,
                budget_s=self._budget,
            )
            payload: Any = data
            try:
                raw_items = payload["data"]
                batch_vectors = [
                    [float(v) for v in item["embedding"]]
                    for item in sorted(raw_items, key=lambda x: int(x["index"]))
                ]
                usage = payload.get("usage")
                tokens += int(usage.get("total_tokens", 0)) if isinstance(usage, dict) else 0
            except _SHAPE_ERRORS as exc:
                raise ProviderError("Azure embeddings response was malformed") from exc
            if len(batch_vectors) != len(batch):
                raise ProviderError("Azure embeddings response had the wrong number of vectors")
            vectors.extend(batch_vectors)
        return EmbedResult(vectors=vectors, tokens_used=tokens)


class AzureOpenAILLM:
    def __init__(self, settings: Settings) -> None:
        self._endpoint = settings.azure_openai_endpoint.rstrip("/")
        self._key = (
            settings.azure_openai_api_key.get_secret_value()
            if settings.azure_openai_api_key
            else ""
        )
        self._version = settings.azure_openai_api_version
        self._deployment = settings.azure_openai_chat_deployment
        self._temperature = settings.azure_openai_temperature
        self._max_output_tokens = settings.llm_max_output_tokens
        self._timeout = settings.llm_timeout_seconds
        self._retries = settings.llm_max_retries
        self._budget = settings.llm_total_budget_seconds

    @property
    def name(self) -> str:
        return "azure"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult:
        url = (
            f"{self._endpoint}/openai/deployments/{self._deployment}/chat/completions"
            f"?api-version={self._version}"
        )
        body: dict[str, object] = {
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        if self._max_output_tokens is not None:
            body["max_completion_tokens"] = self._max_output_tokens
        data = _post_json(
            url,
            body,
            headers={"api-key": self._key, "Content-Type": "application/json"},
            timeout_s=self._timeout,
            max_retries=self._retries,
            budget_s=self._budget,
        )
        payload: Any = data
        try:
            choice = payload["choices"][0]
            content = choice["message"]["content"]
            cut_off = choice.get("finish_reason") == "length"
            usage = payload.get("usage")
            tokens_in = int(usage.get("prompt_tokens", 0)) if isinstance(usage, dict) else 0
            tokens_out = int(usage.get("completion_tokens", 0)) if isinstance(usage, dict) else 0
        except _SHAPE_ERRORS as exc:
            raise ProviderError("Azure chat response was malformed") from exc
        if cut_off:
            return _cut_off_answer(tokens_in, tokens_out)
        if not isinstance(content, str):
            raise ProviderError("Azure chat response had no text content")
        return LLMResult(
            parsed=_parse_llm_json(str(content)), tokens_in=tokens_in, tokens_out=tokens_out
        )


class OllamaEmbedder:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.ollama_base_url.rstrip("/")
        self._model = settings.ollama_embed_model
        self._timeout = settings.llm_timeout_seconds
        self._retries = settings.llm_max_retries
        self._budget = settings.llm_total_budget_seconds

    @property
    def name(self) -> str:
        return "ollama"

    def embed(self, texts: Sequence[str]) -> EmbedResult:
        vectors: list[list[float]] = []
        for batch in _batches(texts):
            data = _post_json(
                f"{self._base}/api/embed",
                {"model": self._model, "input": batch},
                headers={"Content-Type": "application/json"},
                timeout_s=self._timeout,
                max_retries=self._retries,
                budget_s=self._budget,
            )
            payload: Any = data
            try:
                batch_vectors = [[float(v) for v in row] for row in payload["embeddings"]]
            except _SHAPE_ERRORS as exc:
                raise ProviderError("Ollama embed response was malformed") from exc
            if len(batch_vectors) != len(batch):
                raise ProviderError("Ollama embed response had the wrong number of vectors")
            vectors.extend(batch_vectors)
        return EmbedResult(vectors=vectors, tokens_used=0)


class OllamaLLM:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.ollama_base_url.rstrip("/")
        self._model = settings.ollama_chat_model
        self._max_output_tokens = settings.llm_max_output_tokens
        self._timeout = settings.llm_timeout_seconds
        self._retries = settings.llm_max_retries
        self._budget = settings.llm_total_budget_seconds

    @property
    def name(self) -> str:
        return "ollama"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResult:
        options: dict[str, object] = {"temperature": 0.0}
        if self._max_output_tokens is not None:
            options["num_predict"] = self._max_output_tokens
        data = _post_json(
            f"{self._base}/api/chat",
            {
                "model": self._model,
                "stream": False,
                "format": "json",
                "options": options,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
            headers={"Content-Type": "application/json"},
            timeout_s=self._timeout,
            max_retries=self._retries,
            budget_s=self._budget,
        )
        message = data.get("message")
        if not isinstance(message, dict) or "content" not in message:
            raise ProviderError("Ollama chat response missing message content")
        raw_in = data.get("prompt_eval_count", 0)
        raw_out = data.get("eval_count", 0)
        tokens_in = raw_in if isinstance(raw_in, int) else 0
        tokens_out = raw_out if isinstance(raw_out, int) else 0
        if data.get("done_reason") == "length":
            return _cut_off_answer(tokens_in, tokens_out)
        return LLMResult(
            parsed=_parse_llm_json(str(message["content"])),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )


def build_providers(settings: Settings) -> tuple[Embedder, LLMProvider]:
    if settings.provider == "azure":
        return AzureOpenAIEmbedder(settings), AzureOpenAILLM(settings)
    if settings.provider == "ollama":
        return OllamaEmbedder(settings), OllamaLLM(settings)
    return FakeEmbedder(settings.embedding_dimensions), FakeLLMProvider()
