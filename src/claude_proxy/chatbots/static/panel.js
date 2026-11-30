// The chat panel: messages are built with textContent only; a link appears only for a URL the bot crawled.
(function () {
  "use strict";

  const UI = {
    en: {
      send: "Send", placeholder: "Write a message", close: "Close", powered: "Powered by", verify: "One quick check before we start:",
      unavailable: "The assistant is resting right now — try again later.",
      busy: "Busy — try again in a moment.", limit: "You have reached the message limit for now — please try again later.",
      cut: "(reply cut off)", failed: "Something went wrong — please try again.",
    },
    de: {
      send: "Senden", placeholder: "Nachricht schreiben", close: "Schließen", powered: "Bereitgestellt von", verify: "Noch eine kurze Prüfung vorab:",
      unavailable: "Der Assistent macht gerade eine Pause — bitte später noch einmal versuchen.",
      busy: "Gerade ausgelastet — gleich noch einmal versuchen.", limit: "Das Nachrichtenlimit ist vorerst erreicht — bitte später noch einmal versuchen.",
      cut: "(Antwort abgebrochen)", failed: "Etwas ist schiefgelaufen — bitte noch einmal versuchen.",
    },
    fa: {
      send: "ارسال", placeholder: "پیام بنویسید", close: "بستن", powered: "قدرت‌گرفته از", verify: "قبل از شروع، یک بررسی کوتاه:",
      unavailable: "دستیار الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید.",
      busy: "الان شلوغ است؛ چند لحظه دیگر دوباره امتحان کنید.", limit: "فعلاً به سقف تعداد پیام‌ها رسیده‌اید؛ کمی بعد دوباره امتحان کنید.",
      cut: "(پاسخ نیمه‌کاره ماند)", failed: "مشکلی پیش آمد؛ دوباره امتحان کنید.",
    },
  };

  const TRAIL = /[.,;:!?)\]'"«»،؛؟…]$/;
  const TOKEN = /\[([^\]\n]*)\]\(([^)\s]*)\)|https?:\/\/[^\s<>"]+/g;

  // The allowed URL a candidate is, or null. The prompt HTML-escapes page URLs, so "&amp;" counts as "&".
  function allowedUrl(cand, allowed) {
    const c = cand.replace(/&amp;/g, "&");
    return allowed.indexOf(c) >= 0 ? c : null;
  }

  function anchor(href, label) {
    const a = document.createElement("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = label;
    return a;
  }

  // Text -> text nodes, and <a> for a substring only when it is exactly an allowed URL (or [label](allowed url)).
  function linkify(text, allowed) {
    const out = [];
    let last = 0;
    const push = (s) => { if (s) out.push(document.createTextNode(s)); };
    TOKEN.lastIndex = 0;
    let m;
    while ((m = TOKEN.exec(text)) !== null) {
      let tok = m[0];
      let link = null, label = null, used = tok;
      if (m[2] !== undefined) {
        link = allowedUrl(m[2], allowed);
        label = m[1] || link;
      } else {
        let cand = tok;
        for (;;) {
          link = allowedUrl(cand, allowed);
          if (link || !TRAIL.test(cand)) break;
          cand = cand.slice(0, -1);
        }
        used = cand;
        label = link;
      }
      if (!link) continue;   // left in the running text
      push(text.slice(last, m.index));
      out.push(anchor(link, label));
      last = m.index + used.length;
      TOKEN.lastIndex = last;
    }
    push(text.slice(last));
    return out;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { linkify, UI };
    return;
  }

  const cfg = JSON.parse(document.getElementById("cfg").textContent);
  const lang = UI[cfg.lang] ? cfg.lang : "en";
  const T = UI[lang];
  const q = new URLSearchParams(location.search);
  const pageUrl = q.get("page") || "";
  const base = "/w/" + encodeURIComponent(cfg.id);
  const $ = (id) => document.getElementById(id);
  const log = $("log"), form = $("form"), input = $("input"), sendBtn = $("send");
  const memory = {};
  const KEY = "rahkar-bot-conv-" + cfg.id;

  function stored() { try { return sessionStorage.getItem(KEY) || memory[KEY] || null; } catch (e) { return memory[KEY] || null; } }
  function store(v) {
    memory[KEY] = v;
    try { if (v) sessionStorage.setItem(KEY, v); else sessionStorage.removeItem(KEY); } catch (e) { /* kept in memory */ }
  }

  document.documentElement.lang = lang;
  if (lang === "fa") document.body.dir = "rtl";
  if (cfg.color && /^#[0-9a-fA-F]{6}$/.test(cfg.color)) document.documentElement.style.setProperty("--accent", cfg.color);
  $("title").textContent = cfg.name || "";
  $("close").setAttribute("aria-label", T.close);
  $("powered").textContent = T.powered;
  $("challenge-note").textContent = T.verify;
  input.placeholder = T.placeholder;
  sendBtn.textContent = T.send;
  $("close").addEventListener("click", () => { parent.postMessage("rahkar-bot-close", "*"); });

  function addMsg(kind, text) {
    const d = document.createElement("div");
    d.className = "msg " + kind;
    d.dir = "auto";   // mixed Persian and English text lays out by its own first strong character
    d.textContent = text;
    log.appendChild(d);
    log.scrollTop = log.scrollHeight;
    return d;
  }
  function showBot(el, text) {
    el.replaceChildren(...linkify(text, cfg.page_urls || []));
    log.scrollTop = log.scrollHeight;
  }
  function disable(on) { input.disabled = on; sendBtn.disabled = on; }
  function closedWith(line) { addMsg("note", line); disable(true); form.hidden = true; }

  if (cfg.greeting) showBot(addMsg("bot", ""), cfg.greeting);
  if (cfg.off) closedWith(T.unavailable);

  let tsScript = null;
  let widgetId = null;
  function loadTurnstile() {
    if (window.turnstile) return Promise.resolve();
    if (!tsScript) {
      tsScript = new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
        s.async = true;
        s.onload = resolve;
        s.onerror = () => { tsScript = null; reject(new Error("turnstile")); };
        document.head.appendChild(s);
      });
    }
    return tsScript;
  }

  function challenge() {
    return loadTurnstile().then(() => new Promise((resolve, reject) => {
      const box = $("challenge");
      const host = $("ts");
      host.replaceChildren();
      box.hidden = false;
      const done = () => { box.hidden = true; };
      if (widgetId !== null) { try { window.turnstile.remove(widgetId); } catch (e) { /* gone already */ } widgetId = null; }
      widgetId = window.turnstile.render(host, {
        sitekey: cfg.site_key, action: "chatbot", language: lang,
        callback: (t) => { done(); resolve(t); },
        "error-callback": () => { done(); reject(new Error("challenge")); },
        "timeout-callback": () => { done(); reject(new Error("challenge")); },
      });
    }));
  }

  // The conversation token: the stored one, else a fresh one after the challenge. null when the bot is off.
  async function ensureToken() {
    const have = stored();
    if (have) return have;
    const ts = await challenge();
    const r = await fetch(base + "/start", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ turnstile_token: ts, page_url: pageUrl }),
    });
    if (r.status === 409) return null;
    if (!r.ok) throw new Error("start");
    const j = await r.json();
    store(j.conversation_token);
    return j.conversation_token;
  }

  async function* events(resp) {
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, i);
        buf = buf.slice(i + 2);
        let name = "", data = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) name = line.slice(6).trim();
          else if (line.startsWith("data:")) data += line.slice(5).trim();
        }
        let parsed = {};
        try { parsed = JSON.parse(data); } catch (e) { /* no data */ }
        yield [name, parsed];
      }
    }
  }

  async function chat(message, retried) {
    const token = await ensureToken();
    if (!token) { closedWith(T.unavailable); return; }
    const resp = await fetch(base + "/chat", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ conversation_token: token, message, lang }),
    });
    if (resp.status === 400 && !retried) {   // a token that no longer works: drop it, start over once
      const bad = resp.headers.get("content-type") || "";
      store(null);
      if (bad.includes("json")) return chat(message, true);
    }
    if (!resp.ok) throw new Error("chat");
    const el = addMsg("bot", "");
    let text = "", ended = false;
    for await (const [name, d] of events(resp)) {
      if (name === "delta") { text += d.t || ""; showBot(el, text); }
      else if (name === "done") { ended = true; if (d.cut) showBot(el, text + (text ? " " : "") + T.cut); }
      else if (name === "unavailable") { ended = true; el.remove(); addMsg("note", T.unavailable); }
      else if (name === "busy") { ended = true; el.remove(); addMsg("note", T.busy); }
      else if (name === "limit") { ended = true; el.remove(); addMsg("note", T.limit); }
    }
    if (!ended) showBot(el, text + (text ? " " : "") + T.cut);
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const message = input.value.trim();
    if (!message || message.length > 1000) return;
    input.value = "";
    addMsg("me", message);
    disable(true);
    try {
      await chat(message, false);
    } catch (err) {
      addMsg("note", T.failed);
    } finally {
      if (!form.hidden) { disable(false); input.focus(); }
    }
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
  });
})();
