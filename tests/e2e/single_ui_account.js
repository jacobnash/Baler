// The account page, for every role (tests/test_single_ui_account.py): the name in the header opens it, and a
// password is changed there (#577). The message before sign-in (#552). The pages, in groups (#388).
const { chromium } = require("playwright");
const { BASE, PASS } = process.env, SHOTS = process.env.SHOTS || "";
const T = 60000;
const SETUP = { admin: "Setup jobs connectors tagging keys users audit system security console", operator: "Setup jobs connectors tagging", viewer: "Setup jobs tagging" };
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

  // the message before sign-in (#552): previewed as typed, shown to someone not signed in, and cleared
  const stranger = async () => {
    const q = await (await b.newContext({ viewport: { width: 390, height: 800 } })).newPage();
    await q.goto(BASE + "/ui/", { timeout: T, waitUntil: "networkidle" });
    const seen = await q.isVisible("#login-banner") ? await q.textContent("#login-banner") : "";
    if (SHOTS && seen) await q.screenshot({ path: `${SHOTS}/account-banner.png` });
    await q.close();
    return seen;
  };
  const words = "Authorized use only.\n<b>Activity is recorded.</b>";
  check(await stranger() === "", "no message before sign-in until an admin sets one");
  await signIn("admin", PASS);
  await p.click("a[data-tab=users]");
  await p.waitForSelector("#banner-preview:has-text('(no message)')", { timeout: T });
  await p.fill("#banner-form [name=text]", words);
  check(await p.textContent("#banner-preview") === words, "the message is previewed as it is typed");
  if (SHOTS) await p.locator("#banner-form").screenshot({ path: `${SHOTS}/account-banner-form.png` });
  await p.click("#banner-form button[type=submit]");
  await p.waitForSelector("#toast .toast:has-text('Message saved')", { timeout: T });
  check(await stranger() === words, "someone not signed in sees it, as plain text");
  await p.click("#banner-clear");
  await p.waitForSelector("#toast .toast:has-text('Message cleared')", { timeout: T });
  check(await stranger() === "", "and not once it is cleared");

  for (const role of ["admin", "operator", "viewer"]) {
    await signIn(role, PASS);
    // the pages in groups, a role's own only (#388); each of them opens
    const nav = await p.$$eval("#tabs [role=group]", (l) => l.map((g) => [g.getAttribute("aria-label"),
      ...[...g.querySelectorAll("a")].filter((a) => a.offsetParent).map((a) => a.dataset.tab)].join(" ")));
    check(JSON.stringify(nav) === JSON.stringify(["Every day today findings alarms inhand", "Look closer points energy dash calcs", SETUP[role]]),
      `${role} sees the pages it can use, grouped: ${nav.join(" | ")}`);
    for (const tab of nav.flatMap((g) => g.split(" ")).filter((x) => /^[a-z]+$/.test(x) && !["day", "closer"].includes(x))) {
      await p.click(`a[data-tab=${tab}]`);
      await p.waitForSelector(`#view-${tab}:not([hidden])`, { timeout: T });
    }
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
