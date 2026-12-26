// KPIs where a person looks (tests/test_single_kpis.py): a viewer opens the dashboard's KPI tile and sees each
// site's goal result in words (within, near, outside) and the partial days left out; the Energy page lists the
// KPI with its marks and the same count.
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
  await p.fill("[name=email]", "viewer@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });

  await p.click("a[data-tab=dash]");
  await p.waitForSelector(".tile-kpi table", { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/kpi-tile.png` });
  const marks = await p.$$eval(".tile-kpi tbody tr", (l) => l.map((tr) => [tr.cells[0].textContent, tr.cells[3].textContent]));
  check(JSON.stringify(marks) === JSON.stringify([["S1", "outside"], ["S2", "within"], ["S3", "near"]]),
    `each site's goal result, in words: ${JSON.stringify(marks)}`);
  const title = await p.getAttribute(".tile-kpi .goal-outside", "title");
  check(title.includes("goal 40 ± 25 kWh/day (per day), judged 72"), `the mark says the goal and what was judged: "${title}"`);
  // S1's short day and today, in progress, at each of the three sites
  const note = await p.textContent(".tile-kpi .excluded-note");
  check(note.startsWith("4 partial days left out") && note.includes("exclude"), `the days left out: "${note}"`);

  await p.click("a[data-tab=energy]");
  await p.waitForSelector('#en-kpis tr[data-kpi="Daily kWh"]', { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/kpi-energy.png`, fullPage: true });
  const row = await p.$$eval('#en-kpis tr[data-kpi="Daily kWh"] td', (l) => l.map((td) => td.textContent));
  check(row[4].includes("all 3 sites computed") && row[4].includes("1 outside goal, 1 near, 1 within") && row[5] === "4",
    `the Energy page's KPI row: the roll-up of both axes and days left out: ${JSON.stringify(row)}`);
  const pairs = await p.$$eval('#en-kpis tr[data-kpi="Daily kWh"] .site-pair', (l) => l.map((x) => x.textContent.replace(/\s+/g, " ").trim()));
  check(pairs.length === 3 && pairs.every((x) => /(good|uncertain) (within|near|outside)$/.test(x)),
    `each site: its data status, then its goal result: ${JSON.stringify(pairs)}`);
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
