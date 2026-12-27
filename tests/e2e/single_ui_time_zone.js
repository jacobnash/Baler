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
  await p.waitForFunction(() => /opened \d/.test(document.querySelector("#alarm-list").innerText));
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
  check(/Ends at \(E[SD]T\)/.test(await p.textContent("#ui-dialog")), "Mute: the end time's zone is named");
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

  check(errs.length === 0, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
