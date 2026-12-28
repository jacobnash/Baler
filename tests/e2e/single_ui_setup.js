// Setting a building up from files and another server (tests/test_single_history_load.py): a Haystack source is added,
// tested and removed on the Jobs page; a file of history is previewed and loaded, and its point says where it came from.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS, T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 }, deviceScaleFactor: 1 }), errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  const shot = async (sel, name) => { if (SHOTS) await p.locator(sel).screenshot({ path: `${SHOTS}/setup-${name}.png` }); };
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.goto(BASE + "/ui/#jobs");
  await p.waitForSelector("#source-form [name=url]", { timeout: T });
  for (const [k, v] of Object.entries({ name: "old", url: BASE + "/api", username: "viewer@example.com", password: PASS, since: "2025-01-01" })) await p.fill(`#source-form [name=${k}]`, v);
  await p.click("#source-test");
  await p.waitForFunction(() => /^OK: signed in.*4 points/.test(document.querySelector("#source-msg").textContent), null, { timeout: T });
  await p.uncheck("#source-form [name=enabled]");
  await shot("#sources-card", "source");
  await p.click("#source-form [type=submit]");
  await p.waitForSelector('#source-list tr[data-source="old"]', { timeout: T });
  await p.click('#source-list tr[data-source="old"] .delete');
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => /No sources yet/.test(document.querySelector("#source-list").textContent), null, { timeout: T });
  check(true, "a source is tested, saved and deleted on the page");

  await p.setInputFiles("#history-load-form [name=file]", { name: "trends-2025.csv", mimeType: "text/csv",
    buffer: Buffer.from("ts,Supply Temp,Other\n2025-07-01T10:00:00,55,1\n2025-07-01T10:15:00,56,1\n2025-07-01T10:30:00,57,1\n") });
  await p.waitForFunction(() => document.querySelectorAll("#history-load-form [name=site] option").length === 3, null, { timeout: T });
  await p.selectOption("#history-load-form [name=site]", { label: "HQ" });
  await p.click("#history-load-form [type=submit]");
  await p.waitForSelector("#history-load-go", { timeout: T });
  const said = await p.textContent("#history-load-out");
  check(/AHU-1 Supply Temp/.test(said) && /America\/New_York/.test(said) && /taken as °F/.test(said) && /Other: no point has this name/.test(said), `the preview says what matched, the zone and the unit [${said.slice(0, 200)}]`);
  await shot("#history-load-card", "history-preview");
  await p.click("#history-load-go");
  await p.waitForSelector("#history-loads .loads", { timeout: T });
  check(/Loaded 3 readings/.test(await p.textContent("#history-load-out")) && /trends-2025\.csv/.test(await p.textContent("#history-loads")), "it is loaded, and listed with its file");
  await p.click("#tabs a[data-tab=points]");
  await p.fill("#search", 'dis=="Supply Temp" and siteRef->dis=="HQ"');
  await p.press("#search", "Enter");
  await p.locator("#tree .node", { has: p.locator(".nm", { hasText: /^Supply Temp/ }) }).first().click({ timeout: T });
  await p.waitForSelector("#point-calc .from-file", { timeout: T });
  check(/trends-2025\.csv, 3 readings/.test(await p.textContent("#point-calc .from-file")), "the point says which file its history came from");
  await shot("#view-points", "point-from-file");
  check(!errs.length, "no page errors: " + errs.join("; "));
  console.log("ok all");
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
