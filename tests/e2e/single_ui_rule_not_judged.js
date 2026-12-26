// Rule-engine audit G6: the fault history says what the rules could not judge (S2: no fan or run status), with the
// count of points and the reason by equipment, before the faults; what was judged clean is listed apart.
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
  await p.waitForSelector("#not-judged-count", { timeout: T });
  const count = await p.textContent("#not-judged-count");
  check(/^\d+ points not judged/.test(count), `the count is said: "${count}"`);
  const ahu = await p.textContent('li.not-judged-equip[data-equip="S2 AHU-1"]');
  check(ahu.includes("not judged: no run status") && ahu.includes("AHU discharge air off setpoint"), `by equipment, with why: "${ahu}"`);
  check(await p.isVisible("#not-judged-equips"), "in the page, not in a tooltip");
  const clean = await p.textContent("#judged-clean summary");
  check(/^Judged, no fault: \d+ equipment$/.test(clean) && errs.length === 0, `judged clean apart: "${clean}" ${errs.join("; ")}`);
  if (SHOTS) {
    await p.$eval("#faults-list", (e) => e.scrollIntoView());
    await p.screenshot({ path: `${SHOTS}/not-judged.png`, fullPage: false });
  }
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
