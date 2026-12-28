// The admins' pages over the whole server: the audit. Built with h() only: nothing a user typed, or the server
// sent, goes into innerHTML.
(function () {
  "use strict";
  const UI = window.BalerUI;
  const { h, api, notify } = UI;
  const $ = (sel) => document.querySelector(sel);
  const gen = {};
  const latest = (k) => { const g = (gen[k] = (gen[k] || 0) + 1); return () => gen[k] === g; };
  const when = UI.fmtEpoch;
  const grid = (id, heads, rows) => h("table", { class: "grid small wrap-cells", id }, h("thead", {}, h("tr", {}, heads.map((x) => h("th", {}, x)))),
    h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, c ?? ""))))));

  async function download(path, name) {  // the sign-in, which a plain link can't carry
    try {
      const res = await fetch(path, { headers: { Authorization: `Bearer ${localStorage.getItem("baler.token")}` } });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      const a = h("a", { href: URL.createObjectURL(await res.blob()), download: name });
      document.body.append(a); a.click(); a.remove();
    } catch (e) { notify(e.message); }
  }

  // ------------------------------------------------------------ audit (#551)
  const auditQuery = () => {
    const f = $("#audit-form"), q = new URLSearchParams();
    for (const k of ["kind", "who", "from", "to"]) if (f[k].value.trim()) q.set(k, f[k].value.trim());
    return q;
  };
  async function loadAudit() {
    const ok = latest("audit"), list = $("#audit-list");
    let got;
    try { got = (await api("GET", `/audit?${auditQuery()}`)).data; } catch (e) { if (ok()) list.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    const sel = $("#audit-form").kind;
    if (sel.options.length === 1) sel.append(...Object.entries(got.kinds).map(([k, v]) => h("option", { value: k }, v)));
    list.replaceChildren(got.rows.length ? grid("audit-rows", ["When", "Kind", "Who", "From", "What", "About", "Before", "After", "Note"],
      got.rows.map((r) => [when(r.ts), got.kinds[r.kind], r.who, r.ip, r.event, r.about, r.before, r.after, r.note]))
      : h("p", { class: "muted small" }, "Nothing matches."),
    got.rows.length >= 200 ? h("p", { class: "muted small" }, "The newest 200 are shown. Choose dates for earlier ones, or download them.") : "");
  }
  async function loadForwarding() {
    const ok = latest("forwarding"), f = $("#syslog-form"), msg = $("#syslog-msg");
    let got;
    try { got = (await api("GET", "/audit/forwarding")).data; } catch (e) { if (ok()) msg.textContent = e.message; return; }
    if (!ok()) return;
    for (const k of ["host", "port", "protocol"]) f[k].value = got.syslog[k];
    $("#syslog-test").disabled = !got.syslog.host;
    $("#syslog-state").textContent = !got.syslog.host ? "Off: nothing is sent." : got.error ? `Not sent since ${when(got.error_at)}: ${got.error}. It is tried again until it goes.`
      : got.sent_at ? `Last sent ${when(got.sent_at)}.` : "On: entries are sent as they are made.";
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      msg.textContent = "";
      try {
        await api("PATCH", "/settings", { syslog: { host: f.host.value.trim(), port: Number(f.port.value), protocol: f.protocol.value } });
        notify(f.host.value.trim() ? "Saved: new entries are sent from now on." : "Saved: nothing is sent.", "done");
      } catch (e) { msg.textContent = e.message; return; }
      loadForwarding();
    };
    $("#syslog-test").onclick = async () => {
      msg.textContent = "";
      try { notify((await api("POST", "/audit/forwarding/test")).data.note, "done"); } catch (e) { msg.textContent = e.message; }
    };
  }
  function audit() {
    $("#audit-form").onsubmit = (ev) => { ev.preventDefault(); loadAudit(); };
    $("#audit-csv").onclick = () => download(`/audit.csv?${auditQuery()}`, "audit.csv");
    loadAudit();
    loadForwarding();
  }

  window.BalerAdmin = { audit };
})();
