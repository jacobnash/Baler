// #502: fault history found by a rule before its last edit is marked for everyone; its Recalculate button is shown
// only to an admin, the one role the backfill behind it lets press it (tests/test_single_rule_authoring.py edits a
// backfilled rule first, so its rows carry the mark).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  for (const [who, buttons] of [["admin@example.com", true], ["operator@example.com", false]]) {
    const p = await b.newPage({ viewport: { width: 1400, height: 1100 } });
    await p.goto(BASE + "/ui/");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", who);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector("#faults-list .previous-version", { timeout: T });
    const marks = await p.locator("#faults-list .previous-version").count();
    const shown = await p.locator("#faults-list button.recalculate").count();
    check(marks > 0 && (buttons ? shown === marks : shown === 0),
      `${who} sees the previous-version mark on ${marks} rows and ${shown} Recalculate buttons`);
    await p.close();
  }
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
