// QA A2 in a real browser (tests/test_single_calcs_failed.py): a rule that could not judge part of the period
// says so on the fault page, before the faults, with "Judge again" for an admin; and the rule's line says how many
// spans it could not judge.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#rule-list .not-judged", { timeout: T });
  const badge = await p.textContent("#rule-list .not-judged");
  check(badge.includes("not judged: 1 span"), `the rule's line counts what it could not judge: "${badge}"`);
  await p.evaluate(() => {
    const sel = document.querySelector("#faults-range");
    sel.append(Object.assign(document.createElement("option"), { value: "2026-06-01..2026-06-02", textContent: "that day" }));
    sel.value = "2026-06-01..2026-06-02";
    sel.dispatchEvent(new Event("change"));
  });
  await p.waitForSelector("#faults-list p.not-judged", { timeout: T });
  const line = await p.textContent("#faults-list p.not-judged");
  check(line.includes("Touchy: not judged over 1 span (1 step)") && line.includes("ZeroDivisionError")
        && line.includes("unknown, not absent"), `the fault page says it, with the reason: "${line}"`);
  const first = await p.evaluate(() => document.querySelector("#faults-list").firstElementChild.classList.contains("not-judged"));
  check(first, "before the faults themselves");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/faults-not-judged.png` });
  const resp = p.waitForResponse((r) => r.url().includes("/judge-again") && r.request().method() === "POST", { timeout: T });
  await p.click("#faults-list p.not-judged button");
  check((await resp).status() === 200, "Judge again asks for it");
  await p.waitForSelector(".toast.done", { timeout: T });
  check((await p.textContent(".toast.done")).includes("Judged again on the next pass (1 span)"), "and says what it did");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
