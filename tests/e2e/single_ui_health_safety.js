// Health and safety before energy: on the fault page a health and safety finding (equipment serving a clinical,
// lab or collection space) is listed above the energy findings, and its cost cell has no figure, no "0.00" and no
// "not costed": only its class.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.selectOption("#faults-range", "today");
  await p.waitForSelector("#faults-list tr[data-fault]", { timeout: T });
  const rows = await p.$$eval("#faults-list tr[data-fault]", (trs) => trs.map((tr) => ({
    cls: tr.dataset.class, fault: tr.dataset.fault, cost: tr.querySelector("td.cost").textContent })));
  check(rows.length >= 2 && rows[0].cls === "health and safety", `the health and safety finding first: ${JSON.stringify(rows)}`);
  check(rows[0].cost === "health and safety" && !/\d|not costed/.test(rows[0].cost), `no cost line on it: "${rows[0].cost}"`);
  check(rows.slice(1).every((r) => r.cls === "energy") && errs.length === 0, `the energy findings after it ${errs.join("; ")}`);
  if (SHOTS) {
    await p.$eval("#faults-list table.faults", (e) => e.scrollIntoView());
    await p.screenshot({ path: `${SHOTS}/health-safety.png`, fullPage: false });
  }
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
