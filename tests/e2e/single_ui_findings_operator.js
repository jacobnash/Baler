// The operator cold run (tests/test_single_findings_operator.py) in a real browser: Today is the building with one
// System line; a fixed fault still on is one sentence; the list marks snoozed findings, hides them on request and
// names the site with the number when it spans sites; the Fault history button opens the finding that holds a
// fault, or raises one only after a confirm; every time is building time with its zone.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "", PERSISTS = process.env.PERSISTS;
const T = 60000;
// a clock time not followed by the site's zone
const BARE = /\b\d{1,2}:\d{2}(?::\d{2})?(?![\d:])(?!\s?(?:EST|EDT))/;

// the bare time and what is around it, for the failure message
const bare = (t) => { const m = BARE.exec(t); return m ? t.slice(Math.max(0, m.index - 60), m.index + 20) : ""; };
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
// each part runs on its own: one that fails says so ("not ok") and the next still runs, so a run on code without
// one of these shows every part that is missing
const failed = [];
async function part(name, fn) {
  try { await fn(); } catch (e) { failed.push(name); console.log("not ok", name, "-", String(e.message || e).split("\n")[0]); }
}
const W = 15000;  // waits for what may not be there

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const posts = [];
  p.on("request", (r) => { if (r.method() === "POST" && /\/findings$/.test(r.url())) posts.push(r.url()); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.waitForSelector("#view-today h1", { timeout: T });

  // Today: the System line at the top, the persists sentence once, building time only
  await part("Today", async () => {
    const today = await p.textContent("#view-today");
    const said = today.match(/Marked fixed [^;]+; fault still showing on AHU-1 heating valve, not yet cleared/g) || [];
    check(said.length >= 1 && !/Recurred/.test(today), `the fixed fault still on is said as one sentence (${said.length})`);
    check(!today.includes("Sensor not reporting"), "the data item is not among the building's cards");
    check(!BARE.test(today), `every time on Today has the site's zone: ${bare(today)}`);
  });
  await part("Since last shift says each new finding's state", async () => {  // the review of 26d6670, LOW 5
    const got = await p.evaluate(() => {
      const card = [...document.querySelectorAll("#view-today section")].find((s) => s.querySelector("h2")?.textContent === "Since last shift");
      const li = card && [...card.querySelectorAll("li")].find((l) => /^New \(\d+\): /.test(l.textContent));  // #415: its count
      const rows = [...document.querySelectorAll("#view-today .mv-row")].map((r) => [r.dataset.finding, r.querySelector(".small")?.textContent || ""]);
      return li ? [...li.querySelectorAll("a")].map((a) => [a.getAttribute("href").split("/").pop(), a.nextSibling?.textContent || "",
        (rows.find(([id]) => id === a.getAttribute("href").split("/").pop()) || [])[1]]) : null;
    });
    check(got && got.length && got.every(([, said]) => /^ \(.+\)$/.test(said)), `each new one has its state: ${JSON.stringify(got)}`);
    // #415: its line says what happened to it, then its state as the Today list says it
    check(got.every(([, said, row]) => !row || row.startsWith(said.slice(2, -1).split(" · ").pop())), `in the words the Today list says it: ${JSON.stringify(got)}`);
    if (SHOTS) {
      const card = p.locator("#view-today section", { hasText: "Since last shift" }).first();
      await card.screenshot({ path: `${SHOTS}/today-since-last-shift.png` });
    }
  });
  await part("the System line", async () => {
    await p.waitForSelector("#mv-system", { timeout: W });
    const sys = await p.textContent("#mv-system");
    check(sys.startsWith("System: 1 data or connection problem (") && sys.includes("details"), `one System line: "${sys}"`);
    const first = await p.evaluate(() => {
      const v = document.querySelector("#view-today"), s = document.querySelector("#mv-system");
      const cards = [...v.querySelectorAll(".card, section, .mv-card")];
      return cards.length > 0 && !!(cards[0].compareDocumentPosition(s) & Node.DOCUMENT_POSITION_PRECEDING);
    });
    check(first, "at the top, before the cards");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/today-system-line.png`, fullPage: true });
    if (SHOTS) {
      const card = p.locator("#view-today li, #view-today .mv-item").filter({ hasText: "fault still showing" }).first();
      if (await card.count()) await card.screenshot({ path: `${SHOTS}/today-persists-item.png` });
    }

    // the System line's details: the data items only
    await p.click("#mv-system a");
    await p.waitForSelector("#view-findings h1", { timeout: W });
    await p.waitForFunction(() => document.querySelector("#view-findings h1").textContent.startsWith("System"), null, { timeout: W });
    const sysRows = await p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.textContent));
    check(sysRows.length === 1 && sysRows[0].includes("Sensor not reporting"), `its details are the data items: ${JSON.stringify(sysRows)}`);
    check(!/\bnull\b/.test(await p.textContent("#view-findings")), "no \"null\" shown on the System page");
  });

  // the Open list: two sites, so the numbers carry the site; the snoozed one marked, and hidden on request
  await p.goto(BASE + "/ui/#findings");
  await p.waitForFunction(() => document.querySelector("#view-findings h1")?.textContent === "Findings", null, { timeout: T });
  await p.waitForSelector("#findings-table", { timeout: T });
  if (await p.$("#findings-site")) {  // #635: the list opens on Today's site; these checks are across sites
    await p.selectOption("#findings-site", "");
    await p.waitForSelector("#findings-table", { timeout: T });
  }
  await part("no stray null on the page", async () => {  // the operator re-check on 501a5fb (05-findings.png)
    const nulls = await p.evaluate(() => {
      const w = document.createTreeWalker(document.querySelector("#view-findings"), NodeFilter.SHOW_TEXT);
      const out = [];
      for (let n = w.nextNode(); n; n = w.nextNode()) if (/\b(null|undefined)\b/.test(n.textContent)) out.push(n.textContent);
      return out;
    });
    check(!nulls.length, `no "null" or "undefined" shown on the Findings page: ${JSON.stringify(nulls)}`);
  });
  await part("the list's numbers", async () => {
    const refs = await p.$$eval("#findings-table tbody tr td:first-child", (ts) => ts.map((t) => t.textContent));
    check(refs.includes("Alpha F-1") && refs.includes("Zulu F-1") && !refs.includes("F-1"), `numbers with the site: ${refs.join(", ")}`);
  });
  await part("snoozed in the list", async () => {
    const snoozed = await p.$$eval("#findings-table tbody tr", (rs) => rs.filter((r) => r.textContent.includes("snoozed until")).map((r) => r.textContent));
    check(snoozed.length === 1 && /snoozed until \d{4}-\d{2}-\d{2} \d{2}:\d{2} (EST|EDT)/.test(snoozed[0]), `the snoozed finding is marked: ${snoozed[0]}`);
    const n = await p.$$eval("#findings-table tbody tr", (rs) => rs.length);
    await p.check("#findings-hide-snoozed", { timeout: W });
    await p.waitForFunction((k) => document.querySelectorAll("#findings-table tbody tr").length === k - 1, n, { timeout: W });
    const left = await p.textContent("#findings-table");
    check(!left.includes("snoozed until"), "Hide snoozed takes it off the list");
    await p.uncheck("#findings-hide-snoozed");
    await p.waitForFunction((k) => document.querySelectorAll("#findings-table tbody tr").length === k, n, { timeout: W });
  });
  await part("the list's times", async () => {
    const listText = await p.textContent("#view-findings");
    check(!BARE.test(listText), `every time in the list has the site's zone: ${bare(listText)}`);
  });

  // the persists finding's own page: the sentence once, no separate badge or check line
  await part("the persists card", async () => {
    await p.goto(BASE + `/ui/#findings/${PERSISTS}`);
    // the finding's own page (its h1 is its number and title), not the list it replaces
    await p.waitForFunction(() => /^F-\d+ AHU-1:/.test(document.querySelector("#view-findings h1")?.textContent || ""), null, { timeout: W });
    const page = await p.textContent("#view-findings");
    const once = (page.match(/fault still showing on/g) || []).length;
    check(once === 1 && !/Fault now/.test(page), `the persists card says it once (${once}), no "Fault now" beside it`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/finding-persists-card.png`, fullPage: true });
  });

  // Alarms > Fault history: the held fault opens its finding; raising one needs a confirm
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#faults-list table", { timeout: T });
  await part("a held fault opens its finding", async () => {
    await p.waitForSelector("#faults-list .open-finding", { timeout: W });
    const opens = await p.$$eval("#faults-list .open-finding", (as) => as.map((a) => a.textContent));
    check(opens.includes("Open finding Alpha F-1"), `a fault a finding holds opens it: ${opens.join(", ")}`);
  });
  await part("raising a finding is confirmed", async () => {
    const raise = p.locator("#faults-list tr", { hasText: "Discharge too cold" }).locator("button.raise-finding");
    check((await raise.textContent()) === "Raise a finding for this fault…", "an unheld fault has a clear action");
    await raise.click();
    await p.waitForSelector("#ui-dialog[open]", { timeout: W });
    check((await p.textContent("#ui-dialog")).includes("Raise a finding for this fault?"), "it asks first");
    await p.click("#ui-dialog-cancel");
    await p.waitForTimeout(500);
    check(posts.length === 0 && !/findings\/\d+/.test(p.url()), "cancel raises nothing");
    await raise.click();
    await p.waitForSelector("#ui-dialog[open]", { timeout: W });
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /#findings\/\d+/.test(location.hash), null, { timeout: W });
    check(posts.length === 1, "confirm raises it and opens it");
  });

  // #500: on a phone (its own page: touch, 390 px) a tap on a row opens that row's finding, and a dialog fits the screen
  await part("a phone", async () => {
    const c = await b.newContext({ viewport: { width: 390, height: 800 }, isMobile: true, hasTouch: true });
    const m = await c.newPage();
    await m.goto(BASE + "/ui/#findings");
    await m.fill("[name=email]", "admin@example.com");
    await m.fill("[name=password]", PASS);
    await m.tap("#login-submit");
    await m.waitForSelector("#findings-table tbody tr", { timeout: W });
    const fits = () => m.evaluate(() => document.documentElement.scrollWidth <= 390 && visualViewport.width === 390 && visualViewport.scale === 1);
    check(await fits(), "the findings list doesn't slide sideways");
    if (SHOTS) await m.screenshot({ path: `${SHOTS}/phone-findings-list.png` });
    const ids = await m.$$eval("#findings-table tbody tr", (l) => l.map((x) => x.dataset.finding)), opened = [];
    for (const id of ids.slice(0, 4)) {
      await m.locator(`#findings-table tr[data-finding="${id}"]`).scrollIntoViewIfNeeded();
      const at = await m.locator(`#findings-table tr[data-finding="${id}"]`).evaluate((r) => { const x = r.getBoundingClientRect(); return [150, x.top + x.height / 2]; });
      await m.touchscreen.tap(...at);  // where a finger lands, whatever is there
      await m.waitForFunction(() => /^#findings\/./.test(location.hash), null, { timeout: W });
      opened.push(await m.evaluate(() => location.hash.split("/")[1]));
      await m.waitForSelector("#findings-table", { state: "detached", timeout: W });  // the finding is drawn
      if (opened.length < Math.min(4, ids.length)) { await m.evaluate(() => { location.hash = "findings"; }); await m.waitForSelector("#findings-table tbody tr", { timeout: W }); }
    }
    check(JSON.stringify(opened) === JSON.stringify(ids.slice(0, 4)), `a tap on each row opened that row: ${opened.join(", ")}`);
    await m.locator('button[data-act="Won\'t fix"]').tap();
    await m.waitForSelector("#ui-dialog[open]", { timeout: W });
    const box = await m.evaluate(() => { const r = document.querySelector("#ui-dialog").getBoundingClientRect(); return [r.left, r.right, r.top, r.bottom]; });
    if (SHOTS) await m.screenshot({ path: `${SHOTS}/phone-wont-fix.png` });
    check(box[0] >= 0 && box[1] <= 390 && box[2] >= 0 && box[3] <= 800 && await fits(), `the won't-fix box is on the screen: ${box.map(Math.round)}`);
    await c.close();
  });

  // the review, round 10: after Acknowledge and Won't fix, the list's State column says the stored state at once
  await part("the State column after an action", async () => {
    await p.goto(BASE + "/ui/#findings");
    await p.waitForSelector("#findings-table", { timeout: W });
    await p.selectOption("#findings-state", "all");
    const row = '#findings-table tbody tr:has(td:first-child:text-is("Zulu F-1"))';
    await p.waitForSelector(row, { timeout: W });
    const id = await p.getAttribute(row, "data-finding");
    const cell = async () => (await p.textContent(`${row} td:nth-child(4)`)).trim();
    const stored = async () => p.evaluate(async (fid) => (await (await fetch(`/findings/${fid}`, {
      headers: { Authorization: `Bearer ${localStorage.getItem("baler.token")}` } })).json()).state_name, id);
    check((await cell()).startsWith("New"), `before: the State column says New: "${await cell()}"`);
    for (const [act, word] of [["Acknowledge", "Acknowledged"], ["Won't fix", "Won't fix"]]) {
      await p.goto(BASE + `/ui/#findings/${id}`);
      await p.waitForSelector(`button[data-act="${act}"]`, { timeout: W });
      await p.click(`button[data-act="${act}"]`);
      if (act === "Won't fix") { await p.waitForSelector("#ui-dialog[open]", { timeout: W }); await p.click("#ui-dialog-ok"); }
      await p.waitForFunction((a) => !document.querySelector(`button[data-act="${a}"]`), act, { timeout: W });
      await p.goto(BASE + "/ui/#findings");
      await p.waitForSelector(row, { timeout: W });
      check((await stored()) === word && (await cell()).startsWith(word),
        `after ${act}: stored "${await stored()}", the State column says "${await cell()}"`);
    }
  });
  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
