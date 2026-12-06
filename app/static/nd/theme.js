// New design: the day/night choice, before the first paint. Loaded from <head> without `defer` on
// every page (also on the sign-in and error pages, which carry no frame), so it stays tiny.
// It also keeps the elevator doors shut over a page that was reached through them; shell.js opens them.
(function () {
  "use strict";
  var root = document.documentElement, mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function apply() {
    var t = null;
    try { t = window.localStorage.getItem("nd-theme"); } catch (e) { /* private mode */ }
    if (t !== "dark" && t !== "light") t = mq && mq.matches ? "dark" : "light";
    if (root.getAttribute("data-theme") !== t) root.setAttribute("data-theme", t);
  }
  apply();
  if (mq) { if (mq.addEventListener) mq.addEventListener("change", apply); else if (mq.addListener) mq.addListener(apply); }
  window.addEventListener("storage", function (e) { if (e.key === "nd-theme") apply(); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) apply(); });
  try {
    var trip = parseInt(window.sessionStorage.getItem("nd-trip") || "", 10), how = (window.performance.getEntriesByType("navigation")[0] || {}).type;
    window.sessionStorage.removeItem("nd-trip");
    if (trip > 0 && Date.now() - trip < 4000 && how !== "back_forward" && how !== "reload" && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      window.__ndTrip = trip;
      // the doors were still closing on the page that was left: carry on from where they were
      var gone = Date.now() - trip;
      if (gone < 180) root.style.setProperty("--nd-door-delay", (-gone) + "ms");
      root.setAttribute("data-nd-doors", gone < 180 ? "shut" : "held");
      // if the frame's script never arrives, the page must not stay covered
      window.setTimeout(function () { if (!window.__ndShell) root.removeAttribute("data-nd-doors"); }, 1500);
    }
  } catch (e) { /* no storage: no doors */ }
})();
