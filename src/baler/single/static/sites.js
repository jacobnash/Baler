// What belongs to a building: who to call (baler.single.contacts), a copy of it (site_copy). Built with h() only: nothing typed or stored goes into innerHTML.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, plural } = UI;
  const $ = (sel) => document.querySelector(sel);
  const idOf = (r) => (r.id && typeof r.id === "object" ? r.id.val : r.id);

  const TRADES = ["Caretaker", "HVAC", "Controls", "Electrical", "Plumbing", "Refrigeration", "Fire safety", "Lifts", "Landlord"];
  async function contactForm(site, c, done) {
    const f = Object.fromEntries(["trade", "name", "company", "phone", "email", "note"].map((k) => [k, h("input", { value: (c || {})[k] || "", id: `contact-${k}`,
      list: k === "trade" ? "contact-trades" : null, type: k === "email" ? "email" : "text" })]));
    const words = { trade: "Trade", name: "Name", company: "Company", phone: "Phone", email: "Email", note: "Note" };
    const body = h("div", {}, h("datalist", { id: "contact-trades" }, TRADES.map((t) => h("option", { value: t }))),
      Object.entries(f).map(([k, el]) => h("label", {}, words[k], h("br"), el)));
    if (await UI.uiDialog({ title: c ? "Change a contact" : "New contact", text: "Shown to people signed in who can open this building.", body, ok: "Save" }) === null) return;
    try {
      await api("POST", "/contacts", { site, ...(c ? { id: c.id } : {}), ...Object.fromEntries(Object.entries(f).map(([k, el]) => [k, el.value])) });
      done();
    } catch (e) { notify(e.message); }
  }
  async function contacts(site, box) {
    let list;
    try { list = (await api("GET", `/contacts?${new URLSearchParams({ site })}`)).data; } catch (e) { box.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    const again = () => contacts(site, box), edit = UI.isEditor();
    box.replaceChildren(h("h3", {}, "Who to call"), list.length ? h("div", { class: "scroll" }, h("table", { class: "grid small wrap-cells", id: "contacts" },
      h("thead", {}, h("tr", {}, ["Trade", "Name", "Company", "Phone", "Email", "Note", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, list.map((c) => h("tr", {}, h("td", {}, c.trade), h("td", {}, c.name), h("td", {}, c.company),
        h("td", {}, c.phone ? h("a", { href: `tel:${c.phone.replace(/[^\d+*#,;]/g, "")}` }, c.phone) : ""), h("td", {}, c.email ? h("a", { href: `mailto:${encodeURIComponent(c.email).replace("%40", "@")}` }, c.email) : ""),
        h("td", {}, c.note), h("td", {}, edit ? [h("button", { type: "button", class: "small", onclick: () => contactForm(site, c, again) }, "Change"), " ",
          h("button", { type: "button", class: "small", onclick: async () => {
            if (!(await UI.askConfirm(`Remove ${c.name} (${c.trade})?`, "Remove"))) return;
            try { await api("DELETE", `/contacts/${c.id}`); again(); } catch (e) { notify(e.message); }
          } }, "Remove")] : "")))))) : h("p", { class: "muted small" }, "No contacts yet."),
    edit ? h("button", { type: "button", class: "small", id: "contact-add", onclick: () => contactForm(site, null, again) }, "Add a contact") : "");
  }

  function copySite(r) {
    const panel = $("#rec-panel"), from = "@" + idOf(r);
    const inp = (id, attrs) => h("input", { id: `copy-${id}`, ...attrs });
    const name = inp("name", { size: 30 }), tz = inp("tz", { size: 16, placeholder: "e.g. New_York" }), country = inp("country", { size: 6, placeholder: "US" });
    const area = inp("area", { type: "number", min: 0, step: "any", style: "width:8em" }), unit = h("select", { id: "copy-area-unit", "aria-label": "area unit" }, h("option", {}, "ft²"), h("option", {}, "m²"));
    const says = h("div", { id: "copy-says", role: "status" });
    const go = h("button", { type: "button", class: "primary", id: "copy-create", disabled: true }, "Create the copy");
    const send = (dry) => api("POST", "/records/copy-site", { from, dis: name.value.trim(), tz: tz.value.trim(), dry_run: dry, ...(country.value.trim() ? { country: country.value.trim() } : {}),
      ...(area.value ? { area: { val: Number(area.value), unit: unit.value } } : {}) }).then((x) => x.data);
    const look = async () => {
      go.disabled = true;
      try {
        const p = await send(true);
        const also = [p.calendar_entries ? plural(p.calendar_entries, "calendar entry", "calendar entries") : "", p.tariff ? "its tariff" : "", p.limits ? "its baseline limits" : ""].filter(Boolean);
        says.replaceChildren(h("p", {}, `This makes the site ${p.site} (${p.tz}) with ${plural(p.equips.length, "unit")} and ${plural(p.points, "point")}${also.length ? `, and copies ${also.join(", ")}` : ""}.`),
          h("details", {}, h("summary", {}, "The units"), h("p", { class: "small" }, p.equips.join(", "))),
          p.points_not_commandable ? h("p", { class: "small" }, `${plural(p.points_not_commandable, "point")} can be commanded or ${p.points_not_commandable === 1 ? "has" : "have"} write limits at the old site. The copies can't be commanded until an admin sets that, one point at a time.`) : "",
          p.points_left_out ? h("p", { class: "small" }, `${plural(p.points_left_out, "point")} left out: computed ones are made again by their calculation, and one on no unit can't be copied.`) : "",
          p.admin_sets.length ? h("p", { class: "small" }, `An admin sets the ${p.admin_sets.join(" and the ")}.`) : "",
          h("p", { class: "small muted" }, `Not copied: ${p.not_copied.join("; ")}.`));
        go.disabled = false;
      } catch (e) { says.replaceChildren(h("p", { class: "error" }, e.message)); }
    };
    go.addEventListener("click", async () => {
      go.disabled = true;
      try { const p = await send(false); await UI.reloadTree(); UI.openRecord(UI.refOf(p.id)); notify(`Created ${p.site}. It is waiting for data: connect its controllers, or load its readings from a file.`, "done"); }
      catch (e) { go.disabled = false; says.replaceChildren(h("p", { class: "error" }, e.message)); }
    });
    const card = h("div", { class: "card rec-card", id: "copy-site" }, h("h3", {}, `New site like ${r.dis || "this one"}`), h("label", {}, "Name ", name), h("label", {}, "Time zone ", tz), h("label", {}, "Country ", country),
      h("label", {}, "Floor area ", area, unit), h("div", { class: "row" }, h("button", { type: "button", id: "copy-preview", onclick: look }, "Preview"), go), says);
    card.addEventListener("input", () => { go.disabled = true; });  // what is created is what was previewed
    panel.replaceChildren(card);
  }


  function more(r, box) {
    const people = h("div", {});
    box.replaceChildren(people);
    contacts("@" + idOf(r), people);
  }
  window.BalerSites = { more, copySite };
})();
