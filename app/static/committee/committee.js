/* Small enhancements for the committee and building-management screens (.cm).
   Every screen works fully without this file; nothing is hidden waiting for it.
   Load from base.html with `defer`. It starts itself on DOMContentLoaded and again after every
   htmx swap (the menu is boosted), and it is safe to run more than once on the same page. */
(function () {
  "use strict";

  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* 1. A pressed submit button shows that the request is on its way, and cannot be pressed twice. */
  function busyButtons(root) {
    root.querySelectorAll(".cm form").forEach(function (form) {
      if (form.dataset.cmBusy) return;
      form.dataset.cmBusy = "1";
      form.addEventListener("submit", function (event) {
        var button = event.submitter || form.querySelector("button[type=submit]");
        if (!button) return;
        if (button.getAttribute("aria-busy") === "true") { event.preventDefault(); return; }
        button.setAttribute("aria-busy", "true");
        /* a form that answers with a file (export, claim file, reports) never leaves the page */
        window.setTimeout(function () { button.removeAttribute("aria-busy"); }, 8000);
      });
    });
  }

  /* 2. File drop areas: highlight while a file is dragged over, and mark once a file is chosen. */
  function dropAreas(root) {
    root.querySelectorAll(".cm-drop").forEach(function (zone) {
      if (zone.dataset.cmDrop) return;
      zone.dataset.cmDrop = "1";
      var input = zone.querySelector("input[type=file]");
      if (!input) return;
      ["dragenter", "dragover"].forEach(function (name) {
        zone.addEventListener(name, function () { zone.classList.add("over"); });
      });
      ["dragleave", "drop"].forEach(function (name) {
        zone.addEventListener(name, function () { zone.classList.remove("over"); });
      });
      input.addEventListener("change", function () {
        zone.classList.toggle("has-file", input.files && input.files.length > 0);
      });
    });
  }

  /* 3. The payment list is a checklist: remember on this device which transfers were ticked. */
  function store() {
    try { return window.localStorage; } catch (error) { return null; }
  }
  function checklists(root) {
    root.querySelectorAll("[data-cm-batch]").forEach(function (card) {
      if (card.dataset.cmReady) return;
      card.dataset.cmReady = "1";
      var key = "cm-batch-" + card.dataset.cmBatch;
      var boxes = Array.prototype.slice.call(card.querySelectorAll("input[data-cm-tick]"));
      var note = card.querySelector("[data-cm-progress]");
      var base = note ? note.textContent : "";
      var saved = [];
      var storage = store();
      try { saved = JSON.parse((storage && storage.getItem(key)) || "[]"); } catch (error) { saved = []; }
      function show() {
        var done = boxes.filter(function (box) { return box.checked; }).length;
        if (note) note.textContent = done ? "סומנו " + done + " מתוך " + boxes.length + " העברות. " + (done === boxes.length ? "אפשר לאשר את הרשימה." : "הסימונים נשמרים במכשיר הזה בלבד.") : base;
      }
      boxes.forEach(function (box) {
        box.checked = saved.indexOf(box.dataset.cmTick) !== -1;
        box.addEventListener("change", function () {
          var ticked = boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.dataset.cmTick; });
          try { if (storage) storage.setItem(key, JSON.stringify(ticked)); } catch (error) { /* private mode: the ticks still work for this visit */ }
          show();
        });
      });
      show();
    });
  }

  /* 4. Large figures count up once. The final text is already in the page, so with motion off,
        or if anything here fails, the number simply stays as rendered. */
  function countUp(root) {
    if (reduce || !window.requestAnimationFrame) return;
    root.querySelectorAll(".cm-hero .cm-figure .num").forEach(function (num) {
      if (num.dataset.cmCounted) return;
      num.dataset.cmCounted = "1";
      var node = num.firstChild;
      if (!node || node.nodeType !== 3) return;
      var text = node.nodeValue;
      if (!/^-?[\d,]+$/.test(text)) return;
      var target = parseInt(text.replace(/,/g, ""), 10);
      if (!target || Math.abs(target) < 2) return;
      var started = null;
      function frame(now) {
        if (started === null) started = now;
        var t = Math.min(1, (now - started) / 600);
        var eased = 1 - Math.pow(1 - t, 3);
        node.nodeValue = t < 1 ? Math.round(target * eased).toLocaleString("en-US") : text;
        if (t < 1) window.requestAnimationFrame(frame);
      }
      window.requestAnimationFrame(frame);
    });
  }

  function start() {
    if (!document.querySelector(".cm")) return;
    busyButtons(document);
    dropAreas(document);
    checklists(document);
    countUp(document);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
  document.addEventListener("htmx:afterSettle", start);
})();
