// Users (admins): who may sign in, with what role, and what they may reach. Every change here ends that
// user's earlier sessions (the server's doing, not the page's). Built with h() only: nothing a user typed, or the
// server sent, goes into innerHTML.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify, askConfirm, uiDialog } = UI;
  const $ = (sel) => document.querySelector(sel);
  const gen = {};
  const latest = (k) => { const g = (gen[k] = (gen[k] || 0) + 1); return () => gen[k] === g; };
  const when = UI.fmtEpoch;
  const ROLES = ["viewer", "operator", "admin", "device"];
  let SITES = [];  // every site: [{id, uri, dis}]
  let sitesWhy = "The list of sites is still loading.";  // why SITES can't be chosen from; "" once it can

  async function loadSites() {
    try {
      const { data } = await api("GET", "/api/read?filter=site");
      if (data.meta && data.meta.err) throw new Error(data.meta.dis || "the server could not read them");
      // a ref id escapes what a ref can't hold as ~XX (Haystack ids); the user's sites are the plain URIs
      const uriOf = (id) => decodeURIComponent(id.replace(/~([0-9A-Fa-f]{2})/g, "%$1"));
      SITES = (data.rows || []).map((r) => ({ id: r.id.val, uri: uriOf(r.id.val), dis: r.dis || r.id.dis || r.id.val }))
        .sort((a, b) => a.dis.localeCompare(b.dis));
      sitesWhy = "";
    } catch (e) { SITES = []; sitesWhy = `The list of sites could not be loaded (${e.message}). Reload the page to try again.`; }
  }
  const siteName = (uri) => (SITES.find((x) => x.uri === uri || x.id === uri) || {}).dis || uri;
  const limitable = (u) => u.role === "viewer" || u.role === "operator";
  function sitesText(u) {
    const back = u.sites ? `; as viewer or operator: ${u.sites.map(siteName).join(", ") || "no site"}` : "";
    if (!limitable(u)) return u.role === "admin" ? `every site (admin)${back}` : "";
    return u.sites ? u.sites.map(siteName).join(", ") || "no site" : "every site";
  }

  // a one-time password, shown once, with a plain way to copy it
  function showOnce(email, pw) {
    const box = h("input", { class: "mono", readonly: true, value: pw, "data-once": "1" });
    uiDialog({ title: `One-time password for ${email}`, ok: "Done", cancel: null,
      body: h("div", {}, h("p", { class: "small" }, "Give it to them yourself. It is not shown again; at their next sign-in they must choose their own."), box) });
    box.select();
  }

  async function load() {
    const ok = latest("users");
    const list = $("#user-list");
    let users;
    try { ({ data: users } = await api("GET", "/auth/users")); } catch (e) { if (ok()) list.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    const me = (UI.me && UI.me()) || {};
    // only an admin who may save code can allow it for another; anyone's can be taken away (the server's rule)
    const givers = users.filter((u) => u.role === "admin" && u.code && !u.disabled).map((u) => u.email);
    const mayGive = givers.includes(me.email);
    const rows = users.map((u) => h("tr", { "data-user": u.email },
      h("td", {}, u.email, u.id === me.id ? h("span", { class: "muted small" }, " (you)") : null),
      h("td", {}, u.display_name || ""),
      h("td", {}, roleSelect(u)),
      h("td", {}, u.disabled ? "disabled" : u.must_change ? "must choose a password" : "active"),
      h("td", { class: "small", "data-sites-of": u.email }, sitesText(u),
        limitable(u) ? [" ", h("button", { type: "button", class: "link small", "data-act": "sites", onclick: () => pickSites(u) }, "change")] : null),
      h("td", { class: "small" }, u.role === "admin" ? h("label", { title: "may save calc expressions, rule code, saved functions and jobs, and use the Console" },
        h("input", { type: "checkbox", "data-code-of": u.email, checked: !!u.code, disabled: !u.code && !mayGive,
          onchange: (ev) => grantCode(u, ev.target) }), " may save code",
        !u.code && !mayGive ? h("div", { class: "muted code-why" }, `You can't allow this: only an admin who may save code can (${givers.join(", ") || "no account here now"}).`) : null) : ""),
      h("td", { class: "small" }, when(u.created_at)),
      h("td", { class: "row" },
        u.role === "device" ? null : h("button", { type: "button", "data-act": "access", onclick: () => personAccess(u) }, "Access"),
        h("button", { type: "button", "data-act": "toggle", onclick: () => change(u, { disabled: !u.disabled }) }, u.disabled ? "Enable" : "Disable"),
        h("button", { type: "button", "data-act": "password", onclick: () => resetPassword(u) }, "Reset password"),
        h("button", { type: "button", class: "danger", "data-act": "delete", onclick: () => remove(u) }, "Delete"))));
    list.replaceChildren(h("table", { class: "grid", id: "users-table" },
      h("thead", {}, h("tr", {}, ["Email", "Name", "Role", "State", "Sites", "Code", "Created", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows)));
    if ($("#user-audit-box").open) loadAudit();
  }

  function roleSelect(u) {
    const sel = h("select", { "data-role-of": u.email, onchange: () => changeRole(u, sel) },
      ...ROLES.map((r) => h("option", { value: r, selected: r === u.role }, r)));
    return sel;
  }

  // an admin or device made a viewer or operator: which sites is asked, unless they still have a limit from before
  function changeRole(u, sel) {
    const role = sel.value, undo = () => { sel.value = u.role; };
    if (limitable({ role }) && !limitable(u) && !u.sites) pickSites(u, role).then((sent) => { if (!sent) undo(); });
    else change(u, { role }, undo);
  }

  async function change(u, body, undo) {
    gen.users = (gen.users || 0) + 1;
    try {
      await api("PATCH", `/auth/users/${encodeURIComponent(u.id)}`, body);
      notify(`Changed ${u.email}: their earlier sessions have ended.`, "done");
    } catch (e) { notify(e.message); if (undo) undo(); }
    load();
  }

  // saving code is its own grant: asked, because it is audited and signs them out
  async function grantCode(u, box) {
    const on = box.checked;
    let keys = "";
    if (on) try {  // an admin key made for them earlier, by whoever, can do it too from then on (#611)
      const theirs = (await api("GET", "/auth/api-keys")).data.filter((k) => k.user_id === u.id && k.role === "admin" && k.state === "active");
      if (theirs.length) keys = ` Whoever holds an admin API key made for them can then do the same: ${theirs.map((k) => `${k.name} (made by ${k.created_by || "not known"})`).join(", ")}. Revoke any you don't know on the API keys page first.`;
    } catch (e) { notify(e.message); box.checked = false; return; }
    const sure = await askConfirm(on ? `Let ${u.email} save calc expressions, rule code, saved functions and jobs, and run code in the Console?${keys} It goes in the audit, and signs them out.`
      : `Stop ${u.email} saving code and using the Console? It goes in the audit, and signs them out.`, on ? "Grant" : "Take away");
    if (!sure) { box.checked = !on; return; }
    change(u, { code: on }, () => { box.checked = !on; });
  }

  // which sites a viewer or operator may reach. Every site is its own choice, confirmed when they were limited;
  // nothing ticked is refused (#593). `role`: the role they are being given with the sites; nothing starts ticked.
  // Answers whether a change was sent.
  async function pickSites(u, role) {
    await loadSites();
    if (sitesWhy) { notify(sitesWhy); return false; }
    const send = (sites) => { change(u, role ? { role, sites } : { sites }); return true; };
    // a site they have that is no longer in the list keeps its row, by its id: never dropped unseen by a save
    const rows = [...SITES, ...(u.sites || []).filter((s) => !SITES.some((x) => x.uri === s)).map((s) => ({ uri: s, dis: s, gone: true }))];
    const boxes = rows.map((s) => h("input", { type: "checkbox", value: s.uri, "data-site": s.dis, checked: !!(u.sites && u.sites.includes(s.uri)) }));
    const every = h("input", { type: "checkbox", "data-every-site": "1", checked: !u.sites && !role });
    const check = () => {
      for (const b of boxes) b.disabled = every.checked;
      every.setCustomValidity(every.checked || boxes.some((b) => b.checked) ? ""
        : "Tick at least one site, or Every site. To take all their access away, cancel and disable the account.");
    };
    const title = role ? `Sites for ${u.email} as ${role}` : `Sites for ${u.email}`;
    const body = h("div", { onchange: check }, h("p", { class: "small" }, "Tick the sites they may reach, or Every site. Any change signs them out."),
      h("label", { class: "row" }, every, " ", h("b", {}, "Every site"), " (and any added later)"),
      ...rows.map((s, i) => h("label", { class: "row" }, boxes[i], " ", s.dis, s.gone ? h("span", { class: "muted small" }, " (no longer in the list of sites)") : null)));
    check();
    if ((await uiDialog({ title, body, ok: "Save" })) === null) return false;
    if (every.checked) {
      if (!u.sites && !role) return false;  // as it was
      const now = role ? "" : ` They are limited to ${sitesText(u)} now.`;
      return (await askConfirm(`Give ${u.email} every site${role ? ` as ${role}` : ""}, and any added later?${now} It goes in the audit, and signs them out.`,
        "Give every site")) && send("all");
    }
    return send(boxes.filter((b) => b.checked).map((b) => b.value));
  }

  async function resetPassword(u) {
    const got = await uiDialog({ title: `Reset the password of ${u.email}`,
      text: "Leave it empty for a one-time password. Either way their sessions end, and at their next sign-in they must choose their own.",
      fields: [{ name: "password", type: "password", label: "New password (at least 12 characters, or empty)", value: "" }], ok: "Reset" });
    if (!got) return;
    try {
      const { data } = await api("POST", `/auth/users/${encodeURIComponent(u.id)}/password`, got.password ? { password: got.password } : {});
      if (data.one_time_password) showOnce(u.email, data.one_time_password);
      else notify(`New password set for ${u.email}. They must choose their own at their next sign-in.`, "done");
    } catch (e) { notify(e.message); }
    load();
  }

  // everything one person still holds, and one button to end it all (#555)
  async function personAccess(u) {
    let a;
    try { a = (await api("GET", `/auth/users/${encodeURIComponent(u.id)}/access`)).data; } catch (e) { notify(e.message); return; }
    const part = (title, heads, rows, none) => [h("h4", {}, `${title} (${rows.length})`), rows.length ? h("table", { class: "grid small wrap-cells" },
      h("thead", {}, h("tr", {}, heads.map((x) => h("th", {}, x)))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, c || "")))))) : h("p", { class: "muted small" }, none)];
    const keyRow = (k) => [k.name, k.role, k.expires_at ? when(k.expires_at) : "never", k.state];
    const body = h("div", { class: "person-access" },
      h("p", {}, a.last_sign_in ? `Last sign-in: ${when(a.last_sign_in.ts)}${a.last_sign_in.ip ? ` from ${a.last_sign_in.ip}` : ""}.` : "No sign-in is recorded.",
        a.user.disabled ? " The account is disabled." : ""),
      part("Open sessions", ["Signed in", "Last used", "From"], a.sessions.map((s) => [when(s.started), when(s.seen), s.ip]), "None."),
      part("API keys", ["Name", "Role", "Expires", "State"], a.keys.map(keyRow), "None."),
      part("Repair links", ["Finding", "", "Sent to", "Expires"], a.links.map((l) => [l.finding, l.title, `${l.to} <${l.email || "no address"}>`, when(l.expires_at)]), "None that still work."),
      a.keys_made_for_others.length ? [...part("Keys they made for others or for nobody", ["Name", "Role", "Expires", "State", "For"], a.keys_made_for_others.map((k) => [...keyRow(k), k.user || "nobody"]), ""),
        h("p", { class: "small warn" }, "These are not ended here, because other things may run on them. If this person may have kept a copy, revoke them on the API keys page.")] : null);
    if ((await uiDialog({ title: `What ${u.email} still holds`, body, ok: "End all access", danger: true, cancel: "Close" })) === null) return;
    if (!(await askConfirm(`End all access of ${u.email}? The account is disabled, and their sessions, API keys and repair links stop working at once. Keys and links can't be brought back. It goes in the audit.`, "End all access"))) return;
    try {
      const { data } = await api("POST", `/auth/users/${encodeURIComponent(u.id)}/end-access`);
      notify(`Ended for ${u.email}: ${UI.plural(data.sessions, "session")}, ${UI.plural(data.api_keys.length, "API key")}, ${UI.plural(data.repair_links.length, "repair link")}. The account is disabled.`, "done");
    } catch (e) { notify(e.message); }
    load();
    loadSessions();
  }

  async function remove(u) {
    if (!(await askConfirm(`Delete ${u.email}? They are signed out at once and can't sign in again.`, "Delete"))) return;
    try { await api("DELETE", `/auth/users/${encodeURIComponent(u.id)}`); } catch (e) { notify(e.message); }
    load();
  }

  // a viewer or operator is added with a site, or with every site, chosen: never by leaving it alone
  function checkSite() {
    const f = $("#user-form"), ask = limitable({ role: f.role.value });
    f.site.disabled = !ask;
    f.site.setCustomValidity(!ask || f.site.value ? "" : sitesWhy || "Choose a site, or every site.");
  }

  function wireForm() {
    const f = $("#user-form");
    if (!f || f.dataset.wired) return;
    f.dataset.wired = "1";
    f.addEventListener("change", checkSite);
    f.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      $("#user-msg").textContent = "";
      const body = { email: f.email.value.trim(), role: f.role.value };
      if (f.display_name.value.trim()) body.display_name = f.display_name.value.trim();
      if (f.password.value) body.password = f.password.value;
      if (limitable(body)) body.sites = f.site.value === "all" ? "all" : [f.site.value];
      try {
        const { data } = await api("POST", "/auth/users", body);
        f.reset();
        checkSite();
        if (data.one_time_password) showOnce(data.email, data.one_time_password);
        else notify(`Added ${data.email}.`, "done");
      } catch (e) { $("#user-msg").textContent = e.message; }
      load();
    });
  }

  // what a password must be and how sign-ins are held: what always applies, in the server's words, and what an admin sets
  async function loadRules() {
    const ok = latest("rules"), f = $("#sign-in-rules");
    let row, links;
    try { const { data } = await api("GET", "/settings"); [row, links] = ["sign_in", "repair_links"].map((k) => data.find((s) => s.key === k)); } catch (e) { if (ok()) $("#sign-in-msg").textContent = e.message; return; }
    if (!ok()) return;
    $("#sign-in-always").replaceChildren(...row.rules.map((t) => h("p", {}, t)));
    for (const [k, v] of Object.entries(row.value)) f[k].value = v;
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      $("#sign-in-msg").textContent = "";
      const sign_in = Object.fromEntries(Object.keys(row.value).map((k) => [k, Number(f[k].value)]));
      try { await api("PATCH", "/settings", { sign_in }); notify("Sign-in rules saved.", "done"); } catch (e) { $("#sign-in-msg").textContent = e.message; return; }
      loadRules();
    };
    const g = $("#repair-links");
    g.reach.value = links.value;
    $("#repair-links-note").textContent = links.note;
    g.onsubmit = async (ev) => {
      ev.preventDefault();
      $("#repair-links-msg").textContent = "";
      try { await api("PATCH", "/settings", { repair_links: g.reach.value }); notify("Repair links saved.", "done"); } catch (e) { $("#repair-links-msg").textContent = e.message; }
    };
  }

  // the text everyone sees before signing in (#552)
  async function loadBanner() {
    const ok = latest("banner"), f = $("#banner-form"), msg = $("#banner-msg");
    const draw = () => { $("#banner-preview").textContent = f.text.value.trim() || "(no message)"; };
    let row;
    msg.textContent = "";
    try { row = (await api("GET", "/settings")).data.find((s) => s.key === "login_banner"); } catch (e) { if (ok()) msg.textContent = e.message; return; }
    if (!ok()) return;
    f.text.value = row.value;
    draw();
    f.oninput = draw;
    const save = async (login_banner, said) => {
      try { await api("PATCH", "/settings", { login_banner }); notify(said, "done"); } catch (e) { msg.textContent = e.message; return; }
      loadBanner();
    };
    f.onsubmit = (ev) => { ev.preventDefault(); save(f.text.value, f.text.value.trim() ? "Message saved." : "Message cleared."); };
    $("#banner-clear").onclick = () => save("", "Message cleared.");
  }

  async function loadSessions() {
    const ok = latest("sessions"), list = $("#session-list");
    let got;
    try { ({ data: got } = await api("GET", "/auth/sessions")); } catch (e) { if (ok()) list.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    list.replaceChildren(h("table", { class: "grid small", id: "sessions-table" },
      h("thead", {}, h("tr", {}, ["Who", "Role", "Signed in", "Last used", "From", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, got.map((s) => h("tr", { "data-session-of": s.email }, h("td", {}, s.email, s.current ? h("span", { class: "muted" }, " (this one)") : null),
        h("td", {}, s.role), h("td", {}, when(s.started)), h("td", {}, when(s.seen)), h("td", {}, s.ip || ""),
        h("td", {}, h("button", { type: "button", "data-act": "end-session", onclick: () => endSession(s) }, "End")))))));
  }
  async function endSession(s) {
    if (!(await askConfirm(`End this session of ${s.email}? They are signed out there at once, and can sign in again.`, "End session"))) return;
    try { await api("DELETE", `/auth/sessions/${encodeURIComponent(s.id)}`); } catch (e) { notify(e.message); }
    loadSessions();
  }

  // your own password: `me`, from the account page; without it, a session opened with a one-time password, which
  // chooses a new one before anything else
  function ownPassword(done, me) {
    const f = $("#password-form");
    f.reset();
    $("#password-title").textContent = me ? "Your account" : "Choose your password";
    $("#password-why").textContent = me ? `You are signed in as ${me.email} (${me.role}). Changing your password signs you out everywhere else.`
      : "The password you signed in with was set by an admin, or has expired. Choose your own to go on.";
    $("#password-submit").textContent = me ? "Change password" : "Set password";
    $("#password-msg").textContent = "";
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      if (f.new.value !== f.confirm.value) { $("#password-msg").textContent = "The new passwords don't match."; return; }
      try {
        const { data } = await api("POST", "/auth/password", { current: f.current.value, new: f.new.value });
        f.reset();
        if (me) notify("Your password is changed.", "done");
        done(data);
      } catch (e) { $("#password-msg").textContent = e.message; }
    };
  }

  // the audit (GET /auth/changes, /auth/audit): newest first, loaded when opened
  // a before or after, in words: ids, timestamps and the email (the "Of" column) left out
  const NOISE = new Set(["id", "org_id", "created_at", "created_by", "email", "user_id"]);
  const shown = (v) => (v == null ? "" : Object.entries(v).filter(([k]) => !NOISE.has(k))
    .map(([k, x]) => `${k}: ${Array.isArray(x) ? x.map(siteName).join(", ") || "none" : x === null ? (k === "sites" ? "every site" : "none") : /_at$/.test(k) && typeof x === "number" ? when(x) : x}`).join("; "));
  async function loadAudit() {
    const ok = latest("audit");
    const event = $("#user-signins-event").value;  // one kind only: a flood of another can't crowd it out
    let changes, signins;
    try {
      [changes, signins] = (await Promise.all([api("GET", "/auth/changes?limit=100"), api("GET", "/auth/audit?limit=100" + (event ? `&event=${encodeURIComponent(event)}` : ""))])).map((x) => x.data);
    } catch (e) { if (ok()) $("#user-changes").replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    $("#user-changes").replaceChildren(changes.length ? h("table", { class: "grid small", id: "user-changes-rows" },
      h("thead", {}, h("tr", {}, ["When", "Who", "From", "What", "Of", "Before", "After"].map((x) => h("th", {}, x)))),
      h("tbody", {}, changes.map((c) => h("tr", {}, h("td", {}, when(c.ts)), h("td", {}, c.actor || ""), h("td", {}, c.ip || ""),
        h("td", {}, c.event), h("td", {}, c.target || ""), h("td", {}, shown(c.before)), h("td", {}, shown(c.after))))))
      : h("p", { class: "muted small" }, "No changes yet."));
    $("#user-signins").replaceChildren(h("table", { class: "grid small", id: "user-signin-rows" },
      h("thead", {}, h("tr", {}, ["When", "What", "Who", "From", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, signins.map((a) => h("tr", {}, h("td", {}, when(a.ts)), h("td", {}, a.event), h("td", {}, a.who || ""),
        h("td", {}, a.ip || ""), h("td", {}, a.detail || ""))))));
  }

  async function enter() {
    wireForm();
    const sel = $("#user-form").site;
    sel.replaceChildren(h("option", { value: "" }, "choose…"));
    sitesWhy = "The list of sites is still loading.";
    checkSite();
    await loadSites();
    sel.replaceChildren(h("option", { value: "" }, "choose…"),
      ...(sitesWhy ? [] : [{ uri: "all", dis: "every site" }, ...SITES]).map((s) => h("option", { value: s.uri }, s.dis)));
    $("#user-msg").textContent = sitesWhy;
    checkSite();
    $("#export-form").site.replaceChildren(...[{ id: "", dis: "every site" }, ...SITES].map((s) => h("option", { value: s.id }, s.dis)));
    $("#export-form").onsubmit = async (ev) => {
      ev.preventDefault();
      $("#export-msg").textContent = "making the file; a long history takes a while…";
      try { await UI.download(`/export/all.zip?${new URLSearchParams({ site: ev.target.site.value })}`); $("#export-msg").textContent = "downloaded"; }
      catch (e) { $("#export-msg").textContent = e.message; }
    };
    const box = $("#user-audit-box");
    if (!box.dataset.wired) { box.dataset.wired = "1"; box.addEventListener("toggle", () => { if (box.open) loadAudit(); }); $("#user-signins-event").addEventListener("change", loadAudit); }
    load();
    loadRules();
    loadBanner();
    loadSessions();
  }

  window.BalerUsers = { enter, ownPassword, sites: () => SITES, loadSites };
})();
