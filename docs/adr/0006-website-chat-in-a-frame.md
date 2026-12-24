# 0006. Website chat in a frame served by this app
- Status: Accepted
- Date: 2026-12-23

## Context
A company that uses Policy Desk wants the assistant on its own website, for visitors who have no account. That website may run any framework, load other companies' scripts and have a strict security policy. Strangers can then ask questions, each of which may cost money.

## Decision
One script line adds a button. The button opens `/chat`, a small page served by this app, in a frame. The frame asks `/chat/ask` on its own origin, so the API allows no cross-site access.

- **Who may show it:** the page's `frame-ancestors` header lists the addresses in `CHAT_ALLOWED_SITES`. With none, the chat routes don't exist.
- **What it may cost:** a limit per visitor and minute, one daily limit shared with `/ask`, and a cap on the length of an answer.
- **What it returns:** the answer and its sources. No cost, tokens, provider or scores.
- **Follow-up questions:** the window sends the visitor's previous question. The search runs for the new question and for both together, in one embedding call, and the model sees the previous one marked as context. Without a previous question the prompt is unchanged, so the evaluation results still hold.

The follow-up search is tested on ten pairs (`evals/followups.json`) with the keyless provider. With `gpt-6.1-terra` and `text-embedding-3-small`, all ten were answered correctly in one run on 2026-12-24, judged by reading each answer against its reference.

## Alternatives considered
- **A React component:** adds a second language and build, and websites without React would still need a script version.
- **Drawing the chat in the client's page:** the API would have to accept calls from other sites, and any script on that page could read the conversation.
- **Rewriting follow-ups with a second model call:** more delay and cost on each question. Not needed so far: all ten follow-ups were answered correctly without it.
- **Searching for both questions only when the first search is weak:** a short follow-up can match an unrelated document well enough to look strong, and the right one would then be missed.

## Consequences
The client's styles and scripts can't reach the chat, and only the button's color and side can be set from outside. The site list stops other websites from showing the chat; it doesn't stop a program that calls `/chat/ask` directly, which is what the limits are for. The daily limit is shared, so one determined caller can use it up for everyone until midnight UTC. All counters are in memory, which fits the single replica (ADR 0005); more replicas need a shared counter. They also start again when the app restarts or sleeps after an idle spell, so the hard ceiling on cost is a token quota on the model deployment and the budget alert. An off-topic question sent with an on-topic previous one passes the relevance gate and costs a model call; the model's refusal rule and the citation check still apply.
