# 0002. Swappable LLM and embedding provider Protocols
- Status: Accepted
- Date: 2026-12-12

## Context
Production runs on Azure OpenAI, local reviewers need to run the full stack without paid API keys, and CI must never call live LLM endpoints.

## Decision
Define thin `LLMProvider` and `Embedder` Protocols in `providers.py` with three implementations: `AzureOpenAI`, `Ollama`, and a deterministic `Fake` provider.

## Alternatives considered
- Hardcoding the OpenAI SDK: blocks key-free local runs and forces monkey-patching in tests.
- LangChain / LlamaIndex abstractions: hides prompt, retry, and structured-output parsing behind heavy framework layers.

## Consequences
Switching providers is a single `PROVIDER` env var change. Embedding dimensions differ between Azure (`1536`) and Ollama `nomic-embed-text` (`768`), so `bootstrap` verifies column dimension consistency at startup.

Some newer Azure OpenAI models refuse any temperature except their default. `AZURE_OPENAI_TEMPERATURE` stays `0` unless set; an empty value sends none. Answers then vary more between runs, so repeat evaluations and report the range.
