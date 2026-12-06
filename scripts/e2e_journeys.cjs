// End-to-end run of the main journeys in a real browser, on a freshly seeded database with mock
// providers (never a real outside service). Started by scripts/e2e.sh, once per screen size:
//
//   node scripts/e2e_journeys.cjs <base-url> <outbox.jsonl> <output-dir> <desktop|phone>
//
// Every step is done the way a person does it: the pad or drawer that holds a form is opened by
// clicking it, fields are typed into, the form's own button is clicked. The run fails on a console
// error (a CSP violation is one), a page error, a failed request, an unexpected HTTP error or
// horizontal page scroll.
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const [BASE = "http://127.0.0.1:8011", OUTBOX = "var/outbox.jsonl", OUT = "var/screenshots/e2e", SIZE = "desktop"] = process.argv.slice(2);
const VIEWPORT = SIZE === "phone" ? { width: 400, height: 800 } : { width: 1440, height: 900 };
const CHAIR = "050-1234567", TREASURER = "050-1234514", ADMIN = "050-0000001", OWNER = "050-1234517";
const problems = [];
const done = [];
let where = "start";

function lastCode() {
  const lines = fs.readFileSync(OUTBOX, "utf8").trim().split("\n");
  for (let i = lines.length - 1; i >= 0; i--) {
    const match = /קוד הכניסה[^\d]*(\d{6})/.exec(lines[i]);
    if (match) return match[1];
  }
  throw new Error("no login code in the outbox");
}
const iso = (d) => d.toISOString().slice(0, 10);
const dmy = (d) => `${String(d.getDate()).padStart(2, "0")}/${String(d.getMonth() + 1).padStart(2, "0")}/${d.getFullYear()}`;
function fail(text) { problems.push(`[${SIZE}/${where}] ${text}`); }
function expect(ok, text) { if (!ok) fail(text); return ok; }

async function person(browser, phone) {
  const context = await browser.newContext({ viewport: VIEWPORT, locale: "he-IL", acceptDownloads: true });
  const page = await context.newPage();
  page.on("console", (msg) => { if (msg.type() === "error" && !page.__expectError) fail(`console: ${msg.text()}`); });
  page.on("pageerror", (err) => fail(`page error: ${err.message}`));
  page.on("requestfailed", (req) => { if (!/ERR_ABORTED/.test((req.failure() || {}).errorText || "")) fail(`request failed: ${req.url()}`); });
  page.on("request", (req) => { if (!req.url().startsWith(BASE) && !/^(data|blob):/.test(req.url())) fail(`external request: ${req.url()}`); });
  page.on("response", (res) => { if (res.status() >= 400 && !page.__expectError) fail(`HTTP ${res.status()}: ${res.url()}`); });
  await page.goto(`${BASE}/login`);
  await page.fill("#phone", phone);
  await Promise.all([page.waitForLoadState("networkidle"), page.click("button[type=submit]")]);
  await page.fill("#code", lastCode());
  await Promise.all([page.waitForURL((url) => !url.pathname.startsWith("/login")), page.click("button[type=submit]")]);
  return { context, page };
}

// The page has settled: loaded, the doors are out of the way, and it does not scroll sideways.
async function settled(page, name) {
  await page.waitForLoadState("networkidle");
  await page.waitForFunction(() => document.readyState === "complete" && !document.documentElement.hasAttribute("data-nd-doors"), null, { timeout: 8000 }).catch(() => fail(`${name}: the doors stayed shut`));
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  if (overflow > 1) fail(`${name}: horizontal overflow of ${overflow}px`);
  if (name) await page.screenshot({ path: path.join(OUT, `${SIZE}-${String(done.length + 1).padStart(2, "0")}-${name}.png`), fullPage: false });
}
async function open(page, url, name) { await page.goto(BASE + url); await settled(page, name); }

