// #611: testing code not saved needs the grant to save code. For an admin without it, the Alarms rule form's
// "Test over last 30 days" and the Calculations form's Test are off and say why, and a test sent anyway shows the
// server's refusal in words, not a broken result (tests/test_single_rule_authoring.py makes the admin).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 } });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "nogrant@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-history", { state: "attached", timeout: T });
  const rh = await p.evaluate(() => { const e = document.querySelector("#rule-history"); return [e.disabled, e.title]; });
  check(rh[0] && rh[1].includes("may not save code"), `the rule form's test over history is off, saying why: "${rh[1]}"`);
  await p.goto(BASE + "/ui/#calcs/periods");
  await p.waitForSelector("#calc-new:not([hidden])", { timeout: T });
  await p.click("#calc-new");  // pressed as soon as it shows: the form opens and stays open (calcs.enter)
  await p.waitForSelector("#calc-form [name=name]", { state: "visible", timeout: T });
  const ct = await p.evaluate(() => { const e = document.querySelector("#calc-test"); return [e.disabled, e.title]; });
  check(ct[0] && ct[1].includes("may not save code"), `the Calculations form's Test is off, saying why: "${ct[1]}"`);
  // sent anyway (an old page, a second tab): the refusal in words
  await p.evaluate(() => { document.querySelector("#calc-test").disabled = false; });
  await p.fill("#calc-form [name=name]", "grant (ui)");
  await p.fill("#calc-form [name=targets]", "discharge and air and temp and sensor and equipRef->ahu");
  await p.fill("#calc-form [name=expr]", "his > 70");
  await p.click("#calc-test");
  await p.waitForSelector("#calc-test-error", { timeout: T });
  const said = (await p.textContent("#calc-test-error")) || "";
  check(said.startsWith("Testing code needs the permission to save code"), `a test sent anyway says why it was refused: "${said}"`);
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
