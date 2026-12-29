// #469 in a real browser (tests/test_single_state_carry.py): a finding closed as won't fix and one snoozed read the
// same on Today, Alarms and the dashboard's tiles, in the words a person sees.
const { chromium } = require("playwright");
const { BASE, PASS, DASH, WONTFIX, DAY, SHOTS = "" } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "operator@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.waitForFunction(() => /AHU-2/.test(document.querySelector("#view-today").textContent), null, { timeout: T });
  const unit = (dis) => p.evaluate((d) => [...document.querySelectorAll("#view-today li")].map((li) => li.textContent)
    .find((t) => t.startsWith(d + ":")) || "", dis);
  const u1 = await unit("AHU-1");
  check(u1.includes(`won't fix: ${WONTFIX}`) && !u1.startsWith("AHU-1: Healthy"), `Today: AHU-1 says what was decided, not Healthy (${u1})`);
  const u2 = await unit("AHU-2");
  check(u2.includes(`snoozed until ${DAY}`), `Today: AHU-2 says until when it is snoozed (${u2})`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/carry-today.png`, fullPage: true });

  await p.goto(`${BASE}/ui/#alarms`);
  await p.waitForSelector("#alarm-list .alarm", { timeout: T });
  const row = (point) => p.evaluate((pt) => [...document.querySelectorAll("#alarm-list .alarm")].map((r) => [r.className, r.textContent])
    .find(([, t]) => t.includes(pt)) || ["", ""], point);
  const [c1, t1] = await row("AHU-1 heating valve");
  check(c1.includes("accepted") && !c1.includes("sev-") && t1.includes(`won't fix: ${WONTFIX}`), `Alarms: AHU-1's alarm is accepted, not a warning (${c1}: ${t1})`);
  const [, t2] = await row("AHU-2 DAT");
  check(t2.includes(`snoozed until ${DAY}`) && t2.includes("this alarm is not muted"), `Alarms: AHU-2's alarm says its finding is snoozed (${t2})`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/carry-alarms.png`, fullPage: true });

  await p.goto(`${BASE}/ui/#dash/${DASH}`);
  await p.waitForSelector(".accepted-says", { timeout: T });
  const says = await p.textContent(".accepted-says");
  check(/left out of these hours and cost: 1 fault/.test(says), `Dashboard: the tile says accepted faults are left out (${says})`);
  const dec = await p.evaluate(() => [...document.querySelectorAll(".fault-decided")].map((x) => x.textContent));
  check(dec.some((x) => x.includes(`snoozed until ${DAY}`)), `Dashboard: AHU-2's row says it is snoozed (${dec})`);
  await p.click(".accepted-include");
  await p.waitForFunction((w) => [...document.querySelectorAll(".fault-decided")].some((x) => x.textContent.includes(`won't fix: ${w}`)), WONTFIX, { timeout: T });
  const inc = await p.textContent(".accepted-says");
  check(/included in these hours and cost: 1 fault/.test(inc), `Dashboard: with the control on, they are included and the row says won't fix (${inc})`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/carry-dash.png`, fullPage: true });
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
