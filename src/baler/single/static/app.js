// Single-node Baler browser screens: login/first run, point browser with
// trends, alarms + rules, Python console. Plain JS, no build step, no
// external requests. The token lives in localStorage and goes out as
// `Authorization: Bearer`; any 401 sends you back to the login screen.
(function () {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const TOKEN = "baler.token";
  let user = null;

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }
  function h(tag, attrs = {}, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "class") el.className = v;
      else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
    }
    for (const k of kids.flat()) if (k != null) el.append(k.nodeType ? k : document.createTextNode(String(k)));
    return el;
  }
  // in the pages' zone, or `z`: the site's, for a time about one site (#607)
  const fmtEpoch = (s, z) => (s ? BalerChart.fmtTime(s * 1000, true, z) : "");
  const fmtIso = (s, z) => (s ? BalerChart.fmtTime(BalerChart.parse(s), true, z) : "");  // an ISO time with its offset
  // "daily 06:00" is kept in UTC: said, with the same moment on the pages' clock (`next`: when it runs next, epoch s)
  function scheduleSays(text, next) {
    const m = /^\s*daily\s+(\d\d:\d\d)\s*$/i.exec(text || "");
    if (!m) return text || "";
    let t = next ? next * 1000 : BalerChart.unwall(`${BalerChart.wall(Date.now(), "UTC").slice(0, 10)}T${m[1]}`, "UTC");
    if (t <= Date.now()) t += 86400e3;  // past for today: it runs next tomorrow, when the clocks may have changed
    const here = Number.isNaN(t) ? "" : BalerChart.fmtTime(t, true).slice(11);
    return `daily ${m[1]} (UTC)${here && here !== `${m[1]} UTC` ? `, ${here}` : ""}`;
  }

  // in-page dialogs (no native prompt/confirm/alert: they block the page and trip automation). `submit(values)`: done
  // inside the dialog; what it throws is said in the dialog, which stays open with everything typed (#484), and what
  // it returns is the dialog's answer. A field's `hint` is said under its label.
  function uiDialog({ title, text, body = null, fields = [], ok = "OK", danger = false, cancel = "Cancel", submit = null }) {
    return new Promise((resolve) => {
      const d = document.getElementById("ui-dialog");
      const inputs = fields.map((f) => h("input", { name: f.name, value: f.value ?? "", placeholder: f.placeholder || "",
        readonly: !!f.readonly, class: f.mono ? "mono" : null, "data-field": f.name,
        type: f.type || null, min: f.min || null, required: !!f.required, autocomplete: f.type === "password" ? "new-password" : null }));
      const refused = h("p", { class: "error small", id: "ui-dialog-error", role: "alert", hidden: true });
      const values = () => Object.fromEntries(fields.map((f, i) => [f.name, inputs[i].value]));
      let answer;
      // a password is masked, with a button to see what was typed
      const shows = (el) => h("button", { type: "button", class: "small", "data-show": el.name, "aria-pressed": "false", onclick: (ev) => {
        const on = el.type === "password";
        el.type = on ? "text" : "password";
        ev.target.textContent = on ? "Hide" : "Show";
        ev.target.setAttribute("aria-pressed", String(on));
      } }, "Show");
      // with `submit` the server's refusal says what is missing in the box, in the form's words (#626), never the
      // browser's own popup for a blank required field
      const form = h("form", { method: "dialog", class: "ui-dialog", novalidate: !!submit },
        title ? h("h3", {}, title) : null, text ? h("p", {}, text) : null, body,
        fields.map((f, i) => [h("label", {}, f.label, h("br"), inputs[i], f.hint ? h("span", { class: "small muted", "data-hint": f.name }, h("br"), f.hint) : null),
          f.type === "password" ? shows(inputs[i]) : null]).flat(),
        refused,
        h("div", { class: "row" },
          h("button", { type: "submit", value: "ok", id: "ui-dialog-ok", class: danger ? "danger" : "primary" }, ok),
          // a dangerous yes or no opens on Cancel, so a stray Enter does nothing
          cancel ? h("button", { type: "button", id: "ui-dialog-cancel", autofocus: danger && !body && !fields.length, onclick: () => d.close("cancel") }, cancel) : null));
      if (submit) form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const btn = form.querySelector("#ui-dialog-ok");
        if (btn.disabled) return;
        btn.disabled = true;
        try { answer = await submit(values()); d.close("ok"); }
        catch (e) { refused.textContent = e.message; refused.hidden = false; }
        finally { btn.disabled = false; }
      });
      d.replaceChildren(form);
      d.returnValue = "";
      d.onclose = () => resolve(d.returnValue !== "ok" ? null : submit ? answer : values());
      d.showModal();
      if (inputs[0]) { inputs[0].focus(); inputs[0].select(); }
    });
  }
  // "1 record", "2 records"
  const plural = (k, word, many = word + "s") => `${Number(k).toLocaleString()} ${Number(k) === 1 ? word : many}`;
  const askConfirm = async (text, ok = "Delete") => (await uiDialog({ text, ok, danger: true })) !== null;
  // a message that would have been an alert(): shown at the top of the page, dismissable, gone after 8 s
  function notify(text, kind = "error") {  // kind "done": something that worked, not styled as an error
    const t = document.getElementById("toast");
    const el = h("div", { class: `toast ${kind}`, role: kind === "error" ? "alert" : "status" }, text, " ",
      h("button", { type: "button", class: "link", onclick: () => el.remove() }, "dismiss"));
    t.append(el);
    setTimeout(() => el.remove(), 8000);
  }

  // ------------------------------------------------------------ files (#537)
  function saveFile(name, blob) {
    const a = h("a", { href: URL.createObjectURL(blob), download: name });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  }
  // rows the page already holds, as a CSV file. A text a spreadsheet would run as a formula gets a quote first, as the
  // server's files do (exports.text)
  function csvCell(v) {
    let s = v == null || Number.isNaN(v) ? "" : String(v);
    if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return /[",\r\n]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
  }
  const saveCsv = (name, rows) => saveFile(name, new Blob(["\ufeff" + rows.map((r) => r.map(csvCell).join(",") + "\r\n").join("")], { type: "text/csv" }));
  // a file the server makes, with the sign-in a plain link can't carry
  async function download(path) {
    const res = await fetch(path, { headers: { Authorization: `Bearer ${localStorage.getItem(TOKEN)}` } });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
    saveFile((/filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "") || [])[1] || "baler-export", await res.blob());
  }

  // a page to print, from the server: it needs the sign-in, which a plain link can't carry, so it is read and opened
  async function openReport(path) {
    const w = window.open("", "_blank");
    try {
      const res = await fetch(path, { headers: { Authorization: `Bearer ${localStorage.getItem(TOKEN)}` } });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      w.location = URL.createObjectURL(new Blob([(await res.text()).replaceAll('href="/ui/', `href="${location.origin}/ui/`)], { type: "text/html" }));
    } catch (e) { w.close(); throw e; }
  }
  // a period box whose last choice is any two dates (#411)
  function pickPeriod(sel, value) {
    if (![...sel.options].some((o) => o.value === value)) sel.lastElementChild.before(h("option", { value }, value.replace("..", " to ")));
    sel.value = value;
  }
  for (const id of ["dash-range", "en-range"]) {
    const sel = document.getElementById(id);
    let was = sel.value;
    sel.addEventListener("focus", () => { if (sel.value !== "dates") was = sel.value; });
    sel.addEventListener("change", async () => {
      if (sel.value !== "dates") { was = sel.value; return; }
      const got = await uiDialog({ title: "Choose dates", fields: [{ name: "a", label: "From", type: "date", required: true }, { name: "b", label: "Through", type: "date", required: true }] });
      pickPeriod(sel, got && got.a && got.b ? [got.a, got.b].sort().join("..") : was);
      was = sel.value;
    });
  }

  // ------------------------------------------------------------ API
  class ApiError extends Error {
    constructor(status, msg) { super(msg); this.status = status; }
  }
  // When someone last did something here. After a minute of nothing, a request is the page's own (a refresh on a
  // timer) and says so: the server answers it, but does not count it as use when it signs idle sessions out (#597).
  let lastInput = Date.now();
  for (const ev of ["pointerdown", "pointermove", "keydown", "wheel"]) addEventListener(ev, () => { lastInput = Date.now(); }, { capture: true, passive: true });
  // once a minute, on every page: someone reading or typing is use, though the page asks the server for nothing; and
  // a page nobody is at finds out that it was signed out, and shows the sign-in form in place of what it showed
  setInterval(() => { if (user) api("GET", "/auth/me").catch(() => {}); }, 60000);
  let lapsed = "";  // why the last session ended by itself, shown on the sign-in form
  async function api(method, path, body, accept) {
    const headers = { Accept: accept || "application/json" };
    if (Date.now() - lastInput > 60000) headers["X-Baler-Background"] = "1";
    const tok = localStorage.getItem(TOKEN);
    if (tok) headers.Authorization = `Bearer ${tok}`;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let res;
    // a read retries while the server is briefly unreachable (a restart takes a few seconds); a write doesn't
    for (let i = 0; ; i++) {
      try { res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }); break; }
      catch (e) {
        if (method !== "GET" || i >= 4) throw new ApiError(0, "Can't reach the server (it may be restarting). Try again in a moment.");
        await new Promise((r) => setTimeout(r, 500 * 2 ** i));
      }
    }
    let data = null;
    const text = await res.text();
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (res.status === 401 && !path.startsWith("/auth/login") && !path.startsWith("/auth/setup")) {
      if (localStorage.getItem(TOKEN) === tok) {  // not a late answer about a session since replaced
        // Haystack's own answer (/api/) doesn't say why; /auth/me does
        if (tok && path.startsWith("/api/")) data = await fetch("/auth/me", { headers: { ...headers, "X-Baler-Background": "1" } }).then((r) => r.json()).catch(() => null);
        if (data && data.idle_minutes) lapsed = `You were signed out after ${data.idle_minutes} minutes without use. Log in to go on.`;
        signedOut();
      }
      throw new ApiError(401, "log in first");
    }
    // a password that expired while the page was open: the page to choose another, as at sign-in
    if (res.status === 403 && data && data.must_change && user && !user.must_change) start();
    if (!res.ok) {
      const msg = (data && (data.error || data.dis || (data.meta && data.meta.dis))) || `${res.status} ${res.statusText}`;
      throw Object.assign(new ApiError(res.status, typeof msg === "string" ? msg : JSON.stringify(msg)), { data });
    }
    return { data, headers: res.headers };
  }
  // Replies can arrive in any order (keep-alive, a loaded server). A panel draws a reply only if nothing newer
  // started for it since it was asked: no later load, and no change made from the panel. Otherwise a late reply
  // undoes what the panel last showed: an override shown in force after it was relinquished, a new row without
  // its secret, another site's calendar under this one's name (QA C6 F3 and the sweep after it).
  //   const ok = latest("rules"); ...await api(...)...; if (!ok()) return;      changing("rules") before a write.
  const generation = {};
  function latest(key) { const g = (generation[key] = (generation[key] || 0) + 1); return () => generation[key] === g; }
  const changing = (key) => { latest(key); };
  // Haystack grid (Hayson). Haystack errors come back as a grid with meta.err.
  async function hay(op, params) {
    const q = new URLSearchParams(params).toString();
    const { data, headers } = await api("GET", `/api/${op}${q ? "?" + q : ""}`);
    if (data && data.meta && data.meta.err) throw new ApiError(400, data.meta.dis || "haystack error");
    return { grid: data, after: headers.get("X-Baler-After") || (data && data.meta && data.meta.after && "@" + data.meta.after.val) };
  }
  // Follows `after` paging, up to `max` rows.
  async function readAll(filter, max = 5000) {
    let rows = [], after = null;
    do {
      const p = { filter };
      if (after) p.after = after;
      const { grid, after: next } = await hay("read", p);
      rows = rows.concat(grid.rows || []);
      after = next;
    } while (after && rows.length < max);
    return { rows, more: !!after };
  }
  // Hayson value -> display text
  function show(v) {
    if (v == null) return "";
    if (typeof v !== "object") return String(v);
    if (Array.isArray(v)) return v.map(show).join(", ");
    switch (v._kind) {
      case "marker": return "✓";
      case "ref": return "@" + v.val + (v.dis ? ` "${v.dis}"` : "");
      case "number": return `${v.val}${v.unit ? " " + v.unit : ""}`;
      case "dateTime": return `${v.val} ${v.tz || ""}`;
      case "date": case "time": case "uri": case "symbol": return v.val;
      case "coord": return `${v.lat},${v.lng}`;
      default: return JSON.stringify(v);
    }
  }
  const refVal = (v) => (v && typeof v === "object" ? v.val : v);
  const dis = (r) => r.dis || (r.id && r.id.dis) || r.navName || refVal(r.id) || "?";

  // ------------------------------------------------------------ auth
  let setupMode = false;
  async function showLogin() {
    $("#login-lapsed").textContent = lapsed; $("#login-lapsed").hidden = !lapsed;
    $("#tabs").hidden = $("#menu").hidden = true; $("#logout").hidden = $("#who").hidden = true; $("#who").textContent = "";
    showView("login");
    try {
      const { data } = await api("GET", "/auth/setup");
      setupMode = !!data.needsSetup;
      $("#login-banner").textContent = data.banner || ""; $("#login-banner").hidden = !data.banner;
    } catch { setupMode = false; }
    $("#login-title").textContent = setupMode ? "Create the admin account" : "Log in";
    $("#login-hint").textContent = setupMode ? "First run: this account can add other users, rules and scripts." : "";
    $("#confirm-row").hidden = !setupMode;
    $("#login-form").confirm.required = setupMode;
    $("#login-form").password.autocomplete = setupMode ? "new-password" : "current-password";
    $("#login-submit").textContent = setupMode ? "Create account" : "Log in";
  }
  $("#login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target, err = $("#login-error");
    err.textContent = "";
    if (setupMode && f.password.value !== f.confirm.value) { err.textContent = "The passwords don't match."; return; }
    $("#login-submit").disabled = true;
    try {
      const { data } = await api("POST", setupMode ? "/auth/setup" : "/auth/login", { email: f.email.value.trim(), password: f.password.value });
      localStorage.setItem(TOKEN, data.token);
      lapsed = "";
      f.password.value = f.confirm.value = "";
      await start();
    } catch (e) {
      err.textContent = e.status === 401 ? "Wrong email or password."
        : e.status === 429 ? `${heldWhy(e.message)}. Try again in ${(e.data && e.data.retry_after) || "a few"} seconds.`
        : e.message;
      if (e.status === 409) showLogin();
    } finally { $("#login-submit").disabled = false; }
  });
  // the server says which count held it: an account's wrong passwords, the address's, or bad tokens (QA R4)
  function heldWhy(msg) {
    const why = String(msg || "").split(": try again")[0] || "too many failed sign-ins";
    return why[0].toUpperCase() + why.slice(1);
  }
  $("#logout").addEventListener("click", async () => {
    forgetDrafts();
    localStorage.setItem("baler.forget", Date.now());  // and in this browser's other tabs
    try { await api("POST", "/auth/logout"); } catch { /* token may be gone already */ }
    lapsed = "";
    signedOut();
    forgetDrafts();  // and what was typed while the server answered
    $("#code").value = "";
    location.hash = "";
  });
  window.addEventListener("storage", (ev) => {  // logged out in another tab: here too, but the token is not this tab's to
    // a new sign-in in another tab (a session that ended by itself, then someone else): this tab starts again as them
    if (ev.key === TOKEN && ev.newValue && user) { leave(); start(); return; }
    if (ev.key !== "baler.forget") return;     // remove: someone else may be signed in with it by now
    forgetDrafts();
    $("#code").value = "";
    if (user) leave();
  });
  // the session is over, by the button, by itself or by an admin: the sign-in form, and nothing of theirs left behind
  // it. The address stays unless they logged out: signing in again goes back to the page they were on
  function signedOut() {
    localStorage.removeItem(TOKEN);
    leave();
  }
  function leave() {
    user = null;
    document.body.classList.remove("is-admin", "is-editor", "is-limited");
    // nothing of the last user's edit tools, nor of the Users view (who exists, which sites, the audit), stays
    const d = document.getElementById("ui-dialog");
    if (d.open) d.close("cancel");
    for (const id of ["write-audit-list", "rec-tools", "rec-panel", "rule-test-out", "user-list", "user-changes", "user-signins", "session-list", "audit-list", "system-body", "security-body", "inhand-list", "key-list", "history", "out", "run-info"]) $(`#${id}`).replaceChildren();
    lastResult = null;
    $("#key-value").value = "";  // a key just made is shown to who made it, not to who signs in next
    $("#key-new").hidden = true;
    $("#rule-form").reset(); $("#rule-form").id.value = ""; $("#rule-form-msg").textContent = "";
    $("#calc-editor").replaceChildren(); $("#calc-editor").hidden = true;
    $("#user-form").site.replaceChildren(); $("#export-form").site.replaceChildren(); $("#export-msg").textContent = "";
    EN.shown = null; $("#en-files").hidden = true;  // the figures its buttons would save were the last user's
    $("#password-form").reset();
    resetPoints();  // the tree and chart were the last user's: their sites (item 8)
    showLogin();
  }
  const newSession = (data) => { localStorage.setItem(TOKEN, data.token); start(); };  // a changed password ended the old one
  function loggedIn(u) {
    user = u || {};
    BalerChart.setZone(user.tz);  // every time on every page, from here on (#407)
    $("#who").textContent = `${user.email || ""}${user.role ? ` (${user.role})` : ""}`;
    $("#who").hidden = false;
    // a refusal says why: a viewer sees the same pages with the action buttons left out, so say so once, here
    const note = $("#role-note");
    if (note) {
      note.hidden = user.role !== "viewer";
      note.textContent = user.role === "viewer"
        ? "read-only: acknowledging, muting and changing things need an operator or admin account" : "";
    }
    if (user.must_change) {  // a one-time password: nothing else until it is replaced
      $("#tabs").hidden = $("#menu").hidden = true; $("#logout").hidden = false;
      showView("password");
      window.BalerUsers.ownPassword(newSession);
      return;
    }
    $("#tabs").hidden = $("#menu").hidden = false; $("#logout").hidden = false;
    document.body.classList.toggle("is-admin", user.role === "admin");
    document.body.classList.toggle("is-editor", user.role === "admin" || user.role === "operator");
    document.body.classList.toggle("is-limited", Array.isArray(user.sites));  // limited to some sites (item 8)
    $$(".code-note").forEach((el) => { el.textContent = codeNote(); el.hidden = !codeNote(); });
    // testing code not saved needs the grant too (#611): its button is off, saying why
    $("#rule-history").disabled = !!codeNote();
    $("#rule-history").title = codeNote() || "run this rule, as written, over the stored history; saves nothing";
    $("#rule-compare-run").disabled = !!codeNote();
    $("#rule-compare-run").title = codeNote() || "test both over the period; saves nothing";
    route();
  }

  // an admin who may not save code is told so in every code editor, before typing (#494); "" for one who may
  const codeNote = () => (user && user.may_save_code === false ? `You can't save code here: ${user.code_refused}.` : "");
  // an edit not saved yet outlives leaving the page, a reload and a session that ends by itself (#494): kept in this
  // browser tab, under the account that typed it, until they log out or someone else signs in. A null value forgets it.
  function draft(name, value) {
    const key = `baler.draft.${user.id}.${name}`;
    try {
      if (value === undefined) return JSON.parse(sessionStorage.getItem(key));
      if (value === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, JSON.stringify(value));
    } catch { /* no storage here (or it is full): the edit lasts as long as the page */ }
    return null;
  }
  const drafts = (kind) => { try { return Object.keys(sessionStorage).filter((k) => k.startsWith(`baler.draft.${user.id}.${kind}`))
    .map((k) => k.slice(`baler.draft.${user.id}.`.length)).sort(); } catch { return []; } };
  // it can hold code, which not every account is shown: all of them go, but those of the account `keep`. So does the
  // Console's history, kept beyond the tab (#613); the one saved before then names no account, so it goes too
  function forgetDrafts(keep) {
    try {
      for (const s of [sessionStorage, localStorage]) for (const k of Object.keys(s))
        if (/^baler\.(draft\.|console\.history$)/.test(k) && !(keep && k.startsWith(`baler.draft.${keep}.`))) s.removeItem(k);
    } catch { /* no storage here */ }
  }
  const typed = (f) => Object.fromEntries([...f.elements].filter((x) => x.name).map((x) => [x.name, x.type === "checkbox" ? x.checked : x.value]));
  const retype = (f, was) => { for (const x of f.elements) if (x.name in was) x[x.type === "checkbox" ? "checked" : "value"] = was[x.name]; };

  // ------------------------------------------------------------ routing
  const views = ["login", "today", "findings", "points", "alarms", "calcs", "console", "dash", "energy", "jobs", "connectors", "tagging", "keys", "users", "audit", "system", "security", "inhand", "password"];
  function showView(name) {
    for (const v of views) $(`#view-${v}`).hidden = v !== name;
    $$("#tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === name));
    if (name !== "alarms") stopAlarmTimer();
    menu(false);
  }
  // on a phone the pages are behind a Menu button (style.css); choosing one closes it
  function menu(open) {
    $("#top").classList.toggle("menu-open", open);
    $("#menu").setAttribute("aria-expanded", String(open));
  }
  $("#menu").addEventListener("click", () => menu(!$("#top").classList.contains("menu-open")));
  $("#tabs").addEventListener("click", () => {  // the page it is on already, too
    if (!$("#top").classList.contains("menu-open")) return;
    menu(false);
    $("main").focus({ preventScroll: true });  // the link that had the focus is gone
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && $("#top").classList.contains("menu-open")) { menu(false); $("#menu").focus(); }
  });
  function route() {
    if (!user) { showLogin(); return; }
    const [hashName, ...rest] = location.hash.replace("#", "").split("/");
    let name = hashName || "today";  // the morning view is where a sign-in lands; an explicit #hash still wins
    if (user.must_change) { loggedIn(user); return; }
    if (name === "account") { showView("password"); window.BalerUsers.ownPassword(newSession, user); return; }
    let args = rest.join("/");
    // a page this account can't open says so (which page, what it needs, the account's role), then shows Today: never a
    // silent redirect, and the link's rest is never read as Today's site
    let why = null;
    if (["keys", "console", "users", "audit", "system", "security"].includes(name) && user.role !== "admin") why = "needs an admin account";
    else if (name === "connectors" && !isEditor()) why = "needs an operator or admin account";
    else if (["jobs", "connectors"].includes(name) && Array.isArray(user.sites)) why = "is not available to an account limited to some sites";
    if (!views.includes(name) || ["login", "password"].includes(name) || why) {
      if (why) notify(`The ${name} page is not open to your account (it ${why}; you are signed in as ${user.role}): showing Today instead.`);
      // asked of the server too, which refuses it and puts that in the audit (#599)
      const page = why && { keys: "/auth/api-keys", users: "/auth/users", console: "/script/reference", jobs: "/jobs", connectors: "/connectors", audit: "/audit", system: "/system", security: "/security" }[name];
      if (page) api("GET", page).catch(() => {});
      else if (hashName && !views.includes(hashName)) notify(`There is no page "${hashName}": showing Today instead.`);
      name = "today"; args = "";
    }
    showView(name);
    const enter = { today: (a) => window.BalerFindings.today(a), findings: (a) => window.BalerFindings.findings(a), points: enterPoints, alarms: enterAlarms, calcs: (a) => window.BalerCalcs.enter(a), console: enterConsole, dash: enterDash, energy: enterEnergy, jobs: enterJobs, connectors: enterConnectors, tagging: (a) => window.BalerTagging.enter(a), keys: enterKeys, users: () => window.BalerUsers.enter(), audit: () => window.BalerAdmin.audit(), system: () => window.BalerAdmin.system(), security: () => window.BalerAdmin.security(), inhand: () => window.BalerAdmin.inHand() };
    if (Object.hasOwn(enter, name)) enter[name](args);  // name is one of `views` already: never an inherited property
  }
  window.addEventListener("hashchange", route);

  // ------------------------------------------------------------ API keys
  const fmtWhen = fmtEpoch;
  async function loadTls() {  // QA C6 F2: what an admin checks the certificate by
    const card = $("#tls-card");
    let t;
    try { ({ data: t } = await api("GET", "/tls")); } catch { card.hidden = true; return; }
    card.hidden = false;
    if (!t.https) {
      $("#tls-warn").hidden = true;
      $("#tls-info").replaceChildren(h("tr", {}, h("td", {}, "This server runs plain HTTP: start it with --tls self-signed, or --tls-cert and --tls-key.")));
      return;
    }
    $("#tls-warn").hidden = !t.warning;
    $("#tls-warn").textContent = t.warning ? `Warning: ${t.warning}.` : "";
    const rows = [["Subject", t.subject], ["Issued by", t.self_signed ? "itself (self-signed)" : t.issuer], ["Names", t.names.join(", ")],
      ["SHA-256 fingerprint", t.fingerprint_sha256], ["Valid", `${t.not_before.slice(0, 10)} to ${t.not_after.slice(0, 10)}`],
      ["Days left", String(Math.floor(t.days_left))], ["File", t.file]];
    $("#tls-info").replaceChildren(...rows.map(([k, v]) => h("tr", {}, h("th", {}, k), h("td", { class: k === "SHA-256 fingerprint" ? "mono" : "" }, v))));
  }

  // a new key starts as the least one: viewer, for the signed-in admin, 90 days, no site chosen (#596)
  function checkKeyForm() {
    const f = $("#key-form"), every = $("[data-every-site]", f), boxes = $$("[data-site]", f), admin = f.role.value === "admin";
    f.days.disabled = f.never.checked;
    if (!every) return;
    for (const b of boxes) b.disabled = every.checked || admin;
    every.setCustomValidity(every.checked || (!admin && boxes.some((b) => b.checked)) ? ""
      : admin ? "An admin key reaches every site: tick Every site, or choose another role." : "Tick at least one site, or Every site.");
  }
  $("#key-form").addEventListener("change", checkKeyForm);
  async function keyForm() {
    const f = $("#key-form"), ok = latest("key-form");
    try {
      const [{ data }] = await Promise.all([api("GET", "/auth/users"), window.BalerUsers.loadSites()]);
      if (!ok()) return;
      const was = f.dataset.by === user.id ? f.user.value : user.id;  // what this admin had chosen, else themselves
      f.user.replaceChildren(...data.filter((u) => u.role !== "device").map((u) => h("option", { value: u.id }, u.email)),
        h("option", { value: "nobody" }, "nobody"));  // people, not devices
      f.user.value = was;
      const ticked = f.dataset.by === user.id ? $$("#key-sites input:checked").map((b) => b.value) : [];
      const box = (v, attrs, ...text) => h("label", {}, h("input", { type: "checkbox", value: v, checked: ticked.includes(v), ...attrs }), " ", ...text);
      $("#key-sites").replaceChildren("Sites:", box("all", { "data-every-site": "1" }, h("b", {}, "Every site")),
        ...window.BalerUsers.sites().map((s) => box(s.uri, { "data-site": s.dis }, s.dis)));
      f.dataset.by = user.id;
      checkKeyForm();
    } catch (e) { if (ok()) $("#key-msg").textContent = e.message; }
  }

  async function enterKeys() {
    loadTls();
    await keyForm();  // first: it reads the sites' names, which the list shows
    const list = $("#key-list");
    const ok = latest("keys");
    let keys;
    try { ({ data: keys } = await api("GET", "/auth/api-keys")); } catch (e) { if (ok()) list.textContent = e.message; return; }
    if (!ok()) return;
    list.replaceChildren();
    if (!keys.length) { list.innerHTML = '<p class="muted small">No keys yet.</p>'; return; }
    const t = document.createElement("table");
    t.className = "grid";
    t.innerHTML = "<thead><tr><th>Name</th><th>Role</th><th>For</th><th>Sites</th><th>Created</th><th>Expires</th><th>State</th><th></th></tr></thead>";
    const siteName = (uri) => (window.BalerUsers.sites().find((s) => s.uri === uri) || {}).dis || uri;
    const warn = (text) => h("span", { class: "warn" }, text);
    const tb = document.createElement("tbody");
    for (const k of keys) {
      const tr = h("tr", { "data-key": k.name });
      for (const v of [k.name, k.role, k.user || warn("nobody"), k.sites === "all" ? "every site" : k.sites.map(siteName).join(", ") || "no site",
                       fmtWhen(k.created_at), k.expires_at ? fmtWhen(k.expires_at) : warn("never"),
                       k.state === "revoked" ? `revoked ${fmtWhen(k.revoked_at)}` : k.expires_soon ? warn("active, expires soon") : k.state === "active" ? k.state : warn(k.state
                         + (/disabled$/.test(k.state) ? ". It works again if they are enabled; revoke it to end it for good." : ""))]) {
        tr.append(h("td", {}, v));
      }
      const td = document.createElement("td");
      if (!k.revoked_at) {
        const b = document.createElement("button");
        b.type = "button"; b.textContent = "Revoke"; b.dataset.revoke = k.id;
        b.addEventListener("click", async () => {
          if (!(await askConfirm(`Revoke "${k.name}"? Anything using it stops working at once.`, "Revoke"))) return;
          changing("keys");
          try { await api("DELETE", `/auth/api-keys/${encodeURIComponent(k.id)}`); } catch (e) { $("#key-msg").textContent = e.message; }
          enterKeys();
        });
        td.append(b);
      }
      tr.append(td); tb.append(tr);
    }
    t.append(tb); list.append(t);
  }
  $("#key-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    $("#key-msg").textContent = "";
    const every = $("[data-every-site]", f).checked;
    const body = { name: f.name.value.trim(), role: f.role.value, expires_in_days: f.never.checked ? "never" : Number(f.days.value),
      sites: every ? "all" : $$("[data-site]:checked", f).map((b) => b.value) };
    if (f.user.value !== "nobody") body.user = f.user.value;
    if (every && !(await askConfirm(`Give "${body.name}" every site${body.user ? ` ${f.user.selectedOptions[0].textContent} reaches` : ", and any added later"}? It goes in the audit.`,
      "Create key for every site"))) return;
    changing("keys");
    try {
      const { data } = await api("POST", "/auth/api-keys", body);
      f.reset();  // the next key starts from the defaults again; before the key is shown, whose box is in the form
      delete f.dataset.by;
      $("#key-value").value = data.key;
      $("#key-new").hidden = false;
      $("#key-value").select();
      enterKeys();
    } catch (e) { $("#key-msg").textContent = e.message; }
  });

  // ------------------------------------------------------------ dashboards
  const D = { list: [], current: null, tiles: [], choices: { sites: [], equips: [] } };
  const isEditor = () => user.role === "admin" || user.role === "operator";
  const selected = (sel) => [...sel.selectedOptions].map((o) => o.value).filter(Boolean);
  function fillSelect(sel, items, chosen = []) {
    sel.replaceChildren(...items.map((x) => h("option", { value: x.id, selected: chosen.includes(x.id) }, x.dis)));
  }
  async function enterDash(arg) {
    $$(".editor-only").forEach((el) => { if (!["dash-form", "rec-tools", "rec-panel"].includes(el.id)) el.hidden = !isEditor(); });
    const ok = latest("dash-list");
    let list;
    try { ({ data: list } = await api("GET", "/dashboards")); } catch (e) { if (ok()) $("#dash-msg").textContent = e.message; return; }
    if (!ok()) return;
    D.list = list;
    const [id, qs] = (arg || "").split("?");
    const pick = $("#dash-pick");
    pick.replaceChildren(h("option", { value: "" }, D.list.length ? "choose…" : "none yet"),
      ...D.list.map((d) => h("option", { value: d.id, selected: d.id === id }, d.name)));
    const d = D.list.find((x) => x.id === id) || (!id && D.list.length === 1 ? D.list[0] : null);
    $("#dash-bar").hidden = !d;
    $("#dash-form").hidden = true;
    if (!d) { $("#dash-tiles").replaceChildren(); return; }
    pick.value = d.id;
    const q = new URLSearchParams(qs || "");
    showDash(d, q.get("sites") ? q.get("sites").split(",") : null, q.get("range") || "", q.get("equips") ? q.get("equips").split(",") : []);
  }
  async function showDash(d, sites, range, eq = []) {
    D.current = d;
    const msg = $("#dash-msg");
    msg.textContent = "loading…";
    const q = new URLSearchParams();
    if (sites && sites.length) q.set("sites", sites.join(","));
    if (eq.length) q.set("equips", eq.join(","));
    if (range) q.set("range", range);
    if (D.accepted) q.set("accepted", "include");  // #469: faults closed as won't fix in the hours and cost
    const t0 = performance.now();
    const ok = latest("dash");
    let v;
    try { ({ data: v } = await api("GET", `/dashboards/${encodeURIComponent(d.id)}/data?${q}`)); }
    catch (e) { if (ok()) msg.textContent = e.message; return; }
    if (!ok()) return;
    D.choices = v.choices;
    const chosen = sites && sites.length ? sites : v.scope.sites;
    fillSelect($("#dash-sites"), v.choices.sites, chosen);
    fillSelect($("#dash-equips"), v.choices.equips.filter((e) => !chosen.length || chosen.includes(e.siteRef)), v.scope.equips);
    pickPeriod($("#dash-range"), range || "");
    msg.textContent = `${chosen.length ? `${chosen.length} site${chosen.length > 1 ? "s" : ""}` : "all sites"} · ${rangeWords(v.range)}${period(v.resolved)} · ${Math.round(performance.now() - t0)} ms`;
    // the report's PROVISIONAL stamp, on screen too (export = screen, both ways)
    const prov = $("#dash-provisional");
    prov.hidden = !(v.provisional && v.provisional.length);
    prov.replaceChildren(...(prov.hidden ? [] : [h("b", {}, "PROVISIONAL"), `: ${v.provisional.join("; ")}`]));
    $("#dash-tiles").replaceChildren(...v.tiles.map(renderTile), routineNote(v.tiles.filter((t) => t.data.rollup_routine).map(tileTitle), v.tiles.filter((t) => t.type === "kpi").length));
    v.tiles.forEach((t, i) => { if (t.data.kind === "chart") drawTileChart(t.data, i, t.data.tz || (v.resolved || {}).tz); });
    v.tiles.forEach((t, i) => {  // a chart's or a table's figures as a file (#411)
      const c = t.data, zone = c.tz || (v.resolved || {}).tz || "UTC";
      if (!["chart", "table"].includes(c.kind) || !(c.kind === "chart" ? c.ts : c.rows).length) return;
      const rows = c.kind === "table" ? [c.columns, ...c.rows]
        : [[`Time (${zone})`, ...c.series.map((s) => s.name)], ...c.ts.map((x, k) => [BalerChart.wall(BalerChart.parse(x), zone), ...c.series.map((s) => s.values[k])])];
      $(`#dash-tiles [data-tile="${i}"]`).append(h("button", { type: "button", class: "small tile-csv", onclick: () => saveCsv(`${tileTitle(t).replace(/[^A-Za-z0-9]+/g, "-")}.csv`, rows) }, "Download (CSV)"));
    });
  }
  // a KPI's goal mark (baler.single.kpis): within, near or outside the goal and its band, said in words
  function goalMark(status, goal) {
    if (!status) return "";
    const g = goal ? `goal ${num(goal.value)}${goal.band ? ` ± ${num(goal.band)}` : ""} ${goal.unit || ""} (${goal.basis || ""}), judged ${num(goal.judged)}` : "";
    return h("span", { class: `goal-mark goal-${status}`, title: g }, status);
  }
  // a KPI site's data status (failed, uncertain, good, waiting: calc_status.kpi_status): is there a trustworthy
  // figure? Neutral colours, a shape and the word, so it reads without colour; a button to the site's Explain.
  // Apart from the goal result (goalMark), which shows only for a figure worth judging.
  const DATA_SHAPE = { failed: "✕", uncertain: "◐", good: "●", waiting: "○" };
  const DATA_ORDER = ["failed", "waiting", "uncertain", "good"];
  const GOAL_ORDER = ["outside", "near", "within"];
  function dataMark(r) {
    if (!r || !r.data_status) return "";
    const go = r.explain ? () => { location.hash = `calcs/explain?${new URLSearchParams({ calc: r.explain.calc, target: r.explain.target, at: r.explain.at, day: r.explain.day })}`; } : null;
    return h("button", { type: "button", class: `data-mark data-${r.data_status}`, title: `${r.data_says || ""}${go ? " (click: Explain)" : ""}`,
      "data-status": r.data_status, disabled: !go, onclick: go },
      h("span", { class: "shape", "aria-hidden": "true" }, DATA_SHAPE[r.data_status] || ""), ` ${r.data_status}`);
  }
  // a site's goal result: only with a good or uncertain figure (the API leaves it out otherwise)
  function siteGoal(r) {
    if (!r || !r.goal_result || !["good", "uncertain"].includes(r.data_status)) return "";
    const m = goalMark(r.goal_result, r.goal);
    if (r.goal_says) m.title = m.title ? `${r.goal_says} (${m.title})` : r.goal_says;
    m.dataset.goal = r.goal_result;
    return m;
  }
  function excludedNote(n, rule) {
    if (!n) return "";
    return h("p", { class: "small muted excluded-note" }, `${plural(n, "partial day")} left out`,
      rule && rule.length ? ` (partial days: ${rule.join(", ")})` : "", ".");
  }
  // the routine roll-up note, once a page and collapsed, with a count (#412): KPIs saved before roll-ups were
  // declared, each rolled up as it was saved. A note where a figure was made differently stays on its KPI.
  function routineNote(names, of) {
    if (!names.length) return "";
    return h("details", { class: "small muted rollup-routine" },
      h("summary", {}, `No roll-up was chosen for ${names.length} of ${plural(of, "KPI")}`),
      h("p", {}, `${names.join(", ")}. Each is rolled up the way its calc was saved; if one is wrong, save its calc with the roll-up you mean (Calculations page).`));
  }
  function tileTitle(t) { return t.title || t.name || t.filter || t.fn || ({ alarms: "Open alarms", faults: "Faults", energy: "Energy" })[t.type] || t.type; }
  const num = (x) => (x == null ? "–" : BalerChart.fmtNum ? BalerChart.fmtNum(x) : String(x));
  function renderTile(t, i) {
    const d = t.data, body = [];
    if (d.kind === "error") body.push(h("p", { class: "error small" }, d.error));
    else if (d.kind === "kpi") {
      body.push(h("div", { class: "kpi-big" }, num(d.total), " ", h("small", { class: "muted" }, d.unit || "")));
      if (d.rows && d.rows.length) {
        const counted = d.counted != null ? d.counted : d.rows.filter((r) => r.value != null).length;
        const missing = d.no_figure || [];
        body.push(h("div", { class: "muted small" }, d.rollup_words || `${d.rollup} of ${counted} site${counted === 1 ? "" : "s"}`,
          missing.length ? ` · no figure: ${missing.join(", ")}` : ""));
        if (d.rollup_note) body.push(h("div", { class: "small muted rollup-note" }, d.rollup_note));
        if (d.rollup_says) body.push(h("div", { class: "small rollup-says" }, d.rollup_says));
        if (d.rollup_text) body.push(h("div", { class: "small muted rollup-text" }, d.rollup_text));
        if (d.days_text) body.push(h("div", { class: "small muted days-text" }, d.days_text));
        if (d.total_says) body.push(h("div", { class: "small total-says" }, d.total_says));
        body.push(h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, ["Site", "Value", "Data", "Goal"].map((c) => h("th", {}, c)))),
          h("tbody", {}, d.rows.map((r) =>
            h("tr", { "data-site": r.dis }, h("td", {}, r.dis), h("td", { class: "num" }, num(r.value),
              r.not_trusted ? h("span", { class: "warn not-trusted", title: r.not_trusted }, " ⚠ not trusted") : ""),
              h("td", {}, dataMark(r)), h("td", { class: "goal-cell" }, siteGoal(r)))))));
        // each reason once: a row whose reason is the tile's "Not trusted" line below isn't listed here as well
        const said = d.rows.filter((r) => r.data_status && r.data_status !== "good" && !(d.not_trusted || []).includes(r.data_says));
        if (said.length) body.push(h("ul", { class: "small mark-says" }, said.map((r) => h("li", { "data-site": r.dis }, `${r.dis}: ${r.data_status}: ${r.data_says}`))));
      } else {  // no site has a figure: what was left out of the total, and why, is still said
        if ((d.no_figure || []).length) body.push(h("div", { class: "muted small" }, `no figure: ${d.no_figure.join(", ")}`));
        if (d.rollup_says) body.push(h("div", { class: "small rollup-says" }, d.rollup_says));
      }
      body.push(excludedNote(d.excluded_days, d.partial_rule));
      (d.not_trusted || []).forEach((w) => body.push(h("p", { class: "small warn not-trusted-says" }, "Not trusted (left out of the total): ", w)));
      if (d.marks_error) body.push(h("p", { class: "small muted" }, "Goal marks: ", d.marks_error));
    } else if (d.kind === "chart") {
      body.push(h("div", { class: "chart", id: `tile-chart-${i}` }));
      // a series from a calc saved before the never-sum check: drawn dashed, named, and said why
      (d.not_trusted || []).forEach((w) => body.push(h("p", { class: "small warn not-trusted-says" }, "Not trusted (dashed): ", w)));
      // a series that would have read a point with a mixed history: that point is left out of it, said with why
      (d.series || []).filter((s) => s.shared_by).forEach((s) => body.push(h("p", { class: "small warn shared-says", "data-series": s.name }, `${s.name}: left out: ${s.shared_by}`)));
    }
    else if (d.kind === "table") body.push(h("div", { class: "scroll" }, h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, d.columns.map((c) => h("th", {}, c)))),
      h("tbody", {}, d.rows.map((r) => h("tr", {}, r.map((x) => h("td", {}, x == null ? "" : String(x)))))))));
    else if (d.kind === "faults") {
      body.push(h("div", { class: "kpi-big" }, num(d.totals.hours), " ", h("small", { class: "muted" },
        "fault hours", d.totals.cost != null || d.totals.cost_by_currency ? ` · cost ${pricedTotal(d.totals)}${uncosted(d.totals)}`
          : d.totals.cost_ranges_says ? ` · not costed (${d.totals.cost_ranges_says})` : "")));
      // #469: whether the faults a person closed as won't fix are in these figures, and the control that says
      if (d.accepted) body.push(h("p", { class: "small muted accepted-says" }, d.accepted.words, " ",
        h("label", { class: "small" }, h("input", { type: "checkbox", class: "accepted-include", checked: !!d.accepted.included,
          onchange: (ev) => { D.accepted = ev.target.checked; showDash(D.current, selected($("#dash-sites")), $("#dash-range").value, selected($("#dash-equips"))); } }),
        " include them")));
      body.push(h("table", { class: "grid small" }, h("tbody", {}, d.rows.slice(0, 10).map((r) =>
        h("tr", {}, h("td", {}, r.rule, r.evidence ? [" ", h("a", { class: "small evidence-link", title: "the trend and what it shows, in fault history",
            href: `#alarms/evidence?${new URLSearchParams({ rule: r.rule, equip: r.equip_dis, range: d.range || "pastWeek" })}` }, "evidence")] : null),
          h("td", {}, r.equip_dis, r.decided ? h("div", { class: "small muted fault-decided" }, r.decided) : null), h("td", {}, r.site_dis || ""),
          h("td", { class: "num" }, num(r.hours)), faultCost(r))))));
      // not judged is not clean (rule-engine audit G6)
      if (d.points_not_judged) body.push(h("p", { class: "warn not-judged-count" }, `${d.points_not_judged} point${d.points_not_judged === 1 ? "" : "s"} not judged`,
        d.sites_not_judged && d.sites_not_judged.length > 1 ? ` (${d.sites_not_judged.map((x) => `${x.site_dis}: ${x.points_not_judged}`).join(", ")})` : "", ": faults there are unknown, not absent"));
      // the units the NOT JUDGED line counts, each of them, then the others some rule couldn't check (#496)
      const njList = (key, cls) => h("ul", { class: `small warn ${cls}` }, d[key].map((e) =>
        h("li", { "data-equip": e.equip_dis }, `${e.equip_dis}${e.site_dis ? ` (${e.site_dis})` : ""}: `,
          e.not_judged.map((x) => njText(x.reason)).join("; "))), d[`${key}_more`] ? h("li", {}, `and ${d[`${key}_more`]} more not judged`) : "");
      if (d.not_judged && d.not_judged.length) body.push(njList("not_judged", "not-judged-tile"));
      if (d.partly_judged && d.partly_judged.length) body.push(h("p", { class: "small warn" }, d.partly_judged_says), njList("partly_judged", "partly-judged-tile"));
      // a backfill's flatlines: one data-quality note, as on the fault page (not a fault row)
      (d.data_quality || []).forEach((n) => body.push(h("p", { class: "small muted data-quality-note", "data-rule": n.rule },
        h("b", {}, `Data quality (${n.rule}): `), n.says)));
      if (d.not_applicable && d.not_applicable.length) body.push(h("ul", { class: "small muted not-applicable-tile" }, d.not_applicable.map((e) =>
        h("li", { "data-equip": e.equip_dis }, `${e.equip_dis}${e.site_dis ? ` (${e.site_dis})` : ""}: `, e.not_applicable.map((x) => x.reason).join("; ")))));
      if (d.judged_clean) body.push(h("p", { class: "small muted judged-clean-tile" }, `Judged, no fault: ${d.judged_clean} equipment`));
      // #466: the units as Today counts them, and how many were fully checked
      if (d.units_words) body.push(h("p", { class: "small muted units-tile" }, `Units: ${d.units_words}`));
    } else if (d.kind === "energy") {
      body.push(h("div", { class: "kpi-big" }, num(d.totals.kwh), " ", h("small", { class: "muted" }, "kWh",
        d.totals.cost != null || d.totals.cost_by_currency ? ` · cost ${pricedTotal(d.totals)}` : "",
        // #477: what the figure adds up, in the words the server took from its breakdown (energy.cost_includes)
        (d.totals.cost != null || d.totals.cost_by_currency) && d.totals.cost_includes ? ` (cost includes ${d.totals.cost_includes})` : "")));
      if (d.totals.doubtful) body.push(h("p", { class: "small warn doubtful" }, "Doubtful: ", d.totals.doubtful_reason));
      body.push(h("table", { class: "grid small" }, h("tbody", {}, d.sites.map((r) =>
        h("tr", {}, h("td", {}, r.dis), h("td", { class: "num", title: r.doubtful_reason || "" }, num(r.kwh), r.doubtful ? h("span", { class: "warn" }, " ⚠") : ""),
          h("td", { class: "num" }, priced(r.cost, r.currency)))))));
    } else if (d.kind === "alarms") {
      const n = d.open != null ? d.open : d.rows.length;
      if (n) body.push(h("div", { class: "muted small" }, `${n} open in scope${n + (d.accepted || 0) + (d.set_aside || 0) > d.rows.length ? ` (the first ${d.rows.length} listed)` : ""}`));
      if (d.accepted) body.push(h("div", { class: "muted small" }, `${d.accepted} closed as won't fix (accepted), not counted as open`));
      if (d.set_aside) body.push(h("div", { class: "muted small" }, `${d.set_aside} set aside as false findings, not counted as open`));
      body.push(d.rows.length ? h("table", { class: "grid small" }, h("tbody", {}, d.rows.map((a) =>
      h("tr", {}, h("td", {}, a.accepted || a.set_aside ? a.decided : a.severity), h("td", {}, a.site || ""), h("td", {}, a.point), h("td", {}, a.message), h("td", {}, a.acked ? "acked" : "")))))
      : h("p", { class: "muted small" }, "No open alarms."));
    }
    // a table's figures of a KPI the bound refuses are blank, and why is said (a chart and a KPI tile say it above) (#412)
    if (d.kind === "table") (d.not_trusted || []).filter((w) => !d.rows.some((r) => r.some((x) => typeof x === "string" && x.includes(w)))).forEach((w) => body.push(h("p", { class: "small warn not-trusted-says" }, "Not trusted (not shown): ", w)));
    // open alarms and fault hours count only what rules found: the units in scope no rule judged now, said (#403)
    if (d.units_not_judged && d.units_not_judged.words) body.push(h("p", { class: "small warn not-judged" }, h("b", {}, "NOT JUDGED"), ": ", d.units_not_judged.words));
    // a point with a mixed history the tile would have read: left out of every series, sum and figure, with why
    const named = new Set((d.series || []).filter((s) => s.shared_by).map((s) => s.shared_by));
    (d.shared_by || []).filter((w) => !named.has(w)).forEach((w) => body.push(h("p", { class: "small warn shared-says" }, "Left out: ", w)));
    // a point the server before #414 wrote under two names: its figure stands, with the caution (any kind of tile)
    (d.caution || []).forEach((w) => body.push(h("p", { class: "small warn caution-says" }, "Caution: ", w)));
    // a figure computed without a mixed point its calc's filter matched: which one
    (d.without || []).forEach((w) => body.push(h("p", { class: "small muted without-says" }, w)));
    if (d.scope_says) body.push(h("p", { class: "small muted scope-says" }, d.scope_says));  // the period or units it doesn't follow (#496)
    return h("section", { class: `card tile tile-${t.type}`, "data-tile": i }, h("h3", {}, tileTitle(t)), body);
  }
  function drawTileChart(d, i, zone) {
    const el = $(`#tile-chart-${i}`);
    if (!d.ts.length) { el.replaceWith(h("p", { class: "muted small" }, "No data in this period.")); return; }
    const t = Float64Array.from(d.ts, BalerChart.parse);
    BalerChart.draw(el, d.series.map((s) => ({ name: s.not_trusted ? `${s.name} (not trusted)` : s.shared_by ? `${s.name} (a point left out)` : s.name, unit: "", t,
      faint: !!s.not_trusted, v: Float64Array.from(s.values, (x) => (x == null ? NaN : x)) })), { zone });
  }
  $("#dash-pick").addEventListener("change", (ev) => { location.hash = ev.target.value ? `dash/${ev.target.value}` : "dash"; });
  function dashQuery() {
    const q = new URLSearchParams();
    const s = selected($("#dash-sites")); if (s.length) q.set("sites", s.join(","));
    const eq = selected($("#dash-equips")); if (eq.length) q.set("equips", eq.join(","));
    if ($("#dash-range").value) q.set("range", $("#dash-range").value);
    if (D.accepted) q.set("accepted", "include");
    return q;
  }
  $("#dash-apply").addEventListener("click", () => {
    const q = dashQuery();
    window.history.replaceState(null, "", `#dash/${D.current.id}${q.toString() ? `?${q}` : ""}`);
    showDash(D.current, selected($("#dash-sites")), $("#dash-range").value, selected($("#dash-equips")));
  });
  $("#dash-copy").addEventListener("click", async () => {
    const q = dashQuery();
    const url = `${location.origin}${location.pathname}#dash/${D.current.id}${q.toString() ? `?${q}` : ""}`;
    try { await navigator.clipboard.writeText(url); $("#dash-msg").textContent = "link copied"; }
    catch { uiDialog({ title: "Link to this view", fields: [{ name: "url", label: "Copy this link", value: url, readonly: true, mono: true }], ok: "Done", cancel: null }); }
  });
  $("#dash-print").addEventListener("click", async () => {
    try { await openReport(`/dashboards/${encodeURIComponent(D.current.id)}/report?${dashQuery()}`); }
    catch (e) { $("#dash-msg").textContent = e.message; }
  });

  // the builder: no code, a form per tile
  async function openEditor(d) {
    const f = $("#dash-form");
    f.hidden = false;
    f.reset();
    f.id.value = d ? d.id : "";
    // say which record this is: a new one, or the one open
    $("#dash-form-title").textContent = d ? `Edit "${d.name}"` : "New dashboard";
    $("#dash-save").textContent = d ? "Save changes" : "Create dashboard";
    if (!d) {  // a new dashboard is its own state: the one that was open is closed, not edited
      D.newFrom = D.current ? D.current.id : null;
      D.current = null;
      $("#dash-pick").value = "";
      $("#dash-bar").hidden = true;
      $("#dash-tiles").replaceChildren();
      window.history.replaceState(null, "", "#dash");
    }
    f.name.value = d ? d.name : "";
    const saved = d ? d.range : "pastWeek";  // a period the menu doesn't list (two dates) is added, in words
    if (![...f.range.options].some((o) => o.value === saved)) f.range.append(h("option", { value: saved }, saved.replaceAll("..", " to ")));
    f.range.value = saved;
    f.report_schedule.value = d && d.report_schedule ? d.report_schedule : "";
    f.report_schedule.dispatchEvent(new Event("input"));
    f.report_to.value = d && d.report_to ? d.report_to : "";
    D.tiles = d ? d.tiles.map((t) => ({ ...t })) : [];
    if (!D.choices.sites.length) {
      try { D.choices = (await api("GET", "/dashboards/_/choices")).data; } catch { /* stays empty */ }
    }
    fillSelect(f.sites, D.choices.sites, d ? d.scope.sites : []);
    let kpis = [], fns = [];
    try { kpis = (await api("GET", "/dashboards/_/kpis")).data; } catch { /* none */ }
    try { fns = (await api("GET", "/script/functions")).data.map((x) => x.name); } catch { /* admins only */ }
    f.t_kpi.replaceChildren(...kpis.map((k) => h("option", {}, k)));
    f.t_fn.replaceChildren(...fns.map((k) => h("option", {}, k)));
    $("#dash-send").hidden = $("#dash-delete").hidden = !d;
    showTileFields();
    listTiles();
    f.scrollIntoView();
  }
  function listTiles() {
    $("#dash-tile-list").replaceChildren(...D.tiles.map((t, i) => h("li", {}, `${t.type}: ${tileTitle(t)} `,
      h("button", { type: "button", disabled: i === 0, onclick: () => { D.tiles.splice(i - 1, 0, D.tiles.splice(i, 1)[0]); listTiles(); } }, "↑"),
      h("button", { type: "button", onclick: () => { D.tiles.splice(i, 1); listTiles(); } }, "Remove"))));
  }
  function showTileFields() {
    const type = $("#dash-form").t_type.value;
    $$("#tile-add [data-for]").forEach((el) => { el.hidden = !el.dataset.for.split(" ").includes(type); });
  }
  $("#dash-form").t_type.addEventListener("change", showTileFields);
  $("#tile-add-btn").addEventListener("click", () => {
    const f = $("#dash-form"), type = f.t_type.value;
    const t = { type, title: f.t_title.value.trim() };
    if (type === "kpi") {  // a fold or roll-up only when chosen: without one the tile shows the KPI's own figure (#412)
      t.name = f.t_kpi.value;
      if (f.t_fold.value) t.fold = f.t_fold.value;
      if (f.t_rollup.value) t.rollup = f.t_rollup.value;
    }
    if (type === "chart") Object.assign(t, { filter: f.t_filter.value.trim(), interval: f.t_interval.value, by: f.t_by.value });
    if (type === "table") Object.assign(t, { filter: f.t_filter.value.trim(), columns: f.t_columns.value.split(",").map((c) => c.trim()).filter(Boolean) });
    if (type === "function") t.fn = f.t_fn.value;
    if ((type === "chart" || type === "table") && !t.filter) { $("#dash-form-msg").textContent = "give a filter"; return; }
    if ((type === "kpi" && !t.name) || (type === "function" && !t.fn)) { $("#dash-form-msg").textContent = "nothing to pick yet"; return; }
    $("#dash-form-msg").textContent = "";
    D.tiles.push(t);
    f.t_title.value = "";
    listTiles();
  });
  $("#dash-new").addEventListener("click", () => openEditor(null));
  $("#dash-edit").addEventListener("click", () => openEditor(D.current));
  $("#dash-cancel").addEventListener("click", () => {
    const f = $("#dash-form");
    f.hidden = true;
    if (!f.id.value && D.newFrom) { location.hash = `dash/${D.newFrom}`; D.newFrom = null; }  // back to the one that was open
  });
  $("#dash-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const body = { name: f.name.value.trim(), range: f.range.value.trim() || "pastWeek", tiles: D.tiles,
                   scope: { sites: selected(f.sites) }, report_schedule: f.report_schedule.value.trim(),
                   report_to: f.report_to.value.trim() };
    if (f.id.value) body.id = f.id.value;
    changing("dash-list"); changing("dash");
    try {
      const { data } = await api("POST", "/dashboards", body);
      f.hidden = true;
      if (location.hash === `#dash/${data.id}`) enterDash(data.id); else location.hash = `dash/${data.id}`;
    } catch (e) { $("#dash-form-msg").textContent = e.message; }
  });
  $("#dash-send").addEventListener("click", async () => {
    try {
      const { data } = await api("POST", `/dashboards/${encodeURIComponent($("#dash-form").id.value)}/send`);
      $("#dash-form-msg").textContent = data.ok ? `sent to ${data.to.join(", ")}` : data.error;
    } catch (e) { $("#dash-form-msg").textContent = e.message; }
  });
  $("#dash-delete").addEventListener("click", async () => {
    const f = $("#dash-form");
    if (!(await askConfirm(`Delete dashboard "${f.name.value}"?`, "Delete"))) return;
    changing("dash-list"); changing("dash");
    try { await api("DELETE", `/dashboards/${encodeURIComponent(f.id.value)}`); } catch (e) { $("#dash-form-msg").textContent = e.message; return; }
    location.hash = "dash";
  });

  // ------------------------------------------------------------ energy
  const EN = { choices: null, tariffs: [], sort: { i: 2, up: false } };
  const fmt1 = (x) => (x == null ? "–" : Number(x).toLocaleString(undefined, { maximumFractionDigits: 1 }));
  const fmt2 = (x) => (x == null ? "–" : Number(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  const canCal = () => user.role === "admin" || user.role === "operator";
  // the closed days and holidays of the sites on a chart (`sites`: {id: name}), first..last, as its shading (#560)
  function closedDays(rows, sites, first, last, zone) {
    const nextDay = (ymd) => BalerChart.wall(Date.parse(ymd) + 86400e3, "UTC").slice(0, 10);
    const on = rows.filter((e) => sites[e.site] && e.from <= last && e.to >= first);
    const says = on.map((e) => `${Object.keys(sites).length > 1 ? `${sites[e.site]} ` : ""}${e.from}${e.to === e.from ? "" : ` to ${e.to}`}${e.label ? ` (${e.label})` : ""}`);
    return { bands: on.map((e) => ({ start: BalerChart.unwall(`${e.from}T00:00`, zone), end: BalerChart.unwall(`${nextDay(e.to)}T00:00`, zone), color: "#888", strong: true })),
      shaded: on.length ? `closed days and holidays: ${says.slice(0, 6).join(", ")}${says.length > 6 ? ` and ${says.length - 6} more` : ""}` : "" };
  }
  const calendarOf = (site) => api("GET", `/calendar${site ? `?${new URLSearchParams({ site })}` : ""}`).then((x) => x.data, () => []);
  async function enterEnergy() {
    $("#en-admin").hidden = user.role !== "admin";
    if (!EN.choices) {
      try { EN.choices = (await api("GET", "/dashboards/_/choices")).data; } catch (e) { $("#en-msg").textContent = e.message; return; }
      fillSelect($("#en-sites"), EN.choices.sites);
      fillSelect($("#bl-site"), EN.choices.sites);
      fillSelect($("#tariff-site"), EN.choices.sites);
      fillSelect($("#cal-site"), EN.choices.sites);
      fillSelect($("#bu-site"), EN.choices.sites);
      $("#bu-form").year.value = BalerChart.wall(Date.now(), "UTC").slice(0, 4);
    }
    $("#cal-form").hidden = !canCal();
    $("#open-form").hidden = $("#bu-form").hidden = user.role !== "admin";
    loadCalendar();
    loadClosures();
    loadTariffs();  // every role sees the tariffs, read-only; admins change them (acceptance run 3)
    showEnergy();
  }
  // KPIs over the same period (GET /kpis): each one's portfolio figure, its goal marks and the partial days left out
  async function showKpis(q) {
    const box = $("#en-kpis");
    const ok = latest("kpis");
    let k;
    try { ({ data: k } = await api("GET", `/kpis?${q}`)); } catch (err) { if (ok()) box.replaceChildren(h("p", { class: "error small" }, err.message)); return; }
    if (!ok()) return;
    if (!k.kpis.length) { box.replaceChildren(h("p", { class: "muted small" }, "No KPIs yet.")); return; }
    box.replaceChildren(h("table", { class: "grid small kpis" },
      h("thead", {}, h("tr", {}, ["KPI", "Portfolio", "Per day", "Sites", "Goal", "Partial days left out", "Sites: data and goal"].map((c) => h("th", {}, c)))),
      h("tbody", {}, k.kpis.flatMap((x) => x.error ? [h("tr", { "data-kpi": x.kpi }, h("td", {}, x.kpi), h("td", { colspan: 6, class: "error" }, x.error))]
        : [h("tr", { "data-kpi": x.kpi }, h("td", {}, x.kpi, x.rollup_note && !x.rollup_routine ? h("div", { class: "small muted rollup-note" }, x.rollup_note) : "",
          (x.library || []).map((l) => h("div", { class: "small muted library-differs" }, `${l.says || `differs from the current template (${l.key})`}${l.what ? `: ${l.what}` : ""}`))),
          h("td", { class: "num" }, x.portfolio.by_currency ? Object.entries(x.portfolio.by_currency).map(([c, v]) => `${fmt2(v.value)} ${c}`).join("; ")
            : `${num(x.portfolio.value)} ${x.value_unit || ""}`),
          h("td", { class: "num" }, x.portfolio.rate == null ? "–" : `${num(x.portfolio.rate)} ${x.rate_unit || ""}`),
          h("td", { class: "num" }, String(x.sites)),
          h("td", {}, goalMark(x.portfolio.status, x.portfolio.goal ? { ...x.portfolio.goal, basis: "portfolio" } : null),
            x.portfolio.says ? h("div", { class: "small rollup-says" }, x.portfolio.says) : "",
            x.portfolio.rollup_text ? h("div", { class: "small muted rollup-text" }, x.portfolio.rollup_text) : ""),
          h("td", { class: "num excluded" }, String(x.excluded_days)),
          h("td", { class: "marks" }, (x.site_marks || []).flatMap((m) => [h("span", { class: "small site-pair", "data-site": m.dis },
            `${m.dis} `, dataMark(m), " ", siteGoal(m)), " "]))), kpiWhy(x)]))),
      routineNote(k.kpis.filter((x) => x.rollup_routine).map((x) => x.kpi), k.kpis.length));
  }
  // why a KPI's figure is blank or marked, as text under its row: read in print and on touch, never only on hover
  const WEATHER_SAYS = { simulated: "simulated weather, not measured", estimated: "weather estimated by a model for the site's coordinates (Open-Meteo), not measured" };
  function kpiWhy(x) {
    const p = x.portfolio, why = [];
    if (p.value == null && !p.by_currency && p.not_shown) why.push(`Portfolio: no figure. ${p.not_shown}`);
    (x.site_marks || []).forEach((m) => {
      if (m.value == null && (m.data_says || m.not_shown)) why.push(`${m.dis}: no figure. ${m.not_shown && m.data_status !== "failed" ? m.not_shown : m.data_says}`);
    });
    // a member written under two names before #414: counted, with the caution; one computed without a mixed point
    (p.cautions || []).forEach((c) => why.push(`${c.dis}: ${c.caution}`));
    (p.without || []).forEach((w) => why.push(`${w.dis}: computed without ${w.left_out.join(", ")}`));
    const said = [...new Set(why)];
    return said.length ? h("tr", { class: "kpi-why", "data-kpi-why": x.kpi }, h("td", { colspan: 7, class: "small" }, said.map((w) => h("div", {}, w)))) : "";
  }
  async function showEnergy() {
    const q = new URLSearchParams({ range: $("#en-range").value });
    const s = selected($("#en-sites")); if (s.length) q.set("sites", s.join(","));
    const msg = $("#en-msg"); msg.textContent = "loading…";
    const t0 = performance.now();
    const ok = latest("energy");
    let e;
    const cal = calendarOf();
    try { ({ data: e } = await api("GET", `/energy?${q}`)); } catch (err) { if (ok()) msg.textContent = err.message; return; }
    if (!ok()) return;
    msg.textContent = `${rangeWords(e.range)}${period(e.resolved)} · ${Math.round(performance.now() - t0)} ms`;
    showKpis(q);
    if (!EN.baselinePicked) {  // the year before this period, until someone picks dates
      const ymd = e.resolved.first, back = (n) => BalerChart.wall(Date.parse(ymd) - n * 86400e3, "UTC").slice(0, 10);
      $("#bl-from").value = back(365); $("#bl-to").value = back(1);
    }
    // the site's clock, whatever tz tag its meter's points carry (#607)
    const siteTz = (r) => ((e.resolved.sites || {})[r.site] || {}).tz || r.tz;
    EN.shown = { e, siteTz };
    $("#en-files").hidden = false;
    const cur = e.totals.currency && e.totals.currency !== "mixed" ? ` (${e.totals.currency})` : "";
    const areaUnits = [...new Set(e.sites.map((r) => r.kwh_per_area_unit).filter(Boolean))];
    const inArea = $("#en-area").value;  // one unit of area for every site, when one is chosen (#558)
    const perArea = inArea ? `kWh/${inArea === "ft2" ? "ft²" : "m²"}` : e.totals.kwh_per_area_unit || (areaUnits.length === 1 ? areaUnits[0] : "kWh per area");
    const areaFig = (r) => { const v = inArea ? r[`kwh_per_${inArea}`] : r.kwh_per_area; return v == null ? "–" : v.toFixed(3); };
    const cols = ["Site", "Meters", "kWh", "Peak kW", `Cost${cur}`, "Energy", "Demand", "Fixed", perArea, "Heating degree days", "Cooling degree days", "Tariff", "Units in fault now"];
    // demand and fixed are billed by calendar month: a range that isn't whole months shows them as such, not as 0
    const monthly = (r, v) => (r.rates_hidden ? "hidden" : v == null && r.cost_note ? "billed monthly" : fmt2(v));
    const mixed = !!e.totals.cost_by_currency;  // each site's cost with its own currency (QA B11)
    const cost = (r, x) => (mixed && x != null ? `${fmt2(x)} ${r.currency}` : fmt2(x));
    // each figure with its unit (°F·day, °C·day): sites in several jurisdictions share the column (round-3 review)
    const dd = (r, v) => (r.dd_not_judged ? "not judged" : v == null ? "–" : `${fmt1(v)} ${r.degree_day_unit || ""}${r.weather_kind ? ` (${r.weather_kind})` : ""}`.trim());
    const row = (r) => [r.dis, r.meter_points, fmt1(r.kwh), fmt1(r.peak_kw), cost(r, r.cost), r.rates_hidden ? "hidden" : cost(r, r.cost_energy), monthly(r, r.cost_demand),
      monthly(r, r.cost_fixed), areaFig(r) + (inArea || r.kwh_per_area == null || e.totals.kwh_per_area_unit ? "" : ` ${r.kwh_per_area_unit || ""}`),
      dd(r, r.hdd), dd(r, r.cdd), r.tariff || "", "…"];
    const byCur = (k, f) => (e.totals.cost_by_currency ? Object.entries(e.totals.cost_by_currency).map(([c, x]) => `${fmt2(x[k])} ${c}`).join("; ") : f);
    const tot = ["All sites", "", fmt1(e.totals.kwh), "", byCur("cost", fmt2(e.totals.cost)), e.totals.rates_hidden ? "hidden" : byCur("cost_energy", fmt2(e.totals.cost_energy)),
      e.totals.rates_hidden ? "hidden" : byCur("cost_demand", monthly(e.totals, e.totals.cost_demand)),
      e.totals.rates_hidden ? "hidden" : byCur("cost_fixed", monthly(e.totals, e.totals.cost_fixed)), areaFig(e.totals), "", "", "", ""];
    $("#en-table").replaceChildren(h("div", { class: "scroll" }, h("table", { class: "grid small energy" },
      h("thead", {}, h("tr", {}, cols.map((c, i) => h("th", {}, h("button", { type: "button", class: "sort", onclick: () => sortSites(i) }, c))))),
      h("tbody", {}, e.sites.map((r) => h("tr", { "data-site": r.dis }, row(r).map((x, i) => i === 2 && r.doubtful
          ? h("td", { class: "num doubtful", title: r.doubtful_reason }, x, h("span", { class: "warn" }, " ⚠ doubtful"))
          : i === 3 && r.peak_at  // the peak's interval and when it ended (interval-ending, as readings are)
            ? h("td", { class: "num peak", title: `highest ${r.demand_interval_min}-minute average (${r.demand_window} intervals), labelled by the end of its interval` },
              x, h("div", { class: "small muted" }, `${r.demand_interval_min} min ending ${fmtIso(r.peak_at, siteTz(r))}`))
            : (i === 9 || i === 10) && r.dd_not_judged  // no jurisdiction, no base: said, never a guessed base
              ? h("td", { class: "num dd-not-judged", title: r.dd_not_judged }, h("span", { class: "muted" }, `not judged: ${r.dd_not_judged.replace(/:.*/, "")}`))
              : h("td", { class: i ? "num" : "" }, x)))),
        h("tr", { class: "total" }, tot.map((x, i) => i === 2 && e.totals.doubtful
          ? h("td", { class: "num doubtful", title: e.totals.doubtful_reason }, x, h("span", { class: "warn" }, " ⚠ doubtful"))
          : h("td", { class: i ? "num" : "" }, x)))))),
      ...(e.totals.coincident_peak_kw != null ? [h("p", { class: "small coincident-peak" },
        `Portfolio peak (the sites' demand added at each instant): ${fmt1(e.totals.coincident_peak_kw)} kW in the 15 minutes ending `,
        fmtIso(e.totals.coincident_peak_at, BalerChart.sharedZone(e.sites.map(siteTz).filter(Boolean))),
        e.totals.coincident.sites > 1 ? `; each site's own peak added would be ${fmt1(e.totals.coincident.site_peaks_sum_kw)} kW` : "", ".")] : []),
      ...(e.not_measured.length ? [h("p", { class: "small", id: "en-not-measured" }, e.not_measured.join(" "))] : []),
      ...["simulated", "estimated"].filter((k) => e.sites.some((r) => r.weather_kind === k && !r.dd_not_judged)).map((k) => h("p", { class: "small muted weather-note" },
        `Degree days marked "${k}" are from ${WEATHER_SAYS[k]}: ${e.sites.filter((r) => r.weather_kind === k && !r.dd_not_judged).map((r) => r.dis).join(", ")}.`)),
      ...(e.totals.cost_includes ? [h("p", { class: "small cost-includes" }, `Cost includes ${e.totals.cost_includes}.`)] : []),
      ...(e.totals.cost_note ? [h("p", { class: "small muted cost-note" }, e.totals.cost_note, ".")] : []),
      ...(e.totals.zone_note ? [h("p", { class: "small muted zone-note" }, e.totals.zone_note[0].toUpperCase() + e.totals.zone_note.slice(1), ".")] : []),
      ...(e.totals.currency_note ? [h("p", { class: "small warn currency-note" }, "Costs ", e.totals.currency_note.replace(/^costs /, ""), ".")] : []),
      ...(e.sites.some((r) => r.kwh_per_m2 == null) ? [h("p", { class: "small muted no-area" },
        `Not ranked by energy per area (no area, area unit or use): ${e.sites.filter((r) => r.kwh_per_m2 == null).map((r) => r.dis).join(", ")}.`)] : []),
      ...(e.totals.area_note && !inArea ? [h("p", { class: "small muted area-note" }, e.totals.area_note[0].toUpperCase() + e.totals.area_note.slice(1), ".")] : []),
      // why a figure is doubtful, and what was estimated: said in words, not only on hover
      ...e.sites.filter((r) => r.doubtful || (r.energy_check && r.energy_check.reasons.length)).map((r) =>
        h("p", { class: "small energy-note " + (r.doubtful ? "warn" : "muted") }, `${r.dis}: `,
          r.doubtful ? "doubtful: " : "", r.energy_check.reasons.join("; "),
          Object.keys(r.energy_check.doubtful_days || {}).length ? " (ringed in red on the chart)" : "", ".")),
      // QA B6: days the data covers only in part are drawn apart and left out of daily means and the baseline
      ...e.sites.filter((r) => Object.keys(r.partial_days || {}).length).map((r) =>
        h("p", { class: "small muted partial-note" }, `${r.dis}: `,
          `${plural(Object.keys(r.partial_days).length, "partial day")} (dashed, left out of the daily mean${r.daily_mean == null ? "" : ` of ${fmt1(r.daily_mean)} kWh over ${plural(r.whole_days, "whole day")}`} and of baselines): `,
          Object.entries(r.partial_days).sort().map(([d, c]) => `${d} (${fmt1(c.hours)} of ${c.of} h)`).join(", "), ".")));
    // any column ranks the sites (#558): one with no figure is listed last, never ranked; costs in several currencies
    // and degree days on several bases are ranked each within its own
    const trs = $$("#en-table tbody tr[data-site]").map((tr, i) => ({ tr, r: e.sites[i] }));
    const key = (r, i) => [r.dis, r.meter_points, r.kwh, r.peak_kw, r.cost, r.cost_energy, r.cost_demand, r.cost_fixed, r.kwh_per_m2,
      r.hdd, r.cdd, r.tariff, r.faulted][i] ?? null;
    const kind = (r, i) => (i >= 4 && i <= 7 && mixed ? r.currency : i === 9 || i === 10 ? r.degree_day_unit : "") || "";
    const sortSites = (i) => {
      if (i !== undefined) EN.sort = { i, up: EN.sort.i === i ? !EN.sort.up : i === 0 || i === 11 };
      const { i: c, up } = EN.sort;
      trs.sort((a, b) => {
        const x = key(a.r, c), y = key(b.r, c);
        if (x === null || y === null) return (x === null) - (y === null);
        return kind(a.r, c).localeCompare(kind(b.r, c)) || (typeof x === "string" ? x.localeCompare(y) : x - y) * (up ? 1 : -1);
      });
      $("#en-table tbody").prepend(...trs.map((t) => t.tr));
      $$("#en-table table.energy > thead th").forEach((th, n) => (n === c ? th.setAttribute("aria-sort", up ? "ascending" : "descending") : th.removeAttribute("aria-sort")));
    };
    sortSites();
    api("GET", `/faults?${q}`).then(({ data }) => data.judgement.by_site, () => ({})).then((by) => {  // the count Today and Alarms show
      if (!ok()) return;
      trs.forEach(({ tr, r }) => {
        const u = by[r.site];
        r.faulted = u ? u.fault : null;
        tr.lastChild.textContent = !u ? "–" : u.not_judged ? `${u.fault} (${u.not_judged} not judged)` : u.fault;
      });
      if (EN.sort.i === 12) sortSites();
    });
    const drawn = e.sites.filter((r) => Object.keys(r.daily).length);
    const zone = BalerChart.sharedZone(drawn.map((r) => r.tz));  // sites in several zones: a day is each site's own, and the axis says so
    const series = drawn.flatMap((r) => {
      const days = Object.keys(r.daily).sort();
      const part = r.partial_days || {};
      const t = Float64Array.from(days, (d) => BalerChart.unwall(d + "T12:00", zone));
      const v = (keep) => Float64Array.from(days, (d) => (r.daily[d] == null || keep(d in part) ? NaN : r.daily[d]));
      const out = [{ name: r.dis, unit: "kWh/day", t, v: v((p) => p) }];
      if (Object.keys(part).length) out.push({ name: `${r.dis}, partial days`, unit: "kWh/day", t, v: v((p) => !p), faint: true, of: out[0] });
      // QA audit 4: a day whose register and kW are apart is ringed, as partial days are dashed
      const bad = (r.energy_check && r.energy_check.doubtful_days) || {};
      if (Object.keys(bad).length) out.push({ name: `${r.dis}, doubtful days`, unit: "kWh/day", t, dots: true, color: "#d62728",
        v: Float64Array.from(days, (d) => (d in bad && r.daily[d] != null ? r.daily[d] : NaN)) });
      return out;
    });
    $("#en-chart").hidden = !series.length;
    const closed = closedDays(await cal, Object.fromEntries(drawn.map((r) => [r.site, r.dis])), e.resolved.first, e.resolved.last, zone);
    if (!ok()) return;
    if (series.length) BalerChart.draw($("#en-chart"), series, { ...closed, zone, says: drawn.length > 1 && !zone ? "each site's local days" : "" });
  }
  $("#en-show").addEventListener("click", showEnergy);
  $("#en-csv").addEventListener("click", () => {
    const { e, siteTz } = EN.shown;
    saveCsv(`energy-sites-${e.resolved.first}-to-${e.resolved.last}.csv`, [["Site", "First day", "Last day", "Time zone", "Energy (kWh)", "Peak (kW)", "Peak interval ends", "Cost",
      "Energy cost", "Demand cost", "Fixed cost", "Currency", "Energy per area", "Per-area unit", "Heating degree days", "Cooling degree days", "Degree-day unit", "Degree days' weather", "Tariff", "Partial days", "Note"],
    ...e.sites.map((r) => { const d = (e.resolved.sites || {})[r.site] || e.resolved; return [r.dis, d.first, d.last, siteTz(r), r.kwh, r.peak_kw, r.peak_at, r.cost,
      r.cost_energy, r.cost_demand, r.cost_fixed, r.currency, r.kwh_per_area, r.kwh_per_area_unit, r.hdd, r.cdd, r.degree_day_unit, r.weather_kind, r.tariff, Object.keys(r.partial_days || {}).length,
      [r.doubtful ? `doubtful: ${r.doubtful_reason}` : "", r.cost_note, r.dd_not_judged ? `degree days not judged: ${r.dd_not_judged}` : ""].filter(Boolean).join("; ")]; })]);
  });
  $("#en-committee").addEventListener("click", () => {
    const q = new URLSearchParams({ range: $("#en-range").value }), s = selected($("#en-sites"));
    if (s.length) q.set("sites", s.join(","));
    openReport(`/reports/committee?${q}`).catch((e) => { $("#en-msg").textContent = e.message; });
  });
  $("#en-csv-days").addEventListener("click", () => {
    const { e, siteTz } = EN.shown;
    saveCsv(`energy-days-${e.resolved.first}-to-${e.resolved.last}.csv`, [["Site", "Day (site's clock)", "Time zone", "Energy (kWh)", "Hours with readings", "Note"],
      ...e.sites.flatMap((r) => Object.keys(r.daily).sort().map((d) => { const part = (r.partial_days || {})[d], bad = ((r.energy_check || {}).doubtful_days || {})[d];
        return [r.dis, d, siteTz(r), r.daily[d], part ? part.hours : "", [part ? "partial day" : "", bad ? "doubtful" : ""].filter(Boolean).join("; ")]; }))]);
  });
  // #628: the unit of area chosen is kept in this browser
  try { const a = localStorage.getItem("baler.energy.area"); if (a !== null && [...$("#en-area").options].some((o) => o.value === a)) $("#en-area").value = a; } catch { /* no storage */ }
  $("#en-area").addEventListener("change", () => { try { localStorage.setItem("baler.energy.area", $("#en-area").value); } catch { /* no storage */ } showEnergy(); });
  // QA B9: the ± worked out in the open, with its source, so it can be checked by hand
  function uncertaintyWorking(u, total) {
    const f = (x, d = 0) => Number(x).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
    return h("details", { class: "small", id: "bl-uncertainty" }, h("summary", {}, `How ±${fmt1(total)} kWh is worked out`),
      h("p", {}, `${u.formula}, from ${u.source}.`),
      h("p", {}, `t ${f(u.t, 3)} (${u.confidence_pct} %, ${u.df} degrees of freedom) × 1.26 × CV ${f(u.cv * 100, 2)} % × ` +
        `E ${f(u.expected_kwh)} kWh × √((${u.n} / ${f(u.n_eff, 1)}) × (1 + 2/${u.n}) / ${u.m}) = ±${fmt1(total)} kWh.`),
      h("p", {}, `The residuals run on from day to day (lag-1 autocorrelation ρ ${f(u.rho, 2)}), so the ${u.n} baseline days ` +
        `count as ${f(u.n_eff, 1)} independent ones; that widens the band ${f(u.autocorrelation_factor, 2)} times, and 1.26 is ` +
        `Guideline 14's allowance for the model's own error. Without either, t × RMSE × √m gives ±${f(u.plain_kwh)} kWh.`),
      h("p", { class: "muted" }, "LBNL's tests of this formula on interval data found it understates the real error of savings, " +
        "so read the band as the least the uncertainty could be."));
  }
  ["#bl-from", "#bl-to"].forEach((id) => $(id).addEventListener("input", () => { EN.baselinePicked = true; }));
  $("#bl-run").addEventListener("click", async () => {
    const out = $("#bl-out"), from = $("#bl-from").value, to = $("#bl-to").value;
    if (!from || !to || from > to) {
      out.replaceChildren(h("p", { class: "error small" }, from && to ? "The baseline's last day is before its first." : "Choose the baseline's first and last day."));
      $("#bl-chart").hidden = true;
      return;
    }
    out.replaceChildren(h("p", { class: "muted small" }, "fitting…"));
    $("#lim-form").hidden = true;
    const q = new URLSearchParams({ site: $("#bl-site").value, baseline: `${from}..${to}`, range: $("#en-range").value });
    let b;
    const site = $("#bl-site").value, cal = calendarOf(site);
    try { ({ data: b } = await api("GET", `/energy/baseline?${q}`)); } catch (e) { out.replaceChildren(h("p", { class: "error small" }, e.message)); $("#bl-chart").hidden = true; return; }
    const m = b.model, r = b.report;
    const pct = (v) => v == null ? "–" : `${fmt1(Math.abs(v) < 0.05 ? 0 : v)} %`;
    const u = m.degree_day_unit;  // "°F·day": "per HDD" and "per degree" say which degrees
    const dday = (k) => (u ? k.replace(/HDD|CDD/, `$& (${u})`).replace("per degree", `per ${u.replace("·day", "")}`) : k);
    out.replaceChildren(
      h("p", { class: `small ${r.finding ? "" : "warn"}`, id: "bl-result" }, h("strong", {}, r.verdict)),
      h("p", { class: "small", id: "bl-plain" }, "In plain words: ", r.plain),
      h("p", { class: "small" }, `${r.days} report days: ${fmt1(r.actual_kwh)} kWh used, ${fmt1(r.expected_kwh)} expected ` +
        `(${r.savings_kwh ? `${fmt1(Math.abs(r.savings_kwh))} kWh, ${pct(r.savings_pct == null ? null : Math.abs(r.savings_pct))}, ${r.savings_kwh > 0 ? "less" : "more"} than expected` : "no difference"}; uncertainty ±${fmt1(r.uncertainty_kwh)} kWh at ${r.confidence_pct} %).`),
      b.money ? h("p", { class: "small", id: "bl-money" }, b.money.value == null ? b.money.says : [h("b", {}, `${r.savings_kwh > 0 ? "Worth" : "Cost"} ${fmt2(b.money.value)} ${b.money.currency} ± ${fmt2(b.money.uncertainty)}`),
        ` of energy charges. ${b.money.says} ${b.money.demand_says}`]) : "",
      ...b.cautions.map((c) => h("p", { class: "small warn bl-caution" }, c)),
      r.overlap ? h("p", { class: "small warn", id: "bl-overlap" }, r.overlap) : "",
      m.weather_kind ? h("p", { class: "small muted", id: "bl-weather" }, `The degree days in this baseline are from ${WEATHER_SAYS[m.weather_kind]}.`) : "",
      h("p", { class: "small muted", id: "bl-calendar" }, r.calendar),
      r.occupancy_says.length ? h("p", { class: "small", id: "bl-open" }, `Occupancy: ${r.occupancy_says.join("; ")}`) : "",
      ...((m.closed_days || m.closed_days_left_out.length || r.closed_days_left_out.length) ? [h("p", { class: "small muted", id: "bl-closed" },
        m.closed_days ? `${plural(m.closed_days, "closed day")} in the baseline, modelled as a day type of their own. ` : "",
        m.closed_days_left_out.length ? `Closed days left out of the baseline (too few to model): ${m.closed_days_left_out.join(", ")}. ` : "",
        r.closed_days_left_out.length ? `Closed days left out of the comparison (the baseline has none to compare them with): ${r.closed_days_left_out.join(", ")}.` : "")] : []),
      ...((m.notes || []).length ? [h("p", { class: "small warn", id: "bl-notes" }, `Note: ${m.notes.join("; ")}.`)] : []),
      ...(m.partial_days_left_out.length || r.partial_days_left_out.length ? [h("p", { class: "small muted", id: "bl-partial" },
        `Left out as partial days (readings for only part of the day): ${[...m.partial_days_left_out, ...r.partial_days_left_out].join(", ")}.`)] : []),
      h("p", { class: "small" }, `Model: ${m.kind}, chosen by fit from ${plural(m.candidates.length, "candidate")}; ` +
        `${Object.entries(m.coefficients).map(([k, v]) => `${dday(k)} ${fmt1(v)}`).join(", ")}. ` +
        `${m.days} baseline days (${m.weekend_days} weekend), R² ${m.r2 == null ? "–" : m.r2.toFixed(3)}.`),
      h("table", { class: "grid small", id: "bl-checks" },
        h("thead", {}, h("tr", {}, ["Check", "This model", "Needs", ""].map((c) => h("th", {}, c)))),
        h("tbody", {}, [...m.checks, ...r.checks].map((c) => h("tr", { class: c.ok === null ? "not-judged" : c.ok ? "" : "fails" },
          h("td", {}, c.check), h("td", { class: "num" }, typeof c.value === "number" ? fmt1(Math.abs(c.value) < 0.05 ? 0 : c.value) : c.value),
          h("td", {}, c.limit), h("td", {}, c.ok === null ? `not judged: ${c.not_judged || "no figure"}` : c.ok ? "ok" : "fails"))))),
      h("p", { class: "muted small", id: "bl-limits" }, b.limits.says),
      h("details", { class: "small" }, h("summary", {}, "Every candidate model"),
        h("table", { class: "grid small", id: "bl-candidates" },
          h("thead", {}, h("tr", {}, ["Model", "CV(RMSE)", "Held out", "NMBE", "R²", "Slopes"].map((c) => h("th", {}, c)))),
          h("tbody", {}, m.candidates.map((c) => h("tr", {}, h("td", {}, c.kind), h("td", { class: "num" }, pct(c.cv_rmse_pct)),
            h("td", { class: "num" }, pct(c.held_out_cv_pct)),
            h("td", { class: "num" }, pct(c.nmbe_pct)), h("td", { class: "num" }, c.r2 == null ? "–" : c.r2.toFixed(3)),
            h("td", {}, c.sign_problems.join("; ") || "ok")))))),
      h("p", { class: "muted small", id: "bl-words" }, "HDD and CDD are heating and cooling degree days: how far, and for how long, the weather was colder or warmer than " +
        "the site's base temperature. CV(RMSE) is how far off the model typically is on one day, and NMBE how far off it is over the whole period, " +
        "each as a percentage of the average use. R² is how much of the day-to-day change the model explains (1 is all of it)."),
      h("p", { class: "muted small" }, "The model is chosen on held-out days: fitted on four fifths of the baseline and judged on the fifth it didn't see."),
      ...(r.uncertainty_terms ? [uncertaintyWorking(r.uncertainty_terms, r.uncertainty_kwh)] : []),
      ...[["bl-print", "Report to print", () => openReport(`/reports/savings?${q}`)], ["bl-report-csv", "Report (CSV)", () => download(`/reports/savings?${q}&format=csv`)]].map(([id, label, go]) =>
        [h("button", { type: "button", id, onclick: () => go().catch((e) => notify(e.message)) }, label), " "]).flat(),
      h("button", { type: "button", id: "bl-csv", onclick: () => saveCsv(`baseline-${b.dis.replace(/[^A-Za-z0-9]+/g, "-")}.csv`, [
        ["Site", "Day (site's clock)", "Time zone", "Actual (kWh)", "Expected (kWh)", "Expected, low (kWh)", "Expected, high (kWh)", "Baseline", "Result"],
        ...r.daily.map((d) => [b.dis, d.day, r.tz || b.tz, d.actual, d.expected, d.low, d.high, `${from} to ${to}`, r.verdict])]) }, "Daily actual and expected (CSV)"));
    const lf = $("#lim-form");  // for the site just compared, whatever the picker says by now
    lf.hidden = user.role !== "admin"; lf.dataset.site = b.site; $("#lim-site").textContent = b.dis; $("#lim-msg").textContent = "";
    lf.cv.value = b.limits.cv_rmse_pct; lf.nmbe.value = b.limits.nmbe_pct; lf.source.value = b.limits.source || ""; lf.reason.value = "";
    const t = Float64Array.from(r.daily, (d) => BalerChart.unwall(d.day + "T12:00", r.tz));
    const days = r.daily.map((d) => d.day);
    const closed = closedDays(await cal, { [site]: site }, days[0], days[days.length - 1], r.tz);
    $("#bl-chart").hidden = false;
    BalerChart.draw($("#bl-chart"), [{ name: "actual", unit: "kWh/day", t, v: Float64Array.from(r.daily, (d) => d.actual) },
      { name: "expected", unit: "kWh/day", t, v: Float64Array.from(r.daily, (d) => d.expected) },
      { name: "expected, low", unit: "kWh/day", t, v: Float64Array.from(r.daily, (d) => d.low), color: "#999", faint: true },
      { name: "expected, high", unit: "kWh/day", t, v: Float64Array.from(r.daily, (d) => d.high), color: "#999", faint: true }], { ...closed, zone: r.tz });
  });
  // the sites chosen at the top (every one when none is), ten at a time: a year's readings of 300 sites are no one request
  async function inTens(msg, ok, one) {
    const picked = selected($("#en-sites")), ids = picked.length ? picked : EN.choices.sites.map((s) => s.id);
    try {
      for (let i = 0; i < ids.length; i += 10) {
        msg.textContent = `${i} of ${plural(ids.length, "site")} done…`;
        await one(ids.slice(i, i + 10).join(","));
        if (!ok()) return false;
      }
      return true;
    } catch (e) { if (ok()) msg.textContent = e.message; return false; }
  }
  // #561: a closure in the calendar, and whether each building shut down over it
  async function loadClosures() {
    const ok = latest("closures"), today = BalerChart.wall(Date.now(), "UTC").slice(0, 10), rows = (await calendarOf()).filter((e) => e.from <= today);
    if (!ok()) return;
    const by = new Map(rows.sort((a, b) => b.from.localeCompare(a.from)).map((e) => [`${e.from}..${e.to}`, `${e.from}${e.to === e.from ? "" : ` to ${e.to}`}${e.label ? ` (${e.label})` : ""}`]));
    $("#sd-pick").replaceChildren(...[...by].map(([value, label]) => h("option", { value }, label)));
    $("#sd-run").disabled = !by.size;
    if (!by.size) $("#sd-msg").textContent = "No closed days are in the calendar yet.";
  }
  $("#sd-run").addEventListener("click", async () => {
    const msg = $("#sd-msg"), ok = latest("shutdown"), [from, to] = $("#sd-pick").value.split(".."), rows = [];
    let says = "";
    $("#sd-out").replaceChildren();
    if (!await inTens(msg, ok, async (sites) => { const { data } = await api("GET", `/energy/shutdown?${new URLSearchParams({ from, to, sites })}`); says = data.says; rows.push(...data.sites); })) return;
    const order = ["did not", "partly", "can't tell", "shut down", "not closed then", "no calendar"];
    rows.sort((a, b) => order.indexOf(a.result) - order.indexOf(b.result) || (b.extra_kwh || 0) - (a.extra_kwh || 0));
    msg.textContent = order.map((o) => [o, rows.filter((r) => r.result === o).length]).filter(([, n]) => n).map(([o, n]) => `${n} ${o}`).join(", ");
    $("#sd-out").replaceChildren(h("div", { class: "scroll" }, h("table", { class: "grid small", id: "sd-table" },
      h("thead", {}, h("tr", {}, ["Building", "Shut down?", "Extra energy", "Extra cost", "Kept running", "Why"].map((c) => h("th", {}, c)))),
      h("tbody", {}, rows.map((r) => h("tr", { "data-site": r.dis }, h("td", {}, r.dis), h("td", {}, h("b", { class: r.result === "did not" || r.result === "partly" ? "warn" : "" }, r.result)),
        h("td", { class: "num" }, r.extra_kwh == null ? "" : `about ${fmt1(r.extra_kwh)} kWh`),
        h("td", { class: "num" }, !r.money ? "" : r.money.value == null ? "no tariff" : `about ${fmt2(r.money.value)} ${r.money.currency}`),
        h("td", {}, (r.running || []).map((u) => h("div", {}, `${u.dis}: on ${fmt1(u.hours_on)} of ${fmt1(u.hours)} h`)),
          (r.findings || []).map((f) => h("div", {}, h("a", { href: `#findings/${f.id}` }, `F-${f.number}`), ` ${f.title}: happening through the closure`)),
          r.running && !r.running.length && !r.findings.length ? "no unit's run status or finding shows it" : "",
          r.left_out ? h("div", { class: "small muted", "data-left-out": r.left_out.units }, r.left_out.says) : ""),
        h("td", { class: "small", style: "white-space:normal;min-width:16em" }, r.why || `On ${plural(r.days, "closed weekday")} it used ${fmt1(r.actual_day_kwh)} kWh a day, against ${fmt1(r.working_day_kwh)} on a working day and ${fmt1(r.shut_day_kwh)} on ${r.compared_with} (${plural(r.compared_days, "day")}).`,
          r.caution ? h("div", { class: "warn" }, `${r.caution}.`) : "")))))), h("p", { class: "small muted" }, says, " Extra cost is at the energy rate, without demand or fixed charges."));
  });
  // #549: every chosen site against its own baseline, ten at a time, with each one's budget for the year beside it
  $("#ba-run").addEventListener("click", async () => {
    const from = $("#bl-from").value, to = $("#bl-to").value, msg = $("#ba-msg"), ok = latest("compare-all");
    if (!from || !to || from > to) { msg.textContent = "Choose the baseline's first and last day above."; return; }
    const rows = [], budget = {}, range = $("#en-range").value;
    $("#ba-out").replaceChildren();
    if (!await inTens(msg, ok, async (sites) => {
      const { data } = await api("GET", `/energy/compare?${new URLSearchParams({ baseline: `${from}..${to}`, range, sites })}`);
      const { data: b } = await api("GET", `/energy/budget?${new URLSearchParams({ year: data.sites[0].last.slice(0, 4), sites })}`);
      rows.push(...data.sites);
      b.sites.forEach((x) => { budget[x.site] = x; });
    })) return;
    rows.sort((a, b) => b.ranked - a.ranked || (a.ranked ? b.difference_pct - a.difference_pct : a.dis.localeCompare(b.dis)));
    const sign = (v, f) => `${v > 0 ? "+" : ""}${f(v)}`, n = rows.filter((r) => r.ranked).length;
    msg.textContent = `${n} ranked, ${rows.length - n} not ranked`;
    const used = (x) => (!x ? "no budget set" : [["kwh", (v) => `${fmt1(v)} kWh`], ["cost", (v) => `${fmt2(v)} ${x.currency}`]].filter(([k]) => x[`budget_${k}`] != null)
      .map(([k, f]) => `${x[`${k}_pct`] == null ? "use not known" : `${fmt1(x[`${k}_pct`])} % used`} of ${f(x[`budget_${k}`])}`).join("; "));
    $("#ba-out").replaceChildren(h("div", { class: "scroll" }, h("table", { class: "grid small", id: "ba-table" },
      h("thead", {}, h("tr", {}, ["", "Site", "Against its baseline", "Difference (kWh)", "In money", "Budget for the year", "Year gone"].map((c) => h("th", {}, c)))),
      h("tbody", {}, rows.map((r, i) => { const x = budget[r.site]; return h("tr", { "data-site": r.dis, class: r.ranked ? "" : "not-judged" },
        h("td", { class: "num" }, r.ranked ? i + 1 : ""),
        h("td", {}, h("button", { type: "button", class: "link", onclick: () => { $("#bl-site").value = r.site; $("#bl-run").click(); $("#bl-run").scrollIntoView(); } }, r.dis)),
        ...(r.ranked ? [h("td", { class: "num" }, `${sign(r.difference_pct, fmt1)} %`), h("td", { class: "num" }, `${sign(r.difference_kwh, fmt1)} ± ${fmt1(r.uncertainty_kwh)}`),
          h("td", { class: "num" }, r.money.value == null ? "no tariff" : `${r.difference_kwh > 0 ? "+" : "-"}${fmt2(r.money.value)} ${r.money.currency}${r.money.estimated ? " (estimated)" : ""}`)]
          : [h("td", { colspan: 3, style: "white-space:normal" }, h("b", {}, "Not ranked. "), r.why)]),
        h("td", {}, used(x), x && x.notes.length ? h("div", { class: "small warn" }, `${x.notes.join("; ")}.`) : ""), h("td", { class: "num" }, x ? `${fmt1(x.year_pct)} %` : "")); })))),
      h("p", { class: "small muted" }, "In money: the difference at the site's energy rate, without demand or fixed charges. Use over a year is seasonal, so a share of the budget ahead of the share of the year gone isn't yet an overspend."),
      ...[...new Set(rows.map((r) => r.overlap).filter(Boolean))].slice(0, 1).map((o) => h("p", { class: "small warn" }, o)));
  });
  $("#bu-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target, num1 = (x) => (x.value === "" ? null : Number(x.value));
    try { await api("POST", "/energy/budget", { site: $("#bu-site").value, year: Number(f.year.value), kwh: num1(f.kwh), cost: num1(f.cost) }); }
    catch (e) { $("#bu-msg").textContent = e.message; return; }
    $("#bu-msg").textContent = "Saved. Press Compare every chosen site to see it.";
  });
  async function saveLimits(cv, nmbe) {
    const f = $("#lim-form");
    if (!f.reason.value.trim()) { $("#lim-msg").textContent = "Give a reason first."; return; }
    try {
      await api("POST", "/energy/limits", { site: f.dataset.site, cv_rmse_pct: cv, nmbe_pct: nmbe, source: cv == null ? null : f.source.value, reason: f.reason.value });
    } catch (e) { $("#lim-msg").textContent = e.message; return; }
    $("#lim-msg").textContent = "Saved. Run Compare again to judge the baseline by them.";
  }
  $("#lim-form").addEventListener("submit", (ev) => { ev.preventDefault(); saveLimits(Number(ev.target.cv.value), Number(ev.target.nmbe.value)); });
  $("#lim-reset").addEventListener("click", () => saveLimits(null, null));
  // QA portfolio audit 2: each site's closed days and holidays, read by baselines, TOU and occupied()
  async function loadCalendar() {
    const site = $("#cal-site").value;
    if (!site) return;
    loadOpen();
    const ok = latest("calendar");
    let rows;
    try { ({ data: rows } = await api("GET", `/calendar?${new URLSearchParams({ site })}`)); } catch (e) { if (ok()) $("#cal-msg").textContent = e.message; return; }
    if (!ok()) return;
    $("#cal-list").replaceChildren(rows.length ? h("table", { class: "grid small", id: "cal-table" },
      h("thead", {}, h("tr", {}, ["From", "To", "Kind", "Label", ""].map((c) => h("th", {}, c)))),
      h("tbody", {}, rows.map((e) => h("tr", { "data-cal": e.label || e.from },
        h("td", {}, e.from), h("td", {}, e.to), h("td", {}, e.kind), h("td", {}, e.label),
        h("td", {}, canCal() ? h("button", { type: "button", class: "danger del", onclick: async () => {
          if (!(await askConfirm(`Delete ${e.kind} ${e.from} to ${e.to}${e.label ? ` (${e.label})` : ""}?`, "Delete"))) return;
          changing("calendar");
          try { await api("DELETE", `/calendar/${e.id}`); } catch (err) {
            // gone already (deleted in another tab or by someone else): nothing was removed; show what is there now
            $("#cal-msg").textContent = err.status === 404 ? "That entry was already deleted. The list now shows what is there." : err.message;
            if (err.status !== 404) return;
          }
          loadCalendar();
        } }, "Delete") : null))))) : h("p", { class: "muted small" }, "No closed days or holidays for this site."));
  }
  // #608: the days an admin confirmed the building was open, so a deep saving isn't taken for a closure
  async function loadOpen() {
    const site = $("#cal-site").value, ok = latest("open");
    if (!site) return;
    let rows;
    try { ({ data: rows } = await api("GET", `/energy/open?${new URLSearchParams({ site })}`)); } catch (e) { if (ok()) $("#open-list").replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    $("#open-list").replaceChildren(rows.length ? h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, ["From", "To", "Note", "Recorded", ""].map((c) => h("th", {}, c)))),
      h("tbody", {}, rows.map((o) => h("tr", {}, h("td", {}, o.from), h("td", {}, o.to), h("td", {}, o.note), h("td", {}, `${fmtIso(o.at)}${o.by ? ` by ${o.by}` : ""}`),
        h("td", {}, user.role === "admin" ? h("button", { type: "button", class: "danger", onclick: async () => {
          if (!(await askConfirm(`Delete the record that the building was open ${o.from} to ${o.to}?`, "Delete"))) return;
          changing("open");
          try { await api("DELETE", `/energy/open/${o.id}`); } catch (err) { $("#open-msg").textContent = err.message; }
          loadOpen();
        } }, "Delete") : null))))) : h("p", { class: "muted small" }, "None recorded for this site."));
  }
  $("#open-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    changing("open");
    try { await api("POST", "/energy/open", { site: $("#cal-site").value, from: f.from.value, to: f.to.value || f.from.value, note: f.note.value }); }
    catch (e) { $("#open-msg").textContent = e.message; return; }
    $("#open-msg").textContent = "Recorded. Press Compare again to see the result with it.";
    f.reset();
    loadOpen();
  });
  $("#cal-site").addEventListener("change", loadCalendar);
  $("#cal-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    changing("calendar");
    try {
      await api("POST", "/calendar", { site: $("#cal-site").value, from: f.from.value, to: f.to.value || f.from.value,
        kind: f.kind.value, label: f.label.value });
    } catch (e) { $("#cal-msg").textContent = e.message; return; }
    $("#cal-msg").textContent = "Added. Press Show or Compare again to see the charts with it.";
    f.reset();
    loadCalendar();
    loadClosures();
  });
  async function loadTariffs() {
    const ok = latest("tariffs");
    let tariffs;
    try { tariffs = (await api("GET", "/energy/tariffs")).data; } catch (e) { if (ok()) $("#tariff-msg").textContent = e.message; return; }
    if (!ok()) return;
    EN.tariffs = tariffs;
    const siteDis = Object.fromEntries((EN.choices ? EN.choices.sites : []).map((x) => [x.id, x.dis]));
    $("#tariff-pick").replaceChildren(h("option", { value: "" }, "(default)"), ...EN.tariffs.map((t) => h("option", { value: t.id }, t.name)));
    const admin = user.role === "admin", hidden = EN.tariffs.some((t) => t.rates_hidden);
    const note = $("#tariff-note");
    note.hidden = admin;
    note.textContent = hidden ? "Tariff rates are shown to admins only on this installation; which tariff prices each site is shown. Costs still show, so on a flat tariff a rate can be worked out from a cost and its kWh."
      : "Read-only: an admin changes tariffs.";
    const cols = hidden ? ["Name", "Currency", "Sites"] : ["Name", "Per kWh", "Time of use", "Per kW peak", "Demand over", "Fixed / month", "Sites"];
    $("#tariff-list").replaceChildren(EN.tariffs.length ? h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, [...cols, ...(admin ? [""] : [])].map((c) => h("th", {}, c)))),
      h("tbody", {}, EN.tariffs.map((t) => h("tr", { "data-tariff": t.name },
        h("td", {}, t.name, t.default ? h("span", { class: "muted" }, " (default)") : null),
        ...(hidden ? [h("td", {}, t.currency)] : [
          h("td", { class: "num" }, `${t.energy_rate} ${t.currency}`),
          h("td", {}, t.tou.map((p) => `${p.days} ${p.from}-${p.to} ${p.rate}`).join("; ")),
          h("td", { class: "num" }, t.demand_rate), h("td", {}, `${t.demand_interval_min || 15} min ${t.demand_window || "fixed"}`),
          h("td", { class: "num" }, t.fixed_monthly)]),
        h("td", {}, t.sites.map((x) => siteDis[x] || x).join(", ")),
        !admin ? null : h("td", {}, h("button", { type: "button", onclick: () => editTariff(t) }, "Edit"), " ",
          h("button", { type: "button", onclick: async () => {
            if (!(await askConfirm(`Delete tariff "${t.name}"?`, "Delete"))) return;
            changing("tariffs");
            await api("DELETE", `/energy/tariffs/${encodeURIComponent(t.id)}`); loadTariffs();
          } }, "Delete"))))))
      : h("p", { class: "muted small" }, "No tariffs yet: without one, energy shows kWh but no cost."));
  }
  function editTariff(t) {
    const f = $("#tariff-form");
    f.id.value = t.id; f.name.value = t.name; f.currency.value = t.currency; f.energy_rate.value = t.energy_rate;
    f.demand_rate.value = t.demand_rate; f.fixed_monthly.value = t.fixed_monthly; f.default.checked = t.default;
    f.demand_interval_min.value = String(t.demand_interval_min || 15); f.demand_window.value = t.demand_window || "fixed";
    f.tou.value = t.tou.map((p) => `${p.days} ${p.from}-${p.to} ${p.rate}`).join("\n");
  }
  $("#tariff-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target, msg = $("#tariff-msg");
    const tou = [];
    for (const line of f.tou.value.split("\n").map((x) => x.trim()).filter(Boolean)) {
      const m = line.match(/^(all|weekdays|weekends)\s+(\d\d:\d\d)\s*-\s*(\d\d:\d\d)\s+([\d.]+)$/);
      if (!m) { msg.textContent = `can't read "${line}": write e.g. weekdays 14:00-19:00 0.30`; return; }
      tou.push({ days: m[1], from: m[2], to: m[3], rate: Number(m[4]) });
    }
    const body = { name: f.name.value.trim(), currency: f.currency.value.trim(), energy_rate: Number(f.energy_rate.value || 0),
      demand_rate: Number(f.demand_rate.value || 0), fixed_monthly: Number(f.fixed_monthly.value || 0), tou, default: f.default.checked,
      demand_interval_min: Number(f.demand_interval_min.value), demand_window: f.demand_window.value };
    if (f.id.value) body.id = f.id.value;
    changing("tariffs");
    try { await api("POST", "/energy/tariffs", body); msg.textContent = "saved"; f.id.value = ""; loadTariffs(); showEnergy(); }
    catch (e) { msg.textContent = e.message; }
  });
  $("#tariff-assign").addEventListener("click", async () => {
    changing("tariffs");
    try {
      await api("POST", "/energy/sites", { site: $("#tariff-site").value, tariff_id: $("#tariff-pick").value || null });
      $("#tariff-msg").textContent = "assigned"; loadTariffs(); showEnergy();
    } catch (e) { $("#tariff-msg").textContent = e.message; }
  });

  // ------------------------------------------------------------ jobs
  // Haystack sources (baler.single.sources): how far each is complete to, and whether it is keeping up
  async function loadSources() {
    const list = $("#source-list");
    const ok = latest("sources");
    let rows;
    try { ({ data: rows } = await api("GET", "/sources")); } catch (e) { if (ok()) list.textContent = e.message; return; }
    if (!ok()) return;
    if (!rows.length) { list.replaceChildren(h("p", { class: "muted small" }, "No sources yet: add one below, or by a program (", h("a", { href: "/docs/api#sources", target: "_blank", rel: "noopener" }, "the API reference"), ").")); return; }
    const ago = (s) => (s == null ? "" : s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(1)} h` : `${(s / 86400).toFixed(1)} days`);
    list.replaceChildren(h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, ["Source", "State", "Complete to", "Behind", "Last run", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows.map((s) => h("tr", { "data-source": s.name },
        h("td", {}, h("b", {}, s.name), h("br"), h("span", { class: "muted mono" }, s.url)),
        h("td", { class: s.state === "ok" ? "okc" : s.state === "not run yet" ? "muted" : "warn" }, s.running ? "running" : s.state),
        h("td", {}, s.complete_to ? fmtWhen(s.complete_to) : "–"),
        h("td", { class: "num" }, ago(s.behind_s)),
        h("td", {}, s.last_start ? `${fmtWhen(s.last_start)}${s.last_seconds != null ? ` (${s.last_seconds} s)` : ""}` : "never",
          s.last_error ? [h("br"), h("span", { class: "error" }, s.last_error), pinButton(s.last_error, `/sources/${encodeURIComponent(s.id)}/pin`, s.name, loadSources)] : null,
          s.last_ok && s.last_summary ? [h("br"), h("span", { class: "muted last-summary" }, s.last_summary)] : null),
        h("td", {}, h("button", { type: "button", onclick: async (ev) => {
          ev.target.disabled = true;
          changing("sources");
          try { await api("POST", `/sources/${encodeURIComponent(s.id)}/run`); } catch (e) { notify(e.message); }
          loadSources();
        } }, "Run now"), h("button", { type: "button", class: "edit", onclick: () => window.BalerConnect.sourceForm(s, loadSources) }, "Edit"),
        h("button", { type: "button", class: "delete", onclick: async () => {
          if (!(await uiDialog({ title: `Delete ${s.name}?`, text: "Its points and their history stay.", ok: "Delete", danger: true }))) return;
          changing("sources");
          try { await api("DELETE", `/sources/${encodeURIComponent(s.id)}`); } catch (e) { notify(e.message); }
          loadSources();
        } }, "Delete")))))));
  }
  // A station's own certificate, refused with its SHA-256 fingerprint (baler.single.tlspin): an admin may accept
  // the fingerprint it presents (the last one in the message) for this one source, after checking it with the owner
  function pinButton(error, url, name, reload) {
    const fps = (error || "").match(/\b[0-9A-F]{2}(?::[0-9A-F]{2}){31}\b/g);
    if (!fps || user.role !== "admin") return null;
    const fp = fps[fps.length - 1];
    return [h("br"), h("button", { type: "button", class: "pin", onclick: async () => {
      if (!(await uiDialog({ title: `Accept this certificate for ${name}?`,
        text: `SHA-256 ${fp}. Accept it only if the station's owner has confirmed this fingerprint. Only this certificate will be accepted from then on.`,
        ok: "Accept certificate" }))) return;
      try { await api("POST", url, { fingerprint: fp }); notify(`${name}: certificate accepted`, "done"); } catch (e) { notify(e.message); }
      reload();
    } }, "Accept certificate")];
  }
  // Field connections (baler.single.fieldconn): SQL, OPC UA, SNMP, oBIX polled into points
  const FS = { kinds: [], editing: null };
  async function loadFieldSources() {
    const list = $("#field-source-list");
    const ok = latest("field-sources");
    let st;
    try { ({ data: st } = await api("GET", "/connectors/sources")); } catch (e) { if (ok()) list.textContent = e.message; return; }
    if (!ok()) return;
    FS.kinds = st.kinds;
    const title = (k) => (FS.kinds.find((x) => x.kind === k) || { title: k }).title;
    const admin = user.role === "admin";
    const lag = (s) => (s == null ? "–" : s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(1)} h` : `${(s / 86400).toFixed(1)} days`);
    list.replaceChildren(!st.connections.length ? h("p", { class: "muted small" }, "No field connections yet.")
      : h("table", { class: "grid small", id: "field-source-rows" },
        h("thead", {}, h("tr", {}, ["Connection", "Health", "Behind", "Last poll", ""].map((x) => h("th", {}, x)))),
        h("tbody", {}, st.connections.map((c) => h("tr", { "data-conn": c.name, "data-kind": c.kind },
          h("td", {}, h("b", {}, c.name), h("br"), h("span", { class: "muted" }, `${title(c.kind)} · ${c.schedule}${c.enabled ? "" : " (off)"}`)),
          h("td", { class: "health " + (c.health === "ok" ? "okc" : c.health === "not run yet" ? "muted" : "warn") }, c.running ? "polling" : c.health),
          h("td", { class: "num" }, lag(c.lag_s)),
          h("td", {}, c.last_start ? `${fmtWhen(c.last_start)} (${c.last_rows ?? 0} rows, ${c.last_seconds} s)` : "never",
            c.health === "failing" && c.last_error ? [h("br"), h("span", { class: "error last-error" }, c.last_error),
              pinButton(c.last_error, `/connectors/sources/${encodeURIComponent(c.id)}/pin`, c.name, loadFieldSources)] : null,
            c.health === "ok" && c.last_warning ? [h("br"), h("span", { class: "warn last-warning" }, c.last_warning)] : null,
            c.recheck ? [h("br"), h("span", { class: "muted last-recheck" }, c.recheck.summary)] : null),
          h("td", {}, h("button", { type: "button", class: "poll", onclick: async (ev) => {
            ev.target.disabled = true;
            changing("field-sources");
            try { const { data } = await api("POST", `/connectors/sources/${encodeURIComponent(c.id)}/poll`); notify(data.ok ? `${c.name}: ${data.rows} rows` : `${c.name}: ${data.error}`, data.ok ? "done" : "error"); } catch (e) { notify(e.message); }
            loadFieldSources();
          } }, "Poll now"),
          admin ? h("button", { type: "button", class: "edit", onclick: () => fieldSourceForm(c) }, "Edit") : null,
          admin ? h("button", { type: "button", class: "delete", onclick: async () => {
            if (!(await uiDialog({ title: `Delete ${c.name}?`, text: "Its points and their history stay.", ok: "Delete", danger: true }))) return;
            changing("field-sources");
            try { await api("DELETE", `/connectors/sources/${encodeURIComponent(c.id)}`); } catch (e) { notify(e.message); }
            loadFieldSources();
          } }, "Delete") : null))))));
    if (admin && !FS.editing) fieldSourceForm(null);
  }
  function fieldSourceForm(c) {
    FS.editing = c;
    const f = $("#field-source-form");
    const kind = c ? c.kind : (f.kind && f.kind.value) || (FS.kinds[0] || {}).kind;
    const k = FS.kinds.find((x) => x.kind === kind) || { fields: [], secrets: [] };
    const asText = (v) => (Array.isArray(v) ? v.map((i) => [i.address, i.point, i.unit].filter((x) => x != null).join(" | ")).join("\n") : v ?? "");
    const val = (name) => (c ? asText(c.settings[name]) : "");
    const field = (fd) => h("label", { class: fd.type === "lines" ? "grow wide" : "", title: fd.help || "" }, fd.label + " ",
      fd.type === "lines" ? h("textarea", { name: "f-" + fd.name, rows: 3, class: "mono", placeholder: fd.placeholder || "" }, val(fd.name))
      : fd.type === "bool" ? h("input", { name: "f-" + fd.name, type: "checkbox", checked: c ? !!c.settings[fd.name] : !!fd.default })
      : h("input", { name: "f-" + fd.name, type: fd.type === "secret" ? "password" : fd.type === "number" ? "number" : "text",
        value: fd.type === "secret" ? "" : val(fd.name), placeholder: fd.type === "secret" && c && c.secrets[fd.name] ? "(kept)" : fd.placeholder || "", size: 18 }));
    f.replaceChildren(h("h3", { class: "sub" }, c ? `Change ${c.name}` : "Add a connection"),
      h("div", { class: "row wrap" },
        h("label", {}, "Kind ", h("select", { name: "kind", disabled: !!c, onchange: () => fieldSourceForm(null) },
          ...FS.kinds.map((x) => h("option", { value: x.kind, selected: x.kind === kind }, x.title + (x.available ? ` (${x.available})` : ""))))),
        h("label", {}, "Name ", h("input", { name: "name", required: true, maxlength: 80, value: c ? c.name : "", size: 16 })),
        h("label", {}, "Schedule ", h("input", { name: "schedule", value: c ? c.schedule : "every 1min", size: 12 })),
        h("label", { class: "row" }, h("input", { name: "enabled", type: "checkbox", checked: c ? c.enabled : true }), " Enabled")),
      h("div", { class: "row wrap" }, ...k.fields.map(field)),
      ...k.fields.filter((fd) => fd.help).map((fd) => h("p", { class: "muted small field-help" }, `${fd.label}: ${fd.help}`)),
      h("div", { class: "row" }, h("button", { type: "submit", class: "primary" }, "Save"),
        h("button", { type: "button", id: "field-source-test" }, "Test connection"),
        c ? h("button", { type: "button", onclick: () => { FS.editing = null; fieldSourceForm(null); } }, "New") : null,
        h("span", { id: "field-source-msg", class: "small" })),
      h("pre", { id: "field-source-out", class: "mono small", hidden: true }));
    const body = () => {
      const settings = {}, secrets = {};
      for (const fd of k.fields) {
        const el = f.elements["f-" + fd.name];
        if (fd.type === "secret") { if (el.value) secrets[fd.name] = el.value; } else if (fd.type === "bool") settings[fd.name] = el.checked;
        else if (el.value.trim() !== "") settings[fd.name] = fd.type === "number" ? Number(el.value) : el.value.trim();
      }
      return { id: c ? c.id : undefined, kind, name: f.name.value.trim(), schedule: f.schedule.value.trim(), enabled: f.enabled.checked, settings, secrets };
    };
    const msg = (t, bad) => { const m = $("#field-source-msg"); m.textContent = t; m.className = bad ? "small error" : "small"; };
    $("#field-source-test").onclick = async () => {
      msg("testing…");
      try {
        const { data } = await api("POST", "/connectors/sources/test", body());
        msg(data.ok ? `OK: ${data.detail}` : data.error, !data.ok);
        const out = $("#field-source-out");
        out.hidden = !data.ok; out.textContent = data.ok ? JSON.stringify(data.sample, null, 1).slice(0, 2000) : "";
      } catch (e) { msg(e.message, true); }
    };
    f.onsubmit = async (e) => {
      e.preventDefault();
      changing("field-sources");
      try {
        const { data } = await api("POST", "/connectors/sources", body());
        FS.editing = null; msg(""); notify(["Saved", ...(data.notes || [])].join(": "), "done"); loadFieldSources(); fieldSourceForm(null);
      }
      catch (e2) { msg(e2.message, true); }
    };
  }
  // ------------------------------------------------------------ connectors (BACnet/Modbus through Windrow)
  const CX = { learned: null, device: null };
  const agoS = (t) => { if (!t) return "never"; const x = Date.now() / 1000 - t; return x < 90 ? `${Math.round(x)} s ago` : x < 5400 ? `${Math.round(x / 60)} min ago` : `${(x / 3600).toFixed(1)} h ago`; };
  const wr = (m, path, body) => api(m, "/connectors/bacnet/api/" + path, body);
  function niagaraPick() {  // the Niagara card's suggestion: oBIX unless a module can go in or BACnet is already served
    const f = $("#niagara-pick");
    const pick = () => {
      const route = f.install.value === "yes" ? "nhaystack" : f.bacnet.value === "yes" ? "bacnet" : "obix";
      const why = { obix: "oBIX: nothing to install, and it gives histories too",
        nhaystack: "nhaystack: tags and histories in each point's time zone (oBIX also works, with nothing to install)",
        bacnet: "BACnet for live values, and oBIX as well if you want its histories" }[route];
      $("#niagara-suggest").replaceChildren("Suggested: ", h("strong", {}, why));
      for (const d of document.querySelectorAll("#niagara-routes details")) d.open = d.dataset.route === route;
    };
    f.onchange = pick;
    pick();
  }

  async function enterConnectors() {
    niagaraPick();
    const card = $("#bacnet-card");
    const ok = latest("connectors");
    let st;
    try { ({ data: st } = await api("GET", "/connectors")); } catch (e) { if (ok()) card.replaceChildren(h("p", {}, e.message)); return; }
    if (!ok()) return;
    const cfg = st.settings;
    const admin = user.role === "admin";
    const state = !st.installed ? "the BACnet driver (Windrow) isn't installed on this server. Baler's standard build includes it: ask whoever looks after this server to install that build"
      : !st.broker ? "this server's message broker (MQTT) is off, so the BACnet driver has nowhere to send readings"
      : st.running ? `running since ${fmtEpoch(st.started_at)}` + (st.restarts ? `, restarted ${st.restarts}×` : "")
      : cfg.enabled && st.problem ? st.problem
      : cfg.enabled ? "starting…" + (st.last_exit ? ` (last exit ${st.last_exit.code} after ${st.last_exit.ran_s} s)` : "") : "off";
    const kids = [h("h2", { class: "sub" }, "BACnet"),
      h("p", { id: "bacnet-state" }, h("strong", {}, st.running ? "On" : "Off"), state === "off" ? "" : `: ${state}`,
        cfg.address ? ` · interface ${cfg.address} · site ${cfg.site}` : "",
        cfg.changed_by ? h("span", { class: "muted small" }, ` (changed by ${cfg.changed_by}, ${fmtEpoch(cfg.changed_at)})`) : "")];
    if (admin && st.installed) {
      const sel = h("select", { name: "iface" }, h("option", { value: "" }, "choose…"),
        ...st.interfaces.map((i) => h("option", { value: i.address, selected: cfg.address.split(":")[0] === i.address },
          `${i.name} ${i.address}${i.loopback ? " (this machine only)" : ""}`)));
      const f = h("form", { id: "bacnet-form", class: "row wrap" },
        h("label", {}, "Network interface ", sel),
        h("label", {}, "UDP port ", h("input", { name: "port", type: "number", min: 1, max: 65535, style: "width:6em",
          value: cfg.address.includes(":") ? cfg.address.split(":")[1] : 47808 })),
        h("label", {}, "Site id ", h("input", { name: "site", value: cfg.site, size: 14, title: "the name the BACnet driver and its device account use for this building" })),
        h("label", { title: "for devices on other subnets: register with their BBMD" }, "BBMD (optional) ",
          h("input", { name: "foreign", value: cfg.foreign || "", size: 14, placeholder: "10.1.0.1" })),
        h("button", { type: "submit", class: "primary" }, cfg.enabled ? "Save and restart" : "Turn BACnet on"),
        cfg.enabled ? h("button", { type: "button", id: "bacnet-off", onclick: () => save({ enabled: false }) }, "Turn off") : null,
        h("span", { id: "bacnet-msg", class: "small" }));
      f.onsubmit = (e) => {
        e.preventDefault();
        if (!f.iface.value) { $("#bacnet-msg").textContent = "Choose the interface on the building's BACnet network."; return; }
        save({ enabled: true, address: `${f.iface.value}:${f.port.value || 47808}`, site: f.site.value.trim(), foreign: f.foreign.value.trim() });
      };
      kids.push(h("p", { class: "small muted" }, "Who-Is goes to every device on the network you choose, so BACnet stays off until you pick one."), f);
    }
    if (st.log.length) kids.push(h("details", { id: "bacnet-log" }, h("summary", {}, "The BACnet driver's log"), h("pre", { class: "mono small" }, st.log.join("\n"))));
    card.replaceChildren(...kids.filter(Boolean));
    async function save(body) {
      changing("connectors");
      try { await api("POST", "/connectors/bacnet", body); notify(body.enabled === false ? "BACnet turned off" : "Saved: the BACnet driver is starting"); }
      catch (e) { const m = $("#bacnet-msg"); if (m) m.textContent = e.message; return; }
      setTimeout(enterConnectors, body.enabled === false ? 500 : 2500);
    }
    $("#discover-card").hidden = !(admin && st.running);
    if (admin && st.running) discoverCard();
    if (!(admin && st.running)) $("#learn-card").hidden = true;
    connectionsCard(st.running);
    window.BalerConnect.sitesCard($("#sites-state-card"));
    window.BalerConnect.listCard();
  }
  function discoverCard() {
    const card = $("#discover-card");
    if (card.dataset.ready) return;
    card.dataset.ready = "1";
    const out = h("div", { id: "discover-out" });
    const f = h("form", { id: "discover-form", class: "row wrap" },
      h("label", {}, h("input", { type: "radio", name: "how", value: "all", checked: true }), " Who-Is on the network"),
      h("label", {}, h("input", { type: "radio", name: "how", value: "one" }), " one device at ",
        h("input", { name: "address", size: 18, placeholder: "10.0.0.5 or 5:12" })),
      h("button", { type: "submit", class: "primary" }, "Discover"));
    f.onsubmit = async (e) => {
      e.preventDefault();
      const body = f.how.value === "one" ? { address: f.address.value.trim(), timeout: 5 } : { timeout: 5 };
      out.replaceChildren(h("p", { class: "muted small" }, "Asking the network (a few seconds)…"));
      let found;
      try { ({ data: found } = await wr("POST", "discover", body)); } catch (e2) { out.replaceChildren(h("p", { class: "error" }, e2.message)); return; }
      if (!found.length) { out.replaceChildren(h("p", {}, "No device answered.")); return; }
      out.replaceChildren(h("table", { class: "grid", id: "devices" },
        h("tr", {}, ...["device", "address", "vendor", ""].map((x) => h("th", {}, x))),
        ...found.map((d) => h("tr", { class: "device" }, h("td", {}, String(d.device_instance)), h("td", { class: "mono" }, d.address),
          h("td", {}, String(d.vendor_id ?? "")),
          h("td", {}, h("button", { type: "button", class: "learn", onclick: () => learn(d) }, "Objects…"))))));
    };
    card.replaceChildren(h("h2", { class: "sub" }, "Find devices"), f, out);
  }
  // 47808 is BACnet's port where none is written: 10.0.0.5 is 10.0.0.5:47808
  const bacnetAt = (a) => String(a).replace(/^(\d+(?:\.\d+){3})(?:\/\d+)?(?::47808)?$/, "$1");
  async function learn(d) {
    const card = $("#learn-card");
    card.hidden = false;
    card.replaceChildren(h("h2", { class: "sub" }, `Device ${d.device_instance}`), h("p", { class: "muted small" }, "Reading its objects…"));
    let pts;
    try { ({ data: pts } = await wr("POST", "learn", { device_address: d.address, device_instance: d.device_instance })); }
    catch (e) { card.replaceChildren(h("h2", { class: "sub" }, `Device ${d.device_instance}`), h("p", { class: "error" }, e.message)); return; }
    CX.learned = pts; CX.device = d;
    const { site, limits } = (await api("GET", "/connectors")).data.settings;
    // what is running for this device now, by object: a point's own setting, else its connection's
    let conns = [], every = [], unknown = false;
    try { conns = (every = (await wr("GET", "connections")).data).filter((c) => c.device_instance === d.device_instance && bacnetAt(c.device_address) === bacnetAt(d.address)); } catch { unknown = true; }
    const inUse = {};
    for (const c of conns) for (const x of c.points) {
      (inUse[x.object_identifier] = inUse[x.object_identifier] || []).push(`${(x.subscribe_cov ?? c.subscribe_cov) ? "COV" : `polled every ${x.poll_interval ?? c.poll_interval} s`}, in ${c.topic_prefix.split("/").pop()}`);
    }
    const rows = pts.map((p, i) => h("tr", { class: "obj" },
      h("td", {}, h("input", { type: "checkbox", name: "pick", value: i, checked: !inUse[p.object_identifier] && !/^(device|network-port|structured-view|schedule|calendar|notification-class|trend-log)/.test(p.object_type || "") })),
      h("td", {}, p.dis || p.label), h("td", { class: "mono small" }, p.object_identifier),
      h("td", { class: "mono" }, shortVal(p.present_value)), h("td", {}, p.units && p.units !== "no-units" ? p.units : ""),
      h("td", { class: "in-use" }, unknown ? "not known" : inUse[p.object_identifier] ? inUse[p.object_identifier].join("; ") : h("span", { class: "muted" }, "not read")),
      h("td", {}, h("select", { name: "how" + i }, h("option", { value: "poll" }, "poll"), h("option", { value: "cov" }, "COV"))),
      h("td", {}, h("input", { name: "every" + i, type: "number", min: 1, step: "any", placeholder: "–", title: "blank: the equipment's poll interval", style: "width:5em" }))));
    const f = h("form", { id: "learn-form" },
      h("table", { class: "grid", id: "objects" }, h("tr", {}, ...["", "name", "object", "value", "units", "in use now", "new: trend by", "new: every (s)"].map((x) => h("th", {}, x))), ...rows),
      h("h3", { class: "sub" }, "Make a new connection from the ticked objects"),
      conns.length ? h("p", { class: "small", id: "learn-in-use" }, `This device is already read as ${conns.map((c) => c.topic_prefix.split("/").pop()).join(", ")}: "in use now" shows those settings. What you choose here adds a connection and doesn't change them.`) : null,
      h("div", { class: "row wrap" },
        h("label", {}, "Equipment ", h("input", { name: "equip", required: true, size: 16, placeholder: "ahu-1" })),
        h("label", {}, "Poll every ", h("input", { name: "poll", type: "number", min: 1, value: 60, style: "width:5em" }), " s"),
        h("button", { type: "submit", class: "primary" }, "Trend the chosen points"),
        h("span", { id: "learn-msg", class: "small" })),
      h("p", { id: "learn-load", class: "small" }),
      h("div", { id: "learn-alarms" }));
    // what the choice would add to the device's traffic (#541)
    const chosen = () => [...f.querySelectorAll("[name=pick]:checked")].map((c) => Number(c.value)).map((i) => ({ object_identifier: pts[i].object_identifier,
      subscribe_cov: f["how" + i].value === "cov", poll_interval: Number(f["every" + i].value) || undefined }));
    f.oninput = () => window.BalerConnect.estimateNote(f.querySelector("#learn-load"),
      { device_address: d.address, max_apdu: d.max_apdu, poll_interval: Number(f.poll.value) || 60, points: chosen() }, every, limits);
    f.oninput();
    window.BalerConnect.planPick(f, pts, site).catch((e) => { $("#learn-msg").textContent = e.message; });
    // receiving alarms writes to the controller, so it follows the command switch, and says so without hovering
    async function alarmsBox() {
      const st = (await api("GET", "/connectors")).data.commands;
      f.querySelector("#learn-alarms").replaceChildren(...[
        h("div", { class: "row wrap" },
          h("label", {}, h("input", { name: "alarms", type: "checkbox", disabled: !st.enabled, onchange: (e) => { f.alarmsWhy.required = e.target.checked; } }), " Receive the controller's alarms"),
          h("label", {}, "Why ", h("input", { name: "alarmsWhy", size: 24, disabled: !st.enabled }))),
        h("p", { class: "small warn", id: "learn-alarms-note" }, "This changes the controller: this server is added to its lists of who is told of alarms. " +
          "So it needs commands to be on, and why, and it goes in the ", writeAuditLink(), ". Turning commands off ends it. Left unticked, nothing is written to the controller."),
        st.enabled ? null : commandsNote(st, alarmsBox, BalerChart.sharedZone(st.serves.map((x) => x.tz)))].filter(Boolean));
    }
    f.onsubmit = async (e) => {
      e.preventDefault();
      const picked = [...f.querySelectorAll("[name=pick]:checked")].map((c) => Number(c.value));
      if (!picked.length) { $("#learn-msg").textContent = "Choose at least one object."; return; }
      const slug = f.equip.value.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-|-$/g, "");
      const points = picked.map((i) => {
        const p = pts[i], every = f["every" + i].value;
        return { object_identifier: p.object_identifier, label: p.label, dis: p.dis || p.label, units: p.units, ...window.BalerConnect.planned(f, p),
          ...(f["how" + i].value === "cov" ? { subscribe_cov: true } : {}), ...(every ? { poll_interval: Number(every) } : {}) };
      });
      try {
        await wr("POST", "connections", { device_address: d.address, device_instance: d.device_instance, topic_prefix: f.matched ? f.matched.prefix : `fbf/${site}/${slug}`,
          poll_interval: Number(f.poll.value) || 60, points, ...(f.alarms && f.alarms.checked ? { forward_alarms: true, reason: f.alarmsWhy.value.trim() } : {}) });
      } catch (e2) { $("#learn-msg").textContent = e2.message; return; }
      notify(`Trending ${points.length} points as ${slug}`);
      card.hidden = true;
      connectionsCard(true);
    };
    card.replaceChildren(h("h2", { class: "sub" }, `Device ${d.device_instance} at ${d.address}: ${pts.length} objects`),
      h("p", { class: "small muted" }, "Choose what to trend. COV: the device sends changes (polled slowly as a check); poll: read every so often."), f);
    alarmsBox().catch((e) => { $("#learn-alarms").textContent = e.message; });
  }
  // a connection with no reading yet: when the first is due (each device is first read within its shortest interval)
  const firstDue = {};  // connection id -> when this page first saw it waiting
  function healthText(c) {
    const ps = c.poll_status || {};
    if (ps.state && ps.state !== "waiting") { delete firstDue[c.id]; return ps.state + (ps.failing_count ? ` (${ps.failing_count} failing)` : ""); }
    const every = Math.ceil(Math.min(...c.points.map((x) => x.poll_interval || c.poll_interval), c.poll_interval));
    const waited = Math.round((Date.now() - (firstDue[c.id] = firstDue[c.id] || Date.now())) / 1000);
    return waited <= every + 5 ? `waiting: first reading due within ${every} s` : `waiting: no reading after ${waited} s (due within ${every} s)`;
  }
  // while one waits, ask again every 3 s and draw the card again once it has a reading or an error; a form open in the
  // card (Site…) is left alone until it is closed
  function watchWaiting(conns, ok) {
    if (!conns.some((c) => ((c.poll_status || {}).state || "waiting") === "waiting")) return;
    setTimeout(async () => {
      if (!ok() || $("#view-connectors").hidden) return;
      let now = conns;
      try { ({ data: now } = await wr("GET", "connections")); } catch { /* asked again below */ }
      if (!ok()) return;
      const state = (c) => (c.poll_status || {}).state;
      if (!$("#conn-card .map-row") && (now.length !== conns.length || now.some((c, i) => state(c) !== state(conns[i])))) { connectionsCard(true); return; }
      for (const c of conns) { const el = $(`#conn-card [data-conn="${CSS.escape(c.id)}"] .health`); if (el) el.textContent = healthText(c); }
      watchWaiting(conns, ok);
    }, 3000);
  }
  async function connectionsCard(running) {
    const card = $("#conn-card");
    const ok = latest("connections");
    if (!running) { card.replaceChildren(h("h2", { class: "sub" }, "Connections"), h("p", { class: "muted small" }, "The BACnet driver isn't running.")); $("#modbus-card").hidden = $("#load-card").hidden = true; return; }
    let conns;
    try { ({ data: conns } = await wr("GET", "connections")); } catch (e) { if (ok()) card.replaceChildren(h("h2", { class: "sub" }, "Connections"), h("p", {}, e.message)); return; }
    const recs = {};
    for (const r of (await readAll("equip and windrowSite").catch(() => ({ rows: [] }))).rows) recs[refVal(r.id)] = r;
    const sites = (await readAll("site").catch(() => ({ rows: [] }))).rows;
    const tpls = (await api("GET", "/records/templates").catch(() => ({ data: [] }))).data;
    const state = (await api("GET", "/connectors").catch(() => ({ data: {} }))).data, cmd = state.commands;
    if (!ok()) return;
    window.BalerConnect.loadCard($("#load-card"), conns, state, () => connectionsCard(true));
    // it receives its controller's alarms: with commands off (since before this followed the switch, or the server's
    // own BALER_WRITES=off) that is a warning, with the way out
    // starting or stopping it: both ask why, and the server holds starting to the command switch (#620)
    const alarmsButton = (c, on) => h("button", { type: "button", class: on ? "alarms-start" : "alarms-stop", onclick: async () => {
      const got = await uiDialog({ title: `${on ? "Receive" : "Stop receiving"} alarms from ${c.topic_prefix}`,
        text: [on ? "This changes the controller: this server is added to its lists of who is told of alarms. Turning commands off ends it. Why? It goes in the "
          : "This server is taken off the controller's lists. Starting again needs commands to be on. Why? It goes in the ", writeAuditLink(), "."],
        ok: on ? "Receive alarms" : "Stop receiving", danger: !on, fields: [{ name: "reason", label: "Reason", value: "" }] });
      if (!got) return;
      if (!got.reason.trim()) { notify("Say why: it goes in the write audit"); return; }
      changing("connections");
      try { await wr("PATCH", "connections/" + c.id, { forward_alarms: on, reason: got.reason.trim() }); connectionsCard(true); } catch (e) { notify(e.message); }
    } }, on ? "Receive alarms" : "Stop receiving");
    const alarmsNote = (c) => {
      if (!c.forward_alarms) return user.role !== "admin" ? "" : h("div", { class: "small muted alarms-off" },
        cmd && !cmd.enabled ? "doesn't receive alarms (starting needs commands to be on)" : alarmsButton(c, true));
      if (!cmd || cmd.enabled) return h("div", { class: "small muted alarms-on" }, "receives alarms");
      return h("div", { class: "small warn alarms-on" }, "receives alarms, though commands are off: this server stays on the controller's list of who is told ",
        user.role === "admin" ? alarmsButton(c, false) : "");
    };
    const body = conns.map((c) => {
      const ps = c.poll_status || {};
      const eqId = "urn:equip:" + c.topic_prefix.replace(/\//g, "~2F");
      const rec = recs[eqId];
      const site = rec && rec.siteRef ? sites.find((x) => refVal(x.id) === refVal(rec.siteRef)) : null;
      const where = rec && rec.siteRef ? "on " + ((site && site.dis) || rec.siteRef.dis || refVal(rec.siteRef)) : "not on a site";
      const tr = h("tr", { class: "conn state-" + (ps.state || "waiting"), "data-conn": c.id },
        h("td", {}, h("span", { class: "eq-name" }, (rec && rec.dis) || c.topic_prefix),
          h("div", { class: "small muted" }, where), alarmsNote(c)),
        h("td", { class: "mono small" }, `${c.device_instance} @ ${c.device_address}`,
          h("div", { class: "muted conn-load", title: "estimated from its points and how often each is read" }, `about ${window.BalerConnect.perMinute([c])} messages a minute`)), h("td", {}, String(c.points.length)),
        h("td", {}, h("span", { class: "health" }, healthText(c)), window.BalerConnect.covNote(c, conns, state)),
        h("td", {}, agoS(ps.last_value_at)), h("td", { class: "small error" }, ps.last_error ? `${ps.last_error} (${agoS(ps.last_error_at)})` : ""),
        h("td", {}, ["error", "partial"].includes(ps.state) ? h("button", { type: "button", class: "retry", title: "read this device again now", onclick: async (e) => {
            e.target.disabled = true;
            changing("connections");
            try { await api("POST", "/connectors/bacnet/retry/" + encodeURIComponent(c.id)); notify(`Reading ${c.topic_prefix} again`); connectionsCard(true); }
            catch (e2) { notify(e2.message); e.target.disabled = false; }
          } }, "Retry") : "",
          isEditor() ? h("button", { type: "button", class: "map", onclick: () => mapForm(tr, eqId, rec, sites, tpls) }, "Site…") : "",
          user.role === "admin" ? h("button", { type: "button", class: "reading", onclick: () => window.BalerConnect.readingForm(tr, c, () => connectionsCard(true)) }, "Reading…") : "",
          user.role === "admin" ? h("button", { type: "button", class: "danger del", onclick: async () => {
            if (!(await askConfirm(`Stop reading ${c.topic_prefix}? Its history stays.`, "Stop"))) return;
            changing("connections");
            try { await wr("DELETE", "connections/" + c.id); connectionsCard(true); } catch (e) { notify(e.message); }
          } }, "Stop") : ""));
      return tr;
    });
    card.replaceChildren(h("h2", { class: "sub" }, `Connections (${conns.length})`),
      conns.length ? h("table", { class: "grid", id: "connections" },
        h("tr", {}, ...["equipment", "device", "points", "health", "last value", "last error", ""].map((x) => h("th", {}, x))), ...body)
        : h("p", { class: "muted small" }, "None yet: find a device and choose its points."));
    watchWaiting(conns, ok);
    let mb = [];
    try { ({ data: mb } = await wr("GET", "modbus/connections")); } catch { mb = []; }
    if (!ok()) return;
    const mc = $("#modbus-card");
    mc.hidden = !mb.length;
    if (mb.length) mc.replaceChildren(h("h2", { class: "sub" }, `Modbus (${mb.length})`), h("table", { class: "grid", id: "modbus" },
      h("tr", {}, ...["equipment", "device", "points", "health", "last value", "last error"].map((x) => h("th", {}, x))),
      ...mb.map((c) => { const ps = c.poll_status || {}; return h("tr", {}, h("td", {}, c.topic_prefix), h("td", { class: "mono small" }, `${c.host}:${c.port || 502}`),
        h("td", {}, String((c.points || []).length)), h("td", {}, ps.state || "waiting"), h("td", {}, agoS(ps.last_value_at)), h("td", { class: "small error" }, ps.last_error || "")); })));
    connAuditCard();
  }

  // who changed the connectors, and who tried to (GET /connectors/audit)
  async function connAuditCard() {
    const card = $("#conn-audit");
    const ok = latest("conn-audit");
    let rows = [];
    try { ({ data: { rows } } = await api("GET", "/connectors/audit?limit=20")); } catch { if (ok()) card.hidden = true; return; }
    if (!ok()) return;
    card.hidden = !rows.length;
    const prefix = (r) => (r.detail && r.detail.topic_prefix) || "";
    const words = { settings: () => "BACnet settings", retry: (r) => "retry " + r.target, "POST discover": (r) => (r.detail && r.detail.address ? "find the device at " + r.detail.address : "find devices on the whole network (Who-Is)"),
      "POST discover/routers": () => "find routers", "POST learn": (r) => "read device " + ((r.detail && r.detail.device_instance) || "") + "'s objects",
      "POST connections": (r) => "trend " + prefix(r), map: () => "put equipment on a site" };
    const what = (r) => (words[r.action] || ((x) => x.action.replace(/^DELETE (modbus\/)?connections\/.*/, "stop reading " + x.target).replace(/^PATCH (modbus\/)?connections\/.*/, "change " + x.target).replace(/^source .*/, (a) => a + " " + x.target)))(r);
    card.replaceChildren(h("h2", { class: "sub" }, "Recent changes"), h("table", { class: "grid", id: "conn-audit-rows" },
      h("tr", {}, ...["when", "who", "what", "site and equipment", "result"].map((x) => h("th", {}, x))),
      ...rows.map((r) => h("tr", { class: r.ok ? "" : "refused" }, h("td", { class: "small" }, fmtEpoch(r.ts)), h("td", {}, r.who || ""),
        h("td", { class: "mono small" }, what(r)), h("td", { class: "small" }, [r.site, r.equip].filter(Boolean).join(", ")), h("td", { class: r.ok ? "small" : "small error" }, r.ok ? "done" : r.error || "refused")))));
  }
  function mapForm(tr, eqId, rec, sites, tpls) {
    const next = tr.nextElementSibling;
    if (next && next.classList.contains("map-row")) { next.remove(); return; }
    const f = h("form", { class: "row wrap map-form" },
      h("label", {}, "Site ", h("select", { name: "site", required: true }, h("option", { value: "" }, "choose…"),
        ...sites.map((s) => h("option", { value: "@" + refVal(s.id), selected: rec && rec.siteRef && refVal(rec.siteRef) === refVal(s.id) }, s.dis || refVal(s.id))))),
      h("label", {}, "Name ", h("input", { name: "dis", size: 16, value: rec && rec.dis ? rec.dis : "" })),
      h("label", {}, "Template ", h("select", { name: "template" }, h("option", { value: "" }, "none"),
        ...tpls.map((t) => h("option", { value: t.id }, t.name)))),
      h("button", { type: "submit", class: "primary" }, "Apply"), h("span", { class: "small map-msg" }));
    f.onsubmit = async (e) => {
      e.preventDefault();
      changing("connections");
      try {
        await api("POST", "/connectors/map", { equip: "@" + eqId, site: f.site.value, dis: f.dis.value.trim() || undefined, template: f.template.value || undefined });
        P.loaded = false;  // the Points tree is read again: this equipment is now under its site
        notify("Mapped"); connectionsCard(true);
      } catch (e2) { f.querySelector(".map-msg").textContent = e2.message; }
    };
    tr.after(h("tr", { class: "map-row" }, h("td", { colspan: 7 }, f)));
  }

  async function enterJobs() {
    $("#job-form").hidden = user.role !== "admin";
    if (user.role === "admin") { loadSources(); window.BalerConnect.sourceForm(null, loadSources); window.BalerConnect.loadForm(); }
    if (isEditor()) loadFieldSources();
    window.BalerCalcs.capacity($("#jobs-capacity"));
    const list = $("#job-list");
    const ok = latest("jobs");
    let jobs;
    try { ({ data: jobs } = await api("GET", "/jobs")); } catch (e) { if (ok()) list.textContent = e.message; return; }
    if (!ok()) return;
    list.replaceChildren();
    if (!jobs.length) { list.append(h("p", { class: "muted small" }, "No jobs yet.")); return; }
    const admin = user.role === "admin";
    const state = (j) => (j.running ? "running" : j.last_ok === null ? "not run yet" : j.last_ok ? "ok" : "failed");
    const rows = jobs.map((j) => h("tr", { "data-job": j.name },
      h("td", {}, j.name), h("td", { class: "mono" }, scheduleSays(j.schedule, j.enabled && j.next_run) + (j.enabled ? "" : " (off)")),
      h("td", {}, fmtWhen(j.last_start)),
      h("td", { class: j.last_ok === false ? "error" : "" }, state(j), j.last_error ? `: ${j.last_error}` : "",
        j.last_ok && j.last_summary ? `: ${j.last_summary}` : ""),
      h("td", {}, j.enabled ? fmtWhen(j.next_run) : ""),
      h("td", {}, admin ? [
        h("button", { type: "button", "data-run": j.id, onclick: () => runJob(j) }, "Run now"), " ",
        h("button", { type: "button", onclick: () => editJob(j) }, "Edit"), " ",
        h("button", { type: "button", onclick: async () => {
          if (!(await askConfirm(`Delete job "${j.name}"?`, "Delete"))) return;
          changing("jobs");
          try { await api("DELETE", `/jobs/${encodeURIComponent(j.id)}`); } catch (e) { $("#job-msg").textContent = e.message; }
          enterJobs();
        } }, "Delete")] : null)));
    list.append(h("table", { class: "grid" },
      h("thead", {}, h("tr", {}, ["Name", "Schedule", "Last run", "Result", "Next run", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, rows)));
  }
  async function runJob(j) {
    const out = $("#job-out");
    out.hidden = false; out.textContent = `Running ${j.name}...`;
    changing("jobs");
    try {
      const { data } = await api("POST", `/jobs/${encodeURIComponent(j.id)}/run`);
      out.textContent = data.ok ? `${j.name}: ok in ${data.seconds}s. ${data.summary || ""}\n${data.stdout || ""}`
        : `${j.name}: failed. ${data.error || data.reason || ""}\n${data.traceback || ""}`;
    } catch (e) { out.textContent = e.message; }
    enterJobs();
  }
  function editJob(j) {
    const f = $("#job-form");
    f.id.value = j.id; f.name.value = j.name; f.schedule.value = j.schedule; f.code.value = j.code;
    f.enabled.checked = j.enabled;
    f.schedule.dispatchEvent(new Event("input"));
    f.scrollIntoView();
  }
  // a daily time says which zone it is read in as it is typed, before it is saved (#607)
  [["#job-form", "schedule", "#job-zone"], ["#dash-form", "report_schedule", "#dash-zone"]].forEach(([form, name, out]) => {
    const f = $(form), say = () => { const s = scheduleSays(f[name].value); $(out).textContent = s === f[name].value ? "" : s; };
    f[name].addEventListener("input", say);
    f.addEventListener("reset", () => setTimeout(say));
  });
  $("#job-clear").addEventListener("click", () => { const f = $("#job-form"); f.reset(); f.id.value = ""; });
  $("#job-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    $("#job-msg").textContent = "";
    const body = { name: f.name.value.trim(), schedule: f.schedule.value.trim(), code: f.code.value,
                   enabled: f.enabled.checked };
    if (f.id.value) body.id = f.id.value;
    changing("jobs");
    try {
      await api("POST", "/jobs", body);
      f.reset(); f.id.value = "";
      enterJobs();
    } catch (e) { $("#job-msg").textContent = e.message; }
  });

  // ------------------------------------------------------------ points
  const P = { loaded: false, current: null, checked: new Map(), range: "today", his: new Map(), recs: new Map(), seq: 0 };

  // signing out: the next user loads their own tree (another user may be limited to other sites)
  function resetPoints() {
    P.seq++;
    Object.assign(P, { loaded: false, current: null, shown: null });
    for (const m of [P.checked, P.his, P.recs]) m.clear();
    for (const id of ["tree", "chart", "chart-legend", "chart-msg", "chart-limits", "point-title", "point-calc", "unit-past", "ctl-panel", "tags", "overrides-list"]) $(`#${id}`).replaceChildren();
    $("#chart")._chart = null;  // its canvases went: the chart's resize observer draws nothing until the next draw
    $("#overrides").hidden = true;
  }

  async function enterPoints() {
    $("#rec-bar").hidden = !isEditor();
    if (isEditor()) loadUnits();
    loadOverrides();
    if (P.loaded) { if (P.recount) P.recount(); return; }
    P.loaded = true;
    await loadTree();
  }

  function pointNode(r) {
    const id = refVal(r.id);
    P.recs.set(id, r);
    const box = h("input", { type: "checkbox", title: "overlay on chart", onclick: (ev) => { ev.stopPropagation(); toggleCheck(r, ev.target.checked); } });
    box.checked = P.checked.has(id);
    box.dataset.id = id;
    const node = h("div", { class: "node point", "data-id": id, onclick: () => selectPoint(r) },
      h("span", { class: "tw" }, ""), box, h("span", { class: "nm", title: dis(r) }, dis(r)),
      h("span", { class: "kd" }, r.unit || r.kind || ""));
    return h("li", {}, node);
  }

  // A tree node that loads its children on first expand. children() -> [li]
  function folder(label, kind, children, rec) {
    const ul = h("ul", { hidden: true });
    let loaded = false;
    const tw = h("span", { class: "tw" }, "▸");
    const node = h("div", { class: "node" }, tw, h("span", { class: "nm", title: label }, label), h("span", { class: "kd" }, kind));
    node.addEventListener("click", async () => {
      if (rec) showTags(rec);
      ul.hidden = !ul.hidden;
      tw.textContent = ul.hidden ? "▸" : "▾";
      if (!loaded && !ul.hidden) {
        loaded = true;
        ul.append(h("li", { class: "muted small" }, "loading…"));
        try {
          const kids = await children();
          ul.replaceChildren(...(kids.length ? kids : [h("li", { class: "muted small" }, "(empty)")]));
        } catch (e) {
          loaded = false;
          ul.replaceChildren(h("li", { class: "error small" }, e.message));
        }
      }
    });
    return h("li", {}, node, ul);
  }

  async function navChildren(navId) {
    const { grid } = await hay("nav", { navId: "@" + navId });
    return grid.rows || [];
  }
  function equipFolder(r, extraEquips = []) {
    return folder(dis(r), "equip", async () => {
      const kids = await navChildren(r.navId || refVal(r.id));
      const seen = new Set();
      const out = [];
      for (const k of extraEquips) { seen.add(refVal(k.id)); out.push(equipFolder(k)); }
      for (const k of kids) {
        if (seen.has(refVal(k.id))) continue;
        if (k.point) out.push(pointNode(k));
        else if (k.navId) out.push(equipFolder(k));
      }
      return out;
    }, r);
  }

  // The nav root lists sites and equips; group equips under their site
  // (siteRef) client-side, and anything else under "Unattached".
  async function loadTree() {
    const tree = $("#tree");
    const ok = latest("tree");
    tree.replaceChildren(h("div", { class: "muted small" }, "loading…"));
    try {
      const { grid } = await hay("nav", {});
      if (!ok()) return;
      const rows = grid.rows || [];
      const sites = rows.filter((r) => r.site);
      const siteIds = new Set(sites.map((r) => refVal(r.id)));
      const bySite = new Map();
      const loose = [];
      for (const r of rows) {
        if (r.site) continue;
        if (r.point) { loose.push(r); continue; }
        const s = refVal(r.siteRef);
        if (s && siteIds.has(s)) { if (!bySite.has(s)) bySite.set(s, []); bySite.get(s).push(r); }
        else loose.push(r);
      }
      const top = h("ul");
      const kinds = new Map();  // site id -> its label's count, filled in once the site's equipment is counted
      for (const s of sites) {
        const equips = bySite.get(refVal(s.id)) || [];
        // the count is every equip on the site, not only those the top of the tree lists (acceptance: "site · 0"
        // beside a site Tagging lists 248 points for): "site" until it is known
        const f = folder(dis(s), "site", async () => {
          const kids = s.navId ? await navChildren(s.navId).catch(() => []) : [];
          const seen = new Set(equips.map((e) => refVal(e.id)));
          const out = equips.map((e) => equipFolder(e));
          for (const k of kids) {
            if (seen.has(refVal(k.id))) continue;
            out.push(k.point ? pointNode(k) : equipFolder(k));
          }
          recount();  // what is listed now may have come since the tree was read
          return out;
        }, s);
        kinds.set(refVal(s.id), f.querySelector(".kd"));
        top.append(f);
      }
      // equipment arrives without the tree being read again (a controller mapped onto a site, an import), so the
      // counts are read when the tree is, when a site is opened, and when Points is
      function recount() {
        if (!sites.length) return;
        readAll("equip and siteRef", 20000).then(({ rows: eq, more }) => {
          if (!ok()) return;
          const n = new Map();
          for (const e of eq) n.set(refVal(e.siteRef), (n.get(refVal(e.siteRef)) || 0) + 1);
          for (const [sid, kd] of kinds) {
            const k = n.get(sid) || 0;
            if (kd) kd.textContent = `site · ${k}${more ? "+" : ""} equip${k === 1 ? "" : "s"}`;
          }
        }).catch(() => {});
      }
      P.recount = recount;
      recount();
      if (loose.length) {
        top.append(folder("Unattached", String(loose.length), async () =>
          loose.map((r) => (r.point ? pointNode(r) : equipFolder(r)))));
      }
      tree.replaceChildren(top);
      if (!rows.length) tree.replaceChildren(h("div", { class: "muted small" }, "No sites or equips yet. Import records first."));
    } catch (e) {
      if (e.status !== 401) tree.replaceChildren(h("div", { class: "error small" }, e.message));
    }
  }

  $("#search-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const filter = $("#search").value.trim();
    const info = $("#search-info");
    if (!filter) { info.textContent = ""; $("#rec-bulk").hidden = true; loadTree(); return; }
    info.textContent = "searching…";
    const ok = latest("tree");
    try {
      const t = performance.now();
      let rows = [], more, by = null, none = null;
      try {
        ({ rows, more } = await readAll(filter));
      } catch (e) {
        if (e.status !== 400 || !looksLikeName(filter)) throw e;
      }
      // words typed into the box (VAV-1-01, hot water; "steam" is a filter too, that matched nothing): look them up by name
      if (!rows.length && looksLikeName(filter)) ({ rows, more, by, none } = await nameSearch(filter));
      const siteName = new Map((await readAll("site")).rows.map((s) => [refVal(s.id), dis(s)]));
      if (!ok()) return;
      const ul = h("ul");
      for (const r of rows) {
        if (r.point) ul.append(pointNode(r));
        else if (r.navId || r.equip) ul.append(equipFolder(r));
        else ul.append(h("li", {}, h("div", { class: "node", onclick: () => showTags(r) }, h("span", { class: "tw" }, ""), h("span", { class: "nm" }, dis(r)))));
        // each match says whose it is: "AHU-1" is on every site
        const where = siteName.get(refVal(r.siteRef));
        if (where) ul.lastChild.querySelector(".node").append(h("span", { class: "kd site" }, where));
      }
      $("#tree").replaceChildren(ul);
      const tip = rows.length ? null : none || markerTip(filter);
      if (tip) $("#tree").append(h("p", { class: "warn small" }, tip));
      $("#rec-bulk").hidden = !isEditor() || !rows.length || !!by;
      $("#rec-bulk").textContent = rows.length === 1 && !more ? "Edit this match" : `Edit all ${rows.length}${more ? "+" : ""} matches`;
      info.replaceChildren(`${rows.length}${more ? "+" : ""} ${rows.length === 1 && !more ? "match" : "matches"}${by === "name" ? " by name" : by ? ", none by name: these are tagged as that" : ""} in ${Math.round(performance.now() - t)} ms `,
        h("button", { type: "button", onclick: () => { $("#search").value = ""; info.textContent = ""; loadTree(); } }, "Back to tree"));
    } catch (e) {
      if (e.status !== 401) info.replaceChildren(h("span", { class: "error" }, e.status === 400 ? filterError(e.message) : e.message));
    }
  });
  // text with no filter syntax in it (no comparison, quote, ref, ->, parenthesis or and/or/not): a name
  function looksLikeName(text) {
    return !/==|!=|<|>|["@()]|->/.test(text) && !/(^|\s)(and|or|not)(\s|$)/.test(text);
  }
  // records with every word in their name, else points tagged as that kind; the server says what it looked through
  async function nameSearch(text) {
    return (await api("GET", `/records/search?${new URLSearchParams({ q: text })}`)).data;
  }
  // a bad filter, said as one: what was wrong (the server's words) and what a filter looks like
  function filterError(msg) {
    return `That isn't a tag search the server can read (${String(msg).replace(/^filter:\s*/, "")}). ` +
      "A tag search is tag names joined by and, or, not, with comparisons and ->, e.g. point and temp and equipRef->ahu, " +
      "ahu and not airHandlingEquip, point and unit==\"°F\".";
  }
  // `ahu == false` matches nothing: a marker has no true/false value
  function markerTip(filter) {
    const m = String(filter).replace(/"(?:[^"\\]|\\.)*"/g, '""').match(/(^|[^\w.>-])((?:[A-Za-z_]\w*->)*[A-Za-z_]\w*)\s*==\s*(true|false)\b/);
    if (!m) return null;
    return `\`${m[2]} == ${m[3]}\` matched nothing. If ${m[2]} is a marker tag, it has no true/false value, so comparing it ` +
      `never matches: write \`${m[3] === "true" ? m[2] : "not " + m[2]}\` instead.`;
  }

  // whether the point is reporting, by the "Sensor not reporting" rule's judgement (baler.single.point_status):
  // a dead controller's point never reads "ok", and every reading shows its age (integrator acceptance A9)
  function pointStatus(r) {
    const el = $("#point-status");
    const st = r.curStatus, err = r.curErr == null ? "" : String(r.curErr.val != null ? r.curErr.val : r.curErr);
    const end = r.hisEnd && r.hisEnd.val ? BalerChart.parse(r.hisEnd.val) : NaN;
    const age = (() => { const x = (Date.now() - end) / 1000; return isNaN(x) ? "" : x < 90 ? `${Math.round(x)} s ago` : x < 5400 ? `${Math.round(x / 60)} min ago` : x < 172800 ? `${(x / 3600).toFixed(1)} h ago` : `${Math.round(x / 86400)} days ago`; })();
    el.hidden = !st;
    // #474: reporting, but stuck at one value (baler.single.point_status.stuck): its value can't be trusted
    const isStuck = st === "fault" && /^stuck\b/.test(err);
    el.className = "small" + (st === "stale" ? " warn point-stale" : isStuck ? " warn point-stuck" : st === "unknown" ? " muted" : "");
    el.textContent = isStuck ? `⚠ ${err[0].toUpperCase()}${err.slice(1)}: reporting, but its value can't be trusted · last reading ${age}`
      : st === "stale" ? `⚠ Not reporting: ${err.replace(/^not reporting/, "no reading")} (${age})`
      : st === "unknown" ? `Reporting not checked: ${err.replace(/^no reporting check: /, "")}${age ? ` (${age})` : ""}`
      : st === "ok" ? `Reporting · last reading ${age}` : `Status: ${st}${err ? `: ${err}` : ""}`;
  }

  // what the tags whose names don't say it mean, beside them (#576)
  const TAG_WORDS = { airRef: "the equipment its air comes from", brickClass: "what kind of thing it is", curVal: "latest value",
    curStatus: "whether the latest value can be trusted", curErr: "why not", navId: "its place in the tree", navName: "its name in the tree",
    equipRef: "the equipment it belongs to", siteRef: "the site it is at", his: "has a history", hisStart: "first reading", hisEnd: "last reading",
    tz: "time zone", mod: "last changed", dis: "name", kind: "type of value",
    limitLow: "the lowest it should read", limitHigh: "the highest it should read", limitSource: "where its limits come from" };
  function showTags(r) {
    changing("record");  // a read for the record shown before this one is no longer drawn (latest("record") below)
    P.shown = r;
    $("#point-title").textContent = dis(r);
    pointStatus(r);
    const rows = Object.keys(r).sort().map((k) => h("tr", {}, h("td", {}, k), h("td", { class: "mono" }, show(r[k])),
      h("td", { class: "small muted" }, Object.hasOwn(TAG_WORDS, k) ? TAG_WORDS[k] : "")));
    $("#tags").replaceChildren(...rows);
    $("#point-calc").replaceChildren();
    if (r.calcId != null) window.BalerCalcs.pointStatus(r, $("#point-calc"));
    else if (r.point) window.BalerConnect.pointNotes($("#point-calc"), refVal(r.id), latest("record"));
    if (r.site) siteWeather(r);
    $("#unit-past").replaceChildren();
    if (r.equip) unitPast(r);
    $("#unit-clinical").replaceChildren();
    if (r.equip || r.site) clinicalCard(r);
    recTools(r);
    controls(r);
  }

  // #533: the unit's past faults and repairs, newest first, with what was found and done and whether it held; each
  // fault says how often it came and the most days in a row it was on (GET /findings/by-unit)
  async function unitPast(r) {
    const box = $("#unit-past"), ok = latest("unit-past");
    let d;
    try { ({ data: d } = await api("GET", `/findings/by-unit?${new URLSearchParams({ equip: "@" + refVal(r.id) })}`)); } catch (e) {
      if (ok() && P.shown === r) box.replaceChildren(h("p", { class: "error" }, `Past faults and repairs: ${e.message}`));
      return;
    }
    if (!ok() || P.shown !== r) return;
    const ref = (e) => h("a", { href: `#findings/${e.finding}` }, e.ref);
    const what = (e) => (e.kind === "fault" ? [h("b", {}, "Fault "), ref(e), ` ${e.title} `,
      h("span", { class: "muted" }, `${e.words || ""}${e.on ? ", still on" : e.end_local ? `, ended ${e.end_local}` : ""}`)]
      : e.kind === "repair" ? [h("b", {}, "Repair "), ref(e), ` by ${e.by}`,
        ...e.says.map(([label, text]) => h("div", {}, h("b", {}, `${label}: `), text)),
        h("div", { class: e.held === false ? "warn held" : e.held ? "held" : "muted held" }, e.held_words)]
      : [h("b", {}, `${e.what[0].toUpperCase()}${e.what.slice(1)} `), ref(e), ` by ${e.by}`,
        ...(e.says.length ? e.says.map(([label, text]) => h("div", {}, h("b", {}, `${label}: `), text)) : []),
        e.note && !e.says.some(([, text]) => text === e.note) ? h("div", {}, e.note) : null]);
    const facts = d.unit_facts.filter((x) => x.value);
    box.replaceChildren(h("div", { class: "card", id: "unit-past-card" }, h("h3", {}, "Past faults and repairs"),
      facts.length ? h("p", { class: "small", id: "unit-past-facts" }, facts.flatMap((x, i) => [i ? " · " : "", h("b", {}, `${x.label}: `), x.value])) : null,
      d.withheld ? h("p", { class: "small muted", id: "unit-past-withheld" }, `${d.withheld.says}.`) : null, // #408
      d.faults.length ? h("table", { class: "grid small wrap-cells", id: "unit-past-faults" },
        h("thead", {}, h("tr", {}, ["Fault", "How often", "Now"].map((x) => h("th", {}, x)))),
        h("tbody", {}, d.faults.map((f) => h("tr", { class: f.repeat ? "repeat" : "" }, h("td", {}, ref(f), ` ${f.title}`),
          h("td", { class: f.repeat ? "warn" : "" }, f.repeat ? `Repeat: ${f.words}` : f.words), h("td", {}, f.state_word)))))
        : h("p", { class: "muted small" }, "No faults or repairs recorded for this unit."),
      d.entries.length ? h("table", { class: "grid small wrap-cells", id: "unit-past-list" }, h("tbody", {}, d.entries.map((e) =>
        h("tr", { "data-kind": e.kind }, h("td", {}, e.at_local), h("td", {}, what(e)))))) : null));
  }

  // #408: the room a unit serves and the energy and setback rules withheld on it; a site's units marked, or a site that
  // looks like a hospital with none marked (GET /records/clinical)
  async function clinicalCard(r) {
    const box = $("#unit-clinical"), ok = latest("unit-clinical");
    let c;
    try { ({ data: c } = await api("GET", `/records/clinical?${new URLSearchParams({ id: "@" + refVal(r.id) })}`)); } catch (e) {
      if (ok() && P.shown === r) box.replaceChildren(h("p", { class: "error" }, `Clinical rooms: ${e.message}`));
      return;
    }
    if (!ok() || P.shown !== r) return;
    if (c.kind === "site" && !c.says) return;
    const warn = c.kind === "site" ? c.unmarked_hospital : c.serves_clinical;
    box.replaceChildren(h("div", { class: "card", id: "unit-clinical-card" }, h("h3", {}, "Clinical rooms"),
      c.kind === "unit" ? h("p", { id: "unit-room" }, h("b", {}, "Room served: "), c.room_type) : null,
      h("p", { class: warn ? "warn" : "small muted", id: "unit-clinical-says" }, c.says),
      (c.withheld || []).length ? h("ul", { class: "small", id: "unit-withheld" }, c.withheld.map((x) => h("li", { "data-rule": x.rule_id }, x.rule))) : null,
      c.can_mark ? h("p", { class: "small muted" }, "Change it with Edit tags, Room served. Each change is kept with who made it and when (Tag edits).") : null));
  }

  // a site's weather (#536): where it comes from, what goes missing without it, and the site's own outdoor air sensors
  // beside it; an admin sets the coordinates it is read for
  async function siteWeather(r, said = "") {
    const id = refVal(r.id);
    // what the building doesn't measure (#521), beside it
    const gaps = api("GET", `/energy/measured?${new URLSearchParams({ site: id })}`).then((x) => x.data, () => null);
    let w;
    try { ({ data: w } = await api("GET", `/weather/site?${new URLSearchParams({ site: id })}`)); } catch (e) { w = { error: e.message }; }
    const g = await gaps;
    if (P.shown !== r) return;
    if (w.error) { $("#point-calc").replaceChildren(h("p", { class: "error" }, `Weather: ${w.error}`)); return; }
    const admin = user.role === "admin" && w.source !== "simulated";
    const lat = h("input", { type: "number", id: "wx-lat", step: "any", min: -90, max: 90, value: w.lat ?? "", style: "width:8em" });
    const lon = h("input", { type: "number", id: "wx-lon", step: "any", min: -180, max: 180, value: w.lon ?? "", style: "width:8em" });
    const msg = h("span", { role: "status", id: "wx-msg" }, said);
    const signed = (v) => `${v > 0 ? "+" : ""}${fmt1(v)}`;
    $("#point-calc").replaceChildren(!g ? "" : h("div", { class: "card", id: "site-gaps" }, h("h3", {}, "What isn't measured here"),
      g.missing.length ? h("ul", { class: "warn" }, g.missing.map((x) => h("li", {}, x))) : h("p", {}, g.type ? "The common sensors for this kind of building are there." : "It has room temperature sensors. Nothing else could be checked for."),
      h("p", {}, g.energy.join(" ")), h("p", { class: "small muted" }, `${g.checked_as} One sensor of a kind counts: how many rooms have one isn't looked at.`)),
    h("div", { class: "card", id: "site-weather" }, h("h3", {}, "Weather"),
      h("p", { id: "wx-says" }, w.says[0].toUpperCase() + w.says.slice(1), w.lat == null ? "." : ` (${w.lat}, ${w.lon}).`,
        w.last_error ? h("span", { class: "warn" }, ` At the last try ${w.last_error}.`) : ""),
      w.loses.length ? h("p", { class: "warn", id: "wx-loses" }, `Without weather this site has no: ${w.loses.join("; ")}.`) : "",
      w.dd_not_judged ? h("p", { class: "warn" }, `No degree days yet: ${w.dd_not_judged}.`) : "",
      w.loses.length ? "" : w.compare.length ? h("table", { class: "grid small", id: "wx-compare" },
        h("thead", {}, h("tr", {}, ["Outdoor air sensor against this weather, last 7 days", "Mean difference", "Largest", "Hours compared"].map((x) => h("th", {}, x)))),
        h("tbody", {}, w.compare.map((c) => h("tr", {}, h("td", {}, c.dis), ...(c.says ? [h("td", { colspan: 3 }, c.says)]
          : [h("td", { class: "num" }, `${signed(c.mean_diff)} ${c.unit}`), h("td", { class: "num" }, `${signed(c.max_diff)} ${c.unit}`), h("td", { class: "num" }, c.hours)])))))
        : h("p", { class: "muted" }, "No outdoor air temperature sensor at this site to compare it with."),
      admin ? h("form", { class: "row wrap", onsubmit: async (ev) => {
        ev.preventDefault();
        msg.textContent = "reading the weather…";
        const done = await setWeather(id, lat.value, lon.value, r.area && r.area.unit);
        if (P.shown === r) siteWeather(r, done);
      } }, h("label", {}, "Latitude ", lat), h("label", {}, "Longitude ", lon), h("button", { type: "submit" }, "Read weather for here from Open-Meteo"), msg) : msg));
  }
  // coordinates kept, then read at once: what happened, in words
  async function setWeather(id, lat, lon, areaUnit) {
    if (lat === "" || lon === "") return "Weather needs a latitude and a longitude.";
    try {
      await api("POST", "/weather/sites", { site: id, lat: Number(lat), lon: Number(lon), units: areaUnit === "ft²" ? "imperial" : "metric" });
      const { data } = await api("POST", "/weather/sync", { site: id });
      const x = data[id] || {};
      return x.ok ? "Weather read." : `The coordinates are kept, but the weather couldn't be read from Open-Meteo yet: it is tried again every hour.`;
    } catch (e) { return `Weather not set: ${e.message}`; }
  }

  // ------------------------------------------------------------ record editing (baler.single.edit)
  // tags as text: `name` is a marker, name:72°F or name:72 °F a number, name:"text" (or name:text) a string
  const UNIT_FACTS = [["location", "Location"], ["manufacturer", "Make"], ["model", "Model"], ["serialNumber", "Serial number"]];
  const RESERVED = new Set(["id", "equipRef", "siteRef", "navId", "curVal", "curStatus", "his", "hisStart", "hisEnd",
    "mod", "writeVal", "brickClass", "brickHasPart", "brickFeeds", "dis", "site", "equip", "point"]);
  // commas are taken out of a number only when the whole value is one, in thousands, and something says it is a
  // number: a unit, a decimal part, or (`num`) that the tag holds one already. ids:101,102,103 stays as typed
  function parseValue(text, num = false) {
    let t = text.trim();
    const g = t.match(/^(-?\d{1,3}(?:,\d{3})+)(\.\d+)?\s*([^\s,\d.][^\s,]*)?$/);
    if (g && (num || g[2] || g[3])) t = `${g[1].replaceAll(",", "")}${g[2] || ""} ${g[3] || ""}`.trim();
    if (t === "" || t === "✓") return true;
    const q = t.match(/^"(.*)"$/);
    if (q) return q[1];
    const n = t.match(/^(-?(?:\d+(?:\.\d+)?|\.\d+))\s*([^\s\d.,:-]\S*)?$/);
    if (n) return n[2] ? { val: Number(n[1]), unit: n[2] } : Number(n[1]);
    return t;
  }
  function parseTags(text) {
    const out = {}, words = (text.match(/(?:[^\s"]|"[^"]*")+/g) || []).map((w) => w.replace(/,+$/, "")).filter(Boolean);
    for (let i = 0; i < words.length; i++) {
      const m = words[i].match(/^([A-Za-z_]\w*)(?::(.+))?$/);
      if (!m) throw new Error(`"${words[i]}" isn't a tag: write a name (critical), or name:value (area:1200 ft², floor:"2")`);
      let v = m[2];
      // a number and the unit after it are one value, with or without the space between them
      if (v && /^-?(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?$/.test(v) && /\d/.test(v) && words[i + 1] && isUnit(words[i + 1])) v += " " + words[++i];
      out[m[1]] = v === undefined ? true : parseValue(v);
    }
    return out;
  }
  let unitNames = null, unitsAsked = null;  // GET /records/units, once; asked again if it failed
  const loadUnits = () => (unitsAsked = unitsAsked || api("GET", "/records/units").then(({ data }) => {
    unitNames = new Set([...data, ...data.map((u) => u.toLowerCase()).filter((u) => !/^\w+$/.test(u))]);
  }).catch(() => { unitsAsked = null; }));
  // as the server reads one: by its name, or in any case (Btu/h) where the word can't be a tag's name
  function isUnit(w) {
    if (!unitNames) { loadUnits(); throw new Error("The list of units hasn't loaded yet, so this can't be read: try again in a moment"); }
    return unitNames.has(w) || unitNames.has(w.toLowerCase()) && !/^\w+$/.test(w);
  }
  const tagWords = (tags) => Object.entries(tags).map(([k, v]) => (v === true ? k : `${k} ${typeof v === "string" ? `"${v}"`
    : typeof v === "object" ? `${v.val.toLocaleString("en-US", { maximumFractionDigits: 10 })} ${v.unit}` : v}`)).join(", ");
  // under a form that reads tags from text: what it will save, as it is typed
  function willSave(msg, make) {
    const p = h("p", { class: "small muted", id: "rec-will-save", role: "status" });
    const draw = () => { try { const w = make(); p.textContent = w ? `Will save: ${w}` : ""; } catch (e) { p.textContent = e.message; } };
    msg.before(p);
    msg.closest(".rec-card").addEventListener("input", draw);
    draw();
    if (!unitNames) loadUnits().then(draw);
  }
  const valueText = (v) => (v && v._kind === "marker") ? "✓" : (v && v._kind === "number") ? `${v.val}${v.unit ? " " + v.unit : ""}`
    : typeof v === "string" ? v : show(v);
  const recKind = (r) => (r.site ? "site" : r.equip ? "equip" : r.point ? "point" : "record");
  async function fullRecord(r) {
    const { grid } = await hay("read", { id: "@" + refVal(r.id) });
    return (grid.rows || [])[0] || r;
  }
  function recTools(r) {
    const bar = $("#rec-tools");
    $("#rec-panel").replaceChildren();
    bar.hidden = !isEditor();
    if (!isEditor()) return;
    const k = recKind(r);
    bar.replaceChildren(...[
      h("button", { type: "button", id: "rec-edit", onclick: () => editRecord(r) }, "Edit tags"),
      k !== "point" ? h("button", { type: "button", id: "rec-add-equip", onclick: () => newEquip(r) }, "Add equipment here") : null,
      k === "equip" ? h("button", { type: "button", id: "rec-kind", onclick: async () => {
        const ok = latest("record");
        if (await window.BalerTagging.setKind(refVal(r.id), r.siteRef && refVal(r.siteRef))) afterChange(refVal(r.id), ok);
      } }, "Set kind…") : null,
      k === "equip" ? h("button", { type: "button", id: "rec-add-point", onclick: () => newPoint(r) }, "Add point") : null,
      k === "equip" ? h("button", { type: "button", id: "rec-save-tpl", onclick: () => saveTemplate(r) }, "Save as template") : null,
      k === "equip" && user.role === "admin" ? h("button", { type: "button", id: "rec-computed", title: "a point computed from this equip's points by a one-line expression",
        onclick: () => window.BalerCalcs.simple(r, $("#rec-panel")) }, "New computed point") : null,
      // #533: the record's edits, never its past faults (those are listed above, under "Past faults and repairs")
      h("button", { type: "button", id: "rec-history", title: "who changed this record's tags, and when", onclick: () => recHistory(r) }, "Tag edits"),
      user.role === "admin" ? h("button", { type: "button", class: "danger", onclick: () => deleteRecord(r) }, "Delete")
        : h("span", { class: "small muted" }, `An admin deletes ${k === "equip" ? "equipment and adds computed points" : `a ${k || "record"}`}.`)].filter(Boolean));
  }
  // ------------------------------------------------------------ point writes and schedules (baler.single.writes)
  // Commands go to the controller through Windrow; every one is audited, and a timed one is relinquished
  // (or the schedule put back) when it runs out.
  const plainVal = (t) => { const x = String(t).trim(); return x !== "" && !Number.isNaN(Number(x)) ? Number(x) : x; };
  const shortVal = (v) => (v == null ? "–" : typeof v === "number" ? fmt1(v) : String(v));
  const untilText = (s, z) => (s ? fmtEpoch(s, z) : "permanent: until relinquished");
  async function loadOverrides() {
    const ok = latest("overrides");
    let rows = [];
    try { rows = (await api("GET", "/writes/active")).data || []; } catch { rows = []; }
    if (!ok()) return;
    const box = $("#overrides");
    box.hidden = !rows.length;
    $("#overrides-sum").textContent = `${plural(rows.length, "override")} in force`;
    $("#overrides-list").replaceChildren(
      h("tr", {}, ...["point", "level", "value", "who", "why", "until"].map((x) => h("th", {}, x))),
      ...rows.map((o) => h("tr", {},
        h("td", {}, h("a", { href: "#", onclick: async (e) => {
          e.preventDefault();
          const shown = latest("record");
          const { grid } = await hay("read", { id: "@" + o.point });
          if (!shown()) return;
          const r = (grid.rows || [])[0];
          if (r) selectPoint(r);
        } }, o.dis || o.point)),
        h("td", {}, String(o.level)), h("td", { class: "mono" }, shortVal(o.value)), h("td", {}, o.who || ""),
        h("td", {}, o.reason || ""), h("td", { class: o.overdue ? "warn" : "" },
          untilText(o.expires_at, o.tz) + (o.overdue ? " (overdue: not relinquished yet)" : "")))));
  }
  function ctlCard(title, ...kids) {
    const card = h("div", { class: "card ctl-card" }, h("h3", {}, title), ...kids);
    $("#ctl-panel").replaceChildren(card);
    return card;
  }
  function controls(r) {
    $("#ctl-panel").replaceChildren();
    if (r.point && r.writable) pointControl(r);
    else if (r.equip && r.windrowSite) scheduleControl(r);
    else if (r.site) siteCommands(r);
  }
  const muteText = (a, z) => `period ${(a.value || {}).period} (${(a.value || {}).rule || ""}) until ${fmtEpoch(a.expires_at, z)}`;
  // the write audit has one place, on Alarms; every mention of it links there (from a dialog, in a new tab)
  const writeAuditLink = (tab = true) => h("a", { href: "#alarms/audit", class: "to-write-audit", ...(tab ? { target: "_blank" } : { onclick: openWriteAudit }) }, "write audit");
  async function openWriteAudit() {
    const box = $("#write-audit"), ok = latest("write-audit");
    box.open = true;
    let rows;
    try { ({ data: rows } = await api("GET", "/writes/audit?via=write&limit=200")); } catch (e) { if (ok()) $("#write-audit-list").textContent = e.message; return; }
    if (!ok()) return;
    const t = auditTable(rows, null, true);
    t.id = "write-audit-table";
    $("#write-audit-list").replaceChildren(rows.length ? t : h("p", { class: "muted" }, "No command has been sent and no command switch changed yet."));
    box.scrollIntoView({ block: "start" });
  }
  // a change to a connector's command settings, in words
  function switchChange(a) {
    if (a.action === "enable") return "commands turned on";
    if (a.action === "disable") return "commands turned off";
    const word = { require_reason: "ask for a real reason", high_levels: "levels 1-7", life_safety: "life-safety levels",
      operator_min: "operators' lowest level", operator_max: "operators' highest level" }, say = (v) => (v === true ? "on" : v === false ? "off" : String(v));
    return Object.keys(word).filter((k) => a.value && a.before && a.value[k] !== a.before[k]).map((k) => `${word[k]}: ${say(a.value[k])}`).join(", ") || a.action;
  }
  // when a connector's commands were turned on and off, by whom and why (nothing for an account limited to some sites)
  function switchHistory(st, z) {
    const box = h("div", { class: "ctl-switch" });
    if (st && !Array.isArray(user.sites)) api("GET", `/writes/audit?limit=50&site=${encodeURIComponent(st.site)}`).then(({ data: rows }) => {
      if (rows.length) box.append(h("details", {}, h("summary", {}, `Commands turned on and off (${rows.length})`), h("table", { class: "grid small" },
        h("tr", {}, ...["when", "who", "what", "why"].map((x) => h("th", {}, x))),
        ...rows.map((a) => h("tr", { class: a.ok ? "" : "fails" }, h("td", {}, fmtEpoch(a.ts, z)), h("td", {}, a.who || ""),
          h("td", {}, a.ok ? switchChange(a) : `refused: ${a.error || ""}`), h("td", {}, a.reason || "")))),
        isEditor() ? h("p", {}, "Every command and switch: ", writeAuditLink(false)) : null));
      else box.append(h("p", { class: "small muted" }, "Commands have never been turned on here."));
    }).catch(() => {});
    return box;
  }
  // a site's record: the switch of each connector that carries commands to its equipment, and its history
  async function siteCommands(r) {
    const ok = latest("ctl");
    let got;
    try { got = (await api("GET", "/writes/sites")).data.filter((st) => (st.serves || []).some((x) => x.id === refVal(r.id))); } catch { return; }
    if (P.shown !== r || !ok()) return;
    const state = window.BalerConnect.siteState({ id: refVal(r.id), dis: r.dis }, got, () => siteCommands(r));
    if (!got.length) { ctlCard("Commands to this site's equipment", ...state); return; }
    ctlCard("Commands to this site's equipment", ...state, ...got.flatMap((st) => {
      const z = st.serves.find((x) => x.id === refVal(r.id)).tz;
      return [commandsNote(st, () => siteCommands(r), z), switchHistory(st, z)];
    }).filter(Boolean));
  }
  // `z`: the zone of the times; with `of`, a list over many sites: each row says what it is on, and is in that one's zone
  function auditTable(rows, z, of = false) {
    return h("table", { class: "grid small", id: "ctl-audit" },
      h("tr", {}, ...["when", "who", "from", ...(of ? ["on"] : []), "what", "level", "value", "why", "result"].map((x) => h("th", {}, x))),
      ...rows.map((a) => h("tr", { class: a.ok ? "" : "fails" },
        h("td", {}, fmtEpoch(a.ts, of ? a.tz : z)), h("td", {}, a.who || ""),
        h("td", { class: "small" }, [a.ip, a.via === "haystack" ? "Haystack" : a.via === "mute" ? "" : a.via ? "UI" : ""].filter(Boolean).join(" · ")),
        of ? h("td", {}, a.dis || a.target || "") : null,
        h("td", {}, (a.target || "").startsWith("site:") && a.ok ? switchChange(a) : a.action),
        h("td", {}, a.level == null ? "" : String(a.level)), h("td", { class: "mono" }, a.via === "mute" ? muteText(a, of ? a.tz : z)
          : /^(site|route):/.test(a.target || "") ? "" : a.value && typeof a.value === "object" ? "schedule" : a.value == null ? "relinquish" : shortVal(a.value)),
        h("td", {}, a.reason || ""),
        h("td", {}, a.ok ? (a.result && "present_value" in a.result ? `controller reads ${shortVal(a.result.present_value)}` : "ok")
          : `failed: ${a.error || ""}`))));
  }
  // the customer's sites a command switch affects, all of them by name; the connector's own id only when there is none
  function switchSites(st) {
    const names = (st.serves || []).map((x) => x.dis), n = st.unplaced || 0;
    if (n || !names.length) names.push((n ? plural(n, "piece", "pieces") + " of equipment" : "equipment") + ` on no site yet (connector "${st.site}")`);
    return names.length < 2 ? names[0] : names.slice(0, -1).join(", ") + " and " + names[names.length - 1];
  }
  // whether commands are on for a Windrow site, and an admin's switch for it
  function commandsNote(st, reload, z) {
    if (!st) return null;
    const where = switchSites(st);
    if (st.hard_off) return h("p", { class: "small warn", id: "ctl-off" }, "Commands are switched off on this server (BALER_WRITES=off).");
    const flip = (on) => async () => {
      // turning commands off also ends receiving controllers' alarms through this server's own connector: say whose
      let recv = [], own = true;
      if (!on) try {
        own = (await api("GET", "/connectors")).data.settings.site === st.site;
        if (own) recv = (await wr("GET", "connections")).data.filter((c) => c.forward_alarms);
      } catch { recv = []; }
      const got = await uiDialog({ title: `${on ? "Turn on" : "Turn off"} commands for ${where}`,
        text: on ? [`Operators and admins will be able to command the points and schedules this connector reaches: ${where}. Receiving controllers' alarms isn't started again by this. Why? `, "It goes in the ", writeAuditLink(), "."]
          : [`Nothing new can be commanded at ${where}; what is held can still be relinquished or put back. ` + (recv.length
            ? `This server also stops receiving alarms from ${recv.map((c) => c.topic_prefix.split("/").pop()).join(", ")}, and turning commands on again doesn't start that again. `
            : own ? "" : "This server doesn't run this connector: if it receives controllers' alarms, turn that off where it runs. ") + "Why? ", "It goes in the ", writeAuditLink(), "."],
        ok: on ? "Turn on" : "Turn off", danger: !on, fields: [{ name: "reason", label: "Reason", value: "" }] });
      if (!got) return;
      changing("ctl");
      try {
        const { data } = await api("POST", "/writes/sites", { site: st.site, enabled: on, reason: got.reason });
        if (!on && data.alarms_pending !== false) notify("Commands are off. " + data.alarms);
        reload();
      }
      catch (e) { notify(e.message); }
    };
    if (!st.enabled) {
      return h("p", { class: "small warn", id: "ctl-off" }, `Commands are off for ${where}. `,
        user.role === "admin" ? h("button", { type: "button", id: "ctl-enable", onclick: flip(true) }, `Turn on commands for ${where}`)
          : "An admin can turn them on.");
    }
    // QA writes 6: a site can ask its people for a real reason (a few words), not "x"
    const reasonRule = async () => {
      const on = !st.require_reason;
      const got = await uiDialog({ title: on ? `Ask for a real reason at ${where}` : `Stop asking for a real reason at ${where}`,
        text: on ? ["Commands from the UI will need a few words on what and why (at least 10 characters). Haystack pointWrite is recorded with its key and address instead. Why? It goes in the ", writeAuditLink(), "."]
          : ["Any reason will do again. Why? It goes in the ", writeAuditLink(), "."],
        ok: on ? "Ask for it" : "Stop asking", fields: [{ name: "reason", label: "Reason", value: "" }] });
      if (!got) return;
      changing("ctl");
      try { await api("POST", "/writes/sites", { site: st.site, require_reason: on, reason: got.reason }); reload(); }
      catch (e) { notify(e.message); }
    };
    const rule = st.require_reason ? " A real reason is asked for here." : "";
    return user.role === "admin" ? h("p", { class: "small muted", id: "ctl-on" }, `Commands are on for ${where}` +
      (st.changed_by ? ` (${st.changed_by}, ${fmtEpoch(st.changed_at, z)}: ${st.reason || ""})` : "") + "." + rule + " ",
    h("button", { type: "button", id: "ctl-disable", onclick: flip(false) }, "Turn off"), " ",
    h("button", { type: "button", id: "ctl-reason-rule", onclick: reasonRule },
      st.require_reason ? "Stop asking for a real reason" : "Ask for a real reason"))
      : rule ? h("p", { class: "small muted", id: "ctl-on" }, rule.trim()) : null;
  }
  async function pointControl(r) {
    const id = refVal(r.id);
    const msg = h("span", { class: "small", id: "ctl-msg" });
    const card = ctlCard("Command", h("p", { class: "muted small" }, "Loading the priority array…"));
    const ok = latest("ctl");
    let st, audit;
    try {
      [st, audit] = (await Promise.all([api("GET", "/writes?point=" + encodeURIComponent(id)),
        api("GET", `/writes/audit?limit=50&point=${encodeURIComponent(id)}`)])).map((x) => x.data);
    } catch (e) { if (ok()) card.replaceChildren(h("h3", {}, "Command"), h("p", { class: "small" }, e.message)); return; }
    if (P.shown !== r || !ok()) return;
    const routed = st.route && !st.route.error;
    const lim = st.limits || {};
    const unit = lim.unit ? " " + lim.unit : "";
    const meaning = (lv) => (st.meanings || {})[lv] || "";
    const valText = (v) => (lim.states && Number.isInteger(v) && lim.states[v - 1] ? lim.states[v - 1] : shortVal(v));
    const ours = new Set(st.levels.map((l) => l.level));
    // what commands it now, from the controller's own array (Windrow reports it with readings)
    const c = st.controller;
    const now = [`Now: ${st.curVal == null ? "no reading yet" : valText(st.curVal) + unit}`];
    const lastWrite = Math.max(0, ...audit.filter((a) => a.ok && a.action !== "refused" && a.via !== "mute").map((a) => a.ts));
    const ago = (t) => { const x = Date.now() / 1000 - t; return x < 90 ? `${Math.round(x)} s` : x < 5400 ? `${Math.round(x / 60)} min` : `${(x / 3600).toFixed(1)} h`; };
    if (c && c.ts >= lastWrite) {
      now.push(c.active ? `, commanded by level ${c.active} (${meaning(c.active)})` : ", from the relinquish default (no level held)");
      now.push(` — the controller's array, reported ${ago(c.ts)} ago`);
    } else if (st.levels.length) {
      now.push(`, Baler holds level ${st.levels[0].level}` + (c ? "; the controller hasn't reported its array since Baler's last command" : ""));
    } else if (c) now.push("; the controller hasn't reported its array since Baler's last command");
    const theirs = c ? Object.keys(c.levels).map(Number).filter((lv) => !ours.has(lv)) : [];
    const warnings = [
      ...theirs.map((lv) => `Level ${lv} (${meaning(lv)}) is held on the controller by something other than Baler: Baler can't end it, and it wins over any higher-numbered level.`),
      ...st.levels.filter((l) => l.overdue).map((l) => `Level ${l.level} ran out at ${fmtEpoch(l.expires_at, st.tz)} but isn't relinquished yet: Baler retries every 15 s.`),
      ...st.levels.filter((l) => l.expires_at == null).map((l) => `Level ${l.level} is permanent: it stays until someone relinquishes it.`),
    ];
    const lv = h("table", { class: "grid", id: "ctl-levels" },
      h("tr", {}, ...["level", "value", "who", "why", "until", ""].map((x) => h("th", {}, x))),
      ...st.levels.map((l) => h("tr", { class: "lvl-" + l.level + (l.overdue ? " fails" : "") },
        h("td", { title: meaning(l.level) }, `${l.level} · ${meaning(l.level)}`), h("td", { class: "mono" }, valText(l.value) + unit),
        h("td", {}, l.who || ""), h("td", {}, l.reason || ""), h("td", {}, untilText(l.expires_at, st.tz) + (l.overdue ? " (overdue)" : "")),
        h("td", {}, isEditor() && routed && l.level !== 17 && (st.allowed_levels.includes(l.level) || !(st.site || {}).enabled)
          ? h("button", { type: "button", class: "relinquish",
            onclick: () => send({ action: "relinquish", level: l.level }, "Relinquish level " + l.level) }, "Relinquish") : ""))));
    if (!st.levels.length) lv.append(h("tr", {}, h("td", { colspan: 6, class: "muted" }, "Nothing commanded from Baler.")));
    async function send(body, title, confirmed = false) {
      let reason = body.reason;
      if (reason == null) {
        const got = await uiDialog({ title, text: ["Why? It goes in the ", writeAuditLink(), "."], ok: "Relinquish",
          fields: [{ name: "reason", label: "Reason", value: "" }] });
        if (!got) return;
        reason = got.reason;
      }
      msg.textContent = "Sending to the controller…";
      changing("ctl"); changing("overrides");
      try {
        const { data: out } = await api("POST", "/writes", { point: id, ...body, reason, confirm: confirmed || undefined });
        msg.textContent = body.value == null
          ? `Relinquished level ${body.level}. Read back straight after: ${shortVal(out.present_value)}; the next poll shows where it settles.`
          : `Done: the controller reads ${valText(out.present_value)}${unit}.`;
        loadOverrides();
        pointControl(r).then(() => { const m = $("#ctl-msg"); if (m) m.textContent = msg.textContent; });
      } catch (e) {
        if (e.data && e.data.needs_confirm && !confirmed) {
          msg.textContent = "";
          if (await askConfirm(`${e.message}. Send it anyway?`, "Confirm and send")) return send({ ...body, reason }, title, true);
          return;
        }
        msg.textContent = e.message;
      }
    }
    const levels = st.allowed_levels || [];
    const levelSel = h("select", { name: "level", style: "max-width:16em" }, ...levels.map((x) => h("option", { value: x, selected: x === 8 }, `${x} · ${meaning(x)}`)));
    const valueIn = lim.states ? h("select", { name: "value" }, ...lim.states.map((x) => h("option", { value: x }, x)))
      : lim.kind === "Bool" ? h("select", { name: "value" }, h("option", { value: "active" }, "active (on)"), h("option", { value: "inactive" }, "inactive (off)"))
      : h("input", { name: "value", type: "number", step: "any", min: lim.min ?? "", max: lim.max ?? "", required: true, style: "width:6em",
        placeholder: st.curVal == null ? "" : String(st.curVal) });
    const f = h("form", { id: "ctl-write", class: "row wrap" },
      h("label", {}, "Value ", valueIn, unit ? h("span", { class: "small" }, unit) : ""),
      h("label", {}, "Level ", levelSel),
      h("label", {}, "For ", h("input", { name: "minutes", type: "number", min: 1, max: 10080, value: st.default_minutes || 60, style: "width:5em" }), " min"),
      user.role === "admin" ? h("label", { class: "small", title: "an override that never ends: it stays until someone relinquishes it" },
        h("input", { type: "checkbox", name: "permanent", onchange: (e) => { f.minutes.disabled = e.target.checked; } }), " permanent") : null,
      h("label", {}, "Why ", h("input", { name: "reason", required: true, size: 24, placeholder: "tenant complaint, test…" })),
      h("button", { type: "submit" }, "Write"));
    f.onsubmit = (e) => {
      e.preventDefault();
      const minutes = f.minutes.value.trim();
      const permanent = !!(f.permanent && f.permanent.checked);
      send({ value: plainVal(f.value.value), level: Number(f.level.value), reason: f.reason.value.trim(),
             ...(permanent ? { permanent: true } : minutes ? { minutes: Number(minutes) } : {}) }, "Write");
    };
    const hint = [lim.min != null || lim.max != null ? `range ${lim.min ?? ""}–${lim.max ?? ""}${unit}` : "",
      levels.length ? `your levels: ${levels[0]}–${levels[levels.length - 1]}` : "",
      `no duration: ${st.default_minutes || 60} min`]
      .filter(Boolean).join(" · ");
    card.replaceChildren(...[h("h3", {}, "Command"),
      h("p", { class: "small muted" }, routed
        ? `Through the BACnet driver (connector "${st.route.site}", instance ${st.route.instance}). A timed write is relinquished when it runs out; level 8 is the manual operator's.`
        : `Not reachable for commands: ${(st.route && st.route.error) || "no route"}.`),
      routed ? commandsNote(st.site, () => pointControl(r), st.tz) : null,
      routed ? switchHistory(st.site, st.tz) : null,
      h("p", { id: "ctl-now" }, now.join("")),
      ...warnings.map((w) => h("p", { class: "small warn ctl-warn" }, w)),
      lv,
      isEditor() && routed && levels.length ? f : null,
      isEditor() && routed && levels.length && hint ? h("p", { class: "small muted" }, hint) : null,
      msg,
      routed ? defaultControl(r, st, valText, unit) : null,
      h("details", {}, h("summary", {}, `Audit (${audit.length})`), auditTable(audit, st.tz))].filter((x) => x != null && x !== false));
  }
  // The relinquish default: the value when no level is held. Not a priority level: an admin changes it
  // on its own, untimed, and the audit keeps what it replaced so it can be put back.
  function defaultControl(r, st, valText, unit) {
    const d = st.default;
    const out = h("details", { id: "ctl-default" }, h("summary", {}, "Relinquish default" +
      (d ? `: ${valText(d.value)}${unit} (set by ${d.who}, ${fmtEpoch(d.ts, st.tz)})` : "")),
    h("p", { class: "small muted" }, "The value the controller uses when no level is held. Changing it is permanent until changed again; " +
      "it isn't an override and nothing ends it."));
    const say = h("span", { class: "small", id: "ctl-default-msg" });
    async function set(value, reason) {
      say.textContent = "Sending to the controller…";
      changing("ctl");
      try {
        const { data: got } = await api("POST", "/writes/default", { point: refVal(r.id), value, reason });
        say.textContent = `Relinquish default now ${valText(got.default)}${unit}` +
          (got.previous != null ? ` (was ${valText(got.previous)}${unit})` : " (the controller didn't say what it was)") + ".";
        pointControl(r).then(() => { const m = $("#ctl-default-msg"); if (m) { m.textContent = say.textContent; m.closest("details").open = true; } });
      } catch (e) { say.textContent = e.message; }
    }
    if (d && d.previous != null) out.append(h("p", { class: "small" }, `Before that it was ${valText(d.previous)}${unit}. `,
      st.can_set_default ? h("button", { type: "button", id: "ctl-default-back", onclick: async () => {
        const got = await uiDialog({ title: "Put back the relinquish default", text: `Set it back to ${valText(d.previous)}${unit}?`,
          ok: "Put back", fields: [{ name: "reason", label: "Reason", value: "put back" }] });
        if (got) set(d.previous, got.reason);
      } }, `Put back ${valText(d.previous)}${unit}`) : ""));
    if (st.can_set_default) {
      const lim = st.limits || {};
      const v = lim.states ? h("select", { name: "value" }, ...lim.states.map((x) => h("option", { value: x }, x)))
        : lim.kind === "Bool" ? h("select", { name: "value" }, h("option", { value: "active" }, "active (on)"), h("option", { value: "inactive" }, "inactive (off)"))
        : h("input", { name: "value", type: "number", step: "any", min: lim.min ?? "", max: lim.max ?? "", required: true, style: "width:6em" });
      const f = h("form", { id: "ctl-default-form", class: "row wrap" }, h("label", {}, "New default ", v, unit ? h("span", { class: "small" }, unit) : ""),
        h("label", {}, "Why ", h("input", { name: "reason", required: true, size: 24 })), h("button", { type: "submit" }, "Change default"));
      f.onsubmit = (e) => { e.preventDefault(); set(plainVal(f.value.value), f.reason.value.trim()); };
      out.append(f);
    } else {  // the reason it can't be changed is the one that holds: the role, else the switch
      const s = st.site || {};
      out.append(h("p", { class: "small muted", id: "ctl-default-why" }, user.role !== "admin" ? "Only an admin can change it."
        : s.hard_off ? "It can't be changed: commands are switched off on this server."
        : `It can't be changed while commands are off for ${switchSites(s)}: turn them on above.`));
    }
    out.append(say);
    return out;
  }
  const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
  const dayText = (entries) => (entries || []).map((e) => `${String(e.time).slice(0, 5)} ${e.value}`).join(", ");
  function parseDay(text) {
    const out = [];
    for (const part of text.split(",").map((x) => x.trim()).filter(Boolean)) {
      const m = part.match(/^(\d{1,2}):(\d{2})\s+(.+)$/);
      if (!m) throw new Error(`"${part}": write each change as HH:MM value, e.g. 07:00 active`);
      out.push({ time: `${m[1].padStart(2, "0")}:${m[2]}:00`, value: plainVal(m[3]) });
    }
    return out;
  }
  async function scheduleControl(r) {
    const id = refVal(r.id);
    const card = ctlCard("Schedules", h("p", { class: "small muted" },
      `On the controller, through the BACnet driver ${r.windrowSite} / ${r.windrowInstance || ""}. `),
    h("button", { type: "button", id: "sched-load", onclick: () => load() }, "Read schedules"));
    async function load(note) {
      card.replaceChildren(h("h3", {}, "Schedules"), h("p", { class: "muted small" }, "Reading the controller…"));
      const ok = latest("ctl");
      let got;
      try { got = (await api("GET", "/schedules?equip=" + encodeURIComponent(id))).data; }
      catch (e) { if (ok()) card.replaceChildren(h("h3", {}, "Schedules"), h("p", { class: "small" }, e.message)); return; }
      if (P.shown !== r || !ok()) return;
      const kids = [h("h3", {}, "Schedules")];
      if (note) kids.push(h("p", { class: "small", id: "sched-msg", "data-done": "1" }, note));
      const cn = commandsNote(got.commands, () => load(), got.tz);
      if (cn) kids.push(cn);
      const editable = isEditor() && got.commands && got.commands.enabled;
      for (const s of got.schedules || []) kids.push(scheduleForm(s, load, editable));
      if (!(got.schedules || []).length) kids.push(h("p", { class: "muted" }, "The controller has no schedule objects."));
      const writes = got.writes || [];
      kids.push(h("h4", {}, "Changes from Baler"), writes.length ? h("table", { class: "grid small", id: "sched-writes" },
        h("tr", {}, ...["when", "object", "who", "why", "put back", "state", ""].map((x) => h("th", {}, x))),
        ...writes.map((w) => h("tr", {}, h("td", {}, fmtEpoch(w.written_at, got.tz)), h("td", {}, w.object), h("td", {}, w.who || ""),
          h("td", {}, w.reason || ""), h("td", {}, w.revert_at ? fmtEpoch(w.revert_at, got.tz) : "kept"),
          h("td", { title: w.note || "" }, w.state + (w.note ? ` (${w.note})` : "")),
          h("td", {}, isEditor() && w.state === "active" ? h("button", { type: "button", class: "sched-revert", onclick: async () => {
            changing("ctl");
            try { await api("POST", "/schedules/revert", { id: w.id }); load(`Put back ${w.object}.`); }
            catch (e) { notify(e.message); }
          } }, "Put back") : ""))))
        : h("p", { class: "muted small" }, "None."));
      card.replaceChildren(...kids);
    }
    function scheduleForm(s, reload, editable) {
      const weekly = s.weekly || {};
      const msg = h("span", { class: "small" });
      const rows = DAYS.map((d) => h("tr", {}, h("td", {}, d[0].toUpperCase() + d.slice(1, 3)),
        h("td", {}, editable ? h("input", { name: d, value: dayText(weekly[d]), size: 40, "aria-label": d })
          : h("span", { class: "mono" }, dayText(weekly[d]) || "–"))));
      const f = h("form", { class: "sched-form", "data-object": s.object },
        h("h4", {}, `${s.object}${s.default != null ? ` · default ${shortVal(s.default)}` : ""}`),
        h("table", { class: "grid small" }, ...rows),
        (s.exceptions || []).length ? h("p", { class: "small muted" },
          `${plural(s.exceptions.length, "exception")} (holidays, special days) on the controller: left as they are.`) : null);
      if (editable) {
        f.append(h("div", { class: "row wrap" },
          h("label", {}, "Put back after ", h("input", { name: "minutes", type: "number", min: 1, max: 44640, value: 1440, style: "width:6em" }),
            " min (blank keeps it)"),
          h("label", {}, "Why ", h("input", { name: "reason", required: true, size: 24 })),
          h("button", { type: "submit" }, "Save to controller"), msg));
        f.onsubmit = async (e) => {
          e.preventDefault();
          try {
            const wk = {};
            for (const d of DAYS) wk[d] = parseDay(f[d].value);
            msg.textContent = "Writing to the controller…";
            const m = f.minutes.value.trim();
            await api("POST", "/schedules", { equip: id, object: s.object, weekly: wk, minutes: m ? Number(m) : null, reason: f.reason.value.trim() });
            reload(`Saved ${s.object}; the controller now holds it.`);
          } catch (err) { msg.textContent = err.message; }
        };
      }
      return f;
    }
  }
  function panel(title, ...kids) {
    const msg = h("span", { class: "small", id: "rec-msg" });
    const card = h("div", { class: "card rec-card" }, h("h3", {}, title), ...kids, msg);
    $("#rec-panel").replaceChildren(card);
    return msg;
  }
  // reload the tree and show the changed record (none: it was deleted); callers then say what happened
  // after a change made from the record pane: the tree again, and the record re-read and shown, but only if the
  // user hasn't selected another record since the change was started (`ok` from latest("record") taken then).
  // Otherwise the pane would switch back to the edited record, and the next edit or delete would land on it.
  async function afterChange(id, ok) {
    await loadTree();
    if (!ok()) return false;
    if (!id) return true;
    try {
      const { grid } = await hay("read", { id: "@" + id });
      if (!ok()) return false;
      const r = (grid.rows || [])[0];
      if (r) showTags(r);
    } catch { /* not readable: leave the pane */ }
    return true;
  }
  // what a change from the record pane says: in the pane if it still shows that record, else as a notice
  const said = (drawn, title, text) => { if (drawn) panel(title).textContent = text; else notify(text, "done"); };
  const refOf = (uri) => uri.replace(/[^A-Za-z0-9_:\-.]/g, (c) => "~" + c.charCodeAt(0).toString(16).toUpperCase().padStart(2, "0"));
  async function editRecord(r0) {
    const shown = latest("record");
    const r = await fullRecord(r0);
    if (!shown()) return;
    const rows = [];
    // #532: a unit's location, make, model and serial number as fields of their own (text tags; the tagging file's columns)
    const facts = r.equip ? UNIT_FACTS.map(([tag, label]) => h("label", {}, `${label} `, h("input", { "data-fact": tag, value: typeof r[tag] === "string" ? r[tag] : "",
      "data-orig": typeof r[tag] === "string" ? r[tag] : "", size: 40, maxlength: 1000 }))) : [];
    const factTags = new Set(facts.length ? UNIT_FACTS.map(([t]) => t).filter((t) => r[t] == null || typeof r[t] === "string") : []);
    // #408: the room a unit serves, from a fixed list (GET /records/clinical), stored as its clinical tag
    let rooms = null;
    if (r.equip) {
      try { rooms = (await api("GET", `/records/clinical?${new URLSearchParams({ id: "@" + refVal(r.id) })}`)).data; } catch { rooms = null; }
      if (!shown()) return;
    }
    const room = rooms ? h("select", { id: "rec-room", "data-orig": rooms.room_type },
      (rooms.room_types.includes(rooms.room_type) ? rooms.room_types : [rooms.room_type, ...rooms.room_types]).map((x) =>
        h("option", { value: x, selected: x === rooms.room_type }, x))) : null;
    if (room) factTags.add("clinical");
    const keys = Object.keys(r).filter((k) => !RESERVED.has(k) && !factTags.has(k)).sort();
    const name = h("input", { name: "dis", value: r.dis || "", size: 40 });
    const tbody = h("tbody", {}, keys.map((k) => {
      const inp = h("input", { value: valueText(r[k]), "data-tag": k, "data-orig": valueText(r[k]), "data-str": typeof r[k] === "string" ? "1" : "", "data-num": typeof r[k] === "number" || (r[k] && r[k]._kind === "number") ? "1" : "" });
      const tr = h("tr", {}, h("td", {}, k), h("td", {}, inp),
        h("td", {}, h("button", { type: "button", title: "remove tag", onclick: () => { tr.classList.toggle("removed"); tr.dispatchEvent(new Event("input", { bubbles: true })); } }, "×")));
      rows.push(tr);
      return tr;
    }));
    const add = h("input", { id: "rec-add-tags", placeholder: 'add tags: critical floor:"2" area:1200 ft²', size: 40 });
    const save = h("button", { type: "button", class: "primary", id: "rec-save" }, "Save");
    const msg = panel(`Edit ${recKind(r)}`, h("label", {}, "Name ", name),
      facts.length ? h("div", { class: "unit-facts" }, ...facts) : null,
      room ? h("label", {}, "Room served ", room, h("span", { class: "small muted" }, " energy and setback advice is withheld on a unit that serves a clinical room")) : null,
      h("table", { class: "grid small" }, tbody), h("div", { class: "row" }, add), h("div", { class: "row" }, save, " "));
    const edits = () => {
      const set = {}, remove = [];
      for (const tr of rows) {
        const inp = tr.querySelector("input");
        if (tr.classList.contains("removed")) remove.push(inp.dataset.tag);
        else if (inp.value !== inp.dataset.orig) set[inp.dataset.tag] = inp.dataset.str ? inp.value : parseValue(inp.value, !!inp.dataset.num);
      }
      for (const lab of facts) {
        const inp = lab.querySelector("input"), v = inp.value.trim();
        if (v === inp.dataset.orig) continue;
        if (v) set[inp.dataset.fact] = v; else remove.push(inp.dataset.fact);
      }
      if (room && room.value !== room.dataset.orig) {
        if (room.value === rooms.room_types[0]) remove.push("clinical"); else set.clinical = room.value;
      }
      return { set: Object.assign(set, parseTags(add.value)), remove };
    };
    willSave(msg, () => { const { set, remove } = edits(); return [tagWords(set), ...remove.map((x) => `without ${x}`)].filter(Boolean).join(", "); });
    save.addEventListener("click", async () => {
      let set, remove;
      try { ({ set, remove } = edits()); } catch (e) { msg.textContent = e.message; return; }
      const body = { id: "@" + refVal(r.id) };
      if (name.value.trim() !== (r.dis || "")) body.dis = name.value.trim();
      if (Object.keys(set).length) body.set = set;
      if (remove.length) body.remove = remove;
      if (Object.keys(body).length === 1) { msg.textContent = "nothing changed"; return; }
      const ok = latest("record");
      try {
        await api("PATCH", "/records", body);
        said(await afterChange(refVal(r.id), ok), "Saved", `saved: ${[body.dis ? "name" : null, ...Object.keys(set), ...remove.map((x) => "−" + x)].filter(Boolean).join(", ")}`);
      } catch (e) { msg.textContent = e.message; }
    });
  }
  let templateCache = null;
  async function newEquip(parent) {
    const shown = latest("record");
    templateCache = (await api("GET", "/records/templates")).data;
    if (!shown()) return;
    const tpl = h("select", { id: "rec-tpl" }, h("option", { value: "" }, "Blank equip"),
      templateCache.map((t) => h("option", { value: t.id }, `${t.name} (${t.points.length} points)${t.builtin ? "" : " · saved"}`)));
    const name = h("input", { id: "rec-equip-name", placeholder: "e.g. AHU-5", size: 24 });
    const tags = h("input", { id: "rec-equip-tags", placeholder: "blank equip: tags, e.g. ahu", size: 30 });
    const go = h("button", { type: "button", class: "primary", id: "rec-equip-create" }, "Create");
    // a parent with no time zone of its own: the server's (BALER_TZ), as creating it uses
    const zone = parent.tz ? `${parent.tz}, from ${dis(parent)}` : `${(await hay("about").catch(() => ({ grid: {} }))).grid.rows?.[0]?.tz || "the server's"}, as ${dis(parent)} has none`;
    const on = parent.site ? "" : parent.siteRef ? `, on site ${parent.siteRef.dis || (await readAll(`id==@${refVal(parent.siteRef)}`).catch(() => ({ rows: [] }))).rows.map(dis)[0] || refVal(parent.siteRef)}` : ", on no site";
    if (!shown()) return;
    const msg = panel(`New equipment ${parent.site ? "on site" : "under"} ${dis(parent)}${on}`, h("label", {}, "Template ", tpl), h("label", {}, "Name ", name),
      h("label", {}, "Tags ", tags), h("div", { class: "row" }, go, " "));
    willSave(msg, () => {
      const t = templateCache.find((x) => x.id === tpl.value);
      if (!t) return tagWords(parseTags(tags.value));
      return `${tagWords(t.equip) || "no tags"}; time zone ${zone}; ${plural(t.points.length, "point")}: ${t.points.map((x) => x.dis).join(", ")}`;
    });
    go.addEventListener("click", async () => {
      if (!name.value.trim()) { msg.textContent = "name it first"; return; }
      const ok = latest("record");
      try {
        const { data } = tpl.value
          ? await api("POST", "/records/from-template", { template: tpl.value, site: "@" + refVal(parent.id), dis: name.value.trim() })
          : await api("POST", "/records", { kind: "equip", key: `hand/${refVal(parent.id).replace(/[^A-Za-z0-9]+/g, "-")}/${name.value.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-")}`,
            dis: name.value.trim(), parent: "@" + refVal(parent.id), tags: parseTags(tags.value) });
        said(await afterChange(refOf(data.id), ok), "Created", `created ${name.value.trim()}${data.points ? ` with ${data.points.length} points` : ""}`);
      } catch (e) { msg.textContent = e.message; }
    });
  }
  async function newPoint(equip) {
    const name = h("input", { id: "rec-point-name", placeholder: "e.g. Mixed Air Temp", size: 24 });
    const tags = h("input", { id: "rec-point-tags", placeholder: "mixed air temp sensor", size: 30 });
    const kind = h("select", { id: "rec-point-kind" }, ["Number", "Bool", "Str"].map((k) => h("option", {}, k)));
    const unit = h("input", { id: "rec-point-unit", placeholder: "°F", size: 6 });
    const go = h("button", { type: "button", class: "primary", id: "rec-point-create" }, "Create");
    const msg = panel(`New point on ${dis(equip)}`, h("label", {}, "Name ", name), h("label", {}, "Tags ", tags),
      h("label", {}, "Kind ", kind), h("label", {}, "Unit ", unit), h("div", { class: "row" }, go, " "));
    const make = () => ({ ...parseTags(tags.value), kind: kind.value, ...(unit.value.trim() ? { unit: unit.value.trim() } : {}) });
    willSave(msg, () => tagWords(make()));
    go.addEventListener("click", async () => {
      if (!name.value.trim()) { msg.textContent = "name it first"; return; }
      const ok = latest("record");
      try {
        const t = make();
        await api("POST", "/records", { kind: "point", dis: `${dis(equip)} ${name.value.trim()}`, equip: "@" + refVal(equip.id), tags: t,
          key: `hand/${refVal(equip.id).replace(/[^A-Za-z0-9]+/g, "-")}/${name.value.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-")}` });
        said(await afterChange(refVal(equip.id), ok), "Created", `created point ${name.value.trim()}`);
      } catch (e) { msg.textContent = e.message; }
    });
  }
  async function saveTemplate(equip) {
    const name = h("input", { id: "rec-tpl-name", value: `${dis(equip)} template`, size: 30 });
    const go = h("button", { type: "button", class: "primary", id: "rec-tpl-save" }, "Save template");
    const msg = panel("Save as template", h("p", { class: "muted small" }, "Copies this equip's tags and its points' names and tags, to stamp more like it. Its site, time zone, controller address and device identity stay with it."),
      h("label", {}, "Name ", name), h("div", { class: "row" }, go, " "));
    go.addEventListener("click", async () => {
      try {
        const { data } = await api("POST", "/records/templates", { from: "@" + refVal(equip.id), name: name.value.trim() });
        msg.textContent = `saved "${data.name}" with ${data.points.length} points`;
      } catch (e) { msg.textContent = e.message; }
    });
  }
  async function recHistory(r) {
    const shown = latest("record");
    const { data } = await api("GET", `/records/edits?id=${encodeURIComponent("@" + refVal(r.id))}`);
    if (!shown()) return;
    panel(`Tag edits to ${dis(r)}`, data.length ? h("table", { class: "grid small", id: "rec-history-table" }, h("tbody", {}, data.map((e) =>
      h("tr", {}, h("td", {}, fmtEpoch(e.ts, e.tz)), h("td", {}, e.action), h("td", {}, e.by || ""),
        h("td", { class: "mono" }, JSON.stringify(e.detail)))))) : h("p", { class: "muted small" }, "No edits yet."));
  }
  async function deleteRecord(r) {
    const id = encodeURIComponent("@" + refVal(r.id));
    const under = (await api("DELETE", `/records?id=${id}&dry=1`)).data.children;
    const what = under ? ` and the ${plural(under, "record")} under it` : "";
    if (!(await askConfirm(`Delete ${recKind(r)} "${dis(r)}"${what}? History rows stay stored; every link to ${under ? "them" : "it"} goes.`, "Delete"))) return;
    const ok = latest("record");
    try {
      await api("DELETE", `/records?id=${id}${under ? "&cascade=1" : ""}`);
      if (ok()) { $("#point-title").textContent = ""; $("#tags").replaceChildren(); $("#rec-tools").hidden = true; }
      said(await afterChange("", ok), "Deleted", `deleted ${dis(r)}`);
    } catch (e) { if (ok()) panel("Delete failed").textContent = e.message; else notify(e.message); }
  }
  $("#rec-new-site").addEventListener("click", () => {
    const name = h("input", { id: "rec-site-name", placeholder: "e.g. Riverside Annex", size: 30 });
    const tz = h("input", { id: "rec-site-tz", value: "New_York", size: 14 });
    const tags = h("input", { id: "rec-site-tags", placeholder: "geoCity:Boston geoState:MA", size: 30 });
    const area = h("input", { id: "rec-site-area", type: "number", min: 0, step: "any", placeholder: "20000", style: "width:8em" });
    const areaUnit = h("select", { id: "rec-site-area-unit", "aria-label": "area unit" }, h("option", {}, "ft²"), h("option", {}, "m²"));
    const go = h("button", { type: "button", class: "primary", id: "rec-site-create" }, "Create site");
    const country = h("input", { id: "rec-site-country", placeholder: "US", size: 6, title: "sets the base degree days are counted from" });
    const lat = h("input", { id: "rec-site-lat", type: "number", step: "any", min: -90, max: 90, placeholder: "42.36", style: "width:7em" });
    const lon = h("input", { id: "rec-site-lon", type: "number", step: "any", min: -180, max: 180, placeholder: "-71.06", style: "width:7em" });
    const wx = h("select", { id: "rec-site-weather" }, h("option", { value: "" }, "none for now"), h("option", { value: "open-meteo" }, "Open-Meteo, for these coordinates"));
    const admin = user.role === "admin";
    if (!admin) { wx.disabled = lat.disabled = lon.disabled = true; }
    const lost = h("p", { class: "small muted", id: "rec-site-loses" });
    const hint = () => { lost.textContent = (wx.value ? "Weather here is estimated by a model for the coordinates, not measured." : `${admin ? "" : "An admin sets a site's weather, on the site's page. "}Without weather the site has no degree days, no energy baseline that allows for the weather, and no KPIs per degree day.`); };
    wx.addEventListener("change", hint); hint();
    // coordinates given are for the weather, unless "none" is then picked by hand
    for (const x of [lat, lon]) x.addEventListener("change", () => { if (lat.value && lon.value) { wx.value = "open-meteo"; hint(); } });
    const msg = panel("New site", h("label", {}, "Name ", name), h("label", {}, "Time zone ", tz), h("label", {}, "Country ", country),
      h("label", {}, "Latitude, longitude ", h("span", { style: "display:flex;gap:.3em" }, lat, lon)), h("label", {}, "Weather ", wx), lost,
      h("label", {}, "Floor area ", h("span", { style: "display:flex;gap:.3em" }, area, areaUnit)), h("label", {}, "Other tags ", tags), h("div", { class: "row" }, go, " "));
    const make = () => ({ ...parseTags(tags.value), ...(area.value ? { area: { val: Number(area.value), unit: areaUnit.value } } : {}), ...(country.value.trim() ? { geoCountry: country.value.trim() } : {}), tz: tz.value.trim() || "UTC" });
    willSave(msg, () => tagWords(make()));
    go.addEventListener("click", async () => {
      if (!name.value.trim()) { msg.textContent = "name it first"; return; }
      if (wx.value && (lat.value === "" || lon.value === "")) { msg.textContent = 'give the latitude and longitude its weather is read for, or choose "none for now"'; return; }
      const ok = latest("record");
      try {
        const { data } = await api("POST", "/records", { kind: "site", dis: name.value.trim(), tags: make() });
        const weather = wx.value ? ` ${await setWeather(refOf(data.id), lat.value, lon.value, areaUnit.value)}` : "";
        // the new site is the one selected, so "Add equipment here" is about it
        said(await afterChange(refOf(data.id), ok), "Created", `created site ${name.value.trim()}, now selected: "Add equipment here" adds to it.${weather}`);
      } catch (e) { msg.textContent = e.message; }
    });
  });
  $("#rec-bulk").addEventListener("click", () => {
    const filter = $("#search").value.trim();
    const set = h("input", { id: "bulk-set", placeholder: 'tags to set: critical floor:"2"', size: 34 });
    const rm = h("input", { id: "bulk-remove", placeholder: "tags to remove: oldTag other", size: 34 });
    const preview = h("button", { type: "button", id: "bulk-preview" }, "Preview");
    const go = h("button", { type: "button", class: "primary", id: "bulk-apply" }, "Apply");
    const msg = panel(`Edit every match of: ${filter}`, h("label", {}, "Set ", set), h("label", {}, "Remove ", rm),
      h("div", { class: "row" }, preview, go, " "));
    const body = (dry) => {
      const b = { filter, dry_run: dry };
      const s = parseTags(set.value), r = rm.value.split(/[\s,]+/).filter(Boolean);
      if (Object.keys(s).length) b.set = s;
      if (r.length) b.remove = r;
      return b;
    };
    preview.addEventListener("click", async () => {
      try { const { data } = await api("POST", "/records/bulk", body(true)); msg.textContent = `${plural(data.matched, "record")} would change`; }
      catch (e) { msg.textContent = e.message; }
    });
    go.addEventListener("click", async () => {
      try {
        const { data } = await api("POST", "/records/bulk", body(false));
        msg.textContent = `changed ${plural(data.changed, "record")}`;
        msg.dataset.done = "1";
      } catch (e) { msg.textContent = e.message; }
    });
  });
  function selectPoint(r) {
    P.current = r;
    $$("#tree .node.sel").forEach((n) => n.classList.remove("sel"));
    $$(`#tree .node[data-id="${CSS.escape(refVal(r.id))}"]`).forEach((n) => n.classList.add("sel"));
    showTags(r);
    drawPoints();
    if (window.innerWidth <= 760) $("#range-bar").scrollIntoView({ block: "start" });
  }
  function toggleCheck(r, on) {
    const id = refVal(r.id);
    if (on) P.checked.set(id, r); else P.checked.delete(id);
    $$(`#tree input[data-id="${CSS.escape(id)}"]`).forEach((b) => { b.checked = on; });
    drawPoints();
  }

  // range -> {param for hisRead, start, end (ms), label}
  // the server reads the word (today, last7Days) as each point's own days, whatever zone the pages show; start and
  // end here only bound a chart the server gave no span for
  function rangeSpec() {
    const addDays = (ymd, n) => new Date(Date.parse(ymd) + n * 86400e3).toISOString().slice(0, 10);
    const at = (ymd) => BalerChart.unwall(ymd + "T00:00");
    const today = BalerChart.wall(Date.now()).slice(0, 10);
    switch (P.range) {
      case "today": return { param: "today", start: at(today), end: at(addDays(today, 1)), label: "today" };
      case "yesterday": return { param: "yesterday", start: at(addDays(today, -1)), end: at(today), label: "yesterday" };
      case "7d": return { param: "last7Days", start: at(addDays(today, -6)), end: at(addDays(today, 1)), label: "last 7 days" };
      default: {
        const [a, b] = P.range.split(",");
        return { param: `${a},${b}`, start: at(a), end: at(addDays(b, 1)), label: `${a} to ${b}` };
      }
    }
  }
  $$("#range-bar [data-range]").forEach((b) => b.addEventListener("click", () => { P.range = b.dataset.range; drawPoints(); }));
  $("#range-go").addEventListener("click", () => {
    const a = $("#range-from").value, b = $("#range-to").value || a;
    if (!a) { $("#chart-msg").textContent = "pick a start date"; return; }
    P.range = a <= b ? `${a},${b}` : `${b},${a}`;
    drawPoints();
  });

  // Hayson his grid -> {t, v} typed arrays
  function hisArrays(grid, bool) {
    const rows = grid.rows || [], meta = grid.meta || {};
    const t = new Float64Array(rows.length), v = new Float64Array(rows.length);
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i];
      t[i] = BalerChart.parse(r.ts && r.ts.val);
      const x = r.val;
      v[i] = x == null ? NaN : typeof x === "boolean" ? (x ? 1 : 0) : typeof x === "number" ? x
        : x._kind === "number" ? (x.val === "NaN" ? NaN : +x.val) : NaN;
      if (bool && typeof x === "object" && x && x._kind === "number") v[i] = x.val ? 1 : 0;
    }
    // the span the server resolved the range to (in the point's tz)
    const start = meta.hisStart ? BalerChart.parse(meta.hisStart.val) : NaN, end = meta.hisEnd ? BalerChart.parse(meta.hisEnd.val) : NaN;
    return { t, v, start, end, zone: meta.tzName };
  }
  async function hisFor(r, spec) {
    const id = refVal(r.id), key = `${id}|${spec.param}|${spec.start}`;  // a word means other days tomorrow
    if (!P.his.has(key)) {
      const p = hay("hisRead", { id: "@" + id, range: spec.param }).then(({ grid }) => hisArrays(grid, r.kind === "Bool"));
      P.his.set(key, p);
      p.catch(() => P.his.delete(key));
    }
    return P.his.get(key);
  }

  async function drawPoints() {
    const spec = rangeSpec();
    $("#range-label").textContent = spec.label;
    $$("#range-bar [data-range]").forEach((b) => b.classList.toggle("primary", b.dataset.range === P.range));
    const recs = new Map(P.checked);
    if (P.current) recs.set(refVal(P.current.id), P.current);
    const msg = $("#chart-msg");
    if (!recs.size) { msg.textContent = "Pick a point (tick boxes to overlay several)."; return; }
    const seq = ++P.seq;
    msg.textContent = "loading…";
    const t = performance.now();
    try {
      const list = [...recs.values()];
      const data = await Promise.all(list.map((r) => hisFor(r, spec)));
      const lines = await Promise.all(list.map((r) => (hasLimits(r) ? limitLines(r, spec, list.length > 1) : [])));
      if (seq !== P.seq) return;
      const series = list.map((r, i) => ({ name: dis(r), unit: r.unit || "", bool: r.kind === "Bool", t: data[i].t, v: data[i].v, limits: lines[i] }));
      // chart the span the server used for the range (the points' tz), not the browser's
      const starts = data.map((d) => d.start).filter(Number.isFinite), ends = data.map((d) => d.end).filter(Number.isFinite);
      // points in several zones: the pages' zone, and the chart says which
      BalerChart.draw($("#chart"), series, { legend: false, zone: BalerChart.sharedZone(data.map((d) => d.zone)),
        start: starts.length ? Math.min(...starts) : spec.start, end: ends.length ? Math.max(...ends) : spec.end });
      const n = data.reduce((a, d) => a + d.t.length, 0);
      msg.textContent = `${n.toLocaleString()} samples, ${Math.round(performance.now() - t)} ms`;
      $("#chart-legend").replaceChildren(...series.map((s, i) => h("span", {},
        BalerChart.swatch(s), `${s.name}${s.unit ? ` (${s.unit})` : ""} · ${data[i].t.length}`,
        P.checked.has(refVal(list[i].id)) ? h("button", { type: "button", title: "remove", onclick: () => toggleCheck(list[i], false) }, "×") : null)));
      showLimits(list, spec, seq);
    } catch (e) {
      if (seq === P.seq && e.status !== 401) msg.replaceChildren(h("span", { class: "error" }, e.message));
    }
  }

  // the charted points that have limits: each time one went outside them, why, and the record to print (#411)
  const hasLimits = (r) => r.limitLow != null || r.limitHigh != null;
  // its limit lines, as the server read them (in the point's own unit); one that can't be read is said under the chart
  async function limitLines(r, spec, named) {
    try {
      const { data: e } = await api("GET", `/evidence?${new URLSearchParams({ point: refVal(r.id), range: spec.param })}`);
      return ["low", "high"].filter((k) => e.limits[k] != null).map((k) => ({ v: e.limits[k], label: `${named ? `${e.dis} ` : ""}${k} limit ${num(e.limits[k])} ${e.unit}` }));
    } catch { return []; }
  }
  async function showLimits(list, spec, seq) {
    const box = $("#chart-limits"), some = list.filter(hasLimits);
    box.replaceChildren();
    if (!some.length && isEditor() && list.some((r) => r.kind === "Number")) box.append(h("p", { class: "muted" }, "No limits set here. To list each time a point goes outside its limits, edit its tags: limitLow, limitHigh, and limitSource for where they come from."));
    for (const r of some) {
      const q = new URLSearchParams({ point: refVal(r.id), range: spec.param });
      let e;
      try { ({ data: e } = await api("GET", `/evidence?${q}`)); } catch (x) { if (seq === P.seq) box.append(h("p", { class: "error" }, `${dis(r)}: ${x.message}`)); continue; }
      if (seq !== P.seq) return;
      const noted = (x, k) => x.notes.map((n) => n[k]).filter(Boolean).join("; ");
      const note = async (x) => {
        const got = await uiDialog({ title: `Note on ${fmtIso(x.start, e.tz)}`, text: "Kept with your name and the time. A note can't be changed later, only added to.",
          fields: [{ name: "cause", label: "Cause", required: true }, { name: "action", label: "Action taken" }], ok: "Add note" });
        if (!got) return;
        try { await api("POST", "/evidence/notes", { point: refVal(r.id), at: x.at_ms, ...got }); if (seq === P.seq) showLimits(list, spec, seq); } catch (err) { notify(err.message); }
      };
      const cols = ["Began", "Ended", "Hours", "Worst", "How it ended", "Cause", "Action taken"];
      box.append(h("section", { class: "card limits", "data-point": refVal(r.id) }, h("h3", {}, `${e.dis}: outside its limits`),
        h("p", {}, `Limits ${e.limits_words}. Outside them ${plural(e.excursions_total, "time")}, ${fmt1(e.hours_out)} hours; readings cover ${fmt1(e.covered_pct)} % of the period.`),
        e.excursions.length ? h("div", { class: "scroll" }, h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, [...cols, ""].map((c) => h("th", {}, c)))),
          h("tbody", {}, e.excursions.map((x) => h("tr", {}, h("td", {}, fmtIso(x.start, e.tz)), h("td", {}, fmtIso(x.end, e.tz)), h("td", { class: "num" }, fmt1(x.hours)),
            h("td", { class: "num" }, `${num(x.worst)} ${e.unit}`), h("td", {}, x.ended), h("td", {}, noted(x, "cause")), h("td", {}, noted(x, "action")),
            h("td", {}, isEditor() ? h("button", { type: "button", class: "small", onclick: () => note(x) }, "Add note") : "")))))) : "",
        h("div", { class: "row wrap" }, h("button", { type: "button", class: "limits-print", onclick: () => openReport(`/evidence/report?${q}`).catch((x) => notify(x.message)) }, "Printable record"),
          h("button", { type: "button", class: "limits-csv", onclick: () => saveCsv(`outside-limits-${e.resolved.first}-to-${e.resolved.last}.csv`, [
            ["Site", "Equipment", "Point", "Time zone", ...cols.slice(0, 3), `Worst (${e.unit})`, ...cols.slice(4), "Low limit", "High limit", "Limits from"],
            ...e.excursions.map((x) => [e.site_dis, e.equip_dis, e.dis, e.tz, x.start, x.end, x.hours, x.worst, x.ended, noted(x, "cause"), noted(x, "action"), e.limits.low, e.limits.high, e.limits.source])]) },
          "Download these (CSV)"))));
    }
  }
  $("#points-csv").addEventListener("click", async () => {
    const recs = new Map(P.checked);
    if (P.current) recs.set(refVal(P.current.id), P.current);
    if (!recs.size) { notify("Pick a point first."); return; }
    try { await download(`/export/readings.csv?${pointsQuery(recs)}`); } catch (e) { notify(e.message); }
  });
  const pointsQuery = (recs) => new URLSearchParams([...[...recs.keys()].map((id) => ["point", id]), ["range", rangeSpec().param]]);

  // ------------------------------------------------------------ alarms
  let alarmTimer = null, alarmsInit = false;
  function stopAlarmTimer() { if (alarmTimer) { clearInterval(alarmTimer); alarmTimer = null; } }
  function sevClass(s) {
    s = String(s || "").toLowerCase();
    if (/crit|emerg|alarm|fatal/.test(s)) return "critical";
    if (/high|major|error/.test(s)) return "high";
    if (/med|warn|minor/.test(s)) return "medium";
    if (/low/.test(s)) return "low";
    return "info";
  }
  const SEV_RANK = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };

  function enterAlarms(arg) {
    if (!alarmsInit) {
      alarmsInit = true;
      $$("input[name=alarm-state]").forEach((r) => r.addEventListener("change", loadAlarms));
      $("#alarms-refresh").addEventListener("click", () => { loadAlarms(); loadFaults(); });
      $("#faults-range").addEventListener("change", loadFaults);
    }
    $("#rule-form").hidden = user.role !== "admin";
    $("#notify").hidden = user.role !== "admin";
    $("#rule-lib").hidden = user.role !== "admin";
    if (user.role === "admin") { loadLibrary(); ruleFunctions($("#rule-functions"), () => $("#rule-form").code); }
    loadAlarms();
    const evq = (arg || "").startsWith("evidence?") ? new URLSearchParams(arg.slice(9)) : null;
    if (evq) openEvidence(evq); else loadFaults();
    const wa = $("#write-audit");
    wa.ontoggle = () => { if (wa.open && !$("#write-audit-table")) openWriteAudit(); };
    if (isEditor() && (arg === "audit" || wa.open)) openWriteAudit();
    loadRules().then(() => {  // an unsaved rule comes back into an empty form
      // #572: a finding's "Open this rule": #alarms/rule?id= opens that rule in the form (an admin's)
      const asked = (arg || "").startsWith("rule?") ? new URLSearchParams(arg.slice(5)).get("id") : null;
      const one = asked && rules.find((r) => r.id === asked);
      if (one && user.role === "admin") { editRule(one); return; }
      const f = $("#rule-form"), find = (k) => rules.find((r) => `rule.${r.id}` === k);
      const k = user && user.role === "admin" && !f.id.value && !f.name.value && !f.code.value && drafts("rule.").find((x) => x === "rule.new" || find(x));
      if (k) editRule(find(k) || null, false);
    });
    loadPacks();
    if (user.role === "admin") loadNotify();
    stopAlarmTimer();
    alarmTimer = setInterval(() => { if (!document.hidden) loadAlarms(); }, 30000);
  }

  let libLoaded = false;
  async function loadLibrary() {
    if (libLoaded) return;
    const pick = $("#rule-lib-pick");
    let lib;
    try { ({ data: lib } = await api("GET", "/rules/library")); } catch (e) { $("#rule-lib-doc").textContent = e.message; return; }
    libLoaded = true;
    pick.replaceChildren(...lib.map((t) => h("option", { value: t.key, "data-doc": t.doc }, `${t.family.toUpperCase()}: ${t.name}`)));
    const doc = () => { $("#rule-lib-doc").textContent = pick.selectedOptions[0]?.dataset.doc || ""; };
    pick.addEventListener("change", doc); doc();
    $("#rule-lib-add").addEventListener("click", async () => {
      changing("rules");
      try {
        await api("POST", `/rules/library/${encodeURIComponent(pick.value)}`, {});
        $("#rule-lib-doc").textContent = `Added "${pick.selectedOptions[0].textContent}". Edit it below like any rule.`;
        loadRules();
      } catch (e) { $("#rule-lib-doc").textContent = e.message; }
    });
  }

  async function loadNotify() {
    const list = $("#notify-list");
    const ok = latest("notify");
    let ts;
    try { ({ data: ts } = await api("GET", "/notify/targets")); } catch (e) { if (ok()) list.textContent = e.message; return; }
    if (!ok()) return;
    list.replaceChildren();
    if (!ts.length) { list.append(h("p", { class: "muted small" }, "Nothing is sent yet.")); return; }
    list.append(h("table", { class: "grid" },
      h("thead", {}, h("tr", {}, ["Name", "Kind", "To", "At least", "When", "Last sent", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, ts.map((t) => h("tr", { "data-target": t.name },
        h("td", {}, t.name), h("td", {}, t.kind), h("td", { class: "mono small" }, t.target),
        h("td", {}, t.min_severity),
        h("td", {}, t.delay_min ? `unacked after ${t.delay_min} min` : t.on_clear ? "open and clear" : "open"),
        h("td", { class: t.last_ok === false ? "error" : "" },
          t.last_at ? `${fmtWhen(t.last_at)} ${t.last_ok ? "ok" : `failed: ${t.last_error || ""}`}` : ""),
        h("td", {},
          h("button", { type: "button", "data-test": t.id, onclick: async () => {
            changing("notify");
            try {
              const { data } = await api("POST", `/notify/targets/${encodeURIComponent(t.id)}/test`);
              $("#notify-msg").textContent = data.ok ? `Test sent to ${t.name}.` : `Test failed: ${data.error}`;
            } catch (e) { $("#notify-msg").textContent = e.message; }
            loadNotify();
          } }, "Test"), " ",
          h("button", { type: "button", onclick: async () => {
            if (!(await askConfirm(`Stop sending to "${t.name}"?`, "Stop sending"))) return;
            changing("notify");
            try { await api("DELETE", `/notify/targets/${encodeURIComponent(t.id)}`); } catch (e) { $("#notify-msg").textContent = e.message; }
            loadNotify();
          } }, "Remove")))))));
  }
  $("#notify-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    $("#notify-msg").textContent = "";
    changing("notify");
    try {
      const { data } = await api("POST", "/notify/targets", {
        name: f.name.value.trim(), kind: f.kind.value, target: f.target.value.trim(),
        min_severity: f.min_severity.value, delay_min: Number(f.delay_min.value || 0), on_clear: f.on_clear.checked });
      const sec = $("#notify-secret");
      sec.hidden = !data.secret || data.secret === "set";
      sec.textContent = sec.hidden ? "" : `Webhook secret (shown once): ${data.secret}`;
      f.name.value = ""; f.target.value = "";
      loadNotify();
    } catch (e) { $("#notify-msg").textContent = e.message; }
  });

  async function loadAlarms() {
    const state = $("input[name=alarm-state]:checked").value;
    const info = $("#alarms-info");
    const ok = latest("alarms");
    try {
      const { data } = await api("GET", `/alarms?state=${state}`);
      if (!ok()) return;
      const list = (Array.isArray(data) ? data : data.alarms || []).slice();
      list.sort((a, b) => (!a.cleared_at === !b.cleared_at ? 0 : a.cleared_at ? 1 : -1) || (b.opened_at || 0) - (a.opened_at || 0));
      const open = list.filter((a) => !a.cleared_at && !a.accepted && !a.set_aside).length;
      const accepted = list.filter((a) => !a.cleared_at && a.accepted).length;
      const aside = list.filter((a) => !a.cleared_at && a.set_aside).length;
      const unacked = list.filter((a) => !a.acked_at).length;
      const muted = list.filter((a) => a.muted);
      const one = BalerChart.sharedZone(list.length ? list.map((a) => a.tz) : [null]);  // the sites' one clock, if they share it
      info.textContent = (state === "open" ? `${open} open` : `${list.length} shown · ${open} open · ${unacked} not acknowledged`)
        + (accepted ? ` · ${accepted} accepted (won't fix)` : "") + (aside ? ` · ${aside} set aside (false findings)` : "") + (muted.length ? ` · ${muted.length} muted` : "") + ` · updated ${fmtEpoch(Date.now() / 1000, one)}`
        // #607: each alarm's times are on its site's clock; a list of sites on several clocks says so, once
        + (list.length && !one ? " · times are each site's own clock, with its zone" : "");
      if (!(user.role === "admin" || user.role === "operator") && list.some((a) => !a.acked_at && !a.cleared_at))
        info.textContent += " · viewer: you can't acknowledge or mute (an operator or admin can)";
      // muted faults: how many, who muted each and until when (calculations design A)
      $("#alarms-muted").replaceChildren(...(muted.length ? [h("p", { class: "muted-note", id: "muted-count" },
        `${plural(muted.length, "fault")} muted, not notified until each mute ends:`),
        h("ul", {}, muted.map((a) => h("li", { "data-muted": a.id }, `${a.site_dis ? `${a.site_dis}: ` : ""}${a.point_dis || a.point_ref}: ${a.message || a.rule_name || ""} — `,
          `muted by ${a.muted.who} until ${fmtEpoch(a.muted.until, a.tz)}: ${a.muted.reason}`)))] : []));
      if (isEditor()) loadMuteAudit();
      const empty = { open: "Nothing is in alarm right now. Past faults are in Fault history below.",
                      unacked: "Nothing waiting to be acknowledged.", all: "No alarms yet." }[state];
      $("#alarm-list").replaceChildren(...(list.length ? alarmEntries(list) : [h("p", { class: "muted", id: "alarms-empty" }, empty)]));
    } catch (e) {
      if (e.status === 401 || !ok()) return;
      info.replaceChildren(h("span", { class: "error" }, e.status === 404 ? "The alarm service isn't available on this server yet." : e.message));
    }
  }
  async function loadMuteAudit() {
    const ok = latest("mute-audit");
    let rows;
    try { ({ data: rows } = await api("GET", "/writes/audit?via=mute&limit=100")); } catch (e) { return; }
    if (!ok()) return;
    $("#mute-audit summary").replaceChildren(`Mute audit (${rows.length}); commands are in the `, writeAuditLink(false));
    $("#mute-audit-list").replaceChildren(auditTable(rows, null, true));  // #607: each mute on its site's clock, and what it is on
    $("#mute-audit-list table").id = "mute-audit-table";
  }
  async function muteAlarm(a) {
    // #607: the end typed is read on the alarm's site's clock, and the form says which before it is saved
    const end = BalerChart.wall(Date.now() + 4 * 3600_000, a.tz), zone = `${a.site_dis ? `${a.site_dis}'s clock, ` : ""}${a.tz || "the page's zone"}, ${fmtEpoch(Date.now() / 1000, a.tz).slice(17)}`;
    const why = h("input", { name: "reason", id: "mute-reason", placeholder: "e.g. contractor on site, valve replaced Friday", required: true });
    const until = h("input", { type: "datetime-local", name: "until", id: "mute-until", value: end, step: "1" });
    const got = await uiDialog({ title: a.muted ? "Renew the mute" : "Mute this fault",
      text: "It isn't notified until the end time, then the mute ends on its own; if the fault is still open it notifies again. At most 30 days.",
      body: h("div", {}, h("label", {}, "Reason", why), h("label", {}, `Ends at (${zone})`, until)), ok: a.muted ? "Renew" : "Mute" });
    if (got === null) return;
    changing("alarms");
    try {
      await api("POST", `/periods/${a.id}/mute`, { reason: why.value, until: new Date(BalerChart.unwall(until.value, a.tz)).toISOString() });
      notify(`Muted until ${fmtEpoch(BalerChart.unwall(until.value, a.tz) / 1000, a.tz)}`, "done");
    } catch (e) { notify(e.message); }
    loadAlarms();
    loadFaults();
  }
  // #397: the open alarms on the points of a data feed that stopped (alarms.list_alarms waiting_on), one entry a feed
  // where it holds more than one: how many, on which units, and each alarm inside it; the counts above are unchanged
  function alarmEntries(list) {
    const on = (a) => (a.waiting_on && !a.cleared_at ? a.waiting_on.key : null);
    const groups = new Map();
    for (const a of list) if (on(a)) groups.set(on(a), [...(groups.get(on(a)) || []), a]);
    const out = [], done = new Set();
    for (const a of list) {
      const k = on(a);
      if (!k || groups.get(k).length < 2) { out.push(alarmRow(a)); continue; }
      if (done.has(k)) continue;
      done.add(k);
      const xs = groups.get(k), c = a.waiting_on;
      const openN = xs.filter((x) => !x.accepted && !x.set_aside).length;  // as the header counts "open": not accepted, not set aside
      const units = [...new Set(xs.map((x) => x.waiting_on.unit || x.point_dis || x.point_ref))];
      out.push(h("details", { class: "alarm-group", "data-cause": k },
        h("summary", {}, a.site_dis ? h("b", {}, `${a.site_dis}: `) : null, h("a", { href: `#findings/${c.finding.id}` }, c.title), `: ${c.words} · `,
          h("span", { class: "alarm-group-count" }, `${openN === xs.length ? plural(xs.length, "open alarm") : `${plural(xs.length, "alarm")} (${openN} open, as counted above)`} on its points, on ${plural(units.length, "unit")}`)),
        h("p", { class: "small alarm-group-units" }, `Units: ${units.join(", ")}`),
        xs.map(alarmRow)));
    }
    return out;
  }
  function alarmRow(a) {
    const sev = sevClass(a.severity);
    const canAck = user.role === "admin" || user.role === "operator";
    const ack = a.acked_at
      ? h("span", { class: "small muted alarm-acked" }, `acked ${fmtEpoch(a.acked_at, a.tz)}${a.acked_by ? " by " + a.acked_by : ""}`)
      : !canAck ? null : h("button", { type: "button", class: "ack", onclick: async (ev) => {
        ev.target.disabled = true;
        changing("alarms");
        try { await api("POST", `/alarms/${encodeURIComponent(a.id)}/ack`); loadAlarms(); }
        catch (e) { ev.target.disabled = false; notify(e.message); }
      } }, "Acknowledge");
    // #469: a fault closed as won't fix is no open warning: it says what was decided instead of its severity
    const dec = a.decided;
    const closed = a.accepted ? "accepted" : a.set_aside ? "set aside" : null;  // closed as won't fix
    return h("div", { class: `alarm ${closed ? closed.replace(" ", "-") : `sev-${sev}`}${a.cleared_at ? " closed" : ""}` },
      h("div", { class: "body" },
        h("div", {}, closed ? h("span", { class: `sev ${closed.replace(" ", "-")}` }, closed) : h("span", { class: `sev sev-${sev}` }, a.severity || sev), " ", h("span", { class: "msg" }, a.message || a.rule_name || "")),
        dec && dec.words ? h("div", { class: "small finding-decided" }, h("a", { href: `#findings/${dec.id}` }, dec.site_ref), ` ${dec.words}`,
          dec.snoozed_until && !closed ? " (the finding is snoozed; this alarm is not muted)" : "") : null,
        // #405: which site, before the point: two sites' "AHU-1" are told apart
        h("div", { class: "small" }, a.site_dis ? h("b", { class: "alarm-site" }, `${a.site_dis}: `) : null, a.point_dis || a.point_ref || "", a.rule_name ? h("span", { class: "muted" }, a.source === "connector" ? " · connector down: data from it has stopped" : ` · rule: ${a.rule_name}`) : null),
        // #475: when the fault began (or only when it was found), as its finding says it; the alarm's own open after
        h("div", { class: "small muted alarm-start" }, a.start_words || `opened ${fmtEpoch(a.opened_at, a.tz)}`,
          a.start_words && Math.abs((a.start || 0) - a.opened_at) >= 60 ? ` · alarm opened ${fmtEpoch(a.opened_at, a.tz)}` : "",
          // #472: what the finding holding it says of it now (alarms.held_states); one no finding holds: when it
          // stopped, in the site's clock
          a.cleared_at ? ` · ${a.ended_words || `stopped ${fmtEpoch(a.cleared_at, a.tz)}`}` : " · open"),
        a.waiting_on && !a.cleared_at ? h("div", { class: "small alarm-feed" }, "On a data feed that stopped: ", h("a", { href: `#findings/${a.waiting_on.finding.id}` }, a.waiting_on.title)) : null,
        a.muted ? h("div", { class: "small muted-note mute-note" }, `muted by ${a.muted.who} until ${fmtEpoch(a.muted.until, a.tz)}: ${a.muted.reason}`) : null),
      ack,  // first: the alarm's own action; mute after it
      !a.cleared_at && canAck ? h("button", { type: "button", class: "mute", onclick: () => muteAlarm(a) }, a.muted ? "Renew mute" : "Mute") : null);
  }

  // rules
  let rules = [];
  let storedTz = null, storedAsk = 0;  // the rule form's stored history: its zone, and the latest ask (#570)
  let ruleCounts = null;  // #534: GET /findings/by-rule, one read for every rule
  async function loadRules() {
    const msg = $("#rules-msg");
    const ok = latest("rules");
    const days = $("#rule-counts-days");
    if (days) days.onchange = loadRules;
    try {
      const { data } = await api("GET", "/rules");
      ruleCounts = await api("GET", `/findings/by-rule?days=${days ? days.value : 90}`).then((r) => r.data, () => null);
      if (!ok()) return;
      rules = Array.isArray(data) ? data : data.rules || [];
      msg.textContent = rules.length ? "" : "No rules yet.";
      $("#rule-list").replaceChildren(...rules.map(ruleRow));
    } catch (e) {
      if (e.status !== 401 && ok()) msg.replaceChildren(h("span", { class: "error" }, e.status === 404 ? "Rules aren't available on this server yet." : e.message));
    }
  }
  function ruleRow(r) {
    const admin = user.role === "admin";
    const runOut = h("div", { class: "small rule-run-out", role: "status" });  // what Run now did (#502)
    return h("div", { class: "rule", "data-rule": r.id },
      h("span", { class: `sev sev-${sevClass(r.severity)}` }, r.severity || ""),
      h("div", { class: "body" }, h("b", {}, r.name), r.enabled ? "" : h("span", { class: "muted" }, " (disabled)"),
        r.not_judged ? h("span", { class: "warn small not-judged", title: r.not_judged.message || "" },
          ` · not judged: ${r.not_judged.spans} span${r.not_judged.spans === 1 ? "" : "s"}`) : null,
        // its health and safety check couldn't decide: not judged on clinical, lab and collection equipment
        r.health_safety && r.health_safety.says ? h("div", { class: "warn small hs-undecided" }, r.health_safety.says) : null,
        r.description ? h("div", { class: "small rule-desc" }, r.description) : null, ruleCountsOf(r),
        // #408: held back from units that serve clinical rooms: on how many of the reader's units, and why
        ruleCounts && (ruleCounts.withheld || {})[r.id] ? h("div", { class: "warn small rule-withheld" }, ruleCounts.withheld[r.id].says) : null,
        // the Haystack filter is for whoever maintains the rule: there, not in the way
        r.filter ? h("details", { class: "small muted rule-filter" }, h("summary", {}, "which points"),
          h("span", { class: "mono" }, r.filter)) : null, runOut),
      admin ? h("button", { type: "button", onclick: () => editRule(r) }, "Edit") : null,
      admin ? h("button", { type: "button", onclick: () => testRule(r.id) }, "Test") : null,
      admin ? h("button", { type: "button", title: "evaluate now and open/clear alarms", onclick: async (ev) => {
        ev.target.disabled = true;
        changing("alarms");
        runOut.replaceChildren("running…");
        try {  // never silent: what it opened and cleared, and the units it judged and could not (#502)
          const { data } = await api("POST", `/rules/${encodeURIComponent(r.id)}/run`);
          const says = (data && Array.isArray(data.says) ? data.says : []).filter((x) => x != null && x !== "");
          runOut.replaceChildren(...(says.length ? says : ["Run now: the server said nothing about what it did"])
            .map((x, i) => h("div", { class: i ? "muted" : (data && data.ok ? "okc" : "error") }, String(x))));
          loadAlarms();
        } catch (e) { runOut.replaceChildren(h("span", { class: "error" }, e.message)); }
        ev.target.disabled = false;
      } }, "Run now") : null,
      admin ? h("button", { type: "button", onclick: async () => {
        if (!(await askConfirm(`Delete rule "${r.name}"?`, "Delete"))) return;
        changing("rules");
        try { await api("DELETE", `/rules/${encodeURIComponent(r.id)}`); loadRules(); } catch (e) { notify(e.message); }
      } }, "Delete") : null);
  }
  // #534: per site, the findings a rule raised over the chosen period and how they ended; each count opens the
  // findings list of just those findings
  function ruleCountsOf(r) {
    if (!ruleCounts) return null;
    const by = ruleCounts.rules[r.id] || [];
    const days = $("#rule-counts-days");
    const period = days ? days.selectedOptions[0].textContent : `${ruleCounts.days} days`;
    if (!by.length) return h("div", { class: "small muted rule-counts" }, `No findings in the past ${period}.`);
    const link = (n, site, outcome, words) => {
      const q = new URLSearchParams({ rule: r.id, name: r.name || r.id, site, from: ruleCounts.from, to: ruleCounts.to, period });
      if (outcome) q.set("outcome", outcome);
      const said = n === 1 || !words.endsWith(" finding") ? words : `${words}s`;  // #632: "0 false findings"
      return n ? h("a", { href: `#findings/?${q}`, "data-outcome": outcome || "raised" }, `${n} ${said}`) : `0 ${said}`;
    };
    return h("div", { class: "small rule-counts" }, by.map((c) => h("div", { "data-site": c.site },
      `${c.site_dis}, past ${period}: `, link(c.raised, c.site, "", "raised"),
      ...Object.entries(ruleCounts.outcomes).flatMap(([o, words]) => [" · ", link(c[o], c.site, o, words)]))));
  }
  // rule packs and the first run (baler.single.rule_packs)
  let packsData = [];
  async function loadPacks(open) {
    if (user.role !== "admin") { $("#packs-banner").hidden = true; return; }
    const ok = latest("packs");
    let got;
    try { got = (await api("GET", "/rules/packs")).data; } catch (e) {
      if (open && ok()) $("#packs-list").replaceChildren(h("p", { class: "error small" }, `The rule packs could not be loaded: ${e.message}`));
      return;
    }
    if (!ok()) return;
    packsData = got;
    const all = packsData.flatMap((p) => p.rules);
    const fit = all.filter((r) => r.points > 0 && !r.installed);
    const on = all.filter((r) => r.installed).length;
    $("#packs-banner").hidden = !fit.length || on > 0 || !$("#packs").hidden;
    $("#packs-banner-text").textContent = `${fit.length} rules apply to your equipment. Run them over your history to see faults and their cost.`;
    if (open || !$("#packs").hidden) renderPacks();
  }
  function renderPacks() {
    $("#packs").hidden = false; $("#packs-banner").hidden = true;
    $("#packs-list").replaceChildren(...packsData.map((p) => {
      const usable = p.rules.filter((r) => r.points > 0);
      return h("details", { class: "pack", open: usable.length > 0, "data-pack": p.key },
        h("summary", {}, h("strong", {}, p.name), ` · ${usable.length} of ${p.rules.length} rules apply here`),
        h("table", { class: "grid small" }, h("tbody", {}, p.rules.map((r) => h("tr", { class: r.points ? "" : "muted" },
          h("td", {}, h("input", { type: "checkbox", "data-rule": r.key, checked: r.points > 0 && !r.installed, disabled: !r.points || r.installed })),
          h("td", {}, h("strong", {}, r.name), r.installed ? " (on)" : "", h("br"), r.description),
          h("td", { class: "num" }, `${r.points} pts`, r.trends && r.trends.coarse
            ? [h("br"), h("span", { class: "coarse small", title: "these points are trended every 15 minutes or so: too coarse to see hunting or short cycling; they need 1-minute or change-of-value trends" },
                `${r.trends.coarse} too coarse`)] : null,
            r.trends && r.trends.partial
            ? [h("br"), h("span", { class: "coarse small", title: "trended every few minutes: shows only the slower hunting (4 samples a cycle); 1.5-minute hunting needs samples every 22 s or less" },
                `${r.trends.partial} partly`)] : null),
          h("td", { class: "small" }, r.cost_streams && r.cost_streams.length ? `cost: ${r.cost_basis}, sized to the equipment` : r.cost_basis))))));
    }));
  }
  // opened in view and with the focus at once, wherever on the page it was asked for (#501): counting what each rule
  // applies to can take a while on a large site
  function openPacks() {
    $("#packs").hidden = false; $("#packs-banner").hidden = true;
    if (!packsData.length) $("#packs-list").replaceChildren(h("p", { class: "muted small", role: "status" }, "Loading the rule packs…"));
    $("#packs-title").focus({ preventScroll: true });
    $("#packs").scrollIntoView({ block: "start" });
    loadPacks(true);
  }
  $("#packs-open").addEventListener("click", openPacks);
  $("#packs-browse").addEventListener("click", openPacks);
  $("#packs-close").addEventListener("click", () => { $("#packs").hidden = true; loadPacks(); });
  $("#packs-apply").addEventListener("click", async () => {
    const keys = $$("#packs-list input[data-rule]:checked").map((x) => x.dataset.rule);
    const msg = $("#packs-msg");
    if (!keys.length) { msg.textContent = "tick some rules first"; return; }
    const days = Number($("#packs-days").value);
    msg.textContent = `switching on ${keys.length} rules and running them over ${days} days of history…`;
    changing("rules"); changing("faults"); changing("packs");
    try {
      const { data } = await api("POST", "/rules/packs/apply", { rules: keys, backfill_days: days });
      const failed = data.rules.filter((r) => r.ok === false);
      msg.textContent = `${data.rules.length} rules on, ${data.rules.reduce((a, r) => a + (r.stored || 0), 0)} faults found in ${data.seconds}s` +
        (failed.length ? `; ${failed.length} failed: ${failed.map((r) => `${r.name}: ${r.error}`).join("; ")}` : "") +
        ". Sites added later are checked too.";
      msg.id = "packs-msg"; msg.dataset.done = "1";
      $("#faults-range").value = days >= 365 ? "pastYear" : days >= 30 ? "pastMonth" : "pastWeek";
      await loadFaults();
      loadRules();
      $("#faults-list").scrollIntoView({ block: "start" });
    } catch (e) { msg.textContent = e.message; }
  });

  // fault history: each rule's alarms as hours (and cost) per equip, with a timeline (baler.single.faults)
  const money = (x) => (x == null ? "" : x.toLocaleString(undefined, { maximumFractionDigits: 2 }));
  // what a range word resolved to (baler.single.ranges): " (2026-11-22 to 2026-12-22, America/New_York)"
  // the one map from a period's name (the words the server reads) to what a page says (#576): every page and every
  // period menu takes its words from here
  const RANGE_WORDS = { today: "today", yesterday: "yesterday", thisWeek: "this week so far", lastWeek: "last week (Monday to Sunday)",
    pastWeek: "past 7 days", thisMonth: "this month so far", lastMonth: "last calendar month", pastMonth: "past 30 days",
    thisYear: "this year so far", lastYear: "last calendar year", pastYear: "past 12 months" };
  const rangeWords = (r) => (Object.hasOwn(RANGE_WORDS, r) ? RANGE_WORDS[r] : r);
  function period(r) {
    if (!r) return "";
    const days = r.first === r.last ? r.first : `${r.first} to ${r.last}`;
    // a range that runs to now counts its last day so far (a KPI leaves that day out and says so)
    const now = r.partial ? ", to now: the last day in progress" : "";
    // sites in several zones: each site's range is its own local days (QA B5)
    if (!r.tz) return r.dates && r.dates.includes(";") ? ` (each site's local days: ${r.dates}${now})` : ` (${days}, each site's local days: ${(r.zones || []).join(", ")}${now})`;
    return ` (${days}, ${r.tz}${now})`;
  }
  // a cost always says what currency it is in (mixed: several sites' tariffs differ)
  // a not-judged reason as shown; one that says it already ("not judged for energy: ...") is shown as it is
  // #466: a census of units in the words Today's totals use, from one answer (unit_health.STATES)
  const censusWords = (u) => [["fault", "fault"], ["fault_earlier", "fault earlier (not now)"], ["open_finding", "open finding (raised by hand)"],
    ["healthy", "healthy"], ["partly_checked", "partly checked"], ["accepted", "closed as won't fix"], ["not_judged", "not judged"],
    ["not_reporting", "not reporting"], ["out_of_service", "out of service"]].filter(([k]) => u[k]).map(([k, w]) => `${u[k]} ${w}`).join(", ");
  const njText = (reason) => (reason.startsWith("not judged") ? reason : `not judged: ${reason}`);
  // a cost under half a cent but not nothing is "< 0.01", never a bare 0.00 (review round 2)
  const priced = (x, cur) => (x == null ? "" : `${x !== 0 && Math.abs(x) < 0.005 ? "< 0.01" : Number(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${cur || ""}`.trim());
  // QA B8: a fault with no cost basis says so, with why; it is never 0.00
  // review M6, M7: a cost missing a stream says "partial"; one whose energy is counted under another fault on the
  // same equipment says so (never a bare 0.00)
  // a health and safety finding carries no cost, no savings and no "not costed": the cell says only its class
  // the working behind a cost: each part's hours and amount where it has parts (#476 review M3: never a rate that,
  // times the hours shown, isn't the figure), else its rate an hour over its hours
  const costTitle = (r) => (r.cost_parts ? r.cost_parts.map((p) => `${p.what}: ${money(p.hours)} h, ${priced(p.cost, r.currency)}`).join("; ") + (r.cost_basis ? ` (${r.cost_basis})` : "")
    : r.cost_basis ? `${r.cost_per_hour != null ? `${priced(r.cost_per_hour, r.currency)} an hour: ` : ""}${r.cost_basis}` : "");
  const faultCost = (r) => r.finding_class === "health and safety"
    ? h("td", { class: "cost hs-finding" }, h("span", { class: "small warn" }, "health and safety"))
    : r.cost == null && r.cost_range  // #476: hours with no occupancy data: a range, never one figure
    ? h("td", { class: "num cost cost-range muted", title: r.not_costed || "" }, `${priced(r.cost_range[0], r.currency)} to ${priced(r.cost_range[1], r.currency)}`,
        h("br"), h("span", { class: "small" }, `${money(r.hours_unknown)} h with no occupancy data`))
    : r.cost == null
    ? h("td", { class: "num cost not-costed muted", title: r.not_costed || "" }, "not costed")
    : r.cost_counted_elsewhere
    ? h("td", { class: "num cost counted-elsewhere muted" }, `counted under ${(r.cost_shared_with || []).join(", ")}`,
        h("br"), h("span", { class: "small" }, `${money(r.cost_shared_hours)} h shared`))
    : h("td", { class: "num cost", title: costTitle(r) }, priced(r.cost, r.currency),
        // #476 review M3: the hours the cost prices, where fewer than the hours in fault
        r.hours_priced != null && r.hours_priced !== r.hours ? [h("br"), h("span", { class: "small muted hours-priced" }, `${money(r.hours_priced)} h priced of ${money(r.hours)} h in fault`)] : null,
        r.cost_shared_with ? [h("br"), h("span", { class: "small muted shared-note" }, `${money(r.cost_shared_hours)} h counted under ${r.cost_shared_with.join(", ")}`)] : null,
        r.partial ? [h("br"), h("span", { class: "small warn partial-cost" }, `partial: ${r.partial}`)] : null);
  // a total in several currencies lists each; they are never added (QA B11)
  const pricedTotal = (t, k = "cost") => (t.cost_by_currency
    ? Object.entries(t.cost_by_currency).map(([c, x]) => priced(typeof x === "object" ? x[k] : x, c)).join("; ")
    : priced(t[k], t.currency));
  const uncosted = (t) => (t.faults_not_costed ? ` (excludes ${money(t.hours_not_costed)} h of ${t.faults_not_costed} fault${t.faults_not_costed === 1 ? "" : "s"} not costed)` : "") +
    (t.cost_ranges_says ? ` (${t.cost_ranges_says})` : "") +  // #476 review M5: faults with a cost range, left out
    (t.faults_partly_costed ? ` (provisional: ${t.faults_partly_costed} fault${t.faults_partly_costed === 1 ? " is" : "s are"} partly costed, a rate is missing from the tariff)` : "");
  async function loadFaults() {
    const list = $("#faults-list"), info = $("#faults-info");
    const ok = latest("faults");
    let f;
    try { ({ data: f } = await api("GET", `/faults?range=${encodeURIComponent($("#faults-range").value)}`)); }
    catch (e) { if (ok()) info.textContent = e.message; return; }
    if (!ok()) return;
    // the API's times are ISO 8601 with offset; the timeline does its arithmetic on the epoch twins
    f = { ...f, start: f.start_ts, end: f.end_ts, rows: f.rows.map((r) => ({ ...r, intervals: r.intervals_ts })) };
    info.textContent = `${rangeWords(f.range)}${period(f.resolved)} · ${f.totals.faults} fault${f.totals.faults === 1 ? "" : "s"} · ${money(f.totals.hours)} h` +
      (f.totals.cost != null || f.totals.cost_by_currency ? ` · cost ${pricedTotal(f.totals)}${uncosted(f.totals)}`
        : f.totals.cost_ranges_says ? ` · not costed (${f.totals.cost_ranges_says})` : f.totals.faults ? " · not costed" : "");
    // QA A2: time a rule could not judge (a step raised) is "we don't know", not "no fault": said first
    const unknown = (f.not_judged || []).map((n) => h("p", { class: "warn small not-judged" },
      `${n.name}: not judged over ${n.spans} span${n.spans === 1 ? "" : "s"} (${n.steps} step${n.steps === 1 ? "" : "s"}) ` +
      `from ${fmtWhen(n.from)} to ${fmtWhen(n.to)}, because the rule raised: ${n.message}. Faults there are unknown, not absent.`,
      user.role === "admin" ? [" ", h("button", { type: "button", class: "link small", onclick: async (ev) => {
        ev.target.disabled = true;
        try {
          const { data: r } = await api("POST", `/calcs/${n.calc}/judge-again`, {});
          if (r.retried) notify(`Judged again on the next pass (${r.retried} span${r.retried === 1 ? "" : "s"})`, "done");
          else notify(`Not retried: ${r.left} span${r.left === 1 ? " was" : "s were"} already tried 3 times; fix the rule, then save it`);
        } catch (e) { notify(e.message); }
        ev.target.disabled = false;
      } }, "Judge again")] : null));
    // rule-engine audit G6: equipment a rule could not judge now (an input unknown, a trend too coarse) is said so,
    // apart from what was judged and found clean: not judged is never shown as clean, nor counted as a fault
    const jd = f.judgement || { equips: [], clean: 0 };
    // #466: each unit's state is Today's (unit_health): listed here when something could not check it (a check that
    // could not run, its points not reporting); "Judged, no fault" is Today's healthy count
    const nj = jd.equips.filter((e) => e.not_judged.length || ["partly_checked", "not_reporting"].includes(e.state));
    const clean = jd.equips.filter((e) => e.state === "healthy");
    const notJudged = nj.length ? [h("div", { id: "not-judged-equips" },
        h("p", { class: "warn not-judged-count", id: "not-judged-count" }, `${jd.points_not_judged} point${jd.points_not_judged === 1 ? "" : "s"} not judged`,
          ` (${Object.values(jd.by_site || {}).filter((x) => x.points_not_judged).map((x) => `${x.site_dis}: ${x.points_not_judged}`).join(", ")})`,
          `: on ${nj.length} equipment a check could not run, so it shows no fault there and can't rule one out.`),
        // #466: the units, as Today counts them (unit_health: the one answer)
        h("p", { class: "small", id: "units-census" }, censusWords(jd.units || {}), jd.fully_checked != null ? ` · ${jd.fully_checked} of ${jd.equips.length} units fully checked` : ""),
        h("ul", { class: "small" }, nj.map((e) => h("li", { class: "not-judged-equip", "data-equip": e.equip_dis },
          h("b", {}, e.equip_dis), e.site_dis ? ` (${e.site_dis})` : "", ": ",
          e.not_judged.map((x) => `${njText(x.reason)}${x.rules.length ? ` (${x.rules.join(", ")})` : ""}`).join("; "),
          e.faults ? h("span", { class: "muted" }, ` · ${e.faults} fault${e.faults === 1 ? "" : "s"} listed below`) : null))))] : [];
    // a flatline found only in a rule's replay over stored history: one data-quality note, not a fault per equipment
    const dqNotes = (f.data_quality || []).map((n) => h("p", { class: "muted small data-quality-note", "data-rule": n.rule },
      h("b", {}, `Data quality (${n.rule}): `), n.says));
    // a rule not applicable to a unit (an optional component it doesn't have): apart from not judged, never clean
    const na = jd.equips.filter((e) => (e.not_applicable || []).length);
    const notApplicable = na.length ? [h("details", { class: "small not-applicable", id: "not-applicable" },
      h("summary", {}, `Not applicable: ${na.length} equipment (a component a rule looks at isn't pointed)`),
      h("ul", {}, na.map((e) => h("li", { "data-equip": e.equip_dis }, `${e.equip_dis}${e.site_dis ? ` (${e.site_dis})` : ""}: `,
        e.not_applicable.map((x) => `${x.reason} (${x.rules.join(", ")})`).join("; ")))))] : [];
    const judged = [clean.length ? h("details", { class: "small judged-clean", id: "judged-clean" },
        h("summary", {}, `Judged, no fault: ${clean.length} equipment`),
        h("ul", {}, clean.map((e) => h("li", { "data-equip": e.equip_dis }, `${e.equip_dis}${e.site_dis ? ` (${e.site_dis})` : ""}: ${e.says}`)))) : null].filter(Boolean);
    if (!f.rows.length) {
      list.replaceChildren(...unknown, ...notJudged, ...notApplicable, ...dqNotes, h("p", { class: "muted small" }, nj.length ? "No faults in this period among what the rules could judge." : "No faults in this period."), ...judged);
      return;
    }
    const span = f.end - f.start;
    // #607: a fault's times on its site's clock (r.tz); the period's ends on the sites' one clock, else the page's (named)
    const bar = (r) => h("div", { class: "timeline", title: `${fmtEpoch(f.start, (f.resolved || {}).tz)} – ${fmtEpoch(f.end, (f.resolved || {}).tz)}` },
      r.intervals.map(([a, b]) => h("span", { class: `seg sev-${sevClass(r.severity)}`, title: `${fmtEpoch(a, r.tz)} – ${fmtEpoch(b, r.tz)}`,
        style: `left:${(100 * (a - f.start)) / span}%;width:${Math.max(0.4, (100 * (b - a)) / span)}%` })));
    list.replaceChildren(...unknown, ...notJudged, ...notApplicable, ...dqNotes, h("table", { class: "grid small faults" },
      h("thead", {}, h("tr", {}, ["Rule", "Equip", "Site", "Hours", "Cost", "Timeline"].map((x) => h("th", {}, x)))),
      h("tbody", {}, f.rows.map((r) => h("tr", { "data-fault": `${r.rule}|${r.equip_dis}`, "data-class": r.finding_class || "" },
        h("td", {}, r.rule, r.evidence ? [" ", h("button", { class: "link small evidence-open", type: "button",
          title: r.evidence.kind === "oscillation" ? "the trend, its spectrum and the period, size and span in words"
                                                   : "the starts and stops, and the runs and rests in words",
          onclick: () => showEvidence(r, f) }, "evidence")] : null), h("td", {}, r.equip_dis, r.open ? h("span", { class: "muted" }, " (open)") : null,
          // #472: a fault not on now, as its finding says it (stopped, unit off, cannot be checked, rule changed);
          // one no finding holds: when it stopped, in the site's clock
          !r.open && r.finding && r.finding.not_now ? h("span", { class: "muted fault-not-now", "data-state": r.finding.not_now.state }, ` (${r.finding.state_word})`)
            : !r.open && r.ended_words ? h("span", { class: "muted fault-ended" }, ` (${r.ended_words})`) : null,
          r.backfilled ? h("span", { class: "muted", title: "found in past readings, when the rule was replayed over them" }, " (backfilled)") : null,
          // QA B9: an override on it changed; until the next pass judges it again this is from the old value
          r.rejudging ? h("span", { class: "muted rejudging", title: r.rejudging }, " (being judged again)") : null,
          // #502: found by the rule before it was changed, and not judged again since: said, with a way to judge it
          // again (its Backfill of 30 days, the rule replayed hourly over them; it waits for the answer). The mark is
          // for everyone; the button only for an admin, the one role the backfill route lets press it
          r.previous_version ? [h("span", { class: "warn small previous-version", title: r.previous_version.recalculate || "" }, ` (${r.previous_version.says})`), " ",
            user.role !== "admin" ? null : h("button", { type: "button", class: "link small recalculate", title: r.previous_version.recalculate || "", onclick: async (ev) => {
              ev.target.disabled = true; ev.target.textContent = "recalculating…";
              try { await api("POST", `/rules/${encodeURIComponent(r.rule_id)}/backfill`, { days: 30 }); loadFaults(); }
              catch (e) { ev.target.disabled = false; ev.target.textContent = "Recalculate"; notify(e.message); }
            } }, "Recalculate")] : null,
          // OP-1: the stored flag, from when it was judged: on stale (or undecided) inputs it is not a building fault
          r.inputs ? h("span", { class: "muted fault-inputs", title: r.inputs.why },
            r.inputs.building_fault ? ` (${r.inputs.not_valid} of ${r.inputs.of} judged on stale data)` : " (judged on stale data: not a building fault)") : null,
          r.muted ? h("span", { class: "muted-note fault-muted", title: r.muted.reason }, ` (muted by ${r.muted.who} until ${fmtEpoch(r.muted.until, r.tz)})`) : null),
        h("td", {}, r.site_dis || ""), h("td", { class: "num" }, money(r.hours)), faultCost(r),
        h("td", { class: "tl" }, bar(r),
          // OP-6: a finding already holds this fault: open it; otherwise raising one is a clear action, confirmed first
          r.finding ? h("a", { class: "small open-finding", href: `#findings/${r.finding.id}`, title: "the finding that holds this fault" },
            `Open finding ${new Set(f.rows.map((x) => x.site)).size > 1 ? r.finding.site_ref : r.finding.ref}`)
          : isEditor() && r.rule_id && r.equip ? h("button", { type: "button", class: "link small raise-finding",
            title: "raise a finding for this fault: tracked from here to verified",
            onclick: async () => {
              const v = await uiDialog({ title: "Raise a finding for this fault?",
                text: `${r.rule} on ${r.equip_dis}: a new finding is raised and tracked from here to verified.`, ok: "Raise finding" });
              if (!v) return;
              try {
                const { data } = await api("POST", "/findings", { rule_id: r.rule_id, equip: `@${r.equip}` });
                location.hash = `findings/${data.id}`;
              } catch (e) { notify(e.message); }
            } }, "Raise a finding for this fault…") : null))))), ...judged);
  }
  // #alarms/evidence?rule=&equip=&range= (from a dashboard's faults tile): fault history over that range, that fault's evidence
  async function openEvidence(q) {
    const sel = $("#faults-range"), rng = q.get("range") || "pastWeek";
    if (![...sel.options].some((o) => o.value === rng)) sel.append(h("option", { value: rng }, rng.replaceAll("..", " to ")));
    sel.value = rng;
    await loadFaults();
    const row = $$("#faults-list tr[data-fault]").find((tr) => tr.dataset.fault === `${q.get("rule")}|${q.get("equip")}`);
    const btn = row && row.querySelector(".evidence-open");
    if (btn) { btn.click(); row.scrollIntoView({ block: "center" }); }
    else if (row) { row.classList.add("picked"); row.scrollIntoView({ block: "center" }); }  // its trend is its timeline
    else $("#faults-info").append(h("span", { class: "warn" }, ` · ${q.get("rule")} on ${q.get("equip")} isn't in this period`));
  }
  // evidence for a hunting or short-cycling fault (GET /analysis/oscillation, /analysis/cycling)
  const ev = { r: null, f: null, point: null, episode: 0, occ: 0 };
  function showEvidence(r, f, point, episode, occ) {
    Object.assign(ev, { r, f, point: point || r.point_ids[0], episode: episode || 0,
                        occ: occ == null ? r.intervals.length - 1 : occ });
    const box = $("#fault-evidence");
    box.hidden = false;
    box.replaceChildren(h("p", { class: "muted small" }, "analysing…"));
    box.scrollIntoView({ block: "nearest" });
    loadEvidence();
  }
  async function loadEvidence() {
    const { r, f, point, episode, occ } = ev, box = $("#fault-evidence");
    const [a, b] = r.intervals[occ];
    const pad = Math.max(3 * 3600, 0.25 * (b - a));
    const q = new URLSearchParams({ id: point, start: Math.max(f.start, a - pad), end: Math.min(f.end, b + pad) });
    const osc = r.evidence.kind === "oscillation";
    if (osc) q.set("episode", episode);
    else for (const k of ["min_on", "min_off", "per_hour"]) q.set(k, r.evidence[k]);
    const ok = latest("evidence");
    let d;
    try { ({ data: d } = await api("GET", `/analysis/${osc ? "oscillation" : "cycling"}?${q}`)); }
    catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    const at = (s) => BalerChart.fmtTime(s * 1000, true, d.tz);  // the point's zone, as its charts here
    const close = h("button", { class: "link small", type: "button", onclick: () => { box.hidden = true; } }, "close");
    const pick = r.point_ids.length > 1 ? h("select", { id: "evidence-point", onchange: (e) => showEvidence(r, f, e.target.value, 0, occ) },
      r.point_ids.map((p) => h("option", { value: p, selected: p === point }, p.split("~2F").pop()))) : null;
    const occPick = r.intervals.length > 1 ? h("label", { class: "small" }, "Occurrence ",
      h("select", { id: "evidence-occ", onchange: (e) => showEvidence(r, f, point, 0, +e.target.value) },
        r.intervals.map(([x, y], i) => h("option", { value: i, selected: i === occ }, `${at(x)} – ${at(y)}`)))) : null;
    const head = h("div", { class: "row wrap" }, h("h3", {}, `${r.rule} · ${d.dis || r.equip_dis}`), occPick, pick, close);
    const verdict = { hunting: "Hunting", cycling: "Short cycling", steady: "Steady in this span", too_coarse: "Can't judge" }[d.verdict] || d.verdict;
    const words = d.episodes.length
      ? h("ol", { class: "evidence-words" }, d.episodes.map((e, i) => h("li", { class: i === d.episode ? "on" : "" },
          h("span", { class: "muted" }, `${at(e.start)} – ${at(e.end)}: `), e.words,
          osc && d.episodes.length > 1 && i !== d.episode
            ? [" ", h("button", { class: "link small", type: "button", onclick: () => { ev.episode = i; loadEvidence(); } }, "show")] : null)))
      : null;
    const note = d.reason ? h("p", { class: d.verdict === "too_coarse" ? "warn small" : "muted small", id: "evidence-reason" }, d.reason) : null;
    const trend = h("div", { class: "chart evidence-trend", id: "evidence-trend" });
    const parts = [head, h("p", { id: "evidence-verdict" }, h("b", {}, verdict),
      osc ? (d.sampling && !d.reason ? ` · samples every ${Math.round(d.sampling.median_s)} s` : "") : ` · from the ${d.from}`), note, words, trend];
    let win = null;
    if (osc && d.spectrum) {
      win = h("div", { class: "chart evidence-window", id: "evidence-window" });
      parts.push(h("div", { class: "evidence-pair" },
        h("figure", {}, h("figcaption", { class: "small muted" }, "The clearest window, up close"), win),
        h("figure", {}, h("figcaption", { class: "small muted" }, "Its spectrum: how much of the swing repeats at each period"),
          spectrumSvg(d.spectrum))));
    }
    box.replaceChildren(...parts.filter(Boolean));
    const bands = d.episodes.map((e, i) => ({ start: e.start * 1000, end: e.end * 1000, strong: i === (d.episode || 0) }));
    const opts = { start: d.start * 1000, end: d.end * 1000, bands, zone: d.tz };
    if (osc) {
      BalerChart.draw(trend, [{ name: d.dis || "value", unit: d.unit || "", t: Float64Array.from(d.trend.t, (x) => x * 1000), v: Float64Array.from(d.trend.v) }], opts);
      if (win) BalerChart.draw(win, [{ name: d.dis || "value", unit: d.unit || "", t: Float64Array.from(d.window.t, (x) => x * 1000), v: Float64Array.from(d.window.v) }], { zone: d.tz });
    } else {
      const series = [{ name: "running", bool: true, t: Float64Array.from(d.trend.t, (x) => x * 1000), v: Float64Array.from(d.trend.on), step: true }];
      if (d.value) series.push({ name: d.dis || "value", unit: d.unit || "", t: Float64Array.from(d.value.t, (x) => x * 1000), v: Float64Array.from(d.value.v) });
      BalerChart.draw(trend, series, opts);
    }
  }
  // the spectrum as an SVG: period (log scale) across, power (relative to the median) up, the peak marked
  function spectrumSvg(sp) {
    const NS = "http://www.w3.org/2000/svg", W = 420, H = 170, L = 34, R = 10, T = 12, B = 26;
    const el = (tag, attrs, text) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); if (text != null) e.textContent = text; return e; };
    const pts = sp.period_min.map((p, i) => [p, sp.power[i]]).filter(([p]) => p > 0 && Number.isFinite(p)).sort((x, y) => x[0] - y[0]);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "spectrum", id: "evidence-spectrum", role: "img",
      "aria-label": `spectrum with its peak at ${sp.peak_min} minutes` });
    if (!pts.length) return svg;
    const p0 = Math.log(pts[0][0]), p1 = Math.log(pts[pts.length - 1][0]);
    const top = Math.max(...pts.map((x) => x[1]), 1);
    const X = (p) => L + ((Math.log(p) - p0) / Math.max(p1 - p0, 1e-9)) * (W - L - R);
    const Y = (v) => T + (1 - v / top) * (H - T - B);
    svg.append(el("rect", { x: L, y: T, width: W - L - R, height: H - T - B, class: "frame" }));
    for (const m of [1.5, 2, 3, 5, 10, 20, 30, 45, 60, 90]) {
      if (Math.log(m) < p0 || Math.log(m) > p1) continue;
      svg.append(el("line", { x1: X(m), x2: X(m), y1: T, y2: H - B, class: "grid" }));
      svg.append(el("text", { x: X(m), y: H - B + 13, "text-anchor": "middle", class: "tick" }, `${m}`));
    }
    svg.append(el("text", { x: (L + W - R) / 2, y: H - 2, "text-anchor": "middle", class: "tick" }, "period, minutes"));
    const times = (v) => (v >= 1000 ? "over 1000×" : `${Math.round(v)}×`);
    svg.append(el("text", { x: 4, y: T + 8, class: "tick" }, times(top) === "over 1000×" ? ">1000×" : times(top)));
    svg.append(el("polyline", { points: pts.map(([p, v]) => `${X(p).toFixed(1)},${Y(v).toFixed(1)}`).join(" "), class: "line" }));
    const pk = sp.peak_min, peakV = Math.max(...pts.filter(([p]) => Math.abs(p / pk - 1) < 0.1).map((x) => x[1]), 0);
    svg.append(el("line", { x1: X(pk), x2: X(pk), y1: T, y2: H - B, class: "peak" }));
    const right = X(pk) < (L + W - R) / 2;  // the label on the side with room
    svg.append(el("text", { x: right ? X(pk) + 5 : X(pk) - 5, y: T + 26, "text-anchor": right ? "start" : "end", class: "peak-label" },
      `peak ${pk < 10 ? pk.toFixed(1) : Math.round(pk)} min, ${times(peakV)} the background`));
    return svg;
  }
  // each rule keeps its own unsaved edit, with the rule as it was when the typing began: a rule carries no version
  let ruleBase = "";
  const ruleKey = () => `rule.${$("#rule-form").id.value || "new"}`;
  $("#rule-form").addEventListener("input", (ev) => draft(ruleKey(), { base: ruleBase, fields: typed(ev.currentTarget) }));
  function editRule(r, scroll = true) {
    const f = $("#rule-form");
    f.id.value = r ? r.id : "";
    f.name.value = r ? r.name : "";
    f.filter.value = r ? r.filter || "" : "";
    f.code.value = r ? r.code || "" : "";
    f.severity.value = r ? r.severity || "warning" : "warning";
    f.enabled.checked = r ? !!r.enabled : true;
    f.cost_per_hour.value = r && r.cost_per_hour != null ? r.cost_per_hour : "";
    f.form.value = r && r.form === "frame" ? "frame" : "window";
    f.lookback_min.value = r && r.lookback_min ? r.lookback_min : 60;
    $("#rule-form-msg").textContent = r ? `editing rule ${r.id}` : "new rule";
    // the code a re-install of its pack rule replaced (a person's edit): offered back; saving it is an edit
    const gone = r && r.replaced && r.replaced[0];
    if (gone) $("#rule-form-msg").append(" ", h("span", { class: "rule-replaced" },
      `Installing the pack again on ${fmtEpoch(gone.ts)} replaced this rule's code. `,
      h("button", { type: "button", class: "rule-restore", onclick: () => { f.code.value = gone.code; f.code.focus(); } },
        "Put the replaced code back in the editor")));
    ruleBase = JSON.stringify(typed(f));
    const key = ruleKey(), was = draft(key);
    if (was) {
      retype(f, was.fields);
      $("#rule-form-msg").replaceChildren(`Your unsaved ${r ? `changes to rule ${r.id} are` : "rule is"} back${r && was.base !== ruleBase ? "; the rule has been changed since you began them" : ""}. `,
        h("button", { type: "button", id: "rule-draft-drop", onclick: () => { draft(key, null); editRule(r); } }, "Discard"));
      ruleBase = was.base;
    }
    $("#rule-test-out").replaceChildren();
    $("#rule-compare-code").value = r ? r.code || "" : "";  // the saved version, ready to compare with an edit (#570)
    loadStored();
    if (scroll) f.scrollIntoView({ block: "nearest" });
  }
  $("#rule-new").addEventListener("click", () => { if (!$("#rule-form").id.value) draft("rule.new", null); editRule(null); });
  $("#rule-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const body = { name: f.name.value.trim(), filter: f.filter.value.trim(), code: f.code.value, severity: f.severity.value, enabled: f.enabled.checked,
                   cost_per_hour: f.cost_per_hour.value === "" ? null : Number(f.cost_per_hour.value), ...ruleShape(f) };
    if (f.id.value) body.id = isNaN(+f.id.value) ? f.id.value : +f.id.value;
    saveRule(f, body);
  });
  // a moved rule with a version waiting to be accepted: 409 naming it; replacing it is the person's choice
  async function saveRule(f, body) {
    changing("rules");
    const key = ruleKey();
    try {
      const { data } = await api("POST", "/rules", body);
      if (data && data.id != null) f.id.value = data.id;
      draft(key, null);
      // the form as the server keeps it and gives it back, so its next edit isn't taken for someone else's
      f.name.value = f.name.value.trim(); f.filter.value = f.filter.value.trim();
      if (f.cost_per_hour.value !== "") f.cost_per_hour.value = Number(f.cost_per_hour.value);
      f.lookback_min.value = ruleShape(f).lookback_min;
      ruleBase = JSON.stringify(typed(f));
      // #502: a new rule's past is not filled in by saving it; an edit's past is marked until it is judged again
      const fresh = body.id == null, moved = !!(data && data.calc);
      $("#rule-form-msg").replaceChildren(h("span", { class: "okc" }, "saved"), " ",
        moved ? h("span", { class: "small", id: "rule-saved-says" }, "A new version of its calculation: its past faults are worked out again before it is accepted.")
          : h("span", { class: "small", id: "rule-saved-says" }, fresh
            ? "Its past faults are not filled in: fault history has what it finds from now on. "
            : "Fault history it found before this edit is marked as from the previous version until it is judged again. ",
          h("button", { type: "button", class: "link", id: "rule-saved-backfill", onclick: () => $("#rule-backfill").click() }, "Backfill 30 days")));
      loadRules();
    } catch (e) {
      const pending = e.status === 409 && e.data && e.data.pending;
      const tried = e.status === 400 && e.data && e.data.tried;  // its sample failed at save (A8): what was tried
      $("#rule-form-msg").replaceChildren(...[h("span", { class: "error" }, e.message), " ",
        pending ? h("button", { type: "button", id: "rule-replace", onclick: () => saveRule(f, { ...body, replace: true }) },
          `Replace version ${pending}`) : null,
        tried ? h("button", { type: "button", id: "rule-override", onclick: async () => {
          const got = await uiDialog({ title: "Save anyway", ok: "Save, to be accepted",
            text: `It failed on ${tried.dis || tried.target}, ${tried.start} to ${tried.end}: ${tried.error}. Saved anyway, it waits ` +
                  "to be accepted, as any version. Say why the code is right (e.g. that sensor is dead).",
            fields: [{ name: "reason", label: "Reason" }] });
          if (got && got.reason.trim()) saveRule(f, { ...body, override: true, reason: got.reason.trim() });
        } }, "Save anyway…") : null,
        tried && tried.page ? [" ", h("a", { href: tried.page, id: "rule-tried-explain" }, "Explain what it tried")] : null]
        .flat().filter((x) => x != null));  // an absent part is left out, never printed as "null" (#503)
    }
  }
  // a rule over stored history: tested before saving, or its past faults stored after (POST /rules/.../backfill)
  // a value the server may leave out or send empty: never printed as null, undefined or NaN (#471)
  const shown = (x, d = "") => String(x == null || (typeof x === "number" && !Number.isFinite(x)) ? d : x);
  // what a rule's run judged, by unit (rule_verdict: the test, Run now and Backfill all answer it): the units it
  // judged and the ones it could not, with live judging's reason for each; its counts are of judged units only
  function ruleVerdict(v, faults) {
    if (!v || typeof v !== "object") return [];
    const judged = Array.isArray(v.judged) ? v.judged : [], nj = Array.isArray(v.not_judged) ? v.not_judged : [];
    const cost = faults && faults.totals && Number.isFinite(faults.totals.cost) && judged.length
      ? h("p", { class: "small" }, `Cost over the judged units: ${priced(faults.totals.cost, faults.totals.currency)}`) : null;
    return [
      ...(Array.isArray(v.says) ? v.says : []).filter((s) => s != null).map((s, i) => h("p", { class: i ? "small warn rule-verdict-nj" : "small rule-verdict-head" }, shown(s))),
      cost,
      judged.length ? h("table", { class: "grid small", id: "rule-judged" }, h("tbody", {},
        h("tr", {}, h("th", {}, "judged"), h("th", {}, "site"), h("th", {}, "in fault"), h("th", { class: "num" }, "hours"), h("th", {}, "")),
        judged.slice(0, 50).map((x) => h("tr", {}, h("td", {}, shown(x.dis)), h("td", {}, shown(x.site_dis)),
          h("td", {}, x.fault ? "yes" : "no"), h("td", { class: "num" }, Number.isFinite(x.hours) ? money(x.hours) : ""),
          h("td", { class: "muted" }, x.part ? `not judged part of the time: ${shown(x.part)}` : ""))))) : null,
      nj.length ? h("table", { class: "grid small", id: "rule-not-judged" }, h("tbody", {},
        h("tr", {}, h("th", {}, "not judged"), h("th", {}, "site"), h("th", {}, "why")),
        nj.slice(0, 50).map((x) => h("tr", {}, h("td", {}, shown(x.dis)), h("td", {}, shown(x.site_dis)),
          h("td", {}, shown(x.why, "not judged")))))) : null,
    ].filter(Boolean);
  }
  function historyResult(res, what) {
    const out = $("#rule-test-out");
    if (!res || typeof res !== "object" || !res.ok) {
      out.replaceChildren(h("p", { class: "error small" }, (res && typeof res === "object" && res.error != null ? shown(res.error) : "") || "failed"));
      return;
    }
    const steps = Number(res.steps);
    const head = `${what}: ${Number.isFinite(res.points) ? res.points : 0} points` + (Number.isFinite(steps) ? `, ${steps.toLocaleString()} steps` : "") +
      (Number.isFinite(res.seconds) ? ` in ${res.seconds}s` : "") +
      (Number(res.errors) > 0 ? `, ${shown(res.errors)} steps failed${res.first_error ? ` (${shown(res.first_error)})` : ""}` : "");
    const p = res.period && typeof res.period === "object" ? res.period : null;
    const charts = [];
    out.replaceChildren(...[h("p", { class: "small", id: "rule-history-msg" }, head),
      res.stopped ? h("p", { class: "warn small", id: "rule-history-stopped" }, shown(res.stopped)) : null,
      p && p.start_local && p.end_local ? h("p", { class: "small", id: "rule-history-period" }, `Judged ${shown(p.start_local)} to ${shown(p.end_local)}`) : null,
      ...ruleVerdict(res.verdict, res.faults), ...byUnit(res.by_unit, charts)].filter(Boolean));
    // #570: drawn once on the page (a chart takes its width from where it is)
    for (const [el, u] of charts) {
      const series = u.series.filter((s) => s && Array.isArray(s.t) && s.t.length && Array.isArray(s.v)).map((s) => ({
        name: shown(s.name, "point"), unit: shown(s.unit), bool: !!s.bool, step: !!s.bool, t: Float64Array.from(s.t, Number),
        v: Float64Array.from(s.v, (x) => (x == null ? NaN : Number(x))) }));
      const ts = series.flatMap((s) => [s.t[0], s.t[s.t.length - 1]]);
      BalerChart.draw(el, series, { start: p && Number.isFinite(p.start) ? p.start * 1000 : Math.min(...ts),
        end: p && Number.isFinite(p.end) ? p.end * 1000 : Math.max(...ts), zone: u.tz || undefined,
        bands: (Array.isArray(u.periods) ? u.periods : []).filter((x) => x && Number.isFinite(x.start) && Number.isFinite(x.end))
          .map((x) => ({ start: x.start * 1000, end: x.end * 1000, strong: true })) });
    }
  }
  // #570: each judged unit's fault periods in its site's clock (zone named) and its hours; a chart of what the rule
  // judged and read there, its fault periods shaded, for the first units (the server says how many)
  function byUnit(b, charts) {
    const units = b && typeof b === "object" && Array.isArray(b.units) ? b.units.filter((u) => u && typeof u === "object") : [];
    if (!units.length) return [];
    return [h("div", { id: "rule-units" }, h("h3", { class: "sub" }, "By unit"),
      b.says ? h("p", { class: "small muted", id: "rule-units-says" }, shown(b.says)) : null,
      ...units.map((u) => {
        const periods = Array.isArray(u.periods) ? u.periods.filter((x) => x && typeof x === "object") : [];
        const n = Number.isFinite(u.count) ? u.count : periods.length;
        const drawn = Array.isArray(u.series) && u.series.some((s) => s && Array.isArray(s.t) && s.t.length);
        const el = drawn ? h("div", { class: "chart rule-unit-chart" }) : null;
        if (el) charts.push([el, u]);
        return h("section", { class: "rule-unit" },
          h("p", { class: "small" }, h("b", {}, shown(u.dis, "unit")), u.site_dis ? `, ${shown(u.site_dis)}` : "",
            `: ${Number.isFinite(u.hours) ? money(u.hours) : "0"} h in fault, ${n} period${n === 1 ? "" : "s"}`,
            u.tz ? ` (times in ${shown(u.tz)})` : "", el ? "; the chart below shades them" : ""),
          periods.length ? h("table", { class: "grid small rule-periods" }, h("tbody", {},
            h("tr", {}, h("th", {}, "fault began"), h("th", {}, "ended"), h("th", { class: "num" }, "hours")),
            periods.map((x) => h("tr", {}, h("td", {}, shown(x.start_local)), h("td", {}, shown(x.end_local)),
              h("td", { class: "num" }, Number.isFinite(x.hours) ? money(x.hours) : ""))))) : null,
          n > periods.length ? h("p", { class: "small muted" }, `and ${n - periods.length} more not listed`) : null,
          el);
      }))];
  }
  // how the rule runs: sent the same way by Save and by the test over a period
  const ruleShape = (f) => ({ form: f.form.value, lookback_min: Math.max(1, Math.round(Number(f.lookback_min.value) || 60)) });
  const ruleTried = (f) => ({ name: f.name.value, filter: f.filter.value.trim(), code: f.code.value, severity: f.severity.value,
    ...ruleShape(f), cost_per_hour: f.cost_per_hour.value === "" ? null : Number(f.cost_per_hour.value) });
  // #570: the test's period: last 7, 30 or 90 days, all stored history, or from and to dates in the points' sites' zone
  function rulePeriod() {
    const v = $("#rule-period").value;
    if (v === "all") return { body: { all: true }, words: "All stored history" };
    if (v !== "dates") return { body: { days: Number(v) }, words: `Last ${v} days` };
    const from = $("#rule-from").value, to = $("#rule-to").value;
    if (!from || !to || to < from) return { error: "choose a from date and a to date on or after it" };
    const z = storedTz || undefined;  // the "to" day to its last second on that clock, plus one: right across a clock change
    return { body: { start: BalerChart.unwall(`${from}T00:00`, z) / 1000, end: BalerChart.unwall(`${to}T23:59:59`, z) / 1000 + 1 },
      words: `From ${from} to ${to}${z ? ` (${z})` : ""}` };
  }
  async function loadStored() {
    const f = $("#rule-form"), out = $("#rule-stored"), ask = ++storedAsk;
    $("#rule-dates").hidden = $("#rule-period").value !== "dates";
    if (codeNote() || !f.filter.value.trim()) { out.textContent = ""; return; }
    try {
      const { data } = await api("POST", "/rules/history-test", { filter: f.filter.value.trim(), extent: true });
      if (ask !== storedAsk) return;
      const s = data && data.stored && typeof data.stored === "object" ? data.stored : {};
      storedTz = s.tz || null;
      const n = Number.isFinite(s.points) ? s.points : 0;
      out.textContent = !n ? "No point matches this filter." : s.from_local
        ? `Stored history of the ${n} point${n === 1 ? "" : "s"} this rule matches goes back to ${s.from_local}.`
        : `Nothing is stored for the ${n} point${n === 1 ? "" : "s"} this rule matches.`;
      if (s.from_local) $("#rule-from").min = String(s.from_local).slice(0, 10);
    } catch (e) { if (ask === storedAsk) out.textContent = ""; }
  }
  $("#rule-period").addEventListener("change", loadStored);
  $("#rule-form").filter.addEventListener("change", loadStored);
  $("#rule-history").addEventListener("click", async () => {
    const f = $("#rule-form"), per = rulePeriod();
    if (per.error) { $("#rule-test-out").replaceChildren(h("p", { class: "error small" }, per.error)); return; }
    $("#rule-test-out").replaceChildren(h("p", { class: "muted small" }, `running over ${per.words.toLowerCase()}…`));
    try {
      const { data } = await api("POST", "/rules/history-test", { ...ruleTried(f), ...per.body });
      historyResult(data, per.words);
    } catch (e) { $("#rule-test-out").replaceChildren(h("p", { class: "error small" }, e.message)); }
  });
  // #570: the same period with another version (a second limit, or the saved version): two tests, then by unit the
  // hours in fault under each and the difference
  $("#rule-compare-saved").addEventListener("click", () => {
    const id = $("#rule-form").id.value, r = rules.find((x) => String(x.id) === String(id));
    if (!r) { $("#rule-form-msg").textContent = "a new rule has no saved version: save it first, or type the other version"; return; }
    $("#rule-compare-code").value = r.code || "";
  });
  $("#rule-compare-run").addEventListener("click", async () => {
    const f = $("#rule-form"), out = $("#rule-test-out"), other = $("#rule-compare-code").value, per = rulePeriod();
    if (!other.trim()) { out.replaceChildren(h("p", { class: "error small" }, "put the other version's code in the box first (a second limit, or the saved version)")); return; }
    if (per.error) { out.replaceChildren(h("p", { class: "error small" }, per.error)); return; }
    out.replaceChildren(h("p", { class: "muted small" }, `comparing the two versions over ${per.words.toLowerCase()}…`));
    try {
      const { data: a } = await api("POST", "/rules/history-test", { ...ruleTried(f), code: other, ...per.body });
      if (!a || typeof a !== "object" || !a.ok) { historyResult(a, "Other version"); return; }
      const p = a.period && Number.isFinite(a.period.start) && Number.isFinite(a.period.end) ? { start: a.period.start, end: a.period.end } : per.body;
      const { data: b } = await api("POST", "/rules/history-test", { ...ruleTried(f), ...p });
      if (!b || typeof b !== "object" || !b.ok) { historyResult(b, "This version"); return; }
      out.replaceChildren(...compared(a, b));
    } catch (e) { out.replaceChildren(h("p", { class: "error small" }, e.message)); }
  });
  function compared(a, b) {
    const hoursOf = (r) => {
      const m = new Map();
      for (const x of (r.verdict && Array.isArray(r.verdict.not_judged) ? r.verdict.not_judged : [])) if (x && x.equip) m.set(x.equip, { dis: x.dis, site: x.site_dis, hours: null });
      for (const u of (r.by_unit && Array.isArray(r.by_unit.units) ? r.by_unit.units : [])) if (u && u.equip) m.set(u.equip, { dis: u.dis, site: u.site_dis, hours: Number.isFinite(u.hours) ? u.hours : 0 });
      return m;
    };
    const A = hoursOf(a), B = hoursOf(b), keys = [...new Set([...A.keys(), ...B.keys()])];
    const cell = (x) => (x && x.hours != null ? money(x.hours) : "not judged");
    const sum = (m) => [...m.values()].reduce((s, x) => s + (x.hours || 0), 0);
    const p = a.period || {};
    return [
      h("p", { class: "small", id: "rule-compare-msg" }, `Compared over ${shown(p.start_local, "the period")} to ${shown(p.end_local, "now")}: `,
        `the other version ${money(sum(A))} h in fault, this version ${money(sum(B))} h, a difference of ${money(sum(B) - sum(A))} h`),
      ...[a, b].filter((r) => r.stopped).map((r) => h("p", { class: "warn small" }, `${r === a ? "Other" : "This"} version: ${shown(r.stopped)}`)),
      keys.length ? h("table", { class: "grid small", id: "rule-compare-table" }, h("tbody", {},
        h("tr", {}, h("th", {}, "unit"), h("th", {}, "site"), h("th", { class: "num" }, "hours, other version"),
          h("th", { class: "num" }, "hours, this version"), h("th", { class: "num" }, "difference")),
        keys.map((k) => {
          const x = A.get(k), y = B.get(k), z = x || y;
          const diff = x && y && x.hours != null && y.hours != null ? money(y.hours - x.hours) : "";
          return h("tr", {}, h("td", {}, shown(z.dis, k)), h("td", {}, shown(z.site)), h("td", { class: "num" }, cell(x)),
            h("td", { class: "num" }, cell(y)), h("td", { class: "num" }, diff));
        }))) : h("p", { class: "small muted" }, "Neither version judged any unit."),
    ];
  }
  $("#rule-backfill").addEventListener("click", async () => {
    const id = $("#rule-form").id.value;
    if (!id) { $("#rule-form-msg").textContent = "save the rule first, then backfill it"; return; }
    $("#rule-test-out").replaceChildren(h("p", { class: "muted small" }, "backfilling the last 30 days…"));
    changing("faults");
    try {
      const { data } = await api("POST", `/rules/${encodeURIComponent(id)}/backfill`, { days: 30 });
      historyResult(data, data && data.ok ? `Backfilled ${shown(data.stored, 0)} faults (replacing ${shown(data.replaced, 0)})` : "Backfill");
      loadFaults();
    } catch (e) { $("#rule-test-out").replaceChildren(h("p", { class: "error small" }, e.message)); }
  });
  $("#rule-test").addEventListener("click", () => {
    const id = $("#rule-form").id.value;
    if (!id) { $("#rule-form-msg").textContent = "save the rule first, then test it"; return; }
    testRule(id);
  });
  async function testRule(id) {
    const out = $("#rule-test-out");
    if ($("#rule-form").hidden === false && String($("#rule-form").id.value) !== String(id)) editRule(rules.find((r) => String(r.id) === String(id)));
    out.replaceChildren(h("p", { class: "muted small" }, "testing…"));
    try {
      const { data } = await api("POST", `/rules/${encodeURIComponent(id)}/test`);
      const m = data && Array.isArray(data.matches) ? data.matches : [];
      out.replaceChildren(...[
        data && data.error ? h("pre", { class: "error" }, String(data.error)) : null,
        h("p", { class: "small" }, data && data.ok ? `Now: ${m.length} point${m.length === 1 ? "" : "s"} would alarm` : "failed"),
        ...ruleVerdict(data && data.verdict),
        m.length ? h("div", { class: "tablewrap" }, h("table", { class: "grid" },
          h("tr", {}, h("th", {}, "point"), h("th", {}, "message")),
          m.slice(0, 500).map((x) => h("tr", {}, h("td", {}, x.point_dis || x.point_ref), h("td", {}, x.message || ""))))) : null,
      ].filter(Boolean));
    } catch (e) { out.replaceChildren(h("pre", { class: "error" }, e.message)); }
  }

  // ------------------------------------------------------------ console
  const EXAMPLES = [
    "read_all('ahu')",
    "his_read(read_all('bid==\"s1.ahu1.dat\"'), 'yesterday')",
    "df = his_read(read_all('point and equipRef->ahu and kind==\"Number\"'), '2026-06-01', '2026-07-01')\nrollup(df, '1D', 'mean')",
  ];
  let consoleInit = false, lastResult = null;
  function consoleDenied(why) {  // "": open
    $("#console-denied").textContent = why;
    $("#console-denied").hidden = !why;
    $("#console-body").hidden = !!why;
    if (why) $("#confinement").hidden = true;
  }
  function enterConsole() {
    // it runs any code, so it needs what saving code needs; the server refuses the run either way (#611)
    const why = user.may_save_code === false ? `You can't use the Console: ${user.code_refused}.` : "";
    consoleDenied(why);
    if (why) return;
    if (!consoleInit) {
      consoleInit = true;
      for (const ex of EXAMPLES) $("#examples").append(h("option", { value: ex }, ex.split("\n").pop().slice(0, 70)));
      $("#examples").addEventListener("change", (ev) => { if (ev.target.value) $("#code").value = ev.target.value; ev.target.value = ""; $("#code").focus(); });
      $("#history").addEventListener("change", (ev) => { if (ev.target.value) $("#code").value = ev.target.value; ev.target.value = ""; $("#code").focus(); });
      $("#code").addEventListener("keydown", codeKeys);
      $("#run").addEventListener("click", () => runCode());
      $("#fn-save").addEventListener("click", saveFunction);
      $("#from-axon").addEventListener("click", fromAxon);
      $("#chart-toggle").addEventListener("change", () => lastResult && renderResult(lastResult));
      if (!$("#code").value) $("#code").value = EXAMPLES[0];
    }
    fillHistory();
    loadFunctions();
    loadReference();
    showConfinement();
  }
  // the function reference (GET /script/reference: baler.single.console_ref, what the console itself exposes)
  let reference = null;
  async function loadReference() {
    const list = $("#ref-list");
    if (!reference) {
      try { reference = (await api("GET", "/script/reference")).data; } catch (e) {
        if (e.status !== 401) list.replaceChildren(h("p", { class: "error small" }, e.message));
        return;
      }
    }
    if (!$("#ref-find").dataset.bound) { $("#ref-find").dataset.bound = "1"; $("#ref-find").addEventListener("input", drawReference); }
    drawReference();
  }
  // one reference entry as a fold-out; `pick(code)` puts its example in an editor (none: the example is not offered)
  function refEntry(e, code, pick) {
    return h("details", { class: "ref", "data-name": e.name },
      h("summary", {}, h("code", {}, e.call), e.axon ? h("span", { class: "axon" }, ` ← Axon ${e.axon}`) : null),
      h("div", { class: "sum" }, e.summary),
      // #504: where it works, from the table the runtime is checked against (code_places)
      Array.isArray(e.where) && e.where.length ? h("div", { class: "small muted ref-where" }, `Works in: ${e.where.join("; ")}.`) : null,
      e.not_there ? h("div", { class: "small warn ref-not-there" }, e.not_there) : null,
      h("pre", pick ? { class: "mono", title: "put this example in the editor", onclick: () => pick(code) } : { class: "mono" }, code),
      e.writes ? h("div", { class: "warn small" }, "This example writes data (a point and its history).") : null);
  }
  function drawRef(list, q, entries, inRule, pick) {
    q = q.trim().toLowerCase();
    const rows = entries.filter((e) => !q || [e.name, e.axon || "", e.summary].some((x) => x.toLowerCase().includes(q)));
    list.replaceChildren(...rows.map((e) => refEntry(e, inRule ? e.rule_example || e.example : e.example, inRule || !e.rule ? pick : null)));
    if (!rows.length) list.replaceChildren(h("p", { class: "muted small" }, "No function matches."));
  }
  function drawReference() {
    drawRef($("#ref-list"), $("#ref-find").value, reference, false, (code) => { $("#code").value = code; $("#code").focus(); });
  }
  // #571: the functions a rule's code has, beside where a rule is written (admins, as the reference is)
  async function ruleFunctions(box, editor) {
    if (!reference) { try { reference = (await api("GET", "/script/reference")).data; } catch { box.hidden = true; return; } }
    box.hidden = false;
    const mine = reference.filter((e) => e.rule || e.rule_example);
    const list = h("div", { class: "ref-list" }), find = h("input", { type: "search", placeholder: "find: running, sib, occupied…", "aria-label": "find a function a rule can use" });
    const draw = () => drawRef(list, find.value, mine, true, (code) => { editor().value = code; editor().focus(); });
    find.addEventListener("input", draw);
    draw();
    box.replaceChildren(h("summary", {}, "Functions a rule can use"),
      h("p", { class: "muted small" }, "A rule's limits are in °F, Δ°F, inH₂O and cfm: a site that reads another unit is converted as its points are read. Click an example to put it in the code box; help('name') in the Console says the same."),
      find, list);
  }
  // what confines calc, rule, job and tile code on this node (admins): a missing layer is said, never silent
  async function showConfinement() {
    const el = $("#confinement");
    try {
      const cc = (await api("GET", "/script/confinement")).data;
      if (!cc) { el.hidden = true; return; }
      const missing = cc.missing.length;
      const off = missing === 1 ? "1 protection is" : `${missing} protections are`;
      el.className = "small " + (missing ? "warn" : "muted");
      el.replaceChildren(!cc.layers ? "Code in calculations, rules, jobs and dashboards is kept apart from the rest of this server. That is checked when the first code runs."
        : !missing ? "Code in calculations, rules, jobs and dashboards is kept apart from the rest of this server: every protection is on."
          : `Code in calculations, rules, jobs and dashboards should be kept apart from the rest of this server, but ${off} off. ` +
            (cc.policy === "refuse" ? "Code that anyone but an admin starts is refused." : "Code runs anyway."),
      " This limits mistakes; it does not make code you don't trust safe to run.",
      h("details", {}, h("summary", {}, "Technical details"), `${cc.summary}. Setting code_confinement: ${cc.policy}.`));
      el.hidden = false;
    } catch (e) { el.hidden = true; }
  }
  function codeKeys(ev) {
    const ta = ev.target;
    if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); runCode(); return; }
    if (ev.key === "Tab" && !ev.shiftKey && !ev.ctrlKey && !ev.altKey && !ev.metaKey) {
      ev.preventDefault();
      const s = ta.selectionStart, e = ta.selectionEnd;
      ta.setRangeText("    ", s, e, "end");
    }
  }
  const histKey = () => `baler.draft.${user.id}.console.history`;  // forgetDrafts clears it
  function history() { try { return JSON.parse(localStorage.getItem(histKey())) || []; } catch { return []; } }
  function fillHistory() {
    const sel = $("#history");
    sel.replaceChildren(h("option", { value: "" }, "History…"),
      ...history().map((c) => h("option", { value: c }, c.replace(/\s+/g, " ").slice(0, 70))));
  }
  function remember(code) {
    if (!user || !localStorage.getItem(TOKEN)) return;  // logged out meanwhile, here or in another tab
    const list = [code, ...history().filter((c) => c !== code)].slice(0, 50);
    localStorage.setItem(histKey(), JSON.stringify(list));
    fillHistory();
  }
  async function fromAxon() {
    const src = $("#code").value, who = user;
    if (!src.trim()) return;
    try {
      const { data } = await api("POST", "/script/axon", { axon: src });
      if (user !== who) return;  // signed out meanwhile: the answer is not for whoever is here now
      if (data.status === "failed") {
        $("#run-info").textContent = `Not converted: ${data.error}. The editor still holds your Axon.`;
        return;
      }
      remember(src);  // the Axon stays in History
      $("#code").value = data.python;
      $("#run-info").textContent = data.status === "converted"
        ? "Converted from Axon: check it, then Run."
        : `Partly converted: finish ${data.unmapped.map((f) => f + "()").join(", ")} by hand (marked # AXON).`;
      $("#code").focus();
    } catch (e) {
      if (user === who) $("#run-info").textContent = e.message;
    }
  }
  // a run that changes stored readings (derive_once again, his_write over existing timestamps) needs the reason,
  // for the audit: _apply refuses it without one ("say why the stored reading changes"), so ask, and run again with it
  const NEEDS_REASON = /say why the stored reading changes/;
  function askReason(code) {
    const input = h("input", { id: "run-reason", type: "text", size: 60, maxlength: 500,
      placeholder: "why the stored readings change (it goes in the audit)" });
    const go = h("button", { id: "run-reason-go", type: "button" }, "Run again with this reason");
    go.addEventListener("click", () => { if (input.value.trim()) runCode(input.value.trim(), code); else input.focus(); });
    input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") go.click(); });
    $("#out").prepend(h("div", { id: "run-reason-ask", class: "note" },
      h("p", {}, "This run changes readings already stored, which an admin does with a reason. Say why:"), input, " ", go));
    input.focus();
  }
  async function runCode(reason, again) {
    const code = again || $("#code").value, who = user;
    if (!code.trim()) return;
    if (!reason) remember(code);
    const btn = $("#run");
    btn.disabled = true;
    $("#run-info").textContent = "running…";
    const t = performance.now();
    try {
      const path = reason ? `/script/run?reason=${encodeURIComponent(reason)}` : "/script/run";
      const { data } = await api("POST", path, { code });
      if (user !== who) return;  // as in fromAxon
      lastResult = data;
      $("#run-info").textContent = `${data.ok ? "ok" : "error"}${data.axon && data.axon.ran ? " (ran as Axon)" : ""} · ${data.seconds ?? "?"} s run, ${((performance.now() - t) / 1000).toFixed(2)} s total`;
      renderResult(data);
      if (!data.ok && !reason && NEEDS_REASON.test(data.error || "")) askReason(code);
    } catch (e) {
      if (user !== who) return;
      if (e.status === 403) consoleDenied(e.message);
      $("#run-info").textContent = "";
      $("#out").replaceChildren(h("pre", { class: "error" }, e.message));
    } finally { btn.disabled = false; }
  }
  function renderResult(r) {
    const out = $("#out");
    const parts = [];
    if (r.axon && r.axon.ran) {
      parts.push(h("div", { class: "axon-ran small" }, "Ran as Axon, translated to this Python:",
        h("pre", { class: "mono" }, r.axon.python),
        h("button", { type: "button", onclick: () => { $("#code").value = r.axon.python; $("#code").focus(); } }, "Put the Python in the editor")));
    }
    for (const n of r.notes || []) parts.push(h("div", { class: "run-note small" }, n));
    if (r.axon && !r.axon.ran && r.axon.python) {
      parts.push(h("button", { type: "button", onclick: () => { $("#code").value = r.axon.python; $("#code").focus(); } }, "Put the Python draft in the editor"));
    }
    if (r.stdout) parts.push(h("pre", {}, r.stdout));
    if (!r.ok || r.error) parts.push(h("pre", { class: "error" }, [r.error, r.traceback].filter(Boolean).join("\n\n") || "failed"));
    $("#chart-toggle-wrap").hidden = !r.chartable;
    if (r.kind === "table") {
      if (r.chartable && $("#chart-toggle").checked) parts.push(resultChart(r));
      parts.push(h("div", { class: "small muted" }, `${(r.summary && r.summary.rows) ?? r.rows.length} rows × ${r.columns.length} columns${r.truncated ? ` (first ${r.rows.length} returned)` : ""}`));
      parts.push(resultGrid(r), h("button", { type: "button", id: "result-csv", onclick: () => saveCsv("console-result.csv", [
        [r.index_name || (r.chartable ? "Time" : ""), ...(r.tz ? ["Time zone"] : []), ...r.columns.map((c, j) => (r.units && r.units[j] ? `${c} (${r.units[j]})` : c))],
        ...r.rows.map((row, i) => [r.index ? r.index[i] : i, ...(r.tz ? [r.tz] : []), ...row.map((v) => (v && typeof v === "object" ? JSON.stringify(v) : v))])]) },
      `Download ${r.truncated ? `these ${r.rows.length} rows` : "this table"} (CSV)`));
    } else if (r.kind === "value") {
      parts.push(h("pre", {}, typeof r.value === "string" ? r.value : JSON.stringify(r.value, null, 2)));
    } else if (r.kind === "summary" && r.summary) {
      parts.push(h("pre", {}, JSON.stringify(r.summary, null, 2)));
    } else if (r.ok && !r.stdout) {
      parts.push(h("p", { class: "muted small" }, "(no result)"));
    }
    out.replaceChildren(...parts);
    if (r.kind === "table" && r.chartable && $("#chart-toggle").checked) drawResultChart(r);
  }
  const SHOW_ROWS = 1000;
  function cell(v) {
    if (v == null) return h("td", { class: "muted" }, "");
    if (typeof v === "number") return h("td", { class: "num" }, BalerChart.fmtNum(v));
    if (typeof v === "object") return h("td", { class: "mono" }, JSON.stringify(v));
    return h("td", {}, String(v));
  }
  function resultGrid(r) {
    const head = h("tr", {}, h("th", {}, r.index_name || ""), r.columns.map((c, j) => h("th", {}, r.units && r.units[j] ? `${c} (${r.units[j]})` : c)));
    const n = Math.min(r.rows.length, SHOW_ROWS);
    const body = [];
    for (let i = 0; i < n; i++) body.push(h("tr", {}, h("td", { class: "mono" }, r.index ? r.index[i] : i), r.rows[i].map(cell)));
    const wrap = h("div", { class: "tablewrap" }, h("table", { class: "grid" }, h("thead", {}, head), h("tbody", {}, body)));
    if (r.rows.length > n) return h("div", {}, wrap, h("div", { class: "muted small" }, `showing ${n} of ${r.rows.length} rows`));
    return wrap;
  }
  function resultChart() { return h("div", { class: "chart", id: "result-chart" }); }
  function drawResultChart(r) {
    const t = Float64Array.from(r.index, BalerChart.parse);
    const series = [];
    r.columns.forEach((c, j) => {
      const vals = r.rows.map((row) => row[j]).filter((x) => x != null);
      if (!vals.length || !vals.every((x) => typeof x === "number" || typeof x === "boolean")) return;
      const bool = vals.every((x) => typeof x === "boolean");
      const v = Float64Array.from(r.rows, (row) => (row[j] == null ? NaN : +row[j]));
      series.push({ name: c, unit: (r.units && r.units[j]) || "", bool, t, v });
    });
    BalerChart.draw($("#result-chart"), series, { zone: r.tz });
  }

  // saved functions
  async function loadFunctions() {
    const list = $("#fn-list");
    const ok = latest("functions");
    try {
      const { data } = await api("GET", "/script/functions");
      if (!ok()) return;
      list.replaceChildren(...(data.length ? data.map((f) => h("div", { class: "fn", title: "load into the editor", onclick: () => { $("#code").value = f.code; $("#code").focus(); } },
        h("div", { class: "body" }, h("div", { class: "mono" }, f.name), f.doc ? h("div", { class: "doc" }, f.doc) : null),
        h("button", { type: "button", title: "delete", onclick: async (ev) => {
          ev.stopPropagation();
          if (!(await askConfirm(`Delete function ${f.name}?`, "Delete"))) return;
          changing("functions");
          try { await api("DELETE", `/script/functions/${encodeURIComponent(f.name)}`); loadFunctions(); } catch (e) { notify(e.message); }
        } }, "×"))) : [h("p", { class: "muted small" }, "None yet. Write `def name(...):` and press Save as function; call it as fn.name(...).")]));
    } catch (e) {
      if (e.status !== 401 && ok()) list.replaceChildren(h("p", { class: "error small" }, e.message));
    }
  }
  async function saveFunction() {
    const code = $("#code").value;
    const m = code.match(/^def\s+([a-z_][A-Za-z0-9_]*)\s*\(/m);
    // #504: where fn.<name>(...) works, from the reference (code_places, the table the runtime is checked against)
    if (!reference) { try { reference = (await api("GET", "/script/reference")).data; } catch { /* said below without it */ } }
    const fnRef = (reference || []).find((e) => e.name === "fn") || {};
    const where = Array.isArray(fnRef.where) && fnRef.where.length ? ` It works in: ${fnRef.where.join("; ")}.` : "";
    const got = await uiDialog({ title: "Save as function", text: `Call it as fn.<name>(...).${where}${fnRef.not_there ? ` ${fnRef.not_there}` : ""} The code must define def <name>(...).`,
      fields: [{ name: "name", label: "Function name", value: m ? m[1] : "", mono: true },
               { name: "doc", label: "One-line description (optional)", value: "" }], ok: "Save" });
    if (!got) return;
    const name = got.name.trim(), doc = got.doc.trim();
    if (!name) { $("#run-info").textContent = "a function needs a name"; return; }
    changing("functions");
    try {
      await api("POST", "/script/functions", { name, code, doc });
      $("#run-info").textContent = `saved function ${name}`;
      loadFunctions();
    } catch (e) { $("#out").replaceChildren(h("pre", { class: "error" }, e.message)); }
  }

  // ------------------------------------------------------------ start
  // every sign-in comes through here: /auth/me says what a sign-in's own reply does not, the zone times show in
  let lastId;  // who was signed in on this page last: what they typed in the Console is not for anyone else
  // every period menu says its periods in words, from the one map
  function periodMenus() {
    $$("select[data-periods] option").forEach((o) => { if (Object.hasOwn(RANGE_WORDS, o.value)) o.textContent = RANGE_WORDS[o.value]; });
  }
  async function start() {
    periodMenus();
    if (!localStorage.getItem(TOKEN)) { showLogin(); return; }
    try {
      const { data } = await api("GET", "/auth/me");
      forgetDrafts(data.id);
      if (lastId !== data.id) { if (lastId !== undefined) $("#code").value = ""; lastId = data.id; }
      loggedIn(data);
    } catch (e) {
      if (e.status !== 401) { await showLogin(); $("#login-error").textContent = `Could not open your account: ${e.message}. Reload the page to try again.`; }
    }
  }
  // the build this server runs (BALER_VERSION), in the header on every screen; /health needs no login
  fetch("/health").then((r) => r.json()).then((j) => { $("#build-version").textContent = j.version || ""; })
    .catch(() => {});
  window.BalerUI = { ruleFunctions, esc, show, rangeSpec, hisArrays, sevClass, h, api, notify, askConfirm, uiDialog, download, isEditor, fmtEpoch, fmtIso, plural, priced,
    role: () => (user || {}).role, me: () => user, codeNote, draft, drafts, typed, retype, dataMark, siteGoal, DATA_ORDER, GOAL_ORDER,
    readAll, refVal, switchSites, switchHistory, switchChange, writeAuditLink, changing, latest, rangeWords, RANGE_WORDS };
  start();
})();
