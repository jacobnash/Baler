// The tagging workbench page (baler.single.tagwork, static/tagging.js). An admin opens Tagging on a site of
// loose, untagged points: the progress table, the decisions with a preview, one piece of equipment with
// what its rules still need; applies every decision and sees the site tagged; searches the pick list;
// undoes the last change. A viewer sees the page but no Apply, Fix or Undo. No page errors, no native
// dialogs. Screenshots into SHOTS when set.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
const shot = async (p, name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }); };

async function login(b, email) {
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  p.errs = [];
  p.on("pageerror", (e) => p.errs.push(String(e)));
  p.on("dialog", (d) => { p.errs.push("native dialog: " + d.message()); d.dismiss(); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", email);
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=tagging]");
  await p.waitForSelector("#view-tagging:not([hidden])", { timeout: T });
  await p.waitForSelector("#tag-progress-table", { timeout: T });
  return p;
}
const cell = async (p, col) => (await p.$$eval("#tag-progress-table tbody tr.sel td", (tds) => tds.map((t) => t.textContent)))[col];

(async () => {
  const b = await chromium.launch();
  const p = await login(b, "admin@example.com");
  await p.waitForSelector("#tag-batches .batch", { timeout: T });
  const tagged0 = await cell(p, 2);
  check(tagged0.startsWith("0 "), `nothing tagged at first (${tagged0})`);
  const n0 = (await p.$$("#tag-batches .batch")).length;
  check(n0 > 5, `decisions offered (${n0})`);
  await shot(p, "tagging-1-site");
  // preview the first decision: before / after rows, nothing written
  await p.click("#tag-batches .batch >> nth=0 >> text=Preview");
  await p.waitForSelector("#tag-batches .batch .preview:not([hidden]) table", { timeout: T });
  check((await p.textContent("#tag-batches .batch .preview")).length > 20, "the preview lists the changes");
  await shot(p, "tagging-2-preview");
  // one piece of equipment: its points, suggestions, and what its rules still need
  await p.click("#tag-batches .eq-link >> nth=0");
  await p.waitForSelector("#tag-equip:not([hidden]) table", { timeout: T });
  check((await p.textContent("#tag-equip")).includes("Pack rules runnable"), "an equip shows the rules it can run");
  await shot(p, "tagging-3-equip");
  // apply every decision, first to last
  check(!(await p.$("#tag-batches > .batch > .row [data-apply]")), "no Apply outside a preview");
  check((await p.textContent("#tag-batches [data-measured]")).includes("about 9 in 10 point suggestions"), "the measured numbers in one line");
  check((await p.textContent("#tag-batches [data-stats]")).includes("suggestion(s) shown"), "an admin sees the node's own counts");
  for (let i = 0; i < 80; i++) {
    if (!(await p.$("#tag-batches [data-preview]"))) break;
    const drawn = Number(await p.getAttribute("#tag-batches", "data-drawn"));
    if (!(await p.locator("#tag-batches [data-apply]").first().isVisible().catch(() => false)))
      await p.locator("#tag-batches [data-preview]").first().click();  // its preview, unless it is open already
    await p.locator("#tag-batches [data-apply]").first().waitFor({ timeout: T });
    await p.locator("#tag-batches [data-apply]").first().click();
    await p.waitForFunction((n) => Number(document.querySelector("#tag-batches").dataset.drawn) > n
      || document.querySelector("#tag-batches").textContent.includes("Nothing left"), drawn, { timeout: T });
  }
  // what it isn't sure of is asked: the evidence and the candidates, none chosen; a choice is previewed, then applied
  const ask = p.locator("#tag-batches [data-ask]").first();
  await ask.waitFor({ timeout: T });
  const askText = await ask.textContent();
  check(askText.includes("RAUM-TEMP-SW") && askText.includes("Why it isn't sure"), "an unsure point is asked about, with its evidence");
  check((await ask.locator("button.choice").count()) >= 2 && (await ask.locator("button.primary").count()) === 0, "candidates offered, none pre-chosen");
  await shot(p, "tagging-3b-question");
  await ask.locator("button.choice").first().click();
  await ask.locator(".preview:not([hidden]) button.primary").click();
  await p.waitForFunction(() => !document.querySelector("#tag-batches [data-ask]"), null, { timeout: T });
  check(true, "a chosen answer is applied and the question goes");
  await p.waitForSelector("#tag-progress-table tbody tr.sel", { timeout: T });
  const tagged = await cell(p, 2), typed = await cell(p, 4), rules = await cell(p, 5);
  check(!tagged.startsWith("0 "), `the site is tagged after the decisions (${tagged}; equipment ${typed}; rules ${rules})`);
  await shot(p, "tagging-4-after");
  await p.waitForSelector("#tag-problems table", { timeout: T });
  check((await p.textContent("#tag-problems")).includes("Conforming:"), "the problems card gives the conforming share");
  // the pick list: plain words, Haystack 4 tags, the Brick class beside them; no Xeto
  await p.fill("#tag-pick-q", "zone temp");
  await p.click("#tag-pick-go");
  await p.waitForSelector("#tag-pick-out table tbody tr", { timeout: T });
  const pick = await p.textContent("#tag-pick-out");
  check(pick.includes("Zone_Air_Temperature") && !pick.includes("ph::"), "the pick list shows Brick beside Haystack, no Xeto names");
  await shot(p, "tagging-5-picklist");
  // the change history, and undo of the newest change
  await p.waitForSelector("#tag-changes table", { timeout: T });
  const undoBtn = await p.$("#tag-changes button");
  check(!!undoBtn, "a change can be undone");
  await undoBtn.click();
  await p.waitForSelector("#tag-changes td:has-text('undone')", { timeout: T });
  check(true, "the undone change is marked so");
  await shot(p, "tagging-6-changes");
  check(!(await p.textContent("#view-tagging")).includes("null"), "no stray 'null' drawn on the page");
  check(p.errs.length === 0, "no page errors or native dialogs: " + p.errs.join("; "));

  const v = await login(b, "viewer@example.com");
  await v.waitForSelector("#tag-progress-table", { timeout: T });
  await v.waitForSelector("#tag-changes table, #tag-changes p", { timeout: T });
  check(!(await v.$("#tag-batches [data-apply]")) && !(await v.$("#tag-changes button")), "a viewer sees no Apply or Undo");
  check((await v.textContent("#view-tagging")).includes("experimental"), "the suggestions are marked experimental");
  check(v.errs.length === 0, "viewer: no page errors");
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
