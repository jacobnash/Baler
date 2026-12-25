// The tagging workbench on a site whose names it can't read (a French site, a few English codes): the
// Suggestions card says suggestions are off and why, offers no Apply, and asks its questions. No page
// errors, no native dialogs. A screenshot into SHOTS when set.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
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
  await p.waitForSelector("#tag-batches [data-guard=off]", { timeout: T });
  const say = await p.textContent("#tag-batches [data-guard=off]");
  check(say.includes("Suggestions are off for this site"), "the card says suggestions are off");
  check(/only 19% of this site's name words are in the vocabulary \(suggestions need 60%\)/.test(say), "and says why, in numbers");
  check((await p.$$("#tag-batches [data-apply]")).length === 0, "no Apply offered");
  check((await p.$$("#tag-batches .batch.ask")).length > 5, "its questions are still asked");
  check(!(await p.textContent("#tag-batches")).includes("at least 70% sure"), "the usual threshold line isn't shown");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-guard-off.png`, fullPage: true });
  check(errs.length === 0, "no page errors or native dialogs " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
