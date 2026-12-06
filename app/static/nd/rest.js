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
      finder(root);
      returned(root);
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

  // The documents page: a search box and a binder chooser over the three lists. The lists are
  // complete in the HTML; this only hides the lines that do not match, and says how many are left.
  function finder(root) {
    var box = root.querySelector("[data-nr-find]");
    if (!box) return;
    var query = box.querySelector("input[type=search]");
    var kind = box.querySelector("select");
    var count = box.querySelector("[data-nr-find-count]");
    var sheets = root.querySelectorAll("[data-nr-kind]");
    var items = root.querySelectorAll("[data-nr-item]");
    if (!query || !kind || !items.length) return;      // nothing to search in: the box stays hidden
    box.hidden = false;

    function words(text) { return text.toLocaleLowerCase("he").replace(/\s+/g, " ").trim(); }
    function apply() {
      var needles = words(query.value).split(" ").filter(Boolean);
      var only = kind.value;
      var shown = 0;
      for (var s = 0; s < sheets.length; s++) {
        var sheet = sheets[s];
        var inKind = !only || sheet.getAttribute("data-nr-kind") === only;
        var lines = sheet.querySelectorAll("[data-nr-item]");
        var left = 0;
        for (var i = 0; i < lines.length; i++) {
          var text = words(lines[i].textContent);
          var hit = inKind;
          for (var w = 0; hit && w < needles.length; w++) hit = text.indexOf(needles[w]) !== -1;
          lines[i].hidden = !hit;
          if (hit) left++;
        }
        // a binder with nothing that matches steps aside; with no filter every binder shows (also an empty one)
        sheet.hidden = (needles.length || only) ? !left : false;
        shown += left;
      }
      if (!needles.length && !only) count.textContent = "";
      else if (!shown) count.textContent = "אין מסמך שמתאים לחיפוש. אפשר לקצר את החיפוש או לבחור בכל הקלסרים.";
      else if (shown === 1) count.textContent = "מוצג מסמך אחד מתוך " + items.length + ".";
      else count.textContent = "מוצגים " + shown + " מסמכים מתוך " + items.length + ".";
    }
    query.addEventListener("input", apply);
    kind.addEventListener("change", apply);
    apply();
  }

  // A form that was not accepted came back open with its reason: bring it into view. (The field
  // carries autofocus; this covers a browser that does not scroll to it.)
  function returned(root) {
    var reason = root.querySelector(".nr-pad-error");
    var pad = reason && reason.closest("details");
    if (!pad) return;
    pad.open = true;
    var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    pad.scrollIntoView({ block: "center", behavior: reduce ? "auto" : "smooth" });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
