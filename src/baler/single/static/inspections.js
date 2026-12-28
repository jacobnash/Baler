// The register of inspections and verifications (baler.single.inspections, #518): what is due, sorted and as a file.
// Built with h() only: nothing typed or stored goes into innerHTML.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, plural } = UI;
  const $ = (sel) => document.querySelector(sel);
  const STATE = { overdue: "Overdue", never: "Never recorded", soon: "Due within 30 days", later: "" };
  const S = { rows: [], sites: [], by: "due", up: true, year: "" };
  const COLS = { due: "Next due", site_dis: "Building", record_dis: "What", kind: "Inspection", interval_months: "Every", source: "Interval set by", last: "Last", result: "Result", certificate: "Certificate" };
  const thisYear = () => BalerChart.wall(Date.now()).slice(0, 4);
  const last = (r) => r.results[0] || {};
  const every = (n) => (n % 12 ? plural(n, "month") : plural(n / 12, "year"));
  const cell = (r, k) => (k === "last" ? last(r).date : ["result", "certificate"].includes(k) ? last(r)[k] : r[k]) ?? "";
  // one with nothing recorded is due now, whatever the year
  const wanted = () => S.rows.filter((r) => !S.year || !r.due || r.due.startsWith(S.year) || (r.state === "overdue" && S.year >= r.due.slice(0, 4) && S.year === thisYear()))
    .sort((a, b) => { const x = cell(a, S.by), y = cell(b, S.by); return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * (S.up ? 1 : -1); });

  function draw() {
    const rows = wanted(), edit = UI.isEditor();
    const sort = (k) => () => { S.up = S.by === k ? !S.up : true; S.by = k; draw(); };
    const cert = (t) => (/^https?:\/\//i.test(t || "") ? h("a", { href: t, target: "_blank", rel: "noopener noreferrer" }, "open") : t || "");
    $("#insp-list").replaceChildren(rows.length ? h("div", { class: "scroll" }, h("table", { class: "grid small wrap-cells", id: "insp-table" },
      h("thead", {}, h("tr", {}, Object.entries(COLS).map(([k, w]) => h("th", { "aria-sort": S.by === k ? (S.up ? "ascending" : "descending") : null }, h("button", { type: "button", class: "sort", onclick: sort(k) }, w))), h("th", {}, ""))),
      h("tbody", {}, rows.map((r) => h("tr", { "data-state": r.state }, Object.keys(COLS).map((k) => h("td", {}, k === "due" ? [r.due || "", STATE[r.state] ? h("div", { class: r.state === "soon" ? "" : "warn" }, STATE[r.state]) : ""]
        : k === "interval_months" ? every(r[k]) : k === "certificate" ? cert(last(r)[k]) : cell(r, k))),
      h("td", {}, r.results.length > 1 ? h("details", {}, h("summary", {}, `${r.results.length} recorded`), r.results.map((x) => h("div", {}, `${x.date}: ${x.result} `, cert(x.certificate)))) : "",
        edit ? h("button", { type: "button", class: "small", onclick: () => done(r) }, "Record one done") : "", " ",
        edit ? h("button", { type: "button", class: "small", onclick: () => form(r) }, "Change") : "", " ",
        UI.role() === "admin" ? h("button", { type: "button", class: "small", onclick: () => remove(r) }, "Delete") : ""))))))
      : h("p", { class: "muted" }, S.rows.length ? "Nothing is due in that year." : "No inspections are kept here yet."));
    $("#insp-csv").disabled = !rows.length;
  }
  // how many need someone now, on the menu of every page
  function count(rows) {
    const n = rows.filter((r) => r.state !== "later").length;
    $("#insp-count").textContent = n ? ` (${n})` : "";
    $("#insp-count").title = n ? `${plural(n, "inspection")} overdue, due within 30 days or never recorded` : "";
  }
  const read = async () => { S.rows = (await api("GET", "/inspections")).data; count(S.rows); };
  async function badge() { try { await read(); } catch { count([]); } }

  async function enter() {
    $("#insp-add").hidden = !UI.isEditor();
    try {
      await read();
      S.sites = (await api("GET", "/dashboards/_/choices")).data;
    } catch (e) { if (e.status !== 401) $("#insp-list").replaceChildren(h("p", { class: "error" }, e.message)); return; }
    const now = Number(thisYear()), years = new Set([now, now + 1, ...S.rows.filter((r) => r.due).map((r) => Number(r.due.slice(0, 4)))]);
    $("#insp-year").replaceChildren(h("option", { value: "" }, "every year"), ...[...years].sort().map((y) => h("option", { value: y, selected: String(y) === S.year }, y)));
    draw();
  }

  async function form(r) {
    const site = h("select", { id: "insp-site" }, S.sites.sites.map((s) => h("option", { value: s.id, selected: r && r.site === s.id }, s.dis)));
    const rec = h("select", { id: "insp-record" });
    const fill = () => rec.replaceChildren(h("option", { value: "" }, "the building"), ...S.sites.equips.filter((e) => e.siteRef === site.value).map((e) => h("option", { value: e.id, selected: r && r.record === e.id }, e.dis)));
    site.addEventListener("change", fill); fill();
    const got = await UI.uiDialog({ title: r ? "Change an inspection" : "New inspection", text: "How often is for you to set: the law, a contract or your own rule. Say which.",
      body: h("div", {}, h("label", {}, "Building", h("br"), site), h("label", {}, "What", h("br"), rec)), ok: "Save", fields: [
        { name: "kind", label: "Inspection", value: r && r.kind, required: true, placeholder: "e.g. Verification of critical ventilation" },
        { name: "months", label: "Every how many months", type: "number", min: "1", value: r && r.interval_months, required: true },
        { name: "source", label: "Interval set by", value: r && r.source, required: true, placeholder: "e.g. HTM 03-01 Part A, yearly" }] });
    if (!got) return;
    try { await api("POST", "/inspections", { ...(r ? { id: r.id } : {}), site: site.value, ...(rec.value ? { record: "@" + rec.value } : {}), kind: got.kind, interval_months: Number(got.months), source: got.source }); enter(); }
    catch (e) { notify(e.message); }
  }
  async function done(r) {
    const result = h("select", { id: "insp-result" }, ["passed", "passed with remarks", "failed"].map((x) => h("option", {}, x)));
    const got = await UI.uiDialog({ title: `${r.kind}: ${r.site_dis}`, body: h("label", {}, "Result", h("br"), result), ok: "Save", fields: [
      { name: "date", label: "Carried out on", type: "date", required: true }, { name: "certificate", label: "Certificate: its number, or a link to it" }] });
    if (!got) return;
    try { await api("POST", `/inspections/${r.id}/done`, { ...got, result: result.value }); enter(); } catch (e) { notify(e.message); }
  }
  async function remove(r) {
    if (!(await UI.askConfirm(`Delete "${r.kind}" at ${r.site_dis} and the ${plural(r.results.length, "result")} recorded for it?`))) return;
    try { await api("DELETE", `/inspections/${r.id}`); enter(); } catch (e) { notify(e.message); }
  }
  $("#insp-add").addEventListener("click", () => form(null));
  $("#insp-year").addEventListener("change", (ev) => { S.year = ev.target.value; draw(); });
  $("#insp-csv").addEventListener("click", () => UI.saveCsv(`inspections${S.year ? `-due-${S.year}` : ""}.csv`, [[...Object.values(COLS), "State"],
    ...wanted().map((r) => [...Object.keys(COLS).map((k) => (k === "interval_months" ? every(r[k]) : cell(r, k))), STATE[r.state] || "Later"])]));
  window.BalerInspections = { enter, badge };
})();
