// The account page, for every role (tests/test_single_ui_account.py): the name in the header opens it, and a
// password is changed there (#577).
const { chromium } = require("playwright");
const { BASE, PASS } = process.env, SHOTS = process.env.SHOTS || "";
const T = 60000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 860 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/account-${name}.png` }); };
  async function signIn(role, pw) {
    if (await p.isVisible("#logout")) await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("#login-form [name=email]", `${role}@example.com`);
    await p.fill("#login-form [name=password]", pw);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  }
  await p.goto(BASE + "/ui/", { timeout: T });
  for (const role of ["admin", "operator", "viewer"]) {
    await signIn(role, PASS);
    await p.click("#who");
    await p.waitForSelector("#password-title:has-text('Your account')", { timeout: T });
    await shot(role);
    const fill = async (now, next) => {
      await p.fill("#password-form [name=current]", now);
      await p.fill("#password-form [name=new]", next);
      await p.fill("#password-form [name=confirm]", next);
      await p.click("#password-submit:has-text('Change password')");
    };
    await fill("not my password", PASS + "-2");
    await p.waitForSelector("#password-msg:has-text('current password is wrong')", { timeout: T });
    await fill(PASS, PASS + "-2");
    await p.waitForSelector("#toast .toast:has-text('password is changed')", { timeout: T });
    await p.waitForFunction(() => !document.querySelector("#password-form").current.value, null, { timeout: T });
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
    await signIn(role, PASS + "-2");
    check(true, `${role} changes their password from the name in the header, stays signed in, and signs in with the new one`);
  }
  check(!errs.length, "no page errors: " + errs.join("; "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
