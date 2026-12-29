// One time zone a page, and it says which (tests/test_single_ui_browser.py, #407): a browser in Tokyo looking
// at a New York site reads every time in New York's, named, on Today, Alarms and the pages no site owns. Before
// the fix Alarms said "updated 8:55:48 AM" (Tokyo, unnamed) beside Today's "18:54 EST".
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const PASS = process.env.PASS;
const SITE = "America/New_York", BROWSER = "Asia/Tokyo";

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
// "2026-12-24 07:42 EST", as the pages write a time
const inZone = (ms, zone) => {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric",
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", timeZoneName: "short" }).formatToParts(ms).map((x) => [x.type, x.value]));
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute} ${p.timeZoneName}`;
};

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ timezoneId: BROWSER, locale: "en-US" });
  const p = await ctx.newPage();
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/");
  await p.waitForSelector("#view-login:not([hidden])");
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])");
  check(await p.evaluate(() => new Date(2026, 0, 1, 12).getTimezoneOffset()) === -540, "the browser is in Tokyo");

  // every clock time a page shows is followed by New York's zone; none is left for the reader to guess (a job's
  // schedule is typed in UTC, and its help says "(UTC)")
  const loose = (view) => p.evaluate((v) => {
    const text = document.querySelector(v).innerText;
    return [...text.matchAll(/\d{1,2}:\d{2}(?::\d{2})?(?!\d)/g)]
      .filter((m) => !/^ (E[SD]T\b|\(UTC\))/.test(text.slice(m.index + m[0].length)))
      .map((m) => text.slice(Math.max(0, m.index - 30), m.index + 30).replace(/\s+/g, " "));
  }, view);
  const times = (view) => p.evaluate((v) => (document.querySelector(v).innerText.match(/\d\d:\d\d E[SD]T/g) || []).length, view);

  await p.waitForFunction(() => /\d\d:\d\d E[SD]T/.test(document.querySelector("#view-today").innerText));
  check((await loose("#view-today")).length === 0, "Today: every time is in the site's zone, named: " + (await loose("#view-today")).join(" | "));

  await p.click("a[data-tab=alarms]");
  await p.click("#rule-new");  // a rule that fires, so a fault with times of its own is listed
  await p.fill("#rule-form [name=name]", "DAT high (zone)");
  await p.fill("#rule-form [name=filter]", "discharge and air and temp and sensor");
  await p.fill("#rule-form [name=code]", "latest > 0");
  await p.click("#rule-form button[type=submit]");
  await p.waitForFunction(() => document.querySelector("#rule-form-msg").textContent.includes("saved"));
  await p.click('.rule button:has-text("Run now")');
  await p.waitForFunction(() => /(opened|since|found) \d/.test(document.querySelector("#alarm-list").innerText));  // #475: when it began, or was found
  await p.click("#alarms-refresh");
  await p.waitForFunction(() => /updated/.test(document.querySelector("#alarms-info").textContent));
  const t = Date.now();
  const info = await p.textContent("#alarms-info");
  check([t, t - 60e3].some((x) => info.includes("updated " + inZone(x, SITE))), "Alarms: updated at the site's time, named: " + info);
  check(![t, t - 60e3].some((x) => info.includes(inZone(x, BROWSER).slice(11, 16))), "Alarms: not at the browser's");
  check((await loose("#view-alarms")).length === 0, "Alarms: every time is in the site's zone, named: " + (await loose("#view-alarms")).join(" | "));
  check((await times("#view-alarms")) >= 2, "Alarms: the fault's times are shown");

  // muting: the end time is asked for and confirmed on the site's clock, not the browser's
  await p.click("#view-alarms button.mute");
  await p.waitForSelector("#mute-until");
  check(/Ends at \([^)]*\bE[SD]T\)/.test(await p.textContent("#ui-dialog")), "Mute: the end time's zone is named");  // #607: with its site and zone name
  const end = await p.inputValue("#mute-until");
  check([t, t - 60e3, t + 60e3].some((x) => inZone(x + 4 * 3600e3, SITE).slice(0, 16) === end.replace("T", " ").slice(0, 16)),
    "Mute: the offered end is four hours on, by the site's clock: " + end);
  await p.fill("#mute-reason", "contractor on site");
  const [req] = await Promise.all([p.waitForRequest((r) => /\/periods\/[^/]+\/mute$/.test(r.url()) && r.method() === "POST"),
    p.click("#ui-dialog-ok")]);
  const sent = Date.parse(JSON.parse(req.postData()).until);
  check(Math.abs(sent - (t + 4 * 3600e3)) < 3 * 60e3, "Mute: what is sent is that instant, not thirteen hours off: " + new Date(sent).toISOString());

  for (const tab of ["calcs", "jobs", "keys", "users"]) {  // a calc's state in words, and pages no one site owns: the same zone, named
    await p.click(`a[data-tab=${tab}]`);
    await p.waitForSelector(`#view-${tab}:not([hidden])`);
    if (["calcs", "users"].includes(tab)) await p.waitForFunction((v) => /\d\d:\d\d E[SD]T/.test(document.querySelector(v).innerText), `#view-${tab}`);
    else await p.waitForTimeout(800);
    const bad = await loose(`#view-${tab}`);
    check(bad.length === 0, `${tab}: every time is named, in the same zone: ` + bad.join(" | "));
  }

  // a daily job's time is kept in UTC: said as it is typed, with the site's clock beside it (#607)
  await p.click("a[data-tab=jobs]");
  await p.fill("#job-form [name=schedule]", "daily 06:00");
  const daySays = await p.textContent("#job-zone");
  check(/^daily 06:00 \(UTC\), 0[12]:00 E[SD]T$/.test(daySays), "Jobs: a daily time says its zone before it is saved: " + daySays);

  // across a clock change: at noon the day before, it next runs after the change
  await p.evaluate(() => { window.realNow = Date.now; Date.now = () => Date.parse("2026-10-31T12:00Z"); });
  await p.fill("#job-form [name=schedule]", "daily 07:00");
  const changed = await p.textContent("#job-zone");
  await p.evaluate(() => { Date.now = window.realNow; });
  check(changed === "daily 07:00 (UTC), 02:00 EST", "Jobs: the hour is the next run's, after the clocks change: " + changed);

  // a daily figure is drawn on its own day: the chart's tooltips against the server's figures by date
  const daily = await p.evaluate(async () => (await (await fetch("/energy?range=pastWeek",
    { headers: { Authorization: "Bearer " + localStorage.getItem("baler.token") } })).json()).sites.find((s) => Object.keys(s.daily).length).daily);
  await p.click("a[data-tab=energy]");
  await p.waitForSelector("#view-energy:not([hidden])");
  await p.selectOption("#en-range", "pastWeek");
  await Promise.all([p.waitForResponse((r) => r.url().includes("/energy?range=pastWeek")), p.click("#en-show")]);
  await p.waitForSelector("#en-chart canvas");
  await p.waitForFunction(() => document.querySelector("#en-msg").textContent !== "loading…");
  await p.locator("#en-chart").scrollIntoViewIfNeeded();
  const box = await p.locator("#en-chart").boundingBox();
  const tips = new Set();
  for (let x = 60; x < box.width - 10; x += 15) {
    await p.mouse.move(box.x + x, box.y + 60);
    tips.add(await p.evaluate(() => (document.querySelector("#tip").hidden ? "" : document.querySelector("#tip").innerText)));
  }
  const shown = [...tips].filter((x) => /kWh/.test(x));
  const want = await p.evaluate((d) => Object.fromEntries(Object.entries(d).map(([k, v]) => [k, BalerChart.fmtNum(v)])), daily);
  check(shown.length >= 3 && shown.every((x) => x.includes(`: ${want[x.slice(0, 10)]} kWh`)),
    "Energy: each day's figure is on the server's day: " + JSON.stringify([shown, want]));

  check(/^times in E[SD]T(\/E[SD]T)?$/.test(await p.textContent("#en-chart .chart-zone")), "Energy: the axis names the sites' zone (#473)");

  // "last 7 days" is asked for by the word, so the server reads it as each point's own days
  await p.click("a[data-tab=points]");
  await p.click("#tree > ul > li:first-child > .node");
  await p.click('#tree .node:has-text("AHU-1")');
  await p.click('.node.point:has-text("Discharge Air Temp"):not(:has-text("Setpoint"))');
  const [his] = await Promise.all([p.waitForRequest((r) => /last7Days|\d{4}-\d\d-\d\d,/.test(decodeURIComponent(r.url() + (r.postData() || "")))),
    p.click('#range-bar [data-range="7d"]')]);
  const grid = await (await his.response()).json();  // a refusal is a 200 too: the grid says it
  check(his.url().includes("last7Days") && !grid.meta.err && grid.rows.length > 0,
    `Points: the last 7 days are the point's own: ${grid.meta.dis || `${grid.rows.length} readings`}`);

  check(errs.length === 0, "no page errors: " + errs.join("; "));
  // the account can't be read just now: said, and the sign-in is kept for the next try
  await p.route("**/auth/me", (r) => r.fulfill({ status: 503, contentType: "application/json", body: '{"error": "starting up"}' }));
  await p.reload();
  await p.waitForFunction(() => document.querySelector("#login-error").textContent.includes("starting up"));
  check(true, "a sign-in that can't be read says why");
  await p.unroute("**/auth/me");
  await p.reload();
  await p.waitForFunction(() => document.querySelector("#view-login").hidden);
  check(true, "and is still there on the next try");
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
