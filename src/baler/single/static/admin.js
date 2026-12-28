// The admins' pages over the whole server: the audit, the system, and security and network. Built with h() only: nothing a user typed, or the server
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

  // ------------------------------------------------------------ system (#554)
  const gb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${(n / 1e6).toFixed(1)} MB`);
  const card = (title, ...kids) => h("div", { class: "card" }, h("h2", { class: "sub" }, title), ...kids);
  const line = (warn, ...text) => h("p", warn ? { class: "warn" } : {}, ...text);
  const link = (url, text) => h("a", { href: url, target: "_blank", rel: "noopener" }, text);
  function updateLines(u) {
    if (!u) return [line(false, "Not checked. Baler never asks by itself: the button asks GitHub once, and sends nothing about this server.")];
    if (u.error) return [line(true, `${u.error}.`)];
    return [line(u.newer, u.newer ? `Version ${u.latest} is available. ` : u.newer === false ? "This is the newest version. " : `The newest version is ${u.latest}; this build has no release number to compare. `,
      link(u.url, "Release notes"), `. Checked ${when(u.at)}.`),
    u.commit ? line(false, "To check a download is that release, its checksum (the git commit) must be ", h("code", {}, u.commit), ": run ", h("code", {}, "git rev-parse HEAD"), " in it.") : ""];
  }
  async function system() {
    const ok = latest("system"), box = $("#system-body");
    let s;
    try { s = (await api("GET", "/system")).data; } catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    const b = s.backup.backup, r = s.backup.restore;
    const update = h("div", { id: "system-update" }, updateLines(s.update));
    box.replaceChildren(
      card("Backups", b ? line(false, `Last backup: ${when(b.at)} (${b.file}, ${gb(b.bytes)}).`)
        : line(true, "Backups are not set up: none has been made with Baler's own backup command. A copy made another way isn't seen here."),
      r ? line(!r.ok, `Last tested restore: ${when(r.at)}, ${r.ok ? "every file and count matched" : "it did NOT match: don't rely on that backup"} (${r.file}).`)
        : line(true, "No restore has been tested. A backup is only known to work once it has been restored."),
      h("p", { class: "small" }, "The steps are under How to back up and restore, below.")),
      card("Version", line(false, `This is version ${s.version}. `, link(s.notes, "Release notes"), "."), update,
        h("button", { type: "button", id: "system-check", onclick: async (ev) => {
          ev.target.disabled = true;
          try { update.replaceChildren(...updateLines((await api("POST", "/system/update-check")).data)); } catch (e) { notify(e.message); }
          ev.target.disabled = false;
        } }, "Check for an update")),
      card("Disk", line(s.disk.low, `${gb(s.disk.free)} free of ${gb(s.disk.total)}${s.disk.low ? ": less than a tenth is left" : ""}. Baler's data is ${gb(s.disk.data)}, in `, h("code", {}, s.disk.path), ".")),
      card("Services", grid("system-services", ["Service", "State", "Detail"], s.services.map((x) => [x.name,
        x.state === "problem" ? h("span", { class: "warn" }, "problem") : x.state, x.detail]))),
      card("How long data is kept", grid("system-retention", ["Data", "Kept"], s.retention.map((x) => [x.what, x.kept]))));
  }

  // ------------------------------------------------------------ security and network (#553)
  async function security() {
    const ok = latest("security"), box = $("#security-body");
    $("#security-csv").onclick = () => download("/security.csv", "security-and-network.csv");
    let s;
    try { s = (await api("GET", "/security")).data; } catch (e) { if (ok()) box.replaceChildren(h("p", { class: "error small" }, e.message)); return; }
    if (!ok()) return;
    const onOff = (x) => (x ? "on" : "off"), now = { true: "listening", false: "not listening" };
    box.replaceChildren(
      card("Remote access", line(false, s.remote_access)),
      card("Controls", grid("security-controls", ["Control", "Value"], s.controls.map((c) => [c.name, c.value]))),
      card("Ports", grid("security-ports", ["Port", "Direction", "Protocol", "Number", "Address", "Set to", "Now", "For"],
        s.ports.map((p) => [p.name, p.direction, p.protocol, p.port, p.address, onOff(p.on), now[p.now] || "not known here", p.for]))),
      card("Destinations this server can call out to", grid("security-out", ["Destination", "Host", "Port", "Set to", "For", "Sends"],
        s.destinations.map((d) => [d.name, d.host || "not set", d.port, onOff(d.on), d.for, d.sends]))),
      card("Listening and connected now", s.live === null ? line(false, "This system does not say.") : grid("security-live", ["State", "Direction", "Protocol", "Address", "Port", "How many"],
        s.live.map((x) => [x.state, x.direction || "in", x.protocol, x.remote || x.address, x.port || x.remote_port, x.count])),
      h("p", { class: "muted small" }, "Seen from inside this server: a container or a proxy in front of it can publish other ports.")),
      card("Where data is stored", grid("security-storage", ["Data", "Where", "Note"], s.storage.map((x) => [x.what, x.where, x.note]))),
      card("Compared with", ...s.basis.map((b) => line(false, h("b", {}, b.name), ` ${b.says}`))));
  }

  window.BalerAdmin = { audit, system, security };
})();
