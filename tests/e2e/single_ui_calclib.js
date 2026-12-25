// The Calculations area's Library (tests/test_single_calclib.py sets up a week of the demo hospital): an admin opens
// the Library, sees how many equips each starter calc fits and what one that fits nothing needs, adds one, and it
// opens in the editor and computes; a viewer sees the Library but has no Add, and the API refuses one.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
let page = null;
const ERRS = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  page = p;
  p.on("pageerror", (e) => ERRS.push("pageerror " + e));
  p.on("dialog", (d) => { ERRS.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }); };
  const text = (sel) => p.textContent(sel);
  async function login(who) {
    if (await p.isVisible("#logout")) {  // sign-out finishes (it clears the address's #) before #points is typed
      await p.click("#logout");
      await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    }
    await p.goto(BASE + "/ui/#points");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", who);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });  // #points in the address wins over Today
  }
  async function library() {
    await p.click("a[data-tab=calcs]");
    await p.click("a[data-cview=library]");
    await p.waitForSelector('#calc-library tr[data-key="vav_airflow_pct"]', { timeout: T });
  }
  const row = (key) => `#calc-library tr[data-key="${key}"]`;

  // ---------------------------------------------------------------- admin
  await login("admin@example.com");
  await library();
  check((await text(`${row("vav_airflow_pct")} .lib-fits`)).includes("fits 20 equips here"), "the Library says a calc fits the 20 VAVs here");
  const tons = await text(`${row("chw_tons")} .lib-fits`);
  check(tons.includes("fits no equips here; needs chilled water flow sensor") && await p.isDisabled(`${row("chw_tons")} .lib-add`),
    `one that fits nothing says what it needs and can't be added: "${tons}"`);
  await shot("calclib-library");

  await p.click(`${row("fan_run_hours")} .lib-add`);
  await p.waitForSelector("#calc-editor:not([hidden]) #calc-versions-table", { timeout: T });
  check((await text("#calc-editor-title")).startsWith("AHU fan run hours a day (calc "), `added, the new calc opens: "${await text("#calc-editor-title")}"`);
  await p.waitForSelector(`${row("fan_run_hours")} .lib-installed`, { timeout: T });
  check(!(await p.$(`${row("fan_run_hours")} .lib-add`)) && await p.isVisible(`${row("fan_run_hours")} .lib-open`),
    "the Library row says it is added and offers Open instead of Add");
  await shot("calclib-added");

  // it backfills on the next pass, as any new calc
  await p.click("a[data-cview=series]");
  let st = "";
  for (let i = 0; i < 40 && st !== "ok"; i++) {
    await sleep(1000);
    await p.click("#calc-refresh");
    await p.waitForSelector('#calc-list tr[data-name="AHU fan run hours a day"]', { timeout: T });
    st = await text('#calc-list tr[data-name="AHU fan run hours a day"] .calc-state');
  }
  check(st === "ok", `it computes on the engine's next pass: state ${st}`);

  // ---------------------------------------------------------------- viewer
  await login("viewer@example.com");
  await library();
  check((await p.$$("#calc-library .lib-add")).length === 0 && await p.isVisible(`${row("fan_run_hours")} .lib-open`),
    "a viewer sees the Library and what is added, with no Add");
  const refused = await p.evaluate(async () => {
    try { await window.BalerUI.api("POST", "/calcs/library/vav_airflow_pct", {}); return "added"; } catch (e) { return e.message; }
  });
  check(refused.includes("admins only"), `the API refuses a viewer's add: "${refused}"`);
  await shot("calclib-viewer");
  check(ERRS.length === 0, "no page errors or native dialogs: " + ERRS.join("; "));
  await b.close();
})().catch(async (e) => {
  console.error(e);
  if (page && SHOTS) await page.screenshot({ path: `${SHOTS}/calclib-failed.png`, fullPage: true }).catch(() => {});
  console.error("page errors:", ERRS.join("; "));
  process.exit(1);
});
