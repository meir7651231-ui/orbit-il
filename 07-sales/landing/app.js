// The marketing site's script: restrained motion, the savings calculator and the lead form.
// No external requests; the only request is the form itself.
// The two prices mirror the price rule of app/dashboard/routes_leads.py (tests/sales checks they match).
(function () {
  "use strict";
  var FEE_PER_UNIT = 39;      // NIS per apartment per month, including VAT
  var MIN_FEE = 590;          // NIS per building per month, including VAT
  var MIN_UNITS = 2, MAX_UNITS = 500;

  function byId(id) { return document.getElementById(id); }
  function all(selector) { return Array.prototype.slice.call(document.querySelectorAll(selector)); }
  function money(n) { return Math.round(n).toLocaleString("en-US"); }
  function monthlyFee(units) { return Math.max(units * FEE_PER_UNIT, MIN_FEE); }

  // ---- motion ----
  // The page is complete and readable without any of this: the hidden starting states exist in the
  // stylesheet only under the classes this block adds, and only when motion was not turned down.
  var calmMotion = !window.matchMedia || window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function countUp(node) {
    var target = parseInt(node.textContent, 10);
    if (!(target > 0) || !window.requestAnimationFrame) { return; }
    var started = null;
    function frame(now) {
      if (started === null) { started = now; }
      var t = Math.min((now - started) / 600, 1);
      node.textContent = String(Math.round(target * (1 - Math.pow(1 - t, 3))));
      if (t < 1) { window.requestAnimationFrame(frame); }
    }
    node.textContent = "0";
    window.requestAnimationFrame(frame);
  }

  function playStage(stage) {
    // the hero's story, once: report, ticket, tradesman, check with the resident, update to the committee
    var steps = {};
    all("#mk-stage .mk-seq").forEach(function (node) {
      var n = node.getAttribute("data-seq");
      (steps[n] = steps[n] || []).push(node);
    });
    stage.classList.add("mk-play");
    var order = Object.keys(steps).sort(), at = 500;
    order.forEach(function (n) {
      window.setTimeout(function () {
        steps[n].forEach(function (node) { node.classList.add("mk-on"); });
        if (n === "1") { stage.classList.add("mk-live"); }
        if (n === "3") { stage.classList.add("mk-van-in"); }
        if (n === order[order.length - 1]) { stage.classList.remove("mk-live"); }
      }, at);
      at += 1300;
    });
  }

  if (!calmMotion && "IntersectionObserver" in window) {
    try {
      var root = document.documentElement;
      var seen = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) { return; }
          entry.target.classList.add("mk-in");
          all(".mk-num").forEach(function (num) {
            if (entry.target.contains(num) && !num.hasAttribute("data-counted")) { num.setAttribute("data-counted", ""); countUp(num); }
          });
          seen.unobserve(entry.target);
        });
      }, { rootMargin: "0px 0px -8% 0px", threshold: 0.12 });
      root.classList.add("mk-js");
      all(".mk-rise").forEach(function (node) { seen.observe(node); });
      var stage = byId("mk-stage");
      if (stage) { playStage(stage); }
    } catch (error) {
      document.documentElement.classList.remove("mk-js");     // never leave anything hidden
    }
  }

  var bar = document.querySelector(".top");
  if (bar) {
    var onScroll = function () { bar.classList.toggle("mk-scrolled", window.scrollY > 8); };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
  }

  // ---- calculator ----
  var unitsInput = byId("calc-units"), feeInput = byId("calc-fee");

  function setBars(ours, now) {
    var top = Math.max(ours, now, 1), barOurs = byId("calc-bar-ours"), barNow = byId("calc-bar-now");
    if (barOurs) { barOurs.style.setProperty("--mk-w", (ours / top * 100).toFixed(1) + "%"); }
    if (barNow) { barNow.style.setProperty("--mk-w", (now / top * 100).toFixed(1) + "%"); }
  }

  function recalc() {
    var units = parseInt(unitsInput.value, 10);
    var fee = parseFloat(feeInput.value);
    var saving = byId("calc-saving");
    if (!(units >= MIN_UNITS && units <= MAX_UNITS)) {
      byId("calc-ours").textContent = "—";
      byId("calc-now").textContent = "—";
      saving.className = "saving more";
      saving.textContent = "כתבו מספר דירות בין " + MIN_UNITS + " ל-" + MAX_UNITS + ".";
      setBars(0, 0);
      return;
    }
    if (!(fee >= 0)) { fee = 0; }
    var ours = monthlyFee(units), now = units * fee, diff = now - ours;
    byId("calc-ours").textContent = money(ours);
    byId("calc-now").textContent = money(now);
    setBars(ours, now);
    if (diff > 0) {
      saving.className = "saving";
      saving.textContent = "חיסכון של " + money(diff) + " ₪ לחודש, " + money(diff * 12) + " ₪ בשנה.";
    } else if (now === 0) {
      saving.className = "saving more";
      saving.textContent = "היום אתם לא משלמים על ניהול, אז אין כאן חיסכון בכסף. תמורת " + money(ours) +
        " ₪ לחודש העבודה השוטפת יורדת מחברי הוועד.";
    } else if (diff === 0) {
      saving.className = "saving more";
      saving.textContent = "המחיר זהה למה שאתם משלמים היום. כדאי להשוות מה כלול.";
    } else {
      saving.className = "saving more";
      saving.textContent = "במקרה שלכם המחיר שלנו גבוה ב-" + money(-diff) + " ₪ לחודש ממה שאתם משלמים היום.";
    }
    byId("calc-note").textContent = (units * FEE_PER_UNIT < MIN_FEE
      ? "בבניין קטן חל המינימום: " + MIN_FEE + " ₪ לחודש לבניין, כולל מע\"מ. "
      : FEE_PER_UNIT + " ₪ לדירה לחודש כולל מע\"מ, ולא פחות מ-" + MIN_FEE + " ₪ לבניין. ") +
      "החודש הראשון חינם, והוא לא נכלל בחישוב.";
  }

  if (unitsInput && feeInput) {
    unitsInput.addEventListener("input", recalc);
    feeInput.addEventListener("input", recalc);
    byId("calc-form").addEventListener("submit", function (event) { event.preventDefault(); });
    byId("calc-to-lead").addEventListener("click", function () {   // carry the numbers over to the form
      var units = parseInt(unitsInput.value, 10);
      if (units >= MIN_UNITS && units <= MAX_UNITS && !byId("lead-units").value) { byId("lead-units").value = units; }
      if (feeInput.value !== "" && !byId("lead-fee").value) { byId("lead-fee").value = feeInput.value; }
    });
    recalc();
  }

  // ---- lead form ----
  var form = byId("lead-form");
  if (!form) { return; }
  var FIELDS = { contact_name: "lead-name", phone: "lead-phone", address: "lead-address", units_count: "lead-units",
                 current_manager: "lead-manager", current_fee: "lead-fee", consent: "lead-consent" };

  function showError(name, text) {
    var box = byId("err-" + name), input = byId(FIELDS[name] || "");
    if (box) { box.textContent = text || ""; box.hidden = !text; }
    if (input) {
      if (text) { input.setAttribute("aria-invalid", "true"); input.setAttribute("aria-describedby", "err-" + name); }
      else { input.removeAttribute("aria-invalid"); }
    }
  }
  function clearErrors() {
    Object.keys(FIELDS).forEach(function (name) { showError(name, ""); });
    showError("form", "");
  }
  function showErrors(errors) {
    var first = null;
    Object.keys(errors).forEach(function (name) {
      showError(byId("err-" + name) ? name : "form", errors[name]);
      if (!first && FIELDS[name]) { first = byId(FIELDS[name]); }
    });
    if (first) { first.focus(); }
  }
  function checkLocally(data) {
    var errors = {};
    if (data.contact_name.trim().length < 2) { errors.contact_name = "נא לכתוב שם."; }
    if (data.phone.replace(/\D/g, "").length < 9) { errors.phone = "מספר הטלפון אינו תקין. דוגמה: ⁦050‑1234567⁩."; }
    if (data.address.trim().length < 3) { errors.address = "נא לכתוב את כתובת הבניין."; }
    var units = parseInt(data.units_count, 10);
    if (!(units >= MIN_UNITS && units <= MAX_UNITS)) {
      errors.units_count = "מספר הדירות צריך להיות בין " + MIN_UNITS + " ל-" + MAX_UNITS + ".";
    }
    if (!data.consent) { errors.consent = "כדי שנוכל לחזור אליכם צריך לסמן את האישור."; }
    return errors;
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    clearErrors();
    var data = {};
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name) { return; }
      data[el.name] = el.type === "checkbox" ? el.checked : el.value;
    });
    var errors = checkLocally(data);
    if (Object.keys(errors).length) { showErrors(errors); return; }
    if (window.location.protocol === "file:") {
      showError("form", "הדף נפתח כקובץ מהמחשב, ולכן אי אפשר לשלוח את הטופס. הטופס פעיל כשהדף מוגש מהשרת.");
      return;
    }
    var button = byId("lead-submit");
    button.disabled = true;
    fetch(form.getAttribute("action"), {
      method: "POST", headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(data)
    }).then(function (response) {
      return response.json().then(function (body) { return { status: response.status, body: body }; });
    }).then(function (result) {
      button.disabled = false;
      if (result.body && result.body.ok) {
        if (result.body.quote_url) {
          byId("done-units").textContent = result.body.units;
          byId("done-fee").textContent = result.body.monthly_fee_text;
          byId("done-quote").setAttribute("href", result.body.quote_url);
        }
        form.hidden = true;
        var done = byId("lead-done");
        done.hidden = false;
        done.focus();
      } else {
        showErrors((result.body && result.body.errors) || { form: "לא הצלחנו לקבל את הפנייה. נסו שוב בעוד רגע." });
      }
    }).catch(function () {
      button.disabled = false;
      showError("form", "לא הצלחנו לשלוח את הטופס. בדקו את החיבור לאינטרנט ונסו שוב.");
    });
  });
})();
