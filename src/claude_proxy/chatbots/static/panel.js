// Placeholder (Task 9 writes the real panel script).
(function () {
  "use strict";
  const cfg = JSON.parse(document.getElementById("cfg").textContent);
  document.getElementById("greeting").textContent = cfg.greeting || cfg.name;
})();
