// #503 (#471): the Calculations form. A new calc shows the examples of the shape chosen (from GET /calcs/hints, each
// of which the Python side runs), and changing the shape changes them; a rule's Test covers the days chosen and
// every unit, says what it covered in the site's clock, and lists units judged and not judged with why; nothing
// prints null, undefined, None or NaN (tests/test_single_rule_authoring.py builds the estate).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 30000;
const BAD = /\b(null|undefined|None|NaN)\b/;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const RULE = { name: "Mixed air hot (calc ui)", targets: "discharge and air and temp and sensor and equipRef->ahu",
  expr: "sib('mixed and air and temp and sensor') > 70" };

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  const hints = await p.evaluate(async () => (await (await fetch("/calcs/hints", { headers: { Authorization: "Bearer " + localStorage.getItem("baler.token") } })).json()).hints);
  // #636: a finding's tuning link to a calc deleted since says so
  await p.goto(BASE + "/ui/#calcs/periods?calc=987654321&site=x");
  await p.waitForFunction(() => [...document.querySelectorAll(".toast")].some((t) => /no longer exists/.test(t.textContent)), null, { timeout: T });
  check(true, "a link to a calc that no longer exists says so");
  await p.goto(BASE + "/ui/#calcs/periods");
  await p.waitForSelector("#calc-new:not([hidden])", { timeout: T });
  await p.click("#calc-new");
  await p.waitForSelector("#calc-form", { timeout: T });
  const ph = (n) => p.evaluate((x) => { const e = document.querySelector(`#calc-form [name=${x}]`); return e ? e.placeholder : ""; }, n);
  check((await ph("expr")) === hints.periods.expr && (await ph("params")) === hints.periods.params,
    "a new rule shows the rule's own examples: " + (await ph("expr")));
  check(!(await p.isVisible("#calc-form [name=inputs]")), "and no Inputs, which a rule doesn't have");
  for (const sh of ["series", "kpi", "periods"]) {
    await p.selectOption("#calc-form [name=shape]", sh);
    await p.waitForFunction((s) => document.querySelector("#calc-form [name=shape]").value === s, sh, { timeout: T });
    check((await ph("expr")) === hints[sh].expr && ((await ph("inputs")) || "") === (hints[sh].inputs || ""),
      `shape ${sh}: its examples follow it (${await ph("expr")})`);
  }
  await p.fill("#calc-form [name=name]", RULE.name);
  await p.fill("#calc-form [name=targets]", RULE.targets);
  await p.fill("#calc-form [name=expr]", RULE.expr);
  await p.selectOption("#calc-form [name=days]", "30");  // what the form offers a rule, the route takes (TEST_DAYS)
  await p.click("#calc-test");
  await p.waitForSelector("#calc-test-covered, #calc-test-error", { timeout: 120000 });
  const out = (await p.textContent("#calc-test-out")) || "";
  check(/^Covered \d{4}-\d\d-\d\d \d\d:\d\d \S+ to .* \(30 days\), 4 units \(4 points\), [\d,]+ steps of \d+ min/.test(await p.textContent("#calc-test-covered")),
    "Test covers the 30 days chosen and every unit, in the site's clock: " + (await p.textContent("#calc-test-covered")));
  check(/S2 AHU-1/.test(await p.textContent("#calc-test-not-judged")) && /insufficient points/.test(out),
    "the units it could not judge, with why");
  check(/S1 AHU-1/.test(await p.textContent("#calc-test-judged")), "and the units it judged");
  check(!BAD.test(out), "nothing prints null, undefined, None or NaN");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/calc-rule-test.png`, fullPage: true });
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
