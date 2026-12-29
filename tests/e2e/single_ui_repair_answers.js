// #531 (tests/test_single_repair_links.py) in a real browser: the repair link answers "not a fault" with a note; the
// finding's page shows it awaiting confirmation; Reject sends a note back to the link; answered again "by design",
// Confirm closes the finding as won't fix with the matching reason.
const { chromium } = require("playwright");
const { BASE, PASS, FID, TOKEN, SHOTS } = process.env;
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const errs = [];
  const near = await (await b.newContext({ viewport: { width: 390, height: 800 }, extraHTTPHeaders: { "X-Forwarded-For": "10.1.2.3" } })).newPage();
  const answer = async (label, note) => {
    await near.goto(`${BASE}/f/${TOKEN}`);
    await near.check(`#answer label:has-text("${label}") input`);
    await near.fill("#answer textarea[name=note]", note);
    await near.click("#answer button[type=submit]");
    await near.waitForSelector("text=awaits the site's confirmation", { timeout: T });
  };
  await answer("Not a fault", "The valve is meant to crack open here");
  check((await near.textContent("#answer")).includes("Awaiting the site's confirmation"), "the link says its answer awaits the site's confirmation");
  if (SHOTS) await near.screenshot({ path: `${SHOTS}/repair-answer-link.png`, fullPage: true });

  const p = await b.newPage({ viewport: { width: 1366, height: 900 } });
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + `/ui/#findings/${FID}`);
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("#login-form [name=email]", "operator@example.com");
  await p.fill("#login-form [name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#finding-claims:has-text('Reported by Tom Tech as not a fault, awaiting confirmation')", { timeout: T });
  check((await p.textContent("#finding-claims")).includes("The valve is meant to crack open here"), "the finding shows the answer, by whom, awaiting confirmation");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/repair-answer-finding.png` });
  await p.click("[data-claim-reject]");
  await p.fill("#ui-dialog [data-field=note]", "It should close fully: please check the actuator");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#finding-claims", { state: "detached", timeout: T });
  await near.goto(`${BASE}/f/${TOKEN}`);
  check((await near.textContent("#answer")).includes("The site did not agree that it is not a fault: It should close fully"), "Reject sends its note back to the link");

  await answer("By design / required operation", "Freeze protection holds it open");
  await p.reload();
  await p.waitForSelector("#finding-claims:has-text('by design / required operation')", { timeout: T });
  await p.click("[data-claim-confirm]");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#finding-wontfix:has-text('required operation or by design')", { timeout: T });
  check(true, "Confirm closes it as won't fix with the matching reason");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
