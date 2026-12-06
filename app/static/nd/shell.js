// New design: shell. Does nothing unless a .nd-shell element is on the page.
// Loaded from <head> without `defer`: the theme and the state of the doors must be on <html>
// before the first paint. Everything that needs the page waits for DOMContentLoaded, and all
// listeners are delegated from `document`, so they survive an HTMX swap of the whole body.
(function () {
  "use strict";
  if (window.__ndShell) return;
  window.__ndShell = true;

  var root = document.documentElement;
  var THEME_KEY = "nd-theme";
  var TRIP_KEY = "nd-trip";
  var CLOSE_MS = 620;        // the length of the door animation in shell.css
  var HOLD_MS = 320;         // how long the sign stays readable before the doors open
  var LINK_RESCUE_MS = 3000; // a plain link that did not leave the page (a download, a failed request)
  var BOOST_RESCUE_MS = 8000;
  var dark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var calm = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;

  function shell() { return document.body && document.body.classList.contains("nd-shell"); }
  function still() { return !!(calm && calm.matches); }
  function store(kind) { try { return window[kind]; } catch (e) { return null; } }
  function read(kind, key) { try { return store(kind).getItem(key); } catch (e) { return null; } }
  function write(kind, key, value) {
    try { if (value == null) store(kind).removeItem(key); else store(kind).setItem(key, value); } catch (e) { /* private mode */ }
  }

  // ---- day / night -------------------------------------------------------------------
  function chosenTheme() { var v = read("localStorage", THEME_KEY); return v === "dark" || v === "light" ? v : null; }
  function theme() { return chosenTheme() || (dark && dark.matches ? "dark" : "light"); }
  function applyTheme() {
    var t = theme();
    if (root.getAttribute("data-theme") !== t) root.setAttribute("data-theme", t);
    var switches = document.querySelectorAll(".nd-shell [data-nd-theme]");
    for (var i = 0; i < switches.length; i++) {
      switches[i].hidden = false;
      switches[i].setAttribute("aria-pressed", t === "dark" ? "true" : "false");
    }
  }
  applyTheme();
  if (dark) {
    if (dark.addEventListener) dark.addEventListener("change", applyTheme); else if (dark.addListener) dark.addListener(applyTheme);
  }
  window.addEventListener("storage", function (e) { if (e.key === THEME_KEY) applyTheme(); });

  // ---- the doors ----------------------------------------------------------------------
  var timers = { held: 0, open: 0, clear: 0, rescue: 0, floors: 0 };
  var closedAt = 0;    // when the doors are (or were) fully shut
  var boosted = false; // a boosted navigation is on its way

  function stop(name) { if (timers[name]) { clearTimeout(timers[name]); clearInterval(timers[name]); timers[name] = 0; } }
  function doors(state) { if (state) root.setAttribute("data-nd-doors", state); else root.removeAttribute("data-nd-doors"); }
  function resetPanel() {
    stop("floors");
    var lit = document.querySelectorAll(".nd-shell .nd-fb.nd-call");
    for (var i = 0; i < lit.length; i++) lit[i].classList.remove("nd-call");
    var disp = document.querySelector(".nd-shell .nd-disp");
    if (!disp) return;
    disp.classList.remove("nd-moving");
    // back to what the server wrote for the page that is showing
    var mark = disp.querySelector(".nd-disp-mark"), label = disp.querySelector(".nd-disp-name");
    if (mark && disp.hasAttribute("data-nd-mark")) mark.textContent = disp.getAttribute("data-nd-mark");
    if (label && disp.hasAttribute("data-nd-name")) label.textContent = disp.getAttribute("data-nd-name");
  }
  function clearDoors() {
    stop("held"); stop("open"); stop("clear"); stop("rescue");
    boosted = false;
    doors(null);
    root.style.removeProperty("--nd-door-delay");
    resetPanel();
  }
  // Open the doors (after `wait` ms), then take them out of the way.
  function openDoors(wait) {
    stop("held"); stop("open"); stop("clear"); stop("rescue");
    boosted = false;
    if (!root.hasAttribute("data-nd-doors")) { resetPanel(); return; }
    timers.open = setTimeout(function () {
      timers.open = 0;
      resetPanel();
      doors("open");
      timers.clear = setTimeout(clearDoors, CLOSE_MS + 40);
    }, Math.max(0, wait || 0));
  }
  function shutDoors(elapsed) {
    stop("held"); stop("open"); stop("clear");
    elapsed = Math.min(Math.max(elapsed || 0, 0), CLOSE_MS);
    closedAt = Date.now() + CLOSE_MS - elapsed;
    if (elapsed >= CLOSE_MS) { doors("held"); return; }
    root.style.setProperty("--nd-door-delay", (-elapsed) + "ms");
    doors("shut");
    timers.held = setTimeout(function () { timers.held = 0; doors("held"); }, CLOSE_MS - elapsed + 30);
  }

  // The panel item that a link leads to, by the same rule the template uses for aria-current.
  function floorOf(url) {
    var items = document.querySelectorAll(".nd-shell .nd-floors a.nd-fb"), best = null, bestLength = -1;
    for (var i = 0; i < items.length; i++) {
      var p = items[i].pathname;
      if ((url.pathname === p || url.pathname.indexOf(p + "/") === 0) && p.length > bestLength) { best = items[i]; bestLength = p.length; }
    }
    return best;
  }
  function nameOf(item) { var n = item && item.querySelector(".nd-fb-name"); return n ? n.textContent.trim() : ""; }
  // What the sign and the display say while the doors are shut on the page being left.
  function announce(link, url) {
    var item = link.classList.contains("nd-fb") ? link : floorOf(url);
    var current = document.querySelector('.nd-shell .nd-floors a.nd-fb[aria-current="page"]');
    var sign = document.querySelector(".nd-shell .nd-sign");
    var text = (link.textContent || "").replace(/\s+/g, " ").trim();
    var name = item ? nameOf(item) : (text && text.length <= 28 ? text : "");
    if (sign) {
      var level = sign.querySelector("small"), title = sign.querySelector("b");
      if (level) level.textContent = item ? item.getAttribute("data-nd-level") || "" : "";
      if (title) title.textContent = name || "…";
    }
    if (!item) return;
    if (item !== current) item.classList.add("nd-call");
    var disp = document.querySelector(".nd-shell .nd-disp");
    if (!disp || item === current) return;
    var items = Array.prototype.slice.call(document.querySelectorAll(".nd-shell .nd-floors a.nd-fb"));
    var from = Math.max(0, items.indexOf(current)), to = items.indexOf(item);
    var mark = disp.querySelector(".nd-disp-mark"), label = disp.querySelector(".nd-disp-name"), arrow = disp.querySelector("u");
    if (arrow) arrow.textContent = to >= from ? "▲" : "▼";
    disp.classList.add("nd-moving");
    var at = from;
    var step = function () {
      if (at !== to) at += to > from ? 1 : -1;
      if (mark) mark.textContent = items[at].getAttribute("data-nd-mark") || "";
      if (at === to) { if (label) label.textContent = nameOf(item); stop("floors"); }
    };
    stop("floors");
    timers.floors = setInterval(step, Math.max(40, Math.min(150, Math.round(CLOSE_MS / Math.max(1, Math.abs(to - from))))));
  }

  // A plain link that takes the whole window to another page of this app.
  function leavingLink(e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return null;
    var a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (!a || a.hasAttribute("download") || a.hasAttribute("data-nd-no-doors")) return null;
    var target = (a.getAttribute("target") || "").toLowerCase();
    if (target && target !== "_self") return null;
    var url;
    try { url = new URL(a.href, window.location.href); } catch (err) { return null; }
    if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) return null;
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return null;
    if (/\.[a-z0-9]{2,5}$/i.test(url.pathname) || /\/(file|download)$/i.test(url.pathname) || url.pathname.indexOf("/static/") === 0) return null; // files, not pages
    return { link: a, url: url };
  }

  document.addEventListener("click", function (e) {
    if (!shell()) return;
    var sw = e.target && e.target.closest ? e.target.closest(".nd-shell [data-nd-theme]") : null;
    if (sw) {
      write("localStorage", THEME_KEY, theme() === "dark" ? "light" : "dark");
      // when the store is not available the choice still holds for this page
      root.setAttribute("data-theme", chosenTheme() || (root.getAttribute("data-theme") === "dark" ? "light" : "dark"));
      var all = document.querySelectorAll(".nd-shell [data-nd-theme]");
      for (var i = 0; i < all.length; i++) all[i].setAttribute("aria-pressed", root.getAttribute("data-theme") === "dark" ? "true" : "false");
      return;
    }
    if (still() || boosted) return;
    // The navigation itself is never touched or delayed: the doors only close over it.
    var leaving = leavingLink(e);
    if (!leaving) return;
    shutDoors(0);
    announce(leaving.link, leaving.url);
    write("sessionStorage", TRIP_KEY, String(Date.now()));
    stop("rescue");
    timers.rescue = setTimeout(function () { timers.rescue = 0; write("sessionStorage", TRIP_KEY, null); openDoors(0); }, LINK_RESCUE_MS);
  });

  // Boosted navigation (HTMX swaps the body in place). Only links: a form is never covered.
  document.addEventListener("htmx:beforeRequest", function (e) {
    var d = e.detail || {}, el = d.elt;
    if (!shell() || still() || !d.boosted || !el || el.tagName !== "A") return;
    var url;
    try { url = new URL(el.href, window.location.href); } catch (err) { return; }
    boosted = true;
    shutDoors(0);
    announce(el, url);
    stop("rescue");
    timers.rescue = setTimeout(function () { timers.rescue = 0; openDoors(0); }, BOOST_RESCUE_MS);
  });
  document.addEventListener("htmx:beforeSwap", function (e) {
    if (!boosted) return;
    var d = e.detail || {};
    if (!d.shouldSwap) { openDoors(0); return; }
    // hold the new page back until the doors have met
    var left = closedAt - Date.now();
    if (left > 0 && !d.swapOverride) d.swapOverride = "innerHTML swap:" + Math.ceil(left) + "ms";
  });
  function arrived() {
    applyTheme();
    showCurrent();
    if (!boosted) return;
    // the new body brought new doors: they stand shut, with the sign of the page that arrived
    stop("held");
    root.style.removeProperty("--nd-door-delay");
    doors("held");
    openDoors(HOLD_MS);
  }
  document.addEventListener("htmx:afterSwap", function (e) { if (e.detail && e.detail.target === document.body) arrived(); });
  ["htmx:responseError", "htmx:sendError", "htmx:timeout", "htmx:swapError", "htmx:onLoadError", "htmx:sseError"].forEach(function (name) {
    document.addEventListener(name, function () { openDoors(0); });
  });
  document.addEventListener("htmx:afterRequest", function (e) { if (boosted && e.detail && e.detail.failed) openDoors(0); });
  document.addEventListener("htmx:historyRestore", function () { clearDoors(); applyTheme(); showCurrent(); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) { clearDoors(); applyTheme(); } });

  // On phones the buttons scroll sideways: bring the lit one into view.
  function showCurrent() {
    var current = document.querySelector('.nd-shell .nd-floors a.nd-fb[aria-current="page"]');
    var strip = current && current.closest("ul");
    if (!strip || strip.scrollWidth <= strip.clientWidth + 1) return;
    var a = current.getBoundingClientRect(), b = strip.getBoundingClientRect();
    strip.scrollLeft += (a.left + a.width / 2) - (b.left + b.width / 2);
  }

  // Arriving through a plain link: the page that was left closed the doors and noted when.
  var trip = parseInt(read("sessionStorage", TRIP_KEY) || "", 10);
  write("sessionStorage", TRIP_KEY, null);
  var travelling = !still() && trip > 0 && Date.now() - trip >= 0 && Date.now() - trip < 2 * LINK_RESCUE_MS;
  if (travelling) shutDoors(Date.now() - trip);

  function ready() {
    if (!shell()) { clearDoors(); return; }
    applyTheme();
    showCurrent();
    if (travelling) { travelling = false; openDoors(Math.max(0, closedAt - Date.now()) + HOLD_MS); }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready); else ready();
})();
