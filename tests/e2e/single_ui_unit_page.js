// Run by tests/test_single_unit_page_browser.py: an operator goes from "room 203 is hot" to the zone's temperature, its
// setpoint and the air handler (#400), then a building's contacts, a copy of it, groups and inspections. Fails (exit 1)
// on any missed step, page error or request to another origin.
const { chromium } = require("playwright");
const BASE = process.env.BASE, SHOTS = process.env.SHOTS || "", T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const errs = [], external = [];
  const signIn = async (email) => {
    const p = await (await b.newContext({ viewport: { width: 1280, height: 900 }, acceptDownloads: true })).newPage();
    p.on("pageerror", (e) => errs.push("pageerror " + e));
    p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
    p.on("request", (r) => { if (!r.url().startsWith(BASE) && !r.url().startsWith("blob:")) external.push(r.url()); });
    await p.goto(BASE + "/");
    await p.waitForFunction(() => document.querySelector("#login-title").textContent.includes("Log in"));
    await p.fill("#login-form [name=email]", email);
    await p.fill("#login-form [name=password]", process.env.PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    return p;
  };
  const shot = async (p, name) => { if (SHOTS) await p.screenshot({ path: SHOTS + name + ".png", fullPage: true }); };
  try {
    const p = await signIn("operator@example.com");
    // the page's last scripts come slower than its account: the page still opens
    const late = (r) => setTimeout(() => r.continue(), 1500);
    for (const s of ["**/inspections.js", "**/findings.js"]) await p.route(s, late);
    await p.reload();
    await p.waitForSelector("#view-today:not([hidden])", { timeout: 15000 });
    check(!errs.length, "a page whose scripts are slow still opens " + errs.join("; "));
    await p.unroute("**/inspections.js"); await p.unroute("**/findings.js");
    await p.click("a[data-tab=points]");
    // where it is, recorded through the page (#532)
    await p.fill("#search", "vav-1"); await p.press("#search", "Enter");
    await p.click('#tree .node:has-text("VAV-1"):not(.point)');
    await p.waitForSelector("#unit-facts", { timeout: T });
    check(/Serial number: not recorded/.test(await p.textContent("#unit-facts")), "what is not known is said");
    await p.click("#unit-facts-edit");
    for (const [k, v] of [["floor", "2"], ["room", "203"], ["make", "Acme"], ["serialNumber", "SN-9"]]) await p.fill(`#ui-dialog [data-field="${k}"]`, v);
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /Room: 203/.test((document.querySelector("#unit-facts") || {}).textContent), null, { timeout: T });
    // "room 203 is hot"
    await p.fill("#search", "room 203"); await p.press("#search", "Enter");
    await p.waitForFunction(() => /1 match by name/.test(document.querySelector("#search-info").textContent), null, { timeout: T });
    await p.click('#tree .node:has-text("VAV-1")');
    await p.waitForSelector('#unit-card [data-reading="VAV-1 Zone Temp"]', { timeout: T });
    const zone = await p.textContent('[data-reading="VAV-1 Zone Temp"]');
    check(/78.5 °F/.test(zone) && /72 °F/.test(zone), "the zone's temperature beside its setpoint: " + zone);
    check(/Alpha AHU-1: running/.test(await p.textContent("#unit-upstream")) && /61 °F.*setpoint 55 °F/.test(await p.textContent("#unit-upstream")), "the air handler's state");
    check(!(await p.isVisible("#tags")), "the tag table is behind Details");
    // its faults (#533)
    await p.waitForSelector("#unit-open a", { timeout: T });
    check(/Zone too warm/.test(await p.textContent("#unit-open")), "the open finding");
    await p.click("#unit-history summary");
    check(/once|1 time/.test(await p.textContent("#unit-history tbody")), "how often it came");
    check((await p.textContent("#rec-history")) === "Changes to this record", "the record's own history can't be taken for the unit's");
    await shot(p, "unit");
    await p.click("#unit-upstream a");
    await p.waitForFunction(() => /Alpha AHU-1/.test((document.querySelector("#unit-card h2") || {}).textContent), null, { timeout: T });
    // a building's contacts (#565)
    await p.fill("#search", "alpha campus"); await p.press("#search", "Enter");
    await p.click('#tree .node:has-text("Alpha Campus")');
    await p.waitForSelector("#contact-add", { timeout: T });
    check(/Waiting for data: 2 of 7 points/.test(await p.textContent("#site-waiting")), "a site says what it waits for: " + await p.textContent("#site-waiting"));
    check((await p.locator("#rec-copy-site").count()) === 0, "a person limited to some sites is not offered a copy");
    await p.click("#contact-add");
    await p.fill("#contact-trade", "HVAC"); await p.fill("#contact-name", "Sam <b>Lee</b>"); await p.fill("#contact-phone", "555 0100");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#contacts", { timeout: T });
    check(/Sam <b>Lee<\/b>/.test(await p.textContent("#contacts")), "a contact, its name as typed");
    await shot(p, "contacts");
    // the register (#518)
    await p.click("a[data-tab=inspections]");
    await p.click("#insp-add");
    await p.fill('#ui-dialog [data-field="kind"]', "Ventilation check"); await p.fill('#ui-dialog [data-field="months"]', "12"); await p.fill('#ui-dialog [data-field="source"]', "HTM 03-01 Part A");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector('#insp-table [data-state="never"]', { timeout: T });
    check((await p.textContent("#insp-count")) === " (1)", "the menu counts what needs someone");
    await p.click('#insp-table button:has-text("Record one done")');
    await p.fill('#ui-dialog [data-field="date"]', new Date(Date.now() - 3 * 86400e3).toISOString().slice(0, 10)); await p.fill('#ui-dialog [data-field="certificate"]', "C-77");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector('#insp-table [data-state="later"]', { timeout: T });
    check(/C-77/.test(await p.textContent("#insp-table")) && (await p.textContent("#insp-count")) === "", "one done, and nothing is due");
    const [d] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click("#insp-csv")]);
    check(/^inspections/.test(d.suggestedFilename()), "the list as a file");
    await shot(p, "inspections");
    // a new site like this one (#573)
    const a = await signIn("admin@example.com");
    await a.click("a[data-tab=points]");
    await a.click('#tree .node:has-text("Alpha Campus")');
    await a.click("#rec-copy-site");
    await a.fill("#copy-name", "Beta Campus"); await a.fill("#copy-tz", "Chicago");
    check(await a.isDisabled("#copy-create"), "nothing is made before it is previewed");
    await a.click("#copy-preview");
    await a.waitForSelector("#copy-create:not([disabled])", { timeout: T });
    check(/2 units and 7 points/.test(await a.textContent("#copy-says")), "the preview: " + await a.textContent("#copy-says"));
    await shot(a, "copy");
    await a.click("#copy-create");
    await a.waitForFunction(() => /Beta Campus/.test((document.querySelector("#site-card h2") || {}).textContent), null, { timeout: T });
    check(/none of its 7 points/.test(await a.textContent("#site-waiting")), "the copy is waiting for data");
    // a saved group and a building type (#559)
    await a.click("#unit-facts-edit"); await a.fill('#ui-dialog [data-field="primaryFunction"]', "Laboratory"); await a.click("#ui-dialog-ok");
    await a.waitForFunction(() => /Building type: Laboratory/.test((document.querySelector("#unit-facts") || {}).textContent), null, { timeout: T });
    await a.click("a[data-tab=energy]");
    await a.waitForSelector("#en-sites-group-save", { timeout: T });
    await a.selectOption("#en-sites", [{ label: "Alpha Campus" }, { label: "Beta Campus" }]);
    await a.click("#en-sites-group-save");
    await a.fill('#ui-dialog [data-field="name"]', "My campus"); await a.click("#ui-dialog-ok");
    await a.waitForSelector("#en-sites-group option[data-group]", { state: "attached", timeout: T });
    await a.selectOption("#en-sites", []);
    await a.selectOption("#en-sites-group", { label: "My campus (2)" });
    check((await a.$$eval("#en-sites option:checked", (l) => l.map((o) => o.textContent))).join() === "Alpha Campus,Beta Campus", "the group picks its sites");
    await shot(a, "groups");
    check(!external.length, "no request to another origin " + external.join());
    check(!errs.length, "no page errors " + errs.join("; "));
    console.log("ok all steps");
  } catch (e) { console.error(e, errs); process.exitCode = 1; } finally { await b.close(); }
})();
