// Headless browser smoke test of single-node's four daily screens, run by
// tests/test_single_ui_browser.py against a fresh server: first-run admin
// setup, a trend chart with data, a rule that fires and an alarm
// acknowledged, a console query that returns a grid, Axon converted in the console. Fails (exit 1) on any
// missed step, page error or request to another origin.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1 });
  const errs = [], external = [];
  p.on("pageerror", e => errs.push("pageerror " + e));
  let dropping = false;  // step 17 drops requests on purpose; the browser logs each as a console error
  p.on("console", m => { if (m.type() === "error" && !(/status of 404/.test(m.text()) && /\/tagging\/workbench/.test(m.location().url)) && !(dropping && /ERR_FAILED/.test(m.text()))) errs.push(m.text()); });
  // the UI uses its own dialogs: a native alert, confirm or prompt is a failure
  p.on("dialog", d => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  p.on("request", r => { if (!r.url().startsWith(BASE)) external.push(r.url()); });
  try {
    // 1. first run: the login screen offers to create the admin
    await p.goto(BASE + "/");
    await p.waitForSelector("#view-login:not([hidden])");
    await p.waitForFunction(() => document.querySelector("#login-title").textContent.includes("Create"));
    await p.fill("[name=email]", "admin@example.com");
    await p.fill("[name=password]", "smoke-pass-2026");
    await p.fill("[name=confirm]", "smoke-pass-2026");
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
    check((await p.textContent("#who")).includes("admin@example.com"), "first-run admin created and logged in");

    // 2. point browser: site > equip > point, a trend with samples
    await p.waitForSelector("#tree > ul > li");
    await p.click("#tree > ul > li:first-child > .node");
    await p.waitForSelector("#tree > ul > li:first-child > ul > li .node");
    await p.click('#tree .node:has-text("AHU-1")');
    await p.waitForSelector(".node.point");
    await p.click('.node.point:has-text("Discharge Air Temp"):not(:has-text("Setpoint"))');
    await p.click('[data-range="7d"]');  // "today" in the site's zone can be minutes old
    await p.waitForFunction(() => /[1-9]\d* samples/.test(document.querySelector("#chart-msg").textContent), null, { timeout: T });
    const n = await p.evaluate(() => { const c = document.querySelector("#chart"); return c._chart ? c._chart.series.reduce((a, s) => a + s.t.length, 0) : 0; });
    check(n > 0, `trend chart drawn with ${n} samples`);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-trend.png" });

    // 3. alarms: a rule from the form, run now, the alarm acknowledged
    await p.click("a[data-tab=alarms]");
    await p.click("#rule-new");
    await p.fill("#rule-form [name=name]", "DAT high (smoke)");
    await p.fill("#rule-form [name=filter]", "discharge and air and temp and sensor");
    await p.fill("#rule-form [name=code]", "latest > 0");
    await p.selectOption("#rule-form [name=severity]", "critical");
    await p.click("#rule-form button[type=submit]");
    await p.waitForFunction(() => document.querySelector("#rule-form-msg").textContent.includes("saved"), null, { timeout: T });
    await p.click('.rule button:has-text("Run now")');
    await p.waitForFunction(() => document.querySelectorAll(".alarm").length > 0, null, { timeout: T });
    const open = await p.$$eval(".alarm", l => l.length);
    await p.click(".alarm button.ack");
    await p.waitForFunction(() => /acked/.test(document.querySelector("#alarm-list").textContent), null, { timeout: T });
    const acked = await p.evaluate(async () => {
      const r = await fetch("/alarms?state=all", { headers: { Authorization: "Bearer " + localStorage.getItem("baler.token") } });
      const j = await r.json(); return (j.alarms || j).filter(a => a.acked_at && a.acked_by).length;
    });
    check(open > 0 && acked === 1, `rule fired ${open} alarm(s); one acknowledged, by a named user, per the API`);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-alarms.png" });

    // 4. console: Python returns a grid, shown as a table
    await p.click("a[data-tab=console]");
    await p.waitForSelector("#view-console:not([hidden])");
    await p.fill("#code", "read_all('ahu')[['dis']]");
    await p.click("#run");
    await p.waitForFunction(() => !document.querySelector("#run").disabled && document.querySelector("#run-info").textContent
      && !/running/.test(document.querySelector("#run-info").textContent), null, { timeout: 90000 });
    const rows = await p.$$eval("#out table tbody tr", l => l.length);
    check(rows >= 2, `console query returned a grid of ${rows} rows`);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-console.png" });

    // 5. the console's "From Axon": Axon in, console Python out, and it runs
    await p.fill("#code", "readAll(ahu).keepCols([\"id\", \"dis\"])");
    await p.click("#from-axon");
    await p.waitForFunction(() => document.querySelector("#code").value.includes("read_all("), null, { timeout: T });
    await p.click("#run");
    await p.waitForFunction(() => !document.querySelector("#run").disabled && document.querySelector("#run-info").textContent
      && !/running/.test(document.querySelector("#run-info").textContent), null, { timeout: 90000 });
    const axonRows = await p.$$eval("#out table tbody tr", l => l.length);
    check(axonRows === rows, `Axon converted to ${await p.inputValue("#code")} and returned the same ${axonRows} rows`);

    // 6. API keys: made once, works as a Bearer token, refused once revoked
    await p.click("#tab-keys");
    // it starts as the least key: viewer, for a named person, 90 days, no site chosen (#596)
    await p.waitForSelector("#key-form [data-site]", { timeout: T });
    const start = await p.$eval("#key-form", (f) => [f.role.value, f.user.selectedOptions[0].textContent.includes("@"), f.days.value, f.never.checked,
      f.querySelectorAll("#key-sites input:checked").length].join());
    check(start === "viewer,true,90,false,0", `a new key starts as viewer, a person, 90 days, no site (${start})`);
    await p.fill("#key-form input[name=name]", "smoke key");
    await p.click("#key-form button[type=submit]");
    const every = p.locator("#key-form [data-every-site]");
    check(/at least one site/.test(await every.evaluate((x) => x.validationMessage)) && await p.isHidden("#key-new"), "no site chosen: no key is made, and it says why");
    if (SHOTS) await p.waitForTimeout(600);  // the browser fades its message in
    if (SHOTS) await p.screenshot({ path: SHOTS + "keys-1-new-form.png" });
    await every.check();
    await p.click("#key-form button[type=submit]");
    await p.waitForSelector("#ui-dialog-ok:has-text('every site')", { timeout: T });
    if (SHOTS) await p.screenshot({ path: SHOTS + "keys-2-every-site-confirm.png" });
    await p.click("#ui-dialog-cancel");
    check(await p.isHidden("#key-new"), "every site not confirmed: no key is made");
    await p.click("#key-form button[type=submit]");
    await p.click("#ui-dialog-ok:has-text('every site')");
    await p.waitForSelector("#key-new:not([hidden])", { timeout: T });
    const key = await p.inputValue("#key-value");
    // one for one site, for nobody, that never expires: each is marked
    await p.waitForFunction(() => document.querySelector("#key-form").name.value === "" && document.querySelector("#key-form").user.value
      && !document.querySelector("#key-sites input:checked"), null, { timeout: T });
    await p.fill("#key-form input[name=name]", "one site key");
    await p.locator("#key-form [data-site]").first().check();
    await p.check("#key-form [name=never]");
    await p.selectOption("#key-form [name=user]", "nobody");
    const siteDis = await p.locator("#key-form [data-site]").first().getAttribute("data-site");
    await p.click("#key-form button[type=submit]");
    const one = p.locator('#key-list tr[data-key="one site key"]');
    await one.waitFor({ timeout: T });
    check((await one.textContent()).includes(siteDis) && (await one.locator(".warn").allTextContents()).join() === "nobody,never",
      "the list names the key's site, and marks no owner and no expiry");
    if (SHOTS) await p.screenshot({ path: SHOTS + "keys-3-list.png" });
    // from outside the page: the 401 is the point, not a page error
    const status = async (k) => (await p.request.get(BASE + "/auth/me", { headers: { Authorization: "Bearer " + k } })).status();
    check(await status(key) === 200, "a new API key authenticates");
    await p.click('#key-list tr[data-key="smoke key"] button[data-revoke]');
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /revoked/.test(document.querySelector("#key-list").textContent), null, { timeout: T });
    check(await status(key) === 401, "the revoked key is refused at once");
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-keys.png" });
    // a disabled person's key is refused, and the page says so (#591)
    await p.evaluate(async () => {
      const call = (m, path, body) => fetch(path, { method: m, body: JSON.stringify(body), headers: { "Content-Type": "application/json",
        Authorization: "Bearer " + localStorage.getItem("baler.token") } }).then((r) => r.json());
      const u = await call("POST", "/auth/users", { email: "leaver@example.com", role: "viewer" });
      await call("POST", "/auth/api-keys", { name: "leaver key", user: u.id });
      await call("PATCH", "/auth/users/" + u.id, { disabled: true });
      await call("POST", "/auth/api-keys", { name: "short key", expires_in_days: 5 });
    });
    await p.click("a[data-tab=jobs]");
    await p.click("#tab-keys");
    const leaver = p.locator('#key-list tr[data-key="leaver key"]');
    await leaver.waitFor({ timeout: T });
    const said = await leaver.textContent();
    check(await leaver.locator("[data-revoke]").evaluate((b) => b.getBoundingClientRect().right <= innerWidth), "its Revoke button is still in view");
    check(/not usable: owner disabled/.test(said) && /works again if they are enabled/.test(said) && !/active/.test(said),
      "a disabled person's key reads as not usable, and what enabling them does");
    check(/expires soon/.test(await p.textContent('#key-list tr[data-key="short key"]')), "a key in its last 14 days says it expires soon");
    if (SHOTS) await p.screenshot({ path: SHOTS + "keys-4-owner-disabled.png" });
    // the audit names the Console runs above and a refused sign-in, and says what an address behind a proxy is (#599)
    const no = await p.request.post(BASE + "/auth/login", { data: { email: "leaver@example.com", password: "not the password" } });
    check(no.status() === 401, "a disabled person can't sign in");
    await p.click("a[data-tab=users]");
    await p.click("#user-audit-box summary");
    await p.waitForSelector("#user-signin-rows", { timeout: T });
    const audit = await p.textContent("#user-signins");
    check(/Console run/.test(audit) && /characters, SHA-256/.test(audit) && !/read_all/.test(audit), "the audit shows Console runs, not their text");
    check(/account disabled\s*leaver@example.com/.test(audit), "a disabled person's sign-in is labelled so");
    check(/Behind a proxy/.test(await p.textContent("#user-audit-box")), "it says what From is behind a proxy");
    if (SHOTS) await p.locator("#user-audit-box").screenshot({ path: SHOTS + "audit-1-runs-and-disabled.png" });
    await p.selectOption("#user-signins-event", "Console run");
    await p.waitForFunction(() => !/account disabled/.test(document.querySelector("#user-signin-rows").textContent), null, { timeout: T });
    const kinds = await p.$$eval("#user-signin-rows tbody td:nth-child(2)", (l) => [...new Set(l.map((x) => x.textContent))].join());
    check(kinds === "Console run", `one kind of entry can be shown alone (${kinds})`);
    if (SHOTS) await p.locator("#user-audit-box").screenshot({ path: SHOTS + "audit-2-one-kind.png" });

    // 7. a scheduled job: saved from the Jobs tab, run now, computes a derived point
    await p.click("a[data-tab=jobs]");
    await p.fill("#job-form input[name=name]", "smoke job");
    await p.fill("#job-form input[name=schedule]", "every 1h");
    await p.fill("#job-form textarea[name=code]",
      "pts = read_all('discharge and air and temp and sensor')\n" +
      "his = his_read(list(pts['id']), last_run or '2000-01-01', now)\n" +
      "derive('Smoke mean discharge', his.mean(axis=1))\nprint(f'{len(his)} rows')");
    await p.click("#job-form button[type=submit]");
    await p.waitForSelector('#job-list tr[data-job="smoke job"]', { timeout: T });
    await p.click('#job-list tr[data-job="smoke job"] button[data-run]');
    await p.waitForFunction(() => /smoke job: ok/.test(document.querySelector("#job-out").textContent), null, { timeout: T });
    await p.waitForFunction(() => /ok: \d+ rows/.test(document.querySelector('#job-list tr[data-job="smoke job"]').textContent),
      null, { timeout: T });
    const derived = await p.evaluate(async () => {
      const tok = localStorage.getItem("baler.token");
      const r = await fetch("/api/read?filter=" + encodeURIComponent('derived and dis=="Smoke mean discharge"'),
        { headers: { Accept: "application/json", Authorization: "Bearer " + tok } });
      return r.json();
    });
    check(derived.rows.length === 1, "a job saved and run from the Jobs tab wrote a derived point");
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-jobs.png" });

    // 8. alarm notifications: a webhook target added from the Alarms tab, its Test reaches the receiver
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector("#notify:not([hidden])", { timeout: T });
    await p.fill("#notify-form input[name=name]", "smoke hook");
    await p.fill("#notify-form input[name=target]", process.env.HOOK);
    await p.click("#notify-form button[type=submit]");
    await p.waitForSelector('#notify-list tr[data-target="smoke hook"]', { timeout: T });
    const secretShown = /secret \(shown once\)/.test(await p.textContent("#notify-secret"));
    await p.click('#notify-list tr[data-target="smoke hook"] button[data-test]');
    await p.waitForFunction(() => /Test sent to smoke hook/.test(document.querySelector("#notify-msg").textContent),
      null, { timeout: T });
    check(secretShown, "a webhook target added from the Alarms tab, its secret shown once, and its test sent");
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-notify.png" });

    // 9. a starter rule from the library becomes an ordinary rule
    await p.waitForSelector("#rule-lib:not([hidden]) #rule-lib-pick option[value=dat_deviation]", { timeout: T, state: "attached" });
    await p.selectOption("#rule-lib-pick", "dat_deviation");
    await p.click("#rule-lib-add");
    await p.waitForFunction(() => /Discharge air temperature off setpoint/.test(document.querySelector("#rule-list").textContent),
      null, { timeout: T });
    check(true, "a starter rule added from the library shows in the rule list");

    // 10. a dashboard assembled without code: KPI per site + roll-up, a chart, a table; the site picker narrows it
    const made = await p.evaluate(async () => {  // a KPI per site, as a job would write it
      const r = await fetch("/script/run", { method: "POST", headers: { "Content-Type": "application/json",
        Authorization: "Bearer " + localStorage.getItem("baler.token") }, body: JSON.stringify({ code:
        // one value a site a day, stamped at the start of the site's day: what a KPI is (#412; both sites are in New York)
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=2, freq='D')\n" +
        "for _, s in read_all('site').iterrows():\n" +
        "    kpi('Smoke energy', pd.Series([0.0, 70.0 if s['dis'].startswith('River') else 30.0], index=idx), site=s, unit='kWh')\n" }) });
      return (await r.json()).ok;
    });
    await p.click("a[data-tab=dash]");
    await p.click("#dash-new");
    await p.fill("#dash-form input[name=name]", "Smoke portfolio");
    await p.selectOption("#dash-form select[name=range]", "pastWeek");
    await p.waitForSelector('#dash-form select[name=t_kpi] option', { state: "attached", timeout: T });
    await p.selectOption("#dash-form select[name=t_type]", "kpi");
    await p.selectOption("#dash-form select[name=t_kpi]", "Smoke energy");
    await p.click("#tile-add-btn");
    await p.selectOption("#dash-form select[name=t_type]", "chart");
    await p.fill("#dash-form input[name=t_title]", "Discharge air");
    await p.fill("#dash-form input[name=t_filter]", "discharge and air and temp and sensor");
    await p.click("#tile-add-btn");
    await p.selectOption("#dash-form select[name=t_type]", "table");
    await p.fill("#dash-form input[name=t_title]", "AHUs");
    await p.fill("#dash-form input[name=t_filter]", "ahu");
    await p.click("#tile-add-btn");
    await p.click("#dash-form button[type=submit]");
    await p.waitForSelector("#dash-tiles .tile-kpi .kpi-big", { timeout: T });
    await p.waitForFunction(() => document.querySelector("#tile-chart-1") && document.querySelector("#tile-chart-1")._chart,
      null, { timeout: T });
    const kpiAll = await p.textContent("#dash-tiles .tile-kpi .kpi-big");
    const ahuRows = await p.$$eval("#dash-tiles .tile-table tbody tr", (l) => l.length);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-dashboard.png", fullPage: true });
    check(made && /^100\b/.test(kpiAll.trim()) && ahuRows >= 2,
      `a dashboard built in the UI shows a KPI rolled up across sites (${kpiAll.trim()}), a chart and a table`);
    const north = await p.$eval("#dash-sites", (s) => [...s.options].find((o) => o.text === "Northgate Clinic").value);
    await p.selectOption("#dash-sites", [north]);
    await p.click("#dash-apply");
    await p.waitForFunction(() => /^30\b/.test(document.querySelector("#dash-tiles .tile-kpi .kpi-big").textContent.trim()),
      null, { timeout: T });
    // one unit as well (#496): in the link, and in the report, which names it
    const unit = await p.$eval("#dash-equips", (s) => ({ id: s.options[0].value, dis: s.options[0].text }));
    await p.selectOption("#dash-equips", [unit.id]);
    await Promise.all([p.waitForResponse((r) => r.url().includes("equips=")), p.click("#dash-apply")]);
    await p.waitForFunction((id) => document.querySelector("#dash-equips").value === id && !/loading/.test(document.querySelector("#dash-msg").textContent), unit.id, { timeout: T });
    const link = await p.evaluate(() => location.hash);
    const popup = p.waitForEvent("popup");
    await p.click("#dash-print");
    const rep = await popup;
    await rep.waitForFunction(() => /Smoke portfolio/.test(document.body ? document.body.textContent : ""), null, { timeout: T });
    const repText = await rep.textContent("body");
    await rep.close();
    check(link.includes("sites=") && link.includes("equips=") && repText.includes(`1 site (Northgate Clinic), 1 unit (${unit.dis})`) && !/Riverside Hospital/.test(repText),
      "the site picker narrows the dashboard to one site and one unit, the link keeps them, and the report shows only those");

    // 11. fault history: the step-3 rule given a cost per hour; its alarm shows as hours, cost and a timeline bar
    await p.click("a[data-tab=alarms]");
    await p.click('.rule:has-text("DAT high (smoke)") button:has-text("Edit")');
    await p.fill("#rule-form [name=cost_per_hour]", "20");
    await p.click("#rule-form button[type=submit]");
    await p.waitForFunction(() => document.querySelector("#rule-form-msg").textContent.includes("saved"), null, { timeout: T });
    await p.click("#alarms-refresh");
    const row = '#faults-list tr[data-fault^="DAT high (smoke)|"]';
    await p.waitForFunction((sel) => { const r = document.querySelector(sel); return r && r.cells[4].textContent !== ""; },
      row, { timeout: T });
    const segs = await p.$$eval(row + " .timeline .seg", (l) => l.length);
    const cells = await p.$$eval(row + " td", (l) => l.map((td) => td.textContent));
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-faults.png", fullPage: true });
    check(segs >= 1 && /AHU/.test(cells[1]) && cells[4] !== "",
      `fault history shows the rule's alarm per equip with hours, cost and a timeline (${cells.slice(0, 5).join(" | ")})`);

    // 12. the same rule over stored history: tested over 30 days before saving anything, then backfilled
    await p.click("#rule-history");
    // its verdict is by unit (#471, rule_verdict): "Judged n of m units: in fault k of n judged, ..." under the run's line
    await p.waitForFunction(() => /in fault \d+ of \d+ judged/.test((document.querySelector("#rule-test-out .rule-verdict-head") || {}).textContent || ""),
      null, { timeout: T });
    const tested = await p.textContent("#rule-test-out");
    await p.click("#rule-backfill");
    await p.waitForFunction(() => /Backfilled \d+ faults/.test((document.querySelector("#rule-history-msg") || {}).textContent || ""),
      null, { timeout: T });
    await p.waitForFunction(() => /\(backfilled\)/.test(document.querySelector("#faults-list").textContent), null, { timeout: T });
    const alarmCount = await p.$$eval(".alarm", (l) => l.length);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-backfill.png", fullPage: true });
    check(/in fault 1 of \d+ judged/.test(tested) && alarmCount === 1,
      `a rule tested over 30 days of history (${tested.replace(/\s+/g, " ").trim()}), then backfilled into fault history, not the alarm list`);

    // 13. energy: a default tariff added, the portfolio's kWh and cost per site, a baseline compared
    await p.click("a[data-tab=energy]");
    await p.waitForSelector("#en-admin:not([hidden])", { timeout: T });
    await p.fill("#tariff-form input[name=name]", "Smoke flat");
    await p.fill("#tariff-form input[name=energy_rate]", "0.1");
    await p.check("#tariff-form input[name=default]");
    await p.click("#tariff-form button[type=submit]");
    await p.waitForSelector('#tariff-list tr[data-tariff="Smoke flat"]', { timeout: T });
    await p.selectOption("#en-range", "pastWeek");
    await p.click("#en-show");
    await p.waitForFunction(() => { const r = document.querySelector('#en-table tr[data-site="Riverside Hospital"]');
      return r && r.cells[4].textContent !== "–"; }, null, { timeout: T });
    const num = (x) => Number(x.replace(/,/g, ""));
    const er = await p.$$eval('#en-table tr[data-site="Riverside Hospital"] td', (l) => l.map((td) => td.textContent));
    const nr = await p.$$eval('#en-table tr[data-site="Northgate Clinic"] td', (l) => l.map((td) => td.textContent));
    await p.selectOption("#bl-site", { label: "Riverside Hospital" });
    const week = await p.evaluate(() => [7, 0].map((n) => BalerChart.wall(Date.now() - n * 86400e3).slice(0, 10)));
    await p.fill("#bl-from", week[0]);
    await p.fill("#bl-to", week[1]);
    await p.click("#bl-run");
    await p.waitForSelector("#bl-result", { timeout: T });
    check(/share \d days? \(/.test(await p.textContent("#bl-overlap")), "a baseline overlapping the period says so");
    const bl = await p.textContent("#bl-result");
    const blOut = await p.textContent("#bl-out");
    const blFails = await p.$$eval('#bl-checks tr.fails td:first-child', (l) => l.map((td) => td.textContent));
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-energy.png", fullPage: true });
    check(num(er[2]) > 0 && Math.abs(num(er[4]) - num(er[2]) * 0.1) < 0.02 * num(er[2]) * 0.1 + 0.01
      && Math.abs(num(er[2]) - 2 * num(nr[2])) < 0.01 * num(er[2])
      && /^Not reliable enough to report savings: baseline days \d \(needs ≥ 14\)/.test(bl) && /Model: /.test(blOut) && blFails.includes("baseline days"),
      `energy per site from its meter with a default tariff (${er[0]} ${er[2]} kWh, cost ${er[4]}); a week's baseline: "${bl.slice(0, 70)}"`);

    // 14. first run of the rule packs: the banner offers the rules that fit, they're switched on and run over history
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector("#packs-banner:not([hidden])", { timeout: T });
    const offer = await p.textContent("#packs-banner-text");
    await p.click("#packs-open");
    await p.waitForSelector('#packs-list details[data-pack="ahu"]', { timeout: T });
    const ticked = await p.$$eval("#packs-list input[data-rule]:checked", (l) => l.length);
    await p.selectOption("#packs-days", "30");
    await p.click("#packs-apply");
    await p.waitForFunction(() => document.querySelector("#packs-msg").dataset.done === "1", null, { timeout: 120000 });
    const applied = await p.textContent("#packs-msg");
    await p.waitForFunction(() => /AHU discharge air off setpoint/.test(document.querySelector("#rule-list, .rules")
      ? document.body.textContent : ""), null, { timeout: T });
    const faultRows = await p.$$eval("#faults-list tr[data-fault]", (l) => l.length);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-packs.png", fullPage: true });
    check(/^\d+ rules apply/.test(offer.trim()) && ticked > 0 && new RegExp(`^${ticked} rules on`).test(applied)
      && !/failed/.test(applied) && faultRows >= 1,
      `first run: "${offer.trim()}"; ${applied.trim()}; fault history has ${faultRows} rows`);

    // 15. records by hand: a site, an AHU stamped from a template, its tags edited, its points bulk-edited, history kept
    await p.click("a[data-tab=points]");
    await p.click("#rec-new-site");
    await p.fill("#rec-site-name", "Smoke Annex");
    // #485: the floor area has a field, and tags typed as text take a unit with or without a space; the form says what it reads
    await p.fill("#rec-site-area", "20000");
    const reads = [];
    for (const typed of ["area:20000 ft² geoCity:Boston", "area:20000ft² geoCity:Boston", "area:20,000 ft2, geoCity:Boston", "floors:3 meter elec load:5 kW", "critical 7up",
      "ids:101,102,103 codes:100,200,3", "a:20,000 ft² b:1,234.5 kW c:-20,000 Btu/h d:.5 kW"]) {
      await p.fill("#rec-site-area", "");
      await p.fill("#rec-site-tags", typed);
      reads.push(await p.textContent("#rec-will-save"));
    }
    check(reads[0] === 'Will save: area 20,000 ft², geoCity "Boston", tz "New_York"' && reads[1] === reads[0] && /^Will save: area 20,000 ft2, geoCity "Boston"/.test(reads[2])
      && /^Will save: floors 3, meter, elec, load 5 kW/.test(reads[3]) && /^"7up" isn't a tag/.test(reads[4])
      && /^Will save: ids "101,102,103", codes "100,200,3", tz/.test(reads[5])
      && /^Will save: a 20,000 ft², b 1,234.5 kW, c -20,000 Btu\/h, d 0.5 kW, tz/.test(reads[6]), `the site form says what it will save [${reads.join(" | ")}]`);
    await p.fill("#rec-site-tags", "area:20000 ft² geoCity:Boston");  // the form's old example, typed exactly
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-new-site.png", fullPage: true });
    await p.click("#rec-site-create");
    await p.waitForSelector('#tree .node:has-text("Smoke Annex")', { timeout: T });
    // #487: the new site is the one selected, and the add form names it
    await p.waitForFunction(() => /now selected/.test((document.querySelector("#rec-msg") || {}).textContent || ""), null, { timeout: T });
    check(await p.textContent("#point-title") === "Smoke Annex", "a site just created is the one selected");
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-site-created.png", fullPage: true });
    const siteTags = Object.fromEntries((await p.$$eval("#tags tr", (l) => l.map((r) => [...r.children].map((c) => c.textContent)))));
    check(/^20,?000 ft²$/.test(siteTags.area) && siteTags.geoCity === "Boston" && !("ft" in siteTags), `the area is saved with its unit and no stray tag [area ${siteTags.area}]`);
    await p.click("#rec-add-equip");
    await p.waitForSelector("#rec-tpl", { timeout: T });
    check((await p.textContent("#rec-panel h3")) === "New equipment on site Smoke Annex", "the add form names the site it adds to");
    await p.selectOption("#rec-tpl", { label: "Air handler (15 points)" });
    const sets = await p.textContent("#rec-will-save");  // #486: what the template sets, and where the time zone is from
    check(/^Will save: .*ahu.*; time zone New_York, from Smoke Annex; 15 points: .*Discharge Air Temp/.test(sets), `the create form lists what the template will set [${sets.slice(0, 120)}]`);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-template-sets.png", fullPage: true });
    await p.fill("#rec-equip-name", "AHU-X");
    await p.click("#rec-equip-create");
    await p.waitForFunction(() => /with 15 points/.test((document.querySelector("#rec-msg") || {}).textContent || ""), null, { timeout: T });
    await p.waitForFunction(() => document.querySelector("#point-title").textContent === "AHU-X", null, { timeout: T });
    // equipment that arrives while the tree is loaded (as a mapped controller does) is counted when Points is opened again
    const annex = () => [...document.querySelectorAll("#tree .node")].find((n) => /Smoke Annex/.test(n.textContent)).querySelector(".kd").textContent;
    await p.waitForFunction(`(${annex})() === "site · 1 equip"`, null, { timeout: T });
    await p.evaluate(async () => {
      const auth = { Authorization: "Bearer " + localStorage.getItem("baler.token"), "Content-Type": "application/json" };
      const g = await (await fetch("/api/read?filter=" + encodeURIComponent('site and dis=="Smoke Annex"'), { headers: { ...auth, Accept: "application/json" } })).json();
      await fetch("/records", { method: "POST", headers: auth, body: JSON.stringify({ kind: "equip", key: "hand/annex/late", dis: "Late unit", parent: "@" + g.rows[0].id.val, tags: {} }) });
    });
    await p.click("a[data-tab=dash]");
    await p.click("a[data-tab=points]");
    await p.waitForFunction(`(${annex})() === "site · 2 equips"`, null, { timeout: T });
    check(true, "the tree's count follows equipment added elsewhere, without a reload");
    await p.click("#rec-edit");
    await p.fill("#rec-add-tags", 'critical floor:"2"');
    // an edited row is in what it will save too, and a removed one
    const cell = p.locator("#rec-panel tbody tr:first-child input"), was = await cell.inputValue();
    await cell.fill("1,234 kW");
    const will = [await p.textContent("#rec-will-save")];
    await cell.fill(was);
    for (let i = 0; i < 2; i++) { await p.click("#rec-panel tbody tr:first-child button"); will.push(await p.textContent("#rec-will-save")); }
    check(/^Will save: \w+ 1,234 kW, critical, floor "2"$/.test(will[0]) && /^Will save: critical, floor "2", without \w+$/.test(will[1])
      && will[2] === 'Will save: critical, floor "2"', `the edit form says what each change will save [${will.join(" | ")}]`);
    await p.click("#rec-save");
    await p.waitForFunction(() => /saved: critical, floor/.test((document.querySelector("#rec-msg") || {}).textContent || ""), null, { timeout: T });
    const tagText = await p.textContent("#tags");
    await p.fill("#search", 'point and equipRef->dis=="AHU-X"');
    await p.click("#search-form button[type=submit]");
    await p.waitForSelector("#rec-bulk:not([hidden])", { timeout: T });
    const bulkLabel = await p.textContent("#rec-bulk");
    await p.click("#rec-bulk");
    await p.fill("#bulk-set", "commissioned");
    await p.click("#bulk-preview");
    await p.waitForFunction(() => /would change/.test(document.querySelector("#rec-msg").textContent), null, { timeout: T });
    const preview = await p.textContent("#rec-msg");
    await p.click("#bulk-apply");
    await p.waitForFunction(() => document.querySelector("#rec-msg").dataset.done === "1", null, { timeout: T });
    const bulkDone = await p.textContent("#rec-msg");
    await p.fill("#search", 'equip and dis=="AHU-X"');
    await p.click("#search-form button[type=submit]");
    await p.click('#tree .node:has-text("AHU-X")');
    await p.click("#rec-history");
    await p.waitForSelector("#rec-history-table", { timeout: T });
    const histRows = await p.$$eval("#rec-history-table tr", (l) => l.map((r) => r.textContent));
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-records.png", fullPage: true });
    check(/critical/.test(tagText) && /floor/.test(tagText) && /Edit all 15 matches/.test(bulkLabel)
      && /^15 records would change/.test(preview) && /changed 15 records/.test(bulkDone)
      && histRows.length >= 2 && histRows.every((r) => /admin@example\.com/.test(r)),
      `a site made by hand, an AHU stamped from a template (15 points), tags edited, 15 points bulk-edited (${bulkDone}), ${histRows.length} history rows`);

    // 15b. deleting the AHU takes its 15 points with it, after saying so, and the site stops listing it
    await p.click('#tree .node:has-text("AHU-X")');
    await p.waitForFunction(() => document.querySelector("#point-title").textContent === "AHU-X", null, { timeout: T });
    await p.click('#rec-tools button.danger:has-text("Delete")');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    const delAsk = await p.textContent("#ui-dialog");
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /deleted AHU-X/.test(document.body.textContent), null, { timeout: T });
    const after = await p.evaluate(async () => {
      const get = async (f) => (await (await fetch("/api/read?filter=" + encodeURIComponent(f), {
        headers: { Authorization: "Bearer " + localStorage.getItem("baler.token"), Accept: "application/json" } })).json()).rows;
      const site = (await get('site and dis=="Smoke Annex"'))[0];
      return { parts: JSON.stringify(site.brickHasPart || []), equips: (await get('equip and dis=="AHU-X"')).length,
               points: (await get('point and dis->startsWith("AHU-X")')).length };
    });
    check(/and the 15 records under it/.test(delAsk) && !/AHU-X/.test(after.parts) && after.equips === 0 && after.points === 0,
      `delete AHU-X: "${delAsk.trim().slice(0, 90)}"; the site lists no part by that id, ${after.equips} equips and ${after.points} points left`);

    // 16. evidence for a hunting fault: the outside air damper planted at 12 minutes; trend, spectrum and words
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector('#faults-list tr[data-fault^="AHU valve or damper hunting"] .evidence-open', { timeout: T });
    await p.click('#faults-list tr[data-fault^="AHU valve or damper hunting"] .evidence-open');
    await p.waitForSelector("#evidence-spectrum .peak-label", { timeout: T });
    await p.waitForFunction(() => document.querySelector("#evidence-trend canvas.base"), null, { timeout: T });
    const evVerdict = await p.textContent("#evidence-verdict");
    const evWords = await p.textContent(".evidence-words");
    const evPeak = await p.textContent("#evidence-spectrum .peak-label");
    // a fault with more than one occurrence offers each; the smoke data has one
    const occ = await p.$$eval("#evidence-occ option", (l) => l.length);
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-evidence.png", fullPage: true });
    check(/^Hunting/.test(evVerdict) && /Oscillating every 12 min, ±\d/.test(evWords) && /cycles/.test(evWords)
      && /^peak 1[12]|^peak 12/.test(evPeak) && occ === 0,
      `evidence: ${evVerdict.trim()}; ${evWords.trim().slice(0, 120)}; spectrum "${evPeak}"`);

    // 17. QA fixes. (a) the alarm list opens on what is open now; cleared alarms only under "all"; an empty state
    const rules = await p.evaluate(async () => (await (await fetch("/rules",
      { headers: { Authorization: "Bearer " + localStorage.getItem("baler.token") } })).json()));
    const smokeRule = (rules.rules || rules.data || rules).find((r) => r.name === "DAT high (smoke)");
    await p.evaluate(async (r) => {
      const H = { Authorization: "Bearer " + localStorage.getItem("baler.token"), "Content-Type": "application/json" };
      await fetch("/rules", { method: "POST", headers: H, body: JSON.stringify({ ...r, code: "latest < -1000" }) });
      await fetch(`/rules/${r.id}/run`, { method: "POST", headers: H });
    }, smokeRule);
    await p.click("a[data-tab=points]");
    await p.click("a[data-tab=alarms]");
    const def = await p.$eval("input[name=alarm-state]:checked", (e) => e.value);
    await p.waitForFunction(() => /open ·|^\d+ open/.test(document.querySelector("#alarms-info").textContent), null, { timeout: T });
    const openRows = await p.$$eval("#alarm-list .alarm", (l) => l.map((e) => e.className));
    await p.check("input[name=alarm-state][value=all]");
    await p.waitForFunction(() => /shown/.test(document.querySelector("#alarms-info").textContent), null, { timeout: T });
    const allClosed = await p.$$eval("#alarm-list .alarm.closed", (l) => l.length);
    await p.route("**/alarms?state=open", (r) => r.fulfill({ status: 200, contentType: "application/json", body: "[]" }));
    await p.check("input[name=alarm-state][value=open]");
    await p.waitForSelector("#alarms-empty", { timeout: T });
    const emptyText = await p.textContent("#alarms-empty");
    await p.unroute("**/alarms?state=open");
    check(def === "open" && openRows.every((c) => !/closed/.test(c)) && allClosed >= 1 && /Nothing is in alarm/.test(emptyText),
      `alarms open on "open now" (${openRows.length} open, none cleared); "all" adds ${allClosed} cleared; empty: "${emptyText}"`);

    // (b) a site's tool bar: real buttons only, no "null"
    await p.click("a[data-tab=points]");
    await p.fill("#search", "site");
    await p.click("#search-form button[type=submit]");
    await p.click("#tree .node >> nth=0");
    await p.waitForSelector("#rec-tools #rec-edit", { timeout: T });
    const bar = await p.textContent("#rec-tools");
    check(!/null|undefined/.test(bar) && /Add equipment here/.test(bar), `site tool bar reads "${bar.replace(/\s+/g, " ")}"`);

    // #410: words in a name, in any order; whose each match is; and what was searched when there is nothing
    const find = async (q) => { await p.fill("#search", q); await p.click("#search-form button[type=submit]");
      await p.waitForFunction(() => /match/.test(document.querySelector("#search-info").textContent), null, { timeout: T }); };
    await find("temp air discharge");
    const hit = await p.$$eval("#tree .node.point", (l) => l.map((x) => x.textContent));
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-search-words.png" });
    await find("defrost");
    const nothing = await p.textContent("#tree");
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-search-none.png" });
    check(hit.length > 1 && hit.every((x) => /(Hospital|Clinic|site)/i.test(x)) && /Nothing on any of your \d+ sites has "defrost" in its name/.test(nothing),
      `"temp air discharge" finds ${hit.length} points, each with its site ("${hit[0]}"); "defrost": "${nothing}"`);

    // (c) saved functions: the list survives a dropped request (it retries), and Save as function uses the in-page form
    let drops = 0;
    dropping = true;
    await p.route("**/script/functions", (r) => (r.request().method() === "GET" && drops++ < 1 ? r.abort() : r.continue()));
    await p.click("a[data-tab=console]");
    await p.fill("#code", "def smoke_twice(x):\n    return 2 * x\n");
    await p.click("#fn-save");
    await p.waitForSelector("#ui-dialog[open] [data-field=name]", { timeout: T });
    const fnName = await p.inputValue("#ui-dialog [data-field=name]");
    await p.fill("#ui-dialog [data-field=doc]", "doubles x");
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /smoke_twice/.test(document.querySelector("#fn-list").textContent), null, { timeout: T });
    const fnText = await p.textContent("#fn-list");
    await p.unroute("**/script/functions");
    dropping = false;
    check(drops >= 1 && fnName === "smoke_twice" && /doubles x/.test(fnText) && !/fetch|error/i.test(fnText),
      `Save as function through the page's own form saved ${fnName}; the list loaded after ${drops} dropped request(s)`);

    // (d) rule packs open from the Rules heading at any time; a fast rule says which of its points trend too coarsely
    await p.click("a[data-tab=alarms]");
    // the panel is far above the button: it opens in view with the focus, before the packs are even counted (#501)
    let answer; const held = new Promise((r) => { answer = r; });
    await p.route("**/rules/packs", async (r) => { await held; await r.continue(); });
    await p.click("#packs-browse");
    const inView = () => p.evaluate(() => { const t = document.querySelector("#packs-title").getBoundingClientRect();
      return t.top >= document.querySelector("#top").getBoundingClientRect().bottom - 1 && t.bottom <= innerHeight && document.activeElement.id === "packs-title"; });
    const early = await inView();
    answer();
    await p.waitForSelector('#packs-list input[data-rule="ahu_dat_hunting"]', { timeout: T });
    await p.unroute("**/rules/packs");
    const size = p.viewportSize(), spill = {};
    for (const width of [1440, 1280, 1024, 768, 390]) {  // no cell's text past its own edge, no panel past the page's
      await p.setViewportSize({ width, height: size.height });
      spill[width] = await p.evaluate(() => [...document.querySelectorAll("#packs-list details[open] td")].filter((c) => c.scrollWidth > c.clientWidth + 1).length
        + (document.querySelector("#packs").getBoundingClientRect().right > innerWidth ? 1 : 0));
      if (SHOTS && width !== 1440) await p.screenshot({ path: SHOTS + `packs-${width}.png` });
    }
    await p.setViewportSize(size);
    check(early && await inView() && Object.values(spill).every((n) => n === 0),
      `Rule packs opens in view with the focus; its text stays in its columns at each width: ${JSON.stringify(spill)}`);
    const coarse = await p.textContent('#packs-list tr:has(input[data-rule="ahu_dat_hunting"])');
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-packs.png", fullPage: true });
    check(/\d+ too coarse/.test(coarse), `rule packs from the Rules heading; the DAT hunting rule says "${(coarse.match(/\d+ too coarse/) || [""])[0]}"`);

    // a phone (#500): the menu is behind a button, and no page slides sideways at 390 or 360 px
    // each page is opened afresh and measured once what it draws last is there
    const drawn = { today: ["#view-today h1"], findings: ["#view-findings h1"], points: ["#tree .node"],
      alarms: ["#rule-list .rule", "#faults-info:not(:empty)", "#alarms-info:not(:empty)"], calcs: ["#calc-list > *", "#calc-extra table"],
      "calcs/kpi": ["#calc-list > *", "#calc-extra table"], "calcs/periods": ["#calc-list > *", "#calc-extra li"], "calcs/library": ["#calc-library tbody tr"],
      console: ["#fn-list .fn", "#ref-list .ref"], dash: ["#dash-tiles table"], energy: ["#en-table table", "#cal-list > *", "#tariff-list > *"],
      jobs: ["#job-list table", "#source-list > *", "#field-source-list > *"], connectors: ["#bacnet-card h2"], tagging: ["#tag-progress-table tbody tr"],
      keys: ["#key-list table", "#tls-info tr"], users: ["#user-list table", "#session-list table"] };
    const wide = {};
    for (const width of [390, 360]) {
      await p.setViewportSize({ width, height: 800 });
      for (const [tab, last] of Object.entries(drawn)) {
        const [view] = tab.split("/");
        await p.evaluate((t) => { location.hash = t; }, tab);
        await p.reload();
        await p.waitForSelector(`#view-${view}:not([hidden])`, { timeout: T });
        for (const s of last) await p.waitForSelector(s, { state: "attached", timeout: T });
        if (tab === "calcs/kpi") await p.click("#calc-new");
        if (tab === "points") {  // a point's chart comes into view, clear of the header
          await p.fill("#search", "discharge and temp and sensor");
          await p.click("#search-form button[type=submit]");
          await p.waitForFunction(() => /match/.test(document.querySelector("#search-info").textContent) && document.querySelector("#tree .node.point"), null, { timeout: T });
          await p.click("#tree .node.point .nm");
          await p.waitForFunction(() => /\d samples/.test(document.querySelector("#chart-msg").textContent), null, { timeout: T });
          const at = await p.evaluate(() => [document.querySelector("#chart").getBoundingClientRect().top, document.querySelector("#top").getBoundingClientRect().bottom, innerHeight]);
          if (!(at[0] >= at[1] && at[0] < at[2] / 2)) wide[`chart at ${width}`] = JSON.stringify(at);
        }
        const out = await p.evaluate(() => {
          const doc = document.documentElement, framed = (e) => { for (let x = e.parentElement; x && x !== document.body; x = x.parentElement) if (/auto|scroll|hidden/.test(getComputedStyle(x).overflowX)) return true; return false; };
          if (doc.scrollWidth <= innerWidth) return "";
          return `${doc.scrollWidth}: ` + [...document.querySelectorAll("body *")].filter((e) => e.getBoundingClientRect().right > innerWidth + 1 && !framed(e))
            .slice(0, 6).map((e) => `${e.tagName.toLowerCase()}#${e.id}.${e.className} ${Math.round(e.getBoundingClientRect().right)}`).join(", ");
        });
        if (out) wide[`${tab} at ${width}`] = out;
        if (SHOTS && width === 390) await p.screenshot({ path: SHOTS + `phone-${tab.replace("/", "-")}.png` });
      }
    }
    check(Object.keys(wide).length === 0, "no page slides sideways on a phone: " + JSON.stringify(wide));
    const shut = await p.isVisible("a[data-tab=today]");
    await p.click("#menu");
    const all = await p.$$eval("#tabs a", (l) => l.every((a) => { const r = a.getBoundingClientRect(); return r.width > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; }));
    if (SHOTS) await p.screenshot({ path: SHOTS + "phone-menu.png" });
    await p.keyboard.press("Escape");
    const esc = !(await p.isVisible("a[data-tab=today]")) && await p.evaluate(() => document.activeElement.id === "menu");
    await p.keyboard.press("Enter");
    await p.click("a[data-tab=today]");
    const at = await p.evaluate(() => document.activeElement.tagName);
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    check(!shut && all && esc && at === "MAIN" && !(await p.isVisible("a[data-tab=today]")) && await p.isVisible("#logout"), "the menu opens to every page, on the screen, closes on Escape, and on choosing one gives the page the focus");
    await p.setViewportSize(size);

    check(errs.length === 0, "no page errors: " + JSON.stringify(errs));
    check(external.length === 0, "no requests to other origins: " + JSON.stringify(external));
  } catch (e) {
    console.error("FAIL", e.message, JSON.stringify(errs));
    if (SHOTS) await p.screenshot({ path: SHOTS + "smoke-fail.png", fullPage: true }).catch(() => {});
    await b.close();
    process.exit(1);
  }
  await b.close();
})();
