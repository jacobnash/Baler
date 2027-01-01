// The Calculations area (tests/test_single_calcui.py sets up the data): an admin creates a calc, tests it, saves it
// and sees its output; a calc that raises says so in words in its list and on its point; a new version is diffed,
// accepted and rolled back; the KPIs view shows each site's data status (one click from Explain) and goal result apart, filtered,
// sorted and rolled up, and the dashboard tile says why a KPI failed; the node over its capacity is said once. An operator mutes a fault with a reason and an end,
// and the mute ends on its own. A viewer sees outputs but not expressions.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
let page = null;
const ERRS = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  page = p;
  const errs = ERRS;
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }); };
  async function login(who) {
    if (await p.isVisible("#logout")) {  // sign-out finishes (it clears the address's #) before #points is typed
      await p.click("#logout");
      await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    }
    await p.goto(BASE + "/ui/#points");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", who);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });  // #points in the address wins over Today
  }
  const text = (sel) => p.textContent(sel);
  async function reason(why) {
    await p.waitForSelector("#ui-dialog[open] input[name=reason]", { timeout: T });
    await p.fill("#ui-dialog input[name=reason]", why);
    await p.click("#ui-dialog-ok");
  }
  async function openCalc(name) {
    await p.click(`tr[data-name="${name}"] .calc-open`);
    await p.waitForSelector("#calc-editor:not([hidden]) #calc-versions-table", { timeout: T });
  }

  // ---------------------------------------------------------------- admin
  await login("admin@example.com");
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector('#calc-list tr[data-name="Fragile"]', { timeout: T });
  const frag = await text('#calc-list tr[data-name="Fragile"]');
  check(frag.includes("failing") && frag.includes("not computed since") && frag.includes("AttributeError") && frag.includes("nope"),
    `the failing calc says so in its list, in words: "${frag.slice(0, 160)}"`);
  check((await text("#calc-problems")).includes("1 calc not computing"), "the view says how many calcs are not computing");
  check(await p.isVisible("#calc-capacity") && (await text("#calc-capacity")).includes("behind because this node is full"),
    `the node over its capacity is said once: "${await text("#calc-capacity")}"`);
  await shot("calcs-series-failing");

  // create, test, save
  await p.click("#calc-new");
  await p.waitForSelector("#calc-form", { timeout: T });
  await p.fill("#calc-form [name=name]", "S2 doubled");
  await p.fill("#calc-form [name=targets]", 'meter and dis=="S2.M"');
  await p.fill("#calc-form [name=inputs]", "e = elec and energy");
  await p.fill("#calc-form [name=expr]", "e * 2");
  await p.selectOption("#calc-form [name=interval]", "1h");
  await p.selectOption("#calc-form [name=fold]", "sum");
  // an input with no unit isn't added up (default-deny): the test says what to do
  await p.click("#calc-test");
  await p.waitForSelector("#calc-test-ok, #calc-test-error", { timeout: T });
  const refused = await text("#calc-test-out");
  check(await p.isVisible("#calc-test-error") && refused.includes("give the input a unit (e.g. kWh) to add it up"),
    `an input with no unit, summed, is refused and says what to do: "${refused.slice(0, 200)}"`);
  await shot("calcs-test-no-unit");
  await p.fill("#calc-form [name=inputs]", 'e = {"filter": "elec and energy", "unit": "kWh"}');
  await p.click("#calc-test");
  await p.waitForSelector("#calc-test-ok, #calc-test-error", { timeout: T });
  const tested = await text("#calc-test-out");
  check(await p.isVisible("#calc-test-ok") && tested.includes("Nothing is stored"), `the test gives values and stores nothing: "${tested.slice(0, 140)}"`);
  await shot("calcs-test");
  await p.click("#calc-save");
  await p.waitForSelector("#calc-saved", { timeout: T });
  check((await text("#calc-saved")).includes("version 1"), `saved: "${await text("#calc-saved")}"`);
  // the engine computes it: its state becomes ok, and its point has values
  let st = "";
  for (let i = 0; i < 40 && !st.startsWith("ok"); i++) {
    await sleep(1000);
    await p.click("#calc-refresh");
    await p.waitForSelector('#calc-list tr[data-name="S2 doubled"]', { timeout: T });
    st = await text('#calc-list tr[data-name="S2 doubled"] .calc-state');
  }
  check(st === "ok", `the new calc computes: state ${st}`);
  await p.click("a[data-tab=points]");
  await p.fill("#search", "computed");
  await p.click("#search-form button");
  await p.click('.node:has-text("S2.M S2 doubled")', { timeout: T });
  await p.click('#range-bar [data-range="7d"]');
  await p.waitForFunction(() => /\d[\d,]* samples/.test(document.querySelector("#chart-msg").textContent), null, { timeout: T });
  const n = Number((await text("#chart-msg")).match(/([\d,]+) samples/)[1].replace(/,/g, ""));
  check(n > 24, `its output has values: ${n} samples`);
  check((await text("#point-calc")).includes("Computed by S2 doubled") && (await text("#point-calc")).includes("ok"),
    `its point says which calc computes it: "${await text("#point-calc")}"`);
  // the failing calc's point says so
  await p.click('.node:has-text("S4.M Fragile")', { timeout: T });
  await p.waitForSelector("#point-calc .point-calc-state", { timeout: T });
  const pc = await text("#point-calc");
  check(pc.includes("not computed since") && pc.includes("nope"), `the failing calc's point says so: "${pc.slice(0, 160)}"`);
  await shot("calcs-point-failing");

  // the simple case: from an equip's page, a one-line expression over its points by short name, previewed, saved
  await p.fill("#search", 'equip and dis=="S1.M"');
  await p.click("#search-form button");
  await p.click('#tree .node:has-text("S1.M")', { timeout: T });
  await p.click("#rec-computed", { timeout: T });
  await p.waitForSelector("#simple-card", { timeout: T });
  const offered = await text("#simple-card");
  check(offered.includes("kwh") && offered.includes("kw"), `the equip's points by short name: "${offered.slice(0, 120)}"`);
  await p.fill("#simple-name", "S1 kWh x10");
  await p.fill("#simple-expr", "kwh * 10");
  await p.click("#simple-preview");
  await p.waitForSelector("#simple-out #calc-test-ok, #simple-out #calc-test-error", { timeout: T });
  check(await p.isVisible("#simple-out #calc-test-chart") && (await text("#simple-out")).includes("Nothing is stored"),
    `a 7-day preview, nothing stored: "${(await text("#simple-out")).slice(0, 120)}"`);
  await shot("calcs-simple");
  await p.click("#simple-save");
  await p.waitForSelector("#simple-saved", { timeout: T });
  await p.waitForSelector("#simple-similar", { timeout: T });
  check(/fits 4 equips here/.test(await text("#simple-similar")), `use on every similar equip: "${await text("#simple-similar")}"`);

  // a new version: pending, diffed, accepted, then rolled back
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector('#calc-list tr[data-name="S2 doubled"]', { timeout: T });
  await openCalc("S2 doubled");
  await p.fill("#calc-form [name=expr]", "e * 3");
  await p.fill("#calc-form [name=note]", "triple it");
  await p.click("#calc-save");
  await p.waitForSelector("#calc-saved", { timeout: T });
  check((await text("#calc-saved")).includes("version 2, pending"), `a change is pending: "${await text("#calc-saved")}"`);
  let ready = "";
  for (let i = 0; i < 40 && !ready.includes("ready"); i++) {
    await sleep(1000);
    await openCalc("S2 doubled");
    ready = await text('#calc-versions-table tr[data-version="2"]');
  }
  check(ready.includes("ready"), `version 2 computed beside the live one: "${ready.slice(0, 120)}"`);
  await p.click('#calc-versions-table tr[data-version="2"] .v-diff');
  await p.waitForSelector("#calc-diff-card", { timeout: T });
  check((await text("#calc-diff-card")).includes("values move"), `the diff: "${(await text("#calc-diff-card")).slice(0, 120)}"`);
  await shot("calcs-diff");
  // #568: which version is live while another is computed; any version's code as text, against another
  const live = await text("#calc-live");
  check(live.includes("Version 1 is live") && live.includes("Version 2 is being computed") && live.includes("stays live"), `the page says which version is live: "${live}"`);
  await p.click('#calc-versions-table tr[data-version="2"] .v-code');
  await p.waitForSelector("#calc-code-text", { timeout: T });
  check((await text("#calc-code-text")).includes("e * 3"), "version 2's code is read as text");
  await p.selectOption("#calc-code-against", "1");
  await p.waitForSelector("#calc-code-diff", { timeout: T });
  const lines = await p.$$eval("#calc-code-diff div", (l) => l.map((d) => d.textContent));
  check(lines.some((l) => l.startsWith("+") && l.includes("e * 3")) && lines.some((l) => l.startsWith("-") && l.includes("e *")), `compared with version 1 as text: ${JSON.stringify(lines)}`);
  await shot("568-code-compare-and-live-version");
  // a rule's pending version: each unit and period it adds or removes, by name (the server's answer is stood in for
  // here: tests/test_single_calcs_read_and_remove.py checks what it holds)
  await p.route("**/calcs/*/diff?version=2", (route) => route.fulfill({ contentType: "application/json", body: JSON.stringify({
    shape: "periods", version: 2, from_version: 1, added: 1, removed: 1, changed: 0, not_judged: {},
    added_periods: [{ dis: "AHU-1 zone temp", start: 1780000000, end: null, open: true }],
    removed_periods: [{ dis: "AHU-2 zone temp", start: 1780000000, end: 1780003600, open: false }], changed_periods: [] }) }));
  await p.click('#calc-versions-table tr[data-version="2"] .v-diff');
  await p.waitForSelector('#calc-diff-card [data-list="Periods it adds"]', { timeout: T });
  const adds = await text('#calc-diff-card [data-list="Periods it adds"]');
  check(adds.includes("AHU-1 zone temp") && adds.includes("to now") && (await text('#calc-diff-card [data-list="Periods it removes"]')).includes("AHU-2 zone temp"), `the periods it adds and removes are named: "${adds}"`);
  await p.unroute("**/calcs/*/diff?version=2");
  await p.click('#calc-versions-table tr[data-version="2"] .v-accept');
  await reason("checked the diff");
  await p.waitForSelector('#calc-versions-table tr[data-version="2"][data-state="current"]', { timeout: T });
  check(true, "version 2 accepted: current");
  await p.click('#calc-versions-table tr[data-version="1"] .v-rollback');
  await reason("back to doubling");
  await p.waitForSelector('#calc-versions-table tr[data-version="1"][data-state="current"]', { timeout: T });
  check(await p.isVisible('#calc-versions-table tr[data-version="2"][data-state="superseded"]'), "rolled back: version 1 current again, 2 superseded");
  check((await text("#calc-live")).includes("Version 1 is live"), "after the rollback the page says version 1 is live");

  // #568: switched off, then deleted (the box says what goes with it), then brought back
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector('#calc-list tr[data-name="S1 kWh x10"]', { timeout: T });
  await openCalc("S1 kWh x10");
  await p.click("#calc-switch-off");
  await reason("not needed this month");
  await p.waitForSelector("#calc-switch-on", { timeout: T });
  check(await p.isHidden("#calc-switch-off"), "switched off: the button to switch it on shows");
  await p.click("#calc-delete");
  await p.waitForSelector("#calc-delete-says", { timeout: T });
  const box = await text("#calc-delete-says");
  check(box.includes("put aside for 7 days") && box.includes("values already in them stay"), `the delete box says what goes and what stays: "${box}"`);
  await shot("568-delete-box");
  await reason("tidy up");
  await p.waitForSelector("#calc-deleted tr[data-calc]", { timeout: T });
  check(!(await p.isVisible('#calc-list tr[data-name="S1 kWh x10"]')) && (await text("#calc-deleted")).includes("S1 kWh x10"), "deleted: gone from the list, kept under Deleted calculations");
  await p.click("#calc-deleted .calc-restore");
  await reason("needed after all");
  await p.waitForSelector('#calc-list tr[data-name="S1 kWh x10"]', { timeout: T });
  check(true, "restored: back in the list");

  // the KPIs view: two axes. The data status (four states, neutral, a shape and a word, each one click from
  // Explain); the goal result only beside a good or uncertain figure; each filtered and sorted apart; rolled up.
  await p.click("a[data-cview=kpi]");
  await p.waitForSelector("#calc-extra table.kpi-marks", { timeout: T });
  const siteRows = () => p.$$eval("#calc-extra tr[data-site]", (l) => l.map((tr) => ({
    kpi: tr.dataset.kpi, site: tr.dataset.site, status: tr.dataset.status, goal: tr.dataset.goal,
    mark: (tr.querySelector(".data-mark") || {}).textContent || "", goalText: tr.querySelector(".goal-cell").textContent,
    why: tr.querySelector(".mark-why").textContent })));
  let rows = await siteRows();
  const states = [...new Set(rows.map((r) => r.status))].sort();
  check(JSON.stringify(states) === JSON.stringify(["failed", "good", "uncertain", "waiting"]), `the four data states: ${states}`);
  const shapes = { failed: "✕", uncertain: "◐", good: "●", waiting: "○" };
  check(rows.every((r) => r.mark.trim() === `${shapes[r.status]} ${r.status}`), "each data status has its shape and its word");
  const goals = [...new Set(rows.filter((r) => r.goal).map((r) => r.goal))].sort();
  check(JSON.stringify(goals) === JSON.stringify(["near", "outside", "within"]), `the three goal results: ${goals}`);
  check(rows.filter((r) => r.goal).every((r) => ["good", "uncertain"].includes(r.status) && r.goalText.trim() === r.goal),
    "a goal result shows only beside a good or uncertain figure");
  const silent = rows.filter((r) => ["failed", "waiting"].includes(r.status));
  check(silent.length >= 3 && silent.every((r) => !r.goal && !r.goalText.trim() && !/outside|within|near/.test(r.why)),
    `failed and waiting show no goal result at all: ${JSON.stringify(silent.map((r) => [r.kpi, r.site, r.goalText]))}`);
  const s1 = rows.find((r) => r.kpi === "Daily kWh" && r.site === "S1");
  check(s1.status === "uncertain" && s1.goal === "outside", "an uncertain site still shows its goal result (S1: uncertain, outside)");
  const s4 = rows.find((r) => r.kpi === "S4 kWh");
  check(s4.status === "failed" && s4.why.startsWith("the calc is failing"), `a failing calc with a goal: failed, no goal: "${s4.why.slice(0, 80)}"`);
  check(rows.find((r) => r.kpi === "S4 temp").why.startsWith("not run yet"), "waiting: not run yet");
  const roll = async (k) => (await text(`#calc-extra tr.kpi-head[data-kpi="${k}"] .rollup-says`)).trim();
  check(await roll("Daily kWh") === "all 3 sites computed (1 of them uncertain), 1 outside goal, 1 near, 1 within", `the roll-up: "${await roll("Daily kWh")}"`);
  check((await roll("All kWh")).startsWith("1 of 4 sites not computed (1 failed); of the 3 computed (1 of them uncertain)"),
    `the roll-up with a site not computed: "${await roll("All kWh")}"`);
  await shot("calcs-kpi-marks");
  // filtered by each axis
  await p.selectOption("#calc-kpi-data", "failed");
  await p.waitForFunction(() => [...document.querySelectorAll("#calc-extra tr[data-site]")].every((tr) => tr.dataset.status === "failed"), null, { timeout: T });
  rows = await siteRows();
  check(rows.length === 2 && rows.every((r) => r.site === "S4"), `filtered to failed: ${JSON.stringify(rows.map((r) => [r.kpi, r.site]))}`);
  await p.selectOption("#calc-kpi-data", "");
  await p.selectOption("#calc-kpi-goal", "outside");
  await p.waitForFunction(() => [...document.querySelectorAll("#calc-extra tr[data-site]")].every((tr) => tr.dataset.goal === "outside"), null, { timeout: T });
  rows = await siteRows();
  check(rows.length >= 1 && rows.every((r) => r.goal === "outside" && r.status !== "failed"), `filtered to outside: ${JSON.stringify(rows.map((r) => [r.kpi, r.site, r.status]))}`);
  await shot("calcs-kpi-filtered");
  await p.selectOption("#calc-kpi-goal", "");
  // sorted by each axis
  const order = async (k) => (await siteRows()).filter((r) => r.kpi === k).map((r) => r.site).join(",");
  await p.selectOption("#calc-kpi-sort", "data");
  await p.waitForFunction(() => document.querySelector('#calc-extra tr[data-kpi="All kWh"][data-site]').dataset.site === "S4", null, { timeout: T });
  check(await order("All kWh") === "S4,S1,S2,S3", `sorted by data status, worst first: ${await order("All kWh")}`);
  await p.selectOption("#calc-kpi-sort", "goal");
  const daily = () => [...document.querySelectorAll('#calc-extra tr[data-kpi="Daily kWh"][data-site]')].map((tr) => tr.dataset.goal).join(",");
  await p.waitForFunction(`(${daily})() === "outside,near,within"`, null, { timeout: T });
  check(await order("Daily kWh") === "S1,S3,S2", `sorted by goal result, outside first: ${await order("Daily kWh")}`);
  await p.selectOption("#calc-kpi-sort", "site");
  // each data status one click from Explain
  for (const m of ["good", "uncertain", "waiting"]) {
    await p.click("a[data-cview=kpi]");
    await p.waitForSelector(`#calc-extra .data-mark[data-status=${m}]`, { timeout: T });
    await p.click(`#calc-extra .data-mark[data-status=${m}]`);
    await p.waitForSelector("#calc-explain:not([hidden]) #explain-title", { timeout: T });
    check((await text("#explain-title")).startsWith("Explain:") && (await text("#explain-title")).includes("day"),
      `a${m === "uncertain" ? "n" : ""} ${m} status opens Explain: "${await text("#explain-title")}"`);
  }
  await shot("calcs-explain");
  await p.click("a[data-cview=kpi]");
  await p.waitForSelector('#calc-extra tr[data-kpi="S4 kWh"] .data-mark[data-status=failed]', { timeout: T });
  await p.click('#calc-extra tr[data-kpi="S4 kWh"] .data-mark[data-status=failed]');
  await p.waitForSelector("#explain-failed", { timeout: T });
  check((await text("#explain-failed")).includes("nope"), `a failed status opens Explain, which shows the error: "${await text("#explain-failed")}"`);

  // the dashboard tiles: both axes, the roll-up, and why in words
  await p.click("a[data-tab=dash]");
  await p.waitForSelector(".tile-kpi .data-mark", { timeout: T });
  const says = await p.$$eval(".tile-kpi .mark-says li", (l) => l.map((x) => x.textContent));
  check(says.some((x) => x.startsWith("S4: failed: the calc is failing") && x.includes("not computed since")),
    `the KPI tile says its calc is failing: ${JSON.stringify(says).slice(0, 200)}`);
  const tiles = await p.$$eval(".tile-kpi", (l) => l.map((t) => ({ roll: (t.querySelector(".rollup-says") || {}).textContent || "",
    rows: [...t.querySelectorAll("tbody tr")].map((tr) => [tr.dataset.site, tr.cells[2].textContent.trim(), tr.cells[3].textContent.trim()]) })));
  check(tiles.some((t) => t.roll === "1 of 1 site not computed (1 failed)" && JSON.stringify(t.rows) === JSON.stringify([["S4", "✕ failed", ""]])),
    `the failing tile: failed, no goal result: ${JSON.stringify(tiles)}`);
  check(tiles.some((t) => t.rows.some((r) => r[1] === "◐ uncertain" && r[2] === "outside")), "the other tile: uncertain beside its goal result");
  await shot("calcs-dash-tile");
  await p.click('.tile-kpi .data-mark[data-status="good"]');
  await p.waitForSelector("#view-calcs:not([hidden]) #explain-title", { timeout: T });
  check(true, "a tile's data status opens Explain in one click");

  // ---------------------------------------------------------------- operator: mute
  await login("operator@example.com");
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector(".alarm button.mute", { timeout: T });
  await p.click(".alarm button.mute");
  await p.waitForSelector("#mute-reason", { timeout: T });
  await p.fill("#mute-reason", "valve replaced Friday");
  // 8 s from now, to the second; never on :00, which the input would shorten to minutes (Playwright: "Malformed value")
  const end = await p.evaluate(() => { let t = Date.now() + 8000; if (new Date(t).getSeconds() === 0) t += 1000;
    return window.BalerChart.wall(t) + new Date(t).toISOString().slice(16, 19); });
  await p.fill("#mute-until", end);
  await p.click("#ui-dialog-ok");
  await p.waitForSelector(".alarm .mute-note", { timeout: T });
  const note = await text(".alarm .mute-note");
  check(note.startsWith("muted by operator@example.com until") && note.endsWith("valve replaced Friday"), `the fault says who muted it and until when: "${note}"`);
  check((await text("#muted-count")).startsWith("1 fault muted") && (await text("#alarms-info")).includes("1 muted"), "the alarms view counts the muted");
  await p.waitForSelector("#faults-list .fault-muted", { timeout: T });
  check((await text("#faults-list .fault-muted")).includes("muted by operator@example.com"), "fault history marks the muted fault");
  await p.click("#mute-audit summary");
  await p.waitForSelector("#mute-audit-table", { timeout: T });
  const audit = await text("#mute-audit-table");
  check(audit.includes("operator@example.com") && audit.includes("mute") && audit.includes("valve replaced Friday"), "the mute is in the audit beside the writes");
  await shot("calcs-mute");
  await sleep(9000);
  await p.click("#alarms-refresh");
  await p.waitForFunction(() => !document.querySelector(".alarm .mute-note") && !document.querySelector("#muted-count"), null, { timeout: T });
  check((await p.textContent(".alarm button.mute")) === "Mute", "the mute ended on its own at its end time");

  // ---------------------------------------------------------------- viewer
  await login("viewer@example.com");
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector('#calc-list tr[data-name="Fragile"]', { timeout: T });
  check(!(await p.isVisible("#calc-new")), "a viewer can't make a calc");
  await openCalc("Fragile");
  check(await p.isVisible("#calc-expr-hidden") && !(await p.$("#calc-form")) && !(await p.$("#calc-expr-ro")),
    "a viewer sees the calc's state and versions but not its expression");
  await shot("calcs-viewer");
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch(async (e) => {
  console.error(e);
  if (page && SHOTS) await page.screenshot({ path: `${SHOTS}/failed.png`, fullPage: true }).catch(() => {});
  console.error("page errors:", ERRS.join("; "));
  process.exit(1);
});
