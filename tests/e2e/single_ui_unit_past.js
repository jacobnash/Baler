// tests/test_single_unit_past.py in a real browser (#533): a unit's page lists its past faults and repairs, newest
// first, with what was found and done and whether it held; the repeat fault says how often and how many days in a
// row; the record's edits are behind a button that cannot be taken for it.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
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

  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.locator("#tree .node", { hasText: "Alpha Campus" }).first().click();
  await p.locator("#tree .node", { has: p.locator(".nm", { hasText: /^AHU-1$/ }) }).first().click();
  await p.waitForSelector("#unit-past-list", { timeout: T });
  const kinds = await p.$$eval("#unit-past-list tr", (l) => l.map((r) => r.dataset.kind));
  check(JSON.stringify(kinds) === JSON.stringify(["repair", "fault", "repair", "fault"]), `newest first: ${kinds}`);
  const rows = await p.$$eval("#unit-past-list tr", (l) => l.map((r) => r.textContent));
  check(rows[0].includes("What was done: retuned the heating loop") && rows[0].includes("Not confirmed yet"), `the last repair: ${rows[0]}`);
  check(rows[2].includes("What was found: heating valve stuck at 40%") && rows[2].includes("What was done: replaced the actuator")
    && /Came back 2026-12-20 \d\d:\d\d E[SD]T/.test(rows[2]), `the first repair, and that it came back: ${rows[2]}`);
  const fault = await p.textContent("#unit-past-faults tbody tr");
  check(/Repeat: 2 times, .*; on 2 days, at most 1 in a row/.test(fault), `the repeat fault: ${fault}`);
  const button = await p.textContent("#rec-history");
  check(button === "Tag edits", `the record's edits button: ${button}`);
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.log("not ok", String(e.message || e).split("\n")[0]); process.exit(1); });
