// New design: home. Does nothing unless a .nd-home element is on the page.
//
// The server renders every board row and every key as plain links and text. This script turns
// the row texts into split-flap cells, cuts a key for every tag, lets a key be taken off its
// hook (its card slides out under the cabinet), and re-reads the board once a minute (a light
// address that answers "nothing changed" most of the time): whatever really changed in the
// building flips on the board and swings on its hook. No time and no event is simulated here,
// and nothing makes a sound.
(function () {
  "use strict";

  var REFRESH_MS = 60000;
  var REFRESH_MAX_MS = 15 * 60000;   // after repeated failures the page is re-read at most this rarely
  var CLOCK_MS = 5000;
  var NARROW = 760;
  var reduced = window.matchMedia ? window.matchMedia("(prefers-reduced-motion:reduce)") : { matches: false };
  var S = null; // the live screen: { root, keys, out, timers... }

  function el(tag, cls, parent, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    if (parent) parent.appendChild(node);
    return node;
  }

  // ---------------------------------------------------------------- flaps
  // Every cell is a drum of characters that only turns forward, like the real thing.
  var DRUM = " אבגדהוזחטיכךלמםנןסעפףצץקרשת0123456789:.,₪־/%×";
  var MAX_STEPS = 9;
  var CELL = '<i class="h u"><b> </b></i><i class="h l"><b> </b></i><i class="fp"><i class="h u ff"><b> </b></i><i class="h l fb"><b> </b></i></i>';

  function cells(group, count) {
    group.textContent = "";
    for (var i = 0; i < count; i++) {
      var c = el("i", "c", group);
      c.setAttribute("aria-hidden", "true");
      c.innerHTML = CELL;
      var b = c.getElementsByTagName("b");
      c._u = b[0]; c._l = b[1]; c._ff = b[2]; c._fb = b[3];
      c._cur = " ";
      c._want = " ";
      c.style.setProperty("--v", (0.93 + Math.random() * 0.12).toFixed(3));
    }
  }

  function step(c) {
    if (!c.isConnected) { c._busy = false; return; }
    var want = c._want;
    if (c._cur === want) {
      c._l.textContent = want;
      c.classList.remove("fa", "fb", "fz");
      c._busy = false;
      return;
    }
    var a = DRUM.indexOf(c._cur), b = DRUM.indexOf(want), next;
    if (a < 0 || b < 0) next = want;
    else {
      var d = (b - a + DRUM.length) % DRUM.length;
      next = d > MAX_STEPS ? DRUM[(b - MAX_STEPS + DRUM.length) % DRUM.length] : DRUM[(a + 1) % DRUM.length];
    }
    var last = next === want;
    c._l.textContent = c._cur; c._ff.textContent = c._cur;
    c._u.textContent = next; c._fb.textContent = next;
    c._cur = next;
    c._t = !c._t;
    c.classList.toggle("fa", c._t); c.classList.toggle("fb", !c._t); c.classList.toggle("fz", last);
    setTimeout(function () { step(c); }, last ? 180 : 68);
  }

  function setCell(c, ch, delay) {
    if (c._want === ch) return;
    c._want = ch;
    if (reduced.matches) { c._cur = ch; c._u.textContent = ch; c._l.textContent = ch; return; }
    if (c._busy) return;
    c._busy = true;
    setTimeout(function () { step(c); }, delay);
  }

  // The text groups are laid out right to left, so a run of digits is stored reversed to read left to right.
  function setGroup(group, text, ltr) {
    text = text || "";
    if (!ltr) text = text.replace(/[\d:.,\/%]+/g, function (m) { return m.split("").reverse().join(""); });
    var cs = group.children;
    for (var i = 0; i < cs.length; i++) setCell(cs[i], text[i] || " ", i * 24);
  }

  // ---------------------------------------------------------------- keys
  // Each key is cut differently: head shape, bitting, metal, optional plastic cap.
  var HEADS = [
    ['<circle cx="17" cy="14.5" r="13.5"/>', '<circle cx="17" cy="9" r="3.5"/>'],
    ['<path d="M6 2.5h22a3.5 3.5 0 0 1 3.5 3.5v10L25 28H9L2.5 16V6A3.5 3.5 0 0 1 6 2.5z"/>', '<rect x="12" y="6.6" width="10" height="4.8" rx="2.4"/>'],
    ['<circle cx="17" cy="9.5" r="9"/><circle cx="8.6" cy="18.5" r="8.2"/><circle cx="25.4" cy="18.5" r="8.2"/><rect x="10" y="12" width="14" height="15"/>', '<circle cx="17" cy="8.6" r="3.3"/>'],
    ['<ellipse cx="17" cy="14" rx="16" ry="12.5"/>', '<circle cx="17" cy="8.8" r="3.4"/>'],
    ['<rect x="3" y="1.5" width="28" height="26" rx="6.5"/>', '<rect x="11.5" y="6.4" width="11" height="5" rx="2.5"/>'],
    ['<path d="M17 1 30 8v13.5L17 28.5 4 21.5V8z" stroke-linejoin="round"/>', '<circle cx="17" cy="9" r="3.4"/>']
  ];
  var LOOK = {
    units: [1, "B"], billing: [0, "B"], debt: [4, "B"], calls: [2, "B"], expenses: [3, "B"], batches: [5, "N"],
    bank: [0, "N"], vendors: [5, "B"], documents: [1, "B", "#23408f"], reports: [4, "N"], "export": [3, "B", "#2f7a43"],
    setup: [2, "B", "#1d1e22"]
  };

  function keySVG(n, id) {
    var look = LOOK[id] || [n % HEADS.length, "B"], head = HEADS[look[0]], metal = "url(#ndh-g" + look[1] + ")", seed = n * 7919 + 31;
    function rnd() { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }
    var d = "M21.5 24V30L24 31.2V36L21.5 37.6V87L17.6 96.5 14.6 92 12.5 89.5", y, depth;
    for (y = 84; y >= 44; y -= 5.7) {
      depth = (0.4 + rnd() * 4.1).toFixed(1);
      d += "L" + (12.5 + +depth).toFixed(1) + " " + (y + 1.6).toFixed(1) + "V" + (y - 1).toFixed(1);
    }
    d += "L12.5 40V37.6L10 36V31.2L12.5 30V24Z";
    var cap = look[2], num = (n < 10 ? "0" : "") + n;
    return '<svg class="key" viewBox="0 0 34 100" aria-hidden="true" focusable="false"><mask id="ndh-km' + n + '"><rect x="-4" y="-4" width="42" height="108" fill="#fff"/><g fill="#000">' + head[1] + "</g></mask>" +
      '<g filter="url(#ndh-bev)"><g mask="url(#ndh-km' + n + ')"><path d="' + d + '" fill="' + metal + '"/><g fill="' + (cap || metal) + '" stroke="' + (cap || metal) + '" stroke-width="' + (cap ? 1.6 : 0) + '">' + head[0] + "</g></g></g>" +
      '<path d="M17.2 31V90" stroke="rgba(60,40,0,.45)" stroke-width="1.1" fill="none"/><path d="M18.4 31V90" stroke="rgba(255,255,255,.5)" stroke-width=".6" fill="none"/>' +
      (cap ? '<rect x="9" y="17.5" width="16" height="6.5" rx="1" fill="rgba(255,255,255,.16)"/>' : "") +
      '<text x="17" y="23.4" text-anchor="middle" font-family="Cousine,monospace" font-weight="700" font-size="6.4" fill="' + (cap ? "rgba(255,255,255,.85)" : "rgba(50,34,0,.62)") + '">' + num + "</text></svg>";
  }

  function ring(d) {
    return '<g fill="none" stroke-linecap="round"><path d="' + d + '" stroke="#3d4147" stroke-width="4.3"/><path d="' + d + '" stroke="url(#ndh-gR)" stroke-width="3.3"/><path d="' + d + '" stroke="rgba(40,44,50,.55)" stroke-width=".55"/><path d="' + d + '" stroke="rgba(255,255,255,.75)" stroke-width=".8" transform="translate(-.8,-.8)"/></g>';
  }
  var RING_BACK = '<svg class="rg" viewBox="0 0 132 60" aria-hidden="true" focusable="false">' + ring("M62 4a15 15 0 1 0 .01 0z") + '<path d="M70.5 6.2l2.2 3.4" stroke="#2c2f34" stroke-width="1"/></svg>';
  var RING_FRONT = '<svg class="rg" viewBox="0 0 132 60" aria-hidden="true" focusable="false">' + ring("M49.7 27.6A15 15 0 0 0 74.3 27.6") + "</svg>";
  var SHADOW_REST = "drop-shadow(5px 10px 5px rgba(0,0,0,.42))", SHADOW_AIR = "drop-shadow(16px 30px 14px rgba(0,0,0,.34))";

  function paintKey(k) {
    var out = S && S.out === k;
    k.el.className = "bunch" + (k.level ? " " + k.level : "") + (k.level === "alert" && !out ? " jig" : "") + (out ? " out" : "");
    k.el.setAttribute("aria-expanded", out ? "true" : "false");
  }

  function scale() { return parseFloat(getComputedStyle(S.hooks).getPropertyValue("--ks")) || 1; }

  // where the key has to fly so that it lands on the dashed outline of its card
  function place(k) {
    var dock = k.card.querySelector(".dock");
    if (!dock || !dock.offsetWidth) return [0, 0];
    var a = dock.getBoundingClientRect(), s = k.slot.getBoundingClientRect(), z = scale();
    var dx = a.left + a.width / 2 - (s.left + s.width / 2 + 4 * z), dy = a.top + a.height / 2 - (s.top + 54 + 94 * z);
    k.el.style.setProperty("--dx", dx + "px");
    k.el.style.setProperty("--dy", dy + "px");
    return [dx, dy];
  }

  function fly(k, p, back) {
    if (reduced.matches || !k.el.animate) return;
    var z = scale();
    function T(x, y, r, s) { return "translate(" + x + "px," + y + "px) rotate(" + r + "deg) scale(" + (z * s) + ")"; }
    var frames = back ? [
      { transform: T(p[0], p[1], 4, 1), filter: SHADOW_REST, offset: 0 },
      { transform: T(p[0] * 0.96, p[1] - 18, 9, 1.16), filter: SHADOW_AIR, offset: 0.16, easing: "cubic-bezier(.5,0,.3,1)" },
      { transform: T(0, -17, -6, 1.05), filter: SHADOW_REST, offset: 0.84, easing: "ease-in" },
      { transform: T(0, 0, 0, 1), filter: SHADOW_REST, offset: 1 }
    ] : [
      { transform: T(0, 0, 0, 1), filter: SHADOW_REST, offset: 0 },
      { transform: T(0, -17, -7, 1.05), filter: SHADOW_REST, offset: 0.2, easing: "cubic-bezier(.5,0,.3,1)" },
      { transform: T(p[0] * 0.96, p[1] - 16, 11, 1.16), filter: SHADOW_AIR, offset: 0.8, easing: "ease-in" },
      { transform: T(p[0], p[1] + 3, 2, 0.98), filter: SHADOW_REST, offset: 0.92 },
      { transform: T(p[0], p[1], 4, 1), filter: SHADOW_REST, offset: 1 }
    ];
    var dist = Math.sqrt(p[0] * p[0] + p[1] * p[1]);
    k.slot.style.zIndex = 7;
    var screen = S;
    k.el.animate(frames, { duration: Math.min(1100, 520 + dist * 0.7) }).onfinish = function () {
      k.slot.style.zIndex = "";
      if (back && screen === S && S.out !== k) swing(k);
    };
  }

  function swing(k) {
    if (!S || S.out === k || reduced.matches) return;
    k.el.classList.remove("jig", "hit");
    void k.el.offsetWidth;
    k.el.classList.add("hit");
    clearTimeout(k.timer);
    var screen = S;
    k.timer = setTimeout(function () { if (screen === S && S.out !== k) paintKey(k); }, 1550);
  }

  // take a key off its hook (or hang it back); `from` is the board row that asked for it
  function grab(k, from, keepFocus) {
    var prev = S.out, back = prev === k && !from;
    var prevAt = prev ? [parseFloat(prev.el.style.getPropertyValue("--dx")) || 0, parseFloat(prev.el.style.getPropertyValue("--dy")) || 0] : null;
    if (prev === k && from) { note(k, from); reveal(k); return; }
    S.out = back ? null : k;
    if (prev) {
      prev.slot.classList.remove("gone");
      prev.card.classList.remove("on");
      note(prev, null);
      paintKey(prev);
      fly(prev, prevAt, true);
    }
    S.hand.classList.remove("in");
    S.hand.classList.toggle("on", !!S.out);
    if (S.out) {
      k.card.classList.add("on");
      note(k, from);
      k.slot.classList.add("gone");
      paintKey(k);
      var p = place(k);
      void S.hand.offsetWidth;
      S.hand.classList.add("in");
      fly(k, p, false);
      reveal(k);
    } else if (!keepFocus) {
      k.el.focus({ preventScroll: true });
    }
  }

  function reveal(k) {
    var go = k.card.querySelector(".from a") || k.card.querySelector(".go");
    if (go) go.focus({ preventScroll: true });
    var narrow = isNarrow(), box = k.card.getBoundingClientRect();
    if (narrow || box.bottom > window.innerHeight || box.top < 0) {
      k.card.scrollIntoView({ behavior: reduced.matches ? "auto" : "smooth", block: narrow ? "center" : "nearest" });
    }
  }

  // the board row that brought the key: its full sentence and its own link, on top of the card
  function note(k, row) {
    var old = k.card.querySelector(".from");
    if (old) old.remove();
    if (!row) return;
    var body = k.card.querySelector("[data-body]");
    var p = el("p", "from");
    el("strong", "", p, "מהלוח: ");
    p.appendChild(document.createTextNode((row.dataset.label || "") + " "));
    var a = el("a", "act", p, "לפתיחה");
    a.href = row.getAttribute("href");
    body.insertBefore(p, body.firstChild);
  }

  // ---------------------------------------------------------------- rows
  function widths(row) {
    return [[row.querySelector(".g.t"), 5, true, "t"], [row.querySelector(".g.x"), 17, false, "x"], [row.querySelector(".g.s"), 8, false, "s"]];
  }
  function buildRow(row) { widths(row).forEach(function (w) { if (w[0]) cells(w[0], w[1]); }); }
  // the column of the scene, not the window, decides what is narrow (the frame takes its share)
  function isNarrow() { return !!S && (S.col || S.root).clientWidth <= NARROW; }
  // a phone shows fewer cells, so it gets the text and the status word that were cut for it
  function rowText(row, name) {
    if (isNarrow()) {
      if (name === "x" && row.dataset.xs != null) return row.dataset.xs;
      if (name === "s" && row.dataset.ss != null) return row.dataset.ss;
    }
    return row.dataset[name] || "";
  }
  function showRow(row) { widths(row).forEach(function (w) { if (w[0]) setGroup(w[0], rowText(row, w[3]), w[2]); }); }

  var CLOCK_LABEL = "השעה עכשיו";
  // the clock is one image with one name, not five cells that are read digit by digit
  function showClock(clock, tz) {
    var text = clockText(tz);
    setGroup(clock, text, true);
    clock.setAttribute("role", "img");
    clock.setAttribute("aria-label", CLOCK_LABEL + " " + text);
  }

  function clockText(tz) {
    var now = new Date();
    try {
      var parts = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: tz || undefined }).formatToParts(now);
      var h = "", m = "";
      parts.forEach(function (part) { if (part.type === "hour") h = part.value; if (part.type === "minute") m = part.value; });
      if (h === "24") h = "00";
      if (h && m) return h + ":" + m;
    } catch (e) { /* an unknown zone name: fall back to the device's time */ }
    return ("0" + now.getHours()).slice(-2) + ":" + ("0" + now.getMinutes()).slice(-2);
  }

  // ---------------------------------------------------------------- real changes
  // The server's own markup is the data source: read the board again (data-board: this screen
  // without the frame, kept by the server for a short while) and move only what is different.
  // The answer carries an ETag; when the board is the one already shown the server answers 304
  // with no body and nothing is parsed. One request at a time, none while the tab is hidden. A
  // redirect (the sign-in page) or a refusal ends the re-reading; any other failure doubles the
  // wait, up to REFRESH_MAX_MS.
  function refresh(force) {
    var screen = S;
    if (!screen || screen.loading || screen.stopped || document.visibilityState === "hidden") return;
    if (!force && Date.now() < (screen.notBefore || 0)) return;
    screen.loading = true;
    var headers = { Accept: "text/html", "X-ND-Refresh": "1" }, same = false, tag = null;
    if (screen.etag) headers["If-None-Match"] = screen.etag;
    fetch(screen.root.dataset.board || screen.root.dataset.self, { credentials: "same-origin", cache: "no-store", headers: headers })
      .then(function (res) {
        if (res.redirected || res.status === 401 || res.status === 403) { screen.stopped = true; return null; }
        if (res.status === 304) { same = true; return null; }
        if (!res.ok) throw new Error("status " + res.status);
        tag = res.headers.get("ETag");
        return res.text();
      })
      .then(function (html) {
        screen.loading = false;
        if (screen !== S) return;
        var fresh = !same && html && new DOMParser().parseFromString(html, "text/html").querySelector(".nd-home[data-nd-home]");
        if (!same && !fresh) { if (!screen.stopped) failed(screen); else stale(screen); return; }
        screen.fails = 0;
        screen.notBefore = 0;
        screen.last = Date.now();
        screen.lastText = clockText(screen.root.dataset.tz);
        if (fresh) { apply(fresh); screen.etag = tag; }
      })
      .catch(function () { screen.loading = false; if (screen === S) failed(screen); });
  }

  function failed(screen) {
    screen.fails = (screen.fails || 0) + 1;
    screen.notBefore = Date.now() + Math.min(REFRESH_MAX_MS, REFRESH_MS * Math.pow(2, screen.fails)) - 1000;
    if (screen.fails >= 2) stale(screen);
  }

  // the board must not look live when it is not: say since when it shows what it shows
  function stale(screen) {
    var more = screen.root.querySelector("[data-more]");
    if (more) more.textContent = "הלוח לא התעדכן מאז " + screen.lastText + ". כדי לראות את המצב עכשיו יש לרענן את הדף.";
  }

  // replace the inside of a block without losing the place of the keyboard
  function swapInside(mine, html) {
    var active = document.activeElement, held = active && active !== mine && mine.contains(active) ? active : null, href, nth = 0;
    if (held && held.getAttribute("href")) {
      href = held.getAttribute("href");
      var before = mine.querySelectorAll("a[href]");
      for (var i = 0; i < before.length && before[i] !== held; i++) if (before[i].getAttribute("href") === href) nth++;
    }
    mine.innerHTML = html;
    if (!held) return;
    var same = [], after = mine.querySelectorAll("a[href]");
    for (var j = 0; j < after.length; j++) if (after[j].getAttribute("href") === href) same.push(after[j]);
    var target = same[nth] || same[0] || (mine.closest(".crd") || mine).querySelector("a.go, a[href]");
    if (target) target.focus({ preventScroll: true });
  }

  function rowLabels(root) {
    var out = [];
    root.querySelectorAll("[data-rows] a.rw").forEach(function (row) { out.push((row.dataset.label || "") + ". " + (row.dataset.s || "")); });
    return out;
  }

  function copyAttrs(from, to, names) {
    names.forEach(function (name) {
      var value = from.getAttribute(name);
      if (value == null) to.removeAttribute(name); else if (to.getAttribute(name) !== value) to.setAttribute(name, value);
    });
  }

  function apply(fresh) {
    var root = S.root, saidBefore = rowLabels(root);
    // rows: the same place on the board shows the new text, so its flaps turn
    var list = root.querySelector("[data-rows]"), want = fresh.querySelectorAll("[data-rows] > li"), have = list.children, i;
    for (i = 0; i < want.length; i++) {
      var next = want[i].querySelector(".rw"), li = have[i], row = li && li.querySelector(".rw");
      if (!row || row.tagName !== next.tagName) {
        var made = document.importNode(want[i], true), madeRow = made.querySelector(".rw");
        buildRow(madeRow);
        if (row) { carry(row, madeRow); list.replaceChild(made, li); } else list.appendChild(made);
        showRow(madeRow);
        continue;
      }
      copyAttrs(next, row, ["href", "class", "data-key", "data-t", "data-x", "data-xs", "data-s", "data-ss", "data-n", "data-label"]);
      copyAttrs(want[i], li, ["aria-hidden"]);
      var say = row.querySelector(".sr-only"), sayNext = next.querySelector(".sr-only");
      if (say && sayNext && say.innerHTML !== sayNext.innerHTML) say.innerHTML = sayNext.innerHTML;
      showRow(row);
    }
    while (have.length > want.length) list.removeChild(have[have.length - 1]);
    // a screen reader hears only what is new on the board, once, and nothing when nothing changed
    var added = rowLabels(root).filter(function (label) { return saidBefore.indexOf(label) < 0; });
    if (S.say && added.length) {
      S.say.textContent = "חדש על הלוח: " + added.slice(0, 2).join(" ") + (added.length > 2 ? " ועוד " + (added.length - 2) + " שורות." : "");
    }

    // keys: a tag whose status changed swings on its hook
    fresh.querySelectorAll(".bunch[data-key]").forEach(function (b) {
      var k = S.keys[b.dataset.key];
      if (!k) return;
      var state = b.querySelector("[data-state]").textContent, level = b.dataset.level || "";
      var changed = k.stateEl.textContent !== state || k.level !== level;
      k.stateEl.textContent = state;
      k.level = level;
      k.el.dataset.level = level;
      if (k.el.getAttribute("href") !== b.getAttribute("href")) k.el.setAttribute("href", b.getAttribute("href"));
      paintKey(k);
      if (changed) swing(k);
      var body = k.card.querySelector("[data-body]"), bodyNext = fresh.querySelector('[data-card="' + k.id + '"] [data-body]');
      if (body && bodyNext) {
        var from = body.querySelector(".from");
        if (from) from.remove();
        if (body.innerHTML !== bodyNext.innerHTML) swapInside(body, bodyNext.innerHTML);
        if (from) body.insertBefore(from, body.firstChild);
      }
    });

    // the figures in the head, the notices and the line under the board
    fresh.querySelectorAll("[data-stat]").forEach(function (n) {
      var mine = root.querySelector('[data-stat="' + n.dataset.stat + '"]');
      if (mine && mine.textContent !== n.textContent) mine.textContent = n.textContent;
    });
    fresh.querySelectorAll("[data-stat-box]").forEach(function (n) {
      var mine = root.querySelector('[data-stat-box="' + n.dataset.statBox + '"]');
      if (mine) mine.className = n.className;
    });
    ["[data-live]", "[data-more]"].forEach(function (sel) {
      var mine = root.querySelector(sel), theirs = fresh.querySelector(sel);
      if (mine && theirs && mine.innerHTML !== theirs.innerHTML) swapInside(mine, theirs.innerHTML);
    });
  }

  // a row element that is replaced keeps the characters it was showing, so only real changes flip
  function carry(from, to) {
    var a = widths(from), b = widths(to);
    for (var g = 0; g < a.length; g++) {
      if (!a[g][0] || !b[g][0]) continue;
      for (var i = 0; i < b[g][0].children.length; i++) {
        var old = a[g][0].children[i], c = b[g][0].children[i], ch = old && old._cur ? old._cur : " ";
        c._cur = c._want = ch; c._u.textContent = ch; c._l.textContent = ch;
      }
    }
  }

  // ---------------------------------------------------------------- start and stop
  function stop() {
    if (!S) return;
    clearInterval(S.clockTimer);
    clearInterval(S.refreshTimer);
    S = null;
  }

  // Back to the markup the server sent: no cells, no cut keys, and none of the style properties
  // set from here (a saved copy of the page would bring them back as inline styles, which the
  // Content-Security-Policy refuses).
  function undress(root) {
    root.querySelectorAll(".bunch svg, .crd .from, [data-say]").forEach(function (n) { n.remove(); });
    root.querySelectorAll(".slot.gone, .crd.on, .hand.on, .hand.in").forEach(function (n) { n.classList.remove("gone", "on", "in"); });
    root.querySelectorAll(".bunch").forEach(function (n) {
      n.className = "bunch" + (n.dataset.level ? " " + n.dataset.level : "");
      n.removeAttribute("aria-expanded");
    });
    root.querySelectorAll(".rw").forEach(function (row) {
      widths(row).forEach(function (w) { if (w[0] && w[0].querySelector(".c")) w[0].textContent = row.dataset[w[3]] || ""; });
    });
    var clock = root.querySelector("[data-clock]");
    if (clock && clock.querySelector(".c")) {
      var shown = "";
      for (var i = 0; i < clock.children.length; i++) shown += clock.children[i]._want || " ";
      clock.textContent = shown.trim();
    }
    if (clock) { clock.removeAttribute("role"); clock.setAttribute("aria-label", CLOCK_LABEL); }
    root.querySelectorAll("[style]").forEach(function (n) { if (!n.closest(".b3d")) n.removeAttribute("style"); });
    root.classList.remove("js");
  }

  // The 3D model (building3d.js) draws into a canvas and marks its block as ready. A saved copy of
  // the page would come back with a dead canvas, buttons that do nothing and inline styles, so the
  // copy gets the block as the server sent it and the model is built again when the page returns.
  function resetModel(root) {
    var model = root.querySelector(".b3d[data-b3d]");
    if (!model || !model.dataset.ready) return;
    delete model.dataset.ready;
    var canvas = model.querySelector("canvas"), stage = model.querySelector(".b3d-stage"), sheet = model.querySelector(".b3d-sheet");
    if (canvas) {
      var clean = document.createElement("canvas");
      clean.setAttribute("aria-label", canvas.getAttribute("aria-label") || "");
      canvas.parentNode.replaceChild(clean, canvas);
    }
    model.querySelectorAll(".b3d-floors, .b3d-layers").forEach(function (n) { n.textContent = ""; });
    if (stage) stage.hidden = false;
    if (sheet) { sheet.textContent = ""; el("p", "b3d-fallback", sheet, "טוען את מודל הבניין…"); }
    model.querySelectorAll("[style]").forEach(function (n) { n.removeAttribute("style"); });
  }

  function init() {
    var root = document.querySelector(".nd-home[data-nd-home]");
    if (S && S.root === root && root.isConnected) return;
    stop();
    if (!root) return;
    var screen = S = { root: root, keys: {}, out: null, col: root.querySelector(".col"), hooks: root.querySelector(".hooks"), hand: root.querySelector("[data-hand]"), last: Date.now() };

    undress(root);       // a page restored from the browser history may arrive already dressed
    root.classList.add("js");

    // keys
    root.querySelectorAll(".bunch[data-key]").forEach(function (a, i) {
      var id = a.dataset.key, n = parseInt(a.dataset.n, 10) || i + 1;
      var k = S.keys[id] = { id: id, el: a, slot: a.closest(".slot"), card: root.querySelector('[data-card="' + id + '"]'), level: a.dataset.level || "", stateEl: a.querySelector("[data-state]") };
      a.style.setProperty("--kr", (17 + ((i * 5) % 7)) + "deg");
      a.style.setProperty("--tr", (-4 - ((i * 3) % 4)) + "deg");
      a.style.removeProperty("--dx"); a.style.removeProperty("--dy");
      a.insertAdjacentHTML("afterbegin", RING_BACK);
      a.insertAdjacentHTML("beforeend", keySVG(n, id) + RING_FRONT);
      paintKey(k);
    });

    // board
    root.querySelectorAll("[data-rows] .rw").forEach(function (row) { buildRow(row); showRow(row); });
    var clock = root.querySelector("[data-clock]");
    if (clock) {
      cells(clock, 5);
      var tz = root.dataset.tz;
      showClock(clock, tz);
      S.clockTimer = setInterval(function () {
        if (screen !== S || !root.isConnected) { if (screen === S) stop(); return; }
        showClock(clock, tz);
      }, CLOCK_MS);
    }
    S.lastText = clockText(root.dataset.tz);
    S.say = el("p", "sr-only", root);
    S.say.setAttribute("data-say", "");
    S.say.setAttribute("role", "status");
    S.refreshTimer = setInterval(function () {
      if (screen !== S || !root.isConnected) { if (screen === S) stop(); return; }
      refresh();
    }, REFRESH_MS);

    // one listener for the whole screen: rows, keys and the "hang it back" button
    root.addEventListener("click", function (ev) {
      if (screen !== S) return;
      var back = ev.target.closest("[data-back]");
      if (back) { if (S.out) grab(S.out); return; }
      if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      var key = ev.target.closest("a.bunch[data-key]");
      if (key && S.keys[key.dataset.key]) { ev.preventDefault(); grab(S.keys[key.dataset.key]); return; }
      var row = ev.target.closest("a.rw[data-key]");
      if (row && S.keys[row.dataset.key]) { ev.preventDefault(); grab(S.keys[row.dataset.key], row); }
    });
    root.addEventListener("keydown", function (ev) {
      if (screen === S && ev.key === "Escape" && S.out) grab(S.out);
    });
  }

  window.addEventListener("resize", function () {
    if (!S) return;
    if (S.out) place(S.out);
    S.root.querySelectorAll("[data-rows] .rw").forEach(showRow);
  });
  document.addEventListener("visibilitychange", function () {
    if (S && document.visibilityState === "visible" && Date.now() - S.last >= REFRESH_MS) refresh();
  });
  document.addEventListener("htmx:beforeHistorySave", function () {
    var root = document.querySelector(".nd-home[data-nd-home]");
    if (root) { stop(); undress(root); resetModel(root); }
  });
  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("htmx:afterSwap", init);
  document.addEventListener("htmx:load", init);
  document.addEventListener("htmx:historyRestore", function () {
    init();
    // building3d.js starts on htmx:afterSettle, which a page restored from the history does not fire
    var model = document.querySelector(".nd-home .b3d[data-b3d]");
    if (model && !model.dataset.ready && window.htmx) window.htmx.trigger(model, "htmx:afterSettle");
  });
  if (document.readyState !== "loading") init();

  // for the browser checks: ask for a refresh now instead of waiting a minute
  window.ndHome = { refresh: function () { refresh(true); } };
})();
