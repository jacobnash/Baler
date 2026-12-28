// Tagging a site at a time from the page (tagops on the server): equipment made from a name pattern with a
// capture, points moved by pattern, templates per kind of equipment saved for the next site, and per equip:
// its points (each editable), "like this one" and a ref. Every action is previewed in a dialog first and goes
// in as one change set, so it shows under Changes with its Undo.
(function () {
  "use strict";
  const UI = window.BalerUI, TG = window.BalerTagging;
  const { h, api, notify, askConfirm, uiDialog, isEditor } = UI;
  const $ = (sel) => document.querySelector(sel);
  const S = { equips: [], types: [], open: new Set(), saved: [] };
  const words = (s) => s.trim().split(/\s+/).filter(Boolean);
  const kindName = (t) => (S.types.find((x) => x.type === t) || {}).name || t || "–";

  // preview, then apply exactly what was previewed (one change set)
  async function previewThenApply(url, req, title, summary) {
    let data;
    try { ({ data } = await api("POST", url, { ...req, site: TG.site(), dry_run: true })); } catch (e) { notify(e.message); return; }
    return confirmOps(data.ops, title, summary ? summary(data) : null, data);
  }
  // every row the file left out, each named with why (acceptance A7: nothing dropped unnamed)
  function skippedRows(pv) {
    const rows = (pv && pv.not_imported) || [];
    return rows.length ? h("details", { class: "small op-skipped", open: rows.length <= 12 },
      h("summary", {}, `${rows.length} row(s) not imported`),
      h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Row", "Type", "Name", "Why"].map((x) => h("th", {}, x)))),
        h("tbody", {}, rows.map((r) => h("tr", {}, [r.row, r.type, r.name || r.id, r.reason].map((x) => h("td", {}, String(x)))))))) : null;
  }
  async function confirmOps(ops, title, text, pv) {
    if (!ops.length && pv && ((pv.not_imported || []).length || (pv.problems || []).length)) {  // not a success
      await uiDialog({ title, body: h("div", { class: "op-preview" }, h("p", { class: "small op-summary warn" }, `${text ? text + " " : ""}Nothing was imported.`),
        skippedRows(pv)), ok: "Close", cancel: null });
      return;
    }
    if (!ops.length && pv && !pv.points_matched && (pv.compared || []).length) {  // names to read, so not a notice that goes away
      await uiDialog({ title, body: h("p", { class: "small op-summary" }, text), ok: "Close", cancel: null });
      return;
    }
    if (!ops.length) { notify(`${text ? text + " " : ""}Nothing to change.`, "done"); return; }
    if (!pv) { try { ({ data: pv } = await api("POST", "/tagging/preview", { ops })); } catch (e) { notify(e.message); return; } }
    const body = h("div", { class: "op-preview" }, text ? h("p", { class: "small op-summary" }, text) : null, skippedRows(pv), TG.previewTable(pv));
    if ((await uiDialog({ title, body, ok: `Apply ${ops.length} change${ops.length === 1 ? "" : "s"}` })) === null) return;
    try { await TG.applyOps(ops, title); TG.refresh(); return true; } catch (e) { notify(e.message); }
  }

  // ------------------------------------------------------------ the site's equipment
  async function loadEquips() {
    const ok = TG.latest("equips");
    let d;
    try { ({ data: d } = await api("GET", `/tagging/equips${TG.q()}`)); } catch (e) { if (ok()) TG.put($("#tag-equips"), e.message); return; }
    if (!ok()) return;
    S.equips = d.equips; S.types = d.types;
    fillSelect($("#tag-eq-type"), [["", "the kind its name says"], ...d.types.map((t) => [t.type, t.name])]);
    fillSelect($("#tag-tpl-type"), d.types.map((t) => [t.type, t.name]));
    fillSelect($("#tag-mv-equip"), [["", "the equipment <equip> names"], ["none", "no equipment (take them off)"], ...d.equips.map((e) => ["@" + e.id, e.dis])]);
    TG.put($("#tag-equips"),
      h("p", { class: "small" }, `${d.equips.length} piece(s) of equipment; ${d.loose_count} point(s) on none.`),
      h("table", { class: "grid small", id: "tag-equip-table" },
        h("thead", {}, h("tr", {}, ["Equipment", "Kind", "Tags", "Points", ""].map((x) => h("th", {}, x)))),
        h("tbody", {}, d.equips.flatMap((e) => [
          h("tr", { "data-equip": e.dis },
            h("td", {}, h("a", { href: "#tagging", class: "eq-points", onclick: (ev) => { ev.preventDefault(); toggle(e.id); } }, e.dis)),
            h("td", {}, kindName(e.type)), h("td", {}, TG.tags(e.markers)), h("td", {}, e.points.length),
            h("td", {}, isEditor() ? [
              h("button", { type: "button", class: "link eq-like", onclick: () => likeDialog(e) }, "Like this…"), " ",
              h("button", { type: "button", class: "link eq-ref", onclick: () => refDialog(e) }, "Set ref…")] : null)),
          S.open.has(e.id) ? h("tr", { class: "eq-detail" }, h("td", { colspan: 5 }, pointTable(e.points, e))) : null]))),
      d.loose.length ? h("details", {}, h("summary", { class: "small" }, `Points on no equipment (${d.loose_count})`), pointTable(d.loose)) : null);
  }
  function fillSelect(sel, opts) {
    const keep = sel.value;
    sel.replaceChildren(...opts.map(([v, t]) => h("option", { value: v }, t)));
    if (opts.some(([v]) => v === keep)) sel.value = keep;
  }
  function toggle(id) { S.open.has(id) ? S.open.delete(id) : S.open.add(id); loadEquips(); }
  function pointTable(points, equip) {
    return h("table", { class: "grid small" }, h("tbody", {}, points.map((p) => h("tr", { "data-point": p.name },
      h("td", {}, p.name), h("td", { class: "muted mono" }, p.path || ""), h("td", {}, TG.tags(p.markers)),
      h("td", {}, isEditor() ? [h("button", { type: "button", class: "link pt-edit", onclick: () => editPoint(p) }, "Edit…"),
        ...(equip ? [" ", h("button", { type: "button", class: "link pt-off", onclick: () => confirmOps([{ op: "unassign", id: p.uri }], `${p.name} off ${equip.dis}`) }, "Take off")] : [])] : null)))));
  }

  // one point's tags
  async function editPoint(p) {
    const r = await uiDialog({ title: `Tags of ${p.name}`, fields: [{ name: "tags", label: "Tags (space between them)", value: p.markers.join(" "), mono: true }], ok: "Preview…" });
    if (!r) return;
    const want = new Set(words(r.tags)), have = new Set(p.markers);
    const set = Object.fromEntries([...want].filter((m) => !have.has(m)).map((m) => [m, true]));
    const remove = [...have].filter((m) => !want.has(m));
    await confirmOps(Object.keys(set).length || remove.length ? [{ op: "tags", id: p.uri, set, remove }] : [], `tags of ${p.name}`);
  }

  // make other equipment look like this one: what this one's points have, and its kind, nothing else
  async function likeDialog(src) {
    const others = S.equips.filter((e) => e.id !== src.id && (!e.type || e.type === src.type));
    if (!others.length) { notify("no other equipment of this kind (or untyped) on this site"); return; }
    const boxes = others.map((e) => h("input", { type: "checkbox", value: e.uri, "data-like": e.dis, checked: e.type === src.type }));
    const body = h("div", { class: "like-pick" }, h("p", { class: "small" }, `Each one's points get the tags of the ${src.dis} point with the same name; the equipment gets ${src.dis}'s kind (${src.markers.join(" ")}).`),
      h("div", { class: "small" }, others.map((e, i) => h("label", { style: "display:block" }, boxes[i], ` ${e.dis} `, h("span", { class: "muted" }, kindName(e.type))))));
    if ((await uiDialog({ title: `Like ${src.dis}`, body, ok: "Preview…" })) === null) return;
    const to = boxes.filter((b) => b.checked).map((b) => b.value);
    if (!to.length) return;
    await previewThenApply("/tagging/like", { from: "@" + src.id, to }, `like ${src.dis}`, (d) => `${to.length} piece(s) of equipment.`);
  }

  // what kind each piece of equipment is, one or many at a time: the kind its name says is chosen for one that has none
  async function setKinds(equips, types) {
    const list = [...equips].sort((a, b) => !!a.type - !!b.type);
    const picks = list.map((e) => h("select", { "data-kind": e.dis, "aria-label": `Kind of ${e.dis}` }, h("option", { value: "" }, "not set"), types.map((t) => h("option", { value: t.type }, t.name))));
    picks.forEach((s, i) => { s.value = list[i].type || list[i].likely || ""; });
    const all = h("select", { "data-field": "kind-all", onchange: () => picks.forEach((s) => { if (!s.value) s.value = all.value; }) },
      h("option", { value: "" }, "choose…"), types.map((t) => h("option", { value: t.type }, t.name)));
    const body = h("div", { class: "kind-pick" }, list.length > 1 ? h("label", { class: "small" }, "Every one not set yet is: ", all) : null,
      h("table", { class: "grid small" }, h("tbody", {}, list.map((e, i) => h("tr", {}, h("td", {}, e.dis), h("td", {}, picks[i]),
        h("td", { class: "muted" }, !e.type && e.likely ? "suggested from its name" : ""))))));
    if ((await uiDialog({ title: list.length === 1 ? `Kind of ${list[0].dis}` : "Kinds of equipment", body, ok: "Preview…" })) === null) return;
    const kindTags = new Set(types.flatMap((t) => t.markers)), ops = [];
    list.forEach((e, i) => {
      const t = types.find((x) => x.type === picks[i].value);
      if (t && t.type !== e.type) ops.push({ op: "tags", id: e.uri, set: Object.fromEntries(t.markers.map((m) => [m, true])),
        remove: e.markers.filter((m) => kindTags.has(m) && !t.markers.includes(m)) });
    });
    return confirmOps(ops, list.length === 1 ? `kind of ${list[0].dis}` : "kinds of equipment");
  }
  // from the equipment's own page (app.js): true when it was changed
  TG.setKind = async (id, site) => {
    if (!site) { notify("Put this equipment on a site first, then set its kind."); return; }
    try {
      const { data: d } = await api("GET", `/tagging/equips?site=${encodeURIComponent(site)}`);
      return await setKinds(d.equips.filter((e) => e.id === id), d.types);
    } catch (e) { notify(e.message); }
  };

  // a ref from this equipment (or every one of its kind) to another, e.g. ahuRef
  async function refDialog(e) {
    const guess = { vav: "ahuRef", fcu: "ahuRef", pump: "chillerPlantRef", chiller: "chillerPlantRef", boiler: "hotWaterPlantRef" }[e.type] || "";
    const tag = h("input", { class: "mono", value: guess, "data-field": "ref-tag", placeholder: "ahuRef" });
    const target = h("select", { "data-field": "ref-to" }, S.equips.filter((x) => x.id !== e.id).map((x) => h("option", { value: x.uri }, `${x.dis} (${kindName(x.type)})`)));
    const same = S.equips.filter((x) => x.type && x.type === e.type);
    const all = h("input", { type: "checkbox", "data-field": "ref-all" });
    const body = h("div", {}, h("label", {}, "Ref tag ", tag), h("br"), h("label", {}, "points to ", target),
      e.type && same.length > 1 ? h("label", { style: "display:block" }, all, ` and on all ${same.length} ${kindName(e.type)} on this site`) : null);
    if ((await uiDialog({ title: `Set a ref on ${e.dis}`, body, ok: "Preview…" })) === null) return;
    const t = tag.value.trim();
    if (!/^[a-z][A-Za-z0-9]*Ref$/.test(t)) { notify("a ref tag ends in Ref, e.g. ahuRef"); return; }
    const on = all.checked ? same : [e];
    await confirmOps(on.map((x) => ({ op: "tags", id: x.uri, set: { [t]: { ref: target.value } } })), `${t} on ${on.length === 1 ? e.dis : on.length + " " + kindName(e.type)}`);
  }

  // ------------------------------------------------------------ patterns
  async function equipsFromPattern() {
    const pattern = $("#tag-eq-pattern").value.trim();
    if (!pattern) { notify("a name pattern with <name> for the part that names each piece of equipment"); return; }
    await previewThenApply("/tagging/equips-from-pattern", { pattern, type: $("#tag-eq-type").value || null },
      `equipment from ${pattern}`, (d) => `${d.equips.length} piece(s) of equipment (${d.equips.filter((x) => x.new).length} new), ${d.points} point(s): ` +
        d.equips.slice(0, 8).map((x) => `${x.equip}${x.type ? ` (${kindName(x.type)})` : ""} ${x.points}`).join(", ") + (d.equips.length > 8 ? "…" : "") +
        ((d.refused || []).length ? `. Not made (their points stay where they are): ${d.refused.map((x) => `"${x.equip}" (${x.points} point(s)): ${x.reason}`).join("; ")}.` : ""));
  }
  async function movePoints() {
    const match = $("#tag-mv-match").value.trim();
    if (!match) { notify("a name pattern"); return; }
    await previewThenApply("/tagging/move", { match, equip: $("#tag-mv-equip").value || null }, `move ${match}`,
      (d) => `${d.points} point(s) match, ${d.moved} to move.` + (d.no_such_equip.length ? ` No equipment named ${d.no_such_equip.map((x) => x.equip).join(", ")}.` : ""));
  }

  // ------------------------------------------------------------ refs from a table (equip, parent)
  async function refsTable() {
    const tag = $("#tag-refs-tag").value.trim(), text = $("#tag-refs-text").value;
    if (!/^[a-z][A-Za-z0-9_]*Ref$/.test(tag)) { notify("a ref tag ends in Ref, e.g. ahuRef"); return; }
    if (!text.trim()) { notify("paste the table (equipment, parent), or pick a file"); return; }
    await previewThenApply("/tagging/refs-table", { tag, text }, `${tag} from a table`,
      (d) => `${d.rows} row(s): ${d.refs} ${tag} to set, ${d.unchanged} already so.` + (d.header ? ` First row taken as a header (${d.header.join(", ")}).` : "") +
        (d.unknown.length ? ` Not on this site (not applied): ${d.unknown.map((u) => `row ${u.row} "${u.name}"${u.reason.startsWith("no equip") ? "" : ` (${u.reason})`}`).join("; ")}.` : "") +
        (d.problems.length ? ` Not applied: ${d.problems.map((u) => `row ${u.row} "${u.name}": ${u.reason}`).join("; ")}.` : ""));
  }
  async function refsFile(file) { $("#tag-refs-text").value = await file.text(); }

  // ------------------------------------------------------------ the site as a CSV file, and back
  async function exportCsv() {
    let text;
    try { ({ data: text } = await api("GET", `/tagging/csv${TG.q()}`, undefined, "text/csv")); } catch (e) { notify(e.message); return; }
    const a = h("a", { href: URL.createObjectURL(new Blob([text], { type: "text/csv" })), download: "tagging-site.csv" });
    document.body.append(a); a.click(); a.remove();
  }
  async function importCsv(file) {
    const csv = await file.text();
    await previewThenApply("/tagging/csv", { csv }, `from ${file.name}`,
      (d) => {
        // rows left out are counted by reason (summary); then the cells not applied on the rows taken
        const skipped = new Set((d.not_imported || []).map((x) => x.row)), cellsBad = d.problems.filter((x) => !skipped.has(x.row));
        return `${d.rows} row(s), ${d.cells} cell(s) changed` + (d.new_equips.length ? `, new equipment: ${d.new_equips.join(", ")}` : "") + "." +
          ((d.summary || []).length ? ` ${d.summary.join(". ")}.` : "") +
          (d.unknown_columns.length ? ` Columns not read: ${d.unknown_columns.join(", ")}.` : "") +
          (cellsBad.length ? ` Not applied: ${cellsBad.slice(0, 12).map((x) => `row ${x.row} ${x.column} "${x.value}": ${x.reason}`).join("; ")}${cellsBad.length > 12 ? ` and ${cellsBad.length - 12} more` : ""}.` : "");
      });
  }

  // ------------------------------------------------------------ templates
  async function loadSaved() {
    try { ({ data: S.saved } = await api("GET", "/tagging/saved-templates")); } catch (e) { return; }
    fillSelect($("#tag-tpl-pick"), [["", "a new template"], ...S.saved.map((t) => [t.name, `${t.name} (${kindName(t.type)})`])]);
  }
  function pickSaved() {
    const t = S.saved.find((x) => x.name === $("#tag-tpl-pick").value);
    $("#tag-tpl-name").value = t ? t.name : "";
    if (t) $("#tag-tpl-type").value = t.type;
    $("#tag-tpl-rows").value = t ? t.rows.map((r) => `${r.match}: ${r.markers.join(" ")}`).join("\n") : "";
  }
  function template() {
    const rows = $("#tag-tpl-rows").value.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => {
      const i = l.indexOf(":");
      return i < 0 ? null : { match: l.slice(0, i).trim(), markers: words(l.slice(i + 1)) };
    });
    if (rows.some((r) => !r)) { notify("each line is  pattern: tags"); return null; }
    return { name: $("#tag-tpl-name").value.trim() || `${$("#tag-tpl-type").value} template`, type: $("#tag-tpl-type").value, rows };
  }
  async function saveTemplate() {
    const t = template();
    if (!t) return;
    try { await api("POST", "/tagging/saved-templates", t); notify(`Saved "${t.name}".`, "done"); await loadSaved(); $("#tag-tpl-pick").value = t.name; } catch (e) { notify(e.message); }
  }
  async function applyTemplate() {
    const t = template();
    if (!t) return;
    await previewThenApply("/tagging/template-apply", { template: t }, `template ${t.name}`,
      (d) => !d.points_matched && d.compared.length
        ? `${d.equips} ${kindName(t.type)} on this site; no row matched any of ${d.points_unmatched} point(s). A pattern must match all of the name or the code. ` +
          `Compared, for example: ${d.compared.map((x) => `"${x.name}" (code ${x.code})`).join(", ")}.`
        : `${d.equips} ${kindName(t.type)} on this site; ${d.points_matched} point(s) match a row, ${d.points_unmatched} match none` +
        (d.unmatched.length ? ` (${d.unmatched.slice(0, 6).join(", ")}${d.unmatched.length > 6 ? "…" : ""})` : "") + ".");
  }
  async function deleteTemplate() {
    const name = $("#tag-tpl-pick").value;
    if (!name || !(await askConfirm(`Delete the template "${name}"?`))) return;
    try { await api("POST", "/tagging/saved-templates", { name, delete: true }); await loadSaved(); pickSaved(); } catch (e) { notify(e.message); }
  }

  $("#tag-eq-go").addEventListener("click", equipsFromPattern);
  $("#tag-kinds").addEventListener("click", () => (S.equips.length ? setKinds(S.equips, S.types) : notify("no equipment on this site yet")));
  $("#tag-mv-go").addEventListener("click", movePoints);
  $("#tag-refs-go").addEventListener("click", refsTable);
  $("#tag-csv-export").addEventListener("click", exportCsv);
  $("#tag-csv-import").addEventListener("change", (ev) => { if (ev.target.files[0]) importCsv(ev.target.files[0]); ev.target.value = ""; });
  $("#tag-refs-file").addEventListener("change", (ev) => { if (ev.target.files[0]) refsFile(ev.target.files[0]); ev.target.value = ""; });
  $("#tag-tpl-pick").addEventListener("change", pickSaved);
  $("#tag-tpl-save").addEventListener("click", saveTemplate);
  $("#tag-tpl-go").addEventListener("click", applyTemplate);
  $("#tag-tpl-del").addEventListener("click", deleteTemplate);
  TG.onSite.push(loadEquips, loadSaved);
})();
