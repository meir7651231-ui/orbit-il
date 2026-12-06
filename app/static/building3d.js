/* The building in 3D on the overview screen. Draws a schematic model from real data
   (GET <building>/model.json): the units by floor with their balances, the building's systems
   (water, power, gas, sewer, lift) and a red marker for every open ticket where it was reported.
   The pipe routes are schematic: they follow the number of floors and units, not the plans.
   three.js is loaded only when a page actually has the view. No inline script or style needed. */
(function () {
  "use strict";
  var FH = 1.25, UW = 4.6, UD = 3.4, GAP = 0.25, CORR = 1.3;
  var LAYERS = [
    { k: "water", name: "מים", c: "#2e90fa", text: "קו ראשי מהרחוב, משאבה בקומת הקרקע, עמוד עולה במרכז הבניין וענף לכל דירה." },
    { k: "power", name: "חשמל", c: "#f5a524", text: "חיבור מהרחוב ללוח הראשי, עמוד עולה בפיר, ולוח דירתי בכל דירה." },
    { k: "gas", name: "גז", c: "#a06bff", text: "צובר בחצר, קו עולה על החזית מבחוץ, וכניסה לכל דירה." },
    { k: "sewer", name: "ביוב", c: "#9a8c7a", text: "קולטן יורד לאורך הבניין ויוצא לקו העירוני." },
    { k: "lift", name: "מעלית", c: "#34c3a5", text: "פיר המעלית במרכז הבניין." },
    { k: "faults", name: "קריאות", c: "#ff3b30", text: "כל נקודה אדומה היא קריאה פתוחה, במקום שבו דווחה." }
  ];
  var LOOKS = {
    light: { unit: 0xdfe3ea, uo: 0.2, edge: 0x7c7c84, eo: 0.6, slab: 0xc4c7ce, so: 0.55, ground: 0xe5e5ea, sel: 0x0071e3, debt: 0xff6259, amb: 0.95, dir: 0.55 },
    dark: { unit: 0x4a4a52, uo: 0.14, edge: 0xa8a8b2, eo: 0.42, slab: 0x3a3a40, so: 0.5, ground: 0x101012, sel: 0x0a84ff, debt: 0xff453a, amb: 0.8, dir: 0.5 }
  };
  var threeLoading = null;

  function loadThree() {
    if (window.THREE) return Promise.resolve();
    if (!threeLoading) {
      threeLoading = new Promise(function (resolve, reject) {
        var s = document.createElement("script");
        s.src = "/static/vendor/three.min.js"; s.onload = resolve; s.onerror = reject;
        document.head.appendChild(s);
      });
    }
    return threeLoading;
  }

  function natural(a, b) { return String(a.number).localeCompare(String(b.number), "he", { numeric: true }); }

  function start(root, data) {
    var THREE = window.THREE;
    var canvas = root.querySelector("canvas"), sheetEl = root.querySelector(".b3d-sheet");
    var floorsEl = root.querySelector(".b3d-floors"), layersEl = root.querySelector(".b3d-layers");
    var base = root.dataset.base;
    var renderer;
    try { renderer = new THREE.WebGLRenderer({ canvas: canvas, antialias: true, alpha: true }); }
    catch (e) { return fallback(root, "הדפדפן הזה אינו מציג תלת־ממד. כל הנתונים נמצאים במסכים שבתפריט."); }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));

    // ---- layout from the data ------------------------------------------------------
    var floorNos = [];
    data.units.forEach(function (u) { if (floorNos.indexOf(u.floor) < 0) floorNos.push(u.floor); });
    floorNos.sort(function (a, b) { return a - b; });
    if (!floorNos.length) return fallback(root, "עוד לא הוזנו דירות לבניין הזה.");
    var byFloor = {}, cols = 1;
    floorNos.forEach(function (f) {
      byFloor[f] = data.units.filter(function (u) { return u.floor === f; }).sort(natural);
      cols = Math.max(cols, Math.ceil(byFloor[f].length / 2));
    });
    var N = floorNos.length, W = cols * (UW + GAP) + GAP, D = 2 * UD + CORR, H = (N + 1) * FH;
    function levelY(f) { var i = floorNos.indexOf(f); return ((i < 0 ? 0 : i) + 1) * FH; }

    var scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(34, 1, 0.1, 400);
    var amb = new THREE.AmbientLight(0xffffff, 0.9), sun = new THREE.DirectionalLight(0xffffff, 0.5);
    sun.position.set(8, 16, 10); scene.add(amb, sun);
    var B = new THREE.Group(); scene.add(B);
    var slabMat = new THREE.MeshLambertMaterial({ transparent: true });
    var edgeMat = new THREE.LineBasicMaterial({ transparent: true });
    var groundMat = new THREE.MeshLambertMaterial();
    var ground = new THREE.Mesh(new THREE.CylinderGeometry(Math.max(W, D) * 0.95 + 3, Math.max(W, D) * 0.95 + 3, 0.1, 72), groundMat);
    ground.position.y = -0.08; B.add(ground);
    for (var i = 0; i <= N + 1; i++) { var s = new THREE.Mesh(new THREE.BoxGeometry(W + 0.3, 0.07, D + 0.3), slabMat); s.position.y = i * FH; B.add(s); }
    // the ground floor stands on columns
    var colGeo = new THREE.CylinderGeometry(0.16, 0.16, FH, 12);
    [-1, 1].forEach(function (sx) { [-1, 0, 1].forEach(function (sz) {
      var c = new THREE.Mesh(colGeo, slabMat); c.position.set(sx * (W / 2 - 0.5), FH / 2, sz * (D / 2 - 0.5)); B.add(c); }); });

    var uGeo = new THREE.BoxGeometry(UW, FH * 0.84, UD), uEdges = new THREE.EdgesGeometry(uGeo), units = [];
    floorNos.forEach(function (f) {
      var list = byFloor[f], front = Math.ceil(list.length / 2);
      list.forEach(function (u, idx) {
        var row = idx < front ? 1 : -1, n = row > 0 ? front : list.length - front, j = row > 0 ? idx : idx - front;
        var m = new THREE.Mesh(uGeo, new THREE.MeshLambertMaterial({ transparent: true, depthWrite: false }));
        m.position.set((j - (n - 1) / 2) * (UW + GAP), levelY(f) + FH / 2, row * (CORR / 2 + UD / 2));
        m.add(new THREE.LineSegments(uEdges, edgeMat));
        m.userData = { unit: u, row: row }; B.add(m); units.push(m);
      });
    });
    var roofMat = new THREE.MeshLambertMaterial({ color: 0x2b3f66 });
    for (i = 0; i < Math.min(cols * 2, 6); i++) {
      var p = new THREE.Mesh(new THREE.BoxGeometry(1.5, 0.05, 0.9), roofMat);
      p.position.set(1.4 + (i % 2) * 1.8, H + 0.3, 1.2 + Math.floor(i / 2) * 1.2 - 1.2); p.rotation.x = -0.45; B.add(p);
    }

    // ---- systems -------------------------------------------------------------------
    var groups = {}, mats = {}, UP = new THREE.Vector3(0, 1, 0);
    LAYERS.forEach(function (l) {
      groups[l.k] = new THREE.Group(); B.add(groups[l.k]);
      mats[l.k] = new THREE.MeshBasicMaterial({ color: new THREE.Color(l.c), depthTest: false, transparent: true });
    });
    function put(k, mesh) { mesh.renderOrder = 5; groups[k].add(mesh); return mesh; }
    function pipe(k, pts, r) {
      for (var n = 0; n < pts.length - 1; n++) {
        var a = new THREE.Vector3(pts[n][0], pts[n][1], pts[n][2]), b = new THREE.Vector3(pts[n + 1][0], pts[n + 1][1], pts[n + 1][2]);
        var d = b.clone().sub(a), len = d.length(); if (len < 0.001) continue;
        var m = put(k, new THREE.Mesh(new THREE.CylinderGeometry(r, r, len, 10), mats[k]));
        m.position.copy(a).add(b).multiplyScalar(0.5); m.quaternion.setFromUnitVectors(UP, d.normalize());
        put(k, new THREE.Mesh(new THREE.SphereGeometry(r * 1.15, 10, 8), mats[k])).position.copy(b);
      }
    }
    function box(k, size, pos) { var m = put(k, new THREE.Mesh(new THREE.BoxGeometry(size[0], size[1], size[2]), mats[k])); m.position.set(pos[0], pos[1], pos[2]); return m; }
    var edge = CORR / 2;
    // water
    pipe("water", [[-W / 2 - 3.5, 0.12, 0], [-0.6, 0.12, 0], [-0.6, H + 0.5, 0]], 0.075);
    box("water", [0.6, 0.45, 0.45], [-0.6, 0.4, 0]);
    [[-1.7, 0], [-3.0, 0]].forEach(function (t) { put("water", new THREE.Mesh(new THREE.CylinderGeometry(0.5, 0.5, 1, 20), mats.water)).position.set(t[0], H + 0.55, t[1]); });
    pipe("water", [[-0.6, H + 0.5, 0], [-3.0, H + 0.5, 0]], 0.05);
    // power
    pipe("power", [[W / 2 + 3.5, 0.12, 0.3], [0.6, 0.12, 0.3], [0.6, H - 0.1, 0.3]], 0.06);
    box("power", [0.55, 0.8, 0.3], [0.6, 0.6, 0.3]);
    // sewer
    pipe("sewer", [[0, H - 0.2, -0.3], [0, -0.02, -0.3], [0, -0.02, D / 2 + 4]], 0.09);
    // gas: yard tank, a loop in the ground, and one riser on the facade for every column of units
    var gx = -W / 2 - 0.15, gz = D / 2 + 0.15, gasX = {};
    var tank = put("gas", new THREE.Mesh(new THREE.CylinderGeometry(0.5, 0.5, 2.2, 20), mats.gas));
    tank.rotation.z = Math.PI / 2; tank.position.set(gx - 2.4, 0.55, gz + 1.2);
    units.forEach(function (m) { gasX[m.position.x.toFixed(2) + "," + m.userData.row] = [m.position.x + 1.5, m.userData.row]; });
    pipe("gas", [[gx - 2.4, 0.12, gz + 1.2], [gx, 0.12, gz + 1.2], [gx, 0.12, gz], [W / 2, 0.12, gz]], 0.05);
    pipe("gas", [[gx, 0.12, gz], [gx, 0.12, -gz], [W / 2, 0.12, -gz]], 0.05);
    Object.keys(gasX).forEach(function (key) { var g = gasX[key]; pipe("gas", [[g[0], 0.12, g[1] * gz], [g[0], N * FH + 0.55, g[1] * gz]], 0.04); });
    units.forEach(function (m) {
      var x = m.position.x, y = m.position.y - FH / 2, r = m.userData.row;
      pipe("water", [[-0.6, y + 0.22, 0], [x - 0.9, y + 0.22, 0], [x - 0.9, y + 0.22, r * (edge + 1.3)]], 0.04);
      pipe("power", [[0.6, y + 0.98, 0.3], [x + 0.9, y + 0.98, 0.3], [x + 0.9, y + 0.98, r * (edge + 0.5)]], 0.03);
      box("power", [0.2, 0.28, 0.1], [x + 0.9, y + 0.82, r * (edge + 0.5)]);
      pipe("sewer", [[0, y + 0.08, -0.3], [x - 0.2, y + 0.08, -0.3], [x - 0.2, y + 0.08, r * (edge + 2.0)]], 0.04);
      pipe("gas", [[x + 1.5, y + 0.55, r * gz], [x + 1.5, y + 0.55, r * (gz - 0.9)]], 0.03);
    });
    // lift
    var car = null, liftX = Math.min(2.0, W / 2 - 0.8);
    if (data.has_elevator) {
      var shaft = new THREE.LineSegments(new THREE.EdgesGeometry(new THREE.BoxGeometry(1.0, H, 1.0)), new THREE.LineBasicMaterial({ color: new THREE.Color(LAYERS[4].c) }));
      shaft.position.set(liftX, H / 2, 0); groups.lift.add(shaft);
      car = box("lift", [0.85, 0.95, 0.85], [liftX, FH / 2, 0]);
    }
    // open tickets
    var fMat = new THREE.MeshBasicMaterial({ color: 0xff3b30, depthTest: false, transparent: true });
    var haloMat = new THREE.MeshBasicMaterial({ color: 0xff3b30, transparent: true, opacity: 0.25, depthWrite: false, depthTest: false });
    var taken = {}, markers = data.faults.map(function (f) {
      var y = f.floor !== null && floorNos.indexOf(f.floor) >= 0 ? levelY(f.floor) + 0.55 : 0.55, pos;
      if (f.roof) pos = [-W / 4, H + 0.3, D / 4];
      else if (f.system === "water") pos = [-0.6, y, 0.45];
      else if (f.system === "power") pos = [0.6, y, 0.75];
      else if (f.system === "lift") pos = [liftX, f.floor !== null ? y : H / 2, 0.6];
      else pos = [f.floor !== null ? -W / 4 : W / 4, y, 0];
      var key = pos.join(","); taken[key] = (taken[key] || 0) + 1; pos[0] += (taken[key] - 1) * 0.55;
      var g = new THREE.Group(); g.position.set(pos[0], pos[1], pos[2]);
      var core = new THREE.Mesh(new THREE.SphereGeometry(0.2, 16, 12), fMat), halo = new THREE.Mesh(new THREE.SphereGeometry(0.2, 16, 12), haloMat);
      core.renderOrder = 9; halo.renderOrder = 8; core.userData.fault = f; g.add(core, halo); g.userData.halo = halo; groups.faults.add(g); return g;
    });

    // ---- state and painting ----------------------------------------------------------
    var darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
    // the theme switch of the frame (<html data-theme>) wins over the device's colour scheme
    function isDark() { var t = document.documentElement.getAttribute("data-theme"); return t ? t === "dark" : darkQuery.matches; }
    var floorSel = null, unitSel = null, shown = null, on = {}, rotY = -0.65, tilt = 0.42;
    var dist = Math.max(30, W * 2.7, H * 3.3), auto = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    LAYERS.forEach(function (l) { on[l.k] = true; });
    function paint() {
      var L = LOOKS[isDark() ? "dark" : "light"];
      slabMat.color.setHex(L.slab); slabMat.opacity = L.so; edgeMat.color.setHex(L.edge); edgeMat.opacity = L.eo;
      groundMat.color.setHex(L.ground); amb.intensity = L.amb; sun.intensity = L.dir;
      units.forEach(function (m) {
        var u = m.userData.unit, dim = floorSel !== null && u.floor !== floorSel;
        m.material.color.setHex(m === unitSel ? L.sel : (u.owes ? L.debt : L.unit));
        m.material.opacity = m === unitSel ? 0.6 : (dim ? L.uo * 0.18 : (u.owes ? 0.34 : L.uo));
      });
      LAYERS.forEach(function (l) { groups[l.k].visible = on[l.k]; });
    }
    function sheet(title, color, text, rows, link) {
      sheetEl.textContent = "";
      var h = document.createElement("h2"), dot = document.createElement("i");
      if (color) dot.style.setProperty("--c", color);
      h.append(dot, document.createTextNode(title)); sheetEl.append(h);
      if (text) { var p = document.createElement("p"); p.textContent = text; sheetEl.append(p); }
      var dl = document.createElement("dl");
      rows.forEach(function (r) { var dt = document.createElement("dt"), dd = document.createElement("dd"); dt.textContent = r[0]; dd.textContent = r[1]; if (r[2]) dd.className = r[2]; dl.append(dt, dd); });
      sheetEl.append(dl);
      if (link) { var a = document.createElement("a"); a.href = link[0]; a.textContent = link[1] + " ‹"; sheetEl.append(a); }
      var note = document.createElement("p"); note.className = "b3d-note"; note.textContent = "המודל סכמטי: הוא נבנה ממספר הקומות והדירות, לא מתוכניות הבניין."; sheetEl.append(note);
    }
    function faultRows(list) { return list.map(function (f) { return ["קריאה " + f.id + " · " + f.category, f.status, f.waiting ? "bad" : ""]; }); }
    function home() {
      var debtors = data.units.filter(function (u) { return u.owes; }).length, waiting = data.faults.filter(function (f) { return f.waiting; }).length;
      sheet(data.name, "", "בחירת מערכת למטה, קומה בצד, או לחיצה על דירה במודל.", [
        ["דירות", String(data.units.length)], ["קומות", String(N)],
        ["דירות בחוב", debtors ? String(debtors) : "אין", debtors ? "bad" : "good"],
        ["קריאות פתוחות", data.faults.length ? String(data.faults.length) : "אין", data.faults.length ? "" : "good"],
        ["ממתינות לאישור הנציגות", waiting ? String(waiting) : "אין", waiting ? "bad" : "good"]]);
    }
    function showLayer(l) {
      var list = l.k === "faults" ? data.faults : data.faults.filter(function (f) { return f.system === l.k; });
      var rows = list.length ? faultRows(list) : [["קריאות פתוחות", "אין", "good"]];
      if (l.k === "water" && data.water_valve) rows.push(["ברז ראשי", data.water_valve]);
      sheet(l.name, l.c, l.text, rows, list.length ? [base + "/tickets", "לכל הקריאות"] : null);
    }
    function showUnit(u) {
      sheet("דירה " + u.number, "", "", [["קומה", String(u.floor)], ["ועד בית חודשי", u.fee + " ₪"],
        ["יתרה", u.owes ? "חוב " + u.balance + " ₪" : (u.credit ? "זכות " + u.balance + " ₪" : "מאוזן"), u.owes ? "bad" : "good"]],
        [base + "/units/" + u.id, "לכרטסת הדירה"]);
    }
    function showFault(f) {
      var rows = [["תחום", f.category]]; if (f.location) rows.push(["מקום", f.location]);
      rows.push(["מצב", f.status, f.waiting ? "bad" : ""]); if (f.approved) rows.push(["סכום מאושר", f.approved + " ₪"]);
      sheet("קריאה " + f.id, "#ff3b30", f.summary, rows, [base + "/tickets/" + f.id, "לפרטי הקריאה"]);
    }
    function showFloor(f) {
      var list = byFloor[f], debt = list.filter(function (u) { return u.owes; }), here = data.faults.filter(function (x) { return x.floor === f; });
      sheet("קומה " + f, "", "לחיצה על דירה במודל מציגה את פרטיה.", [
        ["דירות", list.map(function (u) { return u.number; }).join(", ")],
        ["דירות בחוב", debt.length ? debt.map(function (u) { return u.number; }).join(", ") : "אין", debt.length ? "bad" : "good"],
        ["קריאות פתוחות", here.length ? String(here.length) : "אין", here.length ? "" : "good"]]);
    }

    // ---- controls --------------------------------------------------------------------
    LAYERS.forEach(function (l) {
      if (l.k === "lift" && !data.has_elevator) return;
      var b = document.createElement("button"); b.type = "button"; b.className = "b3d-glass"; b.id = "b3d-layer-" + l.k;
      b.style.setProperty("--c", l.c); b.setAttribute("aria-pressed", "true");
      b.append(document.createElement("i"), document.createTextNode(l.name));
      b.addEventListener("click", function () { // the first tap explains the system, the next one hides or shows it
        if (shown === l.k || !on[l.k]) { on[l.k] = !on[l.k]; b.setAttribute("aria-pressed", String(on[l.k])); }
        shown = l.k; unitSel = null; showLayer(l); paint();
      });
      layersEl.append(b);
    });
    function floorButton(text, value) {
      var b = document.createElement("button"); b.type = "button"; b.textContent = text; b.id = "b3d-floor-" + (value === null ? "all" : value);
      b.setAttribute("aria-pressed", String(value === null));
      b.addEventListener("click", function () {
        floorSel = value; unitSel = null; shown = null;
        Array.prototype.forEach.call(floorsEl.children, function (c) { c.setAttribute("aria-pressed", String(c === b)); });
        paint(); if (value === null) home(); else showFloor(value);
      });
      floorsEl.append(b);
    }
    floorButton("הכול", null);
    floorNos.slice().reverse().forEach(function (f) { floorButton(String(f), f); });

    var ray = new THREE.Raycaster(), ptr = new THREE.Vector2(), down = null, moved = 0;
    canvas.addEventListener("pointerdown", function (e) { down = { x: e.clientX, y: e.clientY }; moved = 0; auto = false; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener("pointermove", function (e) {
      if (!down) return; var dx = e.clientX - down.x, dy = e.clientY - down.y; moved += Math.abs(dx) + Math.abs(dy);
      rotY += dx * 0.008; if (e.pointerType === "mouse") tilt = Math.min(1.1, Math.max(0.12, tilt + dy * 0.005)); down = { x: e.clientX, y: e.clientY };
    });
    canvas.addEventListener("pointerup", function (e) {
      if (down && moved < 6) {
        var r = canvas.getBoundingClientRect(); ptr.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
        ray.setFromCamera(ptr, camera);
        var hitF = on.faults ? ray.intersectObjects(markers, true)[0] : null;
        if (hitF) { var o = hitF.object; while (o && !o.userData.fault) o = o.parent; unitSel = null; showFault(o.userData.fault); }
        else {
          var hit = ray.intersectObjects(units, false).filter(function (h) { return floorSel === null || h.object.userData.unit.floor === floorSel; })[0];
          if (hit) { unitSel = hit.object; showUnit(unitSel.userData.unit); } else { unitSel = null; }
        }
        shown = null; paint();
      }
      down = null;
    });
    canvas.addEventListener("pointercancel", function () { down = null; });
    function size() {
      var w = canvas.clientWidth, h = canvas.clientHeight; if (!w || !h) return;
      renderer.setSize(w, h, false); camera.aspect = w / h; camera.fov = w / h < 0.9 ? 52 : 34; camera.updateProjectionMatrix();
    }
    var observer = new ResizeObserver(size); observer.observe(canvas); size();
    if (darkQuery.addEventListener) darkQuery.addEventListener("change", paint);
    var themeWatch = window.MutationObserver ? new MutationObserver(paint) : null;
    if (themeWatch) themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

    var t0 = performance.now();
    function frame(t) {
      if (!canvas.isConnected) { observer.disconnect(); if (themeWatch) themeWatch.disconnect(); renderer.dispose(); return; }   // the page was swapped away
      var dt = Math.min(0.05, (t - t0) / 1000); t0 = t; if (auto) rotY += dt * 0.12;
      B.rotation.y = rotY;
      var ty = H / 2 - 0.3; camera.position.set(0, ty + Math.sin(tilt) * dist, Math.cos(tilt) * dist); camera.lookAt(0, ty, 0);
      var s = t / 1000; markers.forEach(function (m, n) { m.userData.halo.scale.setScalar(1 + ((s * 0.9 + n * 0.3) % 1) * 2.2); });
      haloMat.opacity = 0.32 - (((s * 0.9) % 1) * 0.26);
      if (car) car.position.y = FH / 2 + (Math.sin(s * 0.35) * 0.5 + 0.5) * N * FH;
      renderer.render(scene, camera); requestAnimationFrame(frame);
    }
    paint(); home(); requestAnimationFrame(frame);
  }

  function fallback(root, text) {
    var sheet = root.querySelector(".b3d-sheet"), stage = root.querySelector(".b3d-stage");
    if (stage) stage.hidden = true;
    if (sheet) { sheet.textContent = ""; var p = document.createElement("p"); p.className = "b3d-fallback"; p.textContent = text; sheet.append(p); }
  }

  function init() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-b3d]"), function (root) {
      if (root.dataset.ready) return; root.dataset.ready = "1";
      Promise.all([loadThree(), fetch(root.dataset.b3d, { credentials: "same-origin", headers: { Accept: "application/json" } }).then(function (r) {
        if (!r.ok) throw new Error("model " + r.status); return r.json(); })])
        .then(function (res) { start(root, res[1]); })
        .catch(function () { fallback(root, "לא ניתן להציג כרגע את מודל הבניין. שאר המסך פועל כרגיל."); });
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
  document.addEventListener("htmx:afterSettle", init);
})();
