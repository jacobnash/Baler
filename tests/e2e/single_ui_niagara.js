// The Niagara card on the Connectors page (tests/test_single_niagara.py): it suggests oBIX by default,
// nhaystack when a module can be installed and BACnet when the station already serves it, opening that
// route's notes; each route says what it needs on the station and what it gives; MQTT shows the topic
// and payload Baler expects; and the honesty line is there. An operator sees it too.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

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
  await p.click("#tabs a[data-tab=connectors]");
  await p.waitForSelector("#niagara-card:visible", { timeout: T });
  return p;
}
const open = (p) => p.$$eval("#niagara-routes details[open]", (ds) => ds.map((d) => d.dataset.route));

(async () => {
  const b = await chromium.launch();
  const p = await login(b, "admin@example.com");
  const card = () => p.textContent("#niagara-card");
  await p.waitForFunction(() => document.querySelector("#niagara-suggest").textContent.includes("Suggested"), null, { timeout: T });
  check((await p.textContent("#niagara-suggest")).includes("oBIX"), "oBIX is suggested by default");
  check(JSON.stringify(await open(p)) === '["obix"]', "and its notes are open");
  const text = await card();
  for (const want of ["oBIX", "nhaystack", "BACnet", "MQTT", "On the station:", "Gives:", "Not:", "SCRAM-SHA-256",
    "history backfill", "fbf/<site>/<device>/<point>", '"ts"', "/batch", "/tags", "device", "BACnet driver",
    "never against a real station", "niagara-check"]) {
    check(text.includes(want), `the card mentions ${want}`);
  }
  check(text.includes("None of them writes") && text.includes("the lease"), "it says nothing writes to the station but oBIX's watch lease");
  await p.selectOption("#niagara-pick [name=install]", "yes");
  check((await p.textContent("#niagara-suggest")).includes("nhaystack"), "a station that can take a module: nhaystack");
  check(JSON.stringify(await open(p)) === '["nhaystack"]', "nhaystack's notes open");
  await p.selectOption("#niagara-pick [name=install]", "no");
  await p.selectOption("#niagara-pick [name=bacnet]", "yes");
  check((await p.textContent("#niagara-suggest")).includes("BACnet"), "a station already serving BACnet: BACnet through Windrow");
  await p.click("#niagara-routes details[data-route=mqtt] summary");
  check((await open(p)).includes("mqtt") && (await p.isVisible("text=quality")), "MQTT's notes open on a click and show the payload");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/niagara-card.png`, fullPage: true });
  check(p.errs.length === 0, "no page errors: " + p.errs.join("; "));
  const op = await login(b, "operator@example.com");
  check((await op.textContent("#niagara-card")).includes("oBIX"), "an operator sees the card too");
  check(op.errs.length === 0, "no page errors for the operator");
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
