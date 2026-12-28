// Tagging workbench (/tagging/*), the part that needs no suggestions: progress per site; problems ranked by
// damage with their fixes; what each source brought in; a plain-words pick list and tagging by name
// pattern, previewed; every change, with undo, and a session as a file. Tags are Haystack 4 markers; Xeto
// is never shown here. The suggestions (tagging-suggest.js, experimental) plug in through onSite.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, askConfirm, uiDialog, isEditor } = UI;
  const num = (v) => (v == null ? "?" : Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1));
  // a unit is never a fix (tagging review): a relabel is offered for review, point by point, with the values it
  // rests on, before and after; nothing is converted, so it is right only if the values already are in the new unit
  async function reviewRelabel(g, title) {
    const rows = g.points.map((p) => h("tr", { "data-relabel": p.name }, h("td", {}, p.name),
      h("td", { class: "mono" }, g.from || "no unit"), h("td", { class: "mono" }, g.to),
      h("td", { class: "num" }, p.values ? `${num(p.values[0])} to ${num(p.values[1])}` : ""), h("td", { class: "muted small" }, p.why || "")));
    const body = h("div", { class: "relabel-review" },
      h("p", { class: "small" }, "The stored values stay as they are: relabel only if they already read in the new unit. The old unit is kept (srcUnit)."),
      h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Point", "Unit now", "Would be", "Values (5th to 95th %)", "Why"].map((x) => h("th", {}, x)))),
        h("tbody", {}, rows)));
    if ((await uiDialog({ title, body, ok: `Relabel ${g.points.length}`, cancel: "Leave as is" })) === null) return;
    try { await applyOps(g.ops, title); loadSites(); } catch (e) { notify(e.message); }
  }
  const $ = (sel) => document.querySelector(sel);
  const T = { site: null, session: null, gen: {} };
  // a reply is drawn only if nothing newer was asked for the same card since (replies can arrive out of order)
  const latest = (k) => { const g = (T.gen[k] = (T.gen[k] || 0) + 1); return () => T.gen[k] === g; };
  // replaceChildren would write a null as the text "null": nothing is drawn for it here
  const put = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null));
  const pct = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : "–");
  const tags = (ms) => h("span", { class: "mono small" }, (ms || []).join(" "));

  async function enter() {
    T.session = T.session || `walk-${new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "")}`;
    $$("#view-tagging .editor-only").forEach((el) => { el.hidden = !isEditor(); });
    await loadSites();
  }
  const $$ = (sel) => [...document.querySelectorAll(sel)];

  async function loadSites() {
    let sites;
    const ok = latest('sites');
    try { ({ data: sites } = await api("GET", "/tagging/sites")); } catch (e) { if (!ok()) return; $("#tag-progress").textContent = e.message; return; }
    if (!ok()) return;
    const t = h("table", { class: "grid", id: "tag-progress-table" },
      h("thead", {}, h("tr", {}, ["Site", "Points", "Tagged", "On equipment", "Equipment typed", "Rules runnable"].map((x) => h("th", {}, x)))),
      h("tbody", {}, sites.map((s) => h("tr", { class: s.id === T.site ? "sel" : "", "data-site": s.id },
        h("td", {}, h("a", { href: "#tagging", onclick: (ev) => { ev.preventDefault(); pick(s.id); } }, s.dis)),
        h("td", {}, s.points), h("td", {}, `${s.tagged} (${pct(s.tagged, s.points)})`),
        h("td", {}, `${s.on_equip} (${pct(s.on_equip, s.points)})`), h("td", {}, `${s.equips_typed} of ${s.equips}`),
        h("td", {}, `${s.rules_runnable} of ${s.rules_possible}`)))));
    put($("#tag-progress"), t);
    if (!T.site && sites.length) pick(sites[0].id);
    else if (T.site) loadSite();
  }
  function pick(id) { T.site = id; $$("#tag-progress-table tr[data-site]").forEach((r) => r.classList.toggle("sel", r.dataset.site === id)); loadSite(); }
  const q = () => (T.site ? `?site=${encodeURIComponent(T.site)}` : "");

  const onSite = [];  // more cards drawn for the chosen site (the suggestions)
  async function loadSite() {
    loadProblems(); loadImport(); loadChanges();
    onSite.forEach((f) => f());
  }

  function previewTable(pv) {
    return h("div", {},
      pv.errors.length ? h("p", { class: "error" }, pv.errors.map((e) => `#${e.index}: ${e.error}`).join("\n")) : null,
      h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["", "Record", "Before", "After", "Rules it brings in"].map((x) => h("th", {}, x)))),
        h("tbody", {}, pv.changes.slice(0, 200).map((c) => h("tr", {}, h("td", {}, c.op), h("td", {}, c.dis || c.id),
          h("td", { class: "mono" }, JSON.stringify(c.before || {})), h("td", { class: "mono" }, JSON.stringify(c.after || {}) + (c.removed && c.removed.length ? ` − ${c.removed.join(" ")}` : "")),
          h("td", { class: "small" }, (c.rules_gained || []).join(", ") + ((c.rules_lost || []).length ? ` (loses ${c.rules_lost.join(", ")})` : "")))))),
      pv.changes.length > 200 ? h("p", { class: "muted small" }, `…and ${pv.changes.length - 200} more`) : null);
  }
  async function applyOps(ops, title, suggestion) {
    const { data } = await api("POST", "/tagging/apply", { ops, title, session: T.session, ...(suggestion ? { suggestion } : {}) });
    const r = data.refreshed || {};
    notify(`Applied ${data.applied} change(s). Recomputed: ${(r.calcs || []).length} calc(s), ${(r.rules || []).length} rule(s); ${r.unchanged_calcs || 0} calcs untouched.`, "done");
    return data;
  }
  // ------------------------------------------------------------ problems, what each source brought
  async function loadProblems() {
    let v;
    const ok = latest('problems');
    const naming = $("#tag-naming").value.trim();
    T.checked = null;
    try { ({ data: v } = await api("GET", `/tagging/validate${q()}${naming ? `${q() ? "&" : "?"}naming=${encodeURIComponent(naming)}` : ""}`)); } catch (e) { if (!ok()) return; $("#tag-problems").textContent = e.message; return; }
    if (!ok()) return;
    const c = v.conformance;
    T.checked = { ...v, site: ($("#tag-progress-table tr.sel a") || {}).textContent || "All sites" };
    const top = v.problems.slice(0, 60);
    put($("#tag-problems"), 
      h("p", {}, `Conforming: ${c.conforming} of ${c.points} points (${pct(c.conforming, c.points)}); ${c.equips_conforming} of ${c.equips} equipment. `,
        h("span", { class: "muted small" }, Object.entries(v.counts).map(([k, n]) => `${k.replace(/_/g, " ")} ${n}`).join(" · "))),
      h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Damage", "Record", "Problem", "Can't see it", ""].map((x) => h("th", {}, x)))),
        h("tbody", {}, top.map((p) => h("tr", {}, h("td", {}, "●".repeat(p.severity)), h("td", {}, p.dis || p.id),
          h("td", {}, p.words, h("div", { class: "muted" }, p.detail || ""), h("div", { class: "small tag-rule" }, `${p.rule} `, h("strong", {}, p.do))),
          h("td", {}, [...p.blind.pack_rules, ...p.blind.rules, ...p.blind.calcs].slice(0, 4).join(", ")),
          h("td", {}, p.fix && isEditor() ? h("button", { type: "button", onclick: async () => {
            try { await applyOps(p.fix, `fix: ${p.words} on ${p.dis}`); loadSites(); } catch (e) { notify(e.message); }
          } }, "Fix") : p.suggest && isEditor() ? h("button", { type: "button", class: "relabel-one", onclick: () => reviewRelabel(
            { ...p.suggest, points: [{ name: p.dis, values: p.suggest.values, why: p.suggest.why }] },
            `relabel ${p.dis}: ${p.suggest.from || "no unit"} to ${p.suggest.to}`) }, "Review unit…") : null))))),
      v.problems.length > top.length ? h("p", { class: "muted small" }, `…and ${v.problems.length - top.length} more, less damaging`) : null);
  }
  // the score and the open problems, a line per rule, as one page to print and sign
  function signOffSheet() {
    const v = T.checked;
    if (!v) { notify("the problems aren't loaded yet"); return; }
    const c = v.conformance, by = new Map();
    v.problems.forEach((p) => by.set(p.code, [...(by.get(p.code) || []), p]));
    const page = h("html", { lang: "en" }, h("head", {}, h("meta", { charset: "utf-8" }), h("title", {}, `Tagging sign-off: ${v.site}`),
      h("style", {}, "body{font:13px sans-serif;margin:2em}table{border-collapse:collapse;width:100%}td,th{border:1px solid #999;padding:4px;text-align:left;vertical-align:top}")),
    h("body", {}, h("h1", {}, `Tagging sign-off: ${v.site}`),
      h("p", {}, `Checked by ${(UI.me() || {}).email || ""}, ${UI.fmtEpoch(Date.now() / 1000)}`),
      h("p", {}, `Score: ${c.conforming} of ${c.points} points conform (${pct(c.conforming, c.points)}); ${c.equips_conforming} of ${c.equips} equipment.`),
      by.size ? h("table", {}, h("thead", {}, h("tr", {}, ["Rule", "What to do", "Open", "Where"].map((x) => h("th", {}, x)))),
        h("tbody", {}, [...by.values()].map((ps) => h("tr", {}, h("td", {}, ps[0].rule), h("td", {}, ps[0].do), h("td", {}, String(ps.length)),
          h("td", {}, ps.slice(0, 8).map((p) => p.dis || p.id).join(", ") + (ps.length > 8 ? ` and ${ps.length - 8} more` : "")))))) : h("p", {}, "No open problems."),
      h("p", {}, "Accepted by: ______________________   Date: ______________")));
    const a = h("a", { href: URL.createObjectURL(new Blob(["<!doctype html>" + page.outerHTML], { type: "text/html" })), download: "tagging-sign-off.html" });
    document.body.append(a); a.click(); a.remove();
  }
  async function loadImport() {
    let r;
    const ok = latest('import');
    try { ({ data: r } = await api("GET", "/tagging/import-report")); } catch (e) { if (!ok()) return; $("#tag-import").textContent = e.message; return; }
    if (!ok()) return;
    put($("#tag-import"), ...Object.entries(r.sources).map(([src, s]) => h("div", { class: "card" },
      h("strong", {}, src), ` — ${s.points} points (${Object.entries(s.kinds).map(([k, n]) => `${n} ${k}`).join(", ")})`,
      h("ul", { class: "small" }, Object.entries(s.issues).map(([k, n]) => h("li", {}, `${k.replace(/_/g, " ")}: ${n}`,
        h("span", { class: "muted" }, ` e.g. ${(s.examples[k] || []).slice(0, 3).map((x) => `${x.name}${x.why ? ` (${x.why})` : ""}`).join("; ")}`)))),
      s.fixes.length && isEditor() ? h("button", { type: "button", onclick: async () => {
        const ops = s.fixes.flatMap((f) => f.ops);
        const { data: pv } = await api("POST", "/tagging/preview", { ops });
        if (!(await askConfirm(`${pv.count} fix(es) from ${src}: value types and health marks, no units. The originals are kept (srcKind). Apply?`, "Apply"))) return;
        try { await applyOps(ops, `fixes for what ${src} brought in`); loadSites(); } catch (e) { notify(e.message); }
      } }, `Apply ${s.fixes.length} fixes`) : null,
      (s.unit_suggestions || []).length ? h("div", { class: "unit-suggestions" },
        h("p", { class: "small" }, "Units that look wrong (suggestions, never applied with the fixes):"),
        h("ul", { class: "small" }, s.unit_suggestions.map((g) => h("li", {}, `${g.points.length} point(s): ${g.from || "no unit"} → ${g.to} `,
          h("span", { class: "muted" }, `(${g.points[0].why})`), " ",
          isEditor() ? h("button", { type: "button", class: "link review-units", onclick: () => reviewRelabel(g,
            `relabel ${g.points.length} point(s) from ${src}: ${g.from || "no unit"} to ${g.to}`) }, "Review…") : null)))) : null)));
  }

  // ------------------------------------------------------------ pick list, pattern
  async function searchPick() {
    const text = $("#tag-pick-q").value.trim();
    let rows;
    try { ({ data: rows } = await api("GET", `/tagging/picklist?q=${encodeURIComponent(text)}`)); } catch (e) { notify(e.message); return; }
    if (!rows.length) { put($("#tag-pick-out"), h("p", { class: "muted small" }, `No kind of point is called "${text}". Try fewer words, or the quantity on its own: temperature, pressure, flow.`)); return; }
    put($("#tag-pick-out"), h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, ["Kind of point", "Haystack 4 tags", "Brick class", "Value", "Read by"].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows.slice(0, 40).map((e) => h("tr", { class: "pick", onclick: () => { $("#tag-pat-tags").value = e.markers.join(" "); } },
        h("td", {}, e.words), h("td", {}, tags(e.markers)), h("td", { class: "mono" }, e.brick || ""), h("td", {}, e.kind || ""),
        h("td", {}, e.pack ? "the rule packs" : (e.equips || []).slice(0, 3).join(", ")))))));
  }
  async function patternRun(apply) {
    const match = $("#tag-pat-match").value.trim(), markers = $("#tag-pat-tags").value.trim().split(/\s+/).filter(Boolean);
    if (!match || !markers.length) { notify("a name pattern and some tags"); return; }
    try {
      const { data } = await api("POST", "/tagging/pattern", { site: T.site, match, markers, dry_run: !apply, session: T.session });
      if (apply) { notify(`Applied ${data.applied} change(s).`, "done"); loadSites(); return; }
      put($("#tag-pat-out"), h("p", { class: "small" }, `${data.count} point(s) match.`), previewTable(data));
    } catch (e) { notify(e.message); }
  }

  // ------------------------------------------------------------ changes, session file
  async function loadChanges() {
    let rows;
    const ok = latest('changes');
    try { ({ data: rows } = await api("GET", "/tagging/changes")); } catch (e) { if (!ok()) return; $("#tag-changes").textContent = e.message; return; }
    if (!ok()) return;
    put($("#tag-changes"), rows.length ? h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, ["When", "Who", "What", "Changes", "Site", "Recomputed", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows.slice(0, 50).map((c) => h("tr", {}, h("td", {}, UI.fmtEpoch(c.ts)),
        h("td", {}, c.who || ""), h("td", {}, c.title || c.id), h("td", {}, c.count), h("td", {}, (c.sites || []).join(", ")),
        h("td", {}, c.refreshed && !c.refreshed.skipped ? `${(c.refreshed.calcs || []).length} calcs, ${(c.refreshed.rules || []).length} rules` : ""),
        h("td", {}, c.undone_at ? h("span", { class: "muted" }, "undone") : isEditor() && !String(c.title || "").startsWith("undo") ? h("button", { type: "button", onclick: async () => {
          try { await api("POST", "/tagging/undo", { id: c.id }); notify("Undone.", "done"); loadSites(); } catch (e) { notify(e.message); }
        } }, "Undo") : null))))) : h("p", { class: "muted small" }, "No tagging changes yet."));
  }
  async function exportSession() {
    try {
      const { data } = await api("GET", "/tagging/export");
      const a = h("a", { href: URL.createObjectURL(new Blob([JSON.stringify(data, null, 1)], { type: "application/json" })), download: "tagging-session.json" });
      document.body.append(a); a.click(); a.remove();
    } catch (e) { notify(e.message); }
  }
  // asked for with the session, as every request is: a plain link carried none, so the server refused it (#508)
  async function exportXeto() {
    try {
      const { data } = await api("GET", `/tagging/export-model${q()}`, undefined, "text/plain");
      const a = h("a", { href: URL.createObjectURL(new Blob([data], { type: "text/plain" })), download: "baler-model.xeto" });
      document.body.append(a); a.click(); a.remove();
      notify("Exported baler-model.xeto.", "done");
    } catch (e) { notify(`The Xeto file could not be made: ${e.message}`); }
  }
  async function reapplyFile(file) {
    let doc;
    try { doc = JSON.parse(await file.text()); } catch { notify("not a JSON file"); return; }
    try {
      const { data: dry } = await api("POST", "/tagging/reapply", { doc, dry_run: true });
      const n = dry.changes.reduce((a, c) => a + (c.count || 0), 0);
      if (!(await askConfirm(`${dry.changes.length} change set(s), ${n} operation(s) to apply here. Apply?`, "Apply"))) return;
      await api("POST", "/tagging/reapply", { doc, dry_run: false });
      notify("Session applied.", "done");
      loadSites();
    } catch (e) { notify(e.message); }
  }

  function wire() {
    $("#tag-pick-go").addEventListener("click", searchPick);
    $("#tag-pick-q").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); searchPick(); } });
    $("#tag-pat-preview").addEventListener("click", () => patternRun(false));
    $("#tag-pat-apply").addEventListener("click", () => patternRun(true));
    $("#tag-naming-go").addEventListener("click", loadProblems);
    $("#tag-sheet").addEventListener("click", signOffSheet);
    $("#tag-export").addEventListener("click", exportSession);
    $("#tag-xeto").addEventListener("click", exportXeto);
    $("#tag-reapply").addEventListener("change", (ev) => { if (ev.target.files[0]) reapplyFile(ev.target.files[0]); ev.target.value = ""; });
  }
  wire();
  window.BalerTagging = { enter, onSite, refresh: loadSites, site: () => T.site, q, latest, put, tags, previewTable, applyOps };
})();
