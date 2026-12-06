// New design: other. Does nothing unless a .nd-other element is on the page.
// These pages (sign-in, error, key rack, owner's area, setup, back office) are drawn and animated in
// CSS alone, so sign-in stays fast and works without scripts.
//
// One behaviour: a refused form keeps what was typed. Most forms of the area answer a refusal with a
// redirect back to the page and an error message, so the page comes back with empty fields. Before a
// form of the area is sent, its fields are kept in sessionStorage (this tab only); when the next page
// shows an error and holds the same form, the fields are filled again and the form is opened and
// focused. The copy is removed by the next page that loads, whichever page it is (also one outside
// this area, and also when the tab is hidden for good). Hidden fields (the CSRF token), files and
// passwords are never kept. The sign-in page does not load this file, so a phone number or a
// one-time code typed there is never kept.
(function () {
  "use strict";
  var KEY = "nd-other-typed", MAX_AGE = 120000;

  function kept(el) {
    return el.name && el.name !== "confirm" && !el.disabled && ["hidden", "file", "password", "submit", "button", "reset", "image"].indexOf(el.type) < 0;
  }
  function areaForm(form) {
    return form && form.closest && form.closest(".nd-other") && (form.getAttribute("method") || "").toLowerCase() === "post";
  }

  function remember(e) {
    var form = e.target, values = [];
    if (!areaForm(form)) return;
    for (var i = 0; i < form.elements.length; i++) {
      var el = form.elements[i];
      if (!kept(el)) continue;
      if (el.type === "checkbox" || el.type === "radio") values.push([el.name, el.value, el.checked]);
      else values.push([el.name, el.value]);
    }
    try { window.sessionStorage.setItem(KEY, JSON.stringify({ action: form.getAttribute("action"), at: Date.now(), values: values })); } catch (err) { /* no storage: nothing is kept */ }
  }

  // The copy lives for one page only: whatever page comes next (of this area or not, an error or
  // not) takes it out of the storage before anything else happens.
  function take() {
    var typed = null;
    try { typed = JSON.parse(window.sessionStorage.getItem(KEY) || "null"); window.sessionStorage.removeItem(KEY); } catch (err) { return null; }
    return typed;
  }

  function restore(typed) {
    if (!typed || !typed.values || Date.now() - typed.at > MAX_AGE || !document.querySelector(".nd-other")) return;
    // only when the page says the action was refused
    if (!document.querySelector(".nd-notes .notice.bad, .nd-other .notice.bad[role=alert]")) return;
    var forms = document.querySelectorAll(".nd-other form"), form = null;
    for (var i = 0; i < forms.length; i++) if (areaForm(forms[i]) && forms[i].getAttribute("action") === typed.action) { form = forms[i]; break; }
    if (!form) return;
    var used = [], first = null;
    typed.values.forEach(function (v) {
      for (var j = 0; j < form.elements.length; j++) {
        var el = form.elements[j];
        if (used.indexOf(el) >= 0 || !kept(el) || el.name !== v[0]) continue;
        if (el.type === "checkbox" || el.type === "radio") { if (el.value !== v[1]) continue; el.checked = !!v[2]; }
        else el.value = v[1];
        used.push(el); first = first || el;
        return;
      }
    });
    for (var d = form.parentElement; d; d = d.parentElement) if (d.tagName === "DETAILS") d.open = true;
    form.setAttribute("data-o-restored", "");
    if (first && first.focus) { try { first.focus({ preventScroll: true }); } catch (err) { first.focus(); } }
    if (form.scrollIntoView) form.scrollIntoView({ block: "center" });
  }

  function init() {
    var typed = take();
    var roots = document.querySelectorAll(".nd-other:not([data-nd-other-ready])");
    if (!roots.length) return;
    for (var i = 0; i < roots.length; i++) roots[i].setAttribute("data-nd-other-ready", "");
    restore(typed);
  }
  document.addEventListener("submit", remember, true);
  // a page restored from the back/forward cache runs no script again: clear there as well
  window.addEventListener("pageshow", function (e) { if (e.persisted) take(); });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
