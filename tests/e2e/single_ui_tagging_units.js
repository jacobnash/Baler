// A unit is never a fix (tagging review, site g): the import report lists units that look wrong as suggestions
// beside "Apply fixes", never in it; "Review…" shows each point's unit now, the unit it would be and the values it
// rests on, and relabels only on a second click, keeping the original as srcUnit. The validator's "% on a
// temperature" row offers "Review unit…", not "Fix". No page errors, no native dialogs.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  p.on("dialog", (d) => { errs.push("native dialog: " + d.message()); d.dismiss(); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=tagging]");
  await p.waitForSelector("#tag-import .unit-suggestions", { timeout: T });
  const imp = await p.textContent("#tag-import");
  check(imp.includes("2 point(s): °C → °F") && imp.includes("1 point(s): % → °F"), "units that look wrong, grouped by the unit sent");
  await p.locator("#tag-import li:has-text('°C → °F') button.review-units").click();
  await p.waitForSelector("#ui-dialog .relabel-review tbody tr", { timeout: T });
  const rows = await p.$$eval("#ui-dialog .relabel-review tbody tr", (trs) => trs.map((t) => [...t.children].map((c) => c.textContent)));
  check(rows.length === 2 && rows.every((r) => r[1] === "°C" && r[2] === "°F" && /^5\d\.\d to 5\d\.\d$/.test(r[3])),
    `each point with its unit now, the new one and its values: ${JSON.stringify(rows)}`);
  check((await p.textContent("#ui-dialog")).includes("stored values stay as they are"), "it says nothing is converted");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-unit-review.png` });
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#tag-import .unit-suggestions li", { timeout: T });
  await p.waitForFunction(() => !document.querySelector("#tag-import").textContent.includes("°C → °F"), null, { timeout: T });
  check(true, "relabelled after the review: the group is gone");
  await p.waitForSelector("#tag-problems button.relabel-one", { timeout: T });
  check(!(await p.$("#tag-problems tr:has-text('DA-T4') button:has-text('Fix')")), "the % on a temperature offers a review, not a fix");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
