// New design: bank. Does nothing unless a .nd-bank element is on the page.
// Everything it draws is read from the page the server rendered: the rows of the list carry the
// date, the sum and the balance of every movement, and the chart, the filter and the ring are
// built from them. Without this file the page still shows and does everything.
(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";
  var MONTHS = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"];
  var KINDS = ["all", "in", "out"];
  var POS = ["translateY(0px) scale(1)", "translateY(-44px) scale(.94)", "translateY(-84px) scale(.88)"];
  var PAGE = 30;               // rows shown before "more"
  var live = null;             // the page that is on screen now
  var bound = false;

  function reduced() { return matchMedia("(prefers-reduced-motion: reduce)").matches; }
  function ils(a) { return (a / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function dayNo(s) { var p = s.split("-"); return Date.UTC(+p[0], +p[1] - 1, +p[2]) / 864e5; }
  function S(n, a, p, t) { var e = document.createElementNS(NS, n); for (var k in a) e.setAttribute(k, a[k]); if (t !== undefined) e.textContent = t; if (p) p.appendChild(e); return e; }
  function H(n, c, p, t) { var e = document.createElement(n); if (c) e.className = c; if (t !== undefined) e.textContent = t; if (p) p.appendChild(e); return e; }
  // a sum set as a figure: the shekels carry the weight, the agorot step back
  function money(el, sign, a) { var s = ils(Math.abs(a)), k = s.length - 3; el.textContent = sign + s.slice(0, k); H("span", "bk-ag", el, s.slice(k)); return el; }
  function all(root, sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); }

  function setup(root) {
    var $ = function (s) { return root.querySelector(s); }, $$ = function (s) { return all(root, s); };
    var RM = reduced(), mode = "all", query = "", limit = PAGE, timers = [];
    function later(fn, ms) { timers.push(setTimeout(fn, ms)); }

    // newest first, as the list shows them
    var TX = $$(".bk-row").map(function (el) {
      var amt = +el.dataset.amt;
      return { el: el, date: el.dataset.date, day: el.dataset.day, desc: el.dataset.desc, amt: amt, bal: +el.dataset.bal, k: el.dataset.k,
        hay: (el.textContent + " " + (Math.abs(amt) / 100).toFixed(2) + " " + el.dataset.date).replace(/\s+/g, " ").toLowerCase() };
    });

    // ---- the meters and the ring fill once the page is up
    later(function () {
      $$(".bk-meter i").forEach(function (i) { i.style.width = Math.max(0, Math.min(100, +i.dataset.w || 0)) + "%"; });
      var ring = $(".bk-ring .fg"); if (ring) ring.style.strokeDasharray = ((+ring.dataset.part || 0) * 2 * Math.PI * 27).toFixed(1) + " 200";
    }, 200);

    // ---- the balance counts up
    (function () {
      var box = $("[data-bk-balance]"); if (!box || RM) return;
      var bi = box.querySelector(".bk-bi"), bf = box.querySelector(".bk-bf"), target = Math.abs(+box.dataset.bkBalance) / 100;
      if (!bi || !bf || !target) return;
      var endI = bi.textContent, endF = bf.textContent, t0 = performance.now();
      (function tick(now) {
        if (!root.isConnected) return;
        var u = Math.min(1, (now - t0) / 1600), e = 1 - Math.pow(1 - u, 4);
        if (u >= 1) { bi.textContent = endI; bf.textContent = endF; return; }
        var s = (target * e).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }), k = s.length - 3;
        bi.textContent = s.slice(0, k); bf.textContent = s.slice(k); requestAnimationFrame(tick);
      })(t0);
    })();

    // ---- the cards: the one you press comes to the top
    var cards = $$(".bk-card"), seg = $(".bk-seg"), fig = $("[data-bk-chart]");
    function rest(c) { c.classList.remove("tilt"); ["--bk-gx", "--bk-gy", "--bk-ha", "--bk-rx", "--bk-ry"].forEach(function (p) { c.style.removeProperty(p); }); }
    function thumb() {
      if (!seg) return; var b = seg.querySelector('button[aria-pressed="true"]'), i = seg.querySelector("i");
      if (b && i) { i.style.left = b.offsetLeft + "px"; i.style.width = b.offsetWidth + "px"; }
    }
    function setMode(k) {
      var changed = k !== mode; mode = k;
      var prev = cards.slice().sort(function (a, b) { return a.dataset.pos - b.dataset.pos; }).map(function (c) { return c.dataset.k; });
      var order = changed ? [k].concat(prev.slice(1).filter(function (x) { return x !== k; }), [prev[0]]) : prev;   // the card that was on top goes to the back
      cards.forEach(function (c) {
        var was = +c.dataset.pos, now = order.indexOf(c.dataset.k); c.dataset.pos = now; c.setAttribute("aria-pressed", now === 0 ? "true" : "false");
        if (changed) rest(c); if (!changed || RM || was === now || !c.animate) return;
        var E = "cubic-bezier(.2,1.2,.3,1)";
        if (was === 0) // the card on top is pulled up and out, turns, and is tucked in behind
          c.animate([{ transform: POS[0], zIndex: 5, offset: 0 }, { transform: "translateY(-250px) rotate(-7deg) scale(.97)", zIndex: 5, offset: .42 }, { transform: "translateY(-250px) rotate(-7deg) scale(.92)", zIndex: 0, offset: .5 }, { transform: POS[now], zIndex: 0, offset: 1 }], { duration: 900, easing: "cubic-bezier(.4,0,.2,1)" });
        else if (now === 0) { // the chosen card drops forward, dips a little, and settles; the light runs across it once as it lands
          c.animate([{ transform: POS[was], offset: 0 }, { transform: "translateY(22px) scale(1.035)", offset: .62 }, { transform: POS[0], offset: 1 }], { duration: 820, delay: 140, easing: E, fill: "backwards" });
          c.animate([{ "--bk-gx": "-30%", "--bk-ha": "0deg" }, { "--bk-gx": "130%", "--bk-ha": "300deg" }], { duration: 1100, delay: 420, easing: "cubic-bezier(.3,0,.2,1)" });
        } else c.animate([{ transform: POS[was] }, { transform: POS[now] }], { duration: 700, delay: 200, easing: E, fill: "backwards" });
      });
      if (seg) all(seg, "button").forEach(function (b) { b.setAttribute("aria-pressed", b.dataset.k === k ? "true" : "false"); });
      thumb();
      if (fig) { fig.classList.toggle("only-in", k === "in"); fig.classList.toggle("only-out", k === "out"); }
      if (changed) limit = PAGE;
      list(changed);
    }
    cards.forEach(function (c) {
      c.addEventListener("click", function () { setMode(c.dataset.pos === "0" ? KINDS[(KINDS.indexOf(c.dataset.k) + 1) % 3] : c.dataset.k); });
      // the light sits where the pointer is; the top card leans towards it a few degrees
      c.addEventListener("pointermove", function (e) {
        var r = c.getBoundingClientRect(), u = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), v = Math.min(1, Math.max(0, (e.clientY - r.top) / r.height));
        c.style.setProperty("--bk-gx", (u * 100).toFixed(1) + "%"); c.style.setProperty("--bk-gy", (v * 100).toFixed(1) + "%"); c.style.setProperty("--bk-ha", (40 + u * 220 + v * 80).toFixed(0) + "deg");
        if (!RM && e.pointerType === "mouse" && c.dataset.pos === "0") { c.classList.add("tilt"); c.style.setProperty("--bk-ry", ((u - .5) * 9).toFixed(2) + "deg"); c.style.setProperty("--bk-rx", ((.5 - v) * 7).toFixed(2) + "deg"); }
      });
      c.addEventListener("pointerleave", function () { rest(c); }); c.addEventListener("pointercancel", function () { rest(c); });
    });
    if (seg) { seg.hidden = false; seg.addEventListener("click", function (e) { var b = e.target.closest("button"); if (b) setMode(b.dataset.k); }); }
    var sbox = $(".bk-sbox"), q = $(".bk-search");
    if (sbox && q) { sbox.hidden = false; q.addEventListener("input", function () { query = q.value.trim().toLowerCase(); limit = PAGE; list(true); }); }

    // ---- the list: the rows are already on the page; the filter only decides which of them show
    var ul = $(".bk-list"), none = $("[data-bk-none]"), more = $("[data-bk-more]");
    function list(replay) {
      if (!ul) return;
      var shown = 0, found = 0, seen = {};
      TX.forEach(function (t) {
        var ok = !(mode === "in" && t.k !== "in" || mode === "out" && t.k !== "out") && !(query && t.hay.indexOf(query) < 0);
        if (ok) found++;
        var on = ok && shown < limit, m = t.el.dataset.month;
        t.el.hidden = !on; t.el.classList.toggle("first", on && !seen[m]);
        if (on) { seen[m] = 1; t.el.style.animationDelay = Math.min(shown, 14) * .035 + "s"; shown++; }
      });
      all(ul, ".bk-mh").forEach(function (h) { h.hidden = !seen[h.dataset.month]; });
      if (none) none.hidden = found > 0;
      if (more) { more.hidden = found <= shown; more.textContent = "עוד תנועות (" + (found - shown) + ")"; }
      if (replay && !RM) { ul.classList.remove("live"); void ul.offsetWidth; ul.classList.add("live"); }
    }
    if (more) more.addEventListener("click", function () { limit += PAGE * 2; list(false); });
    TX.forEach(function (t, i) {
      t.el.addEventListener("pointerenter", function (e) { if (e.pointerType === "mouse") show(TX.length - 1 - i); });
      t.el.addEventListener("pointerleave", function (e) { if (e.pointerType === "mouse") show(-1); });
    });

    // ---- the chart: the balance after every movement, and every movement as a bar on its own floor
    var data = TX.slice().reverse(), tip = null, pts = [], bars = [], hot = -1, svg = null, cur, dot, dot2, W = 0;
    if (fig) { tip = H("div", "bk-tip", fig); tip.hidden = true; }
    function drawChart() {
      if (!fig || data.length < 2) return;
      if (svg) svg.remove(); W = fig.clientWidth; if (!W) return;
      var small = W < 620, Hh = small ? 290 : 360, m = { t: 36, b: small ? 84 : 96, s: small ? 26 : 30 }, mr = m.s + (small ? 34 : 52);
      svg = S("svg", { viewBox: "0 0 " + W + " " + Hh, tabindex: "0", role: "img", "aria-label": "יתרת החשבון על ציר הזמן. חצים עוברים בין התנועות." }); fig.insertBefore(svg, tip);
      svg.style.height = Hh + "px";
      var lo = Math.min.apply(null, data.map(function (d) { return d.bal; })), hi = Math.max.apply(null, data.map(function (d) { return d.bal; }));
      var pad = (hi - lo) * .2 || Math.max(Math.abs(hi) * .1, 10000); lo -= pad; hi += pad;
      var d0 = dayNo(data[0].date), d1 = dayNo(data[data.length - 1].date), sp = d1 - d0 || 1, per = {}, seen = {}; data.forEach(function (d) { per[d.date] = (per[d.date] || 0) + 1; });
      var X = function (t) { return W - mr - ((t - d0) / sp) * (W - m.s - mr); }, Y = function (v) { return m.t + (1 - (v - lo) / (hi - lo)) * (Hh - m.t - m.b); };
      pts = data.map(function (d) { var k = seen[d.date] = (seen[d.date] || 0) + 1; return [X(dayNo(d.date) + (k - 1) / per[d.date] * .7), Y(d.bal)]; });
      var defs = S("defs", {}, svg), uid = "bk" + Math.random().toString(36).slice(2, 8);
      var gr = S("linearGradient", { id: uid + "f", x1: 0, y1: 0, x2: 0, y2: 1 }, defs);
      S("stop", { offset: "0", class: "fa" }, gr); S("stop", { offset: ".7", class: "fb" }, gr); S("stop", { offset: "1", class: "fc" }, gr);
      var lg = S("linearGradient", { id: uid + "s", gradientUnits: "userSpaceOnUse", x1: m.s, y1: 0, x2: W - mr, y2: 0 }, defs);
      S("stop", { offset: "0", class: "la" }, lg); S("stop", { offset: "1", class: "lb" }, lg);
      [["i", "u"], ["o", "d"]].forEach(function (b) { var g = S("linearGradient", { id: uid + b[0], x1: 0, y1: 0, x2: 0, y2: 1 }, defs); S("stop", { offset: "0", class: b[1] + "a" }, g); S("stop", { offset: "1", class: b[1] + "b" }, g); });
      // the money scale: a dotted hair at round sums, about four of them
      var step = 100, steps = [1, 2.5, 5]; (function () { var want = (hi - lo) / 4, e = 100; for (;;) { for (var i = 0; i < 3; i++) { if (steps[i] * e >= want) { step = steps[i] * e; return; } } e *= 10; } })();
      for (var v = Math.ceil(lo / step) * step; v < hi; v += step) { var y = Math.round(Y(v)) + .5; S("line", { x1: m.s, x2: W - mr + 10, y1: y, y2: y, class: "grid" }, svg); S("text", { x: W - m.s, y: y, class: "yv" }, svg, (v / 100).toLocaleString("en-US")); }
      // months
      var f = new Date(d0 * 864e5), mc = new Date(Date.UTC(f.getUTCFullYear(), f.getUTCMonth(), 1));
      for (var g = 0; g < 60; g++) {
        var t = mc.getTime() / 864e5, nx = new Date(Date.UTC(mc.getUTCFullYear(), mc.getUTCMonth() + 1, 1)); if (t > d1) break;
        var xa = Math.min(W - mr, X(Math.max(t, d0))), xb = Math.max(m.s, X(Math.min(nx.getTime() / 864e5, d1))); if (t > d0) S("line", { x1: X(t), x2: X(t), y1: m.t - 12, y2: Hh - 22, class: "rule" }, svg);
        if (xa - xb > 70) S("text", { x: (xa + xb) / 2, y: 16, class: "m" }, svg, MONTHS[mc.getUTCMonth()]); mc = nx;
      }
      // a smooth line that still passes through every balance
      var d = "M" + pts[0][0].toFixed(1) + " " + pts[0][1].toFixed(1);
      for (var i = 1; i < pts.length; i++) { var a = pts[i - 1], b = pts[i], mx = (a[0] + b[0]) / 2; d += " C" + mx.toFixed(1) + " " + a[1].toFixed(1) + "," + mx.toFixed(1) + " " + b[1].toFixed(1) + "," + b[0].toFixed(1) + " " + b[1].toFixed(1); }
      var n = pts.length - 1, floor = Hh - m.b + 10; S("path", { d: d + " L" + pts[n][0].toFixed(1) + " " + floor + " L" + pts[0][0].toFixed(1) + " " + floor + " Z", fill: "url(#" + uid + "f)", class: "area" }, svg);
      S("path", { d: d, class: "halo" }, svg); S("path", { d: d, class: "line", stroke: "url(#" + uid + "s)", pathLength: 1 }, svg);
      // height by the square root of the sum, so small ones stay visible
      var base = Hh - 22, big = Math.max.apply(null, data.map(function (x) { return Math.abs(x.amt); })) || 1, bw = Math.max(3, Math.min(11, (W - m.s - mr) / data.length * .42)), room = m.b - 46;
      S("line", { x1: m.s, x2: W - m.s, y1: base + .5, y2: base + .5, class: "rule" }, svg);
      bars = data.map(function (x, i) { var h = Math.max(bw, Math.sqrt(Math.abs(x.amt) / big) * room); var r = S("rect", { x: pts[i][0] - bw / 2, y: base - h - 2, width: bw, height: h, rx: bw / 2, fill: "url(#" + uid + (x.amt > 0 ? "i" : "o") + ")", class: "tb " + (x.amt > 0 ? "in" : "out") }, svg); r.style.animationDelay = Math.min(1.6, .3 + i * .035) + "s"; return r; });
      cur = S("line", { y1: m.t - 8, y2: base, class: "cur" }, svg); dot2 = S("circle", { r: 15, class: "dot2" }, svg); dot = S("circle", { r: 6.5, class: "dot" }, svg);
      S("circle", { cx: pts[n][0], cy: pts[n][1], r: 5, class: "ping" }, svg); S("circle", { cx: pts[n][0], cy: pts[n][1], r: 5.5, class: "now" }, svg);
      svg.addEventListener("pointermove", function (e) { var r = svg.getBoundingClientRect(), px = (e.clientX - r.left) * (W / r.width), bi = 0, bd = 1e9; pts.forEach(function (p, i) { var qd = Math.abs(p[0] - px); if (qd < bd) { bd = qd; bi = i; } }); if (bi !== hot) show(bi); });
      svg.addEventListener("pointerleave", function () { show(-1); }); svg.addEventListener("blur", function () { show(-1); });
      svg.addEventListener("keydown", function (e) { if (e.key === "ArrowLeft") { show(Math.min(n, hot + 1)); e.preventDefault(); } else if (e.key === "ArrowRight") { show(Math.max(0, hot < 0 ? n : hot - 1)); e.preventDefault(); } else if (e.key === "Escape") show(-1); });
      hot = -1; fig.classList.remove("read"); tip.hidden = true;
    }
    function show(i) {
      if (!svg) return;
      TX.forEach(function (t) { t.el.classList.remove("hot"); }); bars.forEach(function (b) { b.classList.remove("hot"); }); hot = i; var on = i >= 0; fig.classList.toggle("read", on); tip.hidden = !on; if (!on) return;
      var d = data[i], p = pts[i]; cur.setAttribute("x1", p[0]); cur.setAttribute("x2", p[0]); [dot, dot2].forEach(function (c) { c.setAttribute("cx", p[0]); c.setAttribute("cy", p[1]); }); bars[i].classList.add("hot");
      tip.textContent = ""; H("small", "", tip, d.day); H("strong", "", tip, d.desc); var b = money(H("b", "num " + (d.amt > 0 ? "up" : "down"), tip), d.amt > 0 ? "+" : "−", d.amt); b.appendChild(document.createTextNode(" ₪"));
      var l2 = H("div", "tb2", tip); H("span", "", l2, "יתרה אחרי"); H("span", "num", l2, ils(d.bal) + " ₪");
      var l = Math.min(Math.max(p[0] - tip.offsetWidth / 2, 8), W - tip.offsetWidth - 8), t = p[1] - tip.offsetHeight - 24; if (t < 0) t = p[1] + 26; tip.style.left = l + "px"; tip.style.top = t + "px";
      d.el.classList.add("hot");
    }

    // ---- where the money went
    (function () {
      var svgD = $("[data-bk-donut]"), mid = $("[data-bk-dmid]"), sub = $("[data-bk-dsub]"), keys = $$(".bk-key li"); if (!svgD || !mid || !keys.length) return;
      var total = +mid.dataset.total || 1, subText = sub ? sub.textContent : "", R = 46, C = 2 * Math.PI * R, off = 0, segs = [];
      S("circle", { cx: 60, cy: 60, r: R, class: "trk" }, svgD);
      keys.forEach(function (li, i) {
        var amount = +li.dataset.agorot, len = amount / total * C, c = S("circle", { cx: 60, cy: 60, r: R, class: "seg c" + i, "stroke-dasharray": "0 " + C, "stroke-dashoffset": -off }, svgD); segs.push([c, len]); off += len;
        var label = li.querySelector(".bk-kl").textContent;
        function on() { segs.forEach(function (s) { s[0].classList.toggle("dim", s[0] !== c); }); c.classList.add("big"); money(mid, "", amount); if (sub) sub.textContent = label; }
        function offFn() { segs.forEach(function (s) { s[0].classList.remove("dim"); }); c.classList.remove("big"); money(mid, "", total); if (sub) sub.textContent = subText; }
        li.addEventListener("pointerenter", on); li.addEventListener("pointerleave", offFn); li.addEventListener("focus", on); li.addEventListener("blur", offFn);
      });
      S("circle", { cx: 60, cy: 60, r: R + 6.2, class: "gl" }, svgD); // the lit upper edge of the ring
      later(function () { segs.forEach(function (s) { s[0].style.strokeDasharray = Math.max(0, s[1] - (segs.length > 1 ? 1.6 : 0)).toFixed(2) + " " + C; }); }, 300);
    })();

    // ---- the statement file: it can be dropped on the tray, and the button says when it is on its way
    (function () {
      var tray = $("[data-bk-drop]"); if (!tray) return; var form = tray.querySelector("form"), input = tray.querySelector('input[type="file"]'), go = tray.querySelector(".bk-go"), depth = 0;
      function has(e) { return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") >= 0; }
      tray.addEventListener("dragenter", function (e) { if (!has(e)) return; e.preventDefault(); depth++; tray.classList.add("over"); });
      tray.addEventListener("dragover", function (e) { if (has(e)) e.preventDefault(); });
      tray.addEventListener("dragleave", function () { depth = Math.max(0, depth - 1); if (!depth) tray.classList.remove("over"); });
      tray.addEventListener("drop", function (e) {
        if (!has(e)) return; e.preventDefault(); depth = 0; tray.classList.remove("over");
        if (e.dataTransfer.files.length) { try { input.files = e.dataTransfer.files; input.dispatchEvent(new Event("change", { bubbles: true })); } catch (err) { /* the browser keeps its own picker */ } }
      });
      if (form && go) form.addEventListener("submit", function () { go.setAttribute("aria-busy", "true"); go.dataset.label = go.textContent; go.textContent = "מעלה את הקובץ…"; });
    })();

    // ---- a movement that waits: its row in the list leads to its form
    function openWaiting() {
      var id = location.hash.slice(1); if (id.indexOf("bk-q-") !== 0) return; var li = document.getElementById(id); if (!li || !root.contains(li)) return;
      var det = li.querySelector("details"); if (det) { det.open = true; var s = det.querySelector("select,input[type=text]"); if (s) s.focus({ preventScroll: true }); }
    }

    drawChart(); list(false); thumb();
    if (ul && !RM) ul.classList.add("live");
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (root.isConnected) thumb(); });
    openWaiting();

    var glass = $$(".bk-g"), lastW = fig ? fig.clientWidth : 0, rt;
    return {
      root: root,
      light: function (ev) { glass.forEach(function (g) { var r = g.getBoundingClientRect(); g.style.setProperty("--bk-mx", (ev.clientX - r.left) + "px"); g.style.setProperty("--bk-my", (ev.clientY - r.top) + "px"); }); },
      resize: function () { clearTimeout(rt); rt = setTimeout(function () { if (!root.isConnected) return; thumb(); if (fig && fig.clientWidth !== lastW) { lastW = fig.clientWidth; drawChart(); } }, 150); },
      hash: openWaiting,
      back: function () { var go = $(".bk-go"); if (go && go.dataset.label) { go.textContent = go.dataset.label; go.removeAttribute("aria-busy"); } },
      stop: function () { timers.forEach(clearTimeout); clearTimeout(rt); }
    };
  }

  function current() { if (live && !live.root.isConnected) { live.stop(); live = null; } return live; }
  function bindOnce() {
    if (bound) return; bound = true; var pending = null;
    // light follows the pointer across the glass
    document.addEventListener("pointermove", function (e) {
      if (e.pointerType !== "mouse" || !current()) return; var first = !pending; pending = e; if (!first) return;
      requestAnimationFrame(function () { var ev = pending; pending = null; if (current()) live.light(ev); });
    });
    addEventListener("resize", function () { if (current()) live.resize(); });
    addEventListener("hashchange", function () { if (current()) live.hash(); });
    addEventListener("pageshow", function (e) { if (e.persisted && current()) live.back(); });
  }
  function init() {
    current();
    var root = document.querySelector(".nd-bank"); if (!root || root.dataset.bkReady) return;
    root.dataset.bkReady = "1"; if (live) live.stop(); live = setup(root); bindOnce();
  }
  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
  if (document.readyState !== "loading") init();
})();
