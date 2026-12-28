// QA B2-B4 in a real browser (tests/test_single_energy_billing.py): a tariff with a 30-minute demand interval
// set through the form; last month (whole) carries its peak's demand charge and one fixed charge, with when
// the peak was; yesterday shows its energy cost, demand and fixed "billed monthly", and says why.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const PEAK = process.env.PEAK;  // "YYYY-MM-DD HH:MM EST" of the planted peak, in the site's zone, named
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
  await p.waitForSelector("#en-admin:not([hidden])", { timeout: T });
  await p.fill("#tariff-form input[name=name]", "Monthly bill");
  await p.fill("#tariff-form input[name=energy_rate]", "0.1");
  await p.fill("#tariff-form input[name=demand_rate]", "15");
  await p.fill("#tariff-form input[name=fixed_monthly]", "80");
  await p.selectOption("#tariff-form select[name=demand_interval_min]", "30");
  await p.check("#tariff-form input[name=default]");
  await p.click("#tariff-form button[type=submit]");
  await p.waitForSelector('#tariff-list tr[data-tariff="Monthly bill"]', { timeout: T });
  check((await p.textContent('#tariff-list tr[data-tariff="Monthly bill"]')).includes("30 min fixed"), "the tariff keeps its 30-minute interval");

  const row = '#en-table tr[data-site="Riverside Hospital"]';
  const cells = async () => p.$$eval(`${row} td`, (l) => l.map((td) => td.textContent));
  // saving the tariff redraws the default range: wait for this range's own answer, then for the table to show it
  const show = async (range) => {
    await p.selectOption("#en-range", range);
    await Promise.all([p.waitForResponse((r) => r.url().includes(`/energy?range=${range}`), { timeout: T }), p.click("#en-show")]);
    // "loading…" is set on the click and replaced in the same tick that draws this answer's table
    await p.waitForFunction(() => document.querySelector("#en-msg").textContent !== "loading…", null, { timeout: T });
  };
  await show("lastMonth");
  let c = await cells();
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-billing-month.png` });
  check(c[3].startsWith("250") && c[3].includes(`30 min ending ${PEAK}`), `last month's peak is the 30-minute average, with when: "${c[3]}"`);
  check(c[6] === "3,750.00" && c[7] === "80.00", `one month: 250 kW x 15 = 3,750.00 demand, 80.00 fixed: ${c[6]}, ${c[7]}`);
  const said = await p.textContent("#en-msg");
  check(said.startsWith(`last calendar month (${process.env.LM}, America/New_York)`), `B5: the dates the word meant: "${said}"`);

  await show("yesterday");
  c = await cells();
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-billing-day.png` });
  check(c[7] === "billed monthly" && c[4] === c[5], `yesterday: energy cost only (${c[4]}), demand and fixed billed monthly`);
  const note = await p.textContent("#en-table p.cost-note");
  check(note.includes("billed by calendar month") && note.includes("month to date"), `and says why: "${note.slice(0, 90)}…"`);
  // the fault history resolves the same word through the same function, in the same zone
  await p.click("a[data-tab=alarms]");
  await p.waitForFunction(() => document.querySelector("#faults-info").textContent !== "", null, { timeout: T });  // its first load
  await p.selectOption("#faults-range", "lastMonth");
  await p.waitForFunction(() => document.querySelector("#faults-info").textContent.startsWith("last calendar month ("), null, { timeout: T });
  const faults = await p.textContent("#faults-info");
  check(faults.startsWith(`last calendar month (${process.env.LM}, America/New_York)`), `and fault history says the same dates: "${faults}"`);
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
