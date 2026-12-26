// A pack re-install replaced a person's edited code (round 5): the rule editor says so and offers the replaced
// code back; one click puts it in the editor (saving it is then an ordinary edit, the person's).
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, NAME = process.env.RULE_NAME, OLD = process.env.OLD_CODE;
const T = 20000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  const row = p.locator("#rule-list .rule", { hasText: NAME });
  await row.first().waitFor({ timeout: T });
  await row.first().getByRole("button", { name: "Edit" }).click();
  const note = p.locator("#rule-form-msg .rule-replaced");
  await note.waitFor({ timeout: T });
  check((await note.textContent()).includes("replaced this rule's code"), "the editor says a re-install replaced the code");
  const code = p.locator("#rule-form [name=code]");
  check((await code.inputValue()) !== OLD, "the editor holds the pack's code");
  await note.getByRole("button", { name: "Put the replaced code back in the editor" }).click();
  check((await code.inputValue()) === OLD && errs.length === 0, `the replaced code is back in the editor ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
