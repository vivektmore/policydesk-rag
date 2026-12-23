# The website chat

A chat window that any website can add with one line. It answers from the ingested documents, shows
the passage behind each answer, and gives the office's contact details when the documents don't
have the answer. To see it, start the app and open `/site`.

Without keys the app uses its `fake` provider, which picks the sentence that shares the most words
with the question. Use Azure OpenAI or Ollama to judge the answers, follow-ups above all.

## Add it to a website

1. Name the website in `CHAT_ALLOWED_SITES` on the Policy Desk server, then restart it. List each
   address exactly: `https://example.com` and `https://www.example.com` are two addresses.

   ```bash
   CHAT_ALLOWED_SITES=https://example.com,https://www.example.com
   ```

2. Add this line to the website, with the address of your Policy Desk server:

   ```html
   <script src="https://policydesk.example.com/chat.js" data-color="#1d4ed8" data-side="right" async></script>
   ```

`data-color` takes a six-digit color, and the text on it turns black or white to stay readable.
`data-side` is `right` or `left`. Both are optional.

**Next.js:** put the line in the root layout with the built-in component.

```jsx
import Script from "next/script";

<Script src="https://policydesk.example.com/chat.js" data-color="#1d4ed8" strategy="afterInteractive" />
```

**A website with a Content-Security-Policy** must allow the server in `script-src` and `frame-src`.
It needs no `unsafe-inline`.

**A website that swaps the whole page body without a reload** (Turbo, for example) removes the
button. Put the line in the body there, so it runs after each swap. React and Next.js navigation
keeps it.

## Change the words

The greeting, first questions, contact details and every message are in
[`window.html`](../src/policydesk/static/chat/window.html). `/site` is
[`site.html`](../src/policydesk/static/chat/site.html), a sample page for trying the chat.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `CHAT_ALLOWED_SITES` | empty | Addresses that may show the chat. Empty turns it off: its pages answer 404 |
| `CHAT_RATE_LIMIT_PER_MINUTE` | `10` | Questions a minute from one visitor (IP address) |
| `DAILY_QUESTION_LIMIT` | `500` | Questions a day from everyone, the chat and `/ask` together. Starts again at 00:00 UTC, and when the app restarts or sleeps |
| `LLM_MAX_OUTPUT_TOKENS` | `800` | Longest answer. An answer that reaches it counts as "not in our policies" |

## What it keeps

The chat sets no cookies and stores nothing in the browser; closing the page clears it. The server
logs the first 200 characters of each question, with emails and phone numbers masked, as `/ask` does.

## Browsers

Chrome, Edge, Firefox and Safari 16.4 or later. In older browsers the button may not appear. The
automated tests use Chromium only.
