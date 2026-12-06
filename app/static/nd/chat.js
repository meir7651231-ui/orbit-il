// New design: chat. Does nothing unless a .nd-chat element is on the page.
// The page is printed by the server from the database. This script only adds the mechanics: it
// re-reads the same page every POLL ms and types on the tape what is new since the page was loaded.
(function () {
  "use strict";
  var POLL = 20000, KEEP = 60;
  var RM = window.matchMedia("(prefers-reduced-motion:reduce)").matches;

  /* quiet key ticks and the hand-off chime; browsers allow them only after the user touched the page */
  var ac = null;
  function tone(f, d, v, type) {
    try {
      if (!ac || ac.state !== "running") return;
      var o = ac.createOscillator(), g = ac.createGain();
      o.type = type || "square"; o.frequency.value = f; g.gain.value = v || 0.02;
      g.gain.exponentialRampToValueAtTime(0.0001, ac.currentTime + d);
      o.connect(g).connect(ac.destination); o.start(); o.stop(ac.currentTime + d);
    } catch (e) { /* no sound */ }
  }
  document.addEventListener("pointerdown", function () {
    if (!document.querySelector(".nd-chat")) return;
    try { ac = ac || new (window.AudioContext || window.webkitAudioContext)(); ac.resume(); } catch (e) { /* no sound */ }
  });

  function setup(root) {
    function q(sel, from) { return (from || root).querySelector(sel); }
    function all(sel, from) { return Array.prototype.slice.call((from || root).querySelectorAll(sel)); }
    var roll = q(".roll"), sheet = q(".sheet"), carr = q(".carr"), bay = q(".bay"), cnt = q(".cnt");
    if (!roll || !sheet || !carr || !bay) return;
    var mode = root.getAttribute("data-nd-chat");

    /* ---- mechanical counter: one strip of digits per drum ---- */
    var drums = [];
    function counter(n) {
      if (!cnt) return;
      n = Math.max(0, Math.min(9999, parseInt(n, 10) || 0));
      if (!drums.length) {
        cnt.textContent = "";
        for (var i = 0; i < 4; i++) {
          var d = document.createElement("i"), b = document.createElement("b");
          for (var j = 0; j < 10; j++) { b.appendChild(document.createTextNode(String(j))); b.appendChild(document.createElement("br")); }
          d.appendChild(b); cnt.appendChild(d); drums.push(b);
        }
      }
      var s = ("0000" + n).slice(-4);
      for (var k = 0; k < 4; k++) drums[k].style.transform = "translateY(-" + (s.charAt(k) * 10) + "%)";
      cnt.setAttribute("data-count", n); cnt.setAttribute("aria-label", "הודעות היום: " + n);
    }
    counter(cnt && cnt.getAttribute("data-count"));

    /* ---- the tape ---- */
    var feedOff = 0, knob = 0;
    function rowH() { return parseFloat(getComputedStyle(roll).lineHeight) || 28; }
    function feed(n, anim) {
      var R = rowH(), P = R * 6, a = -feedOff, b = a - R * n; feedOff = (feedOff + R * n) % P;
      if (anim && !RM && sheet.animate) sheet.animate([{ transform: "translateY(" + a + "px)" }, { transform: "translateY(" + b + "px)" }], { duration: 220, easing: "cubic-bezier(.3,.6,.4,1)" });
      sheet.style.transform = "translateY(" + (-feedOff) + "px)"; knob -= n * 11;
      all(".knob").forEach(function (k) { k.style.setProperty("--kn", knob + "px"); });
    }
    function headTo(clientX, ret) {
      var b = bay.getBoundingClientRect(), x = Math.max(14, Math.min(b.width - 70, clientX - b.left - 28));
      carr.classList.toggle("ret", !!ret); carr.style.setProperty("--hx", x + "px");
    }
    function park() { headTo(roll.getBoundingClientRect().right + 2, true); }
    function trim() {
      var top = roll.parentNode.getBoundingClientRect().top;
      while (roll.children.length > 3 && (roll.children.length > KEEP || roll.firstElementChild.getBoundingClientRect().bottom < top - 200)) roll.removeChild(roll.firstElementChild);
    }
    function mid(el) { return parseInt(el.getAttribute("data-mid"), 10) || 0; }
    var lastLine = 0;
    all(".ln[data-mid]", roll).forEach(function (l) {
      lastLine = Math.max(lastLine, mid(l)); l.style.opacity = (0.86 + Math.random() * 0.14).toFixed(2);
    });

    /* type one new line, character by character, with the carriage following the ink */
    function typeLine(src) {
      var placeholder = q(".ln.sys", roll); if (placeholder) roll.removeChild(placeholder);
      var l = document.importNode(src, true), need = l.classList.contains("need");
      l.classList.remove("need"); l.style.opacity = (0.86 + Math.random() * 0.14).toFixed(2);
      var segs = [".t", ".w", ".x"].map(function (sel) {
        var s = q(sel, l), text = s ? s.textContent : "";
        var on = document.createElement("span"), off = document.createElement("span");
        on.className = "on"; off.className = "off"; off.textContent = text;
        if (s) { s.textContent = ""; s.appendChild(on); s.appendChild(off); }
        return { on: on, off: off, text: text };
      }).filter(function (s) { return s.text.length; });
      function done() {
        segs.forEach(function (s) { if (s.on.parentNode) s.on.parentNode.textContent = s.text; });
      }
      roll.appendChild(l); trim();
      var total = 0; segs.forEach(function (s) { total += s.text.length; });
      if (RM || !total || document.hidden) {
        done(); if (need) l.classList.add("need");
        feed(Math.max(1, Math.round(l.offsetHeight / rowH())), false); park(); return Promise.resolve();
      }
      var R = rowH(), rows = 1, rng = document.createRange();
      l.style.height = R + "px"; l.classList.add("feed"); feed(1, true); roll.setAttribute("aria-busy", "true");
      return new Promise(function (res) {
        var i = 0;
        (function step() {
          if (!root.isConnected) { res(); return; }
          i++; var k = i, s, j;
          for (j = 0; j < segs.length; j++) { s = segs[j]; if (k <= s.text.length) break; k -= s.text.length; }
          s.on.textContent = s.text.slice(0, k); s.off.textContent = s.text.slice(k);
          var tn = s.on.firstChild;
          if (tn) {
            rng.setStart(tn, k - 1); rng.setEnd(tn, k);
            var rs = rng.getClientRects(), rc = rs[rs.length - 1];
            if (rc) {
              var row = Math.round((rc.top - l.getBoundingClientRect().top) / R) + 1;
              if (row > rows) { rows = row; l.classList.add("grow"); l.style.height = rows * R + "px"; feed(1, true); headTo(rc.left, true); }
              else headTo(rc.left - 4, false);
            }
          }
          if (s.text.charAt(k - 1) !== " ") { carr.classList.remove("hit"); if (i % 2 === 0) { void carr.offsetWidth; carr.classList.add("hit"); } }
          if (i % 3 === 0) tone(900 + Math.random() * 300, 0.02, 0.012);
          if (i < total) setTimeout(step, j < 2 ? 14 : (s.text.charAt(k - 1) === " " ? 34 : 20));
          else {
            roll.removeAttribute("aria-busy"); done();
            if (need) l.classList.add("need", "swipe");
            setTimeout(function () { l.style.height = ""; l.classList.remove("feed", "grow"); if (root.isConnected) park(); }, 240);
            res();
          }
        })();
      });
    }

    /* ---- the phone ---- */
    var pw = q(".pw");
    function buzz() {
      tone(1320, 0.5, 0.05, "sine"); setTimeout(function () { tone(1760, 0.6, 0.05, "sine"); }, 180);
      if (!pw || RM) return;
      pw.classList.remove("buzz"); void pw.offsetWidth; pw.classList.add("buzz");
      setTimeout(function () { pw.classList.remove("buzz"); }, 700);
    }
    function adopt(target, source) {      /* replace the children of target with a copy of source's */
      var kids = Array.prototype.map.call(source.childNodes, function (n) { return document.importNode(n, true); });
      while (target.firstChild) target.removeChild(target.firstChild);
      kids.forEach(function (n) { target.appendChild(n); });
    }
    function mirror(sel, fresh) {         /* keep a server-printed block identical to the fresh copy */
      var a = q(sel), b = fresh.querySelector(sel);
      if (!a || !b || a.innerHTML === b.innerHTML) return false;
      var top = a.scrollTop, focus = document.activeElement, href = focus && a.contains(focus) && focus.getAttribute("href");
      adopt(a, b); a.scrollTop = top;
      if (href) { var again = all("a", a).filter(function (x) { return x.getAttribute("href") === href; })[0]; if (again) again.focus(); }
      return true;
    }
    var body = q("[data-body]"), lastBubble = 0;
    if (body) {
      all(".bb[data-mid]", body).forEach(function (b) { lastBubble = Math.max(lastBubble, mid(b)); });
      body.scrollTop = body.scrollHeight;
    }
    var area = q(".cmp textarea");
    function grow() { if (!area) return; area.style.height = "auto"; area.style.height = Math.min(112, area.scrollHeight) + "px"; }
    root.addEventListener("input", function (e) { if (e.target && e.target.id === "reply") { area = e.target; grow(); } });

    function syncChat(fresh) {
      var fb = fresh.querySelector("[data-body]"); if (!body || !fb) return;
      var near = body.scrollHeight - body.scrollTop - body.clientHeight < 60, flag = q("[data-flag]", body), added = false;
      Array.prototype.forEach.call(fb.querySelectorAll(".bb[data-mid]"), function (b) {
        if (mid(b) <= lastBubble) return;
        lastBubble = mid(b); var n = document.importNode(b, true); n.classList.add("new");
        var empty = q(".empty", body); if (empty) body.removeChild(empty);
        body.insertBefore(n, flag); added = true;
      });
      var ff = fb.querySelector("[data-flag]");
      if (flag && !ff) body.removeChild(flag);
      else if (!flag && ff) body.appendChild(document.importNode(ff, true));
      else if (flag && ff && flag.textContent !== ff.textContent) flag.textContent = ff.textContent;
      var facts = q(".facts", body), ffacts = fb.querySelector(".facts");
      if (facts && !ffacts) body.removeChild(facts);
      else if (!facts && ffacts) body.insertBefore(document.importNode(ffacts, true), body.firstChild);
      else if (facts && ffacts && facts.innerHTML !== ffacts.innerHTML) adopt(facts, ffacts);
      if (added && near) body.scrollTop = body.scrollHeight;
      mirror(".top", fresh);
      /* the reply area changes only when the state of the conversation changed; what was typed is kept */
      var cmp = q("[data-cmp]"), fc = fresh.querySelector("[data-cmp]");
      if (cmp && fc && cmp.getAttribute("data-state") !== fc.getAttribute("data-state")) {
        var text = q("#reply", cmp), note = q("#note", cmp), det = q("details", cmp), active = document.activeElement;
        var keep = { text: text && text.value, note: note && note.value, open: det && det.open, focus: active && cmp.contains(active) && active.id };
        adopt(cmp, fc); cmp.setAttribute("data-state", fc.getAttribute("data-state"));
        text = q("#reply", cmp); note = q("#note", cmp); det = q("details", cmp);
        if (text && keep.text) text.value = keep.text;
        if (note && keep.note) note.value = keep.note;
        if (det && keep.open) det.open = true;
        if (keep.focus && q("#" + keep.focus, cmp)) q("#" + keep.focus, cmp).focus();
        area = text; grow();
      }
    }

    /* ---- bring the desk up to date with a fresh copy of the same page ---- */
    var chain = Promise.resolve();
    function sync(fresh) {
      all("[data-stat]").forEach(function (el) {
        var f = fresh.querySelector('[data-stat="' + el.getAttribute("data-stat") + '"]');
        if (f) { el.textContent = f.textContent; el.parentNode.className = f.parentNode.className; }
      });
      var lamp = q(".lamp"), flamp = fresh.querySelector(".lamp"), wasRed = lamp && lamp.classList.contains("red");
      if (lamp && flamp) { lamp.className = flamp.className; lamp.lastElementChild.textContent = flamp.lastElementChild.textContent; }
      var fcnt = fresh.querySelector(".cnt"); if (fcnt) counter(fcnt.getAttribute("data-count"));
      var well = q(".well"), fwell = fresh.querySelector(".well");
      if (well && fwell) {
        var act = function (w) { var f = w.querySelector("form"); return (f ? f.getAttribute("action") : "") + "|" + w.textContent.trim(); };
        if (act(well) !== act(fwell)) { var had = well.contains(document.activeElement); adopt(well, fwell); well.className = fwell.className; if (had && q("button", well)) q("button", well).focus(); }
      }
      var clk = q(".clk"), fclk = fresh.querySelector(".clk"); if (clk && fclk) clk.textContent = fclk.textContent;
      /* marks on lines already printed, then the new lines */
      var marks = {}, incoming = [];
      Array.prototype.forEach.call(fresh.querySelectorAll(".roll .ln[data-mid]"), function (l) {
        marks[mid(l)] = l.classList.contains("need"); if (mid(l) > lastLine) incoming.push(l);
      });
      all(".ln[data-mid]", roll).forEach(function (l) {
        var m = marks[mid(l)]; if (m === undefined || m === l.classList.contains("need")) return;
        l.classList.toggle("need", m); l.classList.toggle("swipe", m);
      });
      incoming.forEach(function (l) { lastLine = Math.max(lastLine, mid(l)); chain = chain.then(function () { return root.isConnected ? typeLine(l) : null; }); });
      if (mode === "list") { mirror(".top", fresh); mirror("[data-rows]", fresh); } else syncChat(fresh);
      if (!wasRed && flamp && flamp.classList.contains("red")) chain.then(buzz);
    }
    /* One timer and one request at a time. A failed request backs off (up to 5 minutes); a 401/403 (signed
       out, role removed) or a different page under the same address stops the refresh for good. */
    var timer = null, busy = false, stopped = false, wait = POLL, lastOk = Date.now();
    function later(ms) { clearTimeout(timer); if (!stopped && root.isConnected) timer = setTimeout(poll, ms); }
    function failed() { wait = Math.min(wait * 2, 300000); later(wait); }
    function poll() {
      if (stopped || busy || !root.isConnected) return;
      if (document.hidden) { later(POLL); return; }
      busy = true;
      fetch(window.location.href, { credentials: "same-origin", headers: { "Accept": "text/html" } })
        .then(function (r) {
          if (r.status === 401 || r.status === 403) { stopped = true; return null; }
          return r.ok ? r.text() : null;
        })
        .then(function (html) {
          busy = false;
          if (stopped || !root.isConnected) return;
          if (!html) { failed(); return; }
          var fresh = new DOMParser().parseFromString(html, "text/html").querySelector(".nd-chat");
          if (!fresh || fresh.getAttribute("data-nd-chat") !== mode) { stopped = true; return; }   /* signed out or moved */
          wait = POLL; lastOk = Date.now(); sync(fresh); later(POLL);
        })
        .catch(function () { busy = false; failed(); });
    }
    later(POLL);
    park();
    function onResize() { if (!root.isConnected) { off(); return; } if (!roll.hasAttribute("aria-busy")) park(); }
    /* back on a tab that was hidden: do not leave the operator in front of an old queue for another 20 seconds */
    function onShow() { if (!root.isConnected) { off(); return; } if (!document.hidden && Date.now() - lastOk >= POLL && wait === POLL) later(0); }
    function off() { clearTimeout(timer); window.removeEventListener("resize", onResize); document.removeEventListener("visibilitychange", onShow); }
    window.addEventListener("resize", onResize);
    document.addEventListener("visibilitychange", onShow);
  }

  function init() {
    var root = document.querySelector(".nd-chat");
    if (!root || root.ndChatReady) return;
    root.ndChatReady = true;
    setup(root);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
})();
