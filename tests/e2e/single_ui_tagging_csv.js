// The site as a CSV file and back, from the page: export it, edit the file as a spreadsheet would (tags, a unit,
// a point onto another equip, a new ref column, one bad unit, one unknown column), import it, check the preview
// (cells changed, what isn't applied and why), apply it as one change set.
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");
const BASE = process.env.BASE, PASS = process.env.PASS, TMP = process.env.TMP_DIR;
const T = 30000;
function check(cond, what) { if (!cond) throw new Error("check failed: " + what); console.log("ok", what); }

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ acceptDownloads: true, viewport: { width: 1400, height: 1100 } });
  const p = await ctx.newPage();
  const errs = [];
  p.on("pageerror", (e) => errs.push(String(e)));
  p.on("dialog", (d) => { errs.push("native dialog: " + d.message()); d.dismiss(); });
  await p.goto(BASE + "/ui/");
  await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
  await p.fill("[name=email]", "admin@example.com");
  await p.fill("[name=password]", PASS);
  await p.click("#login-submit");
  await p.waitForSelector("#view-today:not([hidden])", { timeout: T });  // a sign-in lands on Today
  await p.click("a[data-tab=points]");
  await p.waitForSelector("#view-points:not([hidden])", { timeout: T });
  await p.click("a[data-tab=tagging]");
  await p.waitForSelector("#tag-equip-table", { timeout: T });

  // export
  const [dl] = await Promise.all([p.waitForEvent("download", { timeout: T }), p.click("#tag-csv-export")]);
  check(dl.suggestedFilename() === "tagging-site.csv", "the export downloads tagging-site.csv");
  const text = fs.readFileSync(await dl.path(), "utf8");
  const lines = text.trim().split("\n").map((l) => l.split(","));
  const head = lines[0];
  check(head.join(",") === "type,id,name,equip,markers,unit,kind,path,values,location,manufacturer,model,serialNumber", `the header: ${head.join(",")}`);
  const col = (n) => head.indexOf(n);
  const row = (name) => lines.find((l) => l[col("name")] === name);

  // edit it, as in a spreadsheet
  head.push("ahuRef", "notes");
  lines.slice(1).forEach((l) => l.push("", ""));
  row("VAV-1 ZNT")[col("markers")] = "zone air temp sensor";
  row("VAV-1 ZNT")[col("unit")] = "°F";
  row("VAV-2 ZNT")[col("markers")] = "discharge air temp sensor";
  row("VAV-3 ZNT")[col("equip")] = "vav-2";
  row("VAV-2 DMPR")[col("unit")] = "furlongs";
  row("VAV-1")[col("ahuRef")] = "AHU-1";
  row("VAV-2")[col("ahuRef")] = "ahu-1";
  row("misc OAT")[col("notes")] = "outside";
  const file = path.join(TMP, "tagging-site-edited.csv");
  fs.writeFileSync(file, lines.map((l) => l.join(",")).join("\n") + "\n");

  // import: preview, then apply
  await p.setInputFiles("#tag-csv-import", file);
  await p.waitForSelector("#ui-dialog .op-summary", { timeout: T });
  const s = await p.textContent("#ui-dialog .op-summary");
  check(s.includes("6 cell(s) changed"), `the preview counts the cells changed: ${s}`);
  check(s.includes("Columns not read: notes"), "the unknown column is reported");
  check(s.includes('unit "furlongs": not a Haystack unit'), "the bad unit is reported, with its row");
  check((await p.$$eval("#ui-dialog .op-preview tbody tr", (r) => r.length)) === 5, "the preview lists the five changes");
  await p.click("#ui-dialog-ok");
  await p.waitForSelector("#ui-dialog", { state: "hidden", timeout: T });
  await p.waitForFunction(() => document.querySelectorAll("#tag-changes tbody tr").length === 3, null, { timeout: T });
  const first = await p.$$eval("#tag-changes tbody tr:first-child td", (td) => td.map((x) => x.textContent));
  check(first[2] === "from tagging-site-edited.csv" && first[3] === "5", `one change set, named for the file: ${first}`);
  await p.waitForFunction(() => {
    const r = document.querySelector('#tag-equip-table tr[data-equip="VAV-2"]');
    return r && r.children[3].textContent === "3";
  }, null, { timeout: T });
  check(true, "VAV-3 ZNT is on VAV-2 now");
  if (errs.length) throw new Error(errs.join("\n"));
  await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