// Bring a form into view the way a person would: open whatever closed drawers hold it.
async function reveal(page, form) {
  for (let round = 0; round < 6; round++) {
    const state = await form.evaluate((el) => {
      const visible = (n) => { const r = n.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(n).visibility !== "hidden"; };
      const shut = [];
      for (let n = el.parentElement; n; n = n.parentElement) if (n.tagName === "DETAILS" && !n.open) shut.push(n);
      if (shut.length) { shut[shut.length - 1].setAttribute("data-e2e-open", "1"); return "details"; }
      if (visible(el)) return "ok";
      for (let n = el; n; n = n.parentElement) {
        if (!n.id) continue;
        const opener = document.querySelector(`[aria-controls="${n.id}"], a[href="#${n.id}"], [data-target="${n.id}"], [data-open="${n.id}"]`);
        if (opener && visible(opener)) { opener.setAttribute("data-e2e-open", "1"); return "opener"; }
      }
      return "hidden";
    });
    if (state === "ok") return true;
    if (state === "hidden") return false;
    const target = page.locator(state === "details" ? "details[data-e2e-open] > summary" : "[data-e2e-open]").first();
    await target.scrollIntoViewIfNeeded();
    await target.click();
    await page.evaluate(() => document.querySelectorAll("[data-e2e-open]").forEach((n) => n.removeAttribute("data-e2e-open")));
    await page.waitForTimeout(350);
  }
  return false;
}

