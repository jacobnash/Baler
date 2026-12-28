// What belongs to a building: who to call (baler.single.contacts). Built with h() only: nothing typed or stored goes into innerHTML.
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



  function more(r, box) {
    const people = h("div", {});
    box.replaceChildren(people);
    contacts("@" + idOf(r), people);
  }
  window.BalerSites = { more };
})();
