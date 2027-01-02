// tests/test_single_finding_says.py in a real browser: a finding names its point at fault and its chart names each
// line (#481); a rule on Alarms counts its findings per site by how they ended, and a count opens just those (#534).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, FID = process.env.FID;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });

  await p.goto(`${BASE}/ui/#findings/${FID}`);
  await p.waitForSelector("#finding-at-fault", { timeout: T });
  check((await p.textContent("#finding-at-fault")) === "At fault: AHU-1 heating valve", "the finding names its point at fault");
  await p.waitForSelector("#finding-chart + .chart-legend", { timeout: T });
  check((await p.textContent("#finding-chart + .chart-legend")).includes("AHU-1 heating valve (flagged)"), "its chart names the flagged line");
  // #456: the evidence says what it checked of the rule's inputs (this rule's code reads none beside its target)
  await p.waitForSelector("#finding-inputs", { timeout: T });
  check((await p.textContent("#finding-inputs")) === "The rule reads no input beside the flagged point.", "the evidence says which inputs it checked");

  // #632: filters chosen on the list before (Closed, one won't-fix reason) are not carried into a rule's count
  await p.goto(`${BASE}/ui/#findings`);
  await p.waitForSelector("#findings-state", { timeout: T });
  await p.selectOption("#findings-state", "closed");
  await p.waitForSelector("#findings-reason", { timeout: T });
  await p.selectOption("#findings-reason", { index: 1 });
  await p.waitForFunction(() => document.querySelector("#findings-reason") && document.querySelector("#findings-reason").value, null, { timeout: T });

  await p.goto(`${BASE}/ui/#alarms`);
  await p.waitForSelector("[data-rule=r-hc] .rule-counts a", { timeout: T });
  const said = await p.$$eval("[data-rule=r-hc] .rule-counts > div", (ds) => ds.map((d) => d.textContent));
  check(said.length === 2 && said[0].startsWith("Alpha Campus, past 90 days: 2 raised · 0 confirmed fixed · 1 false finding · 1 by design or accepted · 0 open"),
    `the rule's counts per site: ${JSON.stringify(said)}`);
  check(said[1].includes(" · 0 false findings · "), `a count other than one is plural (#632): ${JSON.stringify(said)}`);
  await p.click("[data-rule=r-hc] [data-site] a[data-outcome=false]");
  await p.waitForSelector("#findings-of-rule", { timeout: T });
  const rows = await p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.textContent));
  check(rows.length === 1 && rows[0].includes("AHU-1"), `the count opens just those findings: ${JSON.stringify(rows)}`);
  check((await p.textContent("#findings-of-rule")).includes("closed as false findings (1)"), "and says which they are");
  await p.goto(`${BASE}/ui/#alarms`);
  await p.waitForSelector("[data-rule=r-hc] .rule-counts a", { timeout: T });
  await p.click("[data-rule=r-hc] [data-site] a[data-outcome=raised]");
  await p.waitForFunction(() => (document.querySelector("#findings-of-rule") || {}).textContent?.includes("open or closed"), null, { timeout: T });
  const all = await p.$$eval("#findings-table tbody tr", (rs) => rs.length);
  const controls = await p.$$eval("#findings-state, #findings-reason, #findings-hide-snoozed", (xs) => xs.length);
  check(all === 2 && controls === 0, `a rule's count lists all it counts, with no other list's filters (#632): ${all} rows, ${controls} filters`);
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.log("not ok", String(e.message || e).split("\n")[0]); process.exit(1); });
