// Calculations (calculations design, item 3 and step 6): one area with three views (Computed points, KPIs, Rules
// and faults) that share one editor. The editor creates and edits a calc, tests it (POST /calcs/test), shows its
// versions, the diff and accept/reject/rollback, its parameters and effective values, Explain, and its runs.
// A calc that is failing, switched off, suspect, slow or behind says so in words, here and where its output shows.
// Roles: admins change calcs and parameters; operators see parameters and diffs; viewers read outputs, not
// expressions (the API leaves them out too). Every text goes in through h(): no innerHTML with data.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, uiDialog, fmtEpoch, fmtIso, plural } = UI;
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => [...document.querySelectorAll(sel)];
  const C = { view: "series", calcs: [], gen: {}, inited: false };
  const latest = (k) => { const g = (C.gen[k] = (C.gen[k] || 0) + 1); return () => C.gen[k] === g; };
  const admin = () => UI.role() === "admin";
  const editor = () => ["admin", "operator"].includes(UI.role());
  const put = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
  const SHAPE = { series: "Computed points", kpi: "KPIs", periods: "Rules and faults" };
  const INTRO = {
    series: "Points computed from other points by an expression, one per target, kept up to date and stored. A failing calc says so here and on its points.",
    kpi: "One value per site and day, rolled up across sites. Each site has a data status (failed, uncertain, good or waiting; click it for its Explain) and, with a figure worth judging, a goal result (within, near, outside).",
    periods: "Rules: when the code is true, a fault period opens. Alarms and fault history stay on the Alarms tab, where an operator can mute a fault.",
    library: "Starter calcs, written as ordinary calcs: each says what it needs and how many equips or sites here it fits. Added, it backfills over the history its points have, and can be read, copied and changed like any other.",
  };
  const stateBadge = (st) => h("span", { class: `calc-state state-${st.state}`, title: st.says }, st.state);

  // ------------------------------------------------------------ the area
  async function enter(arg) {
    if (!C.inited) {
      C.inited = true;
      $("#calc-new").addEventListener("click", () => openEditor(null, SHAPE[C.view] ? C.view : "series"));
      $("#calc-refresh").addEventListener("click", () => load());
    }
    // closed before anything is fetched, and New offered once the examples are here: a New calc pressed while the
    // page loads opens with them, and stays open
    $("#calc-editor").hidden = true;
    $("#calc-explain").hidden = true;
    if (!C.hints) {  // each shape's examples, from the table the tests run (code_places.HINTS, #503)
      $("#calc-new").hidden = true;
      try { const { data } = await api("GET", "/calcs/hints"); C.hints = data.hints; C.testDays = data.test_days; } catch { C.hints = {}; }
    }
    const [first, qs] = (arg || "").split("?");
    if (first !== "explain") C.view = SHAPE[first] || first === "library" ? first : "series";
    $("#calc-new").hidden = !admin();
    if (first === "explain") {  // #calcs/explain?calc=&target=&at= (a KPI's mark), or &period=
      const q = new URLSearchParams(qs || "");
      let c = null;
      try { ({ data: c } = await api("GET", `/calcs/${encodeURIComponent(q.get("calc"))}`)); } catch { /* Explain says why */ }
      C.view = c ? c.shape : "kpi";
      showViewTabs();
      $("#calc-editor").hidden = true;
      await load();
      explain(Number(q.get("calc")), { target: q.get("target"), at: q.get("at"), period: q.get("period"), day: q.get("day") });
      return;
    }
    showViewTabs();
    await load();
    // #572: a finding's "Tune this rule": #calcs/periods?calc=&site= opens that calc's parameters on that site
    const tune = new URLSearchParams(qs || "");
    const c = tune.get("calc") && (C.calcs || []).find((x) => String(x.id) === tune.get("calc"));
    if (c) { C.tuneSite = tune.get("site") || null; openEditor(c); }
    // #636: a link to a calc deleted since says so, not the list alone
    else if (tune.get("calc") && C.calcs) notify("The calculation this link opens no longer exists: it was deleted. The list shows the ones there are.");
  }
  function showViewTabs() {
    $$("#calc-views a").forEach((a) => a.classList.toggle("active", a.dataset.cview === C.view));
    $("#calc-intro").textContent = INTRO[C.view];
  }
  async function capacity(el) {
    let cap;
    try { ({ data: cap } = await api("GET", "/calcs/capacity")); } catch { return; }
    el.hidden = !cap.full && !cap.engine_errors;
    el.textContent = cap.says || "";
  }
  async function load() {
    const ok = latest("list");
    capacity($("#calc-capacity"));
    let all;
    try { ({ data: all } = await api("GET", "/calcs")); } catch (e) { if (ok()) put($("#calc-list"), h("p", { class: "error" }, e.message)); return; }
    if (!ok()) return;
    C.calcs = all;
    showDraft();
    put($("#calc-deleted-box"));
    if (C.view === "library") { put($("#calc-extra")); library($("#calc-list")); return; }
    const mine = all.filter((c) => c.shape === C.view);
    const problems = mine.filter((c) => !["ok", "slow"].includes(c.status.state) || c.not_trusted);
    put($("#calc-list"),
      problems.length ? h("p", { class: "warn", id: "calc-problems" }, `${plural(problems.length, "calc")} not computing as they should: see each one's state below.`) : null,
      mine.length ? h("table", { class: "grid calc-list" },
        h("thead", {}, h("tr", {}, ["Calc", "Targets", "Unit", "State", "Version", ""].map((x) => h("th", {}, x)))),
        h("tbody", {}, mine.map((c) => h("tr", { "data-calc": c.id, "data-name": c.name },
          h("td", {}, h("b", {}, c.name), c.definition.description ? h("div", { class: "small muted" }, c.definition.description) : null),
          h("td", { class: "mono small" }, c.definition.targets),
          h("td", {}, c.definition.unit || ""),
          h("td", {}, stateBadge(c.status), " ", h("span", { class: "small calc-says" }, c.status.says),
            c.lag && c.status.state === "ok" ? h("div", { class: "small muted" }, c.lag.says) : null, trustMarks(c)),
          h("td", {}, `v${c.version}`, c.versions.some((v) => v.state === "pending") ? h("span", { class: "warn small" }, " · pending") : null),
          h("td", {}, h("button", { type: "button", class: "calc-open", onclick: () => openEditor(c) }, admin() ? "Open" : "View"))))))
        : h("p", { class: "muted" }, `No ${SHAPE[C.view].toLowerCase()} yet.`));
    const extra = $("#calc-extra");
    put(extra);
    if (C.view === "kpi") kpiMarks(extra);
    if (C.view === "series") untracked(extra);
    if (C.view === "periods") legacyRules(extra);
    if (editor()) deletedList($("#calc-deleted-box"));
  }
  // an edit left unsaved (UI.draft): said on the page, not opened over what was asked for
  function showDraft() {
    const el = $("#calc-draft");
    const mine = (admin() ? UI.drafts("calc.") : []).map((key) => ({ key, ...UI.draft(key) }))
      .map((d) => ({ ...d, c: d.id != null ? C.calcs.find((x) => x.id === d.id) : null })).filter((d) => d.id == null || d.c);
    el.hidden = !mine.length || !$("#calc-editor").hidden;
    put(el, mine.map(({ key, c, shape, fields }) => h("div", { "data-draft": key },
      `Not saved yet: ${c ? `your changes to ${c.name}` : `a new ${shape === "periods" ? "rule" : shape === "kpi" ? "KPI" : "computed point"}${fields.name ? `, ${fields.name}` : ""}`}. `,
      h("button", { type: "button", class: "calc-draft-open", onclick: () => openEditor(c, shape) }, "Go on with it"), " ",
      h("button", { type: "button", onclick: () => { UI.draft(key, null); showDraft(); } }, "Discard"))));
  }
  // a calc saved before the never-sum check (not run; what it stored is marked), and a library calc that differs
  // from its template (left as its owner made it)
  function trustMarks(c) {
    const out = [];
    if (c.not_trusted) out.push(h("div", { class: "warn small not-trusted", "data-calc": c.id }, "⚠ ", c.not_trusted));
    (c.recomputing || []).forEach((w) => out.push(h("div", { class: "warn small recomputing-says", "data-calc": c.id }, w)));
    (c.without || []).forEach((w) => out.push(h("div", { class: "small muted without-says", "data-calc": c.id }, w)));
    if (c.library && c.library.differs) out.push(h("div", { class: "small muted library-differs", "data-calc": c.id },
      c.library.says || `differs from the current template (${c.library.key})`, c.library.what ? `: ${c.library.what}` : ""));
    return out.length ? out : null;
  }
  // KPIs by site on two axes: the data status (is there a trustworthy figure?) and the goal result (shown only
  // with one), each filtered and sorted apart; each KPI's roll-up says both in a sentence.
  async function kpiMarks(box) {
    const ok = latest("kpis");
    const sel = (id, opts, key, dflt) => {
      const el = h("select", { id }, opts.map(([v, t]) => h("option", { value: v }, t)));
      el.value = C[key] || dflt;
      el.onchange = () => { C[key] = el.value; kpiMarks(box); };
      return el;
    };
    const range = sel("calc-kpi-range", ["pastWeek", "pastMonth", "thisMonth", "lastMonth", "pastYear"].map((r) => [r, UI.rangeWords(r)]), "kpiRange", "pastWeek");
    const fData = sel("calc-kpi-data", [["", "any"], ...["failed", "uncertain", "good", "waiting"].map((x) => [x, x])], "kpiData", "");
    const fGoal = sel("calc-kpi-goal", [["", "any"], ["outside", "outside"], ["near", "near"], ["within", "within"], ["none", "no goal result"]], "kpiGoal", "");
    const sort = sel("calc-kpi-sort", [["site", "site"], ["data", "data status"], ["goal", "goal result"]], "kpiSort", "site");
    let k;
    try { ({ data: k } = await api("GET", `/kpis?range=${encodeURIComponent(range.value)}`)); } catch (e) { if (ok()) put(box, h("p", { class: "error" }, e.message)); return; }
    if (!ok()) return;
    const rank = (list, v) => { const i = list.indexOf(v); return i < 0 ? list.length : i; };
    const by = {
      site: (a, b) => (a.dis || "").localeCompare(b.dis || ""),
      data: (a, b) => rank(UI.DATA_ORDER, a.data_status) - rank(UI.DATA_ORDER, b.data_status) || by.site(a, b),
      goal: (a, b) => rank(UI.GOAL_ORDER, a.goal_result) - rank(UI.GOAL_ORDER, b.goal_result) || by.site(a, b),
    };
    const keep = (m) => (!fData.value || m.data_status === fData.value)
      && (!fGoal.value || (fGoal.value === "none" ? !m.goal_result : m.goal_result === fGoal.value));
    const cols = ["Site", "Value", "Data", "Goal", "Why"];
    const kpiRows = (x) => {
      if (x.error) return [h("tr", { class: "kpi-head" }, h("td", { colspan: cols.length, class: "error" }, `${x.kpi}: ${x.error}`))];
      const sites = x.site_marks.filter(keep).sort(by[sort.value] || by.site);
      return [h("tr", { class: "kpi-head", "data-kpi": x.kpi }, h("td", { colspan: cols.length },
        h("strong", {}, x.kpi), " · ", x.portfolio.value == null ? "–" : `${x.portfolio.value} ${x.value_unit || ""}`,
        x.excluded_days ? ` · ${plural(x.excluded_days, "partial day")} left out` : "",
        h("div", { class: "small rollup-says" }, x.portfolio.says || ""))),
      ...sites.map((m) => h("tr", { "data-kpi": x.kpi, "data-site": m.dis || "", "data-status": m.data_status || "", "data-goal": m.goal_result || "" },
        h("td", {}, m.dis || ""),
        h("td", { class: `num${m.goal_result ? ` value-${m.goal_result}` : ""}` }, m.value == null ? "–" : String(m.value)),
        h("td", {}, UI.dataMark(m)), h("td", { class: "goal-cell" }, UI.siteGoal(m)),
        h("td", { class: "small mark-why" }, h("div", { class: "data-why" }, m.data_says || ""),
          m.goal_result ? h("div", { class: "goal-why muted" }, m.goal_says || "") : null)))];
    };
    put(box, h("div", { class: "row" }, h("h2", { class: "sub grow" }, "KPIs by site"), h("label", {}, "Range ", range),
      h("label", {}, " Data ", fData), h("label", {}, " Goal ", fGoal), h("label", {}, " Sort by ", sort)),
    h("p", { class: "small muted" }, "Data: is there a trustworthy figure (✕ failed, ◐ uncertain, ● good, ○ waiting)? Click it for Explain. ",
      "Goal: within, near or outside, shown only for a good or uncertain figure."),
    k.kpis.length ? h("table", { class: "grid kpi-marks" },
      h("thead", {}, h("tr", {}, cols.map((x) => h("th", {}, x)))),
      h("tbody", {}, k.kpis.flatMap(kpiRows)))
      : h("p", { class: "muted small" }, "No KPI has values yet: a KPI calc shows here once it has computed a day."));
  }
  // the library (step 7): each template, what it needs, how many targets here it fits; an admin adds one
  async function library(box) {
    const ok = latest("library");
    let lib;
    try { ({ data: lib } = await api("GET", "/calcs/library")); } catch (e) { if (ok()) put(box, h("p", { class: "error" }, e.message)); return; }
    if (!ok() || C.view !== "library") return;  // another view was opened meanwhile
    const needs = (t) => Object.entries(t.needs || {}).map(([k, v]) => {
      const u = (t.inputs[k] || {}).unit;
      return `${v}${u && !v.includes(`(${u})`) ? ` (${u})` : ""}`;
    }).join("; ");
    const action = (t) => {
      if (t.installed != null) {
        const c = C.calcs.find((x) => x.id === t.installed);
        return h("button", { type: "button", class: "lib-open", onclick: () => c && openEditor(c) }, admin() ? "Open" : "View");
      }
      if (!admin()) return null;
      return h("button", { type: "button", class: "lib-add primary", disabled: !t.fit.fits, title: t.fit.fits ? "" : t.fit.says, onclick: (ev) => addFromLibrary(t, ev.currentTarget) }, "Add");
    };
    put(box, h("table", { class: "grid calc-list", id: "calc-library" },
      h("thead", {}, h("tr", {}, ["Calc", "Shape", "Unit", "Needs, on each target", "Fits here", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, lib.map((t) => h("tr", { "data-key": t.key, "data-name": t.name },
        h("td", {}, h("b", {}, t.name), h("div", { class: "small muted" }, t.description)),
        h("td", { class: "mono" }, t.shape),
        h("td", {}, t.unit_shown),
        h("td", { class: "small" }, h("span", { class: "mono" }, t.targets), ": ", needs(t)),
        h("td", { class: `small lib-fits ${t.fit.fits ? "" : "warn"}` }, t.fit.says,
          t.fit.fits && t.fit.left_out.length ? h("details", {}, h("summary", {}, `${t.fit.left_out.length} left out`),
            h("ul", {}, t.fit.left_out.map((x) => h("li", {}, `${x.dis}: ${x.problems.join("; ")}`)))) : null,
          t.installed != null ? h("div", { class: "okc lib-installed" }, `added: calc ${t.installed}`) : null),
        h("td", {}, action(t)))))));
  }
  async function addFromLibrary(t, btn) {
    let r;
    btn.disabled = true;  // one add per click: a second would be refused as already installed, or race it
    try { ({ data: r } = await api("POST", `/calcs/library/${encodeURIComponent(t.key)}`, {})); } catch (e) { notify(e.message); btn.disabled = false; return; }
    notify(r.says, "done");
    await load();
    openEditor(r.calc);
  }
  async function untracked(box) {
    let u;
    try { ({ data: u } = await api("GET", "/calcs/untracked")); } catch { return; }
    if (!u.length) return;
    put(box, h("h2", { class: "sub" }, "Untracked computed points"),
      h("p", { class: "muted small" }, "Written once by a script (derive_once, or derive before calcs): they don't follow their inputs. Make a calc for one with New calc."),
      h("table", { class: "grid small" }, h("tbody", {}, u.map((p) => h("tr", {}, h("td", {}, p.dis || p.id),
        h("td", {}, p.snapshot ? "snapshot" : "derived"), h("td", {}, p.last_ts ? `last written ${BalerChart.fmtTime(p.last_ts, true)}` : ""),
        h("td", { class: p.shared_by && !p.shared_acknowledged ? "warn shared-by" : "shared-by" }, p.shared_by ? sharedCell(p, box) : p.names ? namesCell(p, box) : ""))))));
  }
  // written under two names before #414: its figure stands with the caution until an admin says one series or two
  function namesCell(p, box) {
    if (p.decided) return h("span", { class: "muted small names-decided" }, `One series (a rename of ${p.names.join(" / ")})${p.decided.by ? `, said by ${p.decided.by}` : ""}: ${p.decided.reason}`);
    const said = h("span", { class: "warn caution-says" }, p.caution);
    if (!admin()) return said;
    return [said, " ", h("button", { type: "button", class: "names-one", onclick: () => decide(p, "one", box) }, "One series (a rename)"),
      " ", h("button", { type: "button", class: "names-two", onclick: () => decide(p, "two", box) }, "Two series")];
  }
  async function decide(p, series, box) {
    const label = series === "one" ? (p.said_two ? "Why it is one series after all (it is in totals again, and what was computed from it computes again)" : "Why it is one series (its figure stays, without the caution)") : "Why it is two series (it leaves every total, and what was computed from it computes again; an admin can say one series after all)";
    const got = await uiDialog({ title: `${p.dis || p.id}: ${series === "one" ? "one series" : "two series"}`, fields: [{ name: "reason", label }], ok: "Say so" });
    if (!got) return;
    try { await api("POST", "/calcs/mixed/decide", { point: p.id, series, reason: got.reason }); } catch (e) { notify(e.message); return; }
    await untracked(box);
  }
  // a mixed point: in no total, ever. An admin can only say it has been looked at (it stays out of every total)
  function sharedCell(p, box) {
    const said = `${p.shared_says}. Each owner now writes its own point`;
    if (p.shared_acknowledged) return [said, h("div", { class: "muted small" }, `Acknowledged${p.shared_acknowledged.by ? ` by ${p.shared_acknowledged.by}` : ""}: ${p.shared_acknowledged.reason}`)];
    if (!admin()) return said;
    // an admin said two series of a point written under two names: they may say one series after all
    if (p.said_two) return [said, " ", h("button", { type: "button", class: "names-one", onclick: () => decide(p, "one", box) }, "One series after all")];
    return [said, " ", h("button", { type: "button", class: "shared-ack", onclick: () => acknowledge(p, box) }, "Acknowledge")];
  }
  async function acknowledge(p, box) {
    const got = await uiDialog({ title: `Acknowledge ${p.dis || p.id}`, fields: [{ name: "reason", label: "Why (it stays out of every total)" }], ok: "Acknowledge" });
    if (!got) return;
    try { await api("POST", "/calcs/mixed/acknowledge", { point: p.id, reason: got.reason }); } catch (e) { notify(e.message); return; }
    await untracked(box);
  }
  async function legacyRules(box) {
    let rs;
    try { ({ data: rs } = await api("GET", "/rules")); } catch { return; }
    const left = (Array.isArray(rs) ? rs : []).filter((r) => !r.calc_id);
    put(box, h("p", { class: "small" }, "Alarms, fault history and muting are on the ", h("a", { href: "#alarms" }, "Alarms tab"), "."),
      left.length ? [h("h2", { class: "sub" }, "Rules not yet turned into calculations"),
        h("p", { class: "muted small" }, "These are still edited on the Alarms tab. An admin who may save code can turn them into calculations there; their fault history is kept."),
        h("ul", { class: "small" }, left.map((r) => h("li", {}, r.name, r.enabled ? "" : " (disabled)")))] : null);
  }

  // ------------------------------------------------------------ the one editor
  // inputs as lines "name = filter" (or @ref, or calc:<id>; anything else as its JSON)
  function inputsText(ins) {
    return Object.entries(ins || {}).map(([k, v]) => {
      const keys = Object.keys(v || {});
      if (keys.length === 1 && keys[0] === "filter") return `${k} = ${v.filter}`;
      if (keys.length === 1 && keys[0] === "ref") return `${k} = @${String(v.ref).replace(/^@/, "")}`;
      if (keys.length === 1 && keys[0] === "calc") return `${k} = calc:${v.calc}`;
      return `${k} = ${JSON.stringify(v)}`;
    }).join("\n");
  }
  function parseInputs(text) {
    const out = {};
    for (const line of text.split("\n").map((x) => x.trim()).filter(Boolean)) {
      const i = line.indexOf("=");
      if (i < 1) throw new Error(`inputs: "${line}" is not name = filter`);
      const k = line.slice(0, i).trim(), v = line.slice(i + 1).trim();
      out[k] = v.startsWith("{") ? JSON.parse(v) : v;
    }
    return out;
  }
  function field(label, el, hint) { return h("label", { class: hint ? "" : "" }, label, el, hint ? h("span", { class: "muted small" }, hint) : null); }

  function openEditor(c, shape) {
    const box = $("#calc-editor");
    box.hidden = false;
    $("#calc-explain").hidden = true;
    const d = c ? c.definition : { shape: shape || "series", name: "", targets: "", inputs: {}, expr: "", params: {} };
    const sh = d.shape;
    const hint = (C.hints || {})[sh] || {};  // the examples shown are this shape's, and each one runs in it
    const head = h("div", { class: "row wrap" }, h("h2", { class: "sub grow", id: "calc-editor-title" }, c ? `${c.name} (calc ${c.id})` : `New ${sh === "kpi" ? "KPI" : sh === "periods" ? "rule" : "computed point"}`),
      h("button", { type: "button", onclick: () => { box.hidden = true; showDraft(); } }, "Close"));
    const status = c ? h("p", { class: "calc-status-line" }, trustMarks(c), stateBadge(c.status), " ", h("span", { class: "calc-says" }, c.status.says),
      c.lag ? h("span", { class: "small muted" }, ` · ${c.lag.says}`) : null,
      admin() && c.status.state === "off" ? [" ", h("button", { type: "button", id: "calc-switch-on", onclick: () => switchOn(c) }, "Switch on")] : null,
      admin() && c.enabled ? [" ", h("button", { type: "button", id: "calc-switch-off", onclick: () => switchOff(c) }, "Switch off")] : null,
      admin() ? [" ", h("button", { type: "button", id: "calc-delete", class: "danger", onclick: () => removeCalc(c) }, "Delete…")] : null) : null;
    if (!admin()) {
      // viewers and operators: outputs, state and versions; the expression and parameters only to whom may see them
      put(box, head, status,
        h("p", { class: "small" }, `Targets: `, h("span", { class: "mono" }, d.targets), d.unit ? ` · unit ${d.unit}` : "",
          d.interval ? ` · every ${d.interval}` : ""),
        d.expr != null ? h("pre", { class: "mono small", id: "calc-expr-ro" }, d.expr)
          : h("p", { class: "muted small", id: "calc-expr-hidden" }, "The expression and parameters are hidden from viewers: viewers read outputs, not expressions."),
        panels(c));
      return;
    }
    const f = {
      name: h("input", { name: "name", value: d.name || "", required: true }),
      description: h("input", { name: "description", value: d.description || "" }),
      shape: h("select", { name: "shape", disabled: !!c }, Object.keys(SHAPE).map((s) => h("option", { value: s, selected: s === sh }, { series: "series (a computed point)", kpi: "kpi (a value a day)", periods: "periods (a rule)" }[s]))),
      targets: h("input", { name: "targets", class: "mono", value: d.targets || "", placeholder: hint.targets ? `e.g. ${hint.targets}` : "" }),
      inputs: h("textarea", { name: "inputs", class: "mono code short", rows: 3, placeholder: hint.inputs || "" }),
      expr: h("textarea", { name: "expr", class: "mono code", rows: 5, spellcheck: "false", placeholder: hint.expr || "" }),
      interval: h("select", { name: "interval" }, ["", "1min", "5min", "15min", "30min", "1h", "1day"].map((x) => h("option", { value: x, selected: (d.interval || "") === x }, x || "as the inputs come"))),
      fold: h("select", { name: "fold" }, ["", "mean", "sum", "max", "min", "last", "expr"].map((x) => h("option", { value: x, selected: (d.fold || "") === x }, x === "expr" ? "expr (the expression folds)" : x || "(none)"))),
      unit: h("input", { name: "unit", value: d.unit || "", style: "width:7em" }),
      precision: h("input", { name: "precision", type: "number", min: 0, max: 6, value: d.precision ?? "", style: "width:5em" }),
      params: h("textarea", { name: "params", class: "mono code short", rows: 2, placeholder: hint.params || "" }),
      rollup: h("select", { name: "rollup" }, ["sum", "mean", "weighted", "ratio", "area_mean", "worst", "min", "max", "latest", "none"].map((x) => h("option", { selected: ((d.kpi || {}).rollup || "sum") === x }, x))),
      better: h("select", { name: "better" }, ["lower", "higher"].map((x) => h("option", { selected: ((d.kpi || {}).better || "lower") === x }, x))),
      // a percentage KPI is bounded unless its calc says no (#412)
      bounded: h("select", { name: "bounded" }, [["true", "yes: 0 to 100, a figure outside is not shown"], ["false", "no: it can pass 100 or fall below 0"]]
        .map(([v, t]) => h("option", { value: v, selected: String((d.kpi || {}).bounded ?? true) === v }, t))),
      // what a weighted average or a ratio is weighed by: floor area, or another KPI (filled below from the KPIs there are)
      weight: h("select", { name: "weight" }, [h("option", { value: "" }, "choose…"), h("option", { value: "area", selected: (d.kpi || {}).weight === "area" }, "floor area"),
        (d.kpi || {}).weight && (d.kpi || {}).weight !== "area" ? h("option", { value: d.kpi.weight, selected: true }, d.kpi.weight.slice(4)) : null]),
      goal: h("input", { name: "goal", type: "number", step: "any", value: ((d.params || {}).goal || {}).default ?? ((d.kpi || {}).goal || {}).value ?? "", style: "width:7em" }),
      band: h("input", { name: "band", type: "number", step: "any", value: ((d.params || {}).goal_band || {}).default ?? ((d.kpi || {}).goal || {}).band ?? "", style: "width:6em" }),
      partial: h("select", { name: "partial" }, ["exclude", "include", "prorate"].map((x) => h("option", { selected: ((d.quality || {}).partial || "exclude") === x }, x))),
      note: h("input", { name: "note", placeholder: "what changed and why (kept with the version)" }),
      // the days a Test may run over, as the server takes them for this shape (calcs.TEST_DAYS, via GET /calcs/hints)
      days: h("select", { name: "days" }, [["1", "last day"], ["7", "last 7 days"], ["30", "last 30 days"]]
        .filter(([v]) => Number(v) <= ((C.testDays || {})[sh] || 7)).map(([v, t]) => h("option", { value: v }, t))),
    };
    f.inputs.value = inputsText(d.inputs);
    f.expr.value = d.expr || "";
    const ownParams = Object.fromEntries(Object.entries(d.params || {}).filter(([k]) => !["goal", "goal_band"].includes(k)));
    f.params.value = Object.keys(ownParams).length ? JSON.stringify(ownParams) : "";
    const msg = h("div", { class: "small", id: "calc-msg", role: "status" });
    const out = h("div", { id: "calc-test-out" });
    const isKpi = sh === "kpi", isRule = sh === "periods";
    const isPct = () => ["%", "pct", "percent", "percentage", "%rh", "pctrh", "percentrh"].includes(f.unit.value.trim().toLowerCase().replace(/ /g, ""));  // kpi_rollup.unit_name
    const weighted = () => ["weighted", "ratio"].includes(f.rollup.value);
    const boundedLabel = h("label", { id: "calc-bounded" }, "Bounded ", f.bounded);
    const weightLabel = h("label", { id: "calc-weight" }, "Weight ", f.weight, h("span", { class: "muted small", id: "calc-weight-hint" }));
    function kpiFields() {
      boundedLabel.hidden = !isPct();
      weightLabel.hidden = !weighted();
      weightLabel.lastChild.textContent = !weighted() || f.weight.value ? ""
        : f.rollup.value === "ratio" ? " pick the KPI it is a ratio over (its denominator)" : " pick floor area, or the KPI that weighs each figure";
    }
    f.unit.addEventListener("input", kpiFields);
    f.rollup.addEventListener("change", kpiFields);
    f.weight.addEventListener("change", kpiFields);
    kpiFields();
    if (isKpi) {
      api("GET", "/dashboards/_/kpis").then(({ data }) => {  // the KPIs there are: what a weight can name
        const have = new Set([...f.weight.options].map((o) => o.value));
        data.filter((n) => n !== d.name && !have.has(`kpi:${n}`)).forEach((n) => f.weight.append(h("option", { value: `kpi:${n}` }, n)));
      }).catch(() => { /* the stored one, and floor area, stay */ });
    }
    function body() {
      const b = { ...d, name: f.name.value.trim(), description: f.description.value.trim(), targets: f.targets.value.trim(),
        expr: f.expr.value, shape: f.shape.value };
      if (c) b.id = c.id;
      if (f.shape.value !== "periods") b.inputs = parseInputs(f.inputs.value);
      for (const k of ["interval", "fold"]) { if (f[k].value) b[k] = f[k].value; else delete b[k]; }
      if (f.unit.value.trim()) b.unit = f.unit.value.trim(); else delete b.unit;
      if (f.precision.value !== "") b.precision = Number(f.precision.value); else delete b.precision;
      const ps = f.params.value.trim() ? JSON.parse(f.params.value) : {};
      if (f.shape.value === "kpi") {
        b.kpi = { ...(d.kpi || {}), rollup: f.rollup.value, better: f.better.value };
        delete b.kpi.goal;
        delete b.kpi.declared;  // the server's own mark: this save declares the roll-up
        // the weight goes with weighted and ratio only: back to mean, a stored one is dropped, not sent to be refused
        delete b.kpi.weight;
        if (weighted()) {
          if (!f.weight.value || (f.rollup.value === "ratio" && f.weight.value === "area")) {
            throw new Error(f.rollup.value === "ratio" ? "Ratio needs its denominator: under Weight, pick the KPI whose figures each one is divided over (occupied hours, say)."
              : "Weighted needs a weight: under Weight, pick floor area, or the KPI whose figures weigh each one (occupied hours, say).");
          }
          b.kpi.weight = f.weight.value;
        }
        delete b.kpi.bounded;
        if (isPct()) b.kpi.bounded = f.bounded.value === "true";
        delete b.fold;
        b.fold = f.fold.value || "sum";
        if (f.goal.value !== "") b.kpi.goal = { value: Number(f.goal.value), ...(f.band.value !== "" ? { band: Number(f.band.value) } : {}) };
        b.quality = { ...(d.quality || {}), partial: f.partial.value };
      }
      b.params = ps;  // a KPI's goal goes in as kpi.goal; the server keeps it as the goal parameters
      delete b.health;
      if (f.note.value.trim()) b.note = f.note.value.trim();
      return b;
    }
    async function test() {
      put(out, h("p", { class: "muted small" }, "trying it…"));
      let b;
      try { b = body(); } catch (e) { put(out, h("p", { class: "error" }, e.message)); return; }
      try {
        const { data: r } = await api("POST", "/calcs/test", { ...b, days: Number(f.days.value) });
        showTest(out, r);
      } catch (e) { put(out, h("p", { class: "error", id: "calc-test-error" }, e.message)); }
    }
    async function save(extra = {}) {
      let b;
      try { b = body(); } catch (e) { put(msg, h("span", { class: "error" }, e.message)); return; }
      put(msg, "saving…");
      try {
        const { data: r } = await api("POST", "/calcs", { ...b, ...extra });
        put(msg, h("span", { class: "okc", id: "calc-saved" }, r.state === "unchanged" ? "Nothing changed: no new version."
          : r.state === "pending" ? `Saved as version ${r.version}, pending: it is computed beside the live one; accept it under Versions when its diff is right.`
            : `Saved: calc ${r.id}, version ${r.version}. It computes on the next pass.`), r.note ? h("span", { class: "muted" }, ` ${r.note}`) : null);
        UI.draft(key, null);
        const { data: fresh } = await api("GET", `/calcs/${r.id}`);
        await load();
        openEditor(fresh);
        $("#calc-msg").replaceWith(msg);
      } catch (e) {
        const tried = e.data && e.data.tried;
        const pend = e.data && e.data.pending;
        put(msg, h("span", { class: "error", id: "calc-save-error" }, e.message),
          tried ? [" ", h("button", { type: "button", id: "calc-save-anyway", onclick: async () => {
            const got = await uiDialog({ title: "Save over a failed sample", text: "It waits to be accepted (a new calc is saved switched off). Why is the code right?", fields: [{ name: "reason", label: "Reason" }], ok: "Save anyway" });
            if (got && got.reason.trim()) save({ override: true, reason: got.reason.trim() });
          } }, "Save anyway…")] : null,
          tried && tried.page ? [" ", h("a", { href: tried.page, id: "calc-tried-explain" }, "Explain what it tried")] : null,
          pend ? [" ", h("button", { type: "button", id: "calc-replace", onclick: () => save({ replace: true }) }, "Replace the pending version")] : null);
      }
    }
    const key = `calc.${c ? c.id : `new-${sh}`}`, was = UI.draft(key);  // each calc its own
    const form = h("form", { id: "calc-form", onsubmit: (ev) => { ev.preventDefault(); save(); } },
      h("div", { class: "row wrap" }, h("label", { class: "grow" }, "Name ", f.name), h("label", {}, "Shape ", f.shape)),
      field("Description ", f.description),
      field(isRule ? "Points it reads (filter) " : "Targets: one output per match (a filter; one equip: id==@its-id) ", f.targets),
      isRule ? null : field("Inputs, one a line: name = filter relative to the target, @ref, or calc:<id> ", f.inputs),
      field(isRule ? "Code (Python; true opens a fault) " : "Expression (pandas; several lines end with result = …) ", f.expr),
      isRule && admin() && UI.ruleFunctions ? (() => { const d = h("details", { id: "calc-rule-functions" }); UI.ruleFunctions(d, () => f.expr); return d; })() : null,
      h("div", { class: "row wrap" }, isRule ? null : [h("label", {}, "Interval ", f.interval), h("label", {}, "Fold ", f.fold)],
        h("label", {}, "Unit ", f.unit), isRule ? null : h("label", {}, "Decimals ", f.precision)),
      isKpi ? h("div", { class: "row wrap" }, h("label", {}, "Roll-up ", f.rollup), weightLabel, h("label", {}, "Better ", f.better), boundedLabel,
        h("label", {}, "Goal ", f.goal), h("label", {}, "± band ", f.band), h("label", {}, "Partial days ", f.partial)) : null,
      field("Parameters (JSON) ", f.params),
      field("Note ", f.note),
      h("div", { class: "row wrap" },
        // testing code not saved needs the grant to save code (#611): off for an admin without it, saying why
        h("button", { type: "button", id: "calc-test", onclick: test, disabled: !!UI.codeNote(), title: UI.codeNote() || null }, "Test"),
        h("label", {}, "over ", f.days),
        h("button", { type: "submit", class: "primary", id: "calc-save" }, c ? "Save a new version" : "Save"),
        msg),
      out);
    // a new calc's shape chosen: its own form, with its own examples (a rule has no Inputs, a series no Roll-up)
    if (!c) f.shape.addEventListener("change", () => { const name = f.name.value; UI.draft(key, null); openEditor(null, f.shape.value); const n = $("#calc-form [name=name]"); if (n) n.value = name; });
    form.addEventListener("input", () => UI.draft(key, { id: c ? c.id : null, shape: sh, version: c ? c.version : null, fields: UI.typed(form) }));
    if (was) {
      const w = was.fields.weight;  // a KPI to weigh by is listed only once the server has answered: it is there first
      if (w && ![...f.weight.options].some((o) => o.value === w)) f.weight.append(h("option", { value: w }, w.replace(/^kpi:/, "")));
      UI.retype(form, was.fields); kpiFields();
    }
    $("#calc-draft").hidden = true;
    put(box, head, status, UI.codeNote() ? h("p", { class: "warn small code-note" }, UI.codeNote()) : null,
      was ? h("p", { class: "small", id: "calc-restored" }, `Your unsaved changes are back${c && was.version !== c.version ? `; they were typed over version ${was.version}, and it is at version ${c.version} now` : ""}. `,
        h("button", { type: "button", onclick: () => { UI.draft(key, null); openEditor(c, sh); } }, "Discard them")) : null,
      form, panels(c));
    box.scrollIntoView({ block: "start" });
  }
  function showTest(el, r) {
    if (r.shape === "periods") {  // the rule over the period chosen, every unit: what it judged and what it could not
      const s = (x, d = "") => String(x == null ? d : x);
      const cov = r.covered && typeof r.covered === "object" ? r.covered : {};
      const v = r.verdict && typeof r.verdict === "object" ? r.verdict : {};
      const judged = Array.isArray(v.judged) ? v.judged : [], nj = Array.isArray(v.not_judged) ? v.not_judged : [];
      put(el, r.ok ? null : h("p", { class: "error", id: "calc-test-error" }, s(r.error, "failed")),
        cov.says ? h("p", { class: "small", id: "calc-test-covered" }, s(cov.says)) : null,
        cov.short ? h("p", { class: "warn small", id: "calc-test-short" }, s(cov.short)) : null,
        r.ok ? h("div", { id: "calc-test-ok" }, (Array.isArray(v.says) ? v.says : []).map((x, i) => h("p", { class: i ? "small warn" : "small okc" }, s(x)))) : null,
        judged.length ? h("table", { class: "grid small", id: "calc-test-judged" }, h("tbody", {},
          h("tr", {}, h("th", {}, "judged"), h("th", {}, "site"), h("th", {}, "in fault"), h("th", {}, "hours")),
          judged.slice(0, 50).map((x) => h("tr", {}, h("td", {}, s(x.dis)), h("td", {}, s(x.site_dis)), h("td", {}, x.fault ? "yes" : "no"),
            h("td", { class: "num" }, x.hours == null ? "" : s(x.hours)))))) : null,
        nj.length ? h("table", { class: "grid small", id: "calc-test-not-judged" }, h("tbody", {},
          h("tr", {}, h("th", {}, "not judged"), h("th", {}, "site"), h("th", {}, "why")),
          nj.slice(0, 50).map((x) => h("tr", {}, h("td", {}, s(x.dis)), h("td", {}, s(x.site_dis)), h("td", {}, s(x.why, "not judged")))))) : null);
      return;
    }
    if (!r.ok) {
      put(el, h("p", { class: "error", id: "calc-test-error" }, `Tried on ${r.dis || r.target || "?"}: ${r.error}`),
        (r.left_out || []).length ? h("p", { class: "small muted" }, `Left out: ${r.left_out.map((x) => `${x.dis || x.target}: ${x.why.join("; ")}`).join(" · ")}`) : null);
      return;
    }
    const last = r.v.length ? r.v[r.v.length - 1] : null;
    const chart = h("div", { class: "chart", id: "calc-test-chart", style: "height:220px" });
    put(el, h("p", { class: "okc small", id: "calc-test-ok" }, `${plural(r.values, "value")} on ${r.dis} (${r.start} to ${r.end}), the last ${last == null ? "empty" : last} ${r.unit || ""}; `,
      `fits ${plural(r.targets, "target")}${(r.left_out || []).length ? `, ${r.left_out.length} left out` : ""}. Nothing is stored.`), chart);
    window.BalerChart.draw(chart, [{ name: `${r.dis} (test)`, unit: r.unit || "", t: Float64Array.from(r.t), v: Float64Array.from(r.v, (x) => (x == null ? NaN : x)) }], { zone: r.tz });
  }
  // switched off: it stops computing; its points and what they hold stay, and it can be switched on again
  async function switchOff(c) {
    const got = await uiDialog({ title: `Switch off ${c.name}`, body: h("p", {}, "It stops computing from now on. Its points and the values they already hold stay, and you can switch it on again at any time."),
      fields: [{ name: "reason", label: "Why (the site may require a reason)" }], ok: "Switch off" });
    if (!got) return;
    try { await api("POST", `/calcs/${c.id}/switch`, { on: false, reason: got.reason }); } catch (e) { notify(e.message); return; }
    await load();
    openEditor((await api("GET", `/calcs/${c.id}`)).data);
  }
  // delete: the box says first what goes with it and what stays (the server words it), and what reads it
  async function removeCalc(c) {
    let r;
    try { ({ data: r } = await api("GET", `/calcs/${c.id}/removal`)); } catch (e) { notify(e.message); return; }
    const says = h("div", { id: "calc-delete-says" }, r.says.map((x) => h("p", {}, x)));
    if (r.blocked) { await uiDialog({ title: `${c.name} cannot be deleted yet`, body: [says, h("p", { class: "error" }, r.blocked)], ok: "Close", cancel: null }); return; }
    const got = await uiDialog({ title: `Delete ${c.name}?`, body: says, fields: [{ name: "reason", label: "Why (the site may require a reason)" }], ok: "Delete", danger: true });
    if (!got) return;
    try { await api("DELETE", `/calcs/${c.id}?force=${r.used_by.length ? "true" : "false"}${got.reason.trim() ? `&reason=${encodeURIComponent(got.reason.trim())}` : ""}`); } catch (e) { notify(e.message); return; }
    notify(`${c.name} is deleted. It is kept for ${r.kept_days} days under Deleted calculations.`, "done");
    $("#calc-editor").hidden = true;
    await load();
  }
  // what was deleted and can still be brought back
  async function deletedList(box) {
    let rows;
    try { ({ data: rows } = await api("GET", "/calcs/deleted")); } catch { return; }
    if (!rows.length || C.view === "library") return;
    put(box, h("h2", { class: "sub" }, "Deleted calculations"), h("table", { class: "grid small", id: "calc-deleted" },
      h("thead", {}, h("tr", {}, ["Calc", "Deleted", "Kept until", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows.map((d) => h("tr", { "data-calc": d.id },
        h("td", {}, d.name), h("td", {}, `${fmtEpoch(d.deleted_at)} by ${d.deleted_by || "?"}${d.reason ? `: ${d.reason}` : ""}`),
        h("td", {}, fmtEpoch(d.restorable_until)),
        h("td", {}, admin() ? h("button", { type: "button", class: "calc-restore", onclick: async () => {
          const why = await reasonFor(`Restore ${d.name}`);
          if (why === null) return;
          try { await api("POST", `/calcs/deleted/${d.id}/restore`, { reason: why || undefined }); } catch (e) { notify(e.message); return; }
          notify(`${d.name} is back.`, "done");
          await load();
        } }, "Restore") : null))))));
  }
  async function switchOn(c) {
    const got = await uiDialog({ title: `Switch on ${c.name}`, fields: [{ name: "reason", label: "Why (the site may require a reason)" }], ok: "Switch on" });
    if (!got) return;
    try { await api("POST", `/calcs/${c.id}/switch`, { on: true, reason: got.reason }); } catch (e) { notify(e.message); return; }
    await load();
    openEditor((await api("GET", `/calcs/${c.id}`)).data);
  }

  // the panels under the editor: versions, parameters, Explain, runs
  function panels(c) {
    if (!c) return null;
    const v = h("div", { class: "calc-panel", id: "calc-versions" }), p = h("div", { class: "calc-panel", id: "calc-params" }),
      x = h("div", { class: "calc-panel", id: "calc-explain-form" }), r = h("div", { class: "calc-panel", id: "calc-runs" });
    versions(c, v);
    if (editor()) params(c, p);
    explainForm(c, x);
    runs(c, r);
    return [v, p, x, r];
  }
  async function reasonFor(what) {
    const got = await uiDialog({ title: what, text: "The reason goes in the calc's audit (some sites require one).", fields: [{ name: "reason", label: "Reason" }], ok: what.split(" ")[0] });
    return got === null ? null : got.reason.trim();
  }
  async function versions(c, el) {
    let vs;
    try { ({ data: vs } = await api("GET", `/calcs/${c.id}/versions`)); } catch (e) { put(el, h("p", { class: "error" }, e.message)); return; }
    const act = (ver, what, label, extra = {}) => h("button", { type: "button", class: `v-${what}`, "data-version": ver.version, onclick: async () => {
      const why = await reasonFor(`${label} version ${ver.version}`);
      if (why === null) return;
      try {
        const { data: res } = await api("POST", `/calcs/${c.id}/versions/${ver.version}/${what}`, { reason: why || undefined, ...extra });
        notify(`${label}: ${res.how || res.says || res.state || "done"}`, "done");
      } catch (e) { notify(e.message); }
      await load();
      openEditor((await api("GET", `/calcs/${c.id}`)).data);
    } }, label);
    const diffBox = h("div", { id: "calc-diff" }), codeBox = h("div", { id: "calc-code" });
    // which version is live, always: while a new one (or a rollback) is being computed beside it, the live one stays live
    const wait = vs.find((x) => x.state === "pending");
    const back = wait && /^rollback to version (\d+)/.exec(wait.note || "");
    const live = h("p", { class: "small", id: "calc-live" }, h("b", {}, `Version ${c.version} is live.`),
      wait ? ` ${back ? `The rollback to version ${back[1]} is being computed as version ${wait.version}` : `Version ${wait.version} is being computed`} beside it; version ${c.version} stays live until ${wait.version} is accepted.` : "");
    put(el, h("h3", {}, "Versions"), live, h("table", { class: "grid small", id: "calc-versions-table" },
      h("thead", {}, h("tr", {}, ["Version", "State", "Saved", "Note", "Computed", ""].map((t) => h("th", {}, t)))),
      h("tbody", {}, vs.slice().reverse().map((ver) => h("tr", { "data-version": ver.version, "data-state": ver.state },
        h("td", {}, `v${ver.version}`), h("td", {}, ver.state), h("td", {}, `${fmtEpoch(ver.saved_at)} by ${ver.saved_by || "?"}`),
        h("td", {}, ver.note || ""), h("td", { class: "small" }, ver.progress ? ver.progress.says : ver.stage ? ver.stage.state : ""),
        h("td", {}, editor() ? [h("button", { type: "button", class: "v-code", onclick: () => code(c, ver.version, vs, codeBox) }, "Code"), " "] : null,
          ver.state === "pending" && editor() ? h("button", { type: "button", class: "v-diff", onclick: () => diff(c, ver.version, diffBox) }, "Diff") : null,
          ver.state === "pending" && admin() ? [" ", act(ver, "accept", "Accept"), " ", act(ver, "reject", "Reject")] : null,
          ver.state === "superseded" && admin() ? act(ver, "rollback", "Roll back to") : null))))),
    diffBox, codeBox);
  }
  // one version's code as text, and against any other version of the calc: a line only in one is marked
  async function code(c, ver, vs, el, against = "") {
    let d;
    try { ({ data: d } = await api("GET", `/calcs/${c.id}/versions/${ver}/code${against ? `?against=${against}` : ""}`)); } catch (e) { put(el, h("p", { class: "error" }, e.message)); return; }
    const pick = h("select", { id: "calc-code-against" }, h("option", { value: "" }, "no other version"),
      vs.filter((x) => x.version !== ver).map((x) => h("option", { value: x.version, selected: String(x.version) === String(against) }, `version ${x.version}${x.version === c.version ? " (live)" : ""}`)));
    pick.onchange = () => code(c, ver, vs, el, pick.value);
    put(el, h("div", { class: "card", id: "calc-code-card" },
      h("p", { class: "small" }, h("b", {}, `Version ${d.version}`), ` (${d.state}), saved ${fmtEpoch(d.saved_at)} by ${d.saved_by || "?"}${d.note ? `: ${d.note}` : ""}. Compare with `, pick),
      d.against == null ? h("pre", { class: "mono small", id: "calc-code-text" }, d.text)
        : d.same ? h("p", { class: "small", id: "calc-code-same" }, `Version ${d.version} and version ${d.against} say the same.`)
          : h("pre", { class: "mono small", id: "calc-code-diff" }, d.diff.map((l) => h("div", { class: l[0] === "+" ? "okc" : l[0] === "-" ? "error" : "muted" }, l)))));
  }
  async function diff(c, ver, el) {
    let d;
    try { ({ data: d } = await api("GET", `/calcs/${c.id}/diff?version=${ver}`)); } catch (e) { put(el, h("p", { class: "error" }, e.message)); return; }
    const nj = d.not_judged || {};
    const lines = d.shape === "periods"
      ? [`Version ${d.version} against ${d.from_version}: adds ${d.added ?? "?"}, removes ${d.removed ?? "?"}, changes ${d.changed ?? "?"} periods.`]
      : [`Version ${d.version} against ${d.from_version}: ${d.targets_changed} of ${d.targets} targets change, ${d.samples_changed} values move by more than ${d.tolerance}.`];
    if (d.shape === "kpi" && d.totals) lines.push(`Days changed: ${d.days_changed}; total ${d.totals.old} → ${d.totals.new}.`);
    // which units and periods it adds or removes, by name (not only how many)
    const when = (p) => `${fmtEpoch(p.start)} to ${p.open ? "now" : fmtEpoch(p.end)}`;
    const named = (title, rows, say) => rows && rows.length ? h("div", { class: `diff-list`, "data-list": title },
      h("p", { class: "small" }, h("b", {}, `${title} (${rows.length}${rows.length >= 200 ? " or more" : ""})`)),
      h("ul", { class: "small" }, rows.slice(0, 50).map((r) => h("li", {}, say(r))),
        rows.length > 50 ? h("li", { class: "muted" }, `and ${rows.length - 50} more`) : null)) : null;
    const lists = d.shape === "periods" ? [named("Periods it adds", d.added_periods, (p) => `${p.dis}: ${when(p)}`),
      named("Periods it removes", d.removed_periods, (p) => `${p.dis}: ${when(p)}`),
      named("Periods it changes", d.changed_periods, (p) => `${p.dis}: ${when(p)}`)]
      : [named("Units it adds", d.targets_added, (t) => t.dis), named("Units it drops", d.targets_dropped_dis, (t) => t.dis)];
    if (nj.errors) lines.push(`${nj.errors} steps not computed: ${nj.message || ""}`);
    const chart = d.chart ? h("div", { class: "chart", style: "height:200px", id: "calc-diff-chart" }) : null;
    put(el, h("div", { class: "card", id: "calc-diff-card" }, lines.map((l) => h("p", { class: "small" }, l)), lists,
      (d.rows || []).length ? h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Target", "Changed", "Median change", "Largest"].map((t) => h("th", {}, t)))),
        h("tbody", {}, d.rows.slice(0, 50).map((r) => h("tr", {}, h("td", {}, r.dis), h("td", { class: "num" }, String(r.changed)),
          h("td", { class: "num" }, String(r.median_change)), h("td", { class: "num" }, String(r.largest_change)))))) : null,
      chart ? [h("p", { class: "small muted" }, `Old against new on ${d.chart.dis}, the target that changed most:`), chart] : null));
    if (chart) window.BalerChart.draw(chart, [
      { name: "live", unit: "", t: Float64Array.from(d.chart.t), v: Float64Array.from(d.chart.old, (x) => (x == null ? NaN : x)) },
      { name: `version ${d.version}`, unit: "", t: Float64Array.from(d.chart.t), v: Float64Array.from(d.chart.new, (x) => (x == null ? NaN : x)) }], { zone: d.chart.tz });
  }
  async function params(c, el) {
    const asked = C.tuneSite;  // #572: opened from a finding's "Tune this rule": the form is on its site
    C.tuneSite = null;
    if (asked) setTimeout(() => el.scrollIntoView({ block: "start" }), 0);
    let t;
    try { ({ data: t } = await api("GET", `/calcs/${c.id}/params`)); } catch (e) { put(el, h("p", { class: "muted small" }, e.message)); return; }
    const names = t.params.map((p) => p.name);
    if (!names.length) { put(el, h("h3", {}, "Parameters"), h("p", { class: "muted small" }, "This calc declares no parameters.")); return; }
    const byName = Object.fromEntries(t.params.map((p) => [p.name, p]));
    const shown = (v) => (v == null ? "–" : String(v));
    const where = (o) => (o.scope === "portfolio" ? "every site" : o.scope === "equipType" ? `equip type ${o.ref}`
      : o.scope === "site" ? (o.dis || o.ref) : `${o.dis || o.ref}${o.site_dis ? ` (${o.site_dis})` : ""}`);
    // every override, with its site, the default beside it, who set it and when: one saved as 0 by a cleared box
    // (#467) looks like any other, so each one is listed and can be removed
    const remove = (o) => h("button", { type: "button", class: "override-remove", onclick: async () => {
      const why = await reasonFor(`Remove the override of ${o.param} for ${where(o)}`);
      if (why === null) return;
      try {
        await api("POST", `/calcs/${c.id}/params`, { param: o.param, scope: o.scope, ref: o.scope === "portfolio" ? null : o.ref, clear: true, reason: why || undefined });
        notify(`Removed: ${where(o)} is back on the default ${o.param} (${shown(o.default)}).`, "done");
      } catch (e) { notify(e.message); }
      params(c, el);
    } }, "Remove");
    const overrides = t.overrides.length ? h("table", { class: "grid small", id: "calc-overrides" },
      h("thead", {}, h("tr", {}, ["Parameter", "Where", "Site", "Value", "Default", "Set by", "When", "Reason", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, t.overrides.map((o) => h("tr", { "data-param": o.param, "data-scope": o.scope, "data-ref": o.ref },
        h("td", {}, o.param), h("td", { class: "override-where" }, o.gone ? `${o.ref} (no longer in the model)`
          : { site: "the whole site", equip: o.dis || o.ref, equipType: `equip type ${o.ref}`, portfolio: "every site" }[o.scope]),
        h("td", { class: "override-site" }, o.site_dis || "–"),
        h("td", { class: "num override-value" }, shown(o.value)), h("td", { class: "num override-default" }, shown(o.default)),
        h("td", {}, o.who || "?"), h("td", {}, fmtEpoch(o.at)), h("td", {}, o.reason || ""),
        h("td", {}, admin() ? remove(o) : null)))))
      : h("p", { class: "muted small", id: "calc-overrides-none" }, "No overrides: every target uses the defaults.");
    const form = admin() ? (() => {
      const param = h("select", { name: "param" }, names.map((n) => h("option", {}, n)));
      const scope = h("select", { name: "scope" }, ["site", "equip", "equipType", "portfolio"].map((s) => h("option", {}, s)));
      const twice = new Set(t.sites.map((s) => s.dis).filter((n, i, all) => all.indexOf(n) !== i));  // two sites of one name: and their ids
      const site = h("select", { name: "site" }, t.sites.map((s) => h("option", { value: s.id }, twice.has(s.dis) ? `${s.dis} (${s.id})` : s.dis)));
      const ref = h("input", { name: "ref", placeholder: "the equip's id (e.g. @ahu-1), or a marker for equip type", class: "mono", hidden: true });
      const text = h("input", { name: "value", style: "width:8em" });
      const yesNo = h("select", { name: "value-bool", hidden: true }, h("option", {}, "true"), h("option", {}, "false"));
      const reason = h("input", { name: "reason", placeholder: "why" });
      const m = h("span", { class: "small error", id: "calc-param-msg" });
      const kind = () => (byName[param.value] || {}).type;
      const sync = () => {
        site.hidden = scope.value !== "site";
        ref.hidden = !["equip", "equipType"].includes(scope.value);
        yesNo.hidden = kind() !== "bool";
        text.hidden = kind() === "bool";
      };
      param.onchange = sync;
      scope.onchange = sync;
      if (asked && t.sites.some((s) => s.id === asked)) { scope.value = "site"; site.value = asked; }
      sync();
      return h("form", { class: "row wrap", id: "calc-param-form", onsubmit: async (ev) => {
        ev.preventDefault();
        m.textContent = "";
        const typed = text.value.trim();
        if (kind() !== "bool" && !typed) { m.textContent = "Give a value. A blank is not 0 (type 0 for 0); to go back to the default, remove the override."; return; }
        // a plain decimal number (1e3 too) goes as a number; anything else ("0x10", "abc") exactly as typed, for the
        // server to refuse in words: Number() would read "0x10" as 16
        const plain = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/.test(typed) && Number.isFinite(Number(typed));
        const val = kind() === "bool" ? yesNo.value === "true" : ["number", "duration"].includes(kind()) && plain ? Number(typed) : text.value;
        const where = scope.value === "portfolio" ? null : scope.value === "site" ? site.value : ref.value.trim().replace(/^@/, "");
        try {
          await api("POST", `/calcs/${c.id}/params`, { param: param.value, scope: scope.value, ref: where, value: val, reason: reason.value });
          params(c, el);
        } catch (e) { m.textContent = e.message; }
      } }, h("label", {}, "Set ", param), h("label", {}, "for ", scope), site, ref, h("label", {}, "to ", text, yesNo), reason,
        h("button", { type: "submit" }, "Set override"), m);
    })() : null;
    put(el, h("h3", {}, "Parameters and their effective values"),
      h("table", { class: "grid small", id: "calc-effective" },
        h("thead", {}, h("tr", {}, ["Target", "Site", ...names].map((x) => h("th", {}, x)))),
        h("tbody", {}, t.rows.map((r) => h("tr", { "data-target": r.target }, h("td", {}, r.dis), h("td", { class: "calc-row-site" }, r.site_dis || "–"),
          names.map((n) => { const v = r.values[n] || {}; return h("td", { title: v.source || "" }, `${v.value ?? "–"}`, h("div", { class: "muted small" }, v.source || "")); }))))),
      h("h3", {}, "Overrides"), overrides, form);
  }
  async function runs(c, el) {
    let rs;
    try { ({ data: rs } = await api("GET", `/calcs/${c.id}/runs`)); } catch { return; }
    put(el, h("details", { id: "calc-runs-details" }, h("summary", {}, `Runs (last ${rs.length})`),
      h("table", { class: "grid small" }, h("tbody", {}, rs.slice(0, 20).map((r) => h("tr", { class: r.ok ? "" : "fails" },
        h("td", {}, fmtEpoch(r.started_at)), h("td", {}, `v${r.version}`), h("td", { class: "num" }, `${r.seconds} s`),
        h("td", { class: "num" }, `${r.rows ?? 0} rows`), h("td", { class: r.ok ? "" : "error" }, r.ok ? (r.catchup ? "ok (catching up)" : "ok") : r.error)))))));
  }

  // ------------------------------------------------------------ Explain
  function explainForm(c, el) {
    if (c.shape === "periods") {
      const pid = h("input", { name: "period", placeholder: "a period's id (alarm id)", style: "width:12em" });
      put(el, h("h3", {}, "Explain"), h("form", { class: "row wrap", onsubmit: (ev) => { ev.preventDefault(); explain(c.id, { period: pid.value }); } },
        pid, h("button", { type: "submit" }, "Explain this period")));
      return;
    }
    const target = h("input", { name: "target", placeholder: "target id (blank: the first)", class: "mono" });
    // read in the target's zone once the server has said which target that is, else the pages'; the box names it (#607)
    let tz = null, asked = 0, ready;
    const at = h("input", { name: "at", type: "datetime-local", value: BalerChart.wall(Date.now()), required: true });
    const what = c.shape === "kpi" ? "the day of" : "at", zone = h("span", {});
    const say = (dis) => { zone.textContent = `${what} (${BalerChart.fmtTime(Date.now(), true, tz).slice(17)}${dis ? `, ${dis}'s clock` : ""}) `; };
    at.addEventListener("input", () => { at.dataset.typed = "1"; });
    const findZone = async () => {
      const n = ++asked;
      const qs = new URLSearchParams({ zone: "1", target: target.value.replace(/^@/, "") });
      let got = null;
      try { ({ data: got } = await api("GET", `/calcs/${c.id}/explain?${qs}`)); } catch { /* no one target yet: the pages' zone */ }
      if (n !== asked) return;
      tz = got && got.tz;
      if (!at.dataset.typed) at.value = BalerChart.wall(Date.now(), tz);  // now, on that clock; a time typed is left as typed
      say(got && got.dis);
    };
    target.addEventListener("change", () => { ready = findZone(); });
    say();
    ready = findZone();
    put(el, h("h3", {}, "Explain"), h("form", { class: "row wrap", id: "calc-explain-ask", onsubmit: async (ev) => {
      ev.preventDefault();
      await ready;  // Enter in the target box: its zone first, as the time is read in it
      explain(c.id, { target: target.value.replace(/^@/, ""), at: String(BalerChart.unwall(at.value, tz)) });
    } }, target, h("label", {}, zone, at), h("button", { type: "submit" }, "Explain")));
  }
  const at = (pairs, ms) => { let v = null; for (const [t, x] of pairs || []) { if (t <= ms) v = x; else break; } return v; };
  async function explain(cid, q) {
    const box = $("#calc-explain");
    box.hidden = false;
    put(box, h("p", { class: "muted" }, "explaining…"));
    const qs = new URLSearchParams();
    if (q.period) qs.set("period", q.period); else { if (q.target) qs.set("target", q.target); qs.set("at", q.at); }
    let e;
    try { ({ data: e } = await api("GET", `/calcs/${cid}/explain?${qs}`)); } catch (err) { put(box, h("h2", { class: "sub" }, "Explain"), h("p", { class: "error", id: "explain-error" }, err.message)); return; }
    const c = e.calc;
    const fmtIso = (s) => (s ? BalerChart.fmtTime(BalerChart.parse(s), true, e.tz) : "");  // the target's zone, as its chart here
    const close = h("button", { type: "button", onclick: () => { box.hidden = true; } }, "Close");
    const headline = h("div", { class: "row wrap" }, h("h2", { class: "sub grow", id: "explain-title" },
      `Explain: ${c.name} (calc ${c.id}, version ${c.version})${e.dis ? ` on ${e.dis}` : ""}${q.day ? `, day ${q.day}` : ""}`), close);
    if (e.period) {
      put(box, headline, c.expr != null ? h("pre", { class: "mono small" }, c.expr) : null,
        h("p", {}, `Period ${e.period.id}: ${fmtIso(e.period.start)} to ${fmtIso(e.period.end) || "open"} (${e.period.hours} h): ${e.period.message || ""}`),
        h("p", { class: "small muted" }, `${e.readings.count} readings of ${e.period.point}; ${e.note}`));
      box.scrollIntoView({ block: "start" });
      return;
    }
    if (e.problems) { put(box, headline, h("p", { class: "error" }, `Not bound: ${e.problems.join("; ")}`)); return; }
    const ms = e.result ? e.result.at_ms : Number(q.at);
    const series = [...Object.entries(e.used || {}).map(([k, v]) => [k, "input, as used", v]),
      ...Object.entries(e.steps || {}).map(([k, v]) => [k, "step", v])].filter(([, , v]) => Array.isArray(v));
    const [asked, there] = q.at ? [BalerChart.fmtTime(Number(q.at), true), BalerChart.fmtTime(Number(q.at), true, e.tz)] : [];
    const chart = h("div", { class: "chart", id: "explain-chart", style: "height:220px" });
    put(box, headline,
      c.expr != null ? h("pre", { class: "mono small", id: "explain-expr" }, c.expr) : h("p", { class: "muted small" }, "(the expression is hidden from viewers)"),
      asked !== there ? h("p", { class: "small", id: "explain-asked" }, `Asked for ${asked}, which is ${there} at the target.`) : null,
      h("p", { class: "small" }, `Span ${fmtIso(e.span.start)} to ${fmtIso(e.span.end)}; inputs read from ${fmtIso(e.read_from)}.`),
      e.error ? h("p", { class: "error", id: "explain-failed" }, `It fails here: ${e.error}`) : null,
      e.result ? h("p", { id: "explain-result" }, h("b", {}, `Result at ${fmtIso(e.result.at)}: ${e.result.value}`)) : null,
      h("table", { class: "grid small", id: "explain-bound" }, h("thead", {}, h("tr", {}, ["Input", "Bound to"].map((x) => h("th", {}, x)))),
        h("tbody", {}, Object.entries(e.bound || {}).map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", { class: "mono" }, Array.isArray(v) ? v.join(", ") : String(v ?? "")))))),
      e.params && Object.keys(e.params).length ? h("table", { class: "grid small", id: "explain-params" },
        h("thead", {}, h("tr", {}, ["Parameter", "Value", "From"].map((x) => h("th", {}, x)))),
        h("tbody", {}, Object.entries(e.params).map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", {}, String(v.value)), h("td", { class: "small" }, String(v.source ?? "default")))))) : null,
      series.length ? h("table", { class: "grid small", id: "explain-moment" }, h("thead", {}, h("tr", {}, ["Name", "What", "At the moment asked"].map((x) => h("th", {}, x)))),
        h("tbody", {}, series.map(([k, what, v]) => h("tr", {}, h("td", {}, k), h("td", {}, what), h("td", { class: "num" }, String(at(v, ms) ?? "–")))))) : null,
      e.quality ? h("p", { class: "small", id: "explain-coverage" }, `Coverage ${e.quality.coverage ?? "–"}`) : null,
      (e.masked || []).length ? h("p", { class: "small" }, `Masked: ${e.masked.map((m) => `${m.point} ${fmtIso(m.start)}–${fmtIso(m.end) || "open"} (${m.fault})`).join("; ")}`) : null,
      series.length ? chart : null);
    if (series.length) window.BalerChart.draw(chart, series.map(([k, , v]) => ({ name: k, unit: "", t: Float64Array.from(v, (p) => p[0]), v: Float64Array.from(v, (p) => (p[1] == null ? NaN : p[1])) })), { zone: e.tz });
    box.scrollIntoView({ block: "start" });
  }

  // ------------------------------------------------------------ on a point: the calc that computes it
  async function pointStatus(r, el) {
    const id = typeof r.calcId === "object" ? r.calcId.val : r.calcId;
    // this servers calc only on its own output: a point pulled from another server carries that servers calcId
    if (!String(r.id && r.id.val ? r.id.val : r.id).replace(/^@/, "").startsWith(`urn:point:calc~2F${id}~2F`)) return;
    let c;
    try { ({ data: c } = await api("GET", `/calcs/${id}`)); } catch { return; }
    const bad = !["ok", "slow"].includes(c.status.state);
    put(el, h("p", { class: bad ? "warn point-calc-state" : "muted point-calc-state" }, `Computed by `, h("a", { href: `#calcs/${c.shape}` }, c.name),
      ` (calc ${c.id}): `, stateBadge(c.status), " ", c.status.says));
  }

  // ------------------------------------------------------------ the simple case (design H): from an equip
  async function simple(equip, panel) {
    const eqId = String(equip.id && equip.id.val ? equip.id.val : equip.id).replace(/^@/, "");
    const eqDis = equip.dis || eqId;
    let pts;
    try { ({ rows: pts } = await (async () => { const { data } = await api("GET", `/api/read?filter=${encodeURIComponent(`point and his and equipRef==@${eqId}`)}`); return data; })()); }
    catch (e) { notify(e.message); return; }
    pts = (pts || []).filter((p) => !p.computed);
    // short names from dis, less the equip's name: "AHU-1 flow" → flow
    const used = new Set();
    const named = pts.map((p) => {
      const ref = String(p.id.val);
      const pd = String(p.dis || ref);
      let cut = 0;  // the equip's name, or the part of it the point's name starts with ("S1.M" and "S1.KWH": "S1.")
      if (pd.startsWith(eqDis)) cut = eqDis.length;
      else for (let i = 0; i < Math.min(pd.length, eqDis.length) && pd[i] === eqDis[i]; i++) if (" .-_/".includes(pd[i])) cut = i + 1;
      let n = pd.slice(cut).trim().toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^_+|_+$/g, "") || "p";
      if (/^[0-9]/.test(n)) n = "p_" + n;
      let k = n, i = 2;
      while (used.has(k)) k = `${n}_${i++}`;
      used.add(k);
      return { name: k, ref, rec: p };
    });
    const name = h("input", { name: "name", id: "simple-name", placeholder: "airflow ratio", required: true });
    const expr = h("input", { name: "expr", id: "simple-expr", class: "mono", placeholder: named.length > 1 ? `${named[0].name} / ${named[1].name} * 100` : "" });
    const unit = h("input", { name: "unit", id: "simple-unit", style: "width:6em", placeholder: "%" });
    const out = h("div", { id: "simple-out" });
    const msg = h("div", { class: "small", id: "simple-msg" });
    const inputsOf = (text) => Object.fromEntries(named.filter((x) => new RegExp(`\\b${x.name}\\b`).test(text)).map((x) => [x.name, "@" + x.ref]));
    const def = () => ({ name: name.value.trim(), shape: "series", targets: `id==@${eqId}`, inputs: inputsOf(expr.value), expr: expr.value.trim(),
      ...(unit.value.trim() ? { unit: unit.value.trim() } : {}) });
    const preview = async () => {
      put(out, h("p", { class: "muted small" }, "computing 7 days…"));
      try { const { data: r } = await api("POST", "/calcs/test", { ...def(), name: def().name || "preview", days: 7 }); showTest(out, r); }
      catch (e) { put(out, h("p", { class: "error", id: "calc-test-error" }, e.message)); }
    };
    const save = async () => {
      try {
        const { data: r } = await api("POST", "/calcs", def());
        put(msg, h("span", { class: "okc", id: "simple-saved" }, `Saved as calc ${r.id}: it backfills on the next pass. `),
          h("a", { href: "#calcs/series" }, "See it in Calculations"));
        similar(r.id);
      } catch (e) { put(msg, h("span", { class: "error" }, e.message)); }
    };
    // "use on every similar equip": the equip's markers as the targets, each input as its point's markers
    const markers = (rec) => Object.keys(rec).filter((k) => rec[k] && rec[k]._kind === "marker" && !["his", "point", "equip", "cur", "writable", "computed"].includes(k));
    async function similar(cid) {
      const tf = markers(equip).concat("equip").join(" and ");
      const ins = Object.fromEntries(Object.keys(inputsOf(expr.value)).map((k) => [k, markers(named.find((x) => x.name === k).rec).join(" and ")]));
      let fits = "?";
      try { const { data: b } = await api("POST", "/calcs/bind", { ...def(), id: cid, targets: tf, inputs: ins }); fits = (b.bound || []).filter((x) => !(x.problems || []).length).length; } catch { /* said below */ }
      msg.append(h("div", { class: "small", id: "simple-similar" }, `Use on every similar equip: targets `, h("span", { class: "mono" }, tf), ` fits ${fits} equips here. `,
        h("button", { type: "button", id: "simple-similar-go", onclick: async () => {
          try {
            const { data: r } = await api("POST", "/calcs", { ...def(), id: cid, targets: tf, inputs: ins, note: "used on every similar equip" });
            notify(`Calc ${cid} now runs on every similar equip (version ${r.version}${r.state === "pending" ? ", pending: accept it in Calculations" : ""})`, "done");
          } catch (e) { notify(e.message); }
        } }, "Make it a calc for all of them")));
    }
    put(panel, h("div", { class: "card", id: "simple-card" }, h("h3", {}, `New computed point on ${eqDis}`),
      h("p", { class: "small muted" }, "Points here: ", named.flatMap((x, i) => [i ? ", " : "", h("code", {}, x.name)])),
      h("div", { class: "row wrap" }, h("label", { class: "grow" }, "Name", name), h("label", { class: "grow" }, "Expression", expr), h("label", {}, "Unit", unit)),
      h("div", { class: "row" }, h("button", { type: "button", id: "simple-preview", onclick: preview }, "Preview 7 days"),
        h("button", { type: "button", class: "primary", id: "simple-save", onclick: save }, "Save"), msg),
      out));
  }

  window.BalerCalcs = { enter, pointStatus, simple, capacity, explain };
})();
