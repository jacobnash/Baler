// tests/test_single_clinical.py in a real browser (#408): Today says the hospital has no unit marked; the record
// editor's Room served marks AHU-2 as serving an operating theatre; its page then names the room and the rule
// withheld there, and the rule's line says on how many clinical units it is withheld, and why.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.waitForSelector("#mv-site", { timeout: T });
  await p.selectOption("#mv-site", { label: "St Luke's Hospital" });
  await p.waitForFunction(() => /St Luke/.test((document.querySelector("#view-today h1") || {}).textContent || ""), null, { timeout: T });
  await p.waitForSelector("#mv-clinical", { timeout: T });
  const today = await p.textContent("#mv-clinical");
  check(/no unit here is marked as serving a clinical room/.test(today) && /does not mean there are none/.test(today)
    && await p.$eval("#mv-clinical", (e) => e.classList.contains("warn")), `Today: ${today}`);

  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.locator("#tree .node", { hasText: "St Luke's Hospital" }).first().click();
  await p.locator("#tree .node", { has: p.locator(".nm", { hasText: /^AHU-2$/ }) }).first().click();
  await p.waitForSelector("#unit-clinical-card #unit-room", { timeout: T });
  const before = await p.textContent("#unit-room");
  check(before === "Room served: not clinical", `before: ${before}`);

  await p.click("#rec-edit");
  await p.waitForSelector("#rec-room", { timeout: T });
  await p.selectOption("#rec-room", "operating theatre");
  await p.click("#rec-save");
  await p.waitForFunction(() => /operating theatre/.test((document.querySelector("#unit-room") || {}).textContent || ""), null, { timeout: T });
  const says = await p.textContent("#unit-clinical-says");
  check(says.startsWith("Serves clinical rooms (marked operating theatre)") && /withheld here/.test(says), `the unit says: ${says}`);
  const withheld = await p.$$eval("#unit-withheld li", (l) => l.map((x) => x.textContent));
  check(withheld.length === 1 && withheld[0] === "AHU fan running around the clock", `withheld there: ${withheld}`);

  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-list .rule[data-rule=r-fan] .rule-withheld", { timeout: T });
  const line = await p.textContent("#rule-list .rule[data-rule=r-fan] .rule-withheld");
  check(line.startsWith("Withheld on 1 clinical unit: not judged for energy: serves a clinical"), `the rule's line: ${line}`);
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.log("not ok", String(e.message || e).split("\n")[0]); process.exit(1); });
