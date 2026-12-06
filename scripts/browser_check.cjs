// Browser check of the dashboard (package 6): logs in with the one-time code from the mock
// outbox, opens every main screen at phone width and at desktop width, fails on console
// errors, page errors, failed or external requests and horizontal overflow, and saves a
// screenshot of each screen.
//
//   make seed && make run            (in another terminal)
//   NODE_PATH=$(npm root -g) node scripts/browser_check.cjs [base-url] [outbox.jsonl] [output-dir]
//
// Uses the Playwright that is installed for Node (the Python package is not in the project venv).
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const BASE = process.argv[2] || "http://127.0.0.1:8000";
const OUTBOX = process.argv[3] || "var/outbox.jsonl";
const OUT = process.argv[4] || "var/screenshots/wp6";
const SIZES = { phone: { width: 375, height: 812 }, desktop: { width: 1280, height: 900 } };

const ROLES = [
  { role: "committee", phone: "050-1234567", pages: (b) => [
      ["overview", `/dashboard/${b}`], ["units", `/dashboard/${b}/units`], ["unit-statement", `/dashboard/${b}/units/7`],
      ["billing", `/dashboard/${b}/billing`], ["debtors", `/dashboard/${b}/debtors`], ["tickets", `/dashboard/${b}/tickets`],
      ["ticket-quotes", `/dashboard/${b}/tickets/5`], ["ticket-own-unit", `/dashboard/${b}/tickets/6`],
      ["expenses", `/dashboard/${b}/expenses`], ["payment-batches", `/dashboard/${b}/payment-batches`],
      ["bank", `/dashboard/${b}/bank`], ["vendors", `/dashboard/${b}/vendors`], ["documents", `/dashboard/${b}/documents`],
      ["reports", `/dashboard/${b}/reports`], ["export", `/dashboard/${b}/export`]] },
  { role: "admin", phone: "050-0000001", pages: () => [
      ["admin-buildings", "/admin"], ["admin-handoff", "/admin/handoff"], ["admin-conversation", "HANDOFF"],
      ["admin-reports", "/admin/reports"], ["admin-jobs", "/admin/jobs"], ["admin-leads", "/admin/leads"],
      ["admin-vendors", "/admin/vendors"], ["admin-costs", "/admin/costs"], ["admin-users", "/admin/users"]] },
  { role: "owner", phone: "050-1234517", pages: () => [["owner-home", "/owner"], ["owner-statement", "OWNER_UNIT"]] },
];

