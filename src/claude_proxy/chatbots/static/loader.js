// The snippet a site embeds. The chat app replaces the BOT slot below with {"id", "panel"}. It reads only the page's
// <html lang>/dir and its address, adds a launcher, and frames the chat panel (a separate origin) on click.
(function () {
  "use strict";
  const BOT = /*BOT*/null;
  if (!BOT || document.getElementById("rahkar-bot-" + BOT.id)) return;
  const root = document.documentElement;
  const rtl = (document.dir || root.dir) === "rtl";
  const lang = (root.lang || "en").slice(0, 2).toLowerCase();
  const side = rtl ? "left" : "right";
  let frame = null;

  const launcher = document.createElement("button");
  launcher.id = "rahkar-bot-" + BOT.id;
  launcher.type = "button";
  launcher.setAttribute("aria-label", "Chat");
  const NS = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(NS, "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("width", "28");
  icon.setAttribute("height", "28");
  const path = document.createElementNS(NS, "path");
  path.setAttribute("d", "M4 4h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z");
  path.setAttribute("fill", "#fff");
  icon.appendChild(path);
  launcher.appendChild(icon);
  const ls = launcher.style;
  ls.position = "fixed";
  ls.bottom = "16px";
  ls[side] = "16px";
  ls.width = "56px";
  ls.height = "56px";
  ls.borderRadius = "50%";
  ls.border = "0";
  ls.padding = "0";
  ls.cursor = "pointer";
  ls.background = "#1f2937";
  ls.boxShadow = "0 4px 14px rgba(0,0,0,.3)";
  ls.zIndex = "2147483646";

  function layout() {
    if (!frame) return;
    const s = frame.style;
    const small = window.innerWidth < 480;
    s.position = "fixed";
    s.border = "0";
    s.zIndex = "2147483647";
    s.background = "#fff";
    s.colorScheme = "light";
    if (small) {
      s.top = "0"; s.left = "0"; s.right = "auto"; s.bottom = "auto";
      s.width = "100%"; s.height = "100%"; s.maxHeight = "none"; s.borderRadius = "0"; s.boxShadow = "none";
    } else {
      s.top = "auto"; s.bottom = "16px"; s.width = "400px"; s.height = "600px";
      s.maxHeight = "calc(100% - 32px)"; s.borderRadius = "12px"; s.boxShadow = "0 8px 30px rgba(0,0,0,.3)";
      s.left = rtl ? "16px" : "auto"; s.right = rtl ? "auto" : "16px";
    }
  }

  function open() {
    if (!frame) {
      frame = document.createElement("iframe");
      frame.title = "Chat";
      frame.src = BOT.panel + "?lang=" + encodeURIComponent(lang) + "&page=" + encodeURIComponent(location.origin + location.pathname + location.search);
      document.body.appendChild(frame);
    }
    frame.style.display = "";
    layout();
    launcher.style.display = "none";
  }

  function close() {
    if (frame) frame.style.display = "none";
    launcher.style.display = "";
  }

  launcher.addEventListener("click", open);
  window.addEventListener("resize", layout);
  window.addEventListener("message", function (e) {
    if (frame && e.source === frame.contentWindow && e.data === "rahkar-bot-close") close();
  });
  function mount() { document.body.appendChild(launcher); }
  if (document.body) mount();
  else document.addEventListener("DOMContentLoaded", mount);
})();
