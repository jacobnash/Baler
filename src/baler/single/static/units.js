// What a unit's or a site's own page leads with (baler.single.unit_page): a unit's readings beside their setpoints, what
// feeds it, where and what it is. Built with h() only: nothing typed or stored goes into
// innerHTML.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, plural } = UI;
  const $ = (sel) => document.querySelector(sel);
  const idOf = (r) => (r.id && typeof r.id === "object" ? r.id.val : r.id);
  const ask = (path, id) => api("GET", `${path}?${new URLSearchParams({ id: "@" + id })}`).then((x) => x.data);
  let shown = 0;  // a reply for the record shown before this one is not drawn

  const value = (x) => (x.val == null ? "no reading" : typeof x.val === "boolean" ? (x.val ? "on" : "off")
    : typeof x.val === "number" ? `${Math.round(x.val * 100) / 100}${x.unit ? ` ${x.unit}` : ""}` : String(x.val));
  // a reading that can't be trusted now says so beside it
  const doubt = (x) => (x.val != null && ["stale", "fault", "down"].includes(x.status) ? h("span", { class: "warn" }, ` ⚠ ${x.status === "stale" ? "not reporting" : x.why || "not to be trusted"}`) : "");
  const runs = (x) => (!x || x.val == null ? "" : x.status === "stale" ? "was " + (x.val ? "running" : "off") + ", not reporting now" : x.val ? "running" : "off");
  const against = (r) => r.setpoints.map((s) => (r.setpoints.length > 1 ? `${s.dis}: ` : "") + value(s)).join("; ");
  const open = (id) => (ev) => { if (ev.metaKey || ev.ctrlKey) return; ev.preventDefault(); UI.openRecord(id); };
  const unitLink = (x) => h("a", { href: `#points/${x.id}`, onclick: open(x.id) }, x.dis);

  function readingsTable(rows, tz) {
    return h("div", { class: "scroll" }, h("table", { class: "grid small wrap-cells" }, h("thead", {}, h("tr", {}, ["Point", "Now", "Setpoint", "Read at"].map((c) => h("th", {}, c)))),
      h("tbody", {}, rows.map((r) => h("tr", { "data-reading": r.dis }, h("td", {}, r.dis), h("td", {}, h("b", {}, value(r)), doubt(r)), h("td", {}, against(r)),
        h("td", { class: "muted" }, UI.fmtEpoch(r.at, tz)))))));
  }

  const PLACE = { floor: "Floor", room: "Room", make: "Make", model: "Model", serialNumber: "Serial number" };
  const SITE_FACTS = { primaryFunction: "Building type", buildingNumber: "Building number", geoAddr: "Address", geoCity: "City" };
  // each one, or that it is not recorded; an operator or admin changes them, through the record editor
  function facts(r, names, have, note) {
    const change = async () => {
      const fields = Object.entries(names).map(([name, label]) => ({ name, label, value: have[name] || "" }));
      const got = await UI.uiDialog({ title: `About ${r.dis || "this"}`, text: note, fields, ok: "Save" });
      if (!got) return;
      const set = {}, remove = [];
      for (const k of Object.keys(names)) {
        const v = got[k].trim();
        if (v === (have[k] || "")) continue;
        if (v) set[k] = v; else remove.push(k);
      }
      if (!Object.keys(set).length && !remove.length) return;
      try {
        await api("PATCH", "/records", { id: "@" + idOf(r), ...(Object.keys(set).length ? { set } : {}), ...(remove.length ? { remove } : {}) });
        UI.openRecord(idOf(r));
      } catch (e) { notify(e.message); }
    };
    return h("p", { class: "small", id: "unit-facts" }, Object.entries(names).map(([k, label]) => `${label}: ${have[k] || "not recorded"}`).join(" · "), " ",
      UI.isEditor() ? h("button", { type: "button", class: "small", id: "unit-facts-edit", onclick: change }, "Change") : "");
  }


  function drawUnit(r, s) {
    const top = s.readings.filter((x) => x.setpoints.length || x.zone).slice(0, 8), rest = s.readings.filter((x) => !top.includes(x));
    const site = s.site ? [s.site.dis, s.site.geoAddr, s.site.geoCity].filter(Boolean).join(", ") : "on no site";
    return h("section", { class: "card", id: "unit-card" }, h("h2", { class: "sub" }, s.dis, " ", h("span", { class: "muted small", id: "unit-runs" }, runs(s.running))),
      h("p", { class: "small" }, site),
      top.length ? readingsTable(top, s.tz) : h("p", { class: "muted small" }, "No reading here has a setpoint beside it."),
      rest.length ? h("details", {}, h("summary", { class: "small" }, `${plural(rest.length, "other point")}`), readingsTable(rest, s.tz)) : "",
      h("h3", {}, "Fed by"), s.upstream.length ? h("ul", { id: "unit-upstream" }, s.upstream.map((u) => h("li", {}, unitLink(u), runs(u.running) ? `: ${runs(u.running)}` : "",
        u.readings.map((x) => h("div", { class: "small" }, `${x.dis} `, h("b", {}, value(x)), ` (setpoint ${against(x)})`, doubt(x))))))
        : h("p", { class: "muted small", id: "unit-upstream" }, "Nothing is recorded as feeding this unit."),
      facts(r, PLACE, s.place, "Where it is and what it is. Clear a box when it is not known. Floor and room show on findings raised from now on."),
      h("button", { type: "button", class: "small", onclick: () => show(r) }, "Refresh"));
  }

  function drawSite(r, s) {
    const wait = s.points - s.with_readings;
    return h("section", { class: "card", id: "site-card" }, h("h2", { class: "sub" }, s.dis),
      s.points && wait ? h("p", { class: "warn small", id: "site-waiting" }, s.with_readings ? `Waiting for data: ${wait} of ${plural(s.points, "point")} have no reading yet.`
        : `Waiting for data: none of its ${plural(s.points, "point")} has a reading yet.`) : "",
      facts(r, SITE_FACTS, s.facts, "The building type is what it is compared by, and a hospital's or a laboratory's airflow is treated as set by code. Words such as Office, K-12 School, Hospital, Laboratory, Retail Store."));
  }

  async function show(r) {
    const n = ++shown, box = $("#unit-summary"), mine = () => n === shown;
    box.replaceChildren();
    $("#tags-more").open = !r.equip;  // a unit leads with its readings; its tags are a click away (#400)
    if (!r.equip && !r.site) return;
    let s;
    try { s = await ask("/records/summary", idOf(r)); } catch (e) { if (mine() && e.status !== 401) box.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!mine()) return;
    box.replaceChildren(s.kind === "site" ? drawSite(r, s) : drawUnit(r, s));
    if (window.innerWidth <= 760) box.scrollIntoView({ block: "start" });
  }
  window.BalerUnits = { show, clear: () => { shown++; $("#unit-summary").replaceChildren(); } };
})();
