// QA A2 in a real browser (tests/test_single_access.py): wrong passwords, then the sign-in form says
// to wait, in a sentence, with the seconds; after the wait the right password signs in.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const PASS = process.env.PASS;
const FREE = Number(process.env.FREE);
const SHOTS = process.env.SHOTS || "";
const T = 30000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  const attempt = async (pw) => {
    await p.fill("[name=email]", "viewer@example.com");
    await p.fill("[name=password]", pw);
    await p.click("#login-submit");
    await p.waitForFunction(() => !document.querySelector("#login-submit").disabled
      && (document.querySelector("#login-error").textContent || !document.querySelector("#view-today").hidden), null, { timeout: T });
    return p.textContent("#login-error");
  };
  for (let i = 0; i < FREE; i++) check(await attempt("nope") === "Wrong email or password.", `wrong password ${i + 1} says so`);
  const held = await attempt(PASS);
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/access-held.png` });
  check(/^Too many wrong passwords for this account from this address\. Try again in \d+ seconds\.$/.test(held),
    `held, in a sentence that says why: "${held}"`);
  check(!(await p.isVisible("#view-today")) && !(await p.isVisible("#view-points")), "the right password while held doesn't sign in");
  const secs = Number(held.match(/(\d+)/)[1]);
  await p.waitForTimeout(secs * 1000 + 300);
  await attempt(PASS);
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  check(true, "after the wait the right password signs in, to Today");
  check(errs.length === 0, "no page errors or native dialogs: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
