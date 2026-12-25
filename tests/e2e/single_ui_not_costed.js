// QA B8 in a real browser (tests/test_single_fault_not_costed.py): fault history over the past week shows
// "not costed" for faults with no cost basis, the reason on hover, and how many hours the cost total leaves out.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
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
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector('#faults-list tr[data-fault^="Sensor flatlined|"]', { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/faults-not-costed.png` });
  const cell = p.locator('#faults-list tr[data-fault^="Sensor flatlined|"] td.cost');
  check((await cell.textContent()) === "not costed", "a fault with no energy model reads \"not costed\", not 0.00");
  check((await cell.getAttribute("title")) === "not an energy fault: no data, no analytics for this point", "and says why on hover");
  const info = await p.textContent("#faults-info");
  check(info.includes("cost 60.00 USD (excludes 14 h of 2 faults not costed)"), `the period's cost says what it leaves out: "${info}"`);
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
