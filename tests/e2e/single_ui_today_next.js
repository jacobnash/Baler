// Today as an operator of one site (tests/test_single_today_next.py), in a real browser: what the top list holds
// back is said and its link opens exactly those findings (#420); each row and each unit in fault says what to do
// next (#390); "Since last shift" says a fault that came back on (#415).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const HELD = process.env.HELD.split(",").map(Number).sort((a, b) => a - b);
const T = 60000, W = 15000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const failed = [];
async function part(name, fn) {
  try { await fn(); } catch (e) { failed.push(name); console.log("not ok", name, "-", String(e.message || e).split("\n")[0]); }
}

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "al@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#mv-top", { timeout: T });

  await part("the next step on each row and each unit in fault", async () => {  // #390
    const next = await p.$$eval("#mv-top .mv-next", (ns) => ns.map((n) => n.textContent));
    check(next.length === 5 && next.every((t) => t === "Next: acknowledge"), `each top row: ${JSON.stringify(next)}`);
    await p.click("#view-today details summary");
    const unit = await p.$$eval("#view-today details li", (ls) => ls.filter((l) => l.querySelector("a")).map((l) => l.textContent));
    check(unit.length === 2 && unit.every((t) => /· F-\d+ · Next: acknowledge$/.test(t)), `each unit in fault links its finding: ${JSON.stringify(unit)}`);
  });
  await part("Since last shift", async () => {  // #415
    const since = await p.textContent("#view-today section:last-of-type");
    check(/Came back on \(1\): F-\d+ \(on again (\d{2}-\d{2} )?\d{2}:\d{2} (EST|EDT)\)/.test(since), `a fault on again with no repair, with when: "${since}"`);
  });
  await part("what the top list holds back", async () => {  // #420
    const line = await p.textContent("#mv-left-out");
    check(line === `Not shown: ${HELD.length} happening now. Show these ${HELD.length} in Findings`, `said: "${line}"`);
    check((await p.getAttribute("#mv-left-out", "class")).includes("warn"), "not small print");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/today-next.png`, fullPage: true });
    await p.click("#mv-left-out a");
    await p.waitForSelector("#findings-today-left", { timeout: W });
    const ids = (await p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => +r.dataset.finding))).sort((a, c) => a - c);
    check(JSON.stringify(ids) === JSON.stringify(HELD), `the list holds exactly those: ${JSON.stringify(ids)}`);
    const said = await p.textContent("#findings-today-left");
    check(said === `Only the ${HELD.length} open findings Today did not show for Alpha Campus. All findings`, `and says so: "${said}"`);
  });

  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
