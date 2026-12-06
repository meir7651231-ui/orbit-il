// Browser check of the whole app inside the new frame: signs in as every role with the one-time
// code from the mock outbox, opens every page at 1440px (day and night, through the shell's own
// switch) and at 400px, fails on console errors, CSP violations, page errors, failed or external
// requests, horizontal overflow, unlabelled controls and fixed elements that sit under the panel,
// and saves a screenshot of each page.
//
//   make seed && AUTH_RATE_LIMIT_MAX=100000 AUTH_CODES_PER_PHONE_PER_HOUR=100000 make run     (in another terminal;
//   the crawl signs in more often than the sign-in limits of a real deployment allow)
//   NODE_PATH=$(npm root -g) node scripts/browser_check.cjs [base-url] [outbox.jsonl] [output-dir] [only]
//
// `only` is an optional comma-separated list of page names or run names (wide-day, wide-night, phone).
// Uses the Playwright that is installed for Node (the Python package is not in the project venv).
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const BASE = process.argv[2] || "http://127.0.0.1:8000";
const OUTBOX = process.argv[3] || "var/outbox.jsonl";
const OUT = process.argv[4] || "var/screenshots/nd";
const ONLY = (process.argv[5] || "").split(",").filter(Boolean);
const RUNS = [
  { name: "wide-day", viewport: { width: 1440, height: 900 }, theme: "light", scheme: "dark" },   // against the OS scheme, on purpose
  { name: "wide-night", viewport: { width: 1440, height: 900 }, theme: "dark", scheme: "light" },
  { name: "phone", viewport: { width: 400, height: 800 }, theme: "light", scheme: "light" },
  { name: "phone-night", viewport: { width: 400, height: 800 }, theme: "dark", scheme: "light" },
];

const ROLES = [
  { role: "committee", phone: "050-1234567", pages: (b) => [
      ["overview", `/dashboard/${b}`], ["units", `/dashboard/${b}/units`], ["unit", `/dashboard/${b}/units/7`],
      ["billing", `/dashboard/${b}/billing`], ["debtors", `/dashboard/${b}/debtors`], ["tickets", `/dashboard/${b}/tickets`],
      ["ticket-quotes", `/dashboard/${b}/tickets/5`], ["ticket-own-unit", `/dashboard/${b}/tickets/6`],
      ["expenses", `/dashboard/${b}/expenses`], ["payment-batches", `/dashboard/${b}/payment-batches`],
      ["bank", `/dashboard/${b}/bank`], ["vendors", `/dashboard/${b}/vendors`], ["documents", `/dashboard/${b}/documents`],
      ["reports", `/dashboard/${b}/reports`], ["export", `/dashboard/${b}/export`],
      ["setup-hub", `/dashboard/${b}/setup`], ["setup-units", `/dashboard/${b}/setup/units`], ["setup-unit", `/dashboard/${b}/setup/units/7`],
      ["setup-people", `/dashboard/${b}/setup/people`], ["setup-person", "PERSON"], ["setup-tasks", `/dashboard/${b}/setup/tasks`],
      ["error-404", `/dashboard/${b}/no-such-page`]] },
  { role: "admin", phone: "050-0000001", pages: () => [
      ["admin-buildings", "/admin"], ["admin-handoff", "/admin/handoff"], ["admin-conversation", "HANDOFF"],
      ["admin-reports", "/admin/reports"], ["admin-jobs", "/admin/jobs"], ["admin-leads", "/admin/leads"],
      ["admin-vendors", "/admin/vendors"], ["admin-costs", "/admin/costs"], ["admin-users", "/admin/users"],
      ["admin-building-new", "/admin/buildings/new"], ["admin-building", "/admin/buildings/1"],
      ["admin-activate", "/admin/buildings/1/activate"], ["admin-offboarding", "/admin/buildings/1/offboarding"],
      ["admin-committee", "/admin/buildings/1/committee"], ["admin-building-vendors", "/admin/buildings/1/vendors"],
      ["admin-vendor-new", "/admin/vendors/new"], ["admin-vendor", "/admin/vendors/1"],
      ["admin-units", "/dashboard/1/units"], ["admin-unit", "/dashboard/1/units/7"], ["admin-overview", "/dashboard/1"]] },
  { role: "owner", phone: "050-1234517", pages: () => [["owner-home", "/owner"], ["owner-statement", "OWNER_UNIT"]] },
];
const OPEN = { HANDOFF: "main a[href^='/admin/handoff/']", OWNER_UNIT: "main a[href^='/owner/units/']", PERSON: "main a[href*='/setup/people/']" };

