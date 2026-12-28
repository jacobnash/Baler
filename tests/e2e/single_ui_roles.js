// What each role is shown, in a real browser (tests/test_single_ui_browser.py):
// admin, viewer, then operator, logged in one after another in the same tab.
// A control a role can't use is not shown; a route it can't use sends it home.
// Also: a viewer opens a fault's evidence from a dashboard's faults tile, and
// "New dashboard" starts a new record, leaving the open one as it was.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const SHOTS = process.env.SHOTS || "";
const PASS = process.env.PASS;
const DASH = process.env.DASH;  // id of a dashboard with a faults tile
const T = 60000;
// the pages a viewer and an operator ask for below and can't open: the server is asked too, and refuses (#599)
const CLOSED = /\/(script\/reference|auth\/users)$/;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  // Tagging asks for suggestions, which are off on this server: a 404 the page hides that card on
  p.on("console", (m) => { if (m.type() === "error" && !(/status of 404/.test(m.text()) && /\/tagging\/workbench/.test(m.location().url)) && !(/status of 403/.test(m.text()) && CLOSED.test(m.location().url))) errs.push(m.text()); });
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const vis = (sel) => p.isVisible(sel);
  async function login(email) {
    if (await vis("#logout")) { await p.click("#logout"); }
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", email);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
    await p.waitForSelector("#view-today h1", { timeout: T });
    const role = email.split("@")[0];
    landed[role] = { hash: await p.evaluate(() => location.hash), noteForm: await vis(".mv-note-form"),
                     buttons: await p.$$eval("#view-today button", (l) => l.map((x) => x.textContent.trim())) };
    if (SHOTS && !shotLanding[role]) { shotLanding[role] = true; await p.screenshot({ path: SHOTS + `landing-${role}.png`, fullPage: true }); }
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  }
  const landed = {}, shotLanding = {};
  // what one role is shown, tab by tab
  // the notes that say who can do what this role can't, on the page shown
  const notes = () => p.$$eval("section.view:not([hidden]) .not-admin, section.view:not([hidden]) .not-editor",
    (l) => l.filter((x) => x.offsetParent).map((x) => x.textContent.trim()));
  async function shown() {
    const out = {}, said = out.said = {};
    for (const tab of ["points", "alarms", "calcs", "dash", "energy", "jobs", "connectors", "tagging"]) {
      if (!(await vis(`a[data-tab=${tab}]`))) continue;
      await p.click(`a[data-tab=${tab}]`);
      await p.waitForSelector(`#view-${tab}:not([hidden])`);
      said[tab] = await notes();
    }
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#tree > ul > li");
    await p.click("#tree > ul > li:first-child > .node");
    await p.waitForTimeout(400);
    out.consoleTab = await vis("a[data-tab=console]");
    out.keysTab = await vis("a[data-tab=keys]");
    out.newSite = await vis("#rec-new-site");
    out.editTags = await vis("#rec-edit");
    out.addEquip = await vis("#rec-add-equip");
    out.whoDeletes = /An admin deletes/.test(await p.textContent("#rec-tools"));
    await p.click("a[data-tab=alarms]");
    await p.waitForTimeout(600);
    out.ruleForm = await vis("#rule-form");
    out.ruleEdit = await vis('.rule button:has-text("Edit")');
    out.rulePacks = await vis("#packs-browse");
    out.notify = await vis("#notify");
    out.ruleFilterRaw = await p.$$eval(".rule .body > .mono", (l) => l.length);  // a filter shown bare
    await p.click("a[data-tab=dash]");
    await p.waitForTimeout(400);
    out.dashNew = await vis("#dash-new");
    await p.click("a[data-tab=jobs]");
    await p.waitForTimeout(400);
    out.jobForm = await vis("#job-form");
    await p.evaluate(() => { location.hash = "console"; });  // typed into the address bar
    await p.waitForTimeout(400);
    out.consoleRoute = await vis("#view-console");
    return out;
  }
  try {
    const want = {
      admin: { consoleTab: true, keysTab: true, newSite: true, editTags: true, addEquip: true, whoDeletes: false, ruleForm: true, ruleEdit: true,
               rulePacks: true, notify: true, dashNew: true, jobForm: true, consoleRoute: true },
      viewer: { consoleTab: false, keysTab: false, newSite: false, editTags: false, addEquip: false, whoDeletes: false, ruleForm: false, ruleEdit: false,
                rulePacks: false, notify: false, dashNew: false, jobForm: false, consoleRoute: false },
      operator: { consoleTab: false, keysTab: false, newSite: true, editTags: true, addEquip: true, whoDeletes: true, ruleForm: false, ruleEdit: false,
                  rulePacks: false, notify: false, dashNew: true, jobForm: false, consoleRoute: false },
    };
    const adminOnly = ["alarms", "calcs", "energy", "jobs"], editorOnly = ["points", "dash", "tagging"];
    const silent = { admin: [], operator: [...adminOnly, "connectors"], viewer: [...adminOnly, ...editorOnly] };  // tabs with a note
    await p.goto(BASE + "/");
    for (const role of ["admin", "viewer", "operator"]) {
      await login(`${role}@example.com`);
      const got = await shown();
      const wrong = Object.keys(want[role]).filter((k) => got[k] !== want[role][k]);
      check(!wrong.length && got.ruleFilterRaw === 0,
        `${role} is shown what it can use: ${wrong.length ? "WRONG " + wrong.map((k) => `${k}=${got[k]}`).join(", ") : Object.entries(got).filter(([, v]) => v === true).map(([k]) => k).join(", ") || "read-only views"}`);
      const noted = Object.keys(got.said).filter((t) => got.said[t].length).sort();
      check(noted.join() === [...silent[role]].sort().join()
        && Object.values(got.said).flat().every((x) => /^Read-only: an (operator or )?admin /.test(x)),
        `${role} is told who can do what is not shown, on: ${noted.join(", ") || "no page (all is shown)"}`);
      if (SHOTS) {
        await p.click("a[data-tab=calcs]"); await p.click('a[data-cview="library"]'); await p.waitForTimeout(400);
        await p.screenshot({ path: SHOTS + `roles-${role}-library.png` });
        await p.click("a[data-tab=alarms]"); await p.waitForTimeout(400);
        await p.screenshot({ path: SHOTS + `roles-${role}.png`, fullPage: true });
      }
      const l = landed[role], writer = role !== "viewer";
      check(l.hash === "" && l.noteForm === writer && (writer || l.buttons.length === 0),
        `${role} lands on Today${writer ? ", with the shift note form" : ", read-only (no note form, no buttons)"}: ${JSON.stringify(l)}`);
    }

    // an explicit #hash still wins over the Today landing
    await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.evaluate(() => { location.hash = "alarms"; });
    await p.fill("[name=email]", "viewer@example.com");
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-alarms:not([hidden])", { timeout: T });
    check(!(await vis("#view-today")), "a sign-in with #alarms in the address lands on Alarms, not Today");

    // a viewer: from the dashboard's faults tile to the fault's evidence, read-only
    await login("viewer@example.com");
    await p.evaluate((id) => { location.hash = "dash/" + id; }, DASH);
    await p.waitForSelector(".tile-faults .evidence-link", { timeout: T });
    // #498: at 1440 pixels no tile cuts its table off, with long names and costs in two currencies
    await p.setViewportSize({ width: 1440, height: 900 });
    await p.route("**/dashboards/*/data*", async (route) => {
      const res = await route.fetch(), v = await res.json(), faults = v.tiles[0].data;
      const long = "Riverside Regional Hospital and Medical Centre, North Campus";
      faults.rows = [{ ...faults.rows[0], rule: "Heating and cooling at the same time in one air handler", equip_dis: "Air handling unit 12, operating theatres",
        site_dis: long, cost: 1234567.89, currency: "CAD", evidence: null }, { ...faults.rows[0], site_dis: long, evidence: null, cost: 5, cost_counted_elsewhere: true,
        cost_shared_with: ["Outside air damper hunting"], cost_shared_hours: 12 }, ...faults.rows];
      v.tiles.push({ type: "energy", title: "Energy", data: { kind: "energy", totals: { kwh: 98765432, cost: null, cost_by_currency: { CAD: { cost: 1 }, USD: { cost: 2 } } },
        sites: ["CAD", "USD"].map((currency) => ({ dis: long, kwh: 12345678.9, cost: 1234567.89, currency, doubtful: true })) } },
      { type: "table", title: "Table", data: { kind: "table", columns: ["dis", "siteRef", "equipRef", "note"], rows: [[long, long, long, long]] } });
      await route.fulfill({ response: res, json: v });
    });
    await p.evaluate(() => document.querySelector("#dash-apply").click());
    await p.waitForSelector(".tile-energy table", { timeout: T });
    const cut = await p.$$eval("#dash-tiles .tile", (l) => l.flatMap((t) => [...t.querySelectorAll("td")]
      .filter((c) => c.getBoundingClientRect().right > t.getBoundingClientRect().right + 1).map((c) => `${t.className}: ${c.textContent}`)));
    if (SHOTS) await p.screenshot({ path: SHOTS + "dashboard-1440.png", fullPage: true });
    check(!cut.length && /1,234,567.89 CAD/.test(await p.textContent(".tile-faults")), `at 1440 pixels every column of every tile is in view: ${JSON.stringify(cut)}`);
    await p.unroute("**/dashboards/*/data*");
    await p.setViewportSize({ width: 1280, height: 860 });
    await p.click(".tile-faults .evidence-link >> nth=0");
    await p.waitForSelector("#view-alarms:not([hidden])", { timeout: T });
    await p.waitForSelector("#evidence-verdict", { timeout: T });
    const verdict = await p.textContent("#evidence-verdict");
    if (SHOTS) await p.screenshot({ path: SHOTS + "roles-viewer-evidence.png", fullPage: true });
    check(/Hunting/.test(verdict), `a viewer opens a fault's evidence from the dashboard's faults tile: "${verdict.trim()}"`);

    // a viewer following a link to a page it can't open is told so, and the link's rest is not read as a site
    await p.evaluate(() => { location.hash = "users/x"; });
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    await p.waitForSelector("#toast .toast", { timeout: T });
    await p.waitForTimeout(1500);  // Today's own request: an error from it would land here
    const said = await p.textContent("#toast"), todayText = await p.textContent("#view-today");
    check(/users page is not open to your account/.test(said) && !/no such site/.test(todayText),
      `a viewer opening #users/x is told it can't open that page and sees Today: "${said.trim().slice(0, 90)}"`);

    // an operator: New dashboard while one is open makes a new one; the open one is unchanged
    await login("operator@example.com");
    const api = (path, method = "GET", body) => p.evaluate(async ([path, method, body]) => {
      const r = await fetch(path, { method, headers: { Authorization: "Bearer " + localStorage.getItem("baler.token"),
        "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
      return r.json();
    }, [path, method, body]);
    const before = (await api("/dashboards")).find((d) => d.id === DASH);
    const countBefore = (await api("/dashboards")).length;
    await p.evaluate((id) => { location.hash = "dash/" + id; }, DASH);
    await p.waitForSelector("#dash-bar:not([hidden])", { timeout: T });
    await p.click("#dash-new");
    await p.waitForSelector("#dash-form:not([hidden])", { timeout: T });
    const title = await p.textContent("#dash-form-title"), save = await p.textContent("#dash-save");
    const formId = await p.inputValue("#dash-form [name=id]"), nameVal = await p.inputValue("#dash-form [name=name]");
    const pick = await p.inputValue("#dash-pick"), hash = await p.evaluate(() => location.hash);
    await p.fill("#dash-form [name=name]", "Roles test new");
    await p.click("#dash-save");
    await p.waitForFunction((old) => /^#dash\/./.test(location.hash) && location.hash !== "#dash/" + old, DASH, { timeout: T });
    const after = (await api("/dashboards")).find((d) => d.id === DASH);
    const list = await api("/dashboards");
    check(title === "New dashboard" && save === "Create dashboard" && formId === "" && nameVal === "" && pick === "" && hash === "#dash"
      && JSON.stringify(after) === JSON.stringify(before) && list.length === countBefore + 1
      && list.some((d) => d.name === "Roles test new"),
      `New dashboard is its own record ("${title}", button "${save}", no id, chooser cleared); saving it added one and left "${before.name}" unchanged`);

    // an admin sees a Haystack source that can't be reached as failing, with why, and how far it is complete to
    await login("admin@example.com");
    await p.click("a[data-tab=jobs]");
    await p.waitForSelector('#source-list tr[data-source="Old SkySpark"]', { timeout: T });
    const srcRow = await p.textContent('#source-list tr[data-source="Old SkySpark"]');
    if (SHOTS) await p.screenshot({ path: SHOTS + "roles-sources.png" });
    check(/failing/.test(srcRow) && /never|\d/.test(srcRow) && /(Connection|refused|Error)/i.test(srcRow),
      `a source that can't be reached shows as failing, with its error: "${srcRow.replace(/\s+/g, " ").slice(0, 160)}"`);

    check(errs.length === 0, "no page errors: " + JSON.stringify(errs));
  } catch (e) {
    console.error("FAIL", e.message, JSON.stringify(errs));
    if (SHOTS) await p.screenshot({ path: SHOTS + "roles-fail.png", fullPage: true }).catch(() => {});
    await b.close();
    process.exit(1);
  }
  await b.close();
})();
