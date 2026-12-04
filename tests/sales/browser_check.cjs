// Real-browser check of the landing page (package 7). Not part of pytest: it needs a running server.
//
//   DATABASE_URL=sqlite:////tmp/wp7.db VAR_DIR=/tmp/wp7-var FILES_DIR=/tmp/wp7-files \
//     .venv/bin/python -c "from app.core.db import create_all; create_all()"
//   (same variables) .venv/bin/python -m uvicorn app.main:app --port 8797
//   NODE_PATH=$(npm root -g) node tests/sales/browser_check.cjs http://127.0.0.1:8797 var/screenshots/wp7
//
// At phone width (375) and desktop width (1280) it opens the page, fails on console errors, page
// errors, failed requests, requests to another origin and horizontal overflow, drives the
// calculator, submits the lead form once, downloads the quote PDF, and saves screenshots. It also
// opens index.html straight from the disk (file://) to prove the page needs no server and no CDN.
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const BASE = process.argv[2] || "http://127.0.0.1:8797";
const OUT = process.argv[3] || "var/screenshots/wp7";
const SIZES = { phone: { width: 375, height: 812 }, desktop: { width: 1280, height: 900 } };
const LANDING = path.resolve(__dirname, "../../07-sales/landing/index.html");
const problems = [];

function watch(page, label, origin) {
  page.on("console", (msg) => { if (msg.type() === "error") problems.push(`${label}: console error: ${msg.text()}`); });
  page.on("pageerror", (err) => problems.push(`${label}: page error: ${err.message}`));
  page.on("requestfailed", (req) => problems.push(`${label}: request failed: ${req.url()}`));
  page.on("request", (req) => {
    const url = req.url();
    if (!url.startsWith(origin) && !url.startsWith("data:")) problems.push(`${label}: external request: ${url}`);
  });
  page.on("response", (res) => { if (res.status() >= 400) problems.push(`${label}: ${res.status()} ${res.url()}`); });
}

async function noOverflow(page, label) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  if (overflow > 0) problems.push(`${label}: horizontal overflow of ${overflow}px`);
}

