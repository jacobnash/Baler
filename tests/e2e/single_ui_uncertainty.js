// QA B9 in a real browser (tests/test_single_mv_uncertainty.py): the baseline writes out how its ± is worked
// out (the formula, its source, every term, the plain figure beside it) and each candidate's held-out error.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1200 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=energy]");
  await p.waitForFunction(() => /^pastMonth \(/.test(document.querySelector("#en-msg").textContent), null, { timeout: T });
  await p.selectOption("#bl-site", { label: "Riverside Hospital" });
  await p.fill("#bl-period", process.env.BASELINE);
  await p.click("#bl-run");
  await p.waitForSelector("#bl-uncertainty", { timeout: T });
  await p.click("#bl-uncertainty summary");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/baseline-uncertainty.png`, fullPage: true });
  const result = await p.textContent("#bl-out");
  const total = (result.match(/uncertainty ±([\d,.]+) kWh/) || [])[1];
  const text = await p.textContent("#bl-uncertainty");
  check(total && text.startsWith(`How ±${total} kWh is worked out`), `the ± (${total}) is the one worked out`);
  check(text.includes("ASHRAE Guideline 14-2014, Annex B") && text.includes("× 1.26 × CV") && /ρ [\d.-]+/.test(text)
    && /t × RMSE × √m gives ±[\d,]+ kWh/.test(text), "the formula, its source, its terms and the plain figure beside it");
  await p.click("#bl-out details:not(#bl-uncertainty) summary");
  const head = await p.$$eval("#bl-candidates th", (l) => l.map((x) => x.textContent));
  check(head.includes("Held out"), "each candidate's held-out error is shown");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
