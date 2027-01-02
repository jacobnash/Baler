// #397 in a real browser (tests/test_single_causes_ui.py): one data feed that stopped, with three findings waiting
// on it, is one line on Today, opened to list them, and not among Top findings' places; on Alarms its open alarms are
// one entry, opened to the units and each alarm. Zulu's alarm, on a feed that reports, stays on its own.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
const T = 60000, W = 15000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const failed = [];
async function part(name, fn) {
  try { await fn(); } catch (e) { failed.push(name); console.log("not ok", name, "-", String(e.message || e).split("\n")[0]); }
}

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today h1", { timeout: T });
  if (!(await p.textContent("#view-today h1")).startsWith("Alpha")) {
    await p.goto(BASE + "/ui/#today/" + encodeURIComponent(process.env.ALPHA));
    await p.waitForFunction(() => (document.querySelector("#view-today h1")?.textContent || "").startsWith("Alpha"), null, { timeout: W });
  }

  await part("Today: one line for the feed", async () => {
    await p.waitForSelector("#mv-causes", { timeout: W });
    const lines = await p.$$eval("#mv-causes details.mv-cause", (ds) => ds.map((d) => [d.open, d.querySelector("summary").textContent]));
    check(lines.length === 1, `one line for the stopped feed: ${JSON.stringify(lines)}`);
    check(/Not reporting: Haystack source site: none of its 5 points has reported since .+ · 3 findings waiting on it, 2 units not reporting on it$/.test(lines[0][1]),
      `it says how many wait on it: ${lines[0][1]}`);
    check(!lines[0][0], "it starts closed");
    await p.click("#mv-causes .mv-cause-count");
    const rows = await p.$$eval("#mv-causes details.mv-cause[open] .mv-row > a > b", (bs) => bs.map((x) => x.textContent).sort());
    check(JSON.stringify(rows) === JSON.stringify(["AHU-1: AHU heating and cooling at once", "AHU-1: Discharge too warm", "AHU-2: Discharge too warm"]),
      `opened, it lists the three findings: ${rows.join("; ")}`);
    const units = await p.$$eval("#mv-causes .mv-cause-units li b", (bs) => bs.map((x) => x.textContent).sort());
    check(units.join(",") === "AHU-1,AHU-2", `and the two units: ${units}`);
  });
  await part("Top findings holds them back and says so", async () => {
    const top = await p.$$eval("#mv-top .mv-row > a > b", (bs) => bs.map((x) => x.textContent));
    check(!top.some((t) => t.startsWith("AHU-")), `not in the ranked places: ${top.join("; ")}`);
    const left = await p.textContent("#mv-left-out");
    check(/3 waiting on a stopped data feed/.test(left) && /Show these 3 in Findings/.test(left), `counted and linked: ${left}`);
    const nc = await p.textContent("#mv-not-checked");
    check(/Not reporting: Haystack source site: 2 units not reporting/.test(nc) && !/AHU-1: Not reporting/.test(nc),
      `Not checked says the units once, by the feed: ${nc}`);
  });

  await part("Alarms: one entry for the feed", async () => {
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector("#alarm-list details.alarm-group", { timeout: W });
    const groups = await p.$$eval("#alarm-list details.alarm-group", (ds) => ds.map((d) => d.querySelector("summary").textContent));
    check(groups.length === 1 && /3 open alarms on its points, on 2 units$/.test(groups[0]), `one entry: ${JSON.stringify(groups)}`);
    const outside = await p.$$eval("#alarm-list > .alarm", (as) => as.map((a) => a.textContent));
    check(outside.length === 1 && /Zulu/.test(outside[0]), `Zulu's alarm is on its own: ${outside.length}`);
    await p.click("#alarm-list details.alarm-group .alarm-group-count");
    const units = await p.textContent("#alarm-list details.alarm-group[open] .alarm-group-units");
    check(units === "Units: AHU-1, AHU-2", `opened, it names the units: ${units}`);
    const inside = await p.$$eval("#alarm-list details.alarm-group[open] > .alarm", (as) => as.length);
    check(inside === 3, `and lists each alarm: ${inside}`);
    const info = await p.textContent("#alarms-info");
    check(/^4 open/.test(info), `the count above is of alarms, as before: ${info}`);
  });
  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
