// A chart is drawn in its site's time zone and says which (tests/test_single_ui_browser.py, #473): sites in Boston
// and Chicago, an install in UTC, a browser in Tokyo. Each point's reading is its site's own hour of the day, so the
// value under a time on the axis tells whose clock the axis is on. Before, every axis was UTC and named no zone.
const { chromium } = require("playwright");
const { BASE, PASS, SHOTS, FINDING, DASH } = process.env;

let failed = 0;
function check(cond, what) { if (!cond) failed++; console.log(cond ? "ok" : "FAILED", what); }
const T = { timeout: 60000 };

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ timezoneId: "Asia/Tokyo", locale: "en-US", viewport: { width: 1280, height: 1000 } });
  await ctx.addInitScript(() => {  // what each chart writes on its canvas, and where
    const P = CanvasRenderingContext2D.prototype, { fillText, clearRect } = P;
    P.clearRect = function (...a) { this.canvas.texts = []; return clearRect.apply(this, a); };
    P.fillText = function (s, x, y) { (this.canvas.texts ||= []).push([s, x, y]); return fillText.call(this, s, x, y); };
  });
  const p = await ctx.newPage();
  const errs = [];
  p.on("pageerror", (e) => errs.push("pageerror " + e));
  await p.goto(BASE + "/");
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])");

  const ticks = (sel) => p.evaluate((s) => (document.querySelector(s + " canvas.base")?.texts || [])
    .filter(([t]) => /^(\d\d:\d\d|[A-Z][a-z]{2} \d+)$/.test(t)).map(([t, x]) => [t, x]), sel);
  const zone = (sel) => p.evaluate((s) => document.querySelector(s + " .chart-zone")?.textContent || "", sel);
  const under = async (sel, x) => {  // the hover box at x on a chart
    await p.locator(sel).scrollIntoViewIfNeeded();
    const box = await p.locator(sel).boundingBox();
    await p.mouse.move(box.x + x, box.y + 40);
    return p.evaluate(() => document.querySelector("#tip").innerText);
  };
  const shot = async (name) => {
    if (!SHOTS) return;
    for (const colorScheme of ["light", "dark"]) {
      await p.emulateMedia({ colorScheme });
      await p.evaluate(() => window.dispatchEvent(new HashChangeEvent("hashchange")));  // the page drawn again in it
      await p.waitForTimeout(2500);
      await p.screenshot({ path: `${SHOTS}/${name}-${colorScheme}.png` });
    }
    await p.emulateMedia({ colorScheme: "light" });
  };
  // the reading at the axis's noon is its site's hour then
  const noon = async (sel, want, name, what) => {
    const at = (await ticks(sel)).filter(([t]) => t === "12:00").pop();
    const tip = at ? await under(sel, at[1]) : "";
    check(new RegExp(` 12:00 ${name}`).test(tip) && want.every((w) => tip.includes(w)), `${what}: under 12:00 on the axis: ${tip.replace(/\s+/g, " ")}`);
  };

  // Points: one Boston point, yesterday
  await p.click("a[data-tab=points]");
  const pick = async (site, point) => {
    if (!(await p.locator(`#tree .node.point:has-text("${point}")`).count())) {
      await p.click(`#tree .node:has-text("${site}")`);
      await p.click(`#tree .node:has-text("${site[0]}-AHU")`);
    }
    await p.click(`#tree .node.point:has-text("${point}")`);
  };
  const loaded = () => p.waitForFunction(() => /samples/.test(document.querySelector("#chart-msg").textContent), null, T);
  await pick("Boston", "Boston hour");
  await p.click('#range-bar [data-range="yesterday"]');
  await loaded();
  const day = await ticks("#chart");
  check(/^times in E[SD]T$/.test(await zone("#chart")), "Points, one site: the axis names its zone: " + (await zone("#chart")));
  check(/^[A-Z][a-z]{2} \d+$/.test(day[0][0]) && Math.abs(day[0][1] - 50.5) < 2, "Points, yesterday starts at the site's midnight: " + JSON.stringify(day[0]));
  await noon("#chart", ["Boston hour: 12"], "E[SD]T", "Points, one site");
  if (SHOTS) for (const colorScheme of ["light", "dark"]) {
    await p.emulateMedia({ colorScheme });
    await p.click('#range-bar [data-range="yesterday"]');
    await p.waitForTimeout(800);
    await p.screenshot({ path: `${SHOTS}/points-${colorScheme}.png` });
  }
  await p.emulateMedia({ colorScheme: "light" });

  // Points: Boston and Chicago on one chart: the install's zone, said
  await p.locator('#tree li:has(> .node.point:has-text("Boston hour")) input, #tree .node.point:has-text("Boston hour") input').first().check();
  await pick("Chicago", "Chicago hour");
  await p.waitForFunction(() => document.querySelectorAll("#chart-legend > span").length === 2, null, T);
  await loaded();
  const [bos, chi] = process.env.HOURS_AT_UTC_NOON.split(",");
  check((await zone("#chart")) === "times in UTC", "Points, two zones: the install's, named: " + (await zone("#chart")));
  await noon("#chart", [`Boston hour: ${bos} `, `Chicago hour: ${chi} `], "UTC", "Points, two zones");
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/points-two-zones.png` });

  // a finding's evidence: the chart on the same clock as the words beside it
  await p.goto(`${BASE}/ui/#findings/${FINDING}`);
  await p.waitForSelector("#finding-chart canvas", T);
  check(/Window: .* E[SD]T to .* E[SD]T/.test(await p.textContent("#finding-evidence")), "Finding: its words are in the site's zone");
  check(/^times in E[SD]T$/.test(await zone("#finding-chart")), "Finding: so is its chart, which says so: " + (await zone("#finding-chart")));
  await noon("#finding-chart", ["Boston hour (flagged): 12"], "E[SD]T", "Finding");
  await p.locator("#finding-chart").scrollIntoViewIfNeeded();
  await shot("finding");

  // a dashboard: a tile of one site's points, and one over both sites
  await p.goto(`${BASE}/ui/#dash/${DASH}`);
  await p.waitForSelector("#tile-chart-1 canvas", T);
  check(/^times in E[SD]T$/.test(await zone("#tile-chart-0")), "Dashboard, one site's tile: its zone, named: " + (await zone("#tile-chart-0")));
  await noon("#tile-chart-0", [": 12"], "E[SD]T", "Dashboard, one site's tile");
  check((await zone("#tile-chart-1")) === "times in UTC", "Dashboard, both sites' tile: the install's, named: " + (await zone("#tile-chart-1")));
  await noon("#tile-chart-1", [`Boston: ${bos}`, `Chicago: ${chi}`], "UTC", "Dashboard, both sites' tile");
  await shot("dashboard");

  // Explain: its words and its chart on the target's clock
  await p.goto(`${BASE}/ui/#calcs/explain?calc=${process.env.CALC}&target=urn:equip:haystack:site:boston.ahu&at=${process.env.AT}`);
  await p.waitForSelector("#explain-chart canvas", T);
  check(/^times in E[SD]T$/.test(await zone("#explain-chart")), "Explain: its chart's zone, named: " + (await zone("#explain-chart")));
  check(new RegExp(`Result at \\S+ 0?${bos}:00 E[SD]T: ${bos}`).test(await p.textContent("#explain-result")), "Explain: its words too: " + (await p.textContent("#explain-result")));

  // Energy: a day is each site's own; one site's chart names its zone
  await p.click("a[data-tab=energy]");
  await p.waitForSelector("#en-sites option:nth-child(2)", { state: "attached", ...T });
  const energy = async (sites) => {
    await p.selectOption("#en-range", "pastWeek");
    await p.selectOption("#en-sites", sites.map((label) => ({ label })));
    await Promise.all([p.waitForResponse((r) => r.url().includes("/energy?range=pastWeek")), p.click("#en-show")]);
    await p.waitForFunction(() => document.querySelector("#en-msg").textContent !== "loading…", null, T);
    return zone("#en-chart");
  };
  const both = await energy([]), one = await energy(["Boston"]);
  check(both === "each site's local days", "Energy, two zones: " + both);
  check(/^times in E[SD]T$/.test(one), "Energy, one site: " + one);

  await p.goto(`${BASE}/ui/#dash/${DASH}`);
  await p.waitForSelector("#tile-chart-1 canvas", T);
  // the days the clocks change: every tick on the hour of the site's clock, both names said; and contrast, both themes
  const days = await p.evaluate(() => [["2026-03-08T05:00Z", "2026-03-09T04:00Z"], ["2026-11-01T04:00Z", "2026-11-02T05:00Z"],
    ["2026-10-30T04:00Z", "2026-11-04T05:00Z"]].map(([x, y]) => {
    const el = document.createElement("div");
    el.className = "chart"; el.style.width = "900px"; document.body.append(el);
    const start = Date.parse(x), end = Date.parse(y);
    BalerChart.draw(el, [{ name: "x", t: Float64Array.of(start, end), v: Float64Array.of(1, 2) }], { start, end, zone: "America/New_York" });
    const out = [el.querySelector(".chart-zone")?.textContent, el.querySelector("canvas.base").texts.map((t) => t[0]).filter((t) => /:|[A-Z][a-z]{2} \d/.test(t)).join(" ")];
    el.remove();
    return out;
  }));
  const hours = "03:00 06:00 09:00 12:00 15:00 18:00 21:00";
  check(days[0].join("|") === `times in EST/EDT|Mar 8 ${hours} Mar 9`, "the 23-hour day: " + days[0].join("|"));
  check(days[1].join("|") === `times in EDT/EST|Nov 1 ${hours} Nov 2`, "the 25-hour day: " + days[1].join("|"));
  check(days[2].join("|") === "times in EDT/EST|Oct 30 Oct 31 Nov 1 Nov 2 Nov 3 Nov 4", "days across the change: " + days[2].join("|"));
  for (const colorScheme of ["light", "dark"]) {
    await p.emulateMedia({ colorScheme });
    const ratio = await p.evaluate(() => {
      const lum = (c) => c.match(/[\d.]+/g).slice(0, 3).map((x) => x / 255).map((x) => (x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4))
        .reduce((a, x, i) => a + x * [0.2126, 0.7152, 0.0722][i], 0);
      const z = document.querySelector("#tile-chart-0 .chart-zone");
      if (!z) return 0;
      let bg = z;
      while (/^rgba\(.*, 0\)$/.test(getComputedStyle(bg).backgroundColor) && bg.parentElement) bg = bg.parentElement;
      const [a, c] = [lum(getComputedStyle(z).color), lum(getComputedStyle(bg).backgroundColor)].sort((x, y) => y - x);
      return (a + 0.05) / (c + 0.05);
    });
    check(ratio >= 4.5, `the zone's words read on a ${colorScheme} page: contrast ${ratio.toFixed(1)}`);
  }

  check(errs.length === 0, "no page errors: " + errs.join("; "));
  await b.close();
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
