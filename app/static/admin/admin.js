// Small enhancements of the owner, unit-owner and entry screens. Every screen works without this
// file; nothing here is needed to read or to submit. Starts itself on load and after an htmx swap.
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // The login code: digits only, and the form sends itself when the sixth digit arrives.
  function codeField(form) {
    var input = form.querySelector('input[name="code"]');
    if (!input || input.dataset.adReady) return;
    input.dataset.adReady = "1";
    var sent = false;
    input.addEventListener("input", function () {
      var digits = input.value.replace(/\D/g, "").slice(0, 6);
      if (digits !== input.value) input.value = digits;
      if (digits.length === 6 && !sent) {
        sent = true;
        if (form.requestSubmit) form.requestSubmit(); else form.submit();
      }
    });
  }

  // A figure counts up once, from zero to the number already on the page.
  function countUp(el) {
    if (el.dataset.adReady) return;
    el.dataset.adReady = "1";
    var node = el.firstChild;
    if (reduce || !node || node.nodeType !== 3) return;
    var text = node.nodeValue;
    var match = /^(\s*)([\d,]+)(\.\d+)?(\s*)$/.exec(text);
    if (!match) return;
    var target = parseFloat(match[2].replace(/,/g, "") + (match[3] || ""));
    var decimals = match[3] ? match[3].length - 1 : 0;
    if (!isFinite(target) || target === 0) return;
    var start = null;
    function frame(now) {
      if (start === null) start = now;
      var t = Math.min(1, (now - start) / 600);
      var eased = 1 - Math.pow(1 - t, 3);
      node.nodeValue = t < 1
        ? match[1] + (target * eased).toLocaleString("en-US", { minimumFractionDigits: decimals, maximumFractionDigits: decimals }) + match[4]
        : text;
      if (t < 1) window.requestAnimationFrame(frame);
    }
    window.requestAnimationFrame(frame);
  }

  // The reply box grows with the text, up to its CSS max-height.
  function grow(area) {
    if (area.dataset.adReady) return;
    area.dataset.adReady = "1";
    function fit() {
      area.style.setProperty("height", "auto");
      area.style.setProperty("height", Math.max(48, area.scrollHeight + 2) + "px");
    }
    area.addEventListener("input", fit);
  }

  function start() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-ad-code-form]"), codeField);
    Array.prototype.forEach.call(document.querySelectorAll("[data-ad-count]"), countUp);
    Array.prototype.forEach.call(document.querySelectorAll("[data-ad-grow]"), grow);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  document.addEventListener("htmx:afterSettle", start);
})();
