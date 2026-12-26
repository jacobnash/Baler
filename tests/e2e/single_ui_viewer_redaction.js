// QA A4 in a real browser (tests/test_single_access.py): a viewer's Jobs tab says a job failed, not why,
// and the Alarms tab lists the rule with no code anywhere on the page; an admin still sees the error.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SECRET = process.env.SECRET;
const SHOTS = process.env.SHOTS || "";
const T = 30000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  async function login(email) {
    await p.goto(BASE + "/ui/");
    // the page decides from /auth/me whether someone is logged in: wait for it to show one or the other
    await p.waitForSelector("#logout:not([hidden]), #view-login:not([hidden])", { timeout: T });
    if (await p.isVisible("#logout")) await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", email);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  }
  const jobRow = async () => { await p.click("#tabs a[data-tab=jobs]");
    await p.waitForSelector("tr[data-job=nightly]", { timeout: T }); return p.textContent("tr[data-job=nightly]"); };

  await login("viewer@example.com");
  const row = await jobRow();
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/viewer-jobs.png` });
  check(row.includes("failed") && !row.includes("NameError"), `the viewer's job row says failed, not why: "${row.trim()}"`);
  await p.click("#tabs a[data-tab=alarms]");
  await p.waitForSelector("#rule-list .rule", { timeout: T });
  check((await p.textContent("#rule-list")).includes("too warm"), "the viewer sees the rule by name");
  check(!(await p.content()).includes(SECRET), "no code or error text anywhere on the viewer's page");
  check(!(await p.isVisible("#rule-list button")), "and no Edit button to open it");

  await login("admin@example.com");
  check((await jobRow()).includes("NameError"), "an admin still sees why it failed");
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
