// Browser check of the master-data screens (package 9). Logs in with the one-time code from the
// mock outbox, walks the new screens at phone width and at desktop width, and at desktop width
// also DOES the main flows through the real forms: create a building, load the Excel file, add a
// committee member, take the building live, swap a tenant, change a monthly fee, add a vendor and
// put him on call, add and pause a recurring task, record an offboarding notice.
// Fails on console errors, page errors, failed or external requests, an unexpected HTTP error,
// horizontal overflow, a page without <h1> and a form control without a label.
//
//   Run against a THROW-AWAY database (the flows write):
//     export DATABASE_URL=sqlite:////tmp/wp9/app.db VAR_DIR=/tmp/wp9/var FILES_DIR=/tmp/wp9/files
//     .venv/bin/python -m alembic upgrade head && .venv/bin/python scripts/seed_demo.py && .venv/bin/python scripts/seed_dashboard_demo.py
//     .venv/bin/python -m uvicorn app.main:app --port 8009 &
//     NODE_PATH=$(npm root -g) node scripts/browser_check_wp9.cjs http://127.0.0.1:8009 /tmp/wp9/var/outbox.jsonl var/screenshots/wp9 building.xlsx
//
// Uses the Playwright that is installed for Node, like scripts/browser_check.cjs.
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const BASE = process.argv[2] || "http://127.0.0.1:8009";
const OUTBOX = process.argv[3] || "var/outbox.jsonl";
const OUT = process.argv[4] || "var/screenshots/wp9";
const XLSX = process.argv[5] || "";
const SIZES = { desktop: { width: 1280, height: 900 }, phone: { width: 375, height: 812 } };
const ADMIN = "050-0000001", CHAIR = "050-1234567", MEMBER = "050-1234520";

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
  const state = {};                      // ids created by the desktop flows, reused at phone width

  for (const [sizeName, viewport] of Object.entries(SIZES)) {
    const session = async (phone, work) => {
      const context = await browser.newContext({ viewport, locale: "he-IL" });
      const page = await context.newPage();
      let where = "login";
      let expected = 0;                  // an HTTP status that the next step produces on purpose
      page.on("console", (msg) => { if (msg.type() === "error" && !(expected && msg.text().includes(String(expected)))) problems.push(`[${sizeName}/${where}] console: ${msg.text()}`); });
      page.on("pageerror", (err) => problems.push(`[${sizeName}/${where}] page error: ${err.message}`));
      page.on("requestfailed", (req) => problems.push(`[${sizeName}/${where}] request failed: ${req.url()}`));
      page.on("request", (req) => { if (!req.url().startsWith(BASE) && !req.url().startsWith("data:")) problems.push(`[${sizeName}/${where}] external request: ${req.url()}`); });
      page.on("response", (res) => { if (res.status() >= 400 && res.status() !== expected) problems.push(`[${sizeName}/${where}] HTTP ${res.status()}: ${res.url()}`); });
      await page.goto(`${BASE}/login`);
      await page.fill("#phone", phone);
      await Promise.all([page.waitForLoadState("networkidle"), page.click("button[type=submit]")]);
      await page.fill("#code", lastCode());
      await Promise.all([page.waitForURL((url) => !url.pathname.startsWith("/login")), page.click("button[type=submit]")]);

      const check = async (name) => {
        where = name;
        await page.waitForLoadState("networkidle");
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
      };
      const open = async (name, target) => { where = name; await page.goto(BASE + target, { waitUntil: "networkidle" }); await check(name); };
      const submit = async (selector) => { await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click(selector)]); };
      const notice = async (kind, needle) => {
        const text = ((await page.textContent(`main .notice.${kind}`).catch(() => "")) || "").trim();
        if (!text.includes(needle)) problems.push(`[${sizeName}/${where}] expected a "${kind}" message with "${needle}", got: ${text.slice(0, 160) || "(none)"}`);
      };
      await work({ page, open, check, submit, notice, expect: (status) => { expected = status; }, at: (name) => { where = name; } });
      await context.close();
    };

    // ------------------------------------------------------------------ the owner ----
    await session(ADMIN, async ({ page, open, check, submit, notice, expect, at }) => {
      await open("admin-buildings", "/admin");
      await open("building-new", "/admin/buildings/new");
      if (sizeName === "desktop") {
        // a refused form comes back with what was typed and a Hebrew reason
        at("building-new-error");
        await page.fill("#b-name", "האלון 5"); await page.fill("#b-address", "האלון 5"); await page.fill("#b-city", "כפר סבא");
        await page.fill("#b-instant", "5000");
        expect(422); await submit("main form[action='/admin/buildings/new'] button[type=submit]"); expect(0);
        await notice("bad", "אינה יכולה להיות גבוהה");
        await check("building-new-error");
        await page.fill("#b-instant", "500"); await page.fill("#b-gush", "7601"); await page.fill("#b-helka", "33");
        await page.fill("#b-bank", "בנק לדוגמה"); await page.fill("#b-account", "445566"); await page.fill("#b-n1", "03-5550199");
        await submit("main form[action='/admin/buildings/new'] button[type=submit]");
        state.building = (/\/admin\/buildings\/(\d+)/.exec(page.url()) || [])[1];
        if (!state.building) { problems.push("the new building was not created"); return; }
        await notice("good", "הבניין נוצר");
        await check("building-created-empty");
        if (XLSX) {
          at("building-import");
          await page.setInputFiles("#imp", XLSX);
          await submit(`form[action='/admin/buildings/${state.building}/import-file'] button`);
          await notice("good", "הקובץ נקלט");
          await check("building-imported-units");
        }
        // going live is blocked until somebody may approve
        await open("activate-blocked", `/admin/buildings/${state.building}/activate`);
        if (await page.$("form[action$='/activate'] button")) problems.push("activation is offered without an approver");
        await open("committee-empty", `/admin/buildings/${state.building}/committee`);
        await page.selectOption("#c-person", { index: 1 }); await page.selectOption("#c-role", "chair");
        await submit(`form[action='/admin/buildings/${state.building}/committee'] button`);
        await notice("good", "נוסף/ה לנציגות");
        await check("committee-one-member");
        // the only approver cannot be removed
        at("committee-last-approver");
        await page.click("details.sub summary"); await page.check("details.sub input[name=confirm]");
        await submit("details.sub button.danger");
        await notice("bad", "אי אפשר להשאיר את הבניין בלי חבר נציגות שרשאי לאשר");
        await check("committee-last-approver-blocked");
        await open("activate-ready", `/admin/buildings/${state.building}/activate`);
        await page.check("#confirm");
        await submit(`form[action='/admin/buildings/${state.building}/activate'] button`);
        await notice("good", "הבניין פעיל");
        await check("activated-overview");
      }
      const b = state.building || "1";
      await open("building-details", `/admin/buildings/${b}`);
      await open("committee", "/admin/buildings/1/committee");
      await open("building-vendors", "/admin/buildings/1/vendors");
      await open("activate-already-active", "/admin/buildings/1/activate");
      await open("offboarding-confirm", `/admin/buildings/${b}/offboarding`);
      await open("vendors-list", "/admin/vendors");
      await open("vendor-new", "/admin/vendors/new");
      await open("vendor-card", "/admin/vendors/1");
      await open("setup-hub-admin", "/dashboard/1/setup");
      await open("setup-units-admin", "/dashboard/1/setup/units");
      await open("setup-unit-admin", "/dashboard/1/setup/units/4");
      if (sizeName === "desktop") {
        // a vendor, linked to the demo building and put first on call
        at("vendor-create");
        await page.goto(`${BASE}/admin/vendors/new`, { waitUntil: "networkidle" });
        await page.fill("#v-name", "מנעולן הלילה"); await page.selectOption("#v-trade", "locksmith"); await page.fill("#v-phone", "052-7770001");
        await page.fill("#v-ins", "2031-12-31"); await page.check("#v-shabbat");
        await submit("form[action='/admin/vendors/new'] button");
        await notice("good", "הספק נוסף");
        state.vendor = (/\/admin\/vendors\/(\d+)/.exec(page.url()) || [])[1];
        await page.goto(`${BASE}/admin/buildings/1/vendors`, { waitUntil: "networkidle" });
        await page.click("details.more summary");
        await page.selectOption("#nv-vendor", state.vendor); await page.check("#nv-oc"); await page.fill("#nv-pr", "1");
        await submit("form[action='/admin/buildings/1/vendors'] button");
        await notice("good", "שויך לבניין");
        await check("building-vendors-on-call-added");
        // offboarding of the building created above: the confirmation step, then the notice
        at("offboarding-notice");
        await page.goto(`${BASE}/admin/buildings/${state.building}/offboarding`, { waitUntil: "networkidle" });
        await submit("form[action$='/offboarding/notice'] button").catch(() => {});      // the browser stops it: the box is not ticked
        if ((await page.textContent("h1")).includes("סיום התקשרות") && await page.$("form[action$='/offboarding/notice']")) {
          await page.fill("#next", "רותי מהנציגות, 050-7654321"); await page.check("#confirm");
          await submit("form[action$='/offboarding/notice'] button");
          await notice("good", "הודעת הסיום נרשמה");
          await check("offboarding-notice-recorded");
        } else problems.push("the offboarding notice went through without the confirmation");
        // a malformed form: a Hebrew page, not JSON
        at("error-422");
        expect(422);
        await page.goto(`${BASE}/dashboard/1/setup/units?page=abc`, { waitUntil: "networkidle" });
        expect(0);
        if (!(await page.textContent("body")).includes("אחד השדות בטופס חסר או שאינו תקין")) problems.push("the 422 page is not the Hebrew page");
        await page.screenshot({ path: path.join(OUT, `error-422-${sizeName}.png`), fullPage: true });
      }
    });

    // ------------------------------------------------------------- the committee ----
    await session(CHAIR, async ({ page, open, check, submit, notice }) => {
      await open("setup-hub-committee", "/dashboard/1/setup");
      if (await page.$("main a[href^='/admin/']")) problems.push("the committee hub links to an admin screen");
      await open("setup-units", "/dashboard/1/setup/units");
      await open("setup-unit", "/dashboard/1/setup/units/4");
      await open("setup-people", "/dashboard/1/setup/people");
      await open("setup-person-locked", "/dashboard/1/setup/people/1");
      await open("setup-tasks", "/dashboard/1/setup/tasks");
      await open("billing-paged", "/dashboard/1/billing");
      if (sizeName === "desktop") {
        // tenant swap on unit 4 (the demo tenant pays)
        await page.goto(`${BASE}/dashboard/1/setup/units/4`, { waitUntil: "networkidle" });
        const swap = "form[action$='/tenant-swap']";
        if (!(await page.isVisible(`${swap} button`))) await page.click("details.more:has(form[action$='/tenant-swap']) summary");
        await page.fill("#sw-name", "מאיה כהן"); await page.fill("#sw-phone", "054-6000123");
        await submit(`${swap} button`);
        await notice("good", "מאיה כהן");
        await check("setup-unit-after-swap");
        // monthly fee: the chair may approve, so the form is there
        await page.fill("#fee", "385"); await page.fill("#fee-reason", "החלטת אסיפה");
        await submit("form[action$='/fee'] button");
        await notice("good", "חיובים קודמים לא שונו");
        await check("setup-unit-after-fee-change");
        // a phone change of a resident
        const person = await page.getAttribute("main a[href*='/setup/people/']", "href");
        await page.goto(BASE + person, { waitUntil: "networkidle" });
        if (await page.$("#p-phone")) {
          await page.fill("#p-phone", "050 999-88 77");
          await submit("form[action*='/setup/people/'] button");
          await notice("good", "מספר הטלפון הוחלף");
          await check("setup-person-phone-changed");
        }
        // a recurring task: add, pause
        await page.goto(`${BASE}/dashboard/1/setup/tasks`, { waitUntil: "networkidle" });
        await page.click("details.more summary");
        await page.fill("#new-title", "ניקוי מרזבים"); await page.selectOption("#new-freq", "YEARLY");
        await submit("form[action='/dashboard/1/setup/tasks'] button");
        await notice("good", "נוספה");
        await submit("section.card:last-of-type form[action$='/pause'] button");
        await notice("good", "הושהתה");
        await check("setup-tasks-paused");
      }
    });

    // ------------------------------------ a committee member who may not approve ----
    await session(MEMBER, async ({ page, open }) => {
      await open("setup-unit-member-no-fee", "/dashboard/1/setup/units/5");
      if (await page.$("form[action$='/fee']")) problems.push("a member without the approval right sees the fee form");
      if (await page.$("form[action$='/deactivate']")) problems.push("a committee member sees the deactivation form");
    });
  }
  await browser.close();
  console.log(`${shots.length} screenshots in ${OUT}`);
  if (problems.length) { console.log("PROBLEMS:\n" + problems.join("\n")); process.exit(1); }
  console.log("OK: no console errors, no failed or external requests, no unexpected HTTP errors, no horizontal overflow, every control labelled, every flow gave its message.");
})().catch((err) => { console.error(err); process.exit(1); });
