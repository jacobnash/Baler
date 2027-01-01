// #572 in a real browser (tests/test_single_findings_bulk.py): rows of the Findings list are selected, "select all
// shown" picks every row shown, one Acknowledge takes them all, and the page says how many were done and lists the
// refused ones with why. The finding's page links an admin to its rule.
const { chromium } = require("playwright");
const { BASE, PASS, FID, SHOTS = "" } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.goto(`${BASE}/ui/#findings`);
  await p.waitForSelector("#findings-table", { timeout: T });
  if (await p.$("#findings-site")) {  // #635: the list opens on Today's site; this test acts across sites
    await p.selectOption("#findings-site", "");
    await p.waitForSelector("#findings-table", { timeout: T });
  }
  const rows = await p.$$eval("#findings-table tbody tr", (xs) => xs.length);
  check(rows > 1 && (await p.$$eval("#findings-table input.finding-pick", (xs) => xs.length)) === rows, `each of the ${rows} rows has a checkbox`);
  check(await p.isHidden("#findings-bulk"), "no bar while nothing is selected");
  await p.click("#findings-table thead input.finding-pick-all");
  await p.waitForSelector("#findings-bulk:not([hidden])", { timeout: T });
  check((await p.textContent("#findings-bulk b")).trim() === `${rows} selected`, `"select all shown" selects the ${rows} rows shown`);
  check(await p.url().endsWith("#findings"), "ticking a box does not open the finding");
  await p.click('#findings-bulk button[data-bulk="Acknowledge"]');
  await p.waitForSelector("#ui-dialog[open]", { timeout: T });
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#findings-bulk-said", { timeout: T });
  const said = (await p.textContent("#findings-bulk-said")).trim();
  check(/^\d+ done, [1-9]\d* refused/.test(said), `the page says what was done and refused: "${said.slice(0, 200)}"`);
  const refusals = await p.$$eval("#findings-bulk-refused li", (xs) => xs.map((x) => x.textContent));
  check(refusals.length > 0 && refusals.every((x) => /F-\d+: .+/.test(x)), `each refused one is listed with why: ${refusals.join(" | ")}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/bulk-said.png` });
  await p.goto(`${BASE}/ui/#findings/${FID}`);
  await p.waitForSelector("#finding-history", { timeout: T });
  const hist = await p.$$eval("#finding-history tbody tr", (xs) => xs.map((x) => x.textContent));
  check(hist.filter((x) => /acknowledged/.test(x)).length === 1, "the finding has its own history line");
  const link = await p.getAttribute("#finding-tune-link", "href");
  check(link === "#alarms/rule?id=r-hc", `the finding links to its rule: ${link}`);
  check(/every site/.test(await p.textContent("#finding-tune")), "and says the rule has no settings for one site yet");
  await p.click("#finding-tune-link");
  await p.waitForFunction(() => /editing rule r-hc/.test(document.querySelector("#rule-form-msg").textContent), null, { timeout: T });
  check(true, "the link opens the rule in its form");
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
