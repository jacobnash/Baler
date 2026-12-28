// #471 (and #502 below): the Alarms rule form tells the truth. Its test over the last 30 days and its test now list the
// units judged and the units not judged with why; and whatever the server leaves out or sends empty, nothing prints
// null, undefined, None or NaN (tests/test_single_rule_authoring.py builds the estate: S2's AHUs have no mixed air).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 30000;
const BAD = /\b(null|undefined|None|NaN)\b/;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const RULE = { name: "Mixed air hot (ui)", filter: "discharge and air and temp and sensor and equipRef->ahu",
  code: "sib('mixed and air and temp and sensor') > 70" };
// answers with fields left out or empty, as a server (or a proxy) might send them
const EMPTY = [null, {}, { ok: true }, { ok: false }, { ok: false, error: null }, { ok: true, verdict: {} },
  { ok: true, verdict: { says: [null], judged: [{}], not_judged: [{}] }, faults: { totals: {} } },
  { ok: true, points: null, steps: null, seconds: null, errors: 1, first_error: null, verdict: null },
  { ok: true, stored: null, replaced: null, matches: null, applied: null, verdict: { says: [], judged: null } },
  { ok: true, seconds: NaN, steps: "x", verdict: { judged: [{ dis: null, site_dis: null, hours: null, fault: null }] } }];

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
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-form:not([hidden])", { timeout: T });
  const f = "#rule-form";
  await p.fill(`${f} [name=name]`, RULE.name);
  await p.fill(`${f} [name=filter]`, RULE.filter);
  await p.fill(`${f} [name=code]`, RULE.code);
  await p.selectOption(`${f} [name=form]`, "frame");
  const out = async () => (await p.textContent("#rule-test-out")) || "";

  // 1: the test over the last 30 days, by unit
  await p.click("#rule-history");
  await p.waitForSelector("#rule-not-judged", { timeout: T });
  const t = await out();
  check(t.includes("Judged 2 of 4 units") && t.includes("of 2 judged") && /S2 AHU-1[\s\S]*insufficient points \(mixed air temp sensor\)/.test(t),
    `the 30-day test lists judged and not judged units with why: "${t.slice(0, 300)}"`);
  check(!BAD.test(t), "and prints no null, undefined, None or NaN");

  // 2: whatever the server leaves out of a test, a run, a backfill: never null, undefined, None or NaN
  const bad = [];
  async function stub(pattern, click, ready) {
    for (const body of EMPTY) {
      await p.route(pattern, (r) => r.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) }));
      await p.evaluate(() => document.querySelector("#rule-test-out").replaceChildren());
      await click();
      await p.waitForFunction(ready, null, { timeout: T });
      const x = await out();
      if (BAD.test(x)) bad.push(`${pattern} ${JSON.stringify(body)}: "${x}"`);
      await p.unroute(pattern);
    }
  }
  const settled = () => { const t = document.querySelector("#rule-test-out").textContent; return t && !/…$/.test(t.trim()); };
  await stub("**/rules/history-test", () => p.click("#rule-history"), settled);
  check(!bad.length, `the 30-day test with empty answers prints none of them: ${bad.join(" | ")}`);

  // 3: saved, its test now and its backfill answer by unit too
  await p.click(`${f} button[type=submit]`);
  await p.waitForFunction(() => document.querySelector("#rule-form-msg").textContent.includes("saved"), null, { timeout: T });
  // #502: saving a new rule says its past is not filled in, and offers the backfill
  check((await p.textContent("#rule-saved-says")).startsWith("Its past faults are not filled in") && await p.isVisible("#rule-saved-backfill"),
    "a new rule's save says its past faults are not filled in, and offers Backfill 30 days");
  await p.click("#rule-test");
  await p.waitForSelector("#rule-not-judged", { timeout: T });
  const now = await out();
  check(/S2 AHU-2[\s\S]*insufficient points/.test(now) && !BAD.test(now), `the test now says which units it could not judge: "${now.slice(0, 200)}"`);
  await p.click("#rule-backfill");
  await p.waitForSelector("#rule-history-msg", { timeout: T });
  await p.waitForSelector("#rule-not-judged", { timeout: T });
  const bf = await out();
  check(bf.startsWith("Backfilled") && bf.includes("Judged 2 of 4 units") && !BAD.test(bf), `the backfill too: "${bf.slice(0, 200)}"`);
  await stub("**/rules/*/test", () => p.click("#rule-test"), settled);
  await stub("**/rules/*/backfill", () => p.click("#rule-backfill"), settled);
  check(!bad.length && !errs.length, `the test now and the backfill with empty answers print none of them: ${bad.join(" | ")} ${errs.join("; ")}`);

  // 4 (#502): Run now, from the rule list, says what it opened and cleared and what it judged; never silent
  const row = `#rule-list .rule[data-rule="${await p.inputValue(`${f} [name=id]`)}"]`;
  const runOut = async () => (await p.textContent(`${row} .rule-run-out`)) || "";
  await p.click(`${row} button:text-is("Run now")`);
  await p.waitForFunction((s) => /Run now/.test(document.querySelector(s).textContent), `${row} .rule-run-out`, { timeout: T });
  const ran = await runOut();
  check(/^Run now: (nothing changed|opened \d+)/.test(ran) && ran.includes("Judged 2 of 4 units") && ran.includes("insufficient points") && !BAD.test(ran),
    `Run now says what it did and judged: "${ran.slice(0, 200)}"`);
  for (const body of EMPTY) {
    await p.route("**/rules/*/run", (r) => r.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) }));
    await p.evaluate((s) => document.querySelector(s).replaceChildren(), `${row} .rule-run-out`);
    await p.click(`${row} button:text-is("Run now")`);
    await p.waitForFunction((s) => { const t = document.querySelector(s); return t && t.textContent && !/…$/.test(t.textContent.trim()); }, `${row} .rule-run-out`, { timeout: T });
    const x = await runOut();
    if (BAD.test(x) || !x.trim()) bad.push(`run ${JSON.stringify(body)}: "${x}"`);
    await p.unroute("**/rules/*/run");
  }
  check(!bad.length, `Run now with empty answers is never silent and prints none of them: ${bad.join(" | ")}`);
  // an edit: its save says the past it found before is marked until judged again
  await p.click(`${row} button:text-is("Edit")`);
  await p.fill(`${f} [name=lookback_min]`, "90");
  await p.click(`${f} button[type=submit]`);
  await p.waitForSelector("#rule-saved-says", { timeout: T });
  check((await p.textContent("#rule-saved-says")).startsWith("Fault history it found before this edit is marked as from the previous version"),
    "an edit's save says its earlier fault history is marked as the previous version's");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/rule-authoring.png`, fullPage: false });
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
