// QA B1 in a real browser (tests/test_single_energy_register.py): a register that disagrees with its kW
// shows its kWh as doubtful on the Energy page, with the reason in words under the table.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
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
  await p.selectOption("#en-range", "yesterday");
  await p.click("#en-show");
  const row = '#en-table tr[data-site="Riverside Hospital"]';
  await p.waitForSelector(row, { timeout: T });
  const cell = await p.textContent(`${row} td.doubtful`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-doubtful.png` });
  check(cell.startsWith("6,720") && cell.includes("⚠ doubtful"), `the kWh is marked doubtful: "${cell}"`);
  check((await p.getAttribute(`${row} td.doubtful`, "title")).includes("12,600.0 kWh"), "its title gives the kW figure");
  const note = await p.textContent("#en-table p.energy-note.warn");
  check(note.startsWith("Riverside Hospital: doubtful: the meter's register gives 6,720.0 kWh and its kW 12,600.0 kWh"),
    `the reason, in words: "${note}"`);
  check(!(await p.$('#en-table tr[data-site="Northgate Clinic"] td.doubtful')), "the other site isn't marked");
  check((await p.textContent("#en-table tr.total td.doubtful")).includes("⚠ doubtful"), "the total, which includes it, is marked too");
  // QA audit 4: the doubtful day is ringed on the daily chart, and the note says so
  check(note.includes("(ringed in red on the chart)"), "the note points at the chart");
  check((await p.textContent("#en-chart .legend")).includes("Riverside Hospital, doubtful days"), "the chart has the doubtful days' rings");
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
