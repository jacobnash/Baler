// The Connectors page in a real browser (tests/test_single_connectors.py): an admin turns BACnet on
// for the loopback interface, finds Windrow's mock device, picks two points (one by COV), sees the
// connection's health and last value, and maps the equipment onto a site with a template; an
// operator sees the same list without the admin's controls; a viewer has no Connectors tab.
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const SHOTS = process.env.SHOTS || "";
const PASS = process.env.PASS;
const DEV = process.env.DEV;  // the mock device, 127.0.0.1:port
const WPORT = process.env.WPORT;  // Windrow's own BACnet port
const T = 60000;

function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 1000 }, deviceScaleFactor: 1 });
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  p.on("console", (m) => { if (m.type() === "error") { errs.push(m.text()); console.log("console error:", m.text()); } });
  p.on("dialog", (d) => { errs.push(`native ${d.type()}: ${d.message()}`); d.dismiss().catch(() => {}); });
  const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/connectors-${name}.png`, fullPage: true }); };
  async function login(email) {
    await p.goto(BASE + "/ui/");
    // the page decides from /auth/me whether someone is logged in: wait for it to show one or the other
    await p.waitForSelector("#logout:not([hidden]), #view-login:not([hidden])", { timeout: T });
    if (await p.isVisible("#logout")) await p.click("#logout");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", email);
    await p.fill("[name=password]", PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
    await p.click("a[data-tab=points]");
    await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  }
  const connectors = async () => { await p.goto(BASE + "/ui/#points"); await p.click("#tabs a[data-tab=connectors]");
    await p.waitForSelector("#bacnet-state", { timeout: T }); };

  await login("admin@example.com");
  await connectors();
  check((await p.textContent("#bacnet-state")).startsWith("Off"), "BACnet is off until an admin picks the network");
  await p.selectOption("#bacnet-form [name=iface]", "127.0.0.1/8");
  await p.fill("#bacnet-form [name=port]", WPORT);
  await p.fill("#bacnet-form [name=site]", "site-a");
  await p.click("#bacnet-form button[type=submit]");
  // waits on conditions with generous deadlines: under the full suite's load the same steps are slower
  const until = (ms) => { const end = Date.now() + ms; return () => Date.now() < end; };
  for (const more = until(150000); more() && !(await p.textContent("#bacnet-state")).includes("running since");) {
    await p.waitForTimeout(1000); await connectors();
  }
  check((await p.textContent("#bacnet-state")).includes("running since") && (await p.textContent("#bacnet-state")).includes("site site-a"),
    "Windrow is running, started by Baler, on 127.0.0.1/8 for site-a");
  await p.waitForSelector("#discover-card:not([hidden])", { timeout: T });

  await p.check("#discover-form [name=how][value=one]");
  await p.fill("#discover-form [name=address]", DEV);
  await p.click("#discover-form button[type=submit]");
  await p.waitForSelector("#devices tr.device", { timeout: T });
  check((await p.textContent("#devices")).includes("3456"), "discovery finds the mock device 3456");
  await p.click("#devices tr.device .learn");
  await p.waitForSelector("#objects tr.obj", { timeout: T });
  const objs = await p.$$eval("#objects tr.obj", (rows) => rows.map((r) => [...r.children].map((td) => td.textContent)));
  const zat = objs.findIndex((r) => r[1] === "Zone Air Temp");
  check(zat >= 0 && /fahrenheit/i.test(objs[zat][4]), `objects come with names and units [${objs.map((r) => r[1] + " " + r[4]).join("; ")}]`);
  // #492: what receiving alarms does is on the page beside the box, and it can't be ticked while commands are off
  await p.waitForSelector("#learn-alarms-note", { timeout: T });
  check((await p.textContent("#learn-alarms-note")).includes("This changes the controller") && await p.locator("#learn-form [name=alarms]").isDisabled()
    && await p.locator("#learn-alarms #ctl-enable").count() === 1, "receiving alarms says it changes the controller, and waits for commands to be turned on");
  await shot("objects");
  // trend the two analog values: Zone Air Temp by COV, the setpoint polled
  const rows = p.locator("#objects tr.obj");
  for (let i = 0; i < objs.length; i++) {
    const want = ["Zone Air Temp", "Zone Temp Setpoint"].includes(objs[i][1]);
    await rows.nth(i).locator("[name=pick]").setChecked(want);
  }
  await p.selectOption(`#learn-form [name=how${zat}]`, "cov");
  await p.fill("#learn-form [name=equip]", "AHU 9");
  await p.fill("#learn-form [name=poll]", "60");
  // #541: what the choice adds, before it is made: the setpoint's read once a minute, what commands it once a minute, and
  // the change-of-value point's renewals (0.4) and check reads (0.2)
  const load = await p.textContent("#learn-load");
  check(/^About 2\.6 messages a minute to this device, plus one for each change of 1 point/.test(load), `the form says how many messages a minute the choice would send [${load}]`);
  await p.click("#learn-form button[type=submit]");
  await p.waitForSelector("#connections tr.conn", { timeout: T });
  // #488: the row says when the first reading is due, and changes by itself when it arrives (the page is not reopened)
  let cells = await p.$$eval("#connections tr.conn td", (tds) => tds.map((td) => td.textContent));
  check(cells[3] === "waiting: first reading due within 60 s", `a new connection says when its first reading is due [${cells[3]}]`);
  await shot("waiting");
  await p.waitForFunction(() => { const c = document.querySelectorAll("#connections tr.conn td"); return c[3].textContent === "ok" && /s ago/.test(c[4].textContent); },
    null, { timeout: 120000 });
  cells = await p.$$eval("#connections tr.conn td", (tds) => tds.map((td) => td.textContent));
  const row = await p.textContent("#connections tr.conn");
  check(cells[3] === "ok" && /s ago/.test(cells[4]) && cells[2] === "2",
    `the connection shows its 2 points, health and when it last had a value [${cells.join(" | ")}]`);
  check(row.includes("not on a site"), "until it's mapped, the equipment is on no site");
  await shot("connection");
  // #541: a limit is set on the page, and passing it is a warning there
  await p.fill("#load-networks [name=limit]", "2");
  await p.click("#load-networks button");
  await p.waitForSelector("#load-networks tr.over", { timeout: T });
  await p.waitForFunction(() => /^Measured: [\d.]+ messages/.test(document.querySelector("#load-measured").textContent) || (document.querySelector("a[data-tab=points]").click(),
    document.querySelector("a[data-tab=connectors]").click(), false), null, { timeout: 60000, polling: 5000 });
  check(/2\.6/.test(await p.textContent("#load-networks tr.over")), `traffic over the limit is a warning, beside what was measured [${await p.textContent("#load-measured")}]`);
  await p.locator("#load-card").scrollIntoViewIfNeeded();
  await shot("traffic");

  // #542: how the running connection's points are read, filtered and set together, without making it again
  const connId = () => p.getAttribute("#connections tr.conn", "data-conn");
  const wasId = await connId();
  await p.click("#connections tr.conn .reading");
  await p.fill(".reading-form [name=filter]", "setpoint");
  await p.click(".reading-form .all");
  await p.fill(".reading-form [name=filter]", "");
  await p.fill(".reading-form [name=every]", "30");
  await p.fill(".reading-form [name=change]", "0.5");
  await p.fill(".reading-form [name=gap]", "10");
  await p.click(".reading-form .set");
  const now = await p.$$eval(".reading-form tr.pt", (rs) => rs.map((r) => r.querySelector(".now").textContent));
  check(now.join("|") === "change of value|every 30 s, change of 0.5 or more, at most one every 10 s (now every 60 s)", `only the ticked point is set, beside what it is now [${now.join(" | ")}]`);
  await shot("reading");
  await p.click(".reading-form [type=submit]");
  await p.waitForSelector(".reading-form", { state: "detached", timeout: T });
  await p.click("#connections tr.conn .reading");
  const kept = await p.$$eval(".reading-form tr.pt", (rs) => rs.map((r) => r.querySelector(".now").textContent));
  check(kept[1] === "every 30 s, change of 0.5 or more, at most one every 10 s" && (await connId()) === wasId, `the same connection reads with the new settings [${kept.join(" | ")}]`);
  await p.click("#connections tr.conn .reading");
  // a point that fell back from change of value says so (the driver's word for it is given to the page here)
  await p.route("**/connectors", async (route) => { const res = await route.fetch(); await route.fulfill({ response: res, json: { ...(await res.json()), cov_polled: { "analog-value,1": "refused" } } }); });
  await p.click("#tabs a[data-tab=points]"); await p.click("#tabs a[data-tab=connectors]");
  await p.waitForSelector(".cov-polled", { timeout: T });
  check(/^Zone Air Temp: its controller doesn't send its changes, so it is polled every 60 s$/.test(await p.textContent(".cov-polled")), "a point that fell back to polling says so");
  await shot("cov-fallback");
  await p.unroute("**/connectors");

  // #490: the device's objects again: each with the setting in use, and the form says it makes a new connection
  await p.click("#devices tr.device .learn");
  await p.waitForSelector("#learn-card:not([hidden]) #learn-in-use", { timeout: T });
  const used = await p.$$eval("#objects tr.obj", (rows) => Object.fromEntries(rows.map((r) => [r.children[1].textContent,
    [r.querySelector(".in-use").textContent, r.querySelector("[name=pick]").checked]])));
  check(used["Zone Air Temp"][0] === "COV, in ahu-9" && used["Zone Temp Setpoint"][0] === "polled every 30 s, in ahu-9"
    && used["Fan Status"][0] === "not read" && !used["Zone Air Temp"][1], `the object list shows the setting in use for each point [${JSON.stringify(used)}]`);
  check((await p.textContent("#learn-form")).includes("Make a new connection") && (await p.textContent("#learn-in-use")).includes("already read as ahu-9"),
    "the form says it makes a new connection and leaves the current one alone");
  await shot("objects-in-use");

  await p.click("#connections tr.conn .map");
  await p.selectOption(".map-form [name=site]", { label: "HQ" });
  await p.fill(".map-form [name=dis]", "AHU-9");
  const tpl = await p.$$eval(".map-form [name=template] option", (o) => o.map((x) => [x.value, x.textContent]));
  const ahu = tpl.find(([, t]) => /AHU|air handler/i.test(t));
  check(!!ahu, "the equipment templates are offered: " + tpl.map(([, t]) => t).join(", "));
  await p.selectOption(".map-form [name=template]", ahu[0]);
  await p.click(".map-form button[type=submit]");
  await p.waitForFunction(() => { const r = document.querySelector("#connections tr.conn"); return r && r.textContent.includes("AHU-9") && r.textContent.includes("HQ"); }, null, { timeout: T });
  check(true, "mapped: AHU-9 on site HQ, with the AHU template's tags");
  await shot("mapped");

  // receiving the controller's alarms is on the row; with commands off (as on an install from before it followed the
  // switch: the page is told so here) it is a warning, with a way out that asks why
  // #620: one that doesn't receive them can be started from its row, once commands are on, saying why
  check(/doesn't receive alarms.*needs commands to be on/.test(await p.textContent("#connections .alarms-off")) && !(await p.locator(".alarms-start").count()),
    "with commands off, the row says that receiving alarms needs them on");
  await p.evaluate(async () => {
    const call = (m, path, body) => fetch(path, { method: m, body: JSON.stringify(body), headers: { "Content-Type": "application/json", Authorization: "Bearer " + localStorage.getItem("baler.token") } });
    await call("POST", "/writes/sites", { site: "site-a", enabled: true, reason: "signed off" });
  });
  await p.click("#tabs a[data-tab=points]");
  await p.click("#tabs a[data-tab=connectors]");
  const patched = [];
  p.on("request", (r) => { if (r.method() === "PATCH") patched.push(r.postData()); });
  await p.click(".alarms-start", { timeout: T });
  check((await p.textContent("#ui-dialog")).includes("This changes the controller"), "Receive alarms says it changes the controller, and asks why");
  await shot("alarms-start");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#toast .toast:has-text('Say why')", { timeout: T });
  check(!patched.length, "with no reason nothing is sent");
  await p.click(".alarms-start");
  await p.fill("#ui-dialog [data-field=reason]", "alarms wanted");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#connections .alarms-on", { timeout: T });
  check(patched.length === 1 && JSON.parse(patched[0]).reason === "alarms wanted" && !(await p.locator(".alarms-start").count()), "with one, the row says it receives alarms");
  const again = async () => { await p.click("#tabs a[data-tab=points]"); await p.click("#tabs a[data-tab=connectors]"); await p.waitForSelector("#connections tr.conn .alarms-on", { timeout: T }); };
  await again();
  check((await p.textContent("#connections .alarms-on")) === "receives alarms" && !(await p.locator(".alarms-stop").count()), "a connection that receives its controller's alarms says so");
  await p.route("**/connectors", async (route) => {
    const res = await route.fetch(), st = await res.json();
    await route.fulfill({ response: res, json: { ...st, commands: { ...st.commands, enabled: false } } });
  });
  await p.click("#tabs a[data-tab=points]");
  await p.click("#tabs a[data-tab=connectors]");
  await p.waitForSelector(".alarms-stop", { timeout: T });
  check((await p.textContent("#connections .alarms-on")).includes("though commands are off"), "with commands off that is a warning on the row");
  await shot("alarms-warning");
  await p.click(".alarms-stop");
  await p.fill("#ui-dialog [data-field=reason]", "commands are off here");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => document.querySelector("#connections tr.conn") && !document.querySelector("#connections .alarms-on"), null, { timeout: T });
  check(true, "an admin stops it there, saying why");
  await p.unroute("**/connectors");

  // #543: each site says whether it is read-only, prints what is contacted there, and is made read-only as a whole
  await p.click("#tabs a[data-tab=points]"); await p.click("#tabs a[data-tab=connectors]");
  await p.waitForSelector("#sites-state tr[data-site=HQ]", { timeout: T });
  check(/Commands on.*signed off/.test(await p.textContent("#sites-state tr[data-site=HQ]")), "the site says commands are on, since when, by whom and why");
  await p.evaluate(() => { window.print = () => { window.printed = document.querySelector("#print-only").textContent; }; });
  await p.click("#sites-state tr[data-site=HQ] .make-read-only");
  await p.fill("#ui-dialog [data-field=reason]", "handed over to the owner");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => /Read-only.*handed over/.test(document.querySelector("#sites-state tr[data-site=HQ]").textContent), null, { timeout: T });
  check(!(await p.locator("#sites-state .make-read-only").count()), "an admin makes the whole site read-only, with a reason");
  await p.click("#sites-state tr[data-site=HQ] .statement");
  await p.waitForSelector("#statement .st-devices", { timeout: T });
  await shot("statement");
  await p.click("#ui-dialog-ok");
  await p.waitForFunction(() => window.printed, null, { timeout: T });
  const page = await p.evaluate(() => window.printed);
  check(/Read-only: since/.test(page) && /BACnet device 3456/.test(page) && page.includes(DEV) && /commands turned off/.test(page) && /commands turned on/.test(page),
    `the printed page has the write state, the device and its address, and the changes [${page.slice(0, 160)}]`);

  // the points arrive in the tree under the site, named and with units
  await p.click("#tabs a[data-tab=points]");
  await p.fill("#search", "temp and sensor");
  await p.press("#search", "Enter");
  const node = p.locator("#tree .node", { has: p.locator(".nm", { hasText: /^Zone Air Temp/ }) }).first();
  await node.waitFor({ timeout: T });
  await node.click();
  await p.waitForFunction(() => { const m = document.querySelector("main").textContent; return m.includes("°F") && m.includes("AHU-9"); },
    null, { timeout: T }).catch(() => {});
  const panel = await p.textContent("main");
  check(panel.includes("°F") && panel.includes("AHU-9"), "the point reads in °F, on equipment AHU-9");

  // #539: a points list makes the points first; the controller's objects are then matched to them, and what isn't matched is listed
  await connectors();
  await p.setInputFiles("#points-list-form [name=file]", { name: "points.csv", mimeType: "text/csv", buffer: Buffer.from(
    "equip,point,function,kind,unit,object,tags\nAHU 20,Zone Temp,sensor,Number,°F,AV1,zone air temp\nAHU 20,Fan Status,sensor,Bool,,,fan run\nAHU 20,Return Temp,sensor,Number,°F,AI99,\nAHU 20,Bad,,Number,°F,,\n") });
  await p.selectOption("#points-list-form [name=site]", { label: "HQ" });
  await p.click("#points-list-form [type=submit]");
  await p.waitForSelector("#points-list-go", { timeout: T });
  check(/row 5, AHU 20 Bad: function is exactly one/.test(await p.textContent("#points-list-out")), "the preview names the row it can't use and why");
  await shot("points-list");
  await p.click("#points-list-go");
  await p.waitForSelector("#points-list-waiting .waiting", { timeout: T });
  await p.waitForSelector("#discover-form", { timeout: T });
  if (!(await p.locator("#devices tr.device .learn").count())) throw new Error("the device found above is gone from the page");
  await p.click("#devices tr.device .learn");
  await p.waitForSelector("#learn-form [name=plan]", { timeout: T });
  await p.selectOption("#learn-form [name=plan]", { index: 1 });
  await p.waitForSelector("#plan-out .plan-match", { timeout: T });
  const matched = await p.textContent("#plan-out");
  check(/2 of 3 listed points matched/.test(matched) && /the controller has no analog-input,99/.test(matched), `the controller's objects are matched to the listed points [${matched}]`);
  await shot("points-list-match");
  await p.fill("#learn-form [name=poll]", "2");
  await p.click("#learn-form button[type=submit]");
  for (const more = until(90000); more() && !/2 connected, 1 not connected yet/.test(await p.textContent("#points-list-waiting"));) { await p.waitForTimeout(3000); await connectors(); await p.waitForSelector("#points-list-waiting p"); }
  const left = await p.textContent("#points-list-waiting");
  check(/3 points made from a list: 2 connected, 1 not connected yet/.test(left) && /Return Temp/.test(left), `the listed point no object matched is still listed [${left}]`);

  await login("op@example.com");
  await connectors();
  await p.waitForSelector("#connections tr.conn", { timeout: T });
  check(!(await p.locator("#bacnet-form").count()) && await p.locator("#discover-card").isHidden()
    && await p.locator("#connections tr.conn").count() === 2 && !(await p.locator("#connections .del").count()),
  "an operator sees the connections and their health, without the admin's controls");
  await p.waitForSelector("#conn-audit:not([hidden]) #conn-audit-rows tr", { timeout: T });
  const audit = await p.$$eval("#conn-audit-rows tr", (rows) => rows.slice(1).map((r) => [...r.children].map((td) => td.textContent)));
  check(audit.some((r) => r[1] === "admin@example.com" && r[2] === "BACnet settings" && r[4] === "done")
    && audit.some((r) => r[2] === "trend fbf/site-a/ahu-9" && r[3] === "HQ, AHU-9" && r[4] === "done")
    && audit.some((r) => r[2] === "put equipment on a site" && r[3] === "HQ, AHU-9"),
  `the operator sees who changed the connectors [${audit.slice(0, 4).map((r) => r.join(" / ")).join("; ")}]`);
  await shot("audit");
  await login("viewer@example.com");
  check(await p.locator("#tabs a[data-tab=connectors]").isHidden(), "a viewer has no Connectors tab");

  check(!errs.length, "no page errors: " + errs.join(" | "));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
