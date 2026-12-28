// QA B9 in a real browser (tests/test_single_mv_uncertainty.py): the baseline writes out how its ± is worked
// out (the formula, its source, every term, the plain figure beside it) and each candidate's held-out error.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1200 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=energy]");
  await p.waitForFunction(() => /^past 30 days \(/.test(document.querySelector("#en-msg").textContent), null, { timeout: T });
  await p.selectOption("#bl-site", { label: "Riverside Hospital" });
  const [from, to] = process.env.BASELINE.split("..");
  // #497: dates come from pickers, and start as the year before the period
  const start = await p.$$eval("#bl-from, #bl-to", (l) => l.map((x) => [x.type, x.value]));
  check(start.every(([type, v]) => type === "date" && /^\d{4}-\d\d-\d\d$/.test(v)) && start[0][1] < start[1][1],
    `the baseline is two date pickers, filled in (${start.map((x) => x[1]).join(" to ")})`);
  await p.fill("#bl-from", from);
  await p.fill("#bl-to", to);
  await p.click("#bl-run");
  await p.waitForSelector("#bl-uncertainty", { timeout: T });
  await p.click("#bl-uncertainty summary");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/baseline-uncertainty.png`, fullPage: true });
  const result = await p.textContent("#bl-out");
  const total = (result.match(/uncertainty ±([\d,.]+) kWh/) || [])[1];
  const text = await p.textContent("#bl-uncertainty");
  check(total && text.startsWith(`How ±${total} kWh is worked out`), `the ± (${total}) is the one worked out`);
  check(text.includes("ASHRAE Guideline 14-2014, Annex B") && text.includes("× 1.26 × CV") && /ρ [\d.-]+/.test(text)
    && /t × RMSE × √m gives ±[\d,]+ kWh/.test(text), "the formula, its source, its terms and the plain figure beside it");
  await p.click("#bl-out details:not(#bl-uncertainty) summary");
  const head = await p.$$eval("#bl-candidates th", (l) => l.map((x) => x.textContent));
  check(head.includes("Held out"), "each candidate's held-out error is shown");
  // #548: the limits say which documents and editions; an admin sets the site's own, with source and reason
  const says = await p.textContent("#bl-limits"), plain = await p.textContent("#bl-plain");
  check(/Guideline 14 as LBNL/.test(says) && /edition of either document .* is not confirmed/.test(says) && /14-2014, Annex B/.test(says)
    && /^In plain words: (The building used|This comparison can't tell)/.test(plain), `where the limits are from, and "${plain}"`);
  await p.fill("#lim-form [name=cv]", "0.5");
  await p.fill("#lim-form [name=source]", "Example programme guide, 3rd edition, 4.2");
  await p.fill("#lim-form [name=reason]", "our programme requires it");
  await p.click("#lim-form button[type=submit]");
  await p.waitForFunction(() => /^Saved/.test(document.querySelector("#lim-msg").textContent), null, { timeout: T });
  await p.click("#bl-run");
  await p.waitForFunction(() => /This site's own limits/.test((document.querySelector("#bl-limits") || {}).textContent), null, { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/baseline-own-limits.png`, fullPage: true });
  check(/Example programme guide, 3rd edition, 4\.2/.test(await p.textContent("#bl-limits"))
    && (await p.$$eval("#bl-checks tr.fails", (l) => l.map((x) => x.textContent))).some((x) => /^CV\(RMSE\).*< 0\.5fails$/.test(x)),
    "the site's own limits judge its baseline, with their source beside them");
  // #468: a site at weekend level up to today, nothing in its calendar: asked about, not called a saving
  await p.selectOption("#bl-site", { label: process.env.CLOSED_SITE });
  await p.click("#bl-run");
  await p.waitForFunction(() => /was this building closed/.test((document.querySelector("#bl-result") || {}).textContent), null, { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/baseline-closure.png`, fullPage: true });
  const asked = await p.textContent("#bl-result");
  check(!/Saved/.test(asked) && /kWh less than the baseline expects/.test(asked) && /isn't in the site calendar/.test(asked),
    "a closure the calendar doesn't record is asked about, not called a saving");
  const row = await p.$eval("#bl-checks tr.fails", (tr) => tr.textContent);
  check(row.startsWith("no sign of an unrecorded closure") && row.endsWith("fails"), "the checks table shows the closure check failing");
  check((await p.textContent("#bl-calendar")).startsWith("Site calendar not used"), "the result says no calendar was used");
  check(/kWh, [\d.]+ %, less than expected; uncertainty/.test(await p.textContent("#bl-out")) && !(await p.$("#bl-overlap")),
    "the difference is said in words: less than expected; periods apart say nothing of an overlap");
  // #497: a baseline of the low days, inside the period: more use in words, never a minus, and the overlap said
  await p.fill("#bl-from", process.env.LOW_FROM);
  await p.fill("#bl-to", process.env.LOW_TO);
  await p.click("#bl-run");
  await p.waitForSelector("#bl-overlap", { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/baseline-more-and-overlap.png`, fullPage: true });
  const more = await p.textContent("#bl-out");
  check(/expected \([\d,.]+ kWh, [\d.]+ %, more than expected/.test(more) && !/-\d[\d,.]* (kWh|%)/.test(more.split("Model:")[0]),
    "more use is said as more, with no minus");
  check(/^The baseline and this period share \d+ days \(/.test(await p.textContent("#bl-overlap")), "overlapping periods are flagged");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
