// #571: where a rule is written, the functions a rule can use are there, each with what it does and an example;
// searching "running" finds it, and the Console's reference finds it too.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1100 } });
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-functions details[data-name=sib]", { timeout: T, state: "attached" });
  await p.click("#rule-functions > summary");
  await p.fill("#rule-functions input[type=search]", "running");
  const names = await p.$$eval("#rule-functions details[data-name]", (els) => els.map((e) => e.dataset.name));
  check(names.includes("running") && !names.includes("sib"), `searching running in the rule form finds it: ${names}`);
  await p.click("#rule-functions details[data-name=running] summary");
  const text = await p.textContent("#rule-functions details[data-name=running]");
  check(/run status/.test(text) && /running\('/.test(text), "it says what it does and shows an example");
  await p.click("#rule-functions details[data-name=running] pre");
  const code = await p.inputValue("#rule-form [name=code]");
  check(code.includes("running("), `the example goes into the rule's code: ${code}`);
  await p.click("a[data-tab=console]");
  await p.waitForSelector("#ref-list details[data-name=occupied]", { timeout: T, state: "attached" });
  await p.fill("#ref-find", "running");
  check(await p.$("#ref-list details[data-name=running]") !== null, "the Console's reference finds running too");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/rule-functions.png` });
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
