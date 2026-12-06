// New design: other. Does nothing unless a .nd-other element is on the page.
// These pages (sign-in, error, key rack, owner's area, setup, back office) are drawn and animated in
// CSS alone, so sign-in stays fast and works without scripts. This file only marks each root once,
// on load and after an HTMX swap, so later behaviour has one safe place to bind.
(function () {
  "use strict";
  function init() {
    var roots = document.querySelectorAll(".nd-other:not([data-nd-other-ready])");
    for (var i = 0; i < roots.length; i++) roots[i].setAttribute("data-nd-other-ready", "");
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