function expect(condition, message) { if (!condition) problems.push(message); }

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const made = [];
  for (const [size, viewport] of Object.entries(SIZES)) {
    const context = await browser.newContext({ viewport, locale: "he-IL" });
    const page = await context.newPage();
    watch(page, size, BASE);
    await page.goto(`${BASE}/landing/`, { waitUntil: "networkidle" });
    expect(await page.getAttribute("html", "dir") === "rtl", `${size}: dir is not rtl`);
    await noOverflow(page, `${size} landing`);
    await page.screenshot({ path: path.join(OUT, `landing-${size}.png`), fullPage: true });
    await page.screenshot({ path: path.join(OUT, `landing-${size}-top.png`) });
    made.push(`landing-${size}.png`, `landing-${size}-top.png`);

    // calculator: default 100 NIS per apartment, 24 apartments
    expect(await page.inputValue("#calc-fee") === "100", `${size}: calculator default is not 100`);
    expect(await page.textContent("#calc-ours") === "936", `${size}: 24 apartments should cost 936`);
    expect((await page.textContent("#calc-saving")).includes("1,464"), `${size}: default saving should be 1,464`);
    for (const [units, ours] of [["12", "590"], ["40", "1,560"]]) {
      await page.fill("#calc-units", units);
      expect(await page.textContent("#calc-ours") === ours, `${size}: ${units} apartments should cost ${ours}`);
    }
    await page.fill("#calc-fee", "30");
    expect((await page.textContent("#calc-saving")).includes("גבוה"), `${size}: a cheaper current price must be shown honestly`);
    await page.fill("#calc-fee", "0");
    expect((await page.textContent("#calc-saving")).includes("אין כאן חיסכון"), `${size}: volunteer committee message`);
    await page.fill("#calc-units", "40");
    await page.fill("#calc-fee", "110");
    expect((await page.textContent("#calc-saving")).includes("2,840"), `${size}: 40 x 110 - 1,560 = 2,840`);
    await page.locator("#calc").scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(OUT, `calculator-${size}.png`) });
    made.push(`calculator-${size}.png`);

    // an empty form shows the errors in the page and sends nothing
    await page.click("#lead-submit");
    expect(await page.isVisible("#err-contact_name"), `${size}: empty form should show errors`);
    expect(await page.isVisible("#err-consent"), `${size}: consent error should show`);
    await page.locator("#lead-form").scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(OUT, `form-errors-${size}.png`) });
    made.push(`form-errors-${size}.png`);

    // the lead form, once per width (different buildings, so two leads)
    await page.click("#calc-to-lead");
    expect(await page.inputValue("#lead-units") === "40", `${size}: the calculator should prefill the form`);
    await page.fill("#lead-name", size === "phone" ? "בדיקת דפדפן נייד" : "בדיקת דפדפן מחשב");
    await page.fill("#lead-phone", size === "phone" ? "050-5550101" : "050-5550102");
    await page.fill("#lead-address", size === "phone" ? "הבדיקה 1" : "הבדיקה 2");
    await page.fill("#lead-city", "תל אביב");
    await page.selectOption("#lead-manager", "company");
    await page.check("#lead-consent");
    const [response] = await Promise.all([
      page.waitForResponse((res) => res.url().endsWith("/leads") && res.request().method() === "POST"),
      page.click("#lead-submit"),
    ]);
    expect(response.status() === 201, `${size}: POST /leads returned ${response.status()}`);
    await page.waitForSelector("#lead-done:not([hidden])");
    expect((await page.textContent("#done-fee")).includes("1,560"), `${size}: the thank-you box should show 1,560`);
    await noOverflow(page, `${size} after submit`);
    await page.locator("#lead-done").scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(OUT, `form-sent-${size}.png`) });
    made.push(`form-sent-${size}.png`);

    // the quote PDF behind the button
    const href = await page.getAttribute("#done-quote", "href");
    const pdf = await context.request.get(BASE + href);
    const body = await pdf.body();
    expect(pdf.status() === 200 && body.subarray(0, 4).toString() === "%PDF", `${size}: the quote is not a PDF`);
    fs.writeFileSync(path.join(OUT, `quote-40-apartments-${size}.pdf`), body);
    made.push(`quote-40-apartments-${size}.pdf`);

    await page.goto(`${BASE}/landing/privacy.html`, { waitUntil: "networkidle" });
    await noOverflow(page, `${size} privacy`);
    await page.screenshot({ path: path.join(OUT, `privacy-${size}.png`), fullPage: true });
    made.push(`privacy-${size}.png`);
    await context.close();
  }

  // straight from the disk: no server, no network at all
  const context = await browser.newContext({ viewport: SIZES.phone, locale: "he-IL", offline: true });
  const page = await context.newPage();
  watch(page, "file", "file://");
  await page.goto("file://" + LANDING, { waitUntil: "load" });
  expect(await page.textContent("#calc-ours") === "936", "file: the calculator should work from the disk");
  expect((await page.evaluate(() => getComputedStyle(document.querySelector(".btn")).backgroundColor)) !== "rgba(0, 0, 0, 0)",
    "file: style.css did not load");
  await noOverflow(page, "file");
  await page.screenshot({ path: path.join(OUT, "landing-from-file-phone.png") });
  made.push("landing-from-file-phone.png");
  await context.close();
  await browser.close();

  console.log(`screenshots in ${OUT}:\n  ` + made.join("\n  "));
  if (problems.length) {
    console.error(`\n${problems.length} problem(s):\n  ` + problems.join("\n  "));
    process.exit(1);
  }
  console.log("\nbrowser check passed: no console errors, no external requests, no overflow, form and quote work");
})().catch((err) => { console.error(err); process.exit(1); });
