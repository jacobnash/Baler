// #467 in a real browser (tests/test_single_calcs_params.py): a calc's overrides. A cleared value box is refused in
// words and nothing is stored; the site is picked by name; every override is listed with its site, value, the
// default beside it, who set it and when; one is removed with a reason; every row of the table names its site.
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
  const text = (sel) => p.textContent(sel);
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.click("a[data-tab=calcs]");
  await p.click('#calc-list tr[data-name="Offset"] .calc-open', { timeout: T });
  await p.waitForSelector("#calc-param-form", { timeout: T });

  const sites = await p.$$eval("#calc-param-form select[name=site] option", (l) => l.map((o) => o.textContent));
  check(sites.length === 3 && sites[0] === "S1" && /^S2 \(.*s2\)$/.test(sites[1]) && /^S2 \(.*s3\)$/.test(sites[2]),
    `the site is picked by name; two sites of one name, by name and id: ${sites}`);
  const rowSites = await p.$$eval("#calc-effective tbody .calc-row-site", (l) => l.map((x) => x.textContent));
  check(JSON.stringify(rowSites) === JSON.stringify(["S1", "S1", "S2", "S2"]), `every row names its site: ${rowSites}`);
  const old = await p.$$eval("#calc-overrides tbody tr", (l) => l.map((tr) => [...tr.cells].slice(0, 8).map((c) => c.textContent)));
  check(old.length === 2 && old[1][1] === "urn:equip:haystack:site:gone.ahu (no longer in the model)" && old[1][2] === "–",
    `an override of a deleted equip says so beside its id: ${JSON.stringify(old[1])}`);
  check(old[0][2] === "S1" && old[0][3] === "0" && old[0][4] === "1" && old[0][5] === "admin@example.com" && old[0][6] !== "",
    `an override stored as 0 is listed with its site, the default beside it, who and when: ${JSON.stringify(old)}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/calc-overrides.png`, fullPage: true });

  // a cleared box: refused in words, nothing stored
  await p.selectOption("#calc-param-form select[name=site]", { index: 1 });
  await p.fill("#calc-param-form input[name=value]", "");
  await p.click("#calc-param-form button[type=submit]");
  await p.waitForFunction(() => document.querySelector("#calc-param-msg").textContent.includes("A blank is not 0"), null, { timeout: T });
  check((await p.$$("#calc-overrides tbody tr")).length === 2, "a cleared box is refused in words and nothing is stored");
  // a word: the server says what it takes
  await p.fill("#calc-param-form input[name=value]", "abc");
  await p.click("#calc-param-form button[type=submit]");
  await p.waitForFunction(() => document.querySelector("#calc-param-msg").textContent.includes("is a number"), null, { timeout: T });
  check(true, `a word is refused: "${await text("#calc-param-msg")}"`);
  // what Number() would read as another number ("0x10" is 16) goes as typed, and is refused
  await p.fill("#calc-param-form input[name=value]", "0x10");
  await p.click("#calc-param-form button[type=submit]");
  await p.waitForFunction(() => document.querySelector("#calc-param-msg").textContent.includes("'0x10'"), null, { timeout: T });
  check((await p.$$("#calc-overrides tbody tr")).length === 2, `"0x10" is sent as typed and refused: "${await text("#calc-param-msg")}"`);

  // set S2 to 2: the form is drawn again; wait for the new row, not for a quiet network
  const before = await p.$("#calc-param-form");
  await p.fill("#calc-param-form input[name=value]", "2");
  await p.fill("#calc-param-form input[name=reason]", "S2 reads half");
  await p.click("#calc-param-form button[type=submit]");
  await p.waitForSelector("#calc-overrides tbody tr:nth-child(3)", { timeout: T });
  await p.waitForFunction((el) => !el.isConnected, before, { timeout: T });
  const set = await p.$$eval("#calc-overrides tbody tr", (l) => l.map((tr) => [tr.cells[2].textContent, tr.cells[3].textContent]));
  check(JSON.stringify(set) === JSON.stringify([["S1", "0"], ["–", "5"], ["S2", "2"]]), `S2 set to 2 by name: ${JSON.stringify(set)}`);

  // remove S1's 0, with a reason: S1 is back on the default
  await p.click('#calc-overrides tbody tr:first-child .override-remove');
  await p.waitForSelector("#ui-dialog[open] input[name=reason]", { timeout: T });
  await p.fill("#ui-dialog input[name=reason]", "a cleared box saved it as 0");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => document.querySelectorAll("#calc-overrides tbody tr").length === 2, null, { timeout: T });
  const left = await p.$$eval("#calc-overrides tbody tr", (l) => l.map((tr) => tr.cells[2].textContent));
  check(JSON.stringify(left) === JSON.stringify(["–", "S2"]), `removed: S1's is gone: ${left}`);
  const s1 = await p.$$eval("#calc-effective tbody tr", (l) => l.filter((tr) => tr.cells[1].textContent === "S1").map((tr) => tr.cells[2].textContent));
  check(s1.length === 2 && s1.every((x) => x.startsWith("1") && x.includes("default")), `S1 is back on the default: ${s1}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/calc-overrides-removed.png`, fullPage: true });
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
