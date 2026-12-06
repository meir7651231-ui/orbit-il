/* calls: the dispatcher's wall. Does nothing unless a .nd-calls element is on the page.
   - the wall clock shows the device's real time;
   - picking a note or a planner visit puts that ticket's short work order on the clipboard
     (the note stays a plain link: with a modifier key, or with no script, it opens the ticket);
   - a note can be lifted and swung, but it is not a way to change anything, so it springs back
     to its own pin when released. Nothing here writes data. */
(function () {
  "use strict";
  var REDUCED = window.matchMedia("(prefers-reduced-motion: reduce)");
  var clockTimer = 0;

  function each(root, selector, fn) { Array.prototype.forEach.call(root.querySelectorAll(selector), fn); }

  // ---- the wall clock: real time, one flap per changed digit
  function tick() {
    var clocks = document.querySelectorAll(".nd-calls [data-cl-clock]");
    if (!clocks.length) { window.clearInterval(clockTimer); clockTimer = 0; return; }
    var now = new Date(), text = ("0" + now.getHours()).slice(-2) + ":" + ("0" + now.getMinutes()).slice(-2);
    var digits = text.replace(":", "");
    Array.prototype.forEach.call(clocks, function (clock) {
      var label = clock.querySelector("[data-cl-clock-text]");
      if (label && label.textContent !== "השעה " + text) label.textContent = "השעה " + text;
      each(clock, ".cl-digits i", function (cell, index) {
        if (cell.textContent === digits[index] && !clock.hidden) return;
        cell.textContent = digits[index];
        if (!clock.hidden && !REDUCED.matches) { cell.classList.remove("t"); void cell.offsetWidth; cell.classList.add("t"); }
      });
      clock.hidden = false;
    });
  }

  // ---- the clipboard: one sheet at a time
  function show(root, id, opts) {
    var target = document.getElementById(id);
    if (!target || !root.contains(target) || !target.hasAttribute("data-cl-sheet")) return false;
    each(root, "[data-cl-sheet]", function (sheet) { sheet.hidden = sheet !== target; });
    each(root, "[data-cl-pick]", function (link) {
      var on = link.getAttribute("data-cl-pick") === id && link.classList.contains("cl-note") || (link.getAttribute("data-cl-pick") === id && link.classList.contains("cl-visit"));
      link.classList.toggle("sel", on);
      if (on) link.setAttribute("aria-current", "true"); else link.removeAttribute("aria-current");
    });
    var clip = root.querySelector("[data-cl-clip]");
    if (clip && !REDUCED.matches) { clip.classList.remove("thump"); void clip.offsetWidth; clip.classList.add("thump"); }
    if (opts && opts.focus) {
      var box = (clip || target).getBoundingClientRect();
      if (box.top < 0 || box.top > window.innerHeight * 0.7) (clip || target).scrollIntoView({ behavior: REDUCED.matches ? "auto" : "smooth", block: "start" });
      var first = id === "cl-new" ? target.querySelector("select, input:not([type=hidden]), textarea") : target;
      if (first) first.focus({ preventScroll: true });
    }
    return true;
  }

  // ---- a note hangs from the fingers while held, and goes back to its pin
  function tactile(note) {
    var down = false, moved = false, sx = 0, sy = 0, lx = 0, lt = 0, vx = 0, base = 0;
    function rest() {
      down = false;
      if (!moved) return;
      // the click that ends a drag is swallowed below; if none comes (released off the note), do not
      // let the flag swallow the next real click or Enter
      window.setTimeout(function () { moved = false; }, 0);
      note.classList.remove("drag");
      note.style.removeProperty("--dx"); note.style.removeProperty("--dy"); note.style.removeProperty("--r");
      var pin = note.querySelector(".cl-pin");
      if (pin && !REDUCED.matches) { pin.classList.remove("thunk"); void pin.offsetWidth; pin.classList.add("thunk"); }
    }
    note.addEventListener("pointerdown", function (e) {
      if (e.button !== 0 || e.pointerType === "touch") return;      // touch keeps scrolling the page
      down = true; moved = false; sx = lx = e.clientX; sy = e.clientY; lt = e.timeStamp; vx = 0;
      base = parseFloat(window.getComputedStyle(note).getPropertyValue("--r")) || 0;
    });
    note.addEventListener("pointermove", function (e) {
      if (!down) return;
      var dx = e.clientX - sx, dy = e.clientY - sy;
      if (!moved && Math.abs(dx) + Math.abs(dy) < 6) return;
      if (!moved) { moved = true; note.classList.add("drag"); try { note.setPointerCapture(e.pointerId); } catch (x) { /* not capturable */ } }
      var dt = Math.max(8, e.timeStamp - lt);
      vx = vx * 0.6 + ((e.clientX - lx) / dt * 1000) * 0.4; lx = e.clientX; lt = e.timeStamp;
      note.style.setProperty("--dx", dx + "px"); note.style.setProperty("--dy", dy + "px");
      if (!REDUCED.matches) note.style.setProperty("--r", (base + Math.max(-14, Math.min(14, vx * 0.014))).toFixed(2) + "deg");
    });
    note.addEventListener("pointerup", rest);
    note.addEventListener("pointercancel", rest);
    note.addEventListener("dragstart", function (e) { e.preventDefault(); });
    note.addEventListener("click", function (e) {
      if (moved) { moved = false; e.preventDefault(); e.stopImmediatePropagation(); }
    });
  }

  function init(root) {
    if (root.getAttribute("data-cl-ready") === "1") return;
    root.setAttribute("data-cl-ready", "1");
    each(root, "a.cl-note", tactile);
    root.addEventListener("click", function (e) {
      var link = e.target.closest ? e.target.closest("[data-cl-pick]") : null;
      if (!link || !root.contains(link) || e.defaultPrevented) return;
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      if (show(root, link.getAttribute("data-cl-pick"), { focus: true })) e.preventDefault();
    });
    // a form that was refused came back with its reason: bring the reason into view and tell a screen reader
    var refused = root.querySelector("[data-cl-error]");
    if (refused) {
      refused.scrollIntoView({ behavior: "auto", block: "center" });
      refused.focus({ preventScroll: true });
    }
  }

  function boot() {
    var roots = document.querySelectorAll(".nd-calls");
    if (!roots.length) return;
    Array.prototype.forEach.call(roots, init);
    tick();
    if (!clockTimer && document.querySelector(".nd-calls [data-cl-clock]")) clockTimer = window.setInterval(tick, 5000);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
  document.addEventListener("htmx:afterSwap", boot);
  document.addEventListener("htmx:load", boot);
})();
