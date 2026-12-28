// The Energy page's savings parts in a real browser, run by tests/test_single_savings.py: a baseline's money and report
// (#547), every site ranked with a budget (#549), the shutdown check (#561), a building recorded as open (#608) and what
// isn't measured (#521). Fails (exit 1) on any missed step, page error or request to another origin.
const { chromium } = require("playwright");
const fs = require("fs");
const BASE = process.env.BASE, SHOTS = process.env.SHOTS || "", T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: 1280, height: 900 }, acceptDownloads: true });
  const p = await ctx.newPage();
  const errs = [], external = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
  p.on("request", (r) => { if (!r.url().startsWith(BASE) && !r.url().startsWith("blob:")) external.push(r.url()); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: SHOTS + name + ".png", fullPage: true }); };
  const text = (sel) => p.textContent(sel);
  const says = (sel, re) => p.waitForFunction(([s, r]) => { const e = document.querySelector(s); return e && new RegExp(r).test(e.textContent); }, [sel, re.source], { timeout: T });
  const period = async (a, z) => {
    await p.selectOption("#en-range", "dates");
    await p.fill('#ui-dialog [data-field="a"]', a); await p.fill('#ui-dialog [data-field="b"]', z);
    await p.click("#ui-dialog-ok");
    await p.waitForFunction((v) => document.querySelector("#en-range").value === v, `${a}..${z}`, { timeout: T });
  };
  try {
    await p.goto(BASE + "/");
    await p.waitForFunction(() => document.querySelector("#login-title").textContent.includes("Log in"));
    await p.fill("#login-form [name=email]", "admin@example.com");
    await p.fill("#login-form [name=password]", process.env.PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    await p.click("a[data-tab=energy]");
    await p.waitForSelector("#en-files:not([hidden])", { timeout: T });
    await period("2026-03-30", "2026-04-12");
    await p.click("#en-show");
    await says("#en-msg", /2026-03-30 to 2026-04-12/);
    check(/electricity only.*No meter in Baler for: gas, steam/.test(await text("#en-not-measured")), "what the figures leave out");
    await p.fill("#bl-from", "2026-01-05"); await p.fill("#bl-to", "2026-03-08");

    // one site: the saving with its money, and the report
    await p.selectOption("#bl-site", { label: "Riverside Hospital" });
    await p.click("#bl-run");
    await p.waitForSelector("#bl-money", { timeout: T });
    check(/Worth [\d.,]+ USD ±.*Demand and fixed charges are not in this figure/.test(await text("#bl-money")), "the saving in money: " + await text("#bl-money"));
    const [page] = await Promise.all([ctx.waitForEvent("page"), p.click("#bl-print")]);
    await page.waitForFunction(() => /Each day of the baseline/.test(document.body.textContent), null, { timeout: T });
    check(/Savings report: Riverside Hospital/.test(await page.textContent("h1")), "the report to print");
    if (SHOTS) await page.screenshot({ path: SHOTS + "report.png", fullPage: true });
    await page.close();
    const [d] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click("#bl-report-csv")]);
    check(/^savings-report-.*\.csv$/.test(d.suggestedFilename()) && /How the figure is worked out/.test(fs.readFileSync(await d.path(), "utf8")), "the report as a file");

    // every site, with a budget
    await p.selectOption("#bu-site", { label: "Riverside Hospital" });
    await p.fill("#bu-form [name=year]", "2026"); await p.fill("#bu-form [name=kwh]", "365000");
    await p.click("#bu-form button[type=submit]");
    await says("#bu-msg", /Saved/);
    await p.click("#ba-run");
    await says("#ba-msg", /2 ranked, 0 not ranked/);
    const rows = await p.locator("#ba-table tbody tr").allTextContents();
    check(/^1Northgate Clinic\+(19|20)/.test(rows[0]) && /no budget set/.test(rows[0]) && /^2Riverside Hospital-/.test(rows[1]) && /% used of 365,000 kWh/.test(rows[1]), "ranked, with the budget: " + rows.join(" | "));

    // a closure, and whether each building shut down
    await p.selectOption("#cal-site", { label: "Riverside Hospital" });
    await p.fill("#cal-form [name=from]", "2026-02-02"); await p.fill("#cal-form [name=to]", "2026-02-06"); await p.fill("#cal-form [name=label]", "Winter break");
    await p.click("#cal-form button[type=submit]");
    await says("#sd-pick", /Winter break/);
    await p.click("#sd-run");
    await says("#sd-msg", /1 did not, 1 no calendar/);
    check(/Riverside Hospitaldid notabout 7,\d\d\d/.test(await text("#sd-table tbody tr")), "it did not shut down, with the extra energy: " + await text("#sd-table tbody tr"));

    // days the building was open
    await p.fill("#open-form [name=from]", "2026-03-16"); await p.fill("#open-form [name=to]", "2026-03-20"); await p.fill("#open-form [name=note]", "open, new setback");
    await p.click("#open-form button[type=submit]");
    await says("#open-list", /open, new setback.*by admin@example\.com/);
    await period("2026-03-16", "2026-03-22");
    await p.click("#bl-run");
    await says("#bl-open", /confirmed open and occupied by admin@example\.com/);
    check(/^Saved /.test(await text("#bl-result")), "with the record, the normal result: " + await text("#bl-result"));
    await shot("energy");

    // the site's page
    await p.click("a[data-tab=points]");
    await p.click('#tree .node:has-text("Riverside Hospital")');
    await p.waitForSelector("#site-gaps", { timeout: T });
    check(/no building type/.test(await text("#site-gaps")) && /electricity only/.test(await text("#site-gaps")), "the site's page says what isn't measured");
    await shot("site");
    check(!errs.length, "no page errors: " + errs.join("; "));
    check(!external.length, "no request left the server: " + external.join());
    console.log("ok all steps");
  } catch (e) {
    console.error(e, errs.join("\n"));
    await shot("failed");
    process.exitCode = 1;
  } finally { await b.close(); }
})();
