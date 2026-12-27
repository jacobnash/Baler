// Snoozing a finding in a real browser (tests/test_single_findings_snooze.py): a date picker that starts tomorrow in
// the site's zone (the browser is put in a zone where it is another day), and quick choices that snooze in one click.
const { chromium } = require("playwright");
const { BASE, PASS, FID, TZ, TOMORROW, MONDAY, WEEK, SHOTS = "" } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 }, timezoneId: TZ });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  let clicks = 0;
  const click = async (sel) => { clicks += 1; await p.click(sel, { timeout: T }); };
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.goto(`${BASE}/ui/#findings/${FID}`);
  await p.waitForSelector('button[data-act="Snooze"]', { timeout: T });

  await click('button[data-act="Snooze"]');
  await p.waitForSelector("#ui-dialog[open]", { timeout: T });
  const input = await p.evaluate(() => { const i = document.querySelector("#ui-dialog input[name=until]"); return [i.type, i.min, i.required]; });
  check(input[0] === "date" && input[2], `the date is a native date input that must be filled (${input})`);
  check(input[1] === TOMORROW, `the first day offered is tomorrow at the site, not in the browser's zone (${input[1]} / ${TOMORROW})`);
  const quick = await p.evaluate(() => Object.fromEntries([...document.querySelectorAll("#ui-dialog button[data-snooze]")].map((x) => [x.textContent, x.title])));
  check(JSON.stringify(quick) === JSON.stringify({ Tomorrow: TOMORROW, Monday: MONDAY, "One week": WEEK }), `the quick choices: ${JSON.stringify(quick)}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/snooze-dialog.png` });

  // a day that has come is not sent
  let sent = 0;
  p.on("request", (r) => { if (r.method() === "POST" && /\/snooze$/.test(r.url())) sent += 1; });
  await p.fill("#ui-dialog input[name=until]", "2020-01-01");
  await p.click("#ui-dialog-ok");
  check(await p.evaluate(() => document.querySelector("#ui-dialog").open && document.querySelector("#ui-dialog input[name=until]").validity.rangeUnderflow) && sent === 0,
    "a past date keeps the dialog open and nothing is sent");

  await click('#ui-dialog button[data-snooze="Monday"]');
  await p.waitForSelector('button[data-act="Unsnooze"]', { timeout: T });
  check(clicks === 2 && sent === 1, `snoozed to Monday in two clicks (${clicks})`);
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
