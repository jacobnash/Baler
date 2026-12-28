// #472 at phone width (tests/test_single_not_now_472.py): the Findings list at 390 px with the longer "not on now"
// words (each finding's state in its own words). The state cell wraps inside the page: its words are all there,
// nothing is cut off, and the list does not run off the right edge of the screen.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.goto(BASE + "/ui/#findings");
  await p.waitForSelector("#findings-table tbody tr", { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/not-now-phone-findings.png`, fullPage: true });
  const cells = await p.$$eval("#findings-table td.finding-state", (ts) => ts.map((t) => {
    const r = t.getBoundingClientRect();
    return { text: t.innerText, right: r.right, overflow: t.scrollWidth - t.clientWidth };
  }));
  const want = (process.env.WORDS || "").split("|").filter(Boolean);
  check(cells.length >= want.length, `the list shows ${cells.length} findings`);
  for (const w of want) {
    check(cells.some((c) => c.text.replace(/\s+/g, " ").includes(w)), `the list says "${w}"`);
  }
  check(cells.every((c) => c.overflow <= 1), "no state cell is cut off: its words wrap");
  check(cells.every((c) => c.right <= 391), "every state cell ends inside the 390 px screen");
  // the list itself (the tab bar above it scrolls on its own at this width, as before)
  const table = await p.evaluate(() => document.querySelector("#findings-table").getBoundingClientRect().right);
  check(table <= 391, `the list is no wider than the screen (it ends at ${Math.round(table)} px)`);
  check(!errs.length, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
