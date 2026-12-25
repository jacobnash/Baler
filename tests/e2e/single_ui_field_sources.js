// Field connections in the Jobs page's sources panel (baler.single.fieldconn). For each kind whose test
// server the Python side started (SQL_URL, OPCUA_URL, SNMP_ADDR, OBIX_URL): an admin fills the form for
// that kind, tests the connection, saves it, polls it, and sees its row healthy with the rows read. An
// operator sees the rows and Poll now, but no form, Edit or Delete; a viewer sees no panel.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const KINDS = [];
if (process.env.SQL_URL) KINDS.push({ kind: "sql", name: "meters", fields: { url: process.env.SQL_URL, table: "readings",
  id_column: "meter", ts_column: "ts", value_column: "kwh", unit_column: "unit" } });
if (process.env.OPCUA_URL) KINDS.push({ kind: "opcua", name: "plant-opc", fields: { url: process.env.OPCUA_URL,
  items: process.env.OPCUA_ITEMS } });
if (process.env.SNMP_ADDR) KINDS.push({ kind: "snmp", name: "ups", fields: { host: process.env.SNMP_ADDR,
  port: process.env.SNMP_PORT, items: process.env.SNMP_ITEMS }, secrets: { community: process.env.SNMP_COMMUNITY } });
if (process.env.OBIX_URL) KINDS.push({ kind: "obix", name: "jace", fields: { url: process.env.OBIX_URL,
  items: process.env.OBIX_ITEMS, username: "reader" }, secrets: { password: process.env.OBIX_PASSWORD } });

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
  await p.click("a[data-tab=jobs]");
  await p.waitForSelector("#view-jobs:not([hidden])", { timeout: T });
  return p;
}
(async () => {
  const b = await chromium.launch();
  const p = await login(b, "admin@example.com");
  await p.waitForSelector("#field-source-list p, #field-source-list table", { timeout: T });
  check((await p.textContent("#field-source-list")).includes("No field connections yet"), "an empty panel says so");
  for (const k of KINDS) {
    await p.selectOption("#field-source-form [name=kind]", k.kind);
    await p.waitForSelector(`#field-source-form [name="f-${Object.keys(k.fields)[0]}"]`, { timeout: T });
    if (k.kind === "sql") check((await p.textContent("#field-source-form")).includes("read-only transaction is a second line"),
      "the SQL form says the PostgreSQL account must itself be read-only");
    await p.fill("#field-source-form [name=name]", k.name);
    await p.fill("#field-source-form [name=schedule]", "every 1h");
    for (const [n, v] of Object.entries({ ...k.fields, ...(k.secrets || {}) })) await p.fill(`#field-source-form [name="f-${n}"]`, v);
    await p.click("#field-source-test");
    await p.waitForFunction(() => /^(OK|.*Error|.*error)/.test(document.querySelector("#field-source-msg").textContent), null, { timeout: T });
    const said = await p.textContent("#field-source-msg");
    check(said.startsWith("OK:"), `${k.kind}: Test connection answers: "${said}"`);
    await p.click("#field-source-form button[type=submit]");
    const row = `#field-source-rows tr[data-conn="${k.name}"]`;
    await p.waitForSelector(row, { timeout: T });
    check((await p.textContent(`${row} .health`)).trim() === "not run yet", `${k.kind}: the new row is listed, not run yet`);
    await p.click(`${row} button.poll`);
    await p.waitForFunction((sel) => { const td = document.querySelector(sel + " .health"); return td && td.textContent.trim() === "ok"; }, row, { timeout: T });
    const text = await p.textContent(row);
    check(/\(\d+ rows/.test(text) && !/\(0 rows/.test(text), `${k.kind}: polled, healthy, rows read: "${text.replace(/\s+/g, " ")}"`);
    console.log("ok " + k.kind);
  }
  // editing keeps the secrets out of the page
  if (KINDS.some((k) => k.secrets)) {
    const k = KINDS.find((x) => x.secrets);
    await p.click(`#field-source-rows tr[data-conn="${k.name}"] button.edit`);
    const name = Object.keys(k.secrets)[0];
    await p.waitForSelector(`#field-source-form [name="f-${name}"]`, { timeout: T });
    check(await p.$eval(`#field-source-form [name="f-${name}"]`, (e) => e.value === "" && e.placeholder === "(kept)"),
      "editing shows a secret as kept, never its value");
  }
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/field-sources.png`, fullPage: true });
  const o = await login(b, "operator@example.com");
  await o.waitForSelector("#field-source-rows", { timeout: T });
  check(await o.isVisible("#field-sources-card") && !(await o.isVisible("#field-source-form")), "an operator sees the panel but no form");
  check(!(await o.$("#field-source-rows button.edit")) && !(await o.$("#field-source-rows button.delete")), "and no Edit or Delete");
  check(!!(await o.$("#field-source-rows button.poll")), "but can poll now");
  const v = await login(b, "viewer@example.com");
  await v.waitForTimeout(500);
  check(!(await v.isVisible("#field-sources-card")), "a viewer has no panel");
  check(p.errs.length === 0 && o.errs.length === 0 && v.errs.length === 0, "no page errors or native dialogs: " + [...p.errs, ...o.errs, ...v.errs].join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
