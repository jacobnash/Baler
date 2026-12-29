// #607 in a real browser (tests/test_single_findings_lists.py): Alpha in Tokyo, Zulu in Toronto, the server in UTC.
// Findings, Alarms and fault history show each site's times on its clock with its zone; a list over both says so
// once; the snooze, due and mute forms say which clock a typed time is read on before it is saved.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000, W = 15000;
// Tokyo's zone as the server writes it (JST) and as this browser does (en-US has no letters for it: GMT+9)
const JST = "(?:JST|GMT\\+9)";
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const failed = [], errs = [];
async function part(name, fn) {
  try { await fn(); } catch (e) { failed.push(name); console.log("not ok", name, "-", String(e.message || e).split("\n")[0]); }
}

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/#findings");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#findings-table", { timeout: T });

  await part("the Findings list", async () => {
    const line = await p.textContent("#findings-zone");
    check(line === "Times are each site's own clock, with its zone.", `the list says its clocks once: "${line}"`);
    const rows = await p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.textContent));
    check(rows.some((r) => r.includes("AHU-1:") && / JST/.test(r)) && rows.some((r) => r.includes("Zulu AHU-1") && / E[SD]T/.test(r)) && !rows.some((r) => /UTC/.test(r)),
      `each row on its site's clock: ${JSON.stringify(rows.map((r) => r.slice(0, 160)))}`);
  });
  await part("a day typed on a finding", async () => {
    await p.click("#findings-table tbody tr:has-text('AHU-1:') a");
    await p.waitForSelector("[data-act=Snooze]", { timeout: W });
    await p.click("[data-act=Snooze]");
    const snooze = await p.textContent("#ui-dialog [data-hint=until]");
    check(new RegExp(`Asia/Tokyo \\(${JST}\\)`).test(snooze), `the snooze day says its clock before it is saved: "${snooze}"`);
    await p.click("#ui-dialog-cancel");
    await p.click("[data-act=Assign]");
    const due = await p.textContent("#ui-dialog [data-hint=due]");
    check(new RegExp(`Asia/Tokyo \\(${JST}\\)`).test(due), `and the due day: "${due}"`);
    await p.click("#ui-dialog-cancel");
  });

  await p.click("a[data-tab=alarms]");
  await p.check("input[name=alarm-state][value=all]");
  await p.waitForFunction(() => document.querySelector("#alarms-info").textContent.includes("shown") && document.querySelector("#alarm-list .alarm-acked"), null, { timeout: T });
  await part("the Alarms list", async () => {
    const info = await p.textContent("#alarms-info");
    check(info.includes("times are each site's own clock, with its zone"), `the list says its clocks once: "${info}"`);
    const row = await p.textContent("#alarm-list .alarm:has(.alarm-acked)");
    check(row.includes("Alpha Campus: AHU-1 heating valve") && new RegExp(`acked \\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2} ${JST}`).test(row) && !/UTC/.test(row),
      `Alpha's alarm names its site and is on Tokyo's clock: "${row}"`);
  });
  await part("the mute form", async () => {
    await p.click("#alarm-list .alarm:has(.alarm-acked) button.mute");
    await p.waitForSelector("#mute-until", { timeout: W });
    const label = await p.textContent("label:has(#mute-until)");
    check(new RegExp(`Alpha Campus's clock, Asia/Tokyo, ${JST}`).test(label), `the end says its clock before it is saved: "${label}"`);
    const [value, tokyo] = await p.evaluate(() => [document.querySelector("#mute-until").value, BalerChart.wall(Date.now() + 4 * 3600e3, "Asia/Tokyo")]);
    check(value.slice(0, 13) === tokyo.slice(0, 13), `and offers four hours on, on that clock: ${value} (${tokyo})`);
    await p.fill("#mute-reason", "contractor on site");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#alarm-list .mute-note", { timeout: W });
    const note = await p.textContent("#alarm-list .mute-note");
    check(new RegExp(`until \\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2} ${JST}`).test(note), `the mute note is on Tokyo's clock: "${note}"`);
  });
  await part("fault history", async () => {
    await p.waitForSelector("#faults-list .seg", { timeout: W });
    const titles = await p.$$eval("#faults-list tr[data-fault]", (rs) => rs.map((r) => [r.dataset.fault, r.querySelector(".seg").title]));
    check(titles.some(([k, x]) => k.endsWith("|AHU-1") && new RegExp(` ${JST} – .+ ${JST}$`).test(x)) && titles.some(([k, x]) => k.includes("Zulu") && / E[SD]T – .+ E[SD]T$/.test(x)),
      `each fault's period on its site's clock: ${JSON.stringify(titles)}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/alarms-site-clock.png`, fullPage: true });
  });

  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
