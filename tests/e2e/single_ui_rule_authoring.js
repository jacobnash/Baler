// #471 (and #502 below): the Alarms rule form tells the truth. Its test over a period (#570: by unit with each fault and a
// chart, and compared with a second limit) and its test now list the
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
  // #570: by unit, each fault's start and end in the site's clock with the zone named, and a chart of each unit
  const units = await p.$$eval("#rule-units .rule-unit", (xs) => xs.map((x) => [x.querySelector("p").textContent,
    x.querySelectorAll(".rule-periods tr").length - 1, !!x.querySelector(".rule-unit-chart canvas.base"),
    (x.querySelector(".rule-periods td") || {}).textContent || ""]));
  check(units.length === 2 && units.every(([s, n, c, d]) => /^S1 AHU-\d, .*h in fault, 3 periods \(times in .+\); the chart below shades them$/.test(s) && n === 3 && c &&
    /^\d{4}-\d\d-\d\d \d\d:\d\d \S+$/.test(d)), `each judged unit lists its fault periods and has a chart: ${JSON.stringify(units)}`);
  await p.waitForFunction(() => /goes back to \d{4}-/.test(document.querySelector("#rule-stored").textContent), null, { timeout: T });
  check(/^Stored history of the 4 points this rule matches goes back to \d{4}-\d\d-\d\d \d\d:\d\d \S+\.$/.test(await p.textContent("#rule-stored")),
    `the form says how far back stored history goes: "${await p.textContent("#rule-stored")}"`);
  await p.selectOption("#rule-period", "all");
  await p.click("#rule-history");
  await p.waitForFunction(() => /^All stored history/.test((document.querySelector("#rule-history-msg") || {}).textContent || ""), null, { timeout: T });
  const all = await out();
  check(all.includes("Judged 2 of 4 units") && /Judged \d{4}-.* to \d{4}-/.test(all) && !BAD.test(all), `a test over all stored history: "${all.slice(0, 200)}"`);
  // #570: the same period with a second limit: by unit, the hours under each and the difference
  await p.click("#rule-compare summary");
  await p.fill("#rule-compare-code", "sib('mixed and air and temp and sensor') > 90");
  await p.click("#rule-compare-run");
  await p.waitForSelector("#rule-compare-table", { timeout: T });
  const cmp = await p.$$eval("#rule-compare-table tr", (rs) => rs.slice(1).map((r) => [...r.cells].map((c) => c.textContent)));
  check(cmp.length === 4 && cmp.filter((r) => r[2] === "0" && Number(r[3]) > 20 && Number(r[4]) === Number(r[3])).length === 2 &&
    cmp.filter((r) => r[2] === "not judged" && r[3] === "not judged" && r[4] === "").length === 2 && !BAD.test(await out()),
    `the comparison gives each unit's hours under both limits and the difference: ${JSON.stringify(cmp)}`);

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
  await stub("**/rules/history-test", () => p.click("#rule-compare-run"), settled);
  check(!bad.length, `the test over a period and the comparison with empty answers print none of them: ${bad.join(" | ")}`);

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
