// QA portfolio audit 2: the site calendar on the Energy page. An admin adds a closed week and sees it listed,
// deletes it through the in-page dialog; a viewer sees the calendar but no form and no Delete; a Delete from a tab
// showing an entry deleted since removes nothing, says so and reloads the list (#437).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
async function login(b, email) {
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 }, deviceScaleFactor: 1 });
  p.errs = [];
  p.on("pageerror", (e) => p.errs.push(String(e)));
  p.on("dialog", (d) => { p.errs.push("native dialog: " + d.message()); d.dismiss(); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", email);
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=energy]");
  await p.waitForSelector("#cal-list p, #cal-list table", { timeout: T });
  return p;
}
(async () => {
  const b = await chromium.launch();
  const p = await login(b, "admin@example.com");
  await p.selectOption("#cal-site", { label: "Riverside Hospital" });
  await p.waitForSelector("#cal-list p", { timeout: T });
  check((await p.textContent("#cal-list")).includes("No closed days or holidays"), "an empty calendar says so");
  check(!(await p.$eval("#cal-form", (f) => f.hidden)), "the admin has the form");
  await p.fill("#cal-form [name=from]", "2026-03-16");
  await p.fill("#cal-form [name=to]", "2026-03-20");
  await p.selectOption("#cal-form [name=kind]", "closed");
  await p.fill("#cal-form [name=label]", "March break");
  await p.click("#cal-form button[type=submit]");
  await p.waitForSelector('#cal-table tr[data-cal="March break"]', { timeout: T });
  const row = await p.textContent('#cal-table tr[data-cal="March break"]');
  check(row.includes("2026-03-16") && row.includes("2026-03-20") && row.includes("closed"), `the entry is listed: "${row}"`);
  check((await p.textContent("#cal-msg")).startsWith("Added."), "and the page says so");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/calendar.png` });
  await p.click('#cal-table tr[data-cal="March break"] button.del');
  await p.waitForSelector("#ui-dialog-ok", { timeout: T });
  check((await p.textContent("#ui-dialog")).includes("Delete closed 2026-03-16 to 2026-03-20 (March break)?"), "deleting asks, in the page");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#cal-list p", { timeout: T });
  check(!(await p.$("#cal-table")), "and it is gone");
  // the viewer: the calendar, no form, no Delete
  await p.fill("#cal-form [name=from]", "2026-02-16");
  await p.selectOption("#cal-form [name=kind]", "holiday");
  await p.fill("#cal-form [name=label]", "Family Day");
  await p.click("#cal-form button[type=submit]");
  await p.waitForSelector('#cal-table tr[data-cal="Family Day"]', { timeout: T });
  const v = await login(b, "viewer@example.com");
  await v.selectOption("#cal-site", { label: "Riverside Hospital" });
  await v.waitForSelector('#cal-table tr[data-cal="Family Day"]', { timeout: T });
  check(await v.$eval("#cal-form", (f) => f.hidden), "a viewer has no form");
  check(!(await v.$('#cal-table button.del')), "and no Delete");
  // an operator keeps the calendar too (#560)
  const o = await login(b, "operator@example.com");
  await o.selectOption("#cal-site", { label: "Riverside Hospital" });
  await o.waitForSelector('#cal-table tr[data-cal="Family Day"] button.del', { timeout: T });
  check(await o.isVisible("#cal-form") && !(await o.isVisible("#view-energy .not-editor")), "an operator has the form and Delete");
  await o.close();
  // a second admin tab still shows "Family Day" after the first deleted it (#437): its Delete removes nothing,
  // says so, and lists what is there now
  const q = await login(b, "admin@example.com");
  await q.selectOption("#cal-site", { label: "Riverside Hospital" });
  await q.waitForSelector('#cal-table tr[data-cal="Family Day"]', { timeout: T });
  await p.click('#cal-table tr[data-cal="Family Day"] button.del');
  await p.waitForSelector("#ui-dialog-ok", { timeout: T });
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#cal-list p", { timeout: T });
  await q.click('#cal-table tr[data-cal="Family Day"] button.del');
  await q.waitForSelector("#ui-dialog-ok", { timeout: T });
  await q.click("#ui-dialog-ok");
  await q.waitForSelector("#cal-list p", { timeout: T });
  check((await q.textContent("#cal-msg")).startsWith("That entry was already deleted"), "a stale tab's Delete says the entry was already deleted");
  check(!(await q.$("#cal-table")), "and its list is reloaded");
  check(p.errs.length === 0 && v.errs.length === 0 && q.errs.length === 0, "no page errors or native dialogs: " + [...p.errs, ...v.errs, ...q.errs].join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
