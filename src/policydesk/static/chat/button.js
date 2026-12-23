// The chat button for a client's website:
//   <script src="https://<policy desk>/chat.js" data-color="#1d4ed8" data-side="right" async></script>
// It adds one button. The chat itself is a page from Policy Desk in a frame, loaded on first use.
(() => {
  "use strict";

  const script = document.currentScript || document.querySelector('script[src$="/chat.js"]');
  if (!script) return;
  const windowUrl = new URL("chat", script.src);
  const given = script.dataset.color || "";
  const color = /^#[0-9a-f]{6}$/i.test(given) ? given.slice(1) : "1d4ed8";
  windowUrl.searchParams.set("color", color);
  const side = script.dataset.side === "left" ? "left" : "right";
  const SLOW_MS = 12_000;

  const CSS = `
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    .open { position: fixed; bottom: 20px; width: 60px; height: 60px; padding: 0; border: 2px solid #fff; border-radius: 50%; box-shadow: 0 4px 16px rgb(0 0 0 / 35%); cursor: pointer; }
    .open svg { display: block; margin: auto; }
    .open:focus-visible, .wait button:focus-visible { outline: 3px solid #14203a; outline-offset: 3px; }
    .panel { position: fixed; bottom: 92px; width: 380px; height: 600px; max-width: calc(100vw - 40px); max-height: calc(100vh - 112px); border-radius: 16px; overflow: hidden; background: #fff; box-shadow: 0 10px 40px rgb(0 0 0 / 35%); }
    .right { right: 20px; }
    .left { left: 20px; }
    iframe { display: block; width: 100%; height: 100%; border: 0; }
    iframe.loading { visibility: hidden; }
    .wait { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 16px; padding: 24px; text-align: center; font: 16px/1.5 system-ui, sans-serif; color: #14203a; }
    .wait p { margin: 0; }
    .wait button { min-height: 44px; padding: 0 20px; border: 1.5px solid #14203a; border-radius: 10px; background: #fff; color: inherit; font: inherit; cursor: pointer; }
    @media (max-width: 480px), (max-height: 480px) {
      .panel { inset: 0; width: 100%; height: 100%; max-width: none; max-height: none; border-radius: 0; }
      .panel:not([hidden]) ~ .open { display: none; }
    }`;

  // Built from script, element by element, so a site's strict style policy has nothing to block.
  const make = (tag, props = {}, ...children) => {
    const el = Object.assign(document.createElement(tag), props);
    el.append(...children);
    return el;
  };

  const icon = () => {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", "28");
    svg.setAttribute("height", "28");
    svg.setAttribute("viewBox", "0 0 28 28");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(ns, "path");
    path.setAttribute(
      "d",
      "M5 4h18a3 3 0 0 1 3 3v11a3 3 0 0 1-3 3H13l-6 5v-5H5a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3z",
    );
    path.setAttribute("fill", isLight(color) ? "#000" : "#fff");
    svg.append(path);
    return svg;
  };

  function isLight(hex) {
    const [r, g, b] = [0, 2, 4].map((i) => {
      const c = parseInt(hex.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.179;
  }

  const start = () => {
    if (document.querySelector("policydesk-chat")) return; // the line was added twice
    const host = document.createElement("policydesk-chat");
    host.style.cssText = "all: initial; position: fixed; z-index: 2147483000;";
    const root = host.attachShadow({ mode: "open" });
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(CSS);
    root.adoptedStyleSheets = [sheet];

    const message = make("p", { textContent: "Opening the chat..." });
    const giveUp = make("button", { type: "button", textContent: "Close" });
    const wait = make("div", { className: "wait" }, message, giveUp);
    wait.setAttribute("role", "status");
    const panel = make("div", { className: `panel ${side}`, hidden: true }, wait);
    const open = make("button", { type: "button", className: `open ${side}` }, icon());
    open.style.backgroundColor = `#${color}`;
    open.setAttribute("aria-label", "Ask about our policies");
    open.setAttribute("aria-expanded", "false");
    root.append(panel, open);
    document.body.append(host);

    let frame = null;
    let ready = false;
    let slow = 0;

    const enter = () => {
      frame.focus();
      frame.contentWindow.postMessage("policydesk:open", windowUrl.origin);
    };

    const show = () => {
      panel.hidden = false;
      open.setAttribute("aria-expanded", "true");
      if (ready) {
        enter();
        return;
      }
      // First use, or the last try never answered: load it (again).
      frame?.remove();
      message.textContent = "Opening the chat...";
      frame = make("iframe", { className: "loading", title: "Policy assistant chat" });
      frame.src = windowUrl.href;
      panel.append(frame);
      giveUp.focus();
      clearTimeout(slow);
      slow = setTimeout(() => {
        message.textContent =
          "The chat is taking longer than usual. Please wait a moment, or contact the office.";
      }, SLOW_MS);
    };

    const hide = () => {
      panel.hidden = true;
      open.setAttribute("aria-expanded", "false");
      open.focus();
    };

    open.addEventListener("click", () => (panel.hidden ? show() : hide()));
    giveUp.addEventListener("click", hide);
    root.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !panel.hidden) hide();
    });
    window.addEventListener("message", (event) => {
      if (!frame || event.source !== frame.contentWindow) return;
      if (event.origin !== windowUrl.origin) return;
      if (event.data === "policydesk:close") hide();
      if (event.data === "policydesk:ready") {
        ready = true;
        clearTimeout(slow);
        wait.hidden = true;
        frame.classList.remove("loading");
        if (!panel.hidden) enter();
      }
    });
  };

  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start);
})();
