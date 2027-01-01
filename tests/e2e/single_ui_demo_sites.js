// QA B11 in a real browser (tests/test_single_demo_sites.py): the hospital, the office and the school over the
// past week. Their costs are in USD and CAD: the total lists each and says they aren't added; ft² and m² too.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1500, height: 1000 }, deviceScaleFactor: 1 });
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
  await p.selectOption("#en-range", "pastWeek");
  await Promise.all([p.waitForResponse((r) => r.url().includes("/energy?range=pastWeek"), { timeout: T }), p.click("#en-show")]);
  await p.waitForFunction(() => document.querySelector("#en-msg").textContent !== "loading…", null, { timeout: T });
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-three-sites.png`, fullPage: true });
  const total = await p.$$eval("#en-table tr.total td", (l) => l.map((x) => x.textContent));
  check(/ USD; [\d,.]+ CAD$|^[\d,.]+ CAD; [\d,.]+ USD$/.test(total[4]) || (/USD/.test(total[4]) && /CAD/.test(total[4]) && total[4].includes("; ")),
    `the total cost lists each currency, not one sum: "${total[4]}"`);
  const note = await p.textContent("#en-table p.currency-note");
  check(note.includes("CAD and USD") && note.includes("not added together"), `and says so: "${note}"`);
  const school = await p.$$eval('#en-table tr[data-site="Demo School"] td', (l) => l.map((x) => x.textContent));
  check(school[4].endsWith(" CAD") && school[8].endsWith("kWh/m²"), `the school's cost in CAD and its kWh per m²: ${school[4]}, ${school[8]}`);
  // round-3 review: each degree-day figure carries its unit (°F·day, °C·day); an unknown base says not judged
  const dd = await p.$$eval("#en-table tbody tr[data-site]", (l) => l.map((tr) => [tr.dataset.site, tr.cells[9].textContent, tr.cells[10].textContent]));
  check(dd.length >= 2 && dd.every(([, h, c]) => [h, c].every((x) => /·day( \((simulated|estimated)\))?$/.test(x) || /^not judged/.test(x) || x === "–"))
    && dd.some(([, h]) => /°F·day \(simulated\)$/.test(h)) && dd.find(([s]) => s === "Demo School")[1].startsWith("not judged"),
    `each HDD and CDD with its unit, or not judged: ${JSON.stringify(dd)}`);
  // #558: any column ranks the sites, in one unit of area; costs in two currencies each within its own
  const order = () => p.$$eval("#en-table tbody tr[data-site]", (l) => l.map((tr) => tr.dataset.site));
  const head = (t) => p.click(`#en-table th button.sort:text-is("${t}")`);
  await head("Site");
  const names = await order();
  check(names.length === 3 && names.join() === [...names].sort((a, b) => a.localeCompare(b)).join()
    && await p.getAttribute("#en-table th:first-child", "aria-sort") === "ascending", `by name: ${names.join(", ")}`);
  await Promise.all([p.waitForResponse((r) => r.url().includes("/energy?"), { timeout: T }), p.selectOption("#en-area", "m2")]);
  await p.waitForSelector('#en-table th button.sort:text-is("kWh/m²")', { timeout: T });
  await head("kWh/m²");
  const per = await p.$$eval("#en-table tbody tr[data-site]", (l) => l.map((tr) => tr.cells[8].textContent));
  check(per.every((x) => /^[\d.]+$/.test(x)) && per.map(Number).every((x, i, a) => !i || a[i - 1] >= x), `one unit, the most first: ${per.join(", ")}`);
  await p.waitForFunction(() => [...document.querySelectorAll("#en-table tbody tr[data-site]")].every((tr) => /^\d/.test(tr.cells[12].textContent)), null, { timeout: T });
  check((await p.textContent("#en-table tbody tr:last-child")).startsWith("All sites"), "each site's units in fault, and the total stays last");
  // #499: every line is named on the chart, and no two share both colour and dash
  const lines = await p.$$eval("#en-chart .legend span", (l) => l.map((x) => [x.textContent, x.querySelector("line, circle, rect").outerHTML]));
  check(lines.length >= 3 && names.every((n) => lines.some(([t]) => t.startsWith(n))) && new Set(lines.map((x) => x[1])).size === lines.length,
    `the lines are named and drawn apart: ${lines.map((x) => x[0]).join(", ")}`);
  // #560: a closed day added here is shaded on the chart, and said beside the lines' names
  const day = (await p.textContent("#en-msg")).match(/\d{4}-\d\d-\d\d/)[0];
  await p.selectOption("#cal-site", { label: "Demo Office" });
  await p.fill("#cal-form [name=from]", day);
  await p.fill("#cal-form [name=label]", "Snow day");
  await p.click("#cal-form button[type=submit]");
  await p.waitForSelector('#cal-table tr[data-cal="Snow day"]', { timeout: T });
  await p.click("#en-show");
  await p.waitForFunction(() => /shaded: closed days.*Snow day/.test(document.querySelector("#en-chart .legend").textContent), null, { timeout: T });
  const shaded = await p.textContent("#en-chart .legend span:last-child");
  check(shaded.includes(`Demo Office ${day} (Snow day)`), `the closed day is shaded: "${shaded}"`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/energy-sorted.png`, fullPage: true });
  await p.reload();
  await p.waitForSelector("#en-area", { state: "attached", timeout: T });
  check(await p.$eval("#en-area", (s) => s.value) === "m2", "the unit of area chosen is kept after a reload (#628)");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
