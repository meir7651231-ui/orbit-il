// New design: rest. Does nothing unless a .nd-rest element is on the page.
(function () {
  "use strict";

  function init() {
    var roots = document.querySelectorAll(".nd-rest");
    for (var n = 0; n < roots.length; n++) {
      var root = roots[n];
      if (root.getAttribute("data-nr-ready")) continue;
      root.setAttribute("data-nr-ready", "1");
      stagger(root, ".nr-pocket .nr-bcard");
      stagger(root, ".nr-tabs li");
      stagger(root, ".nr-cover");
      stars(root);
      shelf(root);
    }
  }

  // objects land one after the other: the index goes in through the CSSOM (no style attributes)
  function stagger(root, selector) {
    var items = root.querySelectorAll(selector);
    for (var i = 0; i < items.length; i++) items[i].style.setProperty("--i", String(Math.min(i, 12)));
  }

  // the rating as five stars, filled to the real figure; the figure itself stays in the text
  function stars(root) {
    var all = root.querySelectorAll(".nr-stars");
    for (var i = 0; i < all.length; i++) {
      var value = parseFloat(all[i].getAttribute("data-rating"));
      var fill = all[i].firstElementChild;
      if (!fill || isNaN(value)) continue;
      fill.style.width = Math.max(0, Math.min(5, value)) * 20 + "%";
      all[i].classList.add("on");
    }
  }

  // taking a binder off the shelf opens its index page: mark the page so it can answer
  function shelf(root) {
    var spines = root.querySelectorAll(".nr-spine");
    for (var i = 0; i < spines.length; i++) spines[i].addEventListener("click", pulled);
  }
  function pulled(event) {
    var id = (event.currentTarget.getAttribute("href") || "").slice(1);
    var heading = id && document.getElementById(id);
    var sheet = heading && heading.closest(".nr-sheet");
    if (!sheet) return;
    sheet.classList.remove("nr-pulled");
    void sheet.offsetWidth;
    sheet.classList.add("nr-pulled");
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
