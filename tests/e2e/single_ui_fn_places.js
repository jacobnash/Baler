// #504: the Console's function reference and its Save as function dialog say where each name works, from the one
// table the runtime is checked against (code_places, served in GET /script/reference; tests/test_single_rule_authoring.py).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.click("a[data-tab=console]");
  await p.waitForSelector("#ref-list details[data-name=held]", { timeout: T, state: "attached" });
  const held = await p.textContent("#ref-list details[data-name=held] .ref-where");
  check(/^Works in: the Console.*a rule on a window.*a rule on the whole period.*a computed point/.test(held),
    `the reference says where held works: "${held}"`);
  await p.click("#fn-save");
  await p.waitForSelector("#ui-dialog[open]", { timeout: T });
  const said = await p.textContent("#ui-dialog");
  check(said.includes("It works in: the Console") && said.includes("a computed point") && said.includes("offline"),
    `the Save as function dialog says where fn works, and where it does not: "${said.slice(0, 300)}"`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/fn-places.png` });
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
