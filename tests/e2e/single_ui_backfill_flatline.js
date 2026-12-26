// A backfill's flatlines read as one data-quality note on the fault page, not a "Sensor flatlined" fault per
// equipment; a sensor flatlined live is still a fault row.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.selectOption("#faults-range", "pastWeek");
  await p.waitForSelector("#faults-list .data-quality-note", { timeout: T });
  const notes = await p.$$eval("#faults-list .data-quality-note", (ns) => ns.map((n) => n.textContent));
  check(notes.length === 1 && /Sensor flatlined/.test(notes[0]) && /data-quality note, not live faults/.test(notes[0]),
    `one data-quality note: ${JSON.stringify(notes)}`);
  const rows = await p.$$eval("#faults-list tr[data-fault]", (trs) => trs.map((tr) => tr.dataset.fault));
  check(rows.length === 1 && rows[0] === "Sensor flatlined|S1 AHU-1" && errs.length === 0,
    `the live flatline the only fault row: ${JSON.stringify(rows)} ${errs.join("; ")}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/backfill-flatline.png`, fullPage: false });
  if (process.env.DASH) {  // a dashboard's faults tile says the same note (round-3 review: it dropped it)
    await p.click("a[data-tab=dash]");
    await p.waitForSelector(".tile-faults .data-quality-note", { timeout: T });
    const tile = await p.$$eval(".tile-faults .data-quality-note", (ns) => ns.map((n) => n.textContent));
    check(tile.length === 1 && /Sensor flatlined/.test(tile[0]) && /data-quality note/.test(tile[0]),
      `the dashboard tile's data-quality note: ${JSON.stringify(tile)}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/backfill-flatline-tile.png`, fullPage: false });
  }
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
