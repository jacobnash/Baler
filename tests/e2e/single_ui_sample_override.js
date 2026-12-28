// QA A8 in a real browser (tests/test_single_calcs_dry_run.py): a moved rule's edit whose code fails on its
// sample is refused with the target, span and error; "Save anyway…" asks for a reason and saves it to wait for
// acceptance.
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
  await p.fill("#rule-form [name=code]", "(his / 0) > 1 / 0");
  let resp = p.waitForResponse((r) => r.url().endsWith("/rules") && r.request().method() === "POST", { timeout: T });
  await p.click("#rule-form [type=submit]");
  check((await resp).status() === 400, "the edit is refused: its sample failed");
  await p.waitForSelector("#rule-override", { timeout: T });
  const msg = await p.textContent("#rule-form-msg");
  // #503: the target by its name, the form's own words (no request field), and Explain as a link
  check(msg.includes("tried on ") && !msg.includes("tried on urn:") && msg.includes("UTC") && msg.includes("ZeroDivisionError")
        && msg.includes("press Save anyway") && !msg.includes('"override"'), `it says the target, span and error in the form's words: "${msg.slice(0, 160)}…"`);
  check(((await p.getAttribute("#rule-tried-explain", "href")) || "").startsWith("#calcs/explain?calc="), "and links to Explain");
  await p.click("#rule-override");
  await p.waitForSelector("#ui-dialog [data-field=reason]", { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/rule-sample-override.png` });
  await p.fill("#ui-dialog [data-field=reason]", "the sensor is dead this week");
  resp = p.waitForResponse((r) => r.url().endsWith("/rules") && r.request().method() === "POST", { timeout: T });
  await p.click("#ui-dialog-ok");
  const r2 = await resp;
  const j = await r2.json();
  check(r2.status() === 200 && j.calc.state === "pending" && j.calc.version === 2, "saved anyway, waiting to be accepted");
  check(JSON.parse(r2.request().postData()).reason === "the sensor is dead this week", "with the reason given");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
