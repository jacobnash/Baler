// Adding a webhook target while the Alarms tab's own list request is still in flight
// (tests/test_single_ui_browser.py). QA C6 F3: on a loaded server the list asked for on
// entering the tab can be answered after the new target is made and reach the page before
// the POST's reply, so the new row showed while "secret (shown once)" was still empty; an
// older list reply arriving last could also take the new row away again.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const PASS = process.env.PASS;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/");
  await p.waitForSelector("#view-login:not([hidden])");
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])");  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])");

  async function add(name, onGet, onPost) {
    let first = true;
    await p.route("**/notify/targets", async (route) => {
      const m = route.request().method();
      if (m === "GET" && first) { first = false; return onGet(route); }
      if (m === "POST") return onPost(route);
      return route.continue();
    });
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])");
    await p.click("a[data-tab=alarms]");
    await p.waitForSelector("#notify:not([hidden])");
    await p.fill("#notify-form input[name=name]", name);
    await p.fill("#notify-form input[name=target]", "http://127.0.0.1:9/hook");
    await p.click("#notify-form button[type=submit]");
  }

  // 1. the tab's list is answered after the target is made, and reaches the page before the POST's reply
  let posted;
  const postDone = new Promise((r) => (posted = r));
  await add("late reply hook",
    async (route) => { await postDone; await sleep(200); return route.continue(); },
    async (route) => { const resp = await route.fetch(); posted(); await sleep(1500); return route.fulfill({ response: resp }); });
  await p.waitForSelector('#notify-list tr[data-target="late reply hook"]', { timeout: 20000 });
  check(/secret \(shown once\): \S{20,}/.test(await p.textContent("#notify-secret")),
    "the new row is shown only with its secret beside it");
  await p.unroute("**/notify/targets");

  // 2. the tab's list is answered before the target is made, and reaches the page after the new row is drawn
  let drawn;
  const rowDrawn = new Promise((r) => (drawn = r));
  await add("old reply hook",
    async (route) => { const resp = await route.fetch(); await rowDrawn; await sleep(200); return route.fulfill({ response: resp }); },
    (route) => route.continue());
  await p.waitForSelector('#notify-list tr[data-target="old reply hook"]', { timeout: 20000 });
  drawn();
  await sleep(1200);
  check(!!(await p.$('#notify-list tr[data-target="old reply hook"]')), "an older list reply arriving last doesn't take the new row away");
  check(/secret \(shown once\)/.test(await p.textContent("#notify-secret")), "the secret is still shown");
  await p.unroute("**/notify/targets");

  check(errs.length === 0, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
