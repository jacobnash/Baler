// #579 (tests/test_single_repair_links.py) in a real browser: an admin chooses where repair links open on the Users
// page; the send box says it; from outside the building network the link leads to sign-in and then to its finding.
const { chromium } = require("playwright");
const { BASE, PASS, FID, TOKEN, SHOTS } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
async function signIn(p, who) {
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("#login-form [name=email]", who);
  await p.fill("#login-form [name=password]", PASS);
  await p.click("#login-submit");
}

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/#users");
  await signIn(p, "admin@example.com");
  const note = "#repair-links-note:has-text('https://baler.example.org')";
  await p.waitForSelector(note, { timeout: T });
  check(await p.inputValue("#repair-links [name=reach]") === "network", "links open on the building's network only until an admin says otherwise");
  await p.selectOption("#repair-links [name=reach]", "sign_in");
  await p.click("#repair-links-save");
  await p.waitForSelector("#toast:has-text('Repair links saved')", { timeout: T });
  await p.reload();
  await p.waitForSelector(note, { timeout: T });
  check(await p.inputValue("#repair-links [name=reach]") === "sign_in", "the choice is kept");
  if (SHOTS) await p.locator("#repair-links").screenshot({ path: `${SHOTS}/repair-links-setting.png` });

  await p.goto(BASE + `/ui/#findings/${FID}`);
  await p.click("button[data-act^='Send to']", { timeout: T });
  await p.waitForSelector("#ui-dialog[open]", { timeout: T });
  const said = await p.textContent("#ui-dialog");
  check(said.includes("asks them to sign in to Baler") && said.includes("works for 14 days"), "the send box says where the link opens and how long it works");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/repair-links-send.png` });

  // a phone off the network (the proxy says so)
  const phone = await b.newContext({ viewport: { width: 390, height: 800 }, extraHTTPHeaders: { "X-Forwarded-For": "8.8.8.8" } });
  const m = await phone.newPage();
  m.on("pageerror", (e) => errs.push("pageerror " + e));
  await m.goto(`${BASE}/f/${TOKEN}`);
  await m.waitForSelector("#view-login:not([hidden])", { timeout: T });
  check(!(await m.textContent("body")).includes("AHU-1"), "off the network the link leads to sign-in, showing nothing of the finding");
  await signIn(m, "operator@example.com");
  await m.waitForSelector("#view-findings:not([hidden]) h1:has-text('AHU-1')", { timeout: T });
  check(m.url().endsWith(`/ui/#findings/${FID}`), "and then to that finding");

  // on the network: the page itself, and its button
  const near = await (await b.newContext({ viewport: { width: 390, height: 800 }, extraHTTPHeaders: { "X-Forwarded-For": "10.1.2.3" } })).newPage();
  await near.goto(`${BASE}/f/${TOKEN}`);
  check((await near.textContent("h1")) === "AHU-1", "on the network the page opens without signing in");
  if (SHOTS) await near.screenshot({ path: `${SHOTS}/repair-links-page.png`, fullPage: true });
  await near.click("button:has-text(\"I've seen this\")");
  await near.waitForSelector("text=recorded as seen", { timeout: T });
  check(true, "its button says the finding was seen");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
