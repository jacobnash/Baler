// A late reply never undoes what a panel last showed (tests/test_single_ui_browser.py; the sweep after
// QA C6 F3). Each case holds one list request with Playwright's routing so that it was answered before a
// change and reaches the page after the panel has redrawn; the writes and alarm endpoints are answered
// here, as a controller would, so the order is exact.
//   1. overrides in force: an operator relinquishes level 8; the list asked for on entering Points lands last.
//   2. alarms: an alarm is acknowledged while a refresh (as the 30 s timer makes) is in flight.
//   3. the site calendar: the site is changed while the first site's calendar is in flight.
//   4. the record pane: a tag is saved on one record and another record is selected before the save returns.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const PASS = process.env.PASS;
const T = 20000;
const ONLY = process.env.ONLY || "1234";  // one case at a time, to see each fail on its own

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const json = (route, body) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
function gate() { let open; const p = new Promise((r) => (open = r)); return { p, open }; }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));

  // --- the writes API, as Windrow and the controller would answer it
  let relinquished = false, activeCalls = 0;
  const lateActive = gate(), redrawn = gate();
  const override = { point: "s1.ahu1.dat", dis: "S1.AHU1 Discharge Air Temp", level: 8, value: 65, who: "operator", reason: "balancing", expires_at: null };
  const state = () => ({ route: { site: "site-a", instance: "w1" }, limits: { unit: "°F", min: 50, max: 90 }, meanings: { 8: "Manual operator" },
    levels: relinquished ? [] : [{ level: 8, value: 65, who: "operator", reason: "balancing", expires_at: null }],
    allowed_levels: [8, 9, 10, 11, 12, 13, 14, 15, 16], site: { site: "site-a", enabled: true }, curVal: relinquished ? 72 : 65,
    controller: null, default: null, default_minutes: 60, can_set_default: false });
  await p.route((u) => u.pathname.startsWith("/writes"), async (route) => {
    const u = new URL(route.request().url()), m = route.request().method();
    if (u.pathname === "/writes/active") {
      if (++activeCalls === 1) { const body = [override]; await lateActive.p; return json(route, body); }  // answered before the relinquish
      return json(route, relinquished ? [] : [override]);
    }
    if (u.pathname === "/writes/audit") return json(route, []);
    if (u.pathname === "/writes" && m === "GET") return json(route, state());
    if (u.pathname === "/writes" && m === "POST") { relinquished = true; return json(route, { ok: true, present_value: 72 }); }
    return route.continue();
  });

  await p.goto(BASE + "/");
  await p.waitForSelector("#view-login:not([hidden])");
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });

  // 1. relinquish while the Points tab's own overrides list is in flight
  if (ONLY.includes("1")) {
  await p.fill("#search", "writable");
  await p.press("#search", "Enter");
  await p.locator("#tree .node", { has: p.locator(".nm", { hasText: "S1.AHU1 Discharge Air Temp" }) }).first().click();
  await p.waitForSelector("#ctl-levels .lvl-8 .relinquish", { timeout: T });
  await p.click("#ctl-levels .lvl-8 .relinquish");
  await p.fill("#ui-dialog [data-field=reason]", "done balancing");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => /Relinquished level 8/.test((document.querySelector("#ctl-msg") || {}).textContent || ""), null, { timeout: T });
  await p.waitForFunction(() => !document.querySelector("#ctl-levels .lvl-8"), null, { timeout: T });
  lateActive.open();
  await sleep(1000);
  check(await p.isHidden("#overrides"), "after a relinquish, a list answered before it doesn't show the override in force again");
  check(!(await p.locator("#ctl-levels .lvl-8").count()), "the command card still shows level 8 empty");
  } else lateActive.open();

  // 2. acknowledge an alarm while a refresh is in flight
  if (ONLY.includes("2")) {
  let acked = false, alarmCalls = 0;
  const lateAlarms = gate();
  const alarm = () => [{ id: "a1", severity: "warning", message: "Discharge air above setpoint", rule_name: "DAT high",
    point_dis: "S1.AHU1 Discharge Air Temp", opened_at: Date.now() / 1000 - 600, acked_at: acked ? Date.now() / 1000 : null, acked_by: acked ? "admin@example.com" : null }];
  await p.route((u) => u.pathname.startsWith("/alarms"), async (route) => {
    const u = new URL(route.request().url()), m = route.request().method();
    if (u.pathname === "/alarms" && m === "GET") {
      const body = alarm(), n = ++alarmCalls;
      if (n === 2) { await lateAlarms.p; return json(route, body); }  // the refresh: answered before the ack
      return json(route, body);
    }
    if (m === "POST" && u.pathname.endsWith("/ack")) { acked = true; return json(route, { ok: true }); }
    return route.continue();
  });
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#alarm-list .alarm button.ack", { timeout: T });
  await p.click("#alarms-refresh");
  await p.click("#alarm-list .alarm button.ack");
  await p.waitForFunction(() => /acked/.test(document.querySelector("#alarm-list").textContent), null, { timeout: T });
  lateAlarms.open();
  await sleep(1000);
  check(/acked .* by admin@example.com/.test(await p.textContent("#alarm-list")) && !(await p.locator("#alarm-list .alarm button.ack").count()),
    "an acknowledged alarm stays acknowledged when an earlier refresh lands last");
  }

  // 3. change the calendar's site while the first site's calendar is in flight
  if (ONLY.includes("3")) {
  let calCalls = 0;
  const lateCal = gate();
  await p.route((u) => u.pathname === "/calendar", async (route) => {
    const site = new URL(route.request().url()).searchParams.get("site");
    const body = [{ id: ++calCalls, from: "2026-12-24", to: "2026-12-26", kind: "holiday", label: `holiday at ${site}` }];
    if (calCalls === 1) { await lateCal.p; }
    return json(route, body);
  });
  await p.click("a[data-tab=energy]");
  await p.waitForSelector("#cal-site option:nth-child(2)", { state: "attached", timeout: T });
  const sites = await p.$$eval("#cal-site option", (os) => os.map((o) => o.value));
  await p.selectOption("#cal-site", sites[1]);
  await p.waitForSelector(`#cal-table tr[data-cal="holiday at ${sites[1]}"]`, { timeout: T });
  lateCal.open();
  await sleep(1000);
  check(!!(await p.$(`#cal-table tr[data-cal="holiday at ${sites[1]}"]`)) && (await p.inputValue("#cal-site")) === sites[1],
    "the calendar shown is the chosen site's, not the one asked for before");
  }

  // 4. save a tag on record A, then select record B before the save comes back
  if (ONLY.includes("4")) {
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.fill("#search", "point and temp");
  await p.press("#search", "Enter");
  await p.waitForSelector("#tree .node.point:nth-of-type(1)", { timeout: T });
  const nodes = p.locator("#tree .node.point");
  const [nameA, nameB] = [await nodes.nth(0).locator(".nm").textContent(), await nodes.nth(1).locator(".nm").textContent()];
  await nodes.nth(0).click();
  await p.click("#rec-edit");
  await p.waitForSelector("#rec-add-tags", { timeout: T });
  await p.fill("#rec-add-tags", "reviewed");
  const saveBack = gate();
  await p.route((u) => u.pathname === "/records", async (route) => {
    if (route.request().method() !== "PATCH") return route.continue();
    const resp = await route.fetch();  // saved on the server now; the reply reaches the page later
    await saveBack.p;
    return route.fulfill({ response: resp });
  });
  await p.click("#rec-save");
  await p.waitForTimeout(300);
  await nodes.nth(1).click();
  await p.waitForFunction((n) => document.querySelector("#point-title").textContent === n, nameB, { timeout: T });
  const back = p.waitForResponse((r) => new URL(r.url()).pathname === "/records" && r.request().method() === "PATCH", { timeout: T });
  saveBack.open();
  await back;
  await sleep(1500);  // the tree and the record re-read after the save have landed
  check((await p.textContent("#point-title")) === nameB && !/saved/.test(await p.textContent("#rec-panel")),
    `the pane still shows ${nameB}, the record clicked, after ${nameA}'s save comes back`);
  check(!(await p.textContent("#tags")).includes("reviewed"), "and its tags are B's");
  check(/saved: reviewed/.test(await p.textContent("#toast")), "the save is said as a notice instead");
  }

  check(errs.length === 0, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
