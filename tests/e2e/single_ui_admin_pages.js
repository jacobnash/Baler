// The admins' pages in a real browser (tests/test_single_ui_admin_pages.py): Audit, System, Security, In hand, and one
// person's access seen and ended from the Users page.
const { chromium } = require("playwright");
const { BASE, PASS } = process.env;
const SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await (await b.newContext({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1, acceptDownloads: true })).newPage();
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error" && !/status of 40[0134]/.test(m.text())) errs.push(m.text()); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/admin-${name}.png`, fullPage: true }); };
  async function signIn(email) {
    if (await p.isVisible("#logout")) await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("#login-form [name=email]", email);
    await p.fill("#login-form [name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  }
  const open = async (tab, sel) => { await p.evaluate((x) => { location.hash = x; }, tab); await p.waitForSelector(sel, { timeout: T }); };
  async function saved(button) {
    const [d] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click(button)]);
    return d.suggestedFilename();
  }

  await p.goto(BASE + "/ui/", { timeout: T });
  await signIn("leaver@example.com");  // a session of theirs, left open
  await p.evaluate(() => localStorage.clear());
  await p.reload({ timeout: T });
  await signIn("admin@example.com");

  await open("#users", '#users-table tr[data-user="leaver@example.com"]');
  await p.click('#users-table tr[data-user="leaver@example.com"] [data-act=access]');
  await p.waitForSelector("#ui-dialog .person-access", { timeout: T });
  const holds = await p.textContent("#ui-dialog");
  check(/Open sessions \(1\)/.test(holds) && /API keys \(1\)/.test(holds) && holds.includes("leaver script") && /Last sign-in: \S/.test(holds),
        "one page says what a person still holds");
  await shot("person-access");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => /stop working at once/.test(document.querySelector("#ui-dialog").textContent), null, { timeout: T });
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#users-table tr[data-user="leaver@example.com"] [data-act=toggle]:has-text("Enable")', { timeout: T });
  check(true, "one button ends it, and the account is disabled");

  await open("#audit", "#audit-rows");
  await p.fill("#audit-form [name=who]", "admin@example.com");
  await p.click("#audit-form button[type=submit]");
  await p.waitForFunction(() => { const r = [...document.querySelectorAll("#audit-rows tbody tr")]; return r.length && r.every((x) => x.cells[2].textContent === "admin@example.com"); }, null, { timeout: T });
  check(/all access ended/.test(await p.textContent("#audit-rows")), "the audit is filtered to one person");
  check(await saved("#audit-csv") === "audit.csv", "the audit downloads");
  await shot("audit");

  await open("#system", "#system-services");
  check(/Backups are not set up/.test(await p.textContent("#system-body")), "the System page says backups are not set up");
  await shot("system");

  await open("#security", "#security-ports");
  check(/listening/.test(await p.textContent("#security-ports")) && /opens no remote access/.test(await p.textContent("#security-body")), "the Security page says what is listening");
  check(await saved("#security-csv") === "security-and-network.csv", "it downloads");
  await shot("security");

  await signIn("viewer@example.com");
  check(!(await p.isVisible("a[data-tab=system]")) && !(await p.isVisible("a[data-tab=security]")) && !(await p.isVisible("a[data-tab=audit]")), "a viewer isn't offered the admins' pages");
  check(!/listening/.test(await p.textContent("#security-body")), "nor left what an admin saw");
  await open("#inhand", "[data-inhand-site]");
  const alpha = await p.textContent('[data-inhand-site="Alpha Campus"]'), zulu = await p.textContent('[data-inhand-site="Zulu Campus"]');
  check(alpha.includes("Alpha AHU-1 DAT") && /days/.test(alpha), "a viewer sees what is in hand and for how long");
  check(/can't see overrides at this site/.test(zulu), "a site whose points don't report it says so");
  await shot("in-hand");

  check(!errs.length, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
