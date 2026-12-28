// QA B5 and B6 in a real browser (tests/test_single_zones.py): two sites in different zones read over each
// site's own local days, said beside the dates; a day with readings for part of it named, with its hours.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "", DAY = process.env.DAY;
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
  await p.click("a[data-tab=energy]");
  await p.waitForFunction(() => /^past 30 days \(/.test(document.querySelector("#en-msg").textContent), null, { timeout: T });
  await p.selectOption("#en-range", "pastWeek");
  await Promise.all([p.waitForResponse((r) => r.url().includes("/energy?range=pastWeek"), { timeout: T }), p.click("#en-show")]);
  await p.waitForFunction(() => document.querySelector("#en-msg").textContent !== "loading…", null, { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-zones.png` });
  const said = await p.textContent("#en-msg");
  // the same dates for both zones, or (between midnight in New York and midnight in Los Angeles) each zone's own
  check(said.includes("each site's local days: America/Los_Angeles") && said.includes("America/New_York"), `the range says each site's own days: "${said}"`);
  // today is partial at each site (it isn't over); Riverside's first day is too
  const note = await p.textContent('#en-table p.partial-note:has-text("Riverside Hospital")');
  check(note.startsWith("Riverside Hospital: ") && note.includes(`${DAY} (19 of 24 h)`), `the partial day is named with its hours: "${note}"`);
  check(note.includes("left out of the daily mean of 2,400 kWh"), "and left out of the daily mean");
  const heads = await p.$$eval("#en-table th", (l) => l.map((x) => x.textContent));
  check(heads.includes("kWh/ft²"), `B10: kWh per area says per what: ${heads.join(" | ")}`);
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
