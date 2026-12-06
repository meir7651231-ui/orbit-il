// New design: debt. Does nothing unless a .nd-debt element is on the page.
// The folders are rendered by the server, one per open debt case. This script only:
//  - turns the stacked folders into a drawer where one folder is pulled out at a time (tabs),
//  - tilts the open folder slightly under the mouse,
//  - replays the signing of a warning letter, and only after the server really approved it.
(function () {
  "use strict";
  var TAB_KEY = "nd-debt-tab", SIGN_KEY = "nd-debt-signed", FORM_KEY = "nd-debt-form";

  function store(key, value) {
    try {
      if (value === undefined) return window.sessionStorage.getItem(key);
      if (value === null) window.sessionStorage.removeItem(key); else window.sessionStorage.setItem(key, value);
    } catch (e) { /* storage may be blocked: the page works without it */ }
    return null;
  }
  function calm() { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; }

  function init(root) {
    // The mark lives on the element object, not in an attribute: a page that HTMX restores from
    // its history snapshot is new markup, and it must be wired again.
    if (root.ndDebtReady) return;
    root.ndDebtReady = true;
    var tabs = [].slice.call(root.querySelectorAll(".tabs .tab"));
    var folders = [].slice.call(root.querySelectorAll(".folders .folder"));
    var strip = root.querySelector(".tabs");

    function select(id, opts) {
      opts = opts || {};
      folders.forEach(function (f) {
        var on = f.id === id;
        f.hidden = !on;
        f.classList.remove("pull");
        f.style.transform = "";
        if (on && opts.animate && !calm()) { void f.offsetWidth; f.classList.add("pull"); }
      });
      tabs.forEach(function (t) {
        var on = t.getAttribute("data-case") === id;
        t.setAttribute("aria-selected", on ? "true" : "false");
        t.tabIndex = on ? 0 : -1;
        if (on && opts.focus) t.focus();
        if (on && t.scrollIntoView) t.scrollIntoView({ block: "nearest", inline: "nearest" });
      });
      store(TAB_KEY, id);
    }

    if (tabs.length && folders.length) {
      strip.setAttribute("role", "tablist");
      // the strip has no scrollbar: a mouse wheel over it moves along the tabs
      strip.addEventListener("wheel", function (e) {
        if (strip.scrollWidth <= strip.clientWidth || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
        var before = strip.scrollLeft;
        strip.scrollLeft -= e.deltaY;                                                    // RTL: forward is negative
        if (strip.scrollLeft !== before) e.preventDefault();
      }, { passive: false });
      tabs.forEach(function (t, i) {
        var id = t.getAttribute("data-case");
        t.setAttribute("role", "tab");
        t.id = "tab-" + id;
        t.setAttribute("aria-controls", id);
        t.addEventListener("click", function (e) {
          e.preventDefault();
          if (t.getAttribute("aria-selected") !== "true") select(id, { animate: true });
        });
        t.addEventListener("keydown", function (e) {
          var step = e.key === "ArrowLeft" ? 1 : e.key === "ArrowRight" ? -1 : 0;       // RTL: left is forward
          var to = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : step ? (i + step + tabs.length) % tabs.length : -1;
          if (e.key === " ") { e.preventDefault(); t.click(); return; }
          if (to < 0) return;
          e.preventDefault();
          select(tabs[to].getAttribute("data-case"), { animate: true, focus: true });
        });
      });
      folders.forEach(function (f) { f.setAttribute("role", "tabpanel"); f.setAttribute("aria-labelledby", "tab-" + f.id + " case-h-" + f.id.replace("case-", "")); });
      var ids = folders.map(function (f) { return f.id; });
      var hash = (window.location.hash || "").slice(1), kept = store(TAB_KEY);
      select(ids.indexOf(hash) >= 0 ? hash : ids.indexOf(kept) >= 0 ? kept : ids[0], { animate: true });
    }

    // the open folder leans a little toward the mouse
    var drawer = root.querySelector(".drawer");
    if (drawer && folders.length && !calm()) {
      drawer.addEventListener("pointermove", function (e) {
        if (e.pointerType !== "mouse") return;
        var f = root.querySelector(".folder:not([hidden])");
        if (!f || f.classList.contains("pull") && f.getAnimations && f.getAnimations().length) return;
        var r = drawer.getBoundingClientRect();
        f.style.transform = "rotateX(" + (((e.clientY - r.top) / r.height - .5) * -1.6).toFixed(2) + "deg) rotateY(" +
          (((e.clientX - r.left) / r.width - .5) * 1.8).toFixed(2) + "deg)";
      });
      drawer.addEventListener("pointerleave", function () {
        var f = root.querySelector(".folder:not([hidden])");
        if (f) f.style.transform = "";
      });
    }

    // A form that the server refused comes back as a fresh page with an error message. What the
    // user typed is kept for that one page, so it does not have to be typed again: the values are
    // remembered on submit and put back only if the next page reports an error.
    [].forEach.call(root.querySelectorAll(".sheet form"), function (form) {
      form.addEventListener("submit", function () {
        var kept = {};
        [].forEach.call(form.querySelectorAll("input[name]:not([type=hidden]),select[name],textarea[name]"), function (f) { kept[f.name] = f.value; });
        store(FORM_KEY, JSON.stringify({ action: form.getAttribute("action"), at: Date.now(), values: kept }));
      });
    });
    var draft = null;
    try { draft = JSON.parse(store(FORM_KEY) || "null"); } catch (e) { draft = null; }
    if (draft) {
      store(FORM_KEY, null);
      var refused = document.querySelector(".nd-notes .notice.bad");
      var back = refused && Date.now() - draft.at < 60000 ? [].filter.call(root.querySelectorAll(".sheet form"), function (f) {
        return f.getAttribute("action") === draft.action;
      })[0] : null;
      if (back) {
        Object.keys(draft.values).forEach(function (name) {
          var field = back.querySelector('[name="' + name + '"]');
          if (field) field.value = draft.values[name];
        });
        var sheet = back.closest("details"), home = back.closest(".folder");
        if (sheet) sheet.open = true;
        if (home && home.hidden) select(home.id, {});
      }
    }

    // Approving a warning letter is a real POST. We only remember which letter was sent for
    // approval; the animation plays on the next page, and only if the server now reports that
    // very letter as approved. A refused approval comes back unapproved, so nothing plays.
    [].forEach.call(root.querySelectorAll("form[data-approve]"), function (form) {
      form.addEventListener("submit", function () { store(SIGN_KEY, form.getAttribute("data-approve") + "@" + Date.now()); });
    });
    var asked = (store(SIGN_KEY) || "").split("@");
    if (asked[0]) {
      store(SIGN_KEY, null);
      var env = null, fresh = Date.now() - Number(asked[1]) < 60000;        // only the page right after the approval
      [].forEach.call(root.querySelectorAll(".env[data-letter]"), function (e) {
        var gone = e.getAttribute("data-delivery");                          // approved, but did it leave?
        if (fresh && e.getAttribute("data-letter") === asked[0] && e.hasAttribute("data-approved") &&
            gone !== "none" && gone !== "failed" && gone !== "waiting") env = e;
      });
      if (env && !calm()) sign(env);
    }
  }

  // the pen signs, the letter slides into the envelope, the flap closes, the postmark lands
  function sign(env) {
    var folder = env.closest(".folder");
    if (folder && folder.hidden) return;
    env.classList.add("instant", "open");
    if (env.scrollIntoView) env.scrollIntoView({ block: "center" });
    void env.offsetWidth;
    env.classList.remove("instant");
    window.setTimeout(function () { env.classList.add("signing"); }, 350);
    window.setTimeout(function () { env.classList.add("sealed"); }, 900);
    window.setTimeout(function () {
      env.classList.remove("open");
      env.classList.add("stamped", "thump");
    }, 1500);
    window.setTimeout(function () { env.classList.remove("signing", "sealed", "stamped", "thump"); }, 2600);
  }

  function boot() { [].forEach.call(document.querySelectorAll(".nd-debt"), init); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
  document.addEventListener("htmx:afterSwap", boot);
  document.addEventListener("htmx:load", boot);
  document.addEventListener("htmx:historyRestore", boot);
})();