function lastCode() {
  const lines = fs.readFileSync(OUTBOX, "utf8").trim().split("\n");
  for (let i = lines.length - 1; i >= 0; i--) {
    const match = /קוד הכניסה[^\d]*(\d{6})/.exec(lines[i]);
    if (match) return match[1];
  }
  throw new Error("no login code in the outbox");
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const problems = [];
  const shots = [];
  for (const [sizeName, viewport] of Object.entries(SIZES)) {
    for (const spec of ROLES) {
      const context = await browser.newContext({ viewport, locale: "he-IL" });
      const page = await context.newPage();
      let where = "login";
      page.on("console", (msg) => { if (msg.type() === "error") problems.push(`[${sizeName}/${where}] console: ${msg.text()}`); });
      page.on("pageerror", (err) => problems.push(`[${sizeName}/${where}] page error: ${err.message}`));
      page.on("requestfailed", (req) => problems.push(`[${sizeName}/${where}] request failed: ${req.url()}`));
      page.on("request", (req) => { if (!req.url().startsWith(BASE) && !req.url().startsWith("data:")) problems.push(`[${sizeName}/${where}] external request: ${req.url()}`); });
      page.on("response", (res) => { if (res.status() >= 400) problems.push(`[${sizeName}/${where}] HTTP ${res.status()}: ${res.url()}`); });

      await page.goto(`${BASE}/login`);
      if (spec.role === "committee") {
        const file = path.join(OUT, `login-${sizeName}.png`);
        await page.screenshot({ path: file, fullPage: true });
        shots.push(file);
      }
      await page.fill("#phone", spec.phone);
      await Promise.all([page.waitForLoadState("networkidle"), page.click("button[type=submit]")]);
      await page.fill("#code", lastCode());
      await Promise.all([page.waitForURL((url) => !url.pathname.startsWith("/login")), page.click("button[type=submit]")]);
      const home = new URL(page.url()).pathname;
      const building = (/\/dashboard\/(\d+)/.exec(home) || [])[1] || "1";

      for (let [name, target] of spec.pages(building)) {
        where = name;
        if (target === "HANDOFF" || target === "OWNER_UNIT") {
          const link = await page.$(target === "HANDOFF" ? "main a[href^='/admin/handoff/']" : "main a[href^='/owner/units/']");
          if (!link) { problems.push(`[${sizeName}/${name}] no link to open`); continue; }
          target = await link.getAttribute("href");
        }
        await page.goto(BASE + target, { waitUntil: "networkidle" });
        const facts = await page.evaluate(() => ({
          lang: document.documentElement.lang, dir: document.documentElement.dir,
          overflow: document.documentElement.scrollWidth - window.innerWidth,
          h1: (document.querySelector("h1") || {}).textContent || "",
          unlabeled: [...document.querySelectorAll("input:not([type=hidden]), select, textarea")].filter((el) => !el.labels || !el.labels.length).filter((el) => !el.getAttribute("aria-label")).length,
        }));
        if (facts.lang !== "he" || facts.dir !== "rtl") problems.push(`[${sizeName}/${name}] lang/dir: ${facts.lang}/${facts.dir}`);
        if (facts.overflow > 1) problems.push(`[${sizeName}/${name}] horizontal overflow of ${facts.overflow}px`);
        if (!facts.h1.trim()) problems.push(`[${sizeName}/${name}] no h1`);
        if (facts.unlabeled) problems.push(`[${sizeName}/${name}] ${facts.unlabeled} form controls without a label`);
        const file = path.join(OUT, `${name}-${sizeName}.png`);
        await page.screenshot({ path: file, fullPage: true });
        shots.push(file);
      }
      if (spec.role === "committee" && sizeName === "phone") {      // the button panel on a phone, reached with the keyboard
        where = "menu";
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
        await page.focus("nav a[href$='/debtors']");
        if (!(await page.isVisible("nav a[href$='/debtors']"))) problems.push("[phone/menu] the panel button cannot be reached");
        const file = path.join(OUT, `menu-open-${sizeName}.png`);
        await page.screenshot({ path: file, fullPage: false });
        shots.push(file);
        await Promise.all([page.waitForURL(/\/debtors$/), page.keyboard.press("Enter")]);     // htmx-boosted navigation
        await page.waitForFunction(() => !document.documentElement.hasAttribute("data-nd-doors"));
        if (!(await page.textContent("h1")).includes("חייבים")) problems.push("[phone/menu] menu navigation failed");
        // the swap must leave the keyboard at the top of the new content and name the page for screen readers
        await page.waitForFunction(() => (document.querySelector("[data-nd-live]") || {}).textContent, null, { timeout: 2000 }).catch(() => {});
        const landed = await page.evaluate(() => ({ focus: (document.activeElement || {}).id, said: (document.querySelector("[data-nd-live]") || {}).textContent || "" }));
        if (landed.focus !== "main") problems.push(`[phone/menu] after the panel navigation the focus is on "${landed.focus}", not on the content`);
        if (!landed.said.includes("חייבים")) problems.push(`[phone/menu] the new page was not announced ("${landed.said}")`);
      }
      if (spec.role === "committee" && sizeName === "desktop") {    // a panel button after the session has expired
        where = "expired";
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
        const cookies = await context.cookies();
        await context.clearCookies();
        await page.click("nav a[href$='/tickets']");
        const signIn = await page.waitForSelector("#phone", { timeout: 5000 }).catch(() => null);  // the server's own sign-in page
        if (!signIn) problems.push("[desktop/expired] a panel button did nothing after the session expired");
        if (await page.evaluate(() => document.documentElement.hasAttribute("data-nd-doors"))) problems.push("[desktop/expired] the doors stayed shut");
        const expired = (p) => p.includes("/expired]") && (p.includes("401") || p.includes("htmx:"));
        problems.splice(0, problems.length, ...problems.filter((p) => !expired(p)));
        await context.addCookies(cookies);
        await page.goto(`${BASE}/dashboard/${building}`, { waitUntil: "networkidle" });
      }
      where = "logout";
      await Promise.all([page.waitForURL(/\/login/), page.click("form[action='/logout'] button")]);
      where = "after-logout";                       // the 401 below is the expected answer, not a problem
      const after = await page.goto(BASE + home);
      const expected = (p) => p.includes("/after-logout]") && (p.includes("HTTP 401") || p.includes("status of 401"));
      problems.splice(0, problems.length, ...problems.filter((p) => !expected(p)));
      if (after.status() !== 401) problems.push(`[${sizeName}/after-logout] the old session still works (${after.status()})`);
      await context.close();
    }
  }
  await browser.close();
  console.log(`${shots.length} screenshots in ${OUT}`);
  if (problems.length) { console.log("PROBLEMS:\n" + problems.join("\n")); process.exit(1); }
  console.log("OK: no console errors, no failed or external requests, no horizontal overflow, every control labelled.");
})().catch((err) => { console.error(err); process.exit(1); });
