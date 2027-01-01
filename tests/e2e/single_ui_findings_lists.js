// The Findings list in a real browser (tests/test_single_findings_lists.py): #557 happening now, cost and sorting;
// #405 one site.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000, W = 15000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const failed = [];
async function part(name, fn) {
  try { await fn(); } catch (e) { failed.push(name); console.log("not ok", name, "-", String(e.message || e).split("\n")[0]); }
}
async function signIn(b, email) {
  const c = await b.newContext({ viewport: { width: 1366, height: 900 } });
  const p = await c.newPage();
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/#findings");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", email);
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#findings-now", { timeout: T });
  return p;
}
const errs = [];
const rows = (p) => p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => ({
  ref: r.cells[0].textContent, title: r.cells[1].querySelector("a").textContent, cost: r.querySelector(".finding-cost").textContent })));
const reload = async (p) => { await p.reload(); await p.waitForSelector("#findings-now", { timeout: T }); };

(async () => {
  const b = await chromium.launch();
  const p = await signIn(b, "operator@example.com");
  // what the server says of each: the page's figures are these, never worked out again
  const api = await p.evaluate(async () => (await (await fetch("/findings?state=open", { headers: { Authorization: `Bearer ${localStorage.getItem("baler.token")}` } })).json()));

  await part("an operator's list opens on what is happening now", async () => {
    check(await p.isChecked("#findings-now"), "Happening now is ticked for an operator");
    const got = await rows(p);
    check(got.length === 2 && got.every((r) => api.find((f) => f.title === r.title).occurring), `only what is on now: ${JSON.stringify(got)}`);
    const label = await p.textContent("label:has(#findings-now)");
    check(label.includes("(2 not on now left out)"), `and says what it leaves out: "${label}"`);
    const snoozed = await p.textContent("label:has(#findings-hide-snoozed)");
    check(snoozed.includes("Hide snoozed (0)"), `the snoozed count is of what Happening now shows (#635): "${snoozed}"`);
    // of the Open view only: All (and Closed) are never cut by it, and the box is not offered there
    await p.selectOption("#findings-state", "all");
    await p.waitForFunction(() => !document.querySelector("#findings-now") && document.querySelectorAll("#findings-table tbody tr").length === 4, null, { timeout: W });
    check(true, "All is not cut by Happening now, and offers no box");
    await p.selectOption("#findings-state", "open");
    await p.waitForSelector("#findings-now", { timeout: W });
    check(await p.isChecked("#findings-now") && (await rows(p)).length === 2, "back on Open, the choice is as it was");
  });
  await part("the cost column", async () => {
    await p.uncheck("#findings-now");
    await p.waitForFunction(() => document.querySelectorAll("#findings-table tbody tr").length === 4, null, { timeout: W });
    check((await p.textContent("label:has(#findings-hide-snoozed)")).includes("Hide snoozed (1)"), "and of every finding with the box unticked");
    const got = await rows(p);
    const head = await p.$$eval("#findings-table thead th", (ts) => ts.map((t) => t.textContent.trim()));
    check(head[head.length - 1] === "Cost" && head.length === 8, `a Cost heading: ${head.join(", ")}`);
    // an open fault's cost grows while the test runs: the figure the server gave, to within a few cents
    const same = (cell, f) => (f.cost.costed ? Math.abs(parseFloat(cell) - f.cost.cost) < 0.1 && cell.endsWith(f.cost.currency || "") : cell === "not costed");
    check(got.every((r) => same(r.cost, api.find((f) => f.title === r.title))), `each the finding's own figure: ${JSON.stringify(got.map((r) => r.cost))}`);
    check(got.filter((r) => r.cost === "not costed").length === 1, "the one raised by hand is not costed");
  });
  await part("a cost counted under another fault", async () => {
    // the record of one finding as findings.costs gives a fault whose energy is all counted under another's
    await p.route(/\/findings\?state=/, async (r) => {
      const res = await r.fetch(), j = await res.json();
      j[0].cost = { ...j[0].cost, costed: true, cost: 0, counted_elsewhere: true, shared_with: ["AHU not using free cooling"], shared_hours: 3 };
      await r.fulfill({ response: res, json: j });
    });
    await reload(p);
    const cells = (await rows(p)).map((r) => r.cost);
    check(cells.includes("counted under AHU not using free cooling") && !cells.includes("0.00"), `said in words, never 0.00: ${cells}`);
    await p.unroute(/\/findings\?state=/);
  });
  await part("the choice is kept", async () => {
    await reload(p);
    check(!(await p.isChecked("#findings-now")) && (await rows(p)).length === 4, "unticked after a reload");
  });
  await part("every heading sorts", async () => {
    const n = await p.$$eval("#findings-table thead th button.sort", (bs) => bs.length);
    check(n === 8, `a sort button on each of the 8 headings (${n})`);
    await p.click("#findings-table th[data-sort=Cost] button");
    await p.waitForSelector("#findings-table th[data-sort=Cost][aria-sort=ascending]", { timeout: W });
    const order = (cs) => cs.map((c) => (c === "not costed" ? "x" : String(Math.round(parseFloat(c))))).join(",");
    const up = (await rows(p)).map((r) => r.cost);
    check(order(up) === "2,4,10,x", `cost, lowest first, not costed last: ${up}`);
    await p.click("#findings-table th[data-sort=Cost] button");
    await p.waitForSelector("#findings-table th[data-sort=Cost][aria-sort=descending]", { timeout: W });
    const down = (await rows(p)).map((r) => r.cost);
    check(order(down) === "10,4,2,x", `highest first, not costed still last: ${down}`);
    await reload(p);
    check(await p.$("#findings-table th[data-sort=Cost][aria-sort=descending]") && order((await rows(p)).map((r) => r.cost)) === order(down), "the sort is kept after a reload");
    await p.click("#findings-table th[data-sort=When] button");
    await p.waitForSelector("#findings-table th[data-sort=When][aria-sort=ascending]", { timeout: W });
    const when = (await rows(p)).map((r) => api.find((f) => f.title === r.title).start);
    check(when.every((x, i) => !i || when[i - 1] <= x), `When sorts by when each began: ${when}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/findings-sorted.png`, fullPage: true });
  });
  // #405: one site's findings, kept; the export is of that site
  await part("one site", async () => {
    const opts = await p.$$eval("#findings-site option", (os) => os.map((o) => o.textContent));
    check(JSON.stringify(opts) === JSON.stringify(["Every site", "Alpha Campus", "Zulu Campus"]), `a choice of site: ${opts}`);
    await p.selectOption("#findings-site", { label: "Zulu Campus" });
    await p.waitForFunction(() => document.querySelectorAll("#findings-table tbody tr").length === 1, null, { timeout: W });
    check((await rows(p))[0].title.startsWith("Zulu AHU-1"), "only that site's findings");
    await reload(p);
    check((await p.$eval("#findings-site", (s) => s.selectedOptions[0].textContent)) === "Zulu Campus" && (await rows(p)).length === 1, "kept after a reload");
    const asked = p.waitForRequest((r) => r.url().includes("/findings/export.xlsx"), { timeout: W });
    await p.click("#findings-export");
    const url = new URL((await asked).url());
    check(url.searchParams.get("site") === "urn:equip:haystack:site:zulu", `the export is of that site: ${url.search}`);
    await p.selectOption("#findings-site", "");
    await p.waitForFunction(() => document.querySelectorAll("#findings-table tbody tr").length === 4, null, { timeout: W });
  });
  await part("a list with no site chosen yet opens on Today's site", async () => {
    const c = await b.newContext({ viewport: { width: 1366, height: 900 } });
    const q = await c.newPage();
    q.on("pageerror", (e) => errs.push("pageerror " + e));
    await q.goto(BASE + "/ui/");
    await q.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await q.fill("[name=email]", "operator@example.com");
    await q.fill("[name=password]", PASS);
    await q.click("#login-submit");
    await q.waitForSelector("#mv-site", { timeout: T });
    const today = await q.$eval("#mv-site", (s) => s.selectedOptions[0].textContent);
    await q.goto(BASE + "/ui/#findings");
    await q.waitForSelector("#findings-site", { timeout: T });
    const chosen = await q.$eval("#findings-site", (s) => s.selectedOptions[0].textContent);
    check(chosen === today, `the Findings site is Today's (#635): ${chosen}, Today ${today}`);
    await c.close();
  });
  await part("an admin's list opens as before", async () => {
    const a = await signIn(b, "admin@example.com");
    check(!(await a.isChecked("#findings-now")), "Happening now is not ticked for an admin");
  });

  if (errs.length) throw new Error(errs.join("\n"));
  if (failed.length) throw new Error("not ok: " + failed.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
