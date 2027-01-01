// A finding's dialogs in a real browser (tests/test_single_findings_actions.py), one dialog a run (DIALOG): a refused
// entry keeps the dialog open with everything typed still there, and the refusal is said in the form's own labels,
// never the API's field names (#484).
const { chromium } = require("playwright");
const { BASE, PASS, FID, DIALOG, SHOTS = "" } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
// an API field name: owner_email, or a refusal that starts with one ("done is required", "until is a date")
const INTERNAL = /owner_|_email|_phone|: note$|^(done|note|until|reason|name|email|due) /;

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  const open = async () => {
    await p.goto(`${BASE}/ui/#findings/${FID}`);
    await p.waitForSelector("#finding-history", { timeout: T });
  };
  const field = (name) => p.inputValue(`#ui-dialog [name=${name}]`);
  // the dialog's refusal: said inside it, the dialog still open
  const refused = async () => {
    await p.waitForSelector("#ui-dialog-error:not([hidden])", { timeout: T });
    return [await p.evaluate(() => document.querySelector("#ui-dialog").open), (await p.textContent("#ui-dialog-error")).trim()];
  };
  const kept = async (what, typed) => {
    const [still, said] = await refused();
    check(still, `${what}: the dialog stays open after the refusal`);
    check(said && !INTERNAL.test(said), `${what}: the refusal uses the form's labels: "${said}"`);
    for (const [name, v] of Object.entries(typed)) check((await field(name)) === v, `${what}: ${name} still holds "${v}"`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/${DIALOG}-refused.png` });
    return said;
  };
  await open();

  if (DIALOG === "assign") {
    await p.click('button[data-act="Assign"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    const says = await p.textContent("#ui-dialog");
    check(/an email or a phone number is needed/.test(says), `the dialog says an email or a phone is needed before anything is sent: "${says.slice(0, 120)}"`);
    const hints = await p.$$eval("#ui-dialog [data-hint]", (xs) => xs.map((x) => `${x.dataset.hint}: ${x.textContent}`));
    check(hints.some((x) => x.startsWith("owner_email:")) && hints.some((x) => x.startsWith("owner_phone:")), `both fields are marked: ${hints}`);
    const typed = { owner_name: "Controls shop", due: "2030-01-15" };
    for (const [k, v] of Object.entries(typed)) await p.fill(`#ui-dialog [name=${k}]`, v);
    await p.click("#ui-dialog-ok");
    const said = await kept("Assign with no email or phone", typed);
    check(/Email or Phone/.test(said), `it names the form's fields: "${said}"`);
    await p.fill("#ui-dialog [name=owner_phone]", "555-0100");
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => !document.querySelector("#ui-dialog").open, null, { timeout: T });
    await p.waitForFunction(() => /With Controls shop/.test(document.querySelector("#view-findings").textContent), null, { timeout: T });
    check(true, "with a phone number added, it is assigned");
  } else if (DIALOG === "fixed") {
    await p.click('button[data-act="Report fixed"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    const typed = { found: "fan switch left in Hand", done: "", by: "Tom Tech" };  // #626: blank, said in the box
    for (const [k, v] of Object.entries(typed)) await p.fill(`#ui-dialog [name=${k}]`, v);
    await p.click("#ui-dialog-ok");
    await kept("Report fixed with nothing done", typed);
    // #483: both texts show on the finding and in its history, labelled; what a person typed is never markup
    await p.fill("#ui-dialog [name=done]", 'set it to Auto <img src=x onerror="window.pwned=1">');
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#finding-repair", { timeout: T });
    const card = await p.textContent("#finding-repair");
    check(/What was found: fan switch left in Hand/.test(card) && /What was done: set it to Auto <img/.test(card) && /Repair reported by Tom Tech/.test(card),
      `the finding shows both texts, labelled: "${card}"`);
    const row = await p.evaluate(() => [...document.querySelectorAll("#finding-history tbody tr")].map((r) => r.textContent).find((t) => t.includes("reported fixed")));
    check(row && /What was found: fan switch left in Hand/.test(row) && /What was done: set it to Auto/.test(row), `its history shows both, labelled: "${row}"`);
    check(await p.evaluate(() => !document.querySelector("#view-findings img") && !window.pwned), "a typed <img onerror> is text, never markup");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/fixed-repair.png`, fullPage: true });
  } else if (DIALOG === "send") {
    await p.click('button[data-act="Send to…"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    const typed = { name: "", email: "not an address", note: "please look today" };  // #626: a blank name too
    for (const [k, v] of Object.entries(typed)) await p.fill(`#ui-dialog [name=${k}]`, v);
    await p.click("#ui-dialog-ok");
    await kept("Send with no name", typed);
    await p.fill("#ui-dialog [name=name]", "Day shift");
    // #479: no mail server here: the finding and its history say the link was made and not emailed, and the link
    // and its text can be shown again from the finding
    await p.fill("#ui-dialog [name=email]", "day.shift@example.com");
    await p.click("#ui-dialog-ok");
    await p.waitForFunction(() => /^Link made, not emailed/.test(document.querySelector("#ui-dialog[open] h3")?.textContent || ""), null, { timeout: T });
    const first = await p.inputValue("#send-text");
    check(/\/f\/\S+/.test(first), "the result gives the link and its text to pass on");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#finding-handoff", { timeout: T });
    const handoff = await p.textContent("#finding-handoff");
    check(/^link made, not emailed \(email is not set up on this server\), for Day shift <day\.shift@example\.com>, by /.test(handoff) && !/sent to/i.test(handoff),
      `the finding says it was not emailed: "${handoff}"`);
    const row = await p.evaluate(() => [...document.querySelectorAll("#finding-history tbody tr")].map((r) => r.textContent).find((t) => t.includes("not emailed")));
    check(row && /link made, not emailed/.test(row) && !/\bsent\b/.test(row), `its history says so: "${row}"`);
    await p.waitForSelector("button[data-show-link]", { timeout: T });
    const link = await p.textContent("#finding-links li .delivery");
    check(/^link made, not emailed/.test(link), `the link says what its email did: "${link}"`);
    await p.click("button[data-show-link]");
    await p.waitForSelector("#ui-dialog[open] #send-url", { timeout: T });
    const again = await p.inputValue("#send-text");
    const url = (await p.textContent("#send-url")).trim();
    check(again === first && first.includes(url), "shown again: the same link and text as when it was made");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/send-shown-again.png`, fullPage: true });
  } else if (DIALOG === "snooze") {
    await p.click('button[data-act="Snooze"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    await p.fill("#ui-dialog [name=until]", "2099-01-01");
    await p.click("#ui-dialog-ok");
    await kept("Snooze for longer than a year", { until: "2099-01-01" });
  } else if (DIALOG === "wontfix") {
    await p.click('button[data-act="Won\'t fix"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    await p.evaluate(() => { const s = document.querySelector("#ui-dialog select[name=reason]"); s.add(new Option("no such reason", "no such reason")); s.value = "no such reason"; });
    await p.fill("#ui-dialog [name=note]", "a note kept");
    await p.click("#ui-dialog-ok");
    await kept("Won't fix with a reason the server does not know", { note: "a note kept" });
    // #482: the reason picked shows on the finding, in its history and in the Closed list, which filters by it
    await p.selectOption("#ui-dialog select[name=reason]", "required operation or by design");
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#finding-wontfix", { timeout: T });
    const said = await p.textContent("#finding-wontfix");
    check(said === "Won't fix, reason: required operation or by design", `the finding says why: "${said}"`);
    const row = await p.evaluate(() => [...document.querySelectorAll("#finding-history tbody tr")].map((r) => r.textContent).find((t) => t.includes("won't fix")));
    check(/Reason: required operation or by design/.test(row) && /a note kept/.test(row), `its history says the reason and the note: "${row}"`);
    await p.goto(`${BASE}/ui/#findings`);
    await p.waitForSelector("#findings-state", { timeout: T });
    await p.selectOption("#findings-state", "closed");
    await p.waitForSelector("#findings-reason", { timeout: T });
    await p.selectOption("#findings-site", "");  // #635: the list opens on Today's site; these two are at two sites
    await p.waitForFunction(() => document.querySelectorAll("#findings-table tbody tr").length === 2, null, { timeout: T });
    const listed = async () => p.$$eval("#findings-table tbody tr", (rs) => rs.map((r) => r.querySelector(".finding-reason")?.textContent || ""));
    const all = await listed();
    check(all.length === 2 && all.includes("Reason: required operation or by design") && all.includes("Reason: accepted by owner"),
      `the Closed list says each one's reason: ${JSON.stringify(all)}`);
    await p.selectOption("#findings-reason", "accepted by owner");
    await p.waitForFunction(() => document.querySelectorAll("#findings-table tbody tr").length === 1, null, { timeout: T });
    check(JSON.stringify(await listed()) === JSON.stringify(["Reason: accepted by owner"]), "filtered by a reason, it shows only those");
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/wontfix-closed-list.png`, fullPage: true });
  } else if (DIALOG === "duplicate") {
    // #406: "duplicate" asks which finding, and links both ways
    await p.click('button[data-act="Won\'t fix"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    const offered = await p.$$eval("#ui-dialog select[name=reason] option", (os) => os.map((o) => o.value));
    check(offered.includes("needs vendor") && offered.includes("controller offline"), `the reasons offered: ${offered}`);
    await p.selectOption("#ui-dialog select[name=reason]", "duplicate");
    check(await p.isVisible("#wontfix-duplicate"), "choosing duplicate asks which finding it duplicates");
    await p.click("#ui-dialog-ok");
    await kept("Won't fix: duplicate without the other finding", {});
    await p.fill("#ui-dialog [name=duplicate_of]", process.env.OTHER);
    await p.click("#ui-dialog-ok");
    await p.waitForSelector("#finding-wontfix a.duplicate-of", { timeout: T });
    const said = await p.textContent("#finding-wontfix");
    check(said === `Won't fix, reason: duplicate of ${process.env.OTHER}`, `it says which one it duplicates: "${said}"`);
    await p.click("#finding-wontfix a.duplicate-of");
    await p.waitForSelector("#finding-duplicates", { timeout: T });
    const other = await p.textContent("#finding-duplicates");
    check(other.startsWith("Has a duplicate: ") && (await p.$$("#finding-duplicates a")).length === 1, `the other finding says it has a duplicate: "${other}"`);
  } else if (DIALOG === "reopen") {
    await p.click('button[data-act="Reopen"]');
    await p.waitForSelector("#ui-dialog[open]", { timeout: T });
    await p.click("#ui-dialog-ok");  // #626: left blank, the box says so (never the browser's own popup)
    await kept("Reopen with no reason", { note: "" });
  } else throw new Error("no such dialog: " + DIALOG);
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
