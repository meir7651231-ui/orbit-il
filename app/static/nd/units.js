/* Units area. Does nothing unless a .nd-units element is on the page. The pages work fully
   without this file; it adds the continuous reflection on the steel wall, the lift ride to the
   floor, the door that opens, the counting balance and the intercom's "later" button. */
(function () {
  "use strict";
  var RM = window.matchMedia("(prefers-reduced-motion: reduce)");
  var STORE = "nd-units:";

  function load(key) { try { return JSON.parse(window.sessionStorage.getItem(STORE + key) || "null"); } catch (e) { return null; } }
  function save(key, value) { try { window.sessionStorage.setItem(STORE + key, JSON.stringify(value)); } catch (e) { /* private mode */ } }
  function ils(agorot) { return (agorot / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function alive(root) { return document.body.contains(root); }
  function later(root, ms, fn) { window.setTimeout(function () { if (alive(root)) fn(); }, ms); }

  /* ---- the lobby ---- */
  function layoutWall(root) {
    var boxes = root.querySelector(".u-boxes");
    if (!boxes) return;
    var wall = boxes.getBoundingClientRect();
    boxes.style.setProperty("--ww", Math.round(wall.width) + "px");
    boxes.style.setProperty("--wh", Math.round(wall.height) + "px");
    boxes.querySelectorAll(".u-slot").forEach(function (slot) {
      var r = slot.getBoundingClientRect(), box = slot.querySelector(".u-box");
      if (!box) return;
      box.style.setProperty("--bx", Math.round(wall.left - r.left) + "px");
      box.style.setProperty("--by", Math.round(wall.top - r.top) + "px");
    });
  }

  function intercom(root) {
    var ic = root.querySelector("[data-icom]");
    if (!ic) return;
    var screens = [].slice.call(ic.querySelectorAll(".u-msg"));
    var put = load("later") || [];
    function show() {
      var open = screens.filter(function (s) { return put.indexOf(s.dataset.key) < 0; });
      screens.forEach(function (s) { s.hidden = s !== open[0]; });
      ic.hidden = !open.length;
      return open[0];
    }
    screens.forEach(function (s) {
      var btn = s.querySelector("[data-later]");
      if (!btn) return;
      btn.hidden = false;
      btn.addEventListener("click", function () {
        put.push(s.dataset.key);
        save("later", put.slice(-200));
        show();
      });
    });
    var first = show();
    if (first && !RM.matches && !load("rang:" + first.dataset.key)) {
      save("rang:" + first.dataset.key, 1);
      ic.classList.add("u-ringing");
      later(root, 1600, function () { ic.classList.remove("u-ringing"); });
    }
  }

  function initLobby(root) {
    layoutWall(root);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (alive(root)) layoutWall(root); });
    var boxes = root.querySelector(".u-boxes");
    if (boxes && !RM.matches) {
      boxes.addEventListener("pointermove", function (e) {
        var r = boxes.getBoundingClientRect();
        boxes.style.setProperty("--lx", Math.round(((e.clientX - r.left) / r.width - 0.5) * r.width * 0.22) + "px");
      });
    }
    save("at:" + root.dataset.building, { floor: 0, unit: null });   // the next ride starts in the lobby
    intercom(root);
  }

  /* ---- one unit ---- */
  function countUp(root) {
    var el = root.querySelector(".u-bal [data-count]");
    var total = el ? parseInt(el.dataset.count, 10) : 0;
    if (!el || !total || RM.matches) return;
    var t0 = window.performance.now();
    (function tick(now) {
      if (!alive(root)) return;
      var q = Math.min(1, (now - t0) / 900), ease = 1 - Math.pow(1 - q, 3);
      el.textContent = ils(q < 1 ? Math.round(total * ease) : total) + " ₪";
      if (q < 1) window.requestAnimationFrame(tick);
    })(t0);
  }

  function trail(root, upTo) {
    [].forEach.call(root.querySelectorAll(".u-trail li"), function (li, i) { li.classList.toggle("u-on", i <= upTo); });
  }

  function showDoor(root) {
    var hall = root.querySelector(".u-corr"), frame = root.querySelector(".u-frame.u-sel");
    if (!hall || !frame) return;
    var h = hall.getBoundingClientRect(), f = frame.getBoundingClientRect();
    hall.scrollLeft += (f.left + f.width / 2) - (h.left + h.width / 2);
  }

  function openDoor(root, done) {
    var frame = root.querySelector(".u-frame.u-sel");
    if (!frame) { if (done) done(); return; }
    frame.classList.add("u-press");
    trail(root, 2);
    later(root, 210, function () {
      frame.classList.add("u-open");
      var door = frame.querySelector("button.u-door");
      if (door) door.setAttribute("aria-expanded", "true");
      later(root, 260, function () { frame.classList.remove("u-press"); });
      later(root, 650, function () { trail(root, 3); if (done) done(); });
    });
  }

  function ride(root, from, to, done) {
    var el = root.querySelector(".u-elev"), num = root.querySelector(".u-elev-n"), ar = root.querySelector(".u-e-ar");
    if (!el || !num) { done(); return; }
    var up = to > from, leaves = el.querySelectorAll("s");
    function show(f) {
      num.textContent = f === 0 ? "ל" : String(f);
      var small = document.createElement("small");
      small.textContent = f === 0 ? "לובי" : "קומה";
      num.appendChild(small);
    }
    el.style.transition = "none";
    [].forEach.call(leaves, function (leaf) { leaf.style.transition = "none"; });
    show(from);
    if (ar) ar.className = "u-e-ar" + (up ? "" : " u-dn");
    el.classList.toggle("u-dn", !up);
    el.classList.add("u-shut");
    void el.offsetWidth;
    el.style.transition = "";
    [].forEach.call(leaves, function (leaf) { leaf.style.transition = ""; });
    var steps = Math.abs(to - from), step = up ? 1 : -1, f = from;
    var gap = Math.max(45, Math.min(420 / steps + 110, 1900 / steps));
    later(root, 320, function () {
      el.classList.add("u-moving");
      trail(root, 1);
      later(root, gap, function tick() {
        if (f !== to) { f += step; show(f); later(root, gap, tick); return; }
        el.classList.remove("u-moving");
        el.classList.add("u-arrived");
        later(root, 340, function () {
          el.classList.remove("u-shut");
          var hall = root.querySelector(".u-hall");
          if (hall) hall.classList.add("u-arrive");
          later(root, 620, done);
          later(root, 1400, function () { el.classList.remove("u-arrived"); });
        });
      });
    });
  }

  function initUnit(root) {
    var building = root.dataset.building, unit = root.dataset.unit;
    var floor = root.dataset.floor === "" ? null : parseInt(root.dataset.floor, 10);
    var was = load("at:" + building) || { floor: 0, unit: null };
    save("at:" + building, { floor: floor === null ? was.floor : floor, unit: unit });
    showDoor(root);

    var door = root.querySelector("button.u-door");
    if (door) {
      door.addEventListener("click", function () {
        var frame = door.closest(".u-frame"), open = !frame.classList.contains("u-open");
        frame.classList.toggle("u-open", open);
        door.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    var arriving = was.unit !== unit && !window.location.hash && !RM.matches;
    if (!arriving) { countUp(root); return; }
    var frame = root.querySelector(".u-frame.u-sel"), ledger = root.querySelector(".u-ledgerbox");
    if (frame) frame.classList.remove("u-open");
    if (ledger) ledger.classList.add("u-away");
    trail(root, 0);
    function arrive() {
      openDoor(root, function () {
        if (ledger) ledger.classList.remove("u-away");
        countUp(root);
      });
    }
    if (floor !== null && typeof was.floor === "number" && was.floor !== floor) ride(root, was.floor, floor, arrive);
    else { trail(root, 1); later(root, 200, arrive); }
  }

  function init() {
    [].forEach.call(document.querySelectorAll(".nd-units"), function (root) {
      if (root.dataset.ndReady) return;
      root.dataset.ndReady = "1";
      if (root.dataset.ndUnits === "lobby") initLobby(root);
      else if (root.dataset.ndUnits === "unit") initUnit(root);
    });
  }

  var resizing = null;
  window.addEventListener("resize", function () {
    window.clearTimeout(resizing);
    resizing = window.setTimeout(function () {
      [].forEach.call(document.querySelectorAll('.nd-units[data-nd-units="lobby"]'), layoutWall);
    }, 80);
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
