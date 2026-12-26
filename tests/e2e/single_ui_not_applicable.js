// Not applicable is apart from not judged, and never clean: on the fault page a cooling-only VAV (no reheat valve)
// is listed under "Not applicable", a VAV missing its zone setpoint under not judged; neither under judged clean.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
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
  await p.waitForSelector("#faults-list #not-applicable", { timeout: T });
  await p.click("#not-applicable summary");
  const na = await p.$$eval("#not-applicable li", (l) => l.map((x) => [x.dataset.equip, x.textContent]));
  const one = na.find(([e]) => e === "S1 VAV-1-01");
  check(one && one[1].includes("not applicable: no reheat valve point (if it has one, it isn't pointed)"),
    `the cooling-only VAV is not applicable: ${JSON.stringify(na)}`);
  const nj = await p.$$eval("#not-judged-equips li", (l) => l.map((x) => [x.dataset.equip, x.textContent]));
  check(!nj.some(([e]) => e === "S1 VAV-1-01") && nj.some(([e, t]) => e === "S1 VAV-1-02" && t.includes("insufficient points (zone air temp sp)")),
    `apart from not judged, where the VAV missing its setpoint is: ${JSON.stringify(nj.filter(([e]) => e.startsWith("S1 VAV-1")))}`);
  const clean = await p.$$eval("#judged-clean li", (l) => l.map((x) => x.dataset.equip));
  check(!clean.includes("S1 VAV-1-01") && !clean.includes("S1 VAV-1-02") && errs.length === 0, `neither is clean ${errs.join("; ")}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/not-applicable.png`, fullPage: false });
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
