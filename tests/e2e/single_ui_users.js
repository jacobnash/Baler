// Users and per-site access, in a real browser (tests/test_single_ui_users.py), item 8a:
// an admin adds a viewer limited to one site (with a one-time password), that viewer signs in,
// chooses their own password and is shown that site only; a viewer can't open Users.
const { chromium } = require("playwright");
const crypto = require("crypto");
const BASE = process.env.BASE;
const SHOTS = process.env.SHOTS || "";
const PASS = process.env.PASS;  // the admin's and the unlimited viewer's
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await (await b.newContext({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1 })).newPage();
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error" && !/status of 40[0134]/.test(m.text())) errs.push(m.text()); });
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/users-${name}.png`, fullPage: true }); };
  async function signIn(email, pw, landing = "#view-today:not([hidden])") {
    if (await p.isVisible("#logout")) await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("#login-form [name=email]", email);
    await p.fill("#login-form [name=password]", pw);
    await p.click("#login-submit");
    await p.waitForSelector(landing, { timeout: T });
  }
  async function siteNames() {
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#tree > ul > li", { timeout: T });
    return p.$$eval("#tree > ul > li > .node", (l) => l.map((n) => n.textContent.trim()));
  }

  await p.goto(BASE + "/ui/", { timeout: T });

  // 1. the admin adds a viewer limited to Alpha Campus, with a one-time password
  await signIn("admin@example.com", PASS);
  check((await siteNames()).join("|").includes("Zulu Campus"), "the admin sees every site, Zulu included");
  check(await p.isVisible("a[data-tab=users]"), "the admin is shown the Users tab");
  await p.click("a[data-tab=users]");
  await p.waitForSelector("#users-table", { timeout: T });
  await p.fill("#user-form [name=email]", "scoped@example.com");
  await p.selectOption("#user-form [name=role]", "viewer");
  await p.waitForSelector("#user-form [name=site] option:has-text('Alpha Campus')", { state: "attached", timeout: T });
  const site = p.locator("#user-form [name=site]"), siteSays = () => site.evaluate((x) => x.validationMessage);
  check(await site.inputValue() === "" && /choose/.test(await site.locator("option:checked").textContent()),
        "a new viewer's site starts unchosen, not on every site");
  await p.click("#user-add");
  if (SHOTS) await p.waitForTimeout(600);  // the browser fades its message in
  await shot("0-site-not-chosen");
  check(/Choose a site, or every site/.test(await siteSays()) && !(await p.locator('tr[data-user="scoped@example.com"]').count()),
        "adding a viewer with no site chosen is refused, and says why");
  await p.selectOption("#user-form [name=role]", "device");
  check(await site.isDisabled() && (await siteSays()) === "", "a device account isn't asked for a site");
  await p.selectOption("#user-form [name=role]", "viewer");
  await p.selectOption("#user-form [name=site]", { label: "Alpha Campus" });
  await p.click("#user-add");
  await p.waitForSelector("#ui-dialog input[data-once]", { timeout: T });
  const once = await p.inputValue("#ui-dialog input[data-once]");
  check(once.length >= 16, "a one-time password is shown once");
  await p.click("#ui-dialog-ok");
  const row = p.locator('#users-table tr[data-user="scoped@example.com"]');
  await row.waitFor({ timeout: T });
  check((await row.locator("[data-sites-of]").textContent()).includes("Alpha Campus")
        && !(await row.locator("[data-sites-of]").textContent()).includes("Zulu"), "the new user's row says Alpha Campus only");
  await p.click("#user-audit-box summary");
  await p.waitForSelector("#user-changes-rows", { timeout: T });
  check((await p.textContent("#user-changes-rows")).includes("scoped@example.com"), "the audit shows the user was created");
  check(!(await p.textContent("#user-changes-rows")).includes(once), "the audit never shows the one-time password");
  await shot("1-admin-added-scoped-viewer");

  // 2. that user signs in, replaces the one-time password, and is shown Alpha only
  await signIn("scoped@example.com", once, "#view-password:not([hidden])");
  check(await p.isVisible("#password-form"), "a one-time password must be replaced first");
  const mine = crypto.randomBytes(12).toString("base64url");
  await p.fill("#password-form [name=current]", once);
  await p.fill("#password-form [name=new]", mine);
  await p.fill("#password-form [name=confirm]", mine);
  await p.click("#password-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  const sites = await siteNames();
  check(sites.length === 1 && sites[0].includes("Alpha Campus"), `the limited user is shown Alpha only (${sites.join(", ")})`);
  check(!(await p.innerText("body")).includes("Zulu")
        && !(await p.$$eval("#view-users option, #user-list, #user-changes", (l) => l.map((n) => n.textContent).join(""))).includes("Zulu"),
        "nothing on the page names Zulu, nor what the admin's session left in the Users view");
  check(!(await p.isVisible("a[data-tab=users]")), "a limited viewer isn't shown Users");
  await shot("2-scoped-viewer-sees-alpha");
  const zulu = await p.evaluate(async () => (await fetch("/api/read?filter=site", { headers: {
    Accept: "application/json", Authorization: "Bearer " + localStorage.getItem("baler.token") } })).text());
  check(zulu.includes("Alpha") && !zulu.includes("Zulu"), "Haystack read of sites answers Alpha only");

  // 3. taking the last site away is refused in the dialog; every site is its own choice, and confirmed (#593)
  await signIn("admin@example.com", PASS);
  await p.click("a[data-tab=users]");
  await row.waitFor({ timeout: T });
  const said = () => row.locator("[data-sites-of]").textContent();
  await row.locator("[data-act=sites]").click();
  const every = p.locator("#ui-dialog [data-every-site]"), alpha = p.locator("#ui-dialog [data-site='Alpha Campus']");
  check(!(await every.isChecked()) && await alpha.isChecked(), "the dialog opens with Alpha ticked and Every site not");
  await alpha.uncheck();
  await p.click("#ui-dialog-ok");
  check(await p.isVisible("#ui-dialog[open]") && /at least one site/.test(await every.evaluate((x) => x.validationMessage)),
        "saving with nothing ticked is refused, and says why");
  if (SHOTS) await p.waitForTimeout(600);  // the browser fades its message in
  await shot("4-none-ticked-refused");
  await every.check();
  check(await alpha.isDisabled(), "Every site stands instead of the list");
  await shot("5-every-site-ticked");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog-ok:has-text('Give every site')", { timeout: T });
  await shot("6-every-site-confirm");
  check(await p.evaluate(() => document.activeElement.id) === "ui-dialog-cancel", "a dangerous confirmation opens on Cancel");
  await p.click("#ui-dialog-cancel");
  check((await said()).includes("Alpha Campus"), "not confirmed: still Alpha only");
  await row.locator("[data-act=sites]").click();
  await every.check();
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog-ok:has-text('Give every site')", { timeout: T });
  await p.keyboard.press("Shift+Tab");  // by keyboard alone: back one to the action, and Enter
  await p.keyboard.press("Enter");
  await p.waitForSelector('#users-table [data-sites-of="scoped@example.com"]:has-text("every site")', { timeout: T });
  check(true, "confirmed: every site");
  await row.locator("[data-act=sites]").click();
  await every.uncheck();
  await alpha.check();
  await p.click("#ui-dialog-ok");
  await p.waitForSelector('#users-table [data-sites-of="scoped@example.com"]:has-text("Alpha Campus")', { timeout: T });
  check(!(await said()).includes("every site"), "limited to Alpha again");

  // made admin and then viewer again: limited as before. An admin with no limit stored: which sites is asked (#606)
  const roleOf = (email) => p.locator(`#users-table [data-role-of="${email}"]`);
  const patched = () => p.waitForResponse((r) => r.request().method() === "PATCH" && r.url().includes("/auth/users/"));
  let sent = patched();
  await roleOf("scoped@example.com").selectOption("admin");
  await sent;
  await p.waitForSelector('#users-table [data-sites-of="scoped@example.com"]:has-text("every site (admin)")', { timeout: T });
  check((await said()).includes("as viewer or operator: Alpha Campus"), "an admin's row says the limit they would go back to");
  await shot("8-admin-with-a-limit-stored");
  sent = patched();
  await roleOf("scoped@example.com").selectOption("viewer");
  check((await (await sent).json()).sites.length === 1, "made viewer again: limited to the same site");
  await p.waitForFunction(() => !document.querySelector('[data-sites-of="scoped@example.com"]').textContent.includes("every site"), null, { timeout: T });
  await roleOf("second@example.com").selectOption("viewer");
  await p.waitForSelector("#ui-dialog[open] h3:has-text('second@example.com as viewer')", { timeout: T });
  check(!(await every.isChecked()) && !(await alpha.isChecked()), "an unlimited admin made viewer: the sites are asked, none ticked");
  await shot("9-role-change-asks-sites");
  await p.click("#ui-dialog-cancel");
  await p.waitForFunction(() => document.querySelector('[data-role-of="second@example.com"]').value === "admin", null, { timeout: T });
  check(true, "cancelled: still an admin");
  await roleOf("second@example.com").selectOption("viewer");
  await alpha.check();
  sent = patched();
  await p.click("#ui-dialog-ok");
  const second = await (await sent).json();
  check(second.role === "viewer" && second.sites.length === 1, "chosen: a viewer of that site");
  await p.waitForSelector('#users-table [data-sites-of="second@example.com"]:has-text("Alpha Campus")', { timeout: T });

  // the list of sites changes, or can't be read, while the page is open
  const SITE_READ = "**/api/read?filter=site";
  const zuluOnly = { rows: [{ id: { _kind: "ref", val: "haystack:site:zulu" }, dis: "Zulu Campus" }] };
  await p.route(SITE_READ, (r) => r.fulfill({ json: zuluOnly }));
  await row.locator("[data-act=sites]").click();
  await p.waitForSelector("#ui-dialog[open]", { timeout: T });
  const kept = p.locator("#ui-dialog input[value='urn:equip:haystack:site:alpha']");
  check(await kept.isChecked() && /no longer in the list/.test(await kept.locator("..").textContent()),
        "a stored site missing from the list is still a ticked row, by its id");
  await shot("6b-stored-site-missing");
  await p.click("#ui-dialog-cancel");
  await p.unroute(SITE_READ);
  await p.route(SITE_READ, (r) => r.fulfill({ status: 403, json: { error: "not now" } }));
  await row.locator("[data-act=sites]").click();
  await p.waitForSelector("#toast:has-text('could not be loaded')", { timeout: T });
  check(!(await p.isVisible("#ui-dialog[open]")), "no list of sites: the dialog says so and does not open");
  await p.click("a[data-tab=points]");
  await p.click("a[data-tab=users]");
  await p.waitForSelector("#user-msg:has-text('could not be loaded')", { timeout: T });
  await p.fill("#user-form [name=email]", "nolist@example.com");
  await p.click("#user-add");
  check(/could not be loaded/.test(await siteSays()), "no list of sites: the form says so and does not add a viewer");
  await shot("6c-site-list-failed");
  await p.unroute(SITE_READ);
  check(!(await p.evaluate(async () => (await fetch("/auth/users", { headers: { Authorization: "Bearer " + localStorage.getItem("baler.token") } })).text())).includes("nolist@"),
        "and no such account was made");

  // the sign-in rules: what always applies in words, and what an admin can add (#595)
  const rules = await p.locator("#sign-in-always").textContent();
  check(/commonly used/.test(rules) && /first part of their email/.test(rules), "the Users page says what a password must be");
  check(/5 wrong passwords in a row/.test(rules) && /must wait/.test(rules), "and how repeated sign-in attempts are held");
  check((await p.innerText("#password-days-note")).includes("applies at once to every account whose password is older than the limit, counted from when the account was created"),
    "the expiry setting says whom it applies to at once");
  await p.selectOption("#sign-in-rules [name=password_kinds]", "3");
  await p.click("#sign-in-save");
  await p.waitForSelector("#toast:has-text('Sign-in rules saved')", { timeout: T });
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.evaluate(() => { document.querySelector("#sign-in-rules").password_kinds.value = "1"; });  // so the 3 is the server's
  await p.click("a[data-tab=users]");
  await p.waitForFunction(() => document.querySelector("#sign-in-rules").password_kinds.value === "3", null, { timeout: T });
  await p.waitForSelector("#users-table", { timeout: T });
  check(true, "a stricter rule is kept");
  await shot("10-sign-in-rules");
  await row.locator("[data-act=password]").click();
  const pwBox = p.locator("#ui-dialog [name=password]"), show = p.locator("#ui-dialog [data-show=password]");
  await pwBox.fill("Sunshine-2024");
  check(await pwBox.getAttribute("type") === "password", "the new password is masked as it is typed");
  await shot("11-reset-masked");
  await show.click();
  check(await pwBox.getAttribute("type") === "text" && (await show.textContent()) === "Hide" && await show.getAttribute("aria-pressed") === "true",
        "a button shows it");
  await shot("12-reset-shown");
  await show.click();
  check(await pwBox.getAttribute("type") === "password", "and hides it again");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#toast:has-text('commonly used')", { timeout: T });
  check(!(await p.textContent("#toast")).includes("Sunshine-2024"), "a weak password is refused with the reason, not repeated");
  await row.locator("[data-act=password]").click();
  const typed = "Aa1-" + crypto.randomBytes(12).toString("base64url"), own = "Bb2-" + crypto.randomBytes(12).toString("base64url");
  await pwBox.fill(typed);
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#toast:has-text('must choose their own')", { timeout: T });
  await signIn("scoped@example.com", typed, "#view-password:not([hidden])");
  check(!(await p.isVisible("#tabs")), "a password an admin typed must be replaced before anything else");
  await shot("13-must-choose-own");
  await p.fill("#password-form [name=current]", typed);
  await p.fill("#password-form [name=new]", own);
  await p.fill("#password-form [name=confirm]", own);
  await p.click("#password-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  check(await p.isVisible("#tabs"), "then the pages open");

  // #494: an admin who may not save code is told so before typing, and by whom it can be allowed; an edit outlives leaving
  await signIn("plain@example.com", PASS);
  await p.click("a[data-tab=users]");
  const box = p.locator("[data-code-of='plain@example.com']");
  await box.waitFor({ timeout: T });
  const why = await p.textContent("tr[data-user='plain@example.com'] .code-why");
  check(await box.isDisabled() && /only an admin who may save code can \(admin@example\.com\)/.test(why), `the box is off, and says why: "${why}"`);
  check(await p.isEnabled("[data-code-of='admin@example.com']"), "a box that can be unticked stays on");
  await shot("16-may-not-save-code");
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-form .code-note:not([hidden])", { timeout: T });
  check(/can't save code here.*ask admin@example\.com/.test(await p.textContent("#rule-form .code-note")), "the rule form says it can't save, and who to ask, before typing");
  await p.fill("#rule-form [name=name]", "Half a rule");
  await p.fill("#rule-form [name=code]", "return v > 80");
  await p.click("#rule-form button[type=submit]");
  await p.waitForSelector("#rule-form-msg .error", { timeout: T });
  check(/ask admin@example\.com/.test(await p.textContent("#rule-form-msg")), "the refusal names who can allow it");
  await p.evaluate(() => { location.hash = "calcs/kpi"; });
  await p.click("#calc-new");
  check(/ask admin@example\.com/.test(await p.textContent("#calc-editor .code-note")), "the calc editor says so too");
  await p.fill("#calc-form [name=name]", "Half a KPI");
  await p.fill("#calc-form [name=expr]", "flow / sp");
  await p.click("a[data-cview=series]");
  await p.waitForSelector(".calc-draft-open", { timeout: T });
  await shot("17-unsaved-kpi");
  await p.reload();
  await p.click("a[data-tab=alarms]");
  await p.waitForFunction(() => document.querySelector("#rule-form").name.value, null, { timeout: T });
  check(await p.inputValue("#rule-form [name=name]") === "Half a rule" && await p.inputValue("#rule-form [name=code]") === "return v > 80",
        "an unsaved rule is still there after leaving the page and loading it again");
  await shot("18-unsaved-rule");
  {
  // a session that ends by itself keeps the edits for the same person (each calc its own), and for nobody else
  const unsaved = () => p.evaluate(() => Object.keys(sessionStorage).filter((k) => k.startsWith("baler.draft.")).length);
  const call = (method, path, body) => p.evaluate(async ([m, u, x]) => (await fetch(u, { method: m, body: x && JSON.stringify(x),
    headers: { Authorization: "Bearer " + localStorage.getItem("baler.token"), "Content-Type": "application/json" } })).json(), [method, path, body]);
  async function ended() {
    await call("DELETE", `/auth/sessions/${(await call("GET", "/auth/sessions")).find((x) => x.current).id}`);
    await p.evaluate(() => { location.hash = location.hash === "#findings" ? "today" : "findings"; });
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  }
  await p.route("**/dashboards/_/kpis", (r) => r.fulfill({ json: ["Occupied hours"] }));
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector("#calc-draft:not([hidden]) .calc-draft-open", { timeout: T });
  await p.click("#calc-new");  // a computed point, beside the KPI begun before
  await p.fill("#calc-form [name=name]", "Half a point");
  await p.evaluate(() => { location.hash = "calcs/kpi"; });
  await p.click("[data-draft='calc.new-kpi'] .calc-draft-open");
  await p.selectOption("#calc-form [name=rollup]", "weighted");
  await p.waitForSelector("#calc-form [name=weight] option[value='kpi:Occupied hours']", { state: "attached", timeout: T });
  await p.selectOption("#calc-form [name=weight]", "kpi:Occupied hours");
  await ended();
  check(await unsaved() === 3, "a session ended elsewhere keeps the unsaved rule and both calcs");
  await signIn("plain@example.com", PASS, "#logout:not([hidden])");
  await p.click("a[data-tab=alarms]");
  await p.waitForFunction(() => document.querySelector("#rule-form").name.value === "Half a rule", null, { timeout: T });
  await p.click("a[data-tab=calcs]");
  await p.waitForSelector("[data-draft='calc.new-series']", { timeout: T });
  await p.click("[data-draft='calc.new-kpi'] .calc-draft-open");
  check(await p.inputValue("#calc-form [name=name]") === "Half a KPI" && await p.inputValue("#calc-form [name=expr]") === "flow / sp"
        && await p.inputValue("#calc-form [name=weight]") === "kpi:Occupied hours" && await p.isVisible("#calc-restored"),
        "they are there for the same person, the KPI's weight too");
  await p.click("#calc-restored button");
  check(await p.inputValue("#calc-form [name=name]") === "" && !(await p.isVisible("#calc-restored")) && await unsaved() === 2, "until each is discarded");
  await p.unroute("**/dashboards/_/kpis");
  await ended();
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-form:not([hidden])", { timeout: T });
  check(await unsaved() === 0 && await p.inputValue("#rule-form [name=name]") === "" && !(await p.isVisible("#rule-form .code-note")),
        "another account signing in finds none, nor the note when they may save");

  // each rule keeps its own edit; one changed by someone else since is said when the edit comes back
  const rule = { filter: "point", code: "latest > 80", severity: "warning", enabled: false };
  const ra = await call("POST", "/rules", { ...rule, name: "Rule A" }), rb = await call("POST", "/rules", { ...rule, name: "Rule B" });
  await p.reload();
  const edit = (name) => p.click(`#rule-list .rule:has(b:text-is("${name}")) button:text-is("Edit")`);
  const said = () => p.textContent("#rule-form-msg");
  await edit("Rule A"); await p.fill("#rule-form [name=code]", "latest > 81");
  await edit("Rule B"); await p.fill("#rule-form [name=code]", "latest > 82");
  await edit("Rule A");
  const back = [await p.inputValue("#rule-form [name=code]"), await said()];
  await call("POST", "/rules", { ...rule, id: ra.id, name: "Rule A", code: "latest > 90" });
  await p.reload();
  await p.waitForSelector("#rule-list .rule", { timeout: T });
  await edit("Rule A");
  const since = [await p.inputValue("#rule-form [name=code]"), await said()];
  await edit("Rule B");
  const other = [await p.inputValue("#rule-form [name=code]"), await said()];
  check(ra.id && rb.id && back[0] === "latest > 81" && !/changed since/.test(back[1]) && since[0] === "latest > 81" && /changed since/.test(since[1])
        && other[0] === "latest > 82" && !/changed since/.test(other[1]), `each rule keeps its own edit, and says if the rule changed: ${JSON.stringify([back, since, other])}`);
  // saved here, then edited again: the save's own tidying is not someone else's change
  await p.fill("#rule-form [name=name]", "Rule B ");
  await p.fill("#rule-form [name=cost_per_hour]", "5.0");
  await p.click("#rule-form button[type=submit]");
  await p.waitForSelector("#rule-form-msg .okc", { timeout: T });
  await p.fill("#rule-form [name=code]", "latest > 83");
  await p.reload();
  await p.waitForSelector("#rule-list .rule", { timeout: T });
  await edit("Rule B");
  const own = [await p.inputValue("#rule-form [name=code]"), await said()];
  check(own[0] === "latest > 83" && /changes to rule .* are back/.test(own[1]) && !/changed since/.test(own[1]), `an edit after your own save is not called someone else's change: ${own[1]}`);
  const tab2 = await p.context().newPage();
  await tab2.goto(BASE + "/ui/#alarms", { timeout: T });
  await tab2.waitForSelector("#rule-form:not([hidden])", { timeout: T });
  await tab2.waitForSelector("#rule-list .rule", { timeout: T });
  await tab2.fill("#rule-form [name=name]", "In the other tab");
  const drafts2 = () => Object.keys(sessionStorage).filter((k) => k.startsWith("baler.draft.")).length;
  const before2 = await tab2.evaluate(drafts2);
  const two = await unsaved();
  await p.click("#logout");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  check(two === 2 && await unsaved() === 0, "Log out forgets every unsaved edit");
  const gone2 = await tab2.waitForFunction(() => !Object.keys(sessionStorage).some((k) => k.startsWith("baler.draft.")), null, { timeout: 10000 }).then(() => true, () => false);
  check(before2 === 1 && gone2, "in the browser's other tabs too");
  await tab2.close();

  // #613: the Console's history is its account's own, and goes when they log out or someone else signs in
  const kept = () => p.evaluate(() => Object.keys(localStorage).filter((k) => JSON.stringify(localStorage[k]).includes("6 * 7")).length);
  const ran = () => p.$$eval("#history option", (l) => l.map((o) => o.value).filter(Boolean));
  const ask = async () => {
    await p.click("a[data-tab=console]");
    await p.fill("#code", "6 * 7");
    await p.click("#run");
    await p.waitForFunction(() => document.querySelector("#out").textContent.includes("42"), null, { timeout: T });
  };
  await p.evaluate(() => localStorage.setItem("baler.console.history", '["6 * 7"]'));  // as saved before, whose is not known
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  check(await kept() === 0, "a Console history saved with no account's name is removed at sign-in");
  await ask();
  await p.reload();
  await p.click("a[data-tab=console]");
  await p.waitForSelector("#history option:nth-child(2)", { state: "attached", timeout: T });
  check((await ran()).join() === "6 * 7" && await kept() === 1, "the Console's history is there for the same person after a reload");
  await ask();
  await p.click("#logout");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  check(await kept() === 0 && (await ran()).length === 0 && await p.inputValue("#code") === "" && !(await p.textContent("#out")), "Log out removes it, and what was typed and shown");
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  await ask();
  await ended();
  check(await kept() === 1, "a session ended elsewhere keeps it for the same person");
  await signIn("plain@example.com", PASS, "#logout:not([hidden])");
  await p.click("a[data-tab=console]");
  await p.waitForSelector("#console-denied:not([hidden])", { timeout: T });
  check(await p.isHidden("#console-body") && /can't use the Console.*ask admin@example\.com/.test(await p.textContent("#console-denied")),
        "an admin who may not save code is told the Console needs it, and who to ask");
  await shot("19-console-needs-the-grant");
  check(await kept() === 0 && (await ran()).length === 0, "another account signing in finds no history");
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  await p.click("a[data-tab=console]");
  await p.waitForSelector("#console-body:not([hidden])", { timeout: T });

  // what is typed in the editor: the same person's again after a session that ended by itself, nobody else's
  await p.fill("#code", "'half typed'");
  await ended();
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  check(await p.inputValue("#code") === "'half typed'", "a session that ends by itself keeps the Console's editor for the same person");
  await ended();
  await signIn("plain@example.com", PASS, "#logout:not([hidden])");
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  check(!(await p.inputValue("#code")).includes("half typed"), "and empties it for another");

  // logged out in one tab: the other goes to the sign-in form with nothing left, and the next sign-in is not undone
  const tab3 = await p.context().newPage();
  await tab3.goto(BASE + "/ui/#console", { timeout: T });
  await tab3.waitForSelector("#console-body:not([hidden])", { timeout: T });
  await tab3.fill("#code", "6 * 7");
  await tab3.click("#run");
  await tab3.waitForFunction(() => document.querySelector("#out").textContent.includes("42"), null, { timeout: T });
  // and an answer still on its way when they log out is not shown to the next person (signIn logs out first)
  await p.click("a[data-tab=console]");
  await p.fill("#code", "import time\ntime.sleep(3)\n'late answer'");
  const late = p.waitForResponse((r) => r.url().includes("/script/run"), { timeout: T });
  await p.click("#run");
  await signIn("plain@example.com", PASS, "#logout:not([hidden])");
  await tab3.waitForSelector("#view-login:not([hidden])", { timeout: T });
  const left = await tab3.evaluate(() => [document.querySelector("#code").value, document.querySelector("#out").textContent,
    [...document.querySelectorAll("#history option")].map((o) => o.value).join(""), document.querySelector("#who").textContent].join(""));
  check(left === "", `Log out in one tab empties the Console in the other and shows its sign-in form: "${left}"`);
  check(await p.evaluate(() => !!localStorage.getItem("baler.token")) && await kept() === 0, "and leaves the next person signed in, with no history of the last");
  await late;
  await p.click("a[data-tab=console]");
  await p.waitForTimeout(300);
  check(!(await p.textContent("#out")) && !(await p.textContent("#run-info")), "an answer that comes after they log out is dropped");
  // the same for Axon being converted
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  await p.route("**/script/axon", async (r) => { await new Promise((go) => setTimeout(go, 2500)); await r.fulfill({ json: { status: "converted", python: "'late python'" } }); });
  await p.click("a[data-tab=console]");
  await p.fill("#code", "readAll(late)");
  const conv = p.waitForResponse((r) => r.url().includes("/script/axon"), { timeout: T });
  await p.click("#from-axon");
  await signIn("plain@example.com", PASS, "#logout:not([hidden])");
  await conv;
  await p.click("a[data-tab=console]");
  await p.waitForTimeout(300);
  check(!(await p.inputValue("#code")).includes("late") && !(await p.evaluate(() => JSON.stringify(localStorage))).includes("readAll(late)"),
        "nor is Axon converted for them put in the next person's editor or history");
  await p.unroute("**/script/axon");
  await tab3.close();

  // #611: an admin key made for someone before they are given the grant would have it too: the question names it
  await signIn("admin@example.com", PASS, "#logout:not([hidden])");
  await call("POST", "/auth/api-keys", { name: "old plain key", role: "admin", user: "plain@example.com" });
  await p.click("a[data-tab=users]");
  await p.click("[data-code-of='plain@example.com']");
  await p.waitForSelector("#ui-dialog-ok", { timeout: T });
  const asked = await p.textContent("#ui-dialog");
  check(/run code in the Console\?.*admin API key made for them can then do the same: old plain key \(made by admin@example\.com\)/.test(asked), `giving the grant names the keys that get it too: "${asked}"`);
  await shot("20-grant-names-keys");
  await p.click("#ui-dialog-cancel");
  }

  // 4. a viewer (every site) can't open Users, from the tab or the address bar, nor read it from the API
  await signIn("viewer@example.com", PASS);
  check((await siteNames()).length === 2, "an unlimited viewer is shown both sites");
  check(!(await p.isVisible("a[data-tab=users]")), "a viewer isn't shown the Users tab");
  await p.evaluate(() => { location.hash = "users"; });
  await p.waitForTimeout(500);
  check(!(await p.isVisible("#view-users")), "a viewer typing #users is sent elsewhere");
  const code = await p.evaluate(async () => (await fetch("/auth/users", { headers: {
    Authorization: "Bearer " + localStorage.getItem("baler.token") } })).status);
  check(code === 403, "the server refuses a viewer /auth/users (403)");
  await shot("7-viewer-no-users");

  // 5. nobody at the page: its own refreshes don't keep an admin signed in, and it goes back to the sign-in form (#597).
  // The page's clock is moved on here; the server's sessions are aged by the test (LAPSE)
  await p.close();
  const q = await b.newPage({ viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1 });
  q.on("pageerror", (e) => errs.push("pageerror " + e));
  await q.clock.install();
  const asked = [];
  q.on("request", (r) => { if (/^\/(alarms|auth\/me)/.test(new URL(r.url()).pathname)) asked.push([new URL(r.url()).pathname, r.headers()["x-baler-background"]]); });
  await q.goto(BASE + "/ui/#users", { timeout: T });
  await q.fill("#login-form [name=email]", "admin@example.com");
  await q.fill("#login-form [name=password]", PASS);
  await q.click("#login-submit");
  await q.waitForSelector("#sessions-table tr[data-session-of='admin@example.com']:has-text('this one')", { timeout: T });
  check(await q.locator("#sessions-table tr[data-session-of='viewer@example.com']").count() >= 1, "the open sessions are listed, whose and from where");
  check(await q.inputValue("#sign-in-rules [name=idle_minutes]") === "30" && await q.inputValue("#sign-in-rules [name=idle_minutes_viewer]") === "0",
        "30 minutes without use signs an admin out; a viewer, never");
  if (SHOTS) await q.screenshot({ path: `${SHOTS}/users-14-idle-and-sessions.png`, fullPage: true });
  const theirs = q.locator("#sessions-table tr[data-session-of='viewer@example.com']"), had = await theirs.count();
  await theirs.first().locator("[data-act=end-session]").click();
  await q.click("#ui-dialog-ok:has-text('End session')");
  await q.waitForFunction((n) => document.querySelectorAll("#sessions-table tr[data-session-of='viewer@example.com']").length === n - 1, had, { timeout: T });
  check(true, "an admin ends one of them");
  await q.click("a[data-tab=keys]");
  await q.waitForSelector("#key-form [data-site]", { timeout: T });
  await q.fill("#key-form [name=name]", "left on screen");
  await q.locator("#key-form [data-site]").first().check();
  await q.click("#key-form button[type=submit]");
  await q.waitForFunction(() => document.querySelector("#key-value").value && document.querySelector("#key-list tr[data-key='left on screen']"), null, { timeout: T });
  await q.click("a[data-tab=alarms]");
  await q.waitForSelector("#view-alarms:not([hidden])", { timeout: T });
  check(asked.length > 0 && asked.every(([, bg]) => !bg), "what a person asks for counts as use");
  asked.length = 0;
  await q.mouse.move(300, 300);
  await q.clock.runFor(30000);
  await q.waitForTimeout(300);
  check(asked.length > 0 && asked.every(([, bg]) => !bg), "so does a refresh while someone is moving the mouse or typing");
  await q.clock.runFor(45000);
  await q.waitForTimeout(300);
  asked.length = 0;
  await q.clock.runFor(60000);
  await q.waitForTimeout(300);
  check(asked.some(([u]) => u === "/alarms") && asked.some(([u]) => u === "/auth/me") && asked.every(([, bg]) => bg === "1"),
        "with nobody there, the page's own refreshes say so");
  check(await q.isVisible("#view-alarms"), "and it is still signed in");
  require("fs").writeFileSync(process.env.LAPSE, "");
  while (require("fs").existsSync(process.env.LAPSE)) await q.waitForTimeout(50);
  await q.clock.runFor(61000);
  await q.waitForSelector("#view-login:not([hidden]) #login-lapsed:has-text('signed out after 30 minutes without use')", { timeout: T });
  check(!(await q.isVisible("#tabs")) && !(await q.isVisible("#view-alarms")), "an hour unused: the page goes back to the sign-in form, and says why");
  check(!(await q.locator("#user-list, #session-list").allTextContents()).join("").includes("@"), "with nothing of the Users page left behind it");
  check(await q.evaluate(() => !document.querySelector("#key-value").value && !document.querySelector("#key-list").textContent), "nor of the keys page: a key just made is gone");
  if (SHOTS) await q.screenshot({ path: `${SHOTS}/users-15-signed-out-idle.png`, fullPage: true });
  await q.fill("#login-form [name=email]", "admin@example.com");
  await q.fill("#login-form [name=password]", PASS);
  await q.click("#login-submit");
  await q.waitForSelector("#view-alarms:not([hidden])", { timeout: T });
  check(await q.isVisible("#tabs"), "signing in again goes back to the page they were on");

  check(errs.length === 0, "no page errors: " + errs.join(" | "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
