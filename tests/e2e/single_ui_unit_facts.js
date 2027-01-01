// tests/test_single_unit_facts.py in a real browser (#532): the finding says its unit's location, make, model and
// serial number are not recorded; an editor fills them in the unit's record editor; the finding then shows them.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, FID = process.env.FID;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });

  await p.goto(`${BASE}/ui/#findings/${FID}`);
  await p.waitForSelector("#finding-unit-facts", { timeout: T });
  check((await p.textContent("#finding-unit-facts")).startsWith("Location, make, model and serial number: not recorded"),
    "a unit with none recorded says so on its finding");

  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.locator("#tree .node", { hasText: "Alpha Campus" }).first().click();
  await p.locator("#tree .node", { has: p.locator(".nm", { hasText: /^AHU-1$/ }) }).first().click();
  await p.click("#rec-edit");
  await p.waitForSelector("[data-fact=manufacturer]", { timeout: T });
  const labels = await p.$$eval(".unit-facts label", (ls) => ls.map((l) => l.firstChild.textContent.trim()));
  check(JSON.stringify(labels) === JSON.stringify(["Location", "Make", "Model", "Serial number"]), `the unit's fields: ${labels}`);
  await p.fill("[data-fact=location]", "Roof, north end");
  await p.fill("[data-fact=manufacturer]", "Trane");
  await p.fill("[data-fact=serialNumber]", "K12345");
  await p.click("#rec-save");
  await p.waitForFunction(() => /saved/.test(document.querySelector("#rec-panel").textContent), null, { timeout: T });

  await p.goto(`${BASE}/ui/#findings/${FID}`);
  await p.waitForFunction(() => (document.querySelector("#finding-unit-facts") || {}).textContent?.includes("Trane"), null, { timeout: T });
  const said = await p.textContent("#finding-unit-facts");
  check(said === "Location: Roof, north end · Make: Trane · Model: not recorded · Serial number: K12345", `the finding shows them: ${said}`);
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.log("not ok", String(e.message || e).split("\n")[0]); process.exit(1); });
