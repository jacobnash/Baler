// QA B9 in a real browser (tests/test_single_calcs_params.py): a fault whose override was cleared says on the
// fault history that it is being judged again, and after the next pass it is gone.
const { chromium } = require("playwright");
const BASE = process.env.BASE, PASS = process.env.PASS, SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

async function show(p) {  // the fault history over the test's day (not one of the select's own periods)
  const resp = p.waitForResponse((r) => r.url().includes("/faults?range=2026-06-01"), { timeout: T });
  await p.evaluate(() => {
    const sel = document.querySelector("#faults-range");
    if (![...sel.options].some((o) => o.value === "2026-06-01")) sel.add(new Option("2026-06-01", "2026-06-01"));
    sel.value = "2026-06-01";
    sel.dispatchEvent(new Event("change"));
  });
  await resp;
  await p.waitForTimeout(300);
}

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1400, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=alarms]");
  await p.waitForSelector("#faults-range", { timeout: T });
  await show(p);
  const row = p.locator("tr[data-fault='Zone too warm|S1.VAV2']");
  check(await row.count() === 1, "the fault is listed");
  const mark = row.locator(".rejudging");
  check(await mark.count() === 1 && (await mark.textContent()).includes("being judged again"), "it says it is being judged again");
  check((await mark.getAttribute("title")).includes("an override changed for 1 of its points"), "and why, on hover");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/fault-rejudging.png` });
  console.log("PASS1");  // the test runs the next pass, then sends a line
  await new Promise((res) => process.stdin.once("data", res));
  await show(p);
  check(await p.locator("tr[data-fault='Zone too warm|S1.VAV2']").count() === 0, "after the next pass it is gone");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
