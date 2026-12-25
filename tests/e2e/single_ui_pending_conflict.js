// QA A9 in a real browser (tests/test_single_calcs_pending_conflict.py): editing a moved rule while a version of
// its calc waits to be accepted is refused with the version named, and the rule is not changed; "Replace version N"
// saves it as the new waiting version.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.click("#rule-list button:has-text('Edit')", { timeout: T });
  await p.waitForSelector("#rule-form:not([hidden])", { timeout: T });
  await p.fill("#rule-form [name=code]", "his > 77");
  let resp = p.waitForResponse((r) => r.url().endsWith("/rules") && r.request().method() === "POST", { timeout: T });
  await p.click("#rule-form [type=submit]");
  check((await resp).status() === 409, "the edit is refused while version 2 waits");
  await p.waitForSelector("#rule-replace", { timeout: T });
  const msg = await p.textContent("#rule-form-msg");
  check(msg.includes("version 2 is waiting to be accepted"), `it names the waiting version: "${msg}"`);
  check((await p.textContent("#rule-replace")).trim() === "Replace version 2", "and offers to replace it");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/rule-pending-conflict.png` });
  resp = p.waitForResponse((r) => r.url().endsWith("/rules") && r.request().method() === "POST", { timeout: T });
  await p.click("#rule-replace");
  const r2 = await resp;
  check(r2.status() === 200 && (await r2.json()).calc.version === 3, "Replace saves it as version 3, waiting");
  await p.waitForSelector("#rule-form-msg .okc", { timeout: T });
  check(!(await p.$("#rule-replace")), "and the offer goes");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
