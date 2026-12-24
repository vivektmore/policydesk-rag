// The chat window. It talks only to its own server; the page around it learns nothing but
// "ready" and "close". Text from the server is always set as text, never as HTML.
(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const log = byId("log");
  const form = byId("form");
  const box = byId("question");
  const send = byId("send");
  const starters = byId("starters");
  const inFrame = window.parent !== window;
  // The server gives up on its own after about 80 seconds (two provider calls of 40 each).
  const GIVE_UP_MS = 90_000;
  let previousQuestion = null;
  let busy = false;

  const tellPage = (what) => {
    // "*" is fine here: the message carries no content, only its name.
    if (inFrame) window.parent.postMessage(`policydesk:${what}`, "*");
  };

  // On a touch screen the text box would open the keyboard over the conversation.
  const takeFocus = () => (matchMedia("(pointer: coarse)").matches ? log : box).focus();

  const useBrandColor = () => {
    const color = new URLSearchParams(location.search).get("color") || "";
    if (!/^[0-9a-f]{6}$/i.test(color)) return;
    const [r, g, b] = [0, 2, 4].map((i) => {
      const c = parseInt(color.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    const light = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    document.documentElement.style.setProperty("--brand", `#${color}`);
    // 0.179 is where black and white text are equally readable on a colour.
    document.documentElement.style.setProperty("--on-brand", light > 0.179 ? "#000" : "#fff");
  };

  // The policies are Markdown: drop its marks, since nothing here is shown as HTML.
  const plain = (text) =>
    text.replace(/\*\*|__|`/g, "").replace(/^\s*[-*] /gm, "• ").replace(/^#+ /gm, "");

  const add = (className, ...children) => {
    const el = document.createElement("div");
    el.className = className;
    el.append(...children);
    log.append(el);
    return el;
  };

  // Not scrollIntoView: that can also scroll the website around the chat.
  const showFromTop = (el) => {
    log.scrollTop = el.offsetTop - log.offsetTop - 10;
  };

  const paragraph = (text) => {
    const p = document.createElement("p");
    p.textContent = text;
    return p;
  };

  const fixedText = (name) => byId(`say-${name}`).content.cloneNode(true);

  const sourceBox = ({ title, section, passage }) => {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = section ? `${title}: ${section}` : title;
    details.append(summary, paragraph(plain(passage)));
    return details;
  };

  const fetchReply = async (question) => {
    const body = { question };
    if (previousQuestion) body.previous_question = previousQuestion;
    try {
      const res = await fetch("chat/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(GIVE_UP_MS),
      });
      const data = await res.json();
      if (res.ok) return data;
      return { problem: byId(`say-${data.code}`) ? data.code : "down" };
    } catch {
      return { problem: "down" };
    }
  };

  const ask = async (text) => {
    const question = text.trim();
    if (busy) return;
    // Counted as characters, like the server does: one emoji has a length of 2.
    if ([...question].length < 3) {
      showFromTop(add("reply sorry", fixedText("too_short")));
      return;
    }
    busy = true;
    send.setAttribute("aria-disabled", "true"); // "disabled" would drop keyboard focus
    starters.remove();
    const asked = add("asked", question);
    const waiting = add("reply", fixedText("waiting"));
    showFromTop(asked);
    box.value = "";

    const reply = await fetchReply(question);
    waiting.remove();
    if (reply.problem) {
      add("reply sorry", fixedText(reply.problem));
      // Give the question back so it doesn't have to be typed again.
      if (!box.value) box.value = question;
    } else {
      previousQuestion = question;
      if (reply.refused) add("reply sorry", fixedText("refused"));
      else add("reply", paragraph(plain(reply.answer)), ...reply.sources.map(sourceBox));
    }
    showFromTop(asked);
    busy = false;
    send.removeAttribute("aria-disabled");
  };

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(box.value);
  });
  box.addEventListener("keydown", (event) => {
    // Enter also confirms a word in Japanese, Chinese and other input methods: not a send.
    // Safari reports that Enter only through the old key code 229.
    if (event.key !== "Enter" || event.shiftKey) return;
    if (event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    ask(box.value);
  });
  starters.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    takeFocus(); // the pressed button is about to disappear
    ask(button.textContent);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") tellPage("close");
  });
  byId("close").addEventListener("click", () => tellPage("close"));
  byId("close").hidden = !inFrame;
  window.addEventListener("message", (event) => {
    if (event.source === window.parent && event.data === "policydesk:open") takeFocus();
  });

  useBrandColor();
  tellPage("ready");
})();
