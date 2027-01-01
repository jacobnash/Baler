// Snoozing a finding in a real browser (tests/test_single_findings_snooze.py): a date picker that starts tomorrow in
// the site's zone (the browser is put in a zone where it is another day), and quick choices that snooze in one click,
// but never by a double-click on Snooze.
const { chromium } = require("playwright");
const { BASE, PASS, FID, TZ, TOMORROW, MONDAY, SHOTS = "" } = process.env;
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
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/snooze-dialog.png` });

  let sent = 0;
  p.on("request", (r) => { if (r.method() === "POST" && /\/snooze$/.test(r.url())) sent += 1; });
  // the dialog opens under the pointer: the second click of a double-click on Snooze must not choose a day
  for (const [width, height] of [[1366, 700], [1024, 800]]) {
    await p.click("#ui-dialog-cancel");
    await p.setViewportSize({ width, height });
    await p.dblclick('button[data-act="Snooze"]', { timeout: T });
    await p.waitForTimeout(300);
    const under = await p.evaluate(() => document.querySelector("#ui-dialog button[data-snooze]:hover")?.textContent);
    check(sent === 0 && await p.isVisible("#ui-dialog[open]"), `a double-click on Snooze at ${width}x${height} only opens the dialog (pointer over: ${under})`);
  }
  // the same wherever the dialog is laid out: a second click on a quick choice itself
  await p.hover("#ui-dialog button[data-snooze]");
  await p.mouse.down({ clickCount: 2 });
  await p.mouse.up({ clickCount: 2 });
  await p.waitForTimeout(300);
  check(sent === 0 && await p.isVisible("#ui-dialog[open]"), "the second click of a double-click chooses no day");

  // a day that has come is refused in the dialog's own box, the date kept (#626: the server's words, not the browser's popup)
  await p.fill("#ui-dialog input[name=until]", "2020-01-01");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog-error:not([hidden])", { timeout: T });
  const said = await p.textContent("#ui-dialog-error");
  check(await p.isVisible("#ui-dialog[open]") && /already come/.test(said) && await p.inputValue("#ui-dialog input[name=until]") === "2020-01-01"
    && await p.isVisible('button[data-act="Snooze"]'), `a past date keeps the dialog open, says why and snoozes nothing (${said})`);

  // the days on a Sunday, a Monday and the last day of a year (noon UTC is the same day at the site)
  for (const [today, want] of [["2026-12-27", "Tomorrow, Mon 28 Dec 2026-12-28|One week, Sun 3 Jan 2027-01-03"],
    ["2026-12-28", "Tomorrow, Tue 29 Dec 2026-12-29|Monday, Mon 4 Jan 2027-01-04"],
    ["2026-12-31", "Tomorrow, Fri 1 Jan 2027-01-01|Monday, Mon 4 Jan 2027-01-04|One week, Thu 7 Jan 2027-01-07"]]) {
    await p.click("#ui-dialog-cancel");
    await p.clock.setFixedTime(today + "T12:00:00Z");
    await p.click('button[data-act="Snooze"]');
    const got = await p.evaluate(() => [...document.querySelectorAll("#ui-dialog button[data-snooze]")].map((x) => `${x.textContent} ${x.dataset.snooze}`).join("|"));
    check(got === want, `the quick choices on ${today}: ${got}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/snooze-${today}.png` });
  }
  await p.clock.setFixedTime(new Date());
  await p.click("#ui-dialog-cancel");

  clicks = 0;
  sent = 0;
  await click('button[data-act="Snooze"]');
  await click(`#ui-dialog button[data-snooze="${MONDAY}"]`);
  await p.waitForSelector('button[data-act="Unsnooze"]', { timeout: T });
  check(clicks === 2 && sent === 1, `snoozed to Monday in two clicks (${clicks})`);
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
