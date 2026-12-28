// Commands and schedules in a real browser, against real Windrow and its mock controller
// (tests/test_single_writes_windrow.py): an operator overrides a setpoint for an hour and
// relinquishes it, changes Saturday's occupancy and puts it back; a viewer sees the same
// priority array and schedules with no way to change them.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const SHOTS = process.env.SHOTS || "";
const PASS = process.env.PASS;
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

let p;
(async () => {
  const b = await chromium.launch();
  p = await b.newPage({ viewport: { width: 1280, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/writes-${name}.png`, fullPage: true }); };
  async function login(email) {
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
    await p.waitForSelector("#tree .node", { timeout: T });
  }
  async function open(name, filter) {  // find it with the search box, then select it
    await p.fill("#search", filter);
    await p.press("#search", "Enter");
    const n = p.locator("#tree .node", { has: p.locator(".nm", { hasText: new RegExp(`^${name}$`) }) }).first();
    await n.waitFor({ timeout: T });
    await n.click();
    await p.waitForTimeout(300);
  }

  await p.goto(BASE);
  await login("op@example.com");

  // a new install: commands are off until an admin turns them on for the site
  await open("zone-sp", "writable");
  await p.waitForSelector("#ctl-levels", { timeout: T });
  check((await p.textContent("#ctl-off")).includes("Commands are off for Harbor Point Tower and Pier 9. ") && !(await p.locator("#ctl-write").count()),
    "commands are off, for every site the switch affects by name, and the operator has no write form");
  await login("admin@example.com");
  await open("zone-sp", "writable");
  check((await p.textContent("#ctl-default-why")).startsWith("It can't be changed while commands are off for Harbor Point Tower"),
    "with commands off, an admin is told that, not that only an admin can change the default");
  await shot("off");
  await p.click("#ctl-enable");
  check((await p.textContent("#ui-dialog")).includes("Turn on commands for Harbor Point Tower and Pier 9"), "the switch lists every site it turns on");
  await p.fill("#ui-dialog [data-field=reason]", "commissioning signed off");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ctl-write", { timeout: T });
  check(await p.locator("#ctl-levels").count() > 0, "an admin turned commands on for site-a");
  // #491: the card says who turned commands on and why, and leads to the one write audit
  const onSiteClock = (text) => { const all = text.match(/\d\d:\d\d \S{3}/g) || []; return all.length > 0 && all.every((x) => /P[SD]T$/.test(x)); };
  await p.click(".ctl-switch summary");
  const flips = await p.textContent(".ctl-switch table");
  check(flips.includes("commands turned on") && flips.includes("admin@example.com") && flips.includes("commissioning signed off")
    && onSiteClock(flips) && onSiteClock(await p.textContent("#ctl-on")), "the Command card shows when commands were turned on (on its site's clock), by whom and why: " + flips);
  await shot("switch-history");
  await p.click(".ctl-switch .to-write-audit");
  await p.waitForSelector("#view-alarms:not([hidden]) #write-audit-table", { timeout: T });
  await p.waitForSelector("#mute-audit .to-write-audit", { timeout: T });  // its own request
  const wa = await p.textContent("#write-audit-table");
  check(wa.includes("Harbor Point Tower, Pier 9") && wa.includes("commissioning signed off") && await p.locator("#mute-audit .to-write-audit").count() === 1,
    "the write audit on Alarms has it too, by the sites it affects, and the mute audit links there");
  await shot("write-audit");
  await p.click("a[data-tab=points]");
  await open("Harbor Point Tower", "site");
  await p.waitForSelector(".ctl-switch details", { timeout: T });
  check((await p.textContent("#ctl-panel")).includes("Commands turned on and off") && onSiteClock(await p.textContent("#ctl-panel")),
    "the site's own record shows its command switch and history, on its clock");
  await shot("site-switch");
  await login("op@example.com");

  // the setpoint: write 65 at level 8 for an hour, then relinquish it
  await open("zone-sp", "writable");
  await p.waitForSelector("#ctl-write", { timeout: T });
  const opts = await p.$$eval("#ctl-write [name=level] option", (o) => o.map((x) => x.value));
  check(opts.join(",") === "8,9,10,11,12,13,14,15,16" && (await p.inputValue("#ctl-write [name=level]")) === "8",
    "an operator is offered levels 8-16 (17, the relinquish default, isn't a level), 8 chosen, each with its meaning");
  check(!(await p.locator("#ctl-write [name=permanent]").count()) && (await p.inputValue("#ctl-write [name=minutes]")) === "60",
    "an operator's write lasts 60 minutes by default and can't be made permanent");
  check((await p.textContent("#ctl-default")).includes("Only an admin can change it"), "the relinquish default is an admin's to change");
  check((await p.textContent("#ctl-write [name=level] option[value='8']")).includes("manual operator"), "level 8 reads 'manual operator'");
  check((await p.textContent("#ctl-panel")).includes('Through the BACnet driver (connector "site-a", instance w1)'), "the command card names the driver that carries it");
  await p.fill("#ctl-write [name=value]", "65");
  await p.fill("#ctl-write [name=reason]", "browser check");
  await p.click("#ctl-write button[type=submit]");
  await p.waitForSelector('#ctl-msg:has-text("controller reads 65")', { timeout: T });
  const row = await p.textContent("#ctl-levels .lvl-8");
  check(row.includes("65") && row.includes("op@example.com") && row.includes("browser check"), "level 8 holds 65, who and why");
  await p.waitForSelector("#overrides:not([hidden])", { timeout: T });
  check(/1 override in force/.test(await p.textContent("#overrides-sum")), "the Points view lists the override in force");
  await shot("override");
  await p.click("#ctl-levels .lvl-8 .relinquish");
  await p.fill("#ui-dialog [data-field=reason]", "done checking");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#ctl-msg:has-text("Relinquished level 8")', { timeout: T });
  let back = null;  // the controller's own reading, as Baler has it from Windrow
  for (let i = 0; i < 40 && back !== 72; i++) {
    back = await p.evaluate(async () => {
      const r = await fetch("/api/read?filter=" + encodeURIComponent('writable and kind=="Number"'), {
        headers: { Accept: "application/json", Authorization: "Bearer " + localStorage.getItem("baler.token") } });
      const g = await r.json();
      const v = g.rows && g.rows[0] && g.rows[0].curVal;
      return v && typeof v === "object" ? v.val : v;
    });
    if (back !== 72) await p.waitForTimeout(500);
  }
  check(!(await p.locator("#ctl-levels .lvl-8").count()) && back === 72, "relinquished: level 8 is empty and the controller is back at 72");
  await p.click('#ctl-panel summary:text-matches("^Audit")');
  const audit = await p.textContent("#ctl-audit");
  check(audit.includes("browser check") && audit.includes("done checking") && audit.includes("relinquish"),
    "the audit has the write and the relinquish, with why");
  // Windrow reads the controller's array after a command: reopen until its report shows the relinquish
  const settled = /Now: 72, commanded by level 14 .* the controller's array, reported \d+ s ago/;
  let nowText = "", warns = "";
  for (let i = 0; i < 20; i++) {
    if (i) { await p.waitForTimeout(1000); await open("zone-sp", "writable"); await p.waitForSelector("#ctl-now", { timeout: T }); }
    nowText = await p.textContent("#ctl-now");
    warns = (await p.$$eval(".ctl-warn", (l) => l.map((x) => x.textContent))).join(" | ");
    if (settled.test(nowText)) break;
  }
  check(settled.test(nowText) && /Level 14 .* is held on the controller by something other than Baler: Baler can't end it/.test(warns),
    `the card says what commands the point now (level 14, held outside Baler) and that Baler can't end it [${nowText} | ${warns}]`);

  // an admin changes the relinquish default on its own, and puts it back
  await login("admin@example.com");
  await open("zone-sp", "writable");
  await p.waitForSelector("#ctl-write [name=permanent]", { timeout: T });
  check(true, "an admin can make an override permanent");
  await p.click("#ctl-default summary");
  await p.fill("#ctl-default-form [name=value]", "74");
  await p.fill("#ctl-default-form [name=reason]", "winter setting");
  await p.click("#ctl-default-form button[type=submit]");
  await p.waitForSelector('#ctl-default-msg:has-text("Relinquish default now 74")', { timeout: T });
  const said = await p.textContent("#ctl-default-msg");
  check(/was 72/.test(said), `the change says what it replaced, as the controller had it [${said}]`);
  await p.waitForSelector("#ctl-default-back", { timeout: T });
  await shot("default");
  await p.click("#ctl-default-back");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#ctl-default-msg:has-text("Relinquish default now 72")', { timeout: T });
  check((await p.textContent("#ctl-default-msg")).includes("was 74"), "put back to 72, and it says it was 74");
  check(!(await p.locator("#ctl-levels .lvl-17").count()), "the relinquish default never appears as an override");

  // QA writes 6: an admin has the site ask for a real reason; "x" is refused, in plain words
  await p.click("#ctl-reason-rule");
  await p.fill("#ui-dialog [data-field=reason]", "audit asked for reasons");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#ctl-on:has-text("A real reason is asked for here")', { timeout: T });
  check(true, "the admin's switch: a real reason is asked for at site-a");
  await login("op@example.com");
  await open("zone-sp", "writable");
  await p.waitForSelector("#ctl-write", { timeout: T });
  check((await p.textContent("#ctl-on")).includes("A real reason is asked for here"), "the operator is told a real reason is asked for");
  await p.fill("#ctl-write [name=value]", "66");
  await p.fill("#ctl-write [name=reason]", "x");
  await p.click("#ctl-write button[type=submit]");
  await p.waitForSelector('#ctl-msg:has-text("asks for a real reason")', { timeout: T });
  check(!(await p.locator("#ctl-levels .lvl-8").count()), `"x" is refused and nothing is commanded [${await p.textContent("#ctl-msg")}]`);
  await shot("real-reason");
  await login("admin@example.com");
  await open("zone-sp", "writable");
  await p.click("#ctl-reason-rule");
  await p.fill("#ui-dialog [data-field=reason]", "back to any reason");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#ctl-reason-rule:has-text("Ask for a real reason")', { timeout: T });
  await p.click('#ctl-panel summary:text-matches("^Audit")');
  const trail = await p.textContent("#ctl-audit");
  check(trail.includes("refused") && trail.includes("asks for a real reason"), "the refused attempt is in the point's audit");
  await login("op@example.com");

  // Saturday's occupancy: open 09:00-13:00 for an hour, then put back by hand
  await open("ahu-1", "windrowSite");
  await p.click("#sched-load");
  await p.waitForSelector(".sched-form", { timeout: T });
  const form = p.locator(".sched-form").first();
  check((await form.locator("[name=monday]").inputValue()).startsWith("07:00 active"), "Monday's occupancy read from the controller");
  await form.locator("[name=saturday]").fill("09:00 active, 13:00 inactive");
  await form.locator("[name=minutes]").fill("60");
  await form.locator("[name=reason]").fill("lobby event");
  await form.locator("button[type=submit]").click();
  await p.waitForSelector('#sched-msg:has-text("the controller now holds it")', { timeout: T });
  check((await p.locator(".sched-form").first().locator("[name=saturday]").inputValue()) === "09:00 active, 13:00 inactive",
    "Saturday read back from the controller as written");
  const active = p.locator("#sched-writes tr", { hasText: "lobby event" });
  check((await active.textContent()).includes("active"), "the change is listed as active, with its put-back time");
  await shot("schedule");
  await active.locator(".sched-revert").click();
  await p.waitForSelector('#sched-msg:has-text("Put back")', { timeout: T });
  check((await p.locator(".sched-form").first().locator("[name=saturday]").inputValue()) === "",
    "put back: Saturday is empty again on the controller");
  check((await p.locator("#sched-writes tr", { hasText: "lobby event" }).textContent()).includes("reverted"), "the change reads reverted");

  // a viewer: the same facts, no controls
  await login("viewer@example.com");
  await open("zone-sp", "writable");
  await p.waitForSelector("#ctl-levels", { timeout: T });
  check(!(await p.locator("#ctl-write").count()) && !(await p.locator(".relinquish").count()), "a viewer sees the priority array without write controls");
  await open("ahu-1", "windrowSite");
  await p.click("#sched-load");
  await p.waitForSelector(".sched-form", { timeout: T });
  check(!(await p.locator(".sched-form input").count()) && !(await p.locator(".sched-revert").count()),
    "a viewer sees the schedules without editing them");
  await shot("viewer");

  // the one 400 is the refused "x" above: the browser logs any 4xx response as a console error
  const unexpected = errs.filter((e) => !/status of 400/.test(e));
  check(!unexpected.length && errs.length - unexpected.length <= 1, "no page errors: " + errs.join(" | "));
  await b.close();
})().catch(async (e) => {
  console.error(e);
  if (SHOTS && p) await p.screenshot({ path: `${SHOTS}/writes-failed.png`, fullPage: true }).catch(() => {});
  if (p) console.error((await p.textContent("#view-points").catch(() => "")).slice(0, 1500));
  process.exit(1);
});
