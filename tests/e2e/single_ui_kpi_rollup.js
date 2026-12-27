// #412 (tests/test_single_kpi_rollup_review.py sets up the data): why a KPI's figure is blank or marked is TEXT under
// its row on the Energy page (in print too), the routine roll-up note is one collapsed line with a count, a KPI
// tile says once why a site has none and why a setting can't be used, chart and table tiles don't show a refused
// percentage, and the Calculations form has Bounded and Weight.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "", DASH = process.env.DASH;
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
let page = null;
const ERRS = [];

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  page = p;
  p.on("pageerror", (e) => ERRS.push("pageerror " + e));
  p.on("dialog", (d) => { ERRS.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name, sel) => {
    if (!SHOTS) return;
    if (sel) await (await p.$(sel)).screenshot({ path: `${SHOTS}/${name}.png` }); else await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
  };
  const text = (sel) => p.innerText(sel);
  await p.goto(BASE + "/ui/#points");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });

  // ---------------------------------------------------------------- the Energy page's KPI table
  await p.click("a[data-tab=energy]");
  await p.waitForSelector('#en-kpis tr[data-kpi-why="Zone comfort"]', { timeout: T });
  const why = await text('#en-kpis tr[data-kpi-why="Zone comfort"]');
  check(/S1: no figure\. not trusted: Z1 on \d{4}-\d\d-\d\d is above 100 %/.test(why) && !why.includes("2,095") && await p.isVisible('#en-kpis tr[data-kpi-why="Zone comfort"]'),
    `a blanked figure's reason is text under its row: "${why.slice(0, 120)}"`);
  await p.emulateMedia({ media: "print" });
  check(await p.isVisible('#en-kpis tr[data-kpi-why="Zone comfort"]'), "and it is there in print");
  await p.emulateMedia({ media: "screen" });
  const budget = await text('#en-kpis tr[data-kpi-why="Budget used"]');
  check(budget.includes("S2: no figure.") && budget.includes("is above 100 %") && !budget.includes("140"), `a percentage saved before the bound is bounded too: "${budget.slice(0, 160)}"`);
  check(!(await text('#en-kpis tr[data-kpi="Budget used"]')).includes("140"), "its figure is not shown");
  const routine = await text("#en-kpis details.rollup-routine summary");
  check(/^No roll-up was chosen for 2 of \d+ KPIs$/.test(routine.trim()), `the routine note is one line with a count: "${routine}"`);
  const notes = await p.$$eval("#en-kpis .rollup-note", (l) => l.map((x) => x.textContent));
  check(!notes.some((x) => x.includes("No roll-up was chosen")) && notes.some((x) => x.includes("not added up as the calc says")),
    `only a note where the figure was made differently stays on its KPI: ${JSON.stringify(notes).slice(0, 200)}`);
  check(!(await p.isVisible("#en-kpis details.rollup-routine p")), "and it is collapsed");
  await shot("energy-kpi-table", "#en-kpis");

  // ---------------------------------------------------------------- the dashboard: KPI, chart and table tiles
  await p.goto(BASE + "/ui/#dash/" + DASH);
  await p.waitForSelector(".tile-kpi .kpi-big", { timeout: T });
  await p.waitForSelector(".tile-table table", { timeout: T });
  const tiles = await p.$$eval(".tile", (l) => l.map((t) => ({ kind: t.className, text: t.innerText, big: (t.querySelector(".kpi-big") || {}).innerText || "",
    cells: [...t.querySelectorAll("td")].map((c) => c.innerText.trim()) })));
  const comfort = tiles[0];
  check(comfort.big.replace(/\s+/g, " ").trim() === "80 %", `the KPI tile's total is the KPI's own (S2 alone): "${comfort.big}"`);
  check((comfort.text.match(/not trusted: Z1 on/g) || []).length === 1, `the reason is on the tile once: ${(comfort.text.match(/not trusted: Z1 on/g) || []).length}`);
  check((comfort.text.match(/That setting is not used: /g) || []).length === 1, "a percentage tile set to sum says once that its setting is not used, and why");
  check(tiles[1].text.includes("is above 100 %") && !tiles[1].text.includes("140"), "the older percentage KPI's tile shows no figure over 100, and says why");
  const chart = tiles.find((t) => t.kind.includes("tile-chart")), table = tiles.find((t) => t.kind.includes("tile-table"));
  check((chart.text.match(/not trusted: a figure of Zone comfort is above 100 %/g) || []).length === 1, "the chart tile says once why a figure isn't plotted");
  check(!table.cells.some((c) => /^2,?095/.test(c)) && (table.text.match(/not trusted: a figure of Zone comfort is above 100 %/g) || []).length === 1,
    `the table tile doesn't print the figure, and says why once: ${JSON.stringify(table.cells).slice(0, 200)}`);
  const routineDash = await text("#dash-tiles details.rollup-routine summary");
  check(routineDash.trim().startsWith("No roll-up was chosen for 1 of 3 KPIs"), `the dashboard says the routine note once: "${routineDash}"`);
  await shot("dashboard-kpi-chart-table");
  await p.click("#dash-edit");
  await p.waitForSelector("#dash-form:not([hidden])", { timeout: T });
  await p.selectOption("#dash-form [name=t_type]", "kpi");
  check((await p.inputValue("[name=t_fold]")) === "" && (await p.inputValue("[name=t_rollup]")) === "",
    "a new KPI tile's fold and roll-up start as the KPI's own");

  // ---------------------------------------------------------------- the Calculations form: Bounded and Weight
  await p.goto(BASE + "/ui/#calcs/kpi");
  await p.waitForSelector("#calc-new:not([hidden])", { timeout: T });
  await p.click("#calc-new");
  await p.waitForSelector("#calc-form", { timeout: T });
  check(!(await p.isVisible("#calc-bounded")) && !(await p.isVisible("#calc-weight")), "Bounded and Weight show only where they apply");
  await p.fill("#calc-form [name=name]", "Comfort by hours");
  await p.fill("#calc-form [name=targets]", "zone and equip");
  await p.fill("#calc-form [name=inputs]", "c = comfort and sensor");
  await p.fill("#calc-form [name=expr]", "c");
  await p.selectOption("#calc-form [name=fold]", "mean");
  await p.fill("#calc-form [name=unit]", "%");
  check(await p.isVisible("#calc-bounded") && (await p.inputValue("#calc-form [name=bounded]")) === "true", "a percentage KPI shows Bounded, yes unless someone says no");
  await p.selectOption("#calc-form [name=rollup]", "ratio");
  check(await p.isVisible("#calc-weight") && (await text("#calc-weight-hint")).includes("denominator"), "ratio shows Weight and says what to pick");
  await p.click("#calc-save");
  await p.waitForFunction(() => document.querySelector("#calc-msg").textContent.includes("Ratio needs its denominator"), null, { timeout: T });
  check(true, "saving a ratio with no weight explains what to pick");
  await p.waitForSelector('#calc-form [name=weight] option[value="kpi:Occupied hours"]', { state: "attached", timeout: T });
  await p.selectOption("#calc-form [name=weight]", "kpi:Occupied hours");
  await p.selectOption("#calc-form [name=bounded]", "true");
  await shot("calculations-form");
  // a save opens the saved calc again in a form drawn afresh; a choice made in the old form before that is lost,
  // so wait for the new form itself (the network going quiet is not it: under load there are quiet gaps mid-save)
  const formBefore = await p.evaluateHandle(() => document.querySelector("#calc-form"));
  await p.click("#calc-save");
  await p.waitForFunction((old) => { const f = document.querySelector("#calc-form"); return f && f !== old && document.querySelector("#calc-saved"); },
    formBefore, { timeout: T });
  check((await p.inputValue("#calc-form [name=weight]")) === "kpi:Occupied hours" && (await p.inputValue("#calc-form [name=bounded]")) === "true",
    "the weight and the bound are saved and shown again");
  await p.selectOption("#calc-form [name=rollup]", "mean");
  check(!(await p.isVisible("#calc-weight")), "back to mean, Weight is put away");
  const formThen = await p.evaluateHandle(() => document.querySelector("#calc-form"));
  await p.click("#calc-save");
  await p.waitForFunction((old) => { const m = document.querySelector("#calc-saved"); const f = document.querySelector("#calc-form");
    return m && /version 2/.test(m.textContent) && f && f !== old; }, formThen, { timeout: T });
  check((await p.inputValue("#calc-form [name=rollup]")) === "mean" && !(await p.$("#calc-save-error")), "changing back to mean with a stored weight saves");
  await p.fill("#calc-form [name=unit]", "kWh");
  check(!(await p.isVisible("#calc-bounded")), "a KPI that isn't a percentage isn't asked");
  check(ERRS.length === 0, "no page errors or native dialogs: " + ERRS.join("; "));
  await b.close();
})().catch(async (e) => {
  console.error(e);
  if (page && SHOTS) await page.screenshot({ path: `${SHOTS}/failed.png`, fullPage: true }).catch(() => {});
  console.error("page errors:", ERRS.join("; "));
  process.exit(1);
});
