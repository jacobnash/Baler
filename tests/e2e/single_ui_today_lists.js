// Today and the Findings list as an operator (tests/test_single_today_lists.py), in a real browser: Today's System
// line names a connection stopped by hand (#489); the list is the building with one System line, opened in place,
// counted as Today counts, every item named after the thing it is; an admin's list has every item (#398).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000, W = 15000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
// each part runs on its own: one that fails says so ("not ok") and the next still runs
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
  await p.fill("[name=email]", "operator@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden]) h1", { timeout: T });

  await part("Today's System line", async () => {
    await p.waitForSelector("#mv-system", { timeout: W });
    const sys = await p.textContent("#mv-system");
    check(/AHU pier connection stopped by hand since \d{4}-\d{2}-\d{2} \d{2}:\d{2} (EST|EDT)/.test(sys), `names the stopped connection: "${sys}"`);
    check(sys.startsWith(`System: ${process.env.SYSTEM_1}`), `and counts the data items as the list does: "${sys}"`);
    check(!sys.includes("nothing to look at"), "never \"nothing to look at\" beside it");
    check((await p.getAttribute("#mv-system-connectors", "href")) === "#connectors", "with a link to Connectors");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/today-operator.png`, fullPage: true });
  });
  await part("Today in plain words", async () => {  // #389
    const today = await p.textContent("#view-today");
    check((await p.textContent("#mv-not-checked h2")) === "Not checked", "the units it cannot vouch for are \"Not checked\"");
    check((await p.textContent("#mv-not-checked p")).includes("not counted as healthy or as faults"), "and it says what that means");
    const old = ["Can't vouch", "need a look", "needs a look", "costed before not costed", "when its rule pack was switched on"].filter((w) => today.includes(w));
    check(!old.length, `none of the old words: ${JSON.stringify(old)}`);
  });

  // #592: the note says what it will hold before it is left, and lists what is done after it
  await part("the shift note", async () => {
    const says = await p.textContent("#mv-note-says");
    check(says.startsWith("For Alpha Campus only. Your actions on its findings since your last note are listed with it"), `before it is left: "${says}"`);
    check((await p.getAttribute(".mv-note-form textarea", "placeholder")) === "A note for the next shift at Alpha Campus", "for this building");
    await p.fill(".mv-note-form textarea", "<b>Acme</b> due at 10");
    await p.click(".mv-note-form button[type=submit]");
    await p.waitForSelector(".mv-note", { timeout: W });
    const id = process.env.FINDING;
    const r = await p.evaluate(async (fid) => (await fetch(`/findings/${fid}/ack`, { method: "POST", body: "{}",
      headers: { Authorization: `Bearer ${localStorage.getItem("baler.token")}`, "Content-Type": "application/json" } })).status, id);
    check(r === 200, `acknowledged after the note (${r})`);
    await p.evaluate(() => { location.hash = "findings"; });
    await p.waitForSelector("#findings-table", { timeout: W });
    await p.evaluate(() => { location.hash = "today"; });
    await p.waitForSelector(".mv-note-after", { timeout: W });
    const after = await p.textContent(".mv-note-after");
    check(/^After this note:F-1 AHU-1: .+: acknowledged \(\d{4}-\d{2}-\d{2} \d{2}:\d{2} (EST|EDT)\)$/.test(after), `and lists what was done after it: "${after}"`);
    check((await p.textContent(".mv-note p")) === "<b>Acme</b> due at 10" && !(await p.$(".mv-note b:text-is('Acme')")), "what a person typed is shown as typed");
  });

  // #398: the operator's list is the building, with one System line that opens in place
  await p.goto(BASE + "/ui/#findings");
  await p.waitForSelector("#findings-table", { timeout: T });
  await part("the operator's Findings list", async () => {
    const rows = await p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.textContent));
    check(rows.length >= 1 && rows.every((r) => !r.includes("Not reporting")), `building findings only: ${JSON.stringify(rows)}`);
    const line = await p.textContent("#findings-system summary");
    check(line === `System: ${process.env.SYSTEM_1}`, `one System line with Today's count: "${line}"`);
    check(!(await p.isVisible("#findings-system-table")), "closed until asked");
    await p.click("#findings-system summary");
    await p.waitForSelector("#findings-system-table", { state: "visible", timeout: W });
    const items = await p.$$eval("#findings-system-table tbody tr td:nth-child(2) a", (as) => as.map((a) => a.textContent));
    check(JSON.stringify(items) === JSON.stringify(["Not reporting: Daily energy output for Alpha Campus"]), `opened in place, named after the thing: ${JSON.stringify(items)}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/findings-operator.png`, fullPage: true });
  });
  await part("an admin's Findings list", async () => {
    const c = await b.newContext({ viewport: { width: 1366, height: 900 } });
    const a = await c.newPage();
    await a.goto(BASE + "/ui/#findings");
    await a.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await a.fill("[name=email]", "admin@example.com");
    await a.fill("[name=password]", PASS);
    await a.click("#login-submit");
    await a.waitForSelector("#findings-table", { timeout: T });
    const rows = await a.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.textContent));
    check(rows.some((r) => r.includes("Daily energy output for Alpha Campus")) && !(await a.$("#findings-system")), `an admin sees every item in the list: ${rows.length} rows`);
    await c.close();
  });
  // #389: one wording for findings read from readings Baler already held, on every screen that says so
  await part("past readings, in one wording", async () => {
    await p.uncheck("#findings-now");  // #557: an operator's list opens on what is happening now; this fault is past
    await p.waitForSelector("#findings-from-history", { timeout: W });
    const note = await p.textContent("#findings-from-history");
    check(note.includes("found in past readings") && !(await p.textContent("#view-findings")).includes("stored history"), `the Findings list: "${note}"`);
    await p.goto(BASE + `/ui/#findings/${process.env.PAST}`);
    await p.waitForSelector("#finding-from-history", { timeout: W });
    const one = await p.textContent("#finding-from-history");
    check(one.includes("past readings go back at most"), `the finding page: "${one}"`);
    check(!(await p.textContent("#view-findings")).includes("stored history"), "and nowhere else on it the old words");
    await p.goto(BASE + "/ui/#today");
    await p.waitForSelector("#mv-system", { timeout: W });
    check(!(await p.textContent("#view-today")).includes("stored history"), "nor on Today");
  });

  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
