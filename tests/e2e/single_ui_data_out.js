// The files people take away and the pages beside them, run by tests/test_single_data_out_browser.py: readings, energy,
// a console result and the whole export downloaded (#537). Fails (exit 1) on any missed step, page error or request to
// another origin.
const { chromium } = require("playwright");
const fs = require("fs");
const BASE = process.env.BASE, SHOTS = process.env.SHOTS || "", T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: 1280, height: 900 }, acceptDownloads: true });
  const p = await ctx.newPage();
  const errs = [], external = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
  p.on("request", (r) => { if (!r.url().startsWith(BASE) && !r.url().startsWith("blob:")) external.push(r.url()); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: SHOTS + name + ".png", fullPage: true }); };
  const file = async (click) => {
    const [d] = await Promise.all([p.waitForEvent("download", { timeout: T }), click()]);
    return { name: d.suggestedFilename(), bytes: fs.readFileSync(await d.path()) };
  };
  const csv = (f) => f.bytes.toString("utf8").replace(/^\ufeff/, "").trim().split("\r\n");
  try {
    await p.goto(BASE + "/");
    await p.waitForFunction(() => document.querySelector("#login-title").textContent.includes("Log in"));
    await p.fill("#login-form [name=email]", "admin@example.com");
    await p.fill("#login-form [name=password]", process.env.PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });

    // readings (#537)
    await p.click("a[data-tab=points]");
    await p.click('#tree .node:has-text("Riverside Hospital")');
    await p.click('#tree .node:has-text("AHU-1")');
    await p.click('.node.point:has-text("Discharge Air Temp"):not(:has-text("Setpoint"))');
    await p.click('[data-range="7d"]');
    await p.waitForFunction(() => /[1-9]\d* samples/.test(document.querySelector("#chart-msg").textContent), null, { timeout: T });
    const n = await p.evaluate(() => document.querySelector("#chart")._chart.series[0].t.length);
    const rows = csv(await file(() => p.click("#points-csv")));
    check(rows.length === n + 1 && /Time zone/.test(rows[0]) && /°F/.test(rows[1]), `the readings file holds the chart's ${n} readings, with unit and zone`);
    await shot("points");
    // the same point against its limits: the excursion, a note on it, the file and the page to print (#411)
    await p.waitForSelector("#chart-limits table tbody tr", { timeout: T });
    check((await p.locator("#chart-limits tbody tr").count()) === 1 && /55 to 75 °F \(design\)/.test(await p.textContent("#chart-limits")), "one time outside the limits, and where the limits come from");
    // and on the chart: a line at each limit, both in view though no reading goes as low as 55 (#413)
    const lim = await p.evaluate(() => { const s = document.querySelector("#chart")._chart.series[0]; return { limits: s.limits, lo: s.axis.lo, hi: s.axis.hi }; });
    check(lim.limits.map((l) => l.v).join() === "55,75" && /low limit 55 °F/.test(lim.limits[0].label) && lim.lo <= 55 && lim.hi >= 80, "limit lines on the chart: " + JSON.stringify(lim));
    await p.click('#chart-limits tbody button:has-text("Add note")');
    await p.fill('#ui-dialog [data-field="cause"]', "valve stuck"); await p.fill('#ui-dialog [data-field="action"]', "freed it");
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /valve stuck/.test(document.querySelector("#chart-limits").textContent), null, { timeout: T });
    const out = csv(await file(() => p.click("#chart-limits .limits-csv")));
    check(out.length === 2 && /Riverside Hospital/.test(out[1]) && /valve stuck,freed it,55,75,design/.test(out[1]), "the excursions as a file, the site on the row: " + out[1]);
    const [pack] = await Promise.all([ctx.waitForEvent("page"), p.click("#chart-limits .limits-print")]);
    await pack.waitForFunction(() => /Reviewed by/.test(document.body.textContent), null, { timeout: T });
    check(/valve stuck/.test(await pack.textContent("body")) && (await pack.locator('svg line[stroke="#b00"]').count()) === 2, "the page to print has the note and both limit lines");
    if (SHOTS) await pack.screenshot({ path: SHOTS + "evidence-report.png", fullPage: true });
    await pack.close();
    await shot("limits");
    // STEP points

    // energy: each site, each day
    await p.click("a[data-tab=energy]");
    await p.waitForSelector("#en-files:not([hidden])", { timeout: T });
    const sites = csv(await file(() => p.click("#en-csv")));
    check(sites.length === 3 && /Energy \(kWh\)/.test(sites[0]) && /America\/New_York/.test(sites.join()), "the energy file has a row per site, with units and zone");
    const days = csv(await file(() => p.click("#en-csv-days")));
    check(days.length > 8 && /partial day/.test(days.join()), `the daily file has ${days.length - 1} days, the partial ones marked`);
    await shot("energy");
    // any two dates (#411)
    await p.selectOption("#en-range", "dates");
    const ago = (n) => p.evaluate((k) => BalerChart.wall(Date.now() - k * 86400e3, "UTC").slice(0, 10), n);
    const [from, to] = [await ago(6), await ago(4)];
    await p.fill('#ui-dialog [data-field="a"]', from); await p.fill('#ui-dialog [data-field="b"]', to);
    await p.click("#ui-dialog-ok");
    await p.waitForFunction((v) => document.querySelector("#en-range").value === v, `${from}..${to}`, { timeout: T });
    await p.click("#en-show");
    await p.waitForFunction((v) => document.querySelector("#en-msg").textContent.includes(v), `${from} to ${to}`, { timeout: T });
    check(csv(await file(() => p.click("#en-csv-days"))).length === 4, "energy over any dates: the three days chosen");
    // the page for people who don't run the building (#562)
    const [sum] = await Promise.all([ctx.waitForEvent("page"), p.click("#en-committee")]);
    await sum.waitForFunction(() => /Buildings summary/.test(document.body.textContent), null, { timeout: T });
    check((await sum.locator("tbody tr").count()) === 2 && (await sum.locator(`a[href="${BASE}/ui/#findings"]`).count()) === 1, "one page for both buildings, its links to this server");
    if (SHOTS) await sum.screenshot({ path: SHOTS + "committee.png", fullPage: true });
    await sum.close();
    // STEP energy

    // the console's result
    await p.click("a[data-tab=console]");
    await p.fill("#code", "pd.DataFrame({'name': ['=1+1', 'a,b'], 'n': [1, -2]})");
    await p.click("#run");
    await p.waitForSelector("#result-csv", { timeout: 90000 });
    const res = csv(await file(() => p.click("#result-csv")));
    check(res.length === 3 && res[1].includes("'=1+1") && res[2].includes('"a,b",-2'), "the console's table as CSV, its text never a formula: " + res.join(" | "));

    // everything, from the Users page
    await p.click("a[data-tab=users]");
    await p.waitForFunction(() => document.querySelector("#export-form").site.options.length > 1, null, { timeout: T });
    const zip = await file(() => p.click("#export-form button[type=submit]"));
    check(/\.zip$/.test(zip.name) && zip.bytes.subarray(0, 2).toString() === "PK" && zip.bytes.includes("model/points.csv"), `everything in one file: ${zip.name}`);
    await p.locator("#export-form").scrollIntoViewIfNeeded();
    await shot("users");
    // a new site asks where its weather comes from, and says what goes missing without it (#536)
    await p.click("a[data-tab=points]");
    await p.click("#rec-new-site");
    await p.fill("#rec-site-name", "Harbor Annex");
    check(/no degree days/.test(await p.textContent("#rec-site-loses")), "with no weather source, the form says what the site goes without");
    await p.selectOption("#rec-site-weather", "open-meteo");
    await p.click("#rec-site-create");
    check(/latitude and longitude/.test(await p.textContent("#rec-msg")), "a weather source without coordinates is asked about, and nothing is made");
    await p.fill("#rec-site-lat", "42.36"); await p.fill("#rec-site-lon", "-71.06"); await p.fill("#rec-site-country", "US");
    check((await p.inputValue("#rec-site-weather")) === "open-meteo", "coordinates given: their weather is read");
    await shot("new-site");
    await p.click("#rec-site-create");
    await p.waitForFunction(() => /coordinates are kept, but the weather couldn't be read from Open-Meteo yet/.test(document.querySelector("#rec-panel").textContent), null, { timeout: T });
    await p.waitForSelector("#wx-loses", { timeout: T });
    check(/heating and cooling degree days/.test(await p.textContent("#wx-loses")) && await p.inputValue("#wx-lat") === "42.36", "the site's page says what it goes without until its weather is read");
    check(!/HTTPConnection|127\.0\.0\.1/.test(await p.textContent("#view-points")), "a failed read is said in plain words");
    await shot("site-weather");
    // signed out: none of it is left for whoever signs in next in this tab
    await p.click("#logout");
    await p.waitForSelector("#login-form:not([hidden])", { timeout: T });
    const left = await p.evaluate(() => [document.querySelector("#export-form").site.options.length, document.querySelector("#chart-limits").textContent,
      document.querySelector("#point-calc").textContent, document.querySelector("#en-files").hidden]);
    check(JSON.stringify(left) === '[0,"","",true]', "nothing of it stays after signing out: " + JSON.stringify(left));

    check(!errs.length, "no page errors: " + errs.join("; "));
    check(!external.length, "no request left the server: " + external.join());
    console.log("ok all steps");
  } catch (e) {
    console.error(e, errs.join("\n"));
    await shot("failed");
    process.exitCode = 1;
  } finally { await b.close(); }
})();
