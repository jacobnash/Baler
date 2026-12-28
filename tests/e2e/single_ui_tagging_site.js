// Tagging one small site end to end from the page, no JSON anywhere: equipment made from name patterns with a
// capture (VAVs, pumps, an AHU), a loose point moved onto the AHU, a VAV template saved and applied to all three,
// single points edited, "like" from one pump to the other, ahuRef set on every VAV at once, and an undo. Every
// action is previewed in a dialog first. Counts the actions: clicks that needed no typing, and typed patterns.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 30000;
const tally = { click: 0, typed: 0 };
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  p.on("dialog", (d) => { errs.push("native dialog: " + d.message()); d.dismiss(); });
  const ok = async () => { await p.click("#ui-dialog-ok"); await p.waitForSelector("#ui-dialog", { state: "hidden", timeout: T }); };
  const changes = async () => p.$$eval("#tag-changes tbody tr", (r) => r.length).catch(() => 0);
  const waitChanges = async (n) => p.waitForFunction((n) => document.querySelectorAll("#tag-changes tbody tr").length >= n, n, { timeout: T });
  const summary = async () => (await p.textContent("#ui-dialog .op-summary").catch(() => "")) || "";
  const equipRow = (name) => p.locator(`#tag-equip-table tr[data-equip="${name}"]`);

  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=tagging]");
  await p.waitForSelector("#tag-equips p", { timeout: T });
  check((await p.textContent("#tag-equips")).includes("0 piece(s) of equipment; 14 point(s) on none"), "the site starts with 14 loose points");

  // a capture that names no equipment ("b1": too short) is refused in the preview, with the reason, and nothing made
  await p.fill("#tag-eq-pattern", "//main/<x>/");
  await p.click("#tag-eq-go");
  await p.waitForSelector("#toast .toast:has-text('Not made')", { timeout: T });
  const refusedText = await p.textContent("#toast");
  check(refusedText.includes('"b1"') && refusedText.includes("fewer than 3 characters") && refusedText.includes("Nothing to change"), `a junk capture is refused on the page: ${refusedText}`);
  await p.$$eval("#toast .toast", (ts) => ts.forEach((t) => t.remove()));

  // 1-3: equipment from name patterns (one typed pattern each, then two clicks: preview, apply)
  let n = 0;
  for (const [pattern, want] of [["//main/b1/f1/<vav>/", "3 piece(s) of equipment (3 new), 9 point(s)"],
                                 ["//main/b1/plant/<pump>/", "2 piece(s) of equipment (2 new), 2 point(s)"],
                                 ["//main/b1/ahu/<ahu>/", "1 piece(s) of equipment (1 new), 2 point(s)"]]) {
    await p.fill("#tag-eq-pattern", pattern); tally.typed++;
    await p.click("#tag-eq-go");
    await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
    const s = await summary();
    check(s.includes(want), `${pattern}: ${s}`);
    if (pattern.includes("vav") && SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-equips-from-pattern.png` });
    await ok(); tally.click += 2;
    await waitChanges(++n);
  }
  await p.waitForFunction(() => document.querySelectorAll("#tag-equip-table tr[data-equip]").length === 6, null, { timeout: T });
  const kinds = await p.$$eval("#tag-equip-table tr[data-equip]", (trs) => trs.map((t) => [t.dataset.equip, t.children[1].textContent, t.children[2].textContent]));
  check(JSON.stringify(kinds.map((k) => k[1])) === JSON.stringify(["Air handler", "Pump", "Pump", "VAV box", "VAV box", "VAV box"]), `each made as the kind its name says: ${JSON.stringify(kinds)}`);
  check(kinds.filter((k) => k[0].startsWith("HWP")).every((k) => k[2].includes("hot") && !k[2].includes("chilled")), "the hot-water pumps carry hot water, never chilled");

  // 4: the loose OAT onto the AHU
  await p.fill("#tag-mv-match", "*/misc/OAT"); tally.typed++;
  await p.selectOption("#tag-mv-equip", { label: "AHU-1" });
  await p.click("#tag-mv-go");
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  check((await summary()).includes("1 point(s) match, 1 to move"), "move by pattern previews one point");
  await ok(); tally.click += 3;
  await waitChanges(++n);
  await p.waitForFunction(() => document.querySelector("#tag-equips").textContent.includes("0 point(s) on none"), null, { timeout: T });
  check(true, "no point left on no equipment");

  // 5: a VAV template, saved for the next site, applied to all three
  await p.fill("#tag-tpl-name", "VAV standard");
  await p.selectOption("#tag-tpl-type", "vav");
  await p.fill("#tag-tpl-rows", "znt: zone air temp sensor\nzntsp: zone air temp sp\ndmpr: damper cmd"); tally.typed++;
  await p.click("#tag-tpl-save");
  await p.waitForSelector('#tag-tpl-pick option[value="VAV standard"]', { state: "attached", timeout: T });
  check(true, "the template is saved on the node");
  // a part of the name matches nothing, and the page shows what it compared (#505)
  const rows = await p.inputValue("#tag-tpl-rows");
  await p.fill("#tag-tpl-rows", "zn: zone air temp sensor");
  await p.click("#tag-tpl-go");
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  const none = await summary();
  check(/must match all of the name or the code/.test(none) && /"VAV-\d[^"]*" \(code [a-z0-9]+\)/.test(none), `nothing matched, and why: ${none.trim().slice(0, 240)}`);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-no-match.png` });
  await ok();
  await p.fill("#tag-tpl-rows", rows);
  await p.click("#tag-tpl-go");
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  const ts = await summary();
  check(ts.includes("3 VAV box on this site; 9 point(s) match a row, 0 match none"), `template preview: ${ts}`);
  await ok(); tally.click += 4;
  await waitChanges(++n);

  // 6: single points on the AHU and a pump, edited in a dialog
  await equipRow("AHU-1").locator("a.eq-points").click(); tally.click++;
  for (const [pt, t] of [["AHU-1 DAT", "discharge air temp sensor"], ["AHU-1 SF-S", "fan run sensor"], ["misc OAT", "outside air temp sensor"]]) {
    await p.locator(`tr[data-point="${pt}"] button.pt-edit`).click();
    await p.fill("#ui-dialog [data-field=tags]", t); tally.typed++;
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
    await ok(); tally.click += 3;
    await waitChanges(++n);
  }
  await equipRow("HWP-1").locator("a.eq-points").click(); tally.click++;
  await p.locator('tr[data-point="HWP-1 SS"] button.pt-edit').click();
  await p.fill("#ui-dialog [data-field=tags]", "run cmd"); tally.typed++;
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
  await ok(); tally.click += 3;
  await waitChanges(++n);

  // 7: like HWP-1 -> HWP-2
  await equipRow("HWP-1").locator("button.eq-like").click();
  await p.waitForSelector('#ui-dialog input[data-like="HWP-2"]', { timeout: T });
  check(await p.isChecked('#ui-dialog input[data-like="HWP-2"]'), "like offers the other pump, ticked");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
  await ok(); tally.click += 3;
  await waitChanges(++n);

  // 8: ahuRef on every VAV at once, then undone, then again
  for (let i = 0; i < 2; i++) {
    await equipRow("VAV-1").locator("button.eq-ref").click();
    await p.waitForSelector("#ui-dialog [data-field=ref-tag]", { timeout: T });
    check((await p.inputValue("#ui-dialog [data-field=ref-tag]")) === "ahuRef", "a VAV's ref is ahuRef unless changed");
    await p.selectOption("#ui-dialog [data-field=ref-to]", { label: "AHU-1 (Air handler)" });
    await p.check("#ui-dialog [data-field=ref-all]");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
    check((await p.$$eval("#ui-dialog .op-preview tbody tr", (r) => r.length)) === 3, "the preview shows the ref on three VAVs");
    await ok(); tally.click += 4;
    await waitChanges(++n);
    if (i === 0) {
      await p.locator("#tag-changes tbody tr").first().locator("button:has-text('Undo')").click(); tally.click++;
      await waitChanges(++n);
      await p.waitForSelector("#tag-changes tbody tr:nth-child(2) .muted:has-text('undone')", { timeout: T });
      check(true, "the ref change is undone from the Changes list");
    }
  }
  // 9: a point taken off its equipment (per point, then by pattern onto "none"), each undone (not tallied)
  const undoLatest = async () => {
    await p.locator("#tag-changes tbody tr").first().locator("button:has-text('Undo')").click();
    await waitChanges(++n);
    await p.waitForFunction(() => document.querySelector("#tag-equips").textContent.includes("0 point(s) on none"), null, { timeout: T });
  };
  const oat = await p.waitForSelector('tr[data-point="misc OAT"]', { timeout: 3000 }).catch(() => null);
  if (!oat) await equipRow("AHU-1").locator("a.eq-points").click();
  await p.locator('tr[data-point="misc OAT"] button.pt-off').click();
  await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
  check((await p.textContent("#ui-dialog .op-preview")).includes('"equip":null'), "taking a point off previews its equip going to none");
  await ok();
  await waitChanges(++n);
  await p.waitForFunction(() => document.querySelector("#tag-equips").textContent.includes("1 point(s) on none"), null, { timeout: T });
  await undoLatest();
  await p.fill("#tag-mv-match", "*/plant/HWP-2/*");
  await p.selectOption("#tag-mv-equip", "none");
  await p.click("#tag-mv-go");
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  check((await summary()).includes("1 point(s) match, 1 to move"), "move by pattern onto none previews one point");
  await ok();
  await waitChanges(++n);
  await p.waitForFunction(() => document.querySelector("#tag-equips").textContent.includes("1 point(s) on none"), null, { timeout: T });
  await undoLatest();
  check(true, "both taken off and put back by undo");

  // 10: refs from a pasted table (airRef), names in any case, an unknown one reported (not tallied)
  await p.click("#tag-refs-card summary");
  await p.fill("#tag-refs-tag", "airRef");
  await p.fill("#tag-refs-text", "Equipment\tParent\nvav-1\tahu-1\nVAV-2\tAHU-1\nVAV-9\tAHU-1");
  await p.click("#tag-refs-go");
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  const rs = await summary();
  check(rs.includes("3 row(s): 2 airRef to set") && rs.includes('row 4 "VAV-9"') && rs.includes("header"), `refs table preview: ${rs}`);
  await ok();
  await waitChanges(++n);
  check(true, "the refs table is one change set");

  // the kind of one unit, or of many at once, set in one dialog (#574)
  await p.click("#tag-kinds");
  await p.waitForSelector('#ui-dialog select[data-kind="HWP-2"]', { timeout: T });
  check((await p.locator("#ui-dialog select[data-kind]").count()) === 6 && (await p.inputValue('#ui-dialog select[data-kind="HWP-2"]')) === "pump", "the dialog lists every unit with its kind");
  await p.selectOption('#ui-dialog select[data-kind="HWP-2"]', "fan");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-kinds.png` });
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog .op-preview", { timeout: T });
  await ok();
  await waitChanges(++n);
  await p.waitForFunction(() => document.querySelector('#tag-equip-table tr[data-equip="HWP-2"]').children[1].textContent === "Fan", null, { timeout: T });
  check((await p.textContent("#tag-changes tbody tr")).includes("Main"), "the kind is changed, and the change names its site");
  await undoLatest();

  // the model as a file, or why not (#508)
  const [file] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click("#tag-xeto")]);
  const xeto = require("fs").readFileSync(await file.path(), "utf8");
  check(file.suggestedFilename() === "baler-model.xeto" && xeto.includes("VAV-1") && xeto.includes("ph::"), "the Xeto button gives a file with the site's model");
  await p.route("**/tagging/export-model*", (r) => r.fulfill({ status: 400, contentType: "application/json", body: '{"error": "no such site"}' }));
  await p.click("#tag-xeto");
  await p.waitForSelector("#toast .toast:has-text('The Xeto file could not be made: no such site')", { timeout: T });
  check(true, "or a message saying why there is none");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/tagging-site-done.png`, fullPage: true });
  check(n === await changes(), `every action is one change set in the audit (${n})`);
  console.log("tally " + JSON.stringify(tally));
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