function lastCode() {
  const lines = fs.readFileSync(OUTBOX, "utf8").trim().split("\n");
  for (let i = lines.length - 1; i >= 0; i--) {
    const match = /קוד הכניסה[^\d]*(\d{6})/.exec(lines[i]);
    if (match) return match[1];
  }
  throw new Error("no login code in the outbox");
}

// What a page must satisfy inside the frame. Runs in the browser.
function facts() {
  const visible = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none" && +s.opacity > 0; };
  const panel = document.querySelector(".nd-frame--panel .nd-panel");
  const bar = document.querySelector(".nd-frame--panel .nd-floors");
  const under = [];
  if (panel) {
    const wide = window.innerWidth > 760;
    const p = (wide ? panel : bar).getBoundingClientRect();
    for (const el of document.querySelectorAll("main *")) {
      const s = getComputedStyle(el);
      if (s.position !== "fixed" || !visible(el)) continue;
      const r = el.getBoundingClientRect();
      const hit = r.left < p.right - 1 && r.right > p.left + 1 && r.top < p.bottom - 1 && r.bottom > p.top + 1;
      if (hit) under.push(el.className || el.tagName);
    }
  }
  // what sticks out of the window sideways (and is not clipped by a scrolling or clipping ancestor)
  const out = [];
  if (document.documentElement.scrollWidth - window.innerWidth > 1) {
    for (const el of document.querySelectorAll("body *")) {
      const r = el.getBoundingClientRect();
      if (!(r.width > 0) || (r.left >= -2 && r.right <= window.innerWidth + 2)) continue;
      let clipped = false;
      for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) if (/hidden|clip|auto|scroll/.test(getComputedStyle(n).overflowX)) { clipped = true; break; }
      if (!clipped) out.push(`${el.tagName.toLowerCase()}.${String(el.className).split(" ")[0]} ${Math.round(r.left)}..${Math.round(r.right)}`);
      if (out.length >= 4) break;
    }
  }
  return {
    out, lang: document.documentElement.lang, dir: document.documentElement.dir, theme: document.documentElement.getAttribute("data-theme"),
    overflow: document.documentElement.scrollWidth - window.innerWidth,
    h1: (document.querySelector("h1") || {}).textContent || "",
    unlabeled: [...document.querySelectorAll("input:not([type=hidden]), select, textarea")].filter((el) => !el.labels || !el.labels.length).filter((el) => !el.getAttribute("aria-label") && !el.getAttribute("aria-labelledby")).length,
    under,
  };
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const problems = [];
  const shots = [];
  const wanted = (name) => !ONLY.length || ONLY.includes(name);
  const runs = RUNS.filter((r) => !ONLY.some((o) => RUNS.find((x) => x.name === o)) || ONLY.includes(r.name));
  const pagesOnly = ONLY.filter((o) => !RUNS.find((x) => x.name === o));
  for (const run of runs) {
    const sizeName = run.name;
    for (const spec of ROLES) {
      const context = await browser.newContext({ viewport: run.viewport, locale: "he-IL", colorScheme: run.scheme });
      const page = await context.newPage();
      let where = "login";
      page.on("console", (msg) => { if (msg.type() === "error" && !(where === "error-404" && /status of 404/.test(msg.text()))) problems.push(`[${sizeName}/${where}] console: ${msg.text()}`); });
      page.on("pageerror", (err) => problems.push(`[${sizeName}/${where}] page error: ${err.message}`));
      page.on("requestfailed", (req) => problems.push(`[${sizeName}/${where}] request failed: ${req.url()}`));
      page.on("request", (req) => { if (!req.url().startsWith(BASE) && !req.url().startsWith("data:")) problems.push(`[${sizeName}/${where}] external request: ${req.url()}`); });
      page.on("response", (res) => { if (res.status() >= 400 && where !== "error-404") problems.push(`[${sizeName}/${where}] HTTP ${res.status()}: ${res.url()}`); });
      const shoot = async (name) => {
        const file = path.join(OUT, `${name}-${sizeName}.png`);
        await page.screenshot({ path: file, fullPage: true });
        shots.push(file);
      };
      const check = async (name) => {
        const f = await page.evaluate(facts);
        if (f.lang !== "he" || f.dir !== "rtl") problems.push(`[${sizeName}/${name}] lang/dir: ${f.lang}/${f.dir}`);
        if (f.theme !== run.theme) problems.push(`[${sizeName}/${name}] theme is "${f.theme}", the user chose "${run.theme}"`);
        if (f.overflow > 1) problems.push(`[${sizeName}/${name}] horizontal overflow of ${f.overflow}px (${f.out.join("; ")})`);
        if (!f.h1.trim()) problems.push(`[${sizeName}/${name}] no h1`);
        if (f.unlabeled) problems.push(`[${sizeName}/${name}] ${f.unlabeled} form controls without a label`);
        if (f.under.length) problems.push(`[${sizeName}/${name}] fixed elements over the panel: ${f.under.join(" | ")}`);
      };

      await page.goto(`${BASE}/login`);
      await page.fill("#phone", spec.phone);
      await Promise.all([page.waitForLoadState("networkidle"), page.click("button[type=submit]")]);
      await page.fill("#code", lastCode());
      await Promise.all([page.waitForURL((url) => !url.pathname.startsWith("/login")), page.click("button[type=submit]")]);
      const home = new URL(page.url()).pathname;
      const building = (/\/dashboard\/(\d+)/.exec(home) || [])[1] || "1";
      // the user's own choice, made with the shell's switch
      await page.waitForSelector("[data-nd-theme]:not([hidden])");
      if ((await page.evaluate(() => document.documentElement.getAttribute("data-theme"))) !== run.theme) await page.click("[data-nd-theme]");

      for (let [name, target] of spec.pages(building)) {
        if (pagesOnly.length && !pagesOnly.includes(name)) continue;
        where = name;
        if (OPEN[target]) {
          if (target === "PERSON") await page.goto(`${BASE}/dashboard/${building}/setup/people`, { waitUntil: "networkidle" });
          if (target === "HANDOFF") await page.goto(`${BASE}/admin/handoff`, { waitUntil: "networkidle" });
          if (target === "OWNER_UNIT") await page.goto(`${BASE}/owner`, { waitUntil: "networkidle" });
          const link = await page.$(OPEN[target]);
          if (!link) { problems.push(`[${sizeName}/${name}] no link to open`); continue; }
          target = await link.getAttribute("href");
        }
        await page.goto(BASE + target, { waitUntil: "networkidle" });
        await page.waitForFunction(() => !document.documentElement.hasAttribute("data-nd-doors"), null, { timeout: 5000 }).catch(() => problems.push(`[${sizeName}/${name}] the doors stayed shut`));
        await check(name);
        await shoot(name);
      }
      if (spec.role === "committee" && sizeName === "phone" && !pagesOnly.length) {      // the panel on a phone, reached with the keyboard
        where = "menu";
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
        await page.focus("nav a[href$='/debtors']:visible");
        if (!(await page.isVisible("nav a[href$='/debtors']:visible"))) problems.push("[phone/menu] the panel button cannot be reached");
        await Promise.all([page.waitForURL(/\/debtors$/), page.keyboard.press("Enter")]);     // htmx-boosted navigation
        await page.waitForFunction(() => !document.documentElement.hasAttribute("data-nd-doors"));
        if (!(await page.textContent("h1")).includes("חייבים")) problems.push("[phone/menu] menu navigation failed");
        // the swap must leave the keyboard at the top of the new content and name the page for screen readers
        await page.waitForFunction(() => (document.querySelector("[data-nd-live]") || {}).textContent, null, { timeout: 2000 }).catch(() => {});
        const landed = await page.evaluate(() => ({ focus: (document.activeElement || {}).id, said: (document.querySelector("[data-nd-live]") || {}).textContent || "" }));
        if (landed.focus !== "main") problems.push(`[phone/menu] after the panel navigation the focus is on "${landed.focus}", not on the content`);
        if (!landed.said.includes("חייבים")) problems.push(`[phone/menu] the new page was not announced ("${landed.said}")`);
        // Back and Forward after boosted navigation: the right page, no stale doors
        // (a history miss reloads the page from the server, so wait for the address and the heading)
        const settled = (re, word) => page.waitForFunction(([r, w]) => new RegExp(r).test(location.pathname) && document.readyState === "complete"
          && ((document.querySelector("h1") || {}).textContent || "").includes(w) && !document.documentElement.hasAttribute("data-nd-doors"), [re, word], { timeout: 6000 }).then(() => true, () => false);
        await page.goBack().catch(() => {});
        if (!(await settled("/dashboard/\\d+$", ""))) problems.push(`[phone/menu] Back did not show the home page (${page.url()})`);
        await page.goForward().catch(() => {});
        if (!(await settled("/debtors$", "חייבים"))) problems.push(`[phone/menu] Forward did not return to the page (${page.url()})`);
      }
      if (spec.role !== "owner" && (sizeName === "wide-night" || sizeName === "phone") && !pagesOnly.length) {
        // History: ride the panel through every floor, then Back through all of them and Forward again.
        // Every stop must be the right page, with no console error (a CSP violation is one), and the
        // browser must hold nothing of the pages (HTMX keeps no history cache; only where the page was scrolled to).
        where = "history";
        await page.goto(BASE + home, { waitUntil: "networkidle" });
        const wide = run.viewport.width > 760;
        const floors = await page.$$eval(".nd-all a.nd-fb", (els) => els.map((a) => a.getAttribute("href")));
        const visited = [home];
        const at = (target) => page.waitForFunction((t) => location.pathname === t && document.readyState === "complete" && !!document.querySelector("h1")
          && !document.documentElement.hasAttribute("data-nd-doors"), target, { timeout: 8000 }).then(() => true, () => false);
        for (const href of floors.slice(1)) {
          if (href === "/admin" || href === "/owner" || href === "/dashboard") continue;      // these leave the section
          if (!wide && !(await page.isVisible(`.nd-quick a[href="${href}"]`))) await page.click("[data-nd-more]");
          await page.click(wide ? `.nd-all a[href="${href}"]` : `.nd-quick a[href="${href}"]:visible, .nd-all a[href="${href}"]:visible`);
          if (!(await at(href))) { problems.push(`[${sizeName}/history] the panel did not reach ${href} (at ${page.url()})`); break; }
          visited.push(href);
        }
        for (let i = visited.length - 2; i >= 0; i--) {
          await page.goBack().catch(() => {});
          if (!(await at(visited[i]))) { problems.push(`[${sizeName}/history] Back did not show ${visited[i]} (at ${page.url()})`); break; }
        }
        await page.goForward().catch(() => {});
        if (visited.length > 1 && !(await at(visited[1]))) problems.push(`[${sizeName}/history] Forward did not show ${visited[1]} (at ${page.url()})`);
        const kept = await page.evaluate(() => ({ local: Object.keys(localStorage), session: Object.keys(sessionStorage).map((k) => `${k}=${sessionStorage.getItem(k).length}`) }));
        const stray = kept.local.filter((k) => k !== "nd-theme").concat(kept.session.filter((k) => /htmx/i.test(k) || +k.split("=").pop() > 2000));
        if (stray.length) problems.push(`[${sizeName}/history] the browser was left holding: ${stray.join(", ")}`);
      }
      if (spec.role === "committee" && sizeName === "wide-day" && !pagesOnly.length) {    // a panel button after the session has expired
        where = "expired";
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
        const cookies = await context.cookies();
        await context.clearCookies();
        await page.click("nav a[href$='/tickets']:visible");
        const signIn = await page.waitForSelector("#phone", { timeout: 5000 }).catch(() => null);  // the server's own sign-in page
        if (!signIn) problems.push("[wide/expired] a panel button did nothing after the session expired");
        if (await page.evaluate(() => document.documentElement.hasAttribute("data-nd-doors"))) problems.push("[wide/expired] the doors stayed shut");
        const expired = (p) => p.includes("/expired]") && (p.includes("401") || p.includes("htmx:"));
        problems.splice(0, problems.length, ...problems.filter((p) => !expired(p)));
        await context.addCookies(cookies);
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
      }
      where = "logout";
      await page.goto(BASE + home, { waitUntil: "networkidle" });
      await Promise.all([page.waitForURL(/\/login/), page.click("form[action='/logout'] button")]);
      if (spec.role === "committee" && !pagesOnly.length) {
        // the sign-in page carries no shell, and must still honour the user's day/night choice
        where = "login";
        await page.waitForLoadState("networkidle");
        const theme = await page.evaluate(() => document.documentElement.getAttribute("data-theme"));
        if (theme !== run.theme) problems.push(`[${sizeName}/login] theme is "${theme}", the user chose "${run.theme}"`);
        await shoot("login");
      }
      where = "after-logout";                       // the 401 below is the expected answer, not a problem
      const after = await page.goto(BASE + home);
      const expected = (p) => p.includes("/after-logout]") && (p.includes("HTTP 401") || p.includes("status of 401"));
      problems.splice(0, problems.length, ...problems.filter((p) => !expected(p)));
      if (after.status() !== 401) problems.push(`[${sizeName}/after-logout] the old session still works (${after.status()})`);
      if (spec.role === "committee" && !pagesOnly.length) await shoot("error-401");
      await context.close();
    }
  }
  await browser.close();
  console.log(`${shots.length} screenshots in ${OUT}`);
  if (problems.length) { console.log("PROBLEMS:\n" + problems.join("\n")); process.exit(1); }
  console.log("OK: no console errors, no failed or external requests, no horizontal overflow, every control labelled, nothing under the panel.");
})().catch((err) => { console.error(err); process.exit(1); });