// Fill a form (found by the end of its action) and press its own button. Returns false when the form is not on the page.
async function submit(page, action, fields = {}, { nth = 0, name = "", within = "" } = {}) {
  const form = page.locator(`${within} form[action$="${action}"]`).nth(nth);
  if (!(await form.count())) { fail(`no form "${action}" on ${page.url()}`); return false; }
  if (!(await reveal(page, form))) { fail(`the form "${action}" cannot be brought into view on ${page.url()}`); return false; }
  for (const [field, value] of Object.entries(fields)) {
    const input = form.locator(`[name="${field}"]:not([type=hidden])`).first();
    if (!(await input.count())) { fail(`the form "${action}" has no field "${field}"`); continue; }
    const kind = await input.evaluate((el) => (el.tagName === "SELECT" ? "select" : (el.type || "text")));
    if (kind === "select") await input.selectOption(value);
    else if (kind === "checkbox") { if (value) await input.check({ force: !(await input.isVisible()) }); else await input.uncheck(); }
    else if (kind === "radio") await form.locator(`[name="${field}"][value="${value}"]`).check({ force: true });
    else if (kind === "file") await input.setInputFiles(value);
    else await input.fill(String(value));
  }
  const button = form.locator("button[type=submit], button:not([type]), input[type=submit]").first();
  await button.scrollIntoViewIfNeeded();
  await Promise.all([page.waitForLoadState("load"), button.click()]);
  await settled(page, name);
  return true;
}
const text = (page) => page.evaluate(() => document.querySelector("main").innerText);
const flash = (page) => page.evaluate(() => [...document.querySelectorAll(".nd-notes .notice, [role=alert], [role=status]")].map((n) => n.innerText.trim()).filter(Boolean).join(" | "));
async function step(name, run) {
  where = name;
  const before = problems.length;
  try { await run(); } catch (err) { fail(`stopped: ${String(err.message || err).split("\n")[0]}`); }
  done.push(`${problems.length === before ? "ok  " : "FAIL"} ${name}`);
}
async function download(page, link) {
  const [file] = await Promise.all([page.waitForEvent("download", { timeout: 15000 }), link.click()]);
  const saved = path.join(OUT, `${SIZE}-${file.suggestedFilename()}`);
  await file.saveAs(saved);
  return { saved, head: fs.readFileSync(saved).subarray(0, 5).toString("latin1"), size: fs.statSync(saved).size };
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const today = new Date();
  const lastOfPrev = new Date(today.getFullYear(), today.getMonth(), 0);

  const chair = await person(browser, CHAIR);
  const page = chair.page;
  const B = new URL(page.url()).pathname;                       // /dashboard/<id>
  const treasurer = await person(browser, TREASURER);

  await step("sign in", async () => {
    await settled(page, "home");
    expect(/^\/dashboard\/\d+$/.test(B), `the chair landed on ${B}`);
    expect((await page.textContent("h1")).trim().length > 0, "the home page has no heading");
  });

  await step("home: take a key and arrive at its page", async () => {
    // a key is taken off its hook (its card comes up with what waits there), then the card's button enters
    const key = page.locator(`.nd-home a.bunch[href="${B}/tickets"]`).first();
    if (!expect(await key.count(), "no key to the tickets page in the cabinet")) return;
    await key.scrollIntoViewIfNeeded();
    await key.click();
    const enter = page.locator(`.nd-home .crd a.go[href="${B}/tickets"]:visible`).first();
    await enter.waitFor({ state: "visible", timeout: 5000 });
    await page.screenshot({ path: path.join(OUT, `${SIZE}-01b-key-card.png`) });
    await Promise.all([page.waitForURL(/\/tickets$/), enter.click()]);
    await settled(page, "key-to-tickets");
    expect((await page.textContent("h1")).includes("קריאות"), "the key did not lead to the tickets page");
  });

  await step("bank: upload a statement and match a line", async () => {
    const csv = path.join(OUT, `${SIZE}-statement.csv`);
    fs.writeFileSync(csv, "﻿תאריך,תיאור,אסמכתא,זכות,חובה\n" +
      `${dmy(lastOfPrev)},הפקדה במזומן בסניף,E2E-${SIZE}-1,350.00,\n` +
      `${dmy(today)},עמלת ניהול חשבון,E2E-${SIZE}-2,,12.90\n`, "utf8");
    await open(page, `${B}/bank`, "bank");
    await submit(page, "/bank/upload", { file: csv }, { name: "bank-uploaded" });
    const said = await flash(page);
    expect(/נקלט|הועל|תנועות|שורות/.test(said), `after the upload the page said: "${said}"`);
    const match = page.locator('form[action$="/match-unit"]');
    if (!expect(await match.count(), "no line waits to be matched to a unit after the upload")) return;
    const unit = await match.first().locator('select[name="unit_id"] option').nth(3).getAttribute("value");
    await submit(page, "/match-unit", { unit_id: unit }, { name: "bank-matched" });
    expect(/שויכ|נרשם|זוה/.test(await flash(page)), `after matching the page said: "${await flash(page)}"`);
    const ignore = page.locator('form[action$="/ignore"]');
    if (await ignore.count()) {
      await submit(page, "/ignore", { reason: "עמלת בנק, לא שייכת לספרי הבניין" }, { name: "bank-ignored" });
      expect(!(await page.locator('form[action$="/ignore"]').count()) || /סומנ|לא שייכ/.test(await flash(page)), `after marking a line the page said: "${await flash(page)}"`);
    }
  });

  await step("unit: record a payment", async () => {
    await open(page, `${B}/units`, "units");
    const link = page.locator(`.nd-units a[href^="${B}/units/"]`).first();
    const href = await link.getAttribute("href");
    await open(page, href, "unit");
    const unitId = href.split("/").pop();
    const form = page.locator('form[action$="/billing/payments"]');
    if (await form.count()) {
      await submit(page, "/billing/payments", { amount: "123.45", method: "cash_reported" }, { name: "unit-payment" });
    } else {
      await open(page, `${B}/billing`, "billing");
      await submit(page, "/billing/payments", { unit_id: unitId, amount: "123.45", method: "cash_reported" }, { name: "billing-payment" });
    }
    expect(/נרשם|התקבל|קבלה/.test(await flash(page)), `after the payment the page said: "${await flash(page)}"`);
    await open(page, href, "unit-after-payment");
    expect((await text(page)).includes("123.45"), "the payment does not appear in the unit's ledger");
  });

  await step("tickets: open a ticket, approve a quote", async () => {
    await open(page, `${B}/tickets`, "tickets");
    const category = await page.locator('form[action$="/tickets"] select[name="category"] option:not([value=""])').first().getAttribute("value");
    await submit(page, "/tickets", { category, description: `נורה שרופה בחדר המדרגות, קומה 2 (${SIZE})`, location: "חדר מדרגות" }, { name: "ticket-opened" });
    expect(/נפתח|קריאה/.test(await flash(page)) || /\/tickets\/\d+$/.test(page.url()), `after opening a ticket the page said: "${await flash(page)}"`);
    await open(page, `${B}/tickets`, "tickets-after");
    expect((await text(page)).includes("נורה שרופה"), "the new ticket is not on the board");
    // the seeded ticket that waits for the committee with three quotes
    const waiting = await page.evaluate(async (b) => {
      for (const a of document.querySelectorAll(`a[href^="${b}/tickets/"]`)) {
        const html = await (await fetch(a.href, { headers: { Accept: "text/html" } })).text();
        if (/action="[^"]*\/approve"/.test(html)) return a.getAttribute("href");
      }
      return null;
    }, B);
    if (!expect(waiting, "no ticket with a quote to approve")) return;
    await open(page, waiting, "ticket-quotes");
    await submit(page, "/approve", { note: "מאושר" }, { name: "quote-approved" });
    expect(/אושר/.test(await flash(page)), `after approving a quote the page said: "${await flash(page)}"`);
  });

  await step("debtors: approve a warning letter", async () => {
    await open(page, `${B}/debtors`, "debtors");
    const approve = page.locator('form[action*="/debtors/letters/"][action$="/approve"]');
    if (!expect(await approve.count(), "no warning letter waits for approval")) return;
    await submit(page, "/approve", {}, { name: "letter-approved", within: ".nd-debt" });
    expect(/נשלח|בתור|לא נמסר|אושר/.test(await flash(page)), `after approving the letter the page said: "${await flash(page)}"`);
  });

  let expenseSeen = "";
  await step("expenses: record, approve, payment list, executed", async () => {
    const invoice = path.join(OUT, `${SIZE}-invoice.pdf`);
    fs.writeFileSync(invoice, "%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj 3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n");
    await open(page, `${B}/expenses`, "expenses");
    const form = page.locator('form[action$="/expenses"]').first();
    const vendor = await form.locator('select[name="vendor_id"] option:not([value=""])').first().getAttribute("value");
    expenseSeen = SIZE === "phone" ? "417.30" : "416.20";
    const category = form.locator('[name="category"]').first();
    const kind = await category.evaluate((el) => el.tagName);
    const categoryValue = kind === "SELECT" ? await category.locator('option:not([value=""])').first().getAttribute("value") : "חשמל";
    await submit(page, "/expenses", { category: categoryValue, amount: expenseSeen, vendor_id: vendor, invoice_number: `E2E-${SIZE}`, invoice_date: iso(lastOfPrev), file: invoice }, { name: "expense-recorded" });
    expect(/נרשמ|הוצאה/.test(await flash(page)), `after recording an expense the page said: "${await flash(page)}"`);
    expect((await text(page)).includes(expenseSeen), "the new expense is not in the book");
    // approval: by whoever the page offers the button to (the recorder may not approve their own)
    let approver = page;
    if (!(await page.locator('form[action*="/expenses/"][action$="/approve"]').count())) approver = treasurer.page;
    await open(approver, `${B}/expenses`, "expenses-approver");
    let guard = 0;
    while ((await approver.locator('form[action*="/expenses/"][action$="/approve"]').count()) && guard++ < 6) {
      await submit(approver, "/approve", {}, { name: `expense-approved-${guard}`, within: ".nd-rest" });
    }
    expect(guard > 0, "nobody was offered an expense to approve");
    await open(page, `${B}/payment-batches`, "batches");
    if (!(await page.locator('form[action$="/payment-batches"]').count())) { fail("no payment list can be created"); return; }
    await submit(page, "/payment-batches", {}, { name: "batch-created" });
    expect(/רשימ/.test(await flash(page)), `after creating a payment list the page said: "${await flash(page)}"`);
    let signer = page;
    if (!(await page.locator('form[action$="/executed"]').count())) { signer = treasurer.page; await open(signer, `${B}/payment-batches`, "batches-signer"); }
    if (!expect(await signer.locator('form[action$="/executed"]').count(), "nobody can mark the payment list as executed")) return;
    await submit(signer, "/executed", {}, { name: "batch-executed" });
    expect(/בוצע|שולמ/.test(await flash(signer)), `after executing the list the page said: "${await flash(signer)}"`);
  });

  await step("reports: close a month", async () => {
    await open(page, `${B}/reports`, "reports");
    const period = await page.locator('form[action$="/reports/close"] [name="period"] option').first().getAttribute("value");
    await submit(page, "/reports/close", { period }, { name: "month-closed" });
    const said = await flash(page);
    // closed, or honestly refused with the list of gaps: both are the page working
    expect(/נסגר|אי אפשר לסגור/.test(said), `after closing a month the page said: "${said}"`);
    done.push(`     (the page said: ${said.slice(0, 110)})`);
    const pdf = page.locator('.nd-rest a[href$=".pdf"]').first();
    if (await pdf.count()) { const got = await download(page, pdf); expect(got.head.startsWith("%PDF"), "the report did not download as a PDF"); }
  });

  await step("owner signs in and downloads a statement", async () => {
    const owner = await person(browser, OWNER);
    await settled(owner.page, "owner-home");
    expect(new URL(owner.page.url()).pathname === "/owner", `the owner landed on ${owner.page.url()}`);
    const unit = owner.page.locator("main a[href^='/owner/units/']").first();
    await Promise.all([owner.page.waitForURL(/\/owner\/units\/\d+$/), unit.click()]);
    await settled(owner.page, "owner-unit");
    const got = await download(owner.page, owner.page.locator("main a[href$='statement.pdf']").first());
    expect(got.head.startsWith("%PDF") && got.size > 1000, `the statement is not a PDF (${got.head}, ${got.size} bytes)`);
    owner.page.__expectError = true;
    const other = await owner.page.goto(`${BASE}${B}/units`);
    expect(other.status() === 403 || other.status() === 404, `an owner opened the committee's units page (${other.status()})`);
    await owner.context.close();
  });

  const admin = await person(browser, ADMIN);
  await step("chat: take a conversation and reply", async () => {
    await open(admin.page, "/admin/handoff", "handoff");
    const link = admin.page.locator("main a[href^='/admin/handoff/']").first();
    if (!expect(await link.count(), "no conversation waits for a person")) return;
    const href = await link.getAttribute("href");
    await open(admin.page, href, "conversation");
    if (await admin.page.locator('form[action$="/take"]').count()) await submit(admin.page, "/take", {}, { name: "conversation-taken" });
    const reply = `שלום, כאן מנהל החברה. בודקים וחוזרים אליך היום (${SIZE}).`;
    await submit(admin.page, "/reply", { text: reply }, { name: "conversation-replied" });
    expect((await text(admin.page)).includes("בודקים וחוזרים אליך"), "the reply is not in the conversation");
    expect(fs.readFileSync(OUTBOX, "utf8").includes("בודקים וחוזרים אליך"), "the reply did not reach the (mock) outbox");
  });

  await step("setup: create a building", async () => {
    await open(admin.page, "/admin/buildings/new", "building-new");
    const name = `בניין בדיקה ${SIZE}`;
    await submit(admin.page, "/admin/buildings/new", { name, address: "הזית 4", city: "כפר סבא" }, { name: "building-created", nth: await admin.page.locator('form[action$="/admin/buildings/new"]').count() - 1 });
    const at = new URL(admin.page.url()).pathname;
    expect(/^\/admin\/buildings\/\d+/.test(at), `after creating the building the address is ${at} ("${await flash(admin.page)}")`);
    const id = (/\/admin\/buildings\/(\d+)/.exec(at) || [])[1];
    if (!id) return;
    // a unit, by hand, through the building's own setup screens
    await open(admin.page, `/dashboard/${id}/setup/units`, "new-building-units");
    const add = admin.page.locator(`form[action$="/dashboard/${id}/setup/units"]`);
    if (await add.count()) {
      const fields = {};
      for (const n of await add.first().locator("input:not([type=hidden]):not([type=checkbox]), select").evaluateAll((els) => els.map((e) => [e.name, e.tagName, e.type, e.required]))) {
        if (n[1] === "SELECT") continue;
        fields[n[0]] = /number|floor|rooms/.test(n[0]) ? "1" : /sqm|area|size/.test(n[0]) ? "80" : /fee|amount/.test(n[0]) ? "300" : n[2] === "number" ? "1" : "1";
      }
      await submit(admin.page, `/dashboard/${id}/setup/units`, fields, { name: "new-building-unit-added" });
      expect(!/שגיאה|לא תקין/.test(await flash(admin.page)), `after adding a unit the page said: "${await flash(admin.page)}"`);
    } else fail("the new building has no form for adding a unit");
    await open(admin.page, `/admin/buildings/${id}/activate`, "new-building-activate");
    expect((await text(admin.page)).length > 50, "the activation checklist is empty");
    await open(admin.page, "/admin", "admin-buildings");
    expect((await text(admin.page)).includes(name), "the new building is not in the list of buildings");
  });

  await browser.close();
  console.log(done.join("\n"));
  if (problems.length) { console.log("PROBLEMS:\n" + problems.join("\n")); process.exit(1); }
  console.log(`OK (${SIZE}): every journey ran with no console errors, no CSP violations, no failed requests and no horizontal scroll.`);
})().catch((err) => { console.error(err); process.exit(1); });
