// Placeholder (Task 9 writes the real loader). The chat app replaces the BOT slot below with {"id", "panel"}.
(function () {
  "use strict";
  const BOT = /*BOT*/null;
  if (!BOT || document.getElementById("rahkar-bot-" + BOT.id)) return;
  const lang = (document.documentElement.lang || "en").slice(0, 2).toLowerCase();
  const frame = document.createElement("iframe");
  frame.id = "rahkar-bot-" + BOT.id;
  frame.title = "Chat";
  frame.src = BOT.panel + "?lang=" + encodeURIComponent(lang);
  frame.style.cssText = "position:fixed;right:16px;bottom:16px;width:360px;height:520px;border:0;z-index:2147483647";
  document.body.appendChild(frame);
})();
