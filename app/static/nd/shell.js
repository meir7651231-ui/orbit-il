// New design: shell. Does nothing unless a .nd-shell element is on the page.
// Loaded with `defer`: theme.js (tiny, in <head>) has already put the theme and the state of the
// doors on <html> before the first paint. All listeners are delegated from `document`, so they
// survive an HTMX swap of the whole body.
//
// The doors never hold a page back for show. They close over the old page while the request is
// on its way (CLOSE_MS) and open over the new one (OPEN_MS, the page is already there underneath
// and can be used). A server that answers slower than the doors close costs nothing extra.
(function () {
  "use strict";
  if (window.__ndShell) return;
  window.__ndShell = true;

  var root = document.documentElement;
  var THEME_KEY = "nd-theme";
  var TRIP_KEY = "nd-trip";
  var SCROLL_KEY = "nd-scroll";
  var CLOSE_MS = 160;        // the doors closing, as in shell.css
  var OPEN_MS = 180;         // the doors opening, as in shell.css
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

  // ---- where the page was scrolled to when a panel button swapped it away ---------------
  // Back after a boosted navigation reloads the page from the server (nothing private is kept in
  // an HTMX history cache), and the browser then forgets how far down it was. We remember.
  function here() { return window.location.pathname + window.location.search; }
  function scrolls() { try { return JSON.parse(read("sessionStorage", SCROLL_KEY) || "{}") || {}; } catch (e) { return {}; } }
  function keepScroll() {
    var all = scrolls(), keys;
    delete all[here()];
    all[here()] = Math.round(window.pageYOffset || 0);
    keys = Object.keys(all);
    while (keys.length > 20) delete all[keys.shift()];
    write("sessionStorage", SCROLL_KEY, JSON.stringify(all));
  }
  function takeScroll(key) {
    key = key || here();
    var all = scrolls(), y = all[key];
    if (y === undefined) return 0;
    delete all[key];
    write("sessionStorage", SCROLL_KEY, JSON.stringify(all));
    return y > 0 ? y : 0;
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
  var timers = { held: 0, open: 0, clear: 0, rescue: 0, floors: 0, toast: 0 };
  var closedAt = 0;    // when the doors are (or were) fully shut
  var boosted = false; // a boosted navigation is on its way, behind the doors
  var pending = null;  // the request of the boosted navigation that is on its way (with or without doors)
  var pendingHref = "";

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
      timers.clear = setTimeout(clearDoors, OPEN_MS + 20);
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
    var items = document.querySelectorAll(".nd-shell .nd-all a.nd-fb"), best = null, bestLength = -1;
    for (var i = 0; i < items.length; i++) {
      var p = items[i].pathname;
      if ((url.pathname === p || url.pathname.indexOf(p + "/") === 0) && p.length > bestLength) { best = items[i]; bestLength = p.length; }
    }
    return best;
  }
  function nameOf(item) { var n = item && item.querySelector(".nd-fb-name"); return n ? n.textContent.trim() : ""; }
  // What the sign and the display say while the doors are shut on the page being left.
  function announce(link, url) {
    var item = floorOf(url);
    var current = document.querySelector('.nd-shell .nd-all a.nd-fb[aria-current="page"]');
    var sign = document.querySelector(".nd-shell .nd-sign");
    var text = (link.textContent || "").replace(/\s+/g, " ").trim();
    var name = item ? nameOf(item) : (text && text.length <= 28 ? text : "");
    if (sign) {
      var level = sign.querySelector("small"), title = sign.querySelector("b");
      if (level) level.textContent = item ? item.getAttribute("data-nd-level") || "" : "";
      if (title) title.textContent = name || "…";
    }
    if (!item) return;
    if (item !== current) {
      item.classList.add("nd-call");
      if (link !== item && link.classList.contains("nd-fb")) link.classList.add("nd-call");
    }
    var disp = document.querySelector(".nd-shell .nd-disp");
    if (!disp || item === current) return;
    var items = Array.prototype.slice.call(document.querySelectorAll(".nd-shell .nd-all a.nd-fb"));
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
    timers.floors = setInterval(step, Math.max(25, Math.min(90, Math.round(CLOSE_MS / Math.max(1, Math.abs(to - from))))));
  }

  // A plain link that takes the whole window to another page of this app.
  function leavingLink(e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return null;
    var a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (!a || a.hasAttribute("download") || a.hasAttribute("data-nd-no-doors") || (a.getAttribute("href") || "").charAt(0) === "#") return null;
    var target = (a.getAttribute("target") || "").toLowerCase();
    if (target && target !== "_self") return null;
    var url;
    try { url = new URL(a.href, window.location.href); } catch (err) { return null; }
    if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) return null;
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return null;
    if (/\.[a-z0-9]{2,5}$/i.test(url.pathname) || /\/(file|download|invoice|document)$/i.test(url.pathname) || url.pathname.indexOf("/static/") === 0) return null; // files, not pages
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
    // the key that opens the whole panel as a sheet on phones, and whatever closes it
    var key = e.target && e.target.closest ? e.target.closest(".nd-shell [data-nd-more]") : null;
    if (key) { e.preventDefault(); sheet(!sheetOpen(), true); return; }
    if (sheetOpen()) {
      var inside = e.target && e.target.closest ? e.target.closest(".nd-shell .nd-all") : null;
      var closer = e.target && e.target.closest ? e.target.closest(".nd-shell [data-nd-close]") : null;
      if (closer) e.preventDefault();
      if (closer || !inside) sheet(false, !!closer);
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
    // a later listener may have taken the click for itself: then nothing is leaving
    setTimeout(function () { if (e.defaultPrevented && !boosted) { write("sessionStorage", TRIP_KEY, null); clearDoors(); } }, 0);
  });

  // ---- the whole panel as a sheet (phones) ------------------------------------------------
  function sheetOpen() { return root.hasAttribute("data-nd-sheet"); }
  function sheet(open, moveFocus) {
    var key = document.querySelector(".nd-shell [data-nd-more]"), all = document.querySelector(".nd-shell .nd-all");
    if (!key || !all) return;
    if (open) root.setAttribute("data-nd-sheet", ""); else root.removeAttribute("data-nd-sheet");
    key.setAttribute("aria-expanded", open ? "true" : "false");
    if (!moveFocus) return;
    var to = open ? (all.querySelector('a.nd-fb[aria-current="page"]') || all.querySelector("a.nd-fb")) : key;
    if (to) { try { to.focus({ preventScroll: true }); } catch (err) { to.focus(); } }
  }
  document.addEventListener("keydown", function (e) { if ((e.key === "Escape" || e.key === "Esc") && sheetOpen()) { e.preventDefault(); sheet(false, true); } });
  // the keyboard left the sheet: close it, so that nothing behind it is reached blind
  document.addEventListener("focusin", function (e) {
    if (sheetOpen() && e.target && e.target.closest && !e.target.closest(".nd-shell .nd-all") && !e.target.closest(".nd-shell [data-nd-more]")) sheet(false, false);
  });

  // ---- a word from the frame (a navigation that failed) -------------------------------------
  function say(text) {
    var toast = document.querySelector(".nd-shell [data-nd-toast]");
    if (!toast) return;
    stop("toast");
    toast.textContent = text;
    toast.hidden = !text;
    if (text) timers.toast = setTimeout(function () { timers.toast = 0; toast.hidden = true; toast.textContent = ""; }, 8000);
  }

  // Boosted navigation (HTMX swaps the body in place). Only links: a form is never covered.
  document.addEventListener("htmx:beforeRequest", function (e) {
    var d = e.detail || {}, el = d.elt;
    if (!shell() || !d.boosted || !el || el.tagName !== "A") return;
    var url;
    try { url = new URL(el.href, window.location.href); } catch (err) { return; }
    pending = d.xhr || null;
    pendingHref = url.href;
    keepScroll();
    say("");
    sheet(false, false);
    if (still()) return;
    boosted = true;
    shutDoors(0);
    announce(el, url);
    stop("rescue");
    timers.rescue = setTimeout(function () { timers.rescue = 0; openDoors(0); }, BOOST_RESCUE_MS);
  });
  document.addEventListener("htmx:beforeSwap", function (e) {
    var d = e.detail || {};
    if (!pending || d.xhr !== pending) return; // some other HTMX request: not ours to touch
    if (d.isError) {
      // HTMX would drop an error answer and leave the button dead (an expired session, a 403, a 500):
      // go there the plain way instead, so the person gets the server's own page for it
      var href = pendingHref;
      pending = null;
      openDoors(0);
      if (href) window.location.assign(href);
      return;
    }
    if (!d.shouldSwap) { pending = null; openDoors(0); return; }
    // hold the new page back until the doors have met
    var left = closedAt - Date.now();
    if (boosted && left > 0 && !d.swapOverride) d.swapOverride = "innerHTML show:top swap:" + Math.ceil(left) + "ms";
  });
  // A boosted page has arrived: put the keyboard at the top of the new content and say its name,
  // as a full page load would.
  function landed() {
    var main = document.getElementById("main");
    if (main) {
      if (!main.hasAttribute("tabindex")) main.setAttribute("tabindex", "-1");
      try { main.focus({ preventScroll: true }); } catch (err) { main.focus(); }
    }
    setTimeout(function () {
      var live = document.querySelector(".nd-shell [data-nd-live]");
      if (live) live.textContent = document.title;
    }, 150);
  }
  function arrived(xhr) {
    applyTheme();
    if (pending && xhr === pending) {
      pending = null;
      // the address bar may still show the page that was left: name the one that arrived
      try { var to = new URL(pendingHref); takeScroll(to.pathname + to.search); } catch (err) { /* keep it */ }
      landed();
    }
    if (!boosted) return;
    // the new body brought new doors: they stand shut, with the sign of the page that arrived
    stop("held");
    root.style.removeProperty("--nd-door-delay");
    doors("held");
    openDoors(0);
  }
  document.addEventListener("htmx:afterSwap", function (e) { if (e.detail && e.detail.target === document.body) arrived(e.detail.xhr); });
  // An HTMX request that failed. When it is the navigation behind the doors, or when we cannot tell, open them.
  function failed(e) {
    var xhr = e.detail && e.detail.xhr;
    if (pending && xhr && xhr !== pending) return;
    // the server could not be reached at all: the page stays, and the person is told
    if (pending && (e.type === "htmx:sendError" || e.type === "htmx:timeout")) say("אין חיבור לשרת, הדף לא הוחלף. כדאי לבדוק את החיבור לרשת ולנסות שוב.");
    pending = null;
    openDoors(0);
  }
  ["htmx:responseError", "htmx:sendError", "htmx:timeout", "htmx:swapError", "htmx:onLoadError"].forEach(function (name) {
    document.addEventListener(name, failed);
  });
  document.addEventListener("htmx:afterRequest", function (e) { if (boosted && e.detail && e.detail.failed) failed(e); });
  document.addEventListener("htmx:historyRestore", function () { clearDoors(); sheet(false, false); applyTheme(); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) { pending = null; clearDoors(); sheet(false, false); applyTheme(); } });

  // Arriving through a plain link: the page that was left closed the doors and noted when;
  // theme.js found the note and kept the doors shut from the first paint.
  var trip = window.__ndTrip || 0;
  window.__ndTrip = 0;
  var how = "";
  try { how = (window.performance.getEntriesByType("navigation")[0] || {}).type || ""; } catch (err) { /* older browsers */ }
  var travelling = trip > 0 && root.hasAttribute("data-nd-doors");

  function ready() {
    if (!shell()) { clearDoors(); return; }
    if (window.location.hash === "#nd-all") { try { window.history.replaceState(null, "", here()); } catch (err) { /* stays */ } }
    applyTheme();
    var y = takeScroll();
    if (y && (how === "back_forward" || how === "reload")) {
      // now, and again once the browser has finished its own (forgetful) restoring
      var put = function () { window.scrollTo(0, y); };
      put();
      window.addEventListener("load", function () { put(); setTimeout(put, 0); });
    }
    if (travelling) { travelling = false; openDoors(Math.max(0, trip + CLOSE_MS - Date.now())); }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready); else ready();
  window.__ndShellReady = true;
})();
