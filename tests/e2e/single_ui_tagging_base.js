// The tagging page without suggestions (baler.single.tagwork, static/tagging.js). An admin opens Tagging on
// a site of loose, untagged points: the progress table, the problems by damage, what each source brought
// in; searches the pick list, tags the zone temperatures by name (preview, then apply), sees the site
// count them, and undoes it. A viewer sees the page but no Apply, Fix or Undo. No page errors, no native
// dialogs, no stray "null". Works with the suggestion engine installed or not: it doesn't look at it.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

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
  await p.waitForSelector("#tag-progress-table tbody tr.sel", { timeout: T });
  return p;
}
const cell = async (p, col) => (await p.$$eval("#tag-progress-table tbody tr.sel td", (tds) => tds.map((t) => t.textContent)))[col];

(async () => {
  const b = await chromium.launch();
  const p = await login(b, "admin@example.com");
  check((await cell(p, 2)).startsWith("0 "), "nothing tagged at first");
  await p.waitForSelector("#tag-problems table", { timeout: T });
  const probs = await p.textContent("#tag-problems");
  check(probs.includes("Conforming:") && probs.includes("no tags"), "the problems card ranks the untagged points");
  check(probs.includes("A point says what it is in tags.") && probs.includes("Tag it by name"), "each problem names its rule and what to do");
  const [sheet] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click("#tag-sheet")]);
  const html = require("fs").readFileSync(await sheet.path(), "utf8");
  check(sheet.suggestedFilename() === "tagging-sign-off.html" && /Score: \d+ of \d+ points conform/.test(html) && html.includes("Checked by admin@example.com")
    && html.includes("A point says what it is in tags."), "the sign-off sheet has the score, the open problems, who and when");
  await p.waitForSelector("#tag-import .card", { timeout: T });
  check((await p.textContent("#tag-import")).includes("16 points"), "what the source brought in");
  // the pick list: plain words, Haystack 4 tags, the Brick class beside them; a row fills the tags in
  await p.fill("#tag-pick-q", "zone air temp sensor");
  await p.click("#tag-pick-go");
  await p.waitForSelector("#tag-pick-out table tbody tr", { timeout: T });
  const pick = await p.textContent("#tag-pick-out");
  check(pick.includes("Zone_Air_Temperature") && !pick.includes("ph::"), "the pick list shows Brick beside Haystack, no Xeto names");
  await p.locator("#tag-pick-out tr.pick").first().click();
  check((await p.inputValue("#tag-pat-tags")).split(" ").length >= 3, "a pick list row fills in the tags");
  // tag by name: the preview lists the points and writes nothing; apply writes them
  await p.fill("#tag-pat-match", "*ZN-T");
  await p.fill("#tag-pat-tags", "zone air temp sensor");
  await p.click("#tag-pat-preview");
  await p.waitForSelector("#tag-pat-out table", { timeout: T });
  check((await p.textContent("#tag-pat-out")).includes("2 point(s) match"), "the pattern preview finds the two zone temperatures");
  check((await cell(p, 2)).startsWith("0 "), "a preview writes nothing");
  await p.click("#tag-pat-apply");
  await p.waitForFunction(() => {
    const td = document.querySelectorAll("#tag-progress-table tbody tr.sel td")[2];
    return td && td.textContent.startsWith("2 ");
  }, null, { timeout: T });
  check(true, "applied: the site counts 2 points tagged");
  // the change history, and undo
  await p.waitForSelector("#tag-changes table", { timeout: T });
  check((await p.textContent("#tag-changes")).includes("pattern *ZN-T"), "the change is in the history");
  await p.locator("#tag-changes button", { hasText: "Undo" }).first().click();
  await p.waitForSelector("#tag-changes td:has-text('undone')", { timeout: T });
  await p.waitForFunction(() => {
    const td = document.querySelectorAll("#tag-progress-table tbody tr.sel td")[2];
    return td && td.textContent.startsWith("0 ");
  }, null, { timeout: T });
  check(true, "undone: nothing tagged again");
  check(!(await p.textContent("#view-tagging")).includes("null"), "no stray 'null' drawn on the page");
  check(p.errs.length === 0, "no page errors or native dialogs: " + p.errs.join("; "));

  const v = await login(b, "viewer@example.com");
  await v.waitForSelector("#tag-changes table, #tag-changes p", { timeout: T });
  await v.waitForSelector("#tag-problems table", { timeout: T });
  check(!(await v.isVisible("#tag-pat-apply")), "a viewer can't tag by name");
  check(!(await v.$("#tag-changes button")) && !(await v.$("#tag-problems button")) && !(await v.$("#tag-import button")),
    "a viewer sees no Fix, Apply or Undo");
  check(v.errs.length === 0, "viewer: no page errors");
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
