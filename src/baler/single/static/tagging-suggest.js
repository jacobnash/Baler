// Tagging workbench suggestions (experimental; /tagging/workbench and /tagging/equip, served when the
// suggestion engine is installed): the decisions for a site, biggest first, each previewed before it is
// applied; below the threshold, questions with the evidence and the candidates, none chosen; one piece of
// equipment with what its rules still need. Plugs into tagging.js through BalerTagging.onSite.
(function () {
  "use strict";
  const BT = window.BalerTagging;
  const { h, api, notify, askConfirm, isEditor } = window.BalerUI;
  const { q, latest, put, tags, previewTable, applyOps } = BT;
  const $ = (sel) => document.querySelector(sel);
  const S = { batches: [], showAt: null, drawn: 0, equip: null };
  const conf = (c) => h("span", { class: `conf ${c >= 0.8 ? "hi" : c >= 0.55 ? "mid" : "lo"}` }, `${Math.round(c * 100)}%`);

  // ------------------------------------------------------------ decisions
  async function loadBatches() {
    let wb;
    const ok = latest('batches');
    try { ({ data: wb } = await api("GET", `/tagging/workbench${q()}`)); } catch (e) {
      if (!ok()) return;
      if (e.status === 404) { $("#tag-suggest-card").hidden = true; return; }  // suggestions off on this node
      $("#tag-suggest-card").hidden = false; $("#tag-batches").textContent = e.message; return;
    }
    if (!ok()) return;
    $("#tag-suggest-card").hidden = false;
    S.batches = wb.batches;
    S.showAt = wb.show_at;
    S.drawn = (S.drawn || 0) + 1;  // how many times the decisions were drawn (the browser check waits on it)
    $("#tag-batches").dataset.drawn = S.drawn;
    const kinds = { equips: "Equipment", links: "Links", points: "Point tags", data: "From the data" };
    const off = wb.guard && !wb.guard.ok;
    let stats = null;
    if (document.body.classList.contains("is-admin")) {
      try {
        const { data: st } = await api("GET", "/tagging/suggestions/stats");
        const a = st.all;
        stats = h("p", { class: "small", "data-stats": "" }, `On this node: ${a.shown} suggestion(s) shown, ${a.accepted} accepted as offered, `,
          `${a.edited} applied in part, ${a.rejected} turned down, ${a.open} not decided.`);
      } catch (e) { stats = null; }
    }
    if (!wb.batches.length && !off) { put($("#tag-batches"), h("p", { class: "muted" }, "Nothing left to decide on this site.")); return; }
    const sure = wb.batches.filter((b) => b.kind !== "ask"), asks = wb.batches.filter((b) => b.kind === "ask");
    const rows = sure.map((b) => h("div", { class: "batch card", "data-batch": b.n },
      h("div", { class: "row wrap" },
        h("span", { class: "pill" }, kinds[b.kind] || b.kind), h("strong", { class: "grow" }, b.title), conf(b.confidence),
        h("button", { type: "button", "data-preview": b.n, onclick: () => preview(b) }, "Preview")),
      h("div", { class: "muted small" }, (b.reasons || []).join("; ")),
      b.brick ? h("div", { class: "small" }, "Haystack: ", tags(b.markers), " · Brick: ", h("span", { class: "mono" }, b.brick)) : null,
      b.alternatives && b.alternatives.length ? h("div", { class: "small muted" }, "Or: ", b.alternatives.map((a) => a.words).join(" · ")) : null,
      b.kind === "equips" ? h("div", { class: "small" }, b.items.map((it) => h("a", { href: "#tagging", class: "eq-link", onclick: (ev) => { ev.preventDefault(); openEquip(it.key); } }, `${it.dis} (${it.points})`)).reduce((a, x) => a.concat(a.length ? [", ", x] : [x]), []),
        b.near && b.near.length ? h("div", { class: "muted" }, `Near misses: ${b.near.map((n) => `${n.dis || n.key} (missing ${n.missing.join(", ") || "–"})`).join("; ")}`) : null) : null,
      h("div", { class: "preview", hidden: true })));
    // below the threshold: a question, the evidence and the candidates (alphabetical), nothing chosen
    const questions = asks.map((b) => h("div", { class: "batch card ask", "data-ask": b.n },
      h("div", { class: "row wrap" }, h("span", { class: "pill" }, "Question"), h("strong", { class: "grow" }, b.title),
        h("span", { class: "muted small" }, "not sure")),
      h("ul", { class: "small evidence" }, b.evidence.map((x) => h("li", {}, x))),
      h("div", { class: "muted small" }, "Why it isn't sure: ", (b.reasons || []).join("; ")),
      h("div", { class: "row wrap small" }, b.choices.length ? "Is it: " : "No candidate: tag it by name below.",
        b.choices.map((c) => h("button", { type: "button", class: "choice", onclick: () => choose(b, c) }, c.label))),
      h("div", { class: "preview", hidden: true })));
    put($("#tag-batches"),
      off ? h("div", { class: "card guard-off", "data-guard": "off" },
        h("strong", {}, "Suggestions are off for this site."),
        h("p", { class: "small" }, `The workbench can't read this site's names well enough to suggest anything: ${wb.guard.why.join("; ")}. `,
          "On sites like this its guesses were mostly wrong, so it offers none. The questions below show the evidence; ",
          "tag by name or by pattern, or tell it what a point is."))
        : h("p", { class: "muted small", "data-measured": "" }, "Experimental. On unseen English sites about 9 in 10 point suggestions and about 8 in 10 ",
          "equipment kinds were right; it switches itself off for sites whose names it can't read. ",
          `Shown only when at least ${Math.round(wb.show_at * 100)}% sure; nothing is applied until you preview a group and apply it, and every change can be undone. `,
          "How it was measured: the Tagging workbench docs, “How the suggestions were measured”."),
      stats,
      ...rows,
      asks.length ? h("h2", { class: "sub" }, `Questions (${asks.length}): the workbench isn't sure, so it asks`) : null,
      ...questions);
  }
  async function choose(b, c) {
    const box = document.querySelector(`[data-ask="${b.n}"] .preview`);
    try {
      const { data } = await api("POST", "/tagging/preview", { ops: c.ops });
      put(box, h("p", { class: "small" }, `“${c.label}”${c.brick ? ` (Brick: ${c.brick})` : ""}: `),
        previewTable(data),
        isEditor() ? h("button", { type: "button", class: "primary", onclick: async () => {
          try { await applyOps(c.ops, `${b.title} ${c.label}`); BT.refresh(); } catch (e) { notify(e.message); }
        } }, `Apply “${c.label}”`) : null);
      box.hidden = false;
    } catch (e) { notify(e.message); }
  }
  // a suggestion is applied only from its preview, one group at a time; points and data fixes can be
  // unticked one by one first (then it is "applied in part"), and a group can be turned down
  async function preview(b) {
    const box = document.querySelector(`[data-batch="${b.n}"] .preview`);
    if (!box.hidden) { box.hidden = true; return; }
    let data;
    try { ({ data } = await api("POST", "/tagging/preview", { ops: b.ops })); } catch (e) { notify(e.message); return; }
    const pick = ["points", "data"].includes(b.kind) && b.items.every((it) => it.uri);
    const off = new Set();
    const chosen = () => b.ops.filter((o) => !off.has(o.id));
    const btn = isEditor() ? h("button", { type: "button", class: "primary", "data-apply": b.n, onclick: () => applyBatch(b, chosen()) }, `Apply ${b.ops.length}`) : null;
    const items = pick && isEditor() ? h("div", { class: "small items" }, b.items.map((it) => h("label", { class: "item" },
      h("input", { type: "checkbox", checked: true, "data-item": it.uri, onchange: (ev) => {
        if (ev.target.checked) off.delete(it.uri); else off.add(it.uri);
        btn.textContent = `Apply ${chosen().length}`; btn.disabled = !chosen().length;
      } }), ` ${it.name} `))) : null;
    put(box, items, previewTable(data), h("div", { class: "row wrap" }, btn,
      isEditor() ? h("button", { type: "button", "data-reject": b.n, onclick: () => rejectBatch(b) }, "Not this") : null));
    box.hidden = false;
  }
  async function applyBatch(b, ops) {
    if (!ops.length) return;
    try { await applyOps(ops, b.title, b.key); } catch (e) { notify(e.message); return; }
    BT.refresh();
  }
  async function rejectBatch(b) {
    try { await api("POST", "/tagging/suggestions/reject", { key: b.key }); } catch (e) { notify(e.message); return; }
    notify("Turned down: it won't be offered again while it stays the same.", "done");
    loadBatches();
  }

  // ------------------------------------------------------------ one piece of equipment
  const sure = (p) => p.suggestion && p.suggestion.confidence >= (S.showAt ?? 1);
  async function openEquip(key, scroll = true) {
    S.equip = key;
    let e;
    try { ({ data: e } = await api("GET", `/tagging/equip${q()}&key=${encodeURIComponent(key)}`)); } catch (err) {
      if (err.status === 404) { S.equip = null; $("#tag-equip").hidden = true; } else notify(err.message);
      return;
    }
    const card = $("#tag-equip");
    const gaps = e.gaps ? e.gaps.needs : [];
    put(card, h("h2", { class: "sub" }, `${e.dis} — ${e.type && e.type.type && e.type.confidence >= e.show_at ? e.type.type : "kind unknown"}`),
      h("p", { class: "muted small" }, (e.type && e.type.withheld ? e.type.doubts : e.type && e.type.reasons || []).join("; ")),
      e.gaps ? h("p", {}, `Pack rules runnable: ${e.gaps.runnable.length} of ${e.gaps.possible}.`) : null,
      gaps.length ? h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Rule", "Needs", "Candidates"].map((x) => h("th", {}, x)))),
        h("tbody", {}, gaps.map((g) => h("tr", {}, h("td", {}, g.rule_name), h("td", {}, g.words),
          h("td", {}, g.candidates.length ? g.candidates.map((c) => `${c.name} (${Math.round(c.confidence * 100)}%)`).join(", ") : h("span", { class: "muted" }, "none on this equipment")))))) : null,
      h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Point", "Unit", "Tags now", "Suggested", ""].map((x) => h("th", {}, x)))),
        h("tbody", {}, e.points.map((p) => h("tr", {}, h("td", {}, p.name), h("td", {}, p.unit || ""), h("td", {}, tags(p.tags)),
          h("td", {}, p.suggestion && p.suggestion.withheld ? h("span", { class: "muted" }, "suggestions are off for this site")
            : sure(p) ? [p.suggestion.words, " ", conf(p.suggestion.confidence)] : p.suggestion
            ? h("span", { class: "muted" }, "not sure: ", [p.suggestion.words, ...p.suggestion.alternatives.map((a) => a.words)].sort().join(" · "))
            : h("span", { class: "muted" }, "no suggestion")),
          h("td", {}, isEditor() && sure(p) && p.offer ? h("button", { type: "button", onclick: async () => {
            try { await applyOps(p.offer.ops, `${p.name}: ${p.suggestion.words}`, p.offer.key); openEquip(key); } catch (err) { notify(err.message); }
          } }, "Accept") : null))))),
      e.existing && isEditor() ? h("button", { type: "button", onclick: () => makeLike(e) }, "Make the rest look like this one") : null);
    card.hidden = false;
    if (scroll) card.scrollIntoView({ block: "start" });
  }
  async function makeLike(e) {
    try {
      const eq = await api("GET", `/api/read?filter=${encodeURIComponent(`equip and dis==${JSON.stringify(e.dis)}`)}`);
      const id = eq.data.rows && eq.data.rows[0] && eq.data.rows[0].id.val;
      if (!id) { notify("make it an equip first"); return; }
      const { data } = await api("POST", "/tagging/like", { from: id, site: BT.site(), dry_run: true });
      if (!data.ops.length) { notify("Its look-alikes already match.", "done"); return; }
      if (!(await askConfirm(`${data.count} change(s) to its look-alikes. Apply?`, "Apply"))) return;
      await applyOps(data.ops, `like ${e.dis}`);
      BT.refresh();
    } catch (err) { notify(err.message); }
  }

  BT.onSite.push(() => {
    $("#tag-batches").textContent = "Working out the decisions…";
    loadBatches();
    if (S.equip) openEquip(S.equip, false);
  });
})();
