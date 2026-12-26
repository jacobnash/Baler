// The console asks for a reason when a run changes stored readings (tests/test_single_history_writers.py): an admin
// runs derive_once, then runs it again with another value at the same time. That restates a stored reading, which an
// admin does with a reason (history._apply refuses it without one). The console asks for the reason, runs the code
// again with it, and the correction is audited with that reason.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const PASS = process.env.PASS;
const SHOTS = process.env.SHOTS || "";
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/console-${name}.png`, fullPage: true }); };
  await p.goto(BASE + "/");
  await p.waitForSelector("#view-login:not([hidden]), #logout:not([hidden])", { timeout: T });
  if (await p.isVisible("#view-login")) {
    await p.fill("[name=email]", "admin@example.com");
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
  }
  await p.waitForSelector("#logout:not([hidden])", { timeout: T });
  await p.goto(BASE + "/#console");
  await p.waitForSelector("#view-console:not([hidden]) #code", { timeout: T });
  const snap = (v) => `pid = derive_once('reason probe', pd.Series([1.0, ${v}], index=pd.to_datetime(` +
    `['2026-01-01T00:00:00Z', '2026-01-01T00:15:00Z'])), unit='kWh')\npid`;
  const run = async (code) => {
    await p.fill("#code", code);
    await p.click("#run");
    await p.waitForFunction(() => !document.querySelector("#run").disabled && !/running/.test(document.querySelector("#run-info").textContent), null, { timeout: T });
  };
  await run(snap(2.0));
  check((await p.textContent("#run-info")).startsWith("ok"), `the first snapshot is written: "${await p.textContent("#run-info")}"`);
  await run(snap(3.0));
  await p.waitForSelector("#run-reason-ask", { timeout: T });
  const asked = await p.textContent("#run-reason-ask");
  check(/readings already stored/.test(asked) && await p.isVisible("#run-reason"), `a restatement asks for the reason: "${asked.slice(0, 120)}"`);
  await shot("asks");
  await p.fill("#run-reason", "the snapshot was taken before the meter was fixed");
  await p.click("#run-reason-go");
  await p.waitForFunction(() => /^ok/.test(document.querySelector("#run-info").textContent), null, { timeout: T });
  check(!(await p.$("#run-reason-ask")), "run again with the reason: ok, and no longer asking");
  await shot("done");
  const changes = await p.evaluate(async () => {
    const tok = localStorage.getItem("baler.token");
    const r = await fetch("/auth/changes", { headers: { Authorization: `Bearer ${tok}` } });
    return r.json();
  });
  const got = changes.filter((c) => c.event === "reading corrected");
  check(got.length === 1 && got[0].after.reason === "the snapshot was taken before the meter was fixed" && got[0].after.value === 3,
    `the correction is audited with the reason: ${JSON.stringify(got)}`);
  check(!errs.length, `no page errors: ${errs.join("; ")}`);
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
