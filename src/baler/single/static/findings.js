// Findings (research file 15): the morning view ("Today", §5) and the findings list and record (§2, §3, §4).
// Built with h() only: nothing a person typed, or the server sent, goes into innerHTML. A viewer sees the same
// pages without the action buttons, and is told who can act.
(function () {
  "use strict";
  const UI = window.BalerUI;
  // what each kind of kept evidence is called on the page (#576)
  const KIND_WORDS = { creation: "Evidence when first found", recurrence: "Evidence when it came back", verification: "Evidence after the fix",
    recompute: "Evidence worked out again", history: "Evidence from past readings" };
  const kindWords = (k) => (Object.hasOwn(KIND_WORDS, k) ? KIND_WORDS[k] : `${k[0].toUpperCase()}${k.slice(1)} evidence`);
  const { h, api, notify, uiDialog } = UI;
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => [...document.querySelectorAll(sel)];
  const gen = {};
  const latest = (k) => { const g = (gen[k] = (gen[k] || 0) + 1); return () => gen[k] === g; };
  const canAct = () => ["operator", "admin"].includes(UI.role());
  let SITE = null;  // the site the morning view shows (its URI)

  // #478: a finding's cost now: its whole fault's, from its start to its end or now, said with that period (the
  // server's findings.costs, the same pricing fault history and the dashboard use); not costed only with its reason
  // #476: the hours actually priced, a yearly figure only from a representative period, a range where no schedule is
  // known, and the days the site calendar has the period closed
  const costLine = (c) => (!c ? null : h("div", { id: "finding-cost" }, h("p", { class: c.costed ? "" : "muted" }, h("b", {}, "Cost: "),
    c.costed ? [`${UI.priced(c.cost, c.currency)} ${c.period.words}`,
      ` (${c.hours_priced != null && c.hours_priced !== c.hours ? `${c.hours_priced} of ${c.hours} h in fault priced` : `${c.hours} h in fault`}${c.estimated ? ", estimated" : ""})`,
      c.partial ? `; partial: ${c.partial}` : "", c.shared_with ? `; ${c.shared_hours} h of its energy counted under ${c.shared_with.join(", ")}` : "",
      c.per_day_words ? h("span", { class: "cost-week" }, `; ${c.per_day_words}`) : "",  // #476 review H4: Today's per-day figure
      c.year_words ? h("span", { class: "cost-year" }, `; ${c.year_words}`) : "",
      c.formula ? h("span", { class: "small muted cost-formula" }, ` · ${c.formula}`) : ""]
      : c.range ? [h("span", { class: "cost-range" }, `${UI.priced(c.range[0], c.currency)} to ${UI.priced(c.range[1], c.currency)} ${c.period.words}`), `: ${c.why}`]
      : `not costed: ${c.why}`),
    c.calendar ? h("p", { class: "small warn cost-calendar" }, `${c.calendar[0].toUpperCase()}${c.calendar.slice(1)}.`) : null));
  // a site's clock in words: "America/Toronto (EST)" (#607)
  const zoneName = (z) => `${z} (${BalerChart.fmtTime(Date.now(), true, z).slice(17)})`;
  const card = (title, ...kids) => h("section", { class: "card mv-block" }, title ? h("h2", { class: "sub" }, title) : null, ...kids);
  const chip = (text, kind) => text ? h("span", { class: `chip chip-${kind || "plain"}` }, text) : null;
  const go = (id) => { location.hash = `findings/${id}`; };
  const findingRow = (x, extra) => h("li", { class: "mv-row", "data-finding": x.id },
    h("a", { href: `#findings/${x.id}` }, chip(x.chip, (x.chip || "").toLowerCase().replace(/[^a-z]/g, "") || "cost"),
      " ", h("b", {}, x.title)),
    h("div", { class: "small" }, x.state_word, " · ", x.age, x.owner ? ` · with ${x.owner}` : "", x.new ? [" ", chip("new", "new")] : null),
    // #390: what to do next, from what the finding holds (findings_morning.next_step)
    x.next ? h("div", { class: "small mv-next" }, h("b", {}, "Next: "), x.next) : null,
    extra || null);

  // the System line's words for n data and connection items: findings.system_words says the same (change them together)
  const systemWords = (n) => !n ? "Data and connections: nothing to look at"
    : `${n} data or connection problem${n !== 1 ? "s" : ""} (not counted in the building's faults or units)`;

  // ------------------------------------------------------------ Today: the morning view
  async function today(arg) {
    const ok = latest("today");
    const box = $("#view-today");
    if (arg) SITE = decodeURIComponent(arg);
    let m;
    try { ({ data: m } = await api("GET", "/morning" + (SITE ? `?site=${encodeURIComponent(SITE)}` : ""))); }
    catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error" }, e.message)); return; }
    if (!ok()) return;
    if (m.every) { box.replaceChildren(...everySite(m)); return; }
    if (!m.site) { box.replaceChildren(h("h1", {}, "Today"), h("p", { class: "muted" }, m.empty || "No sites yet.")); return; }
    SITE = m.site;
    const pick = sitePick(m);
    const hd = m.health;
    const parts = [
      h("div", { class: "row wrap mv-head" }, h("h1", {}, m.site_dis), pick, h("span", { class: "muted small" }, m.now_local)),
      h("p", { class: "small", id: "mv-since" }, `Since ${m.since.at_local}`,
        m.since.who ? ` (last shift: ${m.since.who})` : ` (${m.since.why})`, " · ",
        h("b", {}, `${hd.units} units`), `: ${hd.words}`),
      m.who_can_act ? h("p", { class: "muted small" }, m.who_can_act) : null,
      // #408: the units here marked as serving clinical rooms, or a site that looks like a hospital with none marked
      m.clinical ? h("p", { class: m.clinical.unmarked_hospital ? "warn" : "small", id: "mv-clinical" }, m.clinical.says) : null,
      systemLine(m), causesBlock(m), notesBlock(m), actionNow(m), zonesBlock(m), overridesBlock(m), topBlock(m), cameBack(m), cantVouch(m), totalsBlock(m),
      sinceBlock(m)];
    box.replaceChildren(...parts.filter(Boolean));
  }

  function sitePick(m) {
    return m.sites.length > 1 ? h("select", { id: "mv-site", onchange: (ev) => { location.hash = `today/${encodeURIComponent(ev.target.value)}`; } },
      h("option", { value: "all", selected: !!m.every }, "Every site"),
      m.sites.map((s) => h("option", { value: s.uri, selected: s.uri === m.site }, s.dis))) : null;
  }

  // #564: the last shift at every site the reader may see, site by site, and the note for all of them
  function everySite(m) {
    const note = (n) => h("div", { class: "mv-note", "data-note": n.id }, h("p", {}, n.text),
      h("p", { class: "small muted" }, `${n.who}, ${n.at_local}`),
      canAct() ? h("button", { type: "button", class: "link small", onclick: async () => {
        try { await api("POST", `/morning/notes/${n.id}/dismiss`, {}); today(); } catch (e) { notify(e.message); }
      } }, "Dismiss") : null);
    const form = m.can_leave_for_all ? h("form", { class: "mv-note-form", id: "mv-all-form", onsubmit: async (ev) => {
      ev.preventDefault();
      const t = ev.target.text.value.trim();
      if (!t) return;
      try { await api("POST", "/morning/notes", { site: "all", text: t }); ev.target.reset(); notify("Note left for every site", "done"); today(); }
      catch (e) { notify(e.message); }
    } }, h("textarea", { name: "text", rows: 2, maxlength: 4000, placeholder: "A note for the next shift at every site" }),
      h("button", { type: "submit" }, "Leave note for every site")) : null;
    const forAll = m.notes_for_all.length || form
      ? card("For every site", m.notes_for_all.length ? m.notes_for_all.map(note) : h("p", { class: "muted small" }, "No note."), form) : null;
    const sites = m.by_site.map((b) => card(b.dis,
      b.notes.map(note),
      b.done.length ? h("ul", { class: "small" }, b.done.map((d) => h("li", {}, `${d.ref} ${d.title}: ${d.action} by ${d.who} (${d.at_local})`))) : null,
      h("a", { href: `#today/${encodeURIComponent(b.uri)}` }, "Open this site's Today page")));
    return [h("div", { class: "row wrap mv-head" }, h("h1", {}, "Every site"), sitePick(m)),
      h("p", { class: "small muted" }, `Notes left for the next shift, and what people did on findings in the last ${m.hours} hours, at each site you can see.`),
      forAll, ...(sites.length ? sites : [h("p", { class: "muted" }, "Nothing from the last shift.")])].filter(Boolean);
  }

  // the software's own items (data feeds, connections): one line at the top, never among the building's units
  function systemLine(m) {
    const s = m.system || { count: 0 };
    const told = (s.notices || []).length;  // #489: connections stopped by hand, connectors that cannot run
    return h("p", { class: `small mv-system${s.count || told ? " warn" : " muted"}`, id: "mv-system" }, h("b", {}, "System: "),
      s.words || "", s.count ? [" · ", h("a", { href: s.link || "#findings/system" }, "details")] : null,
      s.connectors_link ? [" · ", h("a", { href: s.connectors_link, id: "mv-system-connectors" }, "Connectors")] : null);
  }

  // #397: a data feed that stopped, said once: how many findings and units wait on it, each listed under it
  const plural = (n, one) => `${n} ${one}${n !== 1 ? "s" : ""}`;
  function causesBlock(m) {
    const cs = m.causes || [];
    if (!cs.length) return null;
    return h("section", { class: "card mv-block", id: "mv-causes" }, h("h2", { class: "sub" }, "Stopped data feeds"),
      cs.map((c) => {
        const n = c.findings.length, u = c.units.length;
        const waits = [n ? `${plural(n, "finding")} waiting on it` : "", u ? `${plural(u, "unit")} not reporting on it` : ""].filter(Boolean).join(", ");
        return h("details", { class: "mv-cause", "data-cause": c.key },
          h("summary", {}, h("a", { href: `#findings/${c.finding.id}` }, h("b", {}, c.title)), `: ${c.words} · `, h("span", { class: "mv-cause-count" }, waits)),
          n ? h("ol", { class: "mv-list" }, c.findings.map((x) => findingRow(x))) : null,
          u ? h("ul", { class: "small mv-cause-units" }, c.units.map((x) => h("li", { "data-unit": x.equip }, h("b", {}, x.dis), `: ${x.words}`))) : null);
      }));
  }
  // the units of a list that are on a stopped feed, one line a feed, said where the list is: "12 units on <feed>"
  const onFeeds = (m, us, words) => (m.causes || []).map((c) => [c, us.filter((u) => u.waiting_on === c.key).length])
    .filter(([, k]) => k).map(([c, k]) => h("li", { class: "mv-on-feed", "data-cause": c.key }, h("b", {}, c.title), `: ${plural(k, "unit")} ${words} (listed under it in Stopped data feeds)`));

  function notesBlock(m) {
    const list = m.notes.map((n) => h("div", { class: "mv-note", "data-note": n.id },
      h("p", {}, n.text), h("p", { class: "small muted" }, `${n.who}, ${n.at_local}${n.for_all ? ", for every site" : ""}`),
      n.done.length ? h("ul", { class: "small" }, n.done.map((d) => h("li", {}, `${d.ref} ${d.title}: ${d.action}`))) : null,
      // #592: what its writer did after leaving it, until the next note here
      (n.after || []).length ? h("div", { class: "small mv-note-after" }, h("b", {}, "After this note:"),
        h("ul", {}, n.after.map((d) => h("li", {}, `${d.ref} ${d.title}: ${d.action} (${d.at_local})`)))) : null,
      canAct() ? h("button", { type: "button", class: "link small", onclick: async () => {
        try { await api("POST", `/morning/notes/${n.id}/dismiss`, {}); today(); } catch (e) { notify(e.message); }
      } }, "Dismiss") : null));
    const form = canAct() ? h("form", { class: "mv-note-form", onsubmit: async (ev) => {
      ev.preventDefault();
      const t = ev.target.text.value.trim();
      if (!t) return;
      try { await api("POST", "/morning/notes", { site: m.site, text: t }); ev.target.reset(); notify("Note left for the next shift", "done"); today(); }
      catch (e) { notify(e.message); }
    } }, h("textarea", { name: "text", rows: 2, maxlength: 4000, placeholder: `A note for the next shift at ${m.site_dis}` }),
      h("button", { type: "submit" }, "Leave note"),
      // #592: what the note will hold, before it is left
      h("p", { class: "small muted", id: "mv-note-says" }, `For ${m.site_dis} only. Your actions on its findings since your last note are listed with it, and any you take after it, until the next note here.`)) : null;
    if (!list.length && !form) return null;
    return card("From the last shift", list.length ? list : h("p", { class: "muted small" }, "No note."), form);
  }

  function actionNow(m) {
    if (!m.action_now.length) return null;
    return h("section", { class: "card mv-block mv-urgent", id: "mv-action-now" }, h("h2", { class: "sub" }, "Action now"),
      h("ul", { class: "mv-list" }, m.action_now.map((x) => findingRow(x))));
  }

  function zonesBlock(m) {
    if (!m.zones.length) return null;
    return card(`Zones off setpoint (${m.zones.length})`, h("ul", { class: "mv-list" }, m.zones.map((z) => h("li", { class: "mv-row" },
      h("b", {}, z.zone), ` ${z.temp} ${z.unit} vs ${z.setpoint} ${z.unit} (${z.off_by > 0 ? "+" : ""}${z.off_by}) since ${z.since_local}`,
      h("div", { class: "small muted" }, z.ahu_dis ? `served by ${z.ahu_dis} · ` : "", z.occupancy)))),
      h("p", { class: "small muted" }, m.zones[0].rule));
  }

  function overridesBlock(m) {
    if (!m.overrides.length) return null;
    return card(`Overrides (${m.overrides.length})`, h("ul", { class: "mv-list" }, m.overrides.map((o) => h("li", { class: "mv-row" },
      o.new ? [chip("new", "new"), " "] : null, h("b", {}, o.dis), ` at ${o.value} ${o.unit} (level ${o.level})`,
      h("div", { class: "small muted" }, `${o.equip_dis || ""} · by ${o.who} · for ${o.for}${o.until_local ? ` · until ${o.until_local}` : " · no end"} · ${o.source}`)))));
  }

  // What the cap held back, by group (top_of.left_out), in one line; "" when nothing is: a finding the list
  // does not show is never silently missing (#387).
  function notShown(t) {
    const left = t.left_out || {};
    const words = { now: "happening now", by_hand: "raised by hand", not_judged: "not judged" };
    // #472: a fault not on now is one of four things, each said by its own short word (fault_dates.not_now)
    const notNow = { stopped: "stopped", unit_off: "unit off", cannot_check: "can't check", rule_changed: "rule changed" };
    const byState = t.left_out_not_now;
    const parts = (t.waiting > 0 ? [`${t.waiting} waiting on a stopped data feed (listed under it)`] : [])
      .concat(Object.keys(words).filter((k) => left[k] > 0).map((k) => `${left[k]} ${words[k]}`))
      .concat(byState ? Object.keys(notNow).filter((k) => byState[k] > 0).map((k) => `${byState[k]} ${notNow[k]}`)
        : left["not_now"] > 0 ? [`${left["not_now"]} not on now`] : []);  // a reply without the split: never dropped
    return parts.length ? `Not shown: ${parts.join(", ")}. ` : "";
  }

  function topBlock(m) {
    const t = m.top_of;
    const head = `Top findings (${t.shown} of ${t.of})`;
    const left = notShown(t);
    if (!m.top.length && !left) return card(head, h("p", { class: "muted small" }, "No open findings to show."));
    // #420: what the cap held back cannot be missed when it is on now or raised by hand, and its link opens exactly
    // those findings, at this site
    const lo = t.left_out || {}, n = (t.left_out_ids || []).length;
    return card(head, m.top.length ? h("ol", { class: "mv-list", id: "mv-top" }, m.top.map((x) => findingRow(x))) : null,
      left ? h("p", { class: lo.now || lo.by_hand ? "warn mv-left-out" : "small mv-left-out", id: "mv-left-out" }, h("b", {}, left),
        h("a", { href: t.link || "#findings" }, n ? `Show ${n === 1 ? "it" : `these ${n}`} in Findings` : "See them in Findings")) : null,
      h("p", { class: "small muted" }, `Ranked: ${t.rule}. `, h("a", { href: "#findings" }, "All findings")));
  }

  function cameBack(m) {
    if (!m.came_back.length) return null;
    return card("Came back, waiting, overdue", h("ul", { class: "mv-list" }, m.came_back.map((x) => h("li", { class: "mv-row" },
      h("a", { href: `#findings/${x.id}` }, h("b", {}, x.title)), h("div", { class: "small" }, x.words)))));
  }

  function cantVouch(m) {  // the building's units only: the data items are the System line's
    if (!m.cant_vouch.length) return null;
    // #389: in plain words, and what it means: never healthy, never a fault
    return h("section", { class: "card mv-block", id: "mv-not-checked" }, h("h2", { class: "sub" }, "Not checked"),
      h("p", { class: "small muted" }, "Baler cannot say these units are working: they are not reporting, or their checks cannot run now. They are not counted as healthy or as faults."),
      h("ul", { class: "mv-list small" }, onFeeds(m, m.cant_vouch, "not reporting"),
        m.cant_vouch.filter((u) => !u.waiting_on).map((u) => h("li", {}, h("b", {}, u.dis), `: ${u.words}`))));
  }

  function totalsBlock(m) {
    const t = m.totals;
    const cell = (k, label) => h("span", { class: `mv-total mv-${k}` }, h("b", {}, String(t[k])), ` ${label}`);
    return card("All units", h("p", { class: "mv-totals" }, cell("fault", "fault"), cell("fault_earlier", "fault earlier (not now)"),
      cell("open_finding", "open finding (raised by hand)"), cell("healthy", "healthy"),
      cell("partly_checked", "partly checked"), cell("accepted", "closed as won't fix"), cell("not_judged", "not judged"), cell("not_reporting", "not reporting"), cell("out_of_service", "out of service"),
      h("span", { class: "muted" }, ` = ${t.units} units`),
      // #466: apart from the states, how many had every check for their kind run (the only "judged" in a total)
      t.fully_checked != null ? h("span", { class: "muted mv-fully-checked" }, ` · ${t.fully_checked} of ${t.units} fully checked`) : null),
    // #396: a count that grew because stored history was read says so (only what is always true of such a unit)
    ((n) => n ? h("p", { class: "small muted", id: "mv-from-history" },
      `${n} of the ${t.fault_earlier} "fault earlier" ${n === 1 ? "unit is" : "units are"} counted from findings found in past readings (faults that cleared within the last ${m.history_days} days, in readings Baler already held).`) : null)(
      m.units.filter((u) => u.from_history).length),
    h("details", {}, h("summary", { class: "small" }, "Every unit"),
      h("ul", { class: "small" }, m.units.map((u) => h("li", { "data-unit": u.equip }, h("b", {}, u.dis), `: ${u.words}`,
        // #390: a unit in fault opens the finding that leads its faults, and says what to do next
        u.finding ? [" · ", h("a", { href: `#findings/${u.finding.id}` }, u.finding.ref), u.next ? h("span", { class: "mv-next" }, ` · Next: ${u.next}`) : ""] : null)))));
  }

  function sinceBlock(m) {
    const k = m.marks;
    // #415: one line a finding, under the heading that matters most now (findings_morning.SINCE_ORDER), its words
    // saying what happened to it in order; a heading's count is of findings. Found in past readings (#396): never "New"
    const lines = [["Came back", k.came_back], ["Came back on", k.came_back_on || []], ["Reported fixed", k.reported_fixed],
      ["Cleared", k.cleared], ["New", k.new], ["Found in past readings, not new", k.found_in_history || []],
      ["Done by the last shift", k.done_by_last_shift]].filter(([, xs]) => xs && xs.length);
    // #397: the units on a stopped feed, one line a feed
    const alone = k.went_quiet.filter((u) => !u.waiting_on);
    const fed = onFeeds(m, k.went_quiet, "went quiet");
    const quiet = k.went_quiet.length ? h("li", {}, h("b", {}, "Went quiet: "), alone.map((u) => `${u.dis} (${u.last_local})`).join(", "),
      fed.length ? h("ul", {}, fed) : null) : null;
    if (!lines.length && !quiet) return card("Since last shift", h("p", { class: "muted small" }, "Nothing changed."));
    return card("Since last shift", h("ul", { class: "small", id: "mv-since-list" }, lines.map(([label, xs]) => h("li", {}, h("b", {}, `${label} (${xs.length}): `),
      xs.flatMap((x, i) => [i ? "; " : "", h("a", { href: `#findings/${x.id}` }, x.ref),
        // its words, and where it was first recorded in the period its state as Today's list says it
        h("span", { class: "mv-state" }, ` (${x.words || x.action}${(label === "New" || label.startsWith("Found")) && x.state_word ? ` · ${x.state_word}` : ""})`)]))), quiet));
  }

  // ------------------------------------------------------------ the findings list and one finding
  let STATE = "open";
  let EXPORT_SITE = "";  // #405: the export is of the site the list shows
  let HIDE_SNOOZED = false;
  let REASON = "";  // #482: the list shows only the won't-fix ones closed for this reason
  let REASONS_SEEN = [];  // #626: the reasons the list held when none was chosen
  // #557: what the list is limited to and sorted by, remembered in this browser
  const kept = (k, v) => { try { if (v === undefined) return localStorage.getItem(`baler.findings.${k}`); localStorage.setItem(`baler.findings.${k}`, v); } catch (e) { /* private mode: not kept */ } return null; };
  // "Happening now" (the record's occurring): an operator's list opens that way; anyone's choice is kept
  const nowOnly = () => { const v = kept("now"); return v === null ? UI.role() === "operator" : v === "1"; };
  // a cost as its record says it: the figure, a range as a range, else "not costed" (findings.costs, never worked out here)
  // a cost counted under another fault says so, as the finding's page does, not 0.00
  const costCell = (c) => (c && c.counted_elsewhere ? `counted under ${(c.shared_with || []).join(", ")}`
    : c && c.costed ? UI.priced(c.cost, c.currency) + (c.shared_with ? ` (${c.shared_hours} h counted under ${c.shared_with.join(", ")})` : "")
    : c && c.range ? `${UI.priced(c.range[0], c.currency)} to ${UI.priced(c.range[1], c.currency)}` : "not costed");
  // what each heading sorts by; not costed (and no due date, no owner) last whichever way
  const SORTS = {
    No: (f) => [f.site_dis || "", f.number], Finding: (f) => f.title, Class: (f) => f.class,
    State: (f) => [f.state_name, f.state_word], When: (f) => f.start, Owner: (f) => f.owner_name || null,
    Due: (f) => f.due_at ?? null, Cost: (f) => (!f.cost ? null : f.cost.costed ? f.cost.cost : f.cost.range ? f.cost.range[0] : null) };
  const cmp = (a, b) => (Array.isArray(a) ? a.reduce((r, x, i) => r || cmp(x, b[i]), 0)
    : typeof a === "number" && typeof b === "number" ? a - b : String(a ?? "").localeCompare(String(b ?? ""), undefined, { numeric: true }));
  function sorted(rows) {
    const [col, dir] = (kept("sort") || "").split(":");
    const key = SORTS[col];
    if (!key) return rows;  // as the server sends them: by site, then number
    const k = new Map(rows.map((f) => [f, key(f)]));
    return [...rows].sort((a, b) => { const x = k.get(a), y = k.get(b);
      if (x === null || y === null) return (x === null) - (y === null);
      return (dir === "desc" ? -1 : 1) * cmp(x, y); });
  }
  async function findings(arg) {
    const [id, qs] = (arg || "").split("?");
    if (id && /^\d+$/.test(id)) return one(+id);
    const system = id === "system";  // the System line's data and connection items, not the building's
    const ok = latest("findings");
    const box = $("#view-findings");
    let rows;
    // the System line's link names its site: the same items it counts (that site's, not reporting now)
    const sysSite = system ? new URLSearchParams(qs || "").get("site") : null;
    const q = system ? `&kind=data${sysSite ? `&site=${encodeURIComponent(sysSite)}` : ""}` : "";
    // #534: from a rule's counts on Alarms: that rule's findings at one site, raised in its period, ended one way
    const only = !system && qs ? new URLSearchParams(qs) : null;
    const of = only && only.get("rule") ? ["rule", "site", "outcome", "from", "to"].filter((k) => only.get(k))
      .map((k) => `&${k}=${encodeURIComponent(only.get(k))}`).join("") : "";
    // #420: from Today's "Not shown": exactly the open findings it held back, at its site (of those this account reads):
    // the server picks them, by id and site, whatever the size of the estate
    const picked = !of && only && only.get("ids") ? new Set(only.get("ids").split(",").map(Number)) : null;
    const pickedQ = picked ? `/findings?state=open&limit=2000&site=${encodeURIComponent(only.get("site") || "")}&ids=${[...picked].join(",")}` : "";
    // #626: a won't-fix reason chosen on Closed or All is asked of the server, so it is every one, not a page's
    const reasonQ = !system && !of && !picked && REASON && STATE !== "open" ? `&reason=${encodeURIComponent(REASON)}` : "";
    try { ({ data: rows } = await api("GET", of ? `/findings?state=all${of}` : picked ? pickedQ : `/findings?state=${STATE}${q}${reasonQ}`)); }
    catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error" }, e.message)); return; }
    if (!ok()) return;
    if (picked) rows = rows.filter((f) => picked.has(f.id) && f.site === only.get("site"));
    if (system && STATE === "open") rows = rows.filter((f) => f.occurring);
    // #557: only what is happening now, on the list itself (a System page or a rule's count is its own list)
    const nowBox = !system && !of && !picked;
    // only of the Open view: a closed finding is never on now, so Closed and All are never cut by it
    const NOW_ONLY = nowBox && STATE === "open" && nowOnly();
    // #405: one site's findings, chosen here and kept in this browser; the choice lists the sites the list holds
    const siteNames = new Map(rows.filter((f) => f.site).map((f) => [f.site, f.site_dis || f.site]));
    let SITE_ONLY = nowBox ? (kept("site") ?? SITE) || "" : "";  // #635: none chosen yet: Today's site
    if (SITE_ONLY && !siteNames.has(SITE_ONLY)) SITE_ONLY = "";  // none of its findings here now: every site
    if (SITE_ONLY) rows = rows.filter((f) => f.site === SITE_ONLY);
    const sitePick = nowBox && siteNames.size > 1 ? h("select", { id: "findings-site", onchange: (ev) => { kept("site", ev.target.value); findings(arg); } },
      h("option", { value: "" }, "Every site"), [...siteNames].sort((a, b) => a[1].localeCompare(b[1]))
        .map(([u, n]) => h("option", { value: u, selected: u === SITE_ONLY }, n))) : null;
    EXPORT_SITE = SITE_ONLY;
    // #482: the won't-fix ones by their reason, in the server's words
    // the choices: those on the list as last loaded with none chosen, so choosing one still offers the others
    if (!reasonQ && !of) REASONS_SEEN = rows.map((f) => f.wontfix_words).filter(Boolean);
    const reasons = [...new Set(REASONS_SEEN.concat(reasonQ ? [REASON] : []))].sort();
    if (REASON && !reasons.includes(REASON)) REASON = "";
    if (REASON && !of) rows = rows.filter((f) => f.wontfix_words === REASON);
    const byReason = reasons.length && !of ? h("select", { id: "findings-reason", onchange: (ev) => { REASON = ev.target.value; findings(arg); } },
      h("option", { value: "" }, "Any won't-fix reason"), reasons.map((r) => h("option", { value: r, selected: r === REASON }, r))) : null;
    const sites = new Set(rows.map((f) => f.site)).size > 1;  // more than one site: the number carries the site's short name
    // #398: an operator's list is the building; the data and connection items are one System line that opens in
    // place, counted as Today counts them (the ones on now, of the open). An admin, who keeps the system running,
    // sees them in the list as before; the export has them all
    const split = !system && !of && !picked && UI.role() !== "admin";
    const sysRows = split ? rows.filter((f) => f.kind === "data" && (STATE !== "open" || f.occurring) && !(HIDE_SNOOZED && f.snoozed)) : [];
    if (split) rows = rows.filter((f) => f.kind !== "data");
    const notNow = NOW_ONLY ? rows.filter((f) => !f.occurring).length : 0;  // (the System line counts its own)
    if (NOW_ONLY) rows = rows.filter((f) => f.occurring);
    // #635: the snoozed count is of what the list would show, after Happening now and the System line
    const snoozed = rows.filter((f) => f.snoozed).length;
    if (HIDE_SNOOZED && !of) rows = rows.filter((f) => !f.snoozed);  // #632: a rule's count is its own list
    const pick = of ? null : h("select", { id: "findings-state", onchange: (ev) => { STATE = ev.target.value; findings(arg); } },
      [["open", "Open"], ["closed", "Closed"], ["all", "All"]].map(([v, l]) => h("option", { value: v, selected: v === STATE }, l)));
    const hide = of ? null : h("label", { class: "small" }, h("input", { type: "checkbox", id: "findings-hide-snoozed", checked: HIDE_SNOOZED,
      onchange: (ev) => { HIDE_SNOOZED = ev.target.checked; findings(arg); } }), ` Hide snoozed (${snoozed})`);
    const nowPick = nowBox && STATE === "open" ? h("label", { class: "small", title: "findings whose fault is on now" }, h("input", { type: "checkbox", id: "findings-now", checked: NOW_ONLY,
      onchange: (ev) => { kept("now", ev.target.checked ? "1" : "0"); findings(arg); } }), " Happening now", NOW_ONLY && notNow ? ` (${notNow} not on now left out)` : "") : null;
    const exp = h("button", { type: "button", id: "findings-export", onclick: () => exportLog("xlsx") }, "Export findings log");
    const pdf = h("button", { type: "button", id: "findings-export-pdf", onclick: () => exportLog("pdf") }, "PDF");
    const logo = UI.role() === "admin" ? h("label", { class: "small muted", title: "printed on the findings-log PDF" }, "PDF logo ",
      h("input", { type: "file", id: "findings-logo", accept: "image/png", onchange: (ev) => setLogo(ev.target) })) : null;
    // #572: an operator picks rows and acts on them together; only what is shown can be picked
    const pickable = canAct();
    const shownIds = new Set([...rows, ...sysRows].map((f) => f.id));
    for (const id of [...PICKED]) if (!shownIds.has(id)) PICKED.delete(id);
    const bar = pickable ? h("div", { class: "row wrap small", id: "findings-bulk" }) : null;
    const showBar = () => {
      if (!bar) return;
      bar.hidden = !PICKED.size;
      bar.replaceChildren(h("b", {}, `${PICKED.size} selected`),
        ...BULK.map(([label, fn]) => h("button", { type: "button", "data-bulk": label, onclick: () => fn([...PICKED], arg) }, label)),
        h("button", { type: "button", class: "link", onclick: () => { PICKED.clear(); findings(arg); } }, "Clear selection"));
      $$("input.finding-pick").forEach((c) => { c.checked = PICKED.has(+c.value); });
      $$("input.finding-pick-all").forEach((c) => { const ids = c.dataset.ids.split(",").map(Number); c.checked = ids.length > 0 && ids.every((i) => PICKED.has(i)); });
    };
    const tableOf = (rs, tid) => h("table", { class: "grid small", id: tid },
      h("thead", {}, h("tr", {}, Object.keys(SORTS).map((x) => {
        const [col, dir] = (kept("sort") || "").split(":"), on = col === x;
        // #557: each heading sorts, and says which way; again: the other way. #572: the No. heading also holds
        // "select all shown" (in the first column, not a column of its own: the columns stay where they were)
        return h("th", { "data-sort": x, "aria-sort": on ? (dir === "desc" ? "descending" : "ascending") : "none" },
          pickable && x === "No" ? [h("input", { type: "checkbox", class: "finding-pick-all", title: "select all shown",
            "aria-label": "select all shown", "data-ids": rs.map((f) => f.id).join(","),
            onchange: (ev) => { rs.forEach((f) => (ev.target.checked ? PICKED.add(f.id) : PICKED.delete(f.id))); showBar(); }, style: "margin-right:.4em" })] : null,
          h("button", { type: "button", class: "link sort", onclick: () => { kept("sort", `${x}:${on && dir !== "desc" ? "desc" : "asc"}`); findings(arg); } },
            x === "No" ? "No." : x, on ? (dir === "desc" ? " ▼" : " ▲") : ""));
      }))),
      h("tbody", {}, sorted(rs).map((f) => h("tr", { "data-finding": f.id, class: "clickable", onclick: () => go(f.id) },
        h("td", {}, pickable ? [h("input", { type: "checkbox", class: "finding-pick", value: f.id,
          "aria-label": `select ${sites ? f.site_ref : f.ref}`, checked: PICKED.has(f.id), onclick: (ev) => ev.stopPropagation(),
          onchange: (ev) => { if (ev.target.checked) PICKED.add(f.id); else PICKED.delete(f.id); showBar(); }, style: "margin-right:.4em" })] : null,
          sites ? f.site_ref : f.ref), h("td", {}, h("a", { href: `#findings/${f.id}` }, f.title),
          h("div", { class: "small finding-at-fault" }, `At fault: ${f.at_fault}`), h("div", { class: "muted" }, f.location || "")),
        h("td", {}, f.class), h("td", { class: "finding-state", "data-state": f.state }, f.state_name,  // the stored state, then what the data says
          f.state_word !== f.state_name ? h("div", { class: "muted" }, f.state_word) : null,
          f.wontfix_words ? h("div", { class: "finding-reason" }, `Reason: ${f.wontfix_words}`,
            f.duplicate_of ? ` of ${sites ? f.duplicate_of.site_ref : f.duplicate_of.ref}` : "") : null,
          f.snoozed ? h("div", { class: "muted snoozed" }, `snoozed until ${f.snooze_local}`) : null), h("td", { class: "finding-start" }, f.start_words),
        h("td", {}, f.owner_name || ""), h("td", { class: f.overdue ? "warn" : "" }, f.due_local || ""),
        h("td", { class: `num finding-cost${f.cost && f.cost.costed ? "" : " muted"}`, title: f.cost && !f.cost.costed ? f.cost.why || "" : (f.cost || {}).text || "" }, costCell(f.cost))))));
    // #607: each finding's times are on its site's clock, named on each; the list says once which clock that is
    const zone = rows.length ? BalerChart.sharedZone(rows.map((f) => f.tz)) : null;
    const zoneLine = !rows.length ? null : h("p", { class: "muted small", id: "findings-zone" }, zone
      ? `Times are ${zoneName(zone)}.` : "Times are each site's own clock, with its zone.");
    const table = rows.length ? tableOf(rows, "findings-table") : h("p", { class: "muted small", id: "findings-none" },
      NOW_ONLY && notNow ? `Nothing here is happening now: untick “Happening now” to see the ${notNow} not on now.` : "No findings here.");
    const sysLine = !split ? null : sysRows.length
      ? h("details", { class: "small warn mv-system", id: "findings-system" }, h("summary", {}, h("b", {}, "System: "), systemWords(sysRows.length)),
        tableOf(sysRows, "findings-system-table"))
      : h("p", { class: "small muted mv-system", id: "findings-system" }, h("b", {}, "System: "), systemWords(0));
    // #396: a count that grew because stored history was read says so. Only what is always true: read from history
    // already stored, at most history_days back; whether each is on now is its own state
    const past = rows.filter((f) => f.from_history);
    const pastNote = past.length ? h("p", { class: "muted small", id: "findings-from-history" },
      `${past.length} of these ${rows.length} ${past.length === 1 ? "was" : "were"} found in past readings: readings Baler already held, going back at most ${past[0].history_days} days (the site's setting for how far back a fault opens a finding). Whether each is happening now is its state.`) : null;
    box.replaceChildren(h("div", { class: "row wrap" }, h("h1", {}, system ? "System: data and connections" : "Findings"), pick, sitePick, nowPick, byReason, hide, exp, pdf, logo),
      ...[system ? h("p", { class: "muted small" }, "Data and connection items; not counted as building faults. ", h("a", { href: "#findings" }, "All findings")) : null,
        of ? h("p", { class: "small", id: "findings-of-rule" }, `Only the findings “${only.get("name") || only.get("rule")}” raised in the past ${only.get("period") || "period"}`,
          `, ${{ confirmed: "confirmed fixed", false: "closed as false findings", other: "closed as by design or accepted",
            open: "still open" }[only.get("outcome")] || "open or closed"} (${rows.length}). `, h("a", { href: "#findings" }, "All findings")) : null,
        picked ? h("p", { class: "small", id: "findings-today-left" }, `Only the ${rows.length} open finding${rows.length !== 1 ? "s" : ""} Today did not show${rows.length ? ` for ${rows[0].site_dis}` : ""}. `,
          h("a", { href: "#findings" }, "All findings")) : null,
        bar, BULK_SAID, sysLine, pastNote, zoneLine, table]
        .filter(Boolean));  // replaceChildren writes a null as the text "null"
    BULK_SAID = null;  // said once, after the step it reports
    showBar();
  }

  // ------------------------------------------------------------ #572: one step on the selected findings
  const PICKED = new Set();
  let BULK_SAID = null;  // what the last step on many did: shown above the list it reloads
  // sent as one request; the server takes each finding as its own page would, and answers for each
  const bulkSend = (ids, action, arg) => async (v) => {
    const { data } = await api("POST", "/findings/bulk", { ids, action, ...v });
    BULK_SAID = h("div", { class: data.refused.length ? "card warn" : "card", id: "findings-bulk-said", role: "status" },
      h("p", {}, h("b", {}, data.says)),
      data.refused.length ? h("ul", { class: "small", id: "findings-bulk-refused" }, data.refused.map((r) =>
        h("li", { "data-finding": r.id }, `${r.ref || "A finding you cannot open"}: ${r.error}`))) : null);
    data.done.forEach((d) => PICKED.delete(d.id));
    findings(arg);
    return true;
  };
  const many = (ids) => `${ids.length} finding${ids.length === 1 ? "" : "s"}`;
  const BULK = [
    ["Acknowledge", (ids, arg) => uiDialog({ title: `Acknowledge ${many(ids)}`, text: "Only new ones are acknowledged; each keeps its own history line.",
      ok: "Acknowledge", submit: bulkSend(ids, "ack", arg) })],
    ["Snooze until…", (ids, arg) => uiDialog({ title: `Snooze ${many(ids)}`, text: "Health and safety findings are never snoozed.",
      fields: [{ name: "until", label: "Until", type: "date", required: true,
        hint: "A day on each finding's site clock: the snooze ends as that day starts there." }],
      ok: "Snooze", submit: bulkSend(ids, "snooze", arg) })],
    ["Assign…", (ids, arg) => uiDialog({ title: `Assign ${many(ids)}`, text: "Who they are with, and how to reach them: an email or a phone number is needed.",
      fields: [{ name: "owner_name", label: "Who (needed)", required: true },
        { name: "owner_email", label: "Email", hint: "this or a phone number is needed" },
        { name: "owner_phone", label: "Phone", hint: "this or an email is needed" },
        { name: "due", label: "Due (YYYY-MM-DD, optional)", hint: "A day on each finding's site clock: due by the end of that day there." }],
      ok: "Assign", submit: async (v) => bulkSend(ids, "assign", arg)(filled(v)) })],
    ["Won't fix…", async (ids, arg) => {
      // the reasons as the server lists them (a finding's own page has them); a duplicate names one other finding,
      // so it is closed from its own page
      let reasons;
      try { reasons = (await api("GET", `/findings/${ids[0]}`)).data.wontfix_reasons || []; } catch (e) { notify(e.message); return; }
      const sel = h("select", { name: "reason" }, reasons.filter((r) => r !== "duplicate").map((r) => h("option", { value: r }, r)));
      const note = h("input", { name: "note", placeholder: "note (optional)" });
      await uiDialog({ title: `Close ${many(ids)} as won't fix`, text: "One reason and note for all of them. A duplicate is closed from its own page.",
        body: h("div", {}, h("label", {}, "Reason ", sel), h("br"), note), ok: "Won't fix", danger: true,
        submit: () => bulkSend(ids, "wontfix", arg)({ reason: sel.value, note: note.value || undefined }) });
    }]];

  async function setLogo(input) {
    const file = input.files[0];
    if (!file) return;
    try {
      const png = await new Promise((ok, no) => { const r = new FileReader(); r.onload = () => ok(String(r.result).split(",")[1] || ""); r.onerror = () => no(new Error("could not read the file")); r.readAsDataURL(file); });
      const { data } = await api("POST", "/findings/logo", { png });
      notify(`Logo set (${data.width} × ${data.height}): it prints on the PDF`, "done");
    } catch (e) { notify(e.message); }
    input.value = "";
  }

  async function exportLog(ext) {
    try {
      const res = await fetch(`/findings/export.${ext}?state=${STATE}${EXPORT_SITE ? `&site=${encodeURIComponent(EXPORT_SITE)}` : ""}`, { headers: { Authorization: `Bearer ${localStorage.getItem("baler.token")}` } });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      const name = (/filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "") || [])[1] || `findings.${ext}`;
      const a = h("a", { href: URL.createObjectURL(await res.blob()), download: name });
      document.body.append(a); a.click(); a.remove();
    } catch (e) { notify(e.message); }
  }

  function chartOf(el, snap) {
    const series = (snap.series || []).filter((s) => s.kind !== "text" && s.t && s.t.length).map((s) => ({
      name: `${s.dis} (${s.role})`, unit: s.unit || "", t: Float64Array.from(s.t), bool: s.kind === "bool", step: s.kind === "bool",
      v: Float64Array.from(s.v, (x) => (x == null ? NaN : x)) }));
    const was = el.nextElementSibling;  // the legend of the snapshot shown before
    if (was && was.classList.contains("chart-legend")) was.remove();
    // #470: no readings left for the period is said, never drawn as an empty chart
    if (snap.no_readings) { el.replaceChildren(h("p", { class: "muted small no-readings" }, `${snap.no_readings[0].toUpperCase()}${snap.no_readings.slice(1)}.`)); return; }
    if (!series.length) { el.replaceChildren(h("p", { class: "muted small" }, "No samples were recorded with this finding.")); return; }
    BalerChart.draw(el, series, { start: snap.window.start * 1000, end: snap.window.end * 1000, zone: snap.tz,
      bands: (snap.faults || []).map(([a, b]) => ({ start: a * 1000, end: b * 1000, strong: true })) });
    // #481: each line by name under the chart (the flagged point's as the finding names it), not only on hover
    const key = h("p", { class: "small chart-legend" }, series.map((s, i) => h("span", { class: "chart-key" },
      i ? " · " : "", h("span", { style: `color:${s.color}` }, "■ "), s.name)));
    el.after(key);
  }

  async function one(id) {
    const ok = latest("findings");
    const box = $("#view-findings");
    let f;
    try { ({ data: f } = await api("GET", `/findings/${id}`)); }
    catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error" }, e.message)); return; }
    if (!ok()) return;
    const snaps = f.snapshots || [];
    // #470: the newest frozen evidence that shows the most recent fault period, else the first
    let shown = [...snaps].reverse().find((s) => s.covers_latest && s.kind !== "verification") || snaps[0];
    const chart = h("div", { class: "chart finding-chart", id: "finding-chart" });
    const about = h("div", { class: "small", id: "finding-evidence" });
    const showSnap = (s) => {
      shown = s;
      chartOf(chart, s);
      const r = s.rule || {}, c = s.cost || {};
      about.replaceChildren(
        h("p", {}, h("b", {}, kindWords(s.kind)), `, taken ${s.captured_at_local} by ${s.who || "Baler"}`),
        h("p", {}, `Window: ${s.window.start_local} to ${s.window.end_local}`),
        h("p", {}, `Rule: ${r.name || ""}, version ${r.version || ""}`, r.description ? ` — ${r.description}` : ""),
        h("p", {}, `Data: ${(s.sufficiency || {}).outcome || ""}`),
        // #456: every input the rule reads, as checked when this evidence was taken ("inputs": null when nothing was
        // checked: not a pack rule's finding on a unit). Evidence kept before that has no "inputs" at all: what has
        // "not_checked" checked only the points read beside the target and says so (it is never rewritten); older
        // evidence still says nothing here
        Array.isArray((s.sufficiency || {}).inputs) ? (s.sufficiency.inputs.length ? h("details", { id: "finding-inputs" }, h("summary", {}, "Inputs the rule reads"),
          h("ul", {}, s.sufficiency.inputs.map((i) => h("li", {}, `${i.input}: ${i.status}${i.reason ? ` (${i.reason})` : ""}`))))
            : h("p", { class: "muted small", id: "finding-inputs" }, "The rule reads no input beside the flagged point."))
          : r.pack_rule && !("inputs" in (s.sufficiency || {})) && "not_checked" in (s.sufficiency || {}) ? h("p", { class: "muted small", id: "finding-inputs" }, "When this evidence was taken, only the points the rule reads directly beside the flagged point were checked, not its other inputs (such as fan status or occupancy). Add fresh evidence to check them all.") : null,
        // #478: the cost kept with this evidence, as worked out when it was taken (never rewritten); the cost now is above
        // #408: a withheld finding's evidence shows no cost: said so, never the figure
        s.withheld ? h("p", { class: "snap-cost" }, "Cost worked out when this evidence was taken: withheld, as its unit is now marked as serving clinical rooms.")
        : h("p", { class: "snap-cost" }, `Cost as worked out when this evidence was taken (${s.captured_at_local}): `,
          c.costed ? (c.text || `${UI.priced(c.per_day, c.currency)} a day${c.window ? ` over ${c.window[0]} to ${c.window[1]}` : ""}`) : `not costed (${c.why || "no cost basis"})`,
          c.formula ? `; ${c.formula}` : "", `; tariff: ${c.tariff || "no tariff"}`),
        h("details", {}, h("summary", {}, "Assumptions"), h("ul", {}, (s.assumptions || []).map((a) => h("li", {}, `${a.what}: ${a.value} (source: ${a.source})`)))),
        h("p", { class: "muted small" }, "Check code: a fingerprint of this evidence. If any of it were changed, the code would no longer match."),
        h("p", { class: "muted mono" }, s.checksum));
    };
    const snapPick = snaps.length > 1 ? h("select", { id: "finding-snap", onchange: (ev) => showSnap(snaps[+ev.target.value]) },
      snaps.map((s, i) => h("option", { value: i, selected: s === shown }, `${kindWords(s.kind)}, ${s.captured_at_local} (${s.window.start_local} to ${s.window.end_local})`))) : null;
    // #470: evidence frozen over another window than the fault's most recent period: that period drawn now, beside
    // it, from the stored readings (never frozen, and said so)
    const lc = f.live_chart;
    const liveBox = lc ? h("section", { class: "card", id: "finding-live-chart" },
      h("h2", { class: "sub" }, `Fault period ${lc.period.words}${lc.period.end_local ? ` to ${lc.period.end_local}` : ", on now"}`),
      h("p", { class: "warn small", id: "finding-live-says" }, `Drawn ${lc.drawn_at_local} from the stored readings, ${lc.window.start_local} to ${lc.window.end_local}: not the frozen evidence. The frozen evidence below covers another window.`),
      h("div", { class: "chart finding-chart", id: "finding-live" })) : null;
    // #470: every fault period it counts, each with the evidence Alarms has for it (fault history over its days)
    const periods = (f.periods || []).length ? h("section", { class: "card", id: "finding-periods" }, h("h2", { class: "sub" }, "Fault periods"),
      h("ul", { class: "small" }, f.periods.map((p) => h("li", { "data-period": p.start },
        `${p.words[0].toUpperCase()}${p.words.slice(1)}${p.end_local ? ` to ${p.end_local}` : ", on now"} · ${p.hours} h`,
        p.counted === "silent" ? " (counted silently: won't fix)" : p.counted === "none" ? " (part of another)" : "",
        p.evidence_link ? [" · ", h("a", { href: p.evidence_link, class: "period-evidence" }, "evidence in Alarms")] : null))),
      f.timeline && f.timeline.earlier ? h("p", { class: "small muted", id: "finding-earlier" },
        `Before these, the same fault in fault history: ${f.timeline.earlier.words}.`) : null) : null;
    const cs = f.check_state || {};
    const judged = !!(f.judgeable && f.judgeable.ok);  // the server's judgeable(): not judged unless it says so
    // a fixed fault still on (PERSISTS) is said once, by the state word: no second line about the clock
    const check = f.state === "fixed" && !(f.judgeable || {}).persists ? h("p", { class: judged && cs.status === "ready" ? "ok" : "warn", id: "finding-check" },
      !judged ? `${((w) => w[0].toUpperCase() + w.slice(1))((f.judgeable || {}).words || "not judged")}: ${(f.judgeable || {}).clock || "the clear-period clock is stopped"}.` :
      cs.status === "ready" ? `Ready to confirm: clear ${cs.days_clear} days with ${Math.round((cs.coverage || 0) * 100)}% coverage.` :
        cs.status === "manual" ? "Raised by hand: confirm once you have looked at the equipment." :
          cs.reason || `Waiting for data: ${cs.days_clear || 0} of ${cs.of} days clear.`) : null;
    // what a history line records beyond its note, each part with its label (the server's words: findings.history)
    const says = (parts) => (parts || []).map(([label, text]) => h("div", { class: "says" }, h("b", {}, `${label}: `), text));
    const hist = h("table", { class: "grid small", id: "finding-history" },
      h("thead", {}, h("tr", {}, ["When", "Who", "What", "Note"].map((x) => h("th", {}, x)))),
      h("tbody", {}, (f.history || []).map((e) => h("tr", {}, h("td", {}, e.at_local),
        h("td", {}, e.who), h("td", {}, e.what || e.action, e.from !== e.to && e.to ? ` (${e.from || ""} → ${e.to})` : ""),
        h("td", {}, (e.says || []).some(([, t]) => t === e.note) ? "" : e.note || "", says(e.says))))));
    // #483: both texts of the repair reported, labelled
    const repair = f.repair ? h("section", { class: "card", id: "finding-repair" },
      h("h2", { class: "sub" }, `Repair reported by ${f.repair.by || "someone"}${f.repair.at_local ? `, ${f.repair.at_local}` : ""}`), says(f.repair.says)) : null;
    // #531: what a link holder answered besides "fixed", awaiting someone here: Confirm closes it as won't fix with
    // the matching reason (by whoever confirms); Reject keeps it open, with a note the link's page shows them
    const claimsBox = (f.link_claims || []).length ? h("section", { class: "card", id: "finding-claims" }, f.link_claims.map((c) =>
      h("div", { class: "finding-claim", "data-claim": c.link },
        h("p", {}, h("b", {}, `Reported by ${c.by} as ${c.words}, awaiting confirmation`), ` · ${c.at_local}`),
        c.note ? h("p", { class: "claim-note" }, c.note) : null,
        canAct() ? h("div", { class: "row wrap" },
          h("button", { type: "button", class: "primary", "data-claim-confirm": c.link, onclick: () => uiDialog({ title: "Confirm their answer",
            text: `${f.ref} closes as won't fix, reason: ${c.reason}, by you.`, ok: "Confirm", danger: true,
            submit: async () => { await api("POST", `/findings/${f.id}/claims/${c.link}/confirm`, {}); one(f.id); return true; } }) }, "Confirm"),
          h("button", { type: "button", "data-claim-reject": c.link, onclick: () => uiDialog({ title: "Reject their answer",
            text: "The finding stays open. Their link's page shows your note.", fields: [{ name: "note", label: "Why (needed)", required: true }], ok: "Reject",
            submit: async (v) => { await api("POST", `/findings/${f.id}/claims/${c.link}/reject`, v); one(f.id); return true; } }) }, "Reject")) : null))) : null;
    const links = canAct() ? h("div", { id: "finding-links" }) : null;
    box.replaceChildren(...[
      h("p", { class: "small" }, h("a", { href: "#findings" }, "← Findings"), " · ", h("a", { href: "#today" }, "Today")),
      h("h1", {}, `${f.ref} ${f.title}`),
      // #481: the point at fault by name, as the chart's flagged line and the repair link name it
      h("p", { id: "finding-at-fault" }, h("b", {}, "At fault: "), f.at_fault),
      h("p", { class: "muted" }, f.location || ""),
      // #532: where the unit is and what it is, as its record holds them (the record editor, the tagging file)
      f.unit_facts ? h("p", { id: "finding-unit-facts", class: "small" }, f.unit_facts.some((x) => x.value)
        ? f.unit_facts.flatMap((x, i) => [i ? " · " : "", h("b", {}, `${x.label}: `), x.value || h("span", { class: "muted" }, "not recorded")])
        : h("span", { class: "muted" }, "Location, make, model and serial number: not recorded (the unit's record editor, or the tagging file, holds them).")) : null,
      // #408: its unit is marked as serving clinical rooms since: this rule gives it no advice and no cost
      f.withheld ? h("p", { class: "warn", id: "finding-withheld" }, f.withheld) : null,
      h("p", {}, h("b", {}, f.state_word), " · ", f.sentence, f.snoozed ? ` · snoozed until ${f.snooze_local}` : ""),
      // #469: a mute on its alarms (Alarms page): not notified until then; a mute is not the finding's snooze
      (f.alarm_mutes || []).length ? h("p", { class: "small muted", id: "finding-alarm-mutes" }, f.alarm_mutes.map((m) =>
        `Its alarm is muted by ${m.who} until ${m.until_local}: ${m.reason} (not notified until then${f.snoozed ? "" : "; the finding is not snoozed"})`).join("; ")) : null,
      // #482: why it was closed as won't fix
      f.wontfix_words ? h("p", { id: "finding-wontfix" }, h("b", {}, "Won't fix, reason: "), f.wontfix_words,
        f.duplicate_of ? [" of ", f.duplicate_of.id ? h("a", { href: `#findings/${f.duplicate_of.id}`, class: "duplicate-of" }, f.duplicate_of.ref)
          : h("span", { class: "duplicate-of muted" }, f.duplicate_of.ref)] : null) : null,
      // #406: the findings closed as duplicates of this one
      (f.duplicates || []).length ? h("p", { id: "finding-duplicates" }, h("b", {}, "Has a duplicate: "),
        f.duplicates.flatMap((d, i) => [i ? ", " : "", h("a", { href: `#findings/${d.id}` }, d.ref), ` ${d.title}`])) : null,
      // #396: found in stored history, and whether it is happening now
      f.from_history ? h("p", { class: "small muted", id: "finding-from-history" },
        `${f.from_history[0].toUpperCase()}${f.from_history.slice(1)} (past readings go back at most ${f.history_days} days); ${(f.judgeable && f.judgeable.now_words) || (f.occurring ? "happening now" : "not on now")}.`) : null,
      // #472: a fault not on now that is not simply "stopped" still says when it last ended
      f.not_now && f.not_now.state !== "stopped" && f.not_now.end_local ? h("p", { class: "small muted", id: "finding-ended" },
        `The fault last ended ${f.not_now.end_local}.`) : null,
      // #396: stored history found later shows the fault went on after it was marked fixed (never reopens it)
      f.history_after_fix ? h("p", { class: "warn", id: "finding-after-fix" },
        `${f.history_after_fix[0].toUpperCase()}${f.history_after_fix.slice(1)}: the clear-period clock counts only from where that period ended.`) : null,
      check, repair, claimsBox,
      costLine(f.cost),
      f.action ? h("p", { class: "card" }, h("b", {}, "Check first: "), f.action) : null,
      f.owner_name ? h("p", { class: "small" }, `With ${f.owner_name}${f.owner_email ? ` <${f.owner_email}>` : ""}${f.due_local ? `, due ${f.due_local}` : ""}${f.overdue ? " (overdue)" : ""}`) : null,
      // #479: what the last hand-off's email did; "emailed" only when the mail server accepted it
      f.handoff ? h("p", { class: f.handoff.state === "emailed" ? "small" : "small warn", id: "finding-handoff" },
        `${f.handoff.words}, by ${f.handoff.by} ${f.handoff.at_local}`, f.handoff.since ? ` · since then ${f.handoff.since}` : "") : null,
      canAct() ? actions(f) : h("p", { class: "muted small" }, "Read-only: an operator or admin can act on this finding."),
      // #572: where its rule is tuned for its site (the server sends it to an admin only)
      f.tune ? h("p", { class: "small", id: "finding-tune" }, h("a", { href: f.tune.href, id: "finding-tune-link" }, f.tune.words),
        f.tune.missing ? h("span", { class: "muted" }, `. ${f.tune.missing}.`) : null) : null,
      liveBox, periods,
      h("section", { class: "card" }, h("div", { class: "row wrap" }, h("h2", { class: "sub" }, "The evidence as it was kept"), snapPick),
        h("p", { class: "muted small", id: "finding-evidence-words" }, "Kept as it was when it was taken, so it cannot change afterwards."), chart, about,
        // a snapshot no event of this finding produced: said, never charted as its evidence
        (f.unlinked_evidence || []).length ? h("p", { class: "warn", id: "finding-unlinked" },
          (f.unlinked_evidence || []).map((u) => `${kindWords(u.kind)} ${u.id}: ${u.unlinked}`).join("; ")) : null),
      links ? h("section", { class: "card" }, h("h2", { class: "sub" }, "Links sent"), links) : null,
      h("section", { class: "card" }, h("h2", { class: "sub" }, "History"), hist)].filter(Boolean));
    if (shown) showSnap(shown); else chart.replaceChildren(h("p", { class: "muted small" }, "No evidence kept yet."));
    if (lc) chartOf($("#finding-live"), lc);
    if (links) loadLinks(f, links);
  }

  async function loadLinks(f, el) {
    let ls;
    try { ({ data: ls } = await api("GET", `/findings/${f.id}/links`)); } catch (e) { el.textContent = e.message; return; }
    if (!ls.length) { el.replaceChildren(h("p", { class: "muted small" }, "None.")); return; }
    // #479: each one by what its email did, never "sent" alone; a working one's link and text can be shown again
    el.replaceChildren(h("ul", { class: "small" }, ls.map((l) => h("li", { "data-link": l.id },
      `${l.name}${l.email ? ` <${l.email}>` : ""}, link made by ${l.issued_by} ${l.created_at_local} · `,
      h("span", { class: (l.delivery || {}).state === "emailed" ? "delivery" : "delivery warn" }, (l.delivery || {}).words || ""), " · ",
      l.revoked_at ? `withdrawn by ${l.revoked_by} ${l.revoked_at_local}` : l.expires_at * 1000 < Date.now() ? `expired ${l.expires_at_local}` :
        [`works until ${l.expires_at_local}`, l.last_used_at ? `, last answered ${l.last_used_at_local}` : ", not answered yet", " ",
          ...(l.can_show ? [h("button", { type: "button", class: "link", "data-show-link": l.id, onclick: () => showMessage(f, l) }, "Show link and message"), " "] : []),
          h("button", { type: "button", class: "link", onclick: async () => {
            try { await api("POST", `/findings/${f.id}/links/${l.id}/revoke`, {}); notify("Link withdrawn", "done"); one(f.id); } catch (e) { notify(e.message); }
          } }, "Withdraw")]))));
  }

  // the link and the text it went with, to copy and pass on (#479: when no email went out, or again later); with no
  // public address the server says so and gives the link's path (#579)
  function handText(out) {
    const text = h("textarea", { rows: 10, readonly: true, class: "mono small", id: "send-text" }, out.text);
    return h("div", {},
      out.link_error ? h("p", { class: "warn small", id: "send-link" }, `${out.link_error} Until then, pass this link on yourself: ${location.origin}${out.path}`) : null,
      h("p", { class: "small" }, "The same text, to paste into a work-order system:"), text,
      h("p", { class: "small" }, h("button", { type: "button", onclick: () => { text.select(); navigator.clipboard && navigator.clipboard.writeText(out.text); } }, "Copy text")));
  }

  async function showMessage(f, l) {
    let out;
    try { ({ data: out } = await api("GET", `/findings/${f.id}/links/${l.id}/message`)); } catch (e) { notify(e.message); return; }
    await uiDialog({ title: `The link for ${l.name}`, ok: "Done", cancel: null,
      body: h("div", {}, h("p", { class: out.delivery.state === "emailed" ? "small" : "warn small" }, `${out.delivery.words[0].toUpperCase()}${out.delivery.words.slice(1)}.`),
        out.url ? h("p", { class: "small mono", id: "send-url" }, out.url) : null, handText(out)) });
  }

  async function step(f, action, body) {
    try { await api("POST", `/findings/${f.id}/${action}`, body || {}); one(f.id); return true; }
    catch (e) { notify(e.message); return false; }
  }
  // #484: a dialog's step is sent from inside it: a refusal is said there and the dialog keeps what was typed
  const filled = (v) => Object.fromEntries(Object.entries(v).filter(([, x]) => x));
  const inDialog = (f, action, body) => async (v) => { await api("POST", `/findings/${f.id}/${action}`, body ? body(v) : filled(v)); one(f.id); return true; };

  // #607: a due day is read on the site's clock, due by its end there: said before it is saved
  const dueHint = (f) => `A day on the site's clock, ${zoneName(f.tz)}: due by the end of that day there.`;
  function actions(f) {
    const open = ["new", "acknowledged", "assigned", "recurred"].includes(f.state);
    const b = (label, fn, cls) => h("button", { type: "button", class: cls || "", "data-act": label, onclick: fn }, label);
    return h("div", { class: "row wrap finding-actions" },
      f.state === "new" ? b("Acknowledge", () => step(f, "ack")) : null,
      open && !f.withheld ? b("Send to…", () => sendDialog(f), "primary") : null, // #408: nothing of it to hand on
      open ? b("Assign", () => uiDialog({ title: "Assign", text: "Who it is with, and how to reach them: an email or a phone number is needed.",
        fields: [{ name: "owner_name", label: "Who (needed)", required: true },
          { name: "owner_email", label: "Email", hint: "this or a phone number is needed" },
          { name: "owner_phone", label: "Phone", hint: "this or an email is needed" }, { name: "due", label: "Due (YYYY-MM-DD, optional)", hint: dueHint(f) }],
        ok: "Assign", submit: inDialog(f, "assign") })) : null,
      open ? b("Report fixed", () => uiDialog({ title: "Report it fixed",
        fields: [{ name: "found", label: "What was found" }, { name: "done", label: "What was done (needed)", required: true },
          { name: "by", label: "By (if not you)" }], ok: "Report fixed", submit: inDialog(f, "fixed") })) : null,
      f.can_verify ? b("Confirm verified", () => step(f, "verify"), "primary") : null,
      !["verified", "wontfix"].includes(f.state) ? b("Won't fix", () => wontfix(f)) : null,
      f.state === "wontfix" ? b("Reopen", () => uiDialog({ title: "Reopen", fields: [{ name: "note", label: "Why (needed)", required: true }],
        ok: "Reopen", submit: inDialog(f, "reopen") })) : null,
      open && f.class !== "safety" && !f.snoozed ? b("Snooze", async () => {
        // days in the site's zone, as the server reads the date; a snooze ends as its day starts, so tomorrow is the first
        const ymd = BalerChart.wall(Date.now(), f.tz).slice(0, 10);
        const date = (n) => new Date(Date.parse(ymd) + n * 86400e3); // a bare date: UTC in, UTC out
        const day = (n) => date(n).toISOString().slice(0, 10);
        const word = (n) => date(n).toLocaleDateString("en-GB", { timeZone: "UTC", weekday: "short", day: "numeric", month: "short" }).replace(",", "");
        const quick = [["Tomorrow", 1], ["Monday", (8 - date(0).getUTCDay()) % 7 || 7], ["One week", 7]]
          .filter(([, n], i, all) => all.findIndex((x) => x[1] === n) === i) // on a Sunday or a Monday two are the same day
          .flatMap(([label, n]) => [h("button", { type: "button", "data-snooze": day(n), onclick: (ev) => {
            if (ev.detail > 1) return; // the second click of a double-click on Snooze lands here
            ev.target.form.elements.until.value = day(n); ev.target.form.querySelector("#ui-dialog-ok").click(); } }, `${label}, ${word(n)}`), " "]);
        await uiDialog({ title: "Snooze until", ok: "Snooze", body: h("p", {}, quick),
          fields: [{ name: "until", label: "or another day", type: "date", min: day(1), required: true,
            hint: `A day on the site's clock, ${zoneName(f.tz)}: the snooze ends as that day starts there.` }], submit: inDialog(f, "snooze") });
      }) : null,
      f.snoozed ? b("Unsnooze", () => step(f, "unsnooze")) : null,
      b("Add fresh evidence", () => step(f, "recompute"), "link"),
      h("span", { class: "muted small", id: "finding-fresh-words" }, " Works out the evidence again now and keeps it beside the first, dated; once an hour at most."));
  }

  async function wontfix(f) {
    const sel = h("select", { name: "reason" }, (f.wontfix_reasons || []).map((r) => h("option", { value: r }, r)));
    const note = h("input", { name: "note", placeholder: "note (optional)" });
    // #406: a duplicate names the finding it duplicates
    const dup = h("input", { name: "duplicate_of", placeholder: "F-12" });
    const dupBox = h("label", { id: "wontfix-duplicate", hidden: true }, "Duplicate of (needed: its number) ", dup);
    sel.addEventListener("change", () => { dupBox.hidden = sel.value !== "duplicate"; });
    await uiDialog({ title: "Close as won't fix", body: h("div", {}, h("label", {}, "Reason ", sel), h("br"), dupBox, h("br"), note), ok: "Won't fix", danger: true,
      submit: inDialog(f, "wontfix", () => ({ reason: sel.value, note: note.value || undefined,
        duplicate_of: sel.value === "duplicate" ? dup.value : undefined })) });
  }

  // where the link opens is an admin's setting (Users page)
  const LINK_OPENS = { network: "on the building network only", sign_in: "anywhere; away from the building network it asks them to sign in to Baler", link: "anywhere, without signing in" };
  async function sendDialog(f) {
    let opens = "";
    try {
      const s = Object.fromEntries((await api("GET", "/settings")).data.map((x) => [x.key, x.value]));
      opens = ` The link works for ${s.findings.link_days} days and opens ${LINK_OPENS[s.repair_links]}.`;
    } catch (e) { notify(e.message); return; }
    let v;
    const out = await uiDialog({ title: `Send ${f.ref} to someone`, text: `They get an email with everything needed, and a link to this one finding.${opens}`,
      fields: [{ name: "name", label: "Name (needed)", required: true }, { name: "email", label: "Email (needed)", required: true },
        { name: "due", label: "Due (YYYY-MM-DD, optional)", hint: dueHint(f) }, { name: "note", label: "Note (optional)" }], ok: "Send",
      submit: async (typed) => { v = typed; return (await api("POST", `/findings/${f.id}/send`, filled(typed))).data; } });
    if (!out) return;
    await uiDialog({ title: out.emailed ? `Emailed to ${v.name}` : "Link made, not emailed: pass it on yourself", ok: "Done", cancel: null,
      body: h("div", {}, out.email_error ? h("p", { class: "warn small" }, out.email_error) : null, handText(out)) });
    one(f.id);
  }

  window.BalerFindings = { today, findings };
})();
