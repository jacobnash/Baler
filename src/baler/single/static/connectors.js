// The Connectors page's figures and forms beyond connecting (app.js draws the page): how many messages a minute the
// BACnet driver sends, estimated and measured, with a limit for each network.
(function () {
  "use strict";
  const { h, api, notify, plural, uiDialog, fmtEpoch, readAll, refVal, switchSites, switchChange, writeAuditLink, changing, latest } = window.BalerUI;
  const admin = () => window.BalerUI.role() === "admin";

  // What the BACnet driver does (Windrow): the points of a device that are due together go in one read of several
  // values, as many as its answer can hold; a point with change of value is subscribed again every 150 s and still
  // read every 300 s as a check; what is commanding an output or a value is read every 60 s, 8 points at a time.
  const COMMANDABLE = /^(analog|binary|multi-state)-(output|value),/;
  const batchOf = (apdu, max) => Math.max(1, Math.min(max || 50, apdu ? Math.floor((apdu - 8) / 36) : 40));
  // requests a minute to one device for these connections to it (each: points, poll_interval, ...). `single`: as if the
  // device answered one value at a time. Two connections to a device share its reads.
  function rate(conns, single) {
    const due = new Map(), held = new Set();  // interval -> the objects read then
    let batch = 50, renew = 0;
    for (const c of conns) {
      batch = c.read_multiple === false || single ? 1 : Math.min(batch, batchOf(c.max_apdu, c.read_multiple_max));
      for (const p of c.points) {
        const cov = p.subscribe_cov ?? c.subscribe_cov, every = cov ? c.cov_poll_interval || 300 : p.poll_interval || c.poll_interval;
        if (!due.has(every)) due.set(every, new Set());
        due.get(every).add(p.object_identifier);
        if (cov) renew += 60 / 150;
        if (COMMANDABLE.test(p.object_identifier)) held.add(p.object_identifier);
      }
    }
    let n = renew + Math.ceil(held.size / Math.min(8, batch));
    for (const [every, objs] of due) n += (Math.ceil(objs.size / batch) * 60) / every;
    return n;
  }
  const whole = (n) => (n >= 10 || !n ? Math.round(n).toLocaleString() : n.toFixed(1));
  const perMinute = (conns, single) => whole(rate(conns, single));
  // "5:12" is device 12 on network 5, behind a router; an address with no number is on the network this server is on
  const networkOf = (c) => (/^(\d+):/.exec(c.device_address) || ["", ""])[1];
  const networkName = (n) => (n ? `network ${n}` : "this server's network");
  function byNetwork(conns) {
    const nets = {};
    for (const c of conns) { const n = networkOf(c); ((nets[n] = nets[n] || {})[c.device_address] = nets[n][c.device_address] || []).push(c); }
    return nets;
  }
  const total = (devices) => Object.values(devices || {}).reduce((sum, cs) => sum + rate(cs), 0);

  // under the connect form: what the ticked points add
  function estimateNote(el, next, conns, limits) {
    const net = networkOf(next), limit = (limits || {})[net];
    const now = total(byNetwork(conns)[net]), then = total(byNetwork([...conns, next])[net]);
    const cov = next.points.filter((p) => p.subscribe_cov).length;
    el.replaceChildren(...(!next.points.length ? ["No points ticked."] : [
      `About ${perMinute([next])} messages a minute to this device`, cov ? `, plus one for each change of ${plural(cov, "point")} on change of value` : "",
      ` (${perMinute([next], true)} if it can only answer one value at a time). With what is read already, ${networkName(net)} would carry about ${whole(then)} a minute; now ${whole(now)}. `,
      limit && then > limit ? h("strong", { class: "warn", id: "learn-over" }, `That passes the limit of ${whole(limit)} set for ${networkName(net)}. Read fewer points, or less often.`) : ""]));
  }

  // the card under the connections: each network's estimate against its limit, and what was measured
  function loadCard(card, conns, st, reload) {
    card.hidden = !conns.length;
    if (!conns.length) return;
    const nets = byNetwork(conns), limits = (st.settings || {}).limits || {}, m = st.load;
    const asked = conns.reduce((n, c) => n + c.points.filter((p) => p.subscribe_cov ?? c.subscribe_cov).length, 0);
    const failing = conns.reduce((n, c) => n + ((c.poll_status || {}).failing_count || 0), 0);
    const limitForm = (n) => {
      const f = h("form", { class: "row" }, h("input", { name: "limit", type: "number", min: 1, step: 1, value: limits[n] ?? "", placeholder: "none", style: "width:6em", "aria-label": `Limit for ${networkName(n)}` }),
        h("button", { type: "submit" }, "Set"));
      f.onsubmit = async (e) => {
        e.preventDefault();
        try { await api("POST", "/connectors/bacnet", { limits: { ...limits, [n]: f.limit.value ? Number(f.limit.value) : null } }); notify("Limit saved", "done"); reload(); }
        catch (e2) { notify(e2.message); }
      };
      return f;
    };
    const rows = Object.keys(nets).sort((a, b) => a - b).map((n) => {
      const sum = total(nets[n]), over = limits[n] && sum > limits[n];
      return h("tr", { "data-network": n, class: over ? "over" : "" }, h("td", {}, networkName(n)), h("td", { class: "num" }, String(Object.keys(nets[n]).length)),
        h("td", { class: "num" }, whole(sum)), h("td", {}, admin() ? limitForm(n) : limits[n] ? whole(limits[n]) : "none"),
        h("td", { class: over ? "warn" : "small" }, over ? "over the limit: read fewer points, or less often" : ""));
    });
    card.replaceChildren(h("h2", { class: "sub" }, "BACnet traffic"),
      h("table", { class: "grid", id: "load-networks" }, h("tr", {}, ["network", "devices", "messages a minute (estimate)", "limit", ""].map((x) => h("th", {}, x))), ...rows),
      h("p", { id: "load-measured" }, m ? [h("strong", {}, `Measured: ${whole(m.per_minute)} messages a minute`), ` over the last ${m.seconds < 90 ? `${m.seconds} s` : plural(Math.round(m.seconds / 60), "minute")}, all networks together. `,
        m.by.read_property_multiple > 0 ? `Reads of several points in one message: ${whole(m.by.read_property_multiple)} a minute. ` : "No read of several points in one message in that time. ",
        m.by.read_property > 0 ? `Reads of one point: ${whole(m.by.read_property)} a minute. ` : "",
        asked ? `Change of value: ${m.cov_live ?? 0} of ${plural(asked, "point")} subscribed, ${whole(m.by.cov_notifications)} changes a minute. ` : "",
      ] : "Measured: not yet (about half a minute after the driver starts).",
      failing ? h("span", { class: "warn" }, `${plural(failing, "point")} not answering.`) : m ? "No point is failing to answer." : ""),
      h("p", { class: "small muted" }, "The estimate takes a device's answer to hold 40 points. A message is one request this server sends (the device answers each) or one change a device sends. The driver counts them for all devices together, not for each. " +
        "How much a network can carry depends on its slowest part: Johnson Controls' Metasys BACnet Controller Integration Technical Bulletin is one source of guidance. A limit only warns; it stops nothing."));
  }

  // a point asked for by change of value that is polled instead. The driver names the object and not its controller, so
  // a point is only named where no other connection has the same object
  function covNote(c, conns, st) {
    const cov = (x) => x.points.filter((p) => (p.subscribe_cov ?? x.subscribe_cov) && (st.cov_polled || {})[p.object_identifier]);
    const mine = cov(c), sure = mine.filter((p) => conns.filter((x) => cov(x).some((q) => q.object_identifier === p.object_identifier)).length === 1);
    if (!mine.length) return "";
    const why = (p) => `${p.dis || p.label}: ${st.cov_polled[p.object_identifier] === "refused" ? "its controller doesn't send its changes" : "asking for its changes failed (tried again)"}, so it is polled every ${p.poll_interval || c.poll_interval} s`;
    return h("div", { class: "small warn cov-polled" }, sure.map(why).join("; "),
      mine.length > sure.length ? ` ${plural(mine.length - sure.length, "point")} may be polled instead of on change of value: the driver doesn't say which controller refused.` : "");
  }

  // how a running connection's points are read, filtered and set many at once; saved as one change to the connection
  const setting = (c, p) => {
    const cov = p.subscribe_cov ?? c.subscribe_cov, change = typeof p.his_collect_cov === "number" ? p.his_collect_cov : null;
    const gap = p.his_collect_cov != null ? p.his_collect_cov_rate_limit : p.his_collect_interval;
    return [cov ? "change of value" : `every ${p.poll_interval || c.poll_interval} s`, change ? `change of ${change} or more` : "", gap ? `at most one every ${gap} s` : ""].filter(Boolean).join(", ");
  };
  function readingForm(tr, c, reload) {
    const next = tr.nextElementSibling;
    if (next && next.classList.contains("map-row")) { next.remove(); return; }
    const pts = c.points.map((p) => ({ ...p })), was = c.points.map((p) => setting(c, p));
    const rows = pts.map((p, i) => h("tr", { class: "pt" }, h("td", {}, h("input", { type: "checkbox", name: "pick", value: i, "aria-label": p.dis || p.label })),
      h("td", {}, p.dis || p.label), h("td", { class: "mono small" }, p.object_identifier), h("td", { class: "now" }, was[i])));
    const num = (name, label, title) => h("label", { title }, label + " ", h("input", { name, type: "number", min: 0, step: "any", style: "width:5em" }));
    const f = h("form", { class: "reading-form" },
      h("div", { class: "row wrap" }, h("label", {}, "Show ", h("input", { name: "filter", type: "search", placeholder: "part of a name or object", size: 20 })),
        h("button", { type: "button", class: "all" }, "Tick all shown"), h("button", { type: "button", class: "none" }, "Untick all")),
      h("table", { class: "grid small" }, h("tr", {}, ["", "point", "object", "read"].map((x) => h("th", {}, x))), ...rows),
      h("div", { class: "row wrap" }, h("strong", {}, "For the ticked points: "),
        h("label", {}, "read by ", h("select", { name: "how" }, h("option", { value: "" }, "leave"), h("option", { value: "poll" }, "polling"), h("option", { value: "cov" }, "change of value"))),
        num("every", "every (s)", "how often a polled point is read"),
        num("change", "store a change of at least", "in the point's own unit; 0 takes it off"),
        num("gap", "store at most one every (s)", "0 takes it off"), h("button", { type: "button", class: "set" }, "Set")),
      h("p", { class: "small muted" }, "Boxes left empty change nothing. The last two limit what is stored, not what is sent. With a smallest change, a steady value isn't stored again until it moves, so the point can look as if it stopped."),
      h("p", { class: "small reading-load" }),
      h("div", { class: "row" }, h("button", { type: "submit", class: "primary", disabled: true }, "Save"), h("span", { class: "small reading-msg" })));
    const say = (t) => { f.querySelector(".reading-msg").textContent = t; };
    const draw = () => {
      let n = 0;
      pts.forEach((p, i) => { const s = setting(c, p), td = rows[i].querySelector(".now"), diff = s !== was[i]; n += diff; td.replaceChildren(diff ? h("strong", {}, s) : s, diff ? ` (now ${was[i]})` : ""); });
      f.querySelector("[type=submit]").disabled = !n;
      f.querySelector("[type=submit]").textContent = n ? `Save ${plural(n, "point")}` : "Save";
      f.querySelector(".reading-load").textContent = `About ${perMinute([{ ...c, points: pts }])} messages a minute to this device; now ${perMinute([c])}.`;
    };
    f.filter.oninput = () => { const q = f.filter.value.trim().toLowerCase(); rows.forEach((r, i) => { r.hidden = !!q && !`${pts[i].dis || ""} ${pts[i].label} ${pts[i].object_identifier}`.toLowerCase().includes(q); }); };
    f.filter.onkeydown = (e) => { if (e.key === "Enter") e.preventDefault(); };
    f.querySelector(".all").onclick = () => rows.forEach((r) => { if (!r.hidden) r.querySelector("input").checked = true; });
    f.querySelector(".none").onclick = () => rows.forEach((r) => { r.querySelector("input").checked = false; });
    f.querySelector(".set").onclick = () => {
      const picked = pts.filter((_, i) => rows[i].querySelector("input").checked);
      if (!picked.length) { say("Tick the points to set."); return; }
      if (!f.how.value && !f.every.value && !f.change.value && !f.gap.value) { say("Choose what to set."); return; }
      if (f.every.value && Number(f.every.value) < 1) { say("Points are read every 1 s at the most."); return; }
      for (const p of picked) {
        if (f.how.value) p.subscribe_cov = f.how.value === "cov";
        if (f.every.value) p.poll_interval = Number(f.every.value);
        const change = f.change.value ? Number(f.change.value) : typeof p.his_collect_cov === "number" ? p.his_collect_cov : 0;
        const gap = f.gap.value ? Number(f.gap.value) : (p.his_collect_cov != null ? p.his_collect_cov_rate_limit : p.his_collect_interval) || 0;
        if (!f.change.value && !f.gap.value) continue;
        const any = p.his_collect_cov === true && !change;  // stored on any change, as it was
        for (const k of ["his_collect_cov", "his_collect_cov_rate_limit", "his_collect_interval"]) delete p[k];
        if (change || any) p.his_collect_cov = change || true;
        if (gap) p[change || any ? "his_collect_cov_rate_limit" : "his_collect_interval"] = gap;
      }
      say(""); draw();
    };
    f.onsubmit = async (e) => {
      e.preventDefault();
      try {
        // whoever else changed this connection meanwhile isn't overwritten
        const now = (await api("GET", "/connectors/bacnet/api/connections")).data.find((x) => x.id === c.id);
        if (!now || JSON.stringify(now.points) !== JSON.stringify(c.points)) { say("This connection was changed by someone else since: open it again."); return; }
        await api("PATCH", "/connectors/bacnet/api/connections/" + c.id, { points: pts });
      } catch (e2) { say(e2.message); return; }
      notify("Saved: reading goes on with the new settings", "done"); reload();
    };
    draw();
    tr.after(h("tr", { class: "map-row" }, h("td", { colspan: 7 }, f)));
  }

  // ---- read-only, or commands on, for each site (#543). The switch and its rules are the server's (POST /writes/sites):
  // it belongs to a connector, so a site is read-only when every connector that serves it has commands off
  const onOf = (serving) => serving.filter((st) => st.enabled);
  const stateWord = (serving) => (onOf(serving).length ? "Commands on" : "Read-only");
  const sinceText = (site, serving) => serving.map((st) => (st.hard_off ? "commands are switched off on the whole server"
    : st.changed_at ? `since ${fmtEpoch(st.changed_at, (st.serves.find((x) => x.id === site.id) || {}).tz)}, by ${st.changed_by || "?"}: ${st.reason || "no reason given"}`
    : "commands were never turned on")).join("; ") || "nothing here can carry a command to its equipment";
  async function makeReadOnly(site, serving, reload) {
    const on = onOf(serving);
    const got = await uiDialog({ title: `Make ${site.dis} read-only`, ok: "Make read-only", danger: true, fields: [{ name: "reason", label: "Reason", value: "" }],
      text: [`Nothing new can be commanded at ${[...new Set(on.map(switchSites))].join(", and ")}. That covers commands to points, schedules, and controllers' own settings: this server also stops receiving their alarms. What is held can still be ended. Why? It goes in the `, writeAuditLink(), "."] });
    if (!got) return;
    changing("ctl");
    for (const st of on) {
      try {
        const { data } = await api("POST", "/writes/sites", { site: st.site, enabled: false, reason: got.reason });
        if (data.alarms_pending !== false) notify("Commands are off. " + data.alarms);
      } catch (e) { notify(e.message); break; }
    }
    reload();
  }
  function siteState(site, serving, reload) {  // for a site's own page
    return [h("p", { class: "site-state" }, h("strong", { class: onOf(serving).length ? "warn" : "" }, stateWord(serving)), ` (${sinceText(site, serving)}). `,
      onOf(serving).length > 1 && admin() ? h("button", { type: "button", class: "make-read-only", onclick: () => makeReadOnly(site, serving, reload) }, "Make read-only") : null, " ",
      h("button", { type: "button", class: "statement", onclick: () => statement(site, serving) }, "Statement…"))];
  }
  async function sitesCard(card) {  // every site, on the Connectors page
    const ok = latest("sites-state");
    let sites, sts;
    try { [sites, sts] = await Promise.all([readAll("site"), api("GET", "/writes/sites")]); } catch { return; }
    if (!ok()) return;
    card.hidden = !sites.rows.length;
    const reload = () => sitesCard(card);
    card.replaceChildren(h("h2", { class: "sub" }, "Read-only or commands on"),
      h("table", { class: "grid", id: "sites-state" }, h("tr", {}, ["site", "state", "", ""].map((x) => h("th", {}, x))), ...sites.rows.map((r) => {
        const site = { id: refVal(r.id), dis: r.dis || refVal(r.id) }, serving = sts.data.filter((st) => st.serves.some((x) => x.id === site.id));
        return h("tr", { "data-site": site.dis }, h("td", {}, site.dis), h("td", { class: onOf(serving).length ? "warn" : "okc" }, stateWord(serving)), h("td", { class: "small" }, sinceText(site, serving)),
          h("td", {}, onOf(serving).length && admin() ? h("button", { type: "button", class: "make-read-only", onclick: () => makeReadOnly(site, serving, reload) }, "Make read-only") : null, " ",
            h("button", { type: "button", class: "statement", onclick: () => statement(site, serving) }, "Statement…")));
      })));
  }
  // one page for whoever is responsible for the network: what is contacted there, and whether anything can be written
  async function statement(site, serving) {
    const get = (path) => api("GET", path).then((r) => r.data).catch(() => null);
    const [eq, st, conns, modbus, ...audits] = await Promise.all([readAll("equip and windrowSite").catch(() => ({ rows: [] })), get("/connectors"),
      get("/connectors/bacnet/api/connections"), get("/connectors/bacnet/api/modbus/connections"),
      ...serving.map((x) => (Array.isArray(window.BalerUI.me().sites) ? null : get(`/writes/audit?limit=200&site=${encodeURIComponent(x.site)}`)))]);
    const z = ((serving[0] || { serves: [] }).serves.find((x) => x.id === site.id) || {}).tz;
    const own = (st && st.settings) || {}, idOf = (c) => "urn:equip:" + c.topic_prefix.replace(/\//g, "~2F");
    const here = eq.rows.filter((r) => r.siteRef && refVal(r.siteRef) === site.id);
    const table = (cls, head, rows) => h("table", { class: "grid small " + cls }, h("tr", {}, head.map((x) => h("th", {}, x))), ...rows.map((r) => h("tr", {}, r.map((x) => h("td", {}, x)))));
    const devices = here.map((r) => {
      const c = (conns || []).find((x) => idOf(x) === refVal(r.id)), m = (modbus || []).find((x) => idOf(x) === refVal(r.id));
      return [r.dis || refVal(r.id), ...(c ? [`BACnet device ${c.device_instance}`, c.device_address, networkName(networkOf(c)), String(c.points.length), c.forward_alarms ? "yes" : "no"]
        : m ? ["Modbus", `${m.host}:${m.port || 502}`, "IP", String((m.points || []).length), "no"] : [conns ? "not read by this server now" : "not known: the driver didn't say, or your account can't see it", "", "", "", ""])];
    });
    const changes = audits.flat().filter((a) => a && a.ok).sort((a, b) => b.ts - a.ts);
    const body = h("div", { class: "op-preview", id: "statement" },
      h("p", {}, `Prepared ${fmtEpoch(Date.now() / 1000, z)} by ${window.BalerUI.me().email || "this server"}.`),
      h("p", {}, h("strong", {}, `${stateWord(serving)}`), `: ${sinceText(site, serving)}.`),
      h("p", {}, "Read-only covers commands to points, changes to schedules, and changes to a controller's own settings, such as adding this server to its lists of who is told of alarms. Turning commands on is an administrator's, with a reason, and is recorded."),
      h("p", {}, "Read-only doesn't stop: ending a command or a schedule change made while commands were on, by hand or when its time is up; asking a controller to send changes of value (it forgets within 5 minutes); registering with a BBMD, where one is set."),
      h("h4", {}, "Networks"), serving.length ? table("st-networks", ["Connector", "This server's address on it", "BBMD"], serving.map((x) => (x.site === own.site ? [x.site, own.address || "none set", own.foreign || "none"] : [x.site, st ? "runs on another server" : "not shown to your account", ""])))
        : h("p", {}, "No BACnet or Modbus connector serves this site."),
      h("h4", {}, "Devices contacted"), devices.length ? table("st-devices", ["Equipment", "Device", "Address", "Network", "Points read", "Sends alarms here"], devices) : h("p", {}, "None."),
      h("p", { class: "small" }, "Haystack sources and field connections (SQL, OPC UA, SNMP, oBIX), if any, are read only and are listed on the Jobs page, not here."),
      h("h4", {}, "Changes"), Array.isArray(window.BalerUI.me().sites) ? h("p", {}, "Not shown to an account limited to some sites.")
        : changes.length ? table("st-changes", ["When", "Who", "What", "Why"], changes.map((a) => [fmtEpoch(a.ts, z), a.who || "", switchChange(a), a.reason || ""])) : h("p", {}, "Commands have never been turned on."),
      h("p", { class: "small" }, "For background: UFC 4-010-06, section 4-4; NIST SP 800-82 Rev. 3, sections 2.3.5 and 5."));
    if (await uiDialog({ title: `Networks, devices and write state: ${site.dis}`, body, ok: "Print", cancel: "Close" })) {
      const page = h("div", { id: "print-only" }, h("h2", {}, `Networks, devices and write state: ${site.dis}`), body);
      document.body.append(page);
      document.body.classList.add("printing");
      window.addEventListener("afterprint", () => { page.remove(); document.body.classList.remove("printing"); }, { once: true });
      window.print();
    }
  }

  // ---- another Haystack server, added, tested and changed on the Jobs page (#538)
  function sourceForm(s, reload) {
    const f = document.querySelector("#source-form"), text = (name, label, value, more) => h("label", {}, label + " ", h("input", { name, value: value ?? "", ...more }));
    f.replaceChildren(h("h3", { class: "sub" }, s ? `Change ${s.name}` : "Add a source"),
      h("div", { class: "row wrap" }, text("name", "Name", s && s.name, { required: true, size: 16, maxlength: 80, readonly: !!s, title: s ? "Its points are kept under this name" : null }),
        text("url", "URL", s && s.url, { required: true, size: 34, type: "url", placeholder: "https://host/api/demo" }),
        text("username", "User", s && s.username, { required: true, size: 16 }), text("password", "Password", "", { type: "password", size: 16, required: !s, placeholder: s ? "(kept)" : "", autocomplete: "new-password" })),
      h("div", { class: "row wrap" }, text("since", "History from", s ? s.since : "", { type: "date", required: true }), text("schedule", "Schedule", s ? s.schedule : "every 15min", { size: 12 }),
        text("point_filter", "Points", s ? s.point_filter : "point", { size: 14, title: "which points to read: tag names joined by and, or, not" }), text("equip_filter", "Other records", s ? s.equip_filter : "site or equip", { size: 14, title: "which other records to read: tag names joined by and, or, not" }),
        h("label", { class: "row" }, h("input", { name: "enabled", type: "checkbox", checked: s ? s.enabled : true }), " Enabled")),
      h("div", { class: "row" }, h("button", { type: "submit", class: "primary" }, "Save"), h("button", { type: "button", id: "source-test" }, "Test connection"),
        s ? h("button", { type: "button", onclick: () => sourceForm(null, reload) }, "New") : null, h("span", { id: "source-msg", class: "small", role: "status" })),
      h("p", { class: "muted small", id: "source-filter-words" }, "Points and Other records say what to read from the other server: tag names joined by and, or, not (point, or site or equip, for everything)."));
    const say = (t, bad) => { const m = f.querySelector("#source-msg"); m.textContent = t; m.className = bad ? "small error" : "small"; };
    const body = () => ({ ...(s ? { id: s.id, overlap_s: s.overlap_s, recheck_days: s.recheck_days } : {}), ...Object.fromEntries(["name", "url", "username", "since", "schedule", "point_filter", "equip_filter"].map((k) => [k, f.elements[k].value.trim()])),
      enabled: f.enabled.checked, ...(f.password.value ? { password: f.password.value } : {}) });
    f.querySelector("#source-test").onclick = async () => {
      say("Testing…");
      try { const { data } = await api("POST", "/sources/test", body()); say(data.ok ? `OK: ${data.detail}` : data.error, !data.ok); } catch (e) { say(e.message, true); }
    };
    f.onsubmit = async (e) => {
      e.preventDefault(); changing("sources");
      try { await api("POST", "/sources", body()); notify("Saved: its first run starts within a minute", "done"); sourceForm(null, reload); reload(); } catch (e2) { say(e2.message, true); }
    };
  }

  // ---- history from a file (#538): previewed, then loaded
  const span = (s) => (s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${+(s / 3600).toFixed(1)} h` : `${+(s / 86400).toFixed(1)} days`);
  const tableOf = (cls, head, rows) => h("table", { class: "grid small " + cls }, h("tr", {}, head.map((x) => h("th", {}, x))), ...rows.map((r) => h("tr", {}, r.map((x) => h("td", {}, x)))));
  const listed = (title, rows) => (rows.length ? h("details", { class: "small warn", open: rows.length <= 12 }, h("summary", {}, title), h("ul", {}, rows.map((x) => h("li", {}, x)))) : "");
  async function loadForm() {
    const f = document.querySelector("#history-load-form"), out = document.querySelector("#history-load-out"), past = document.querySelector("#history-loads");
    const sites = (await readAll("site").catch(() => ({ rows: [] }))).rows;
    const showPast = async () => {
      let rows = [];
      try { ({ data: rows } = await api("GET", "/history/loads")); } catch { /* the form still works */ }
      past.replaceChildren(...(rows.length ? [h("h3", { class: "sub" }, "Loaded so far"), tableOf("loads", ["Point", "File", "Period", "Readings", "Time zone", "When", "Who"],
        rows.map((r) => [r.dis || r.point, r.file, `${fmtEpoch(r.from, r.tz)} to ${fmtEpoch(r.to, r.tz)}`, r.rows.toLocaleString(), r.tz, fmtEpoch(r.ts), r.who || ""]))] : []));
    };
    f.replaceChildren(h("div", { class: "row wrap" }, h("label", {}, "File ", h("input", { name: "file", type: "file", accept: ".csv,text/csv", required: true })),
      h("label", {}, "Site ", h("select", { name: "site" }, h("option", { value: "" }, "any"), ...sites.map((s) => h("option", { value: refVal(s.id) }, s.dis || refVal(s.id))))),
      h("label", { title: "for times with no offset" }, "Times are in ", h("input", { name: "tz", list: "tz-names", placeholder: "the site's time zone", size: 20 })),
      h("datalist", { id: "tz-names" }, (Intl.supportedValuesOf ? Intl.supportedValuesOf("timeZone") : []).map((z) => h("option", { value: z }))),
      h("label", {}, "Dates like 3/4/2025 are ", h("select", { name: "dates" }, [["", "not used"], ["mdy", "month first"], ["dmy", "day first"]].map(([v, t]) => h("option", { value: v }, t)))),
      h("button", { type: "submit" }, "Preview"), h("span", { class: "small load-msg", role: "status" })));
    f.onchange = () => out.replaceChildren();
    f.onsubmit = async (e) => {
      e.preventDefault();
      const say = (t) => { f.querySelector(".load-msg").textContent = t; }, file = f.file.files[0];
      const req = { file: file.name, csv: await file.text(), site: f.site.value || undefined, tz: f.tz.value.trim() || undefined, dates: f.dates.value || undefined };
      say("Reading…");
      let pv;
      try { ({ data: pv } = await api("POST", "/history/loads", { ...req, dry_run: true })); } catch (e2) { say(e2.message); return; }
      say("");
      const fresh = pv.points.reduce((n, x) => n + x.new, 0);
      const go = h("button", { type: "button", class: "primary", id: "history-load-go", disabled: !fresh, onclick: async () => {
        go.disabled = true; say("Loading…");
        try { const { data } = await api("POST", "/history/loads", { ...req, dry_run: false }); say(""); out.replaceChildren(h("p", { class: "okc" }, `Loaded ${plural(data.loaded, "reading")}.`)); showPast(); } catch (e2) { say(e2.message); go.disabled = false; }
      } }, `Load ${plural(fresh, "reading")}`);
      out.replaceChildren(tableOf("preview", ["Point", "In the file as", "Period", "Readings", "New", "Gaps", "Time zone", "Unit"], pv.points.map((x) => [[x.equip, x.dis].filter(Boolean).join(" "), x.name,
        `${fmtEpoch(x.from, x.tz)} to ${fmtEpoch(x.to, x.tz)}`, `${x.readings.toLocaleString()}, usually every ${span(x.every_s)}`, `${x.new.toLocaleString()}${x.held ? ` (${x.held.toLocaleString()} times already held, left as they are)` : ""}${x.repeated ? `; ${x.repeated} repeated in the file` : ""}`,
        x.gaps ? `${x.gaps}, the longest ${span(x.longest_gap_s)}` : "none", x.tz, x.unit ? (x.unit_given ? x.unit : `taken as ${x.unit}`) : "none"])),
      listed(`${plural(pv.unmatched.length, "name")} in the file with no point`, pv.unmatched.map((x) => `${x.name}: ${x.why}`)),
      listed(`${plural(pv.unreadable, "reading")} can't be used and would be left out`, pv.problems.map((x) => `row ${x.row}, ${x.point}: ${x.why}`)), h("div", { class: "row" }, go));
    };
    showPast();
  }
  // on a point's page: which part of its history came from a file
  async function pointNotes(el, id, ok) {
    const [plan] = await api("GET", `/points/list?point=${encodeURIComponent("@" + id)}`).then((r) => r.data, () => []);
    if (ok() && plan) el.append(h("p", { class: "small muted from-list" }, plan.connected ? `Made from the points list ${plan.file}, and connected.` : `Not connected yet: made from the points list ${plan.file}, and no controller has sent a reading for it.`));
    const rows = await api("GET", `/history/loads?point=${encodeURIComponent("@" + id)}`).then((r) => r.data, () => []);
    if (ok() && rows.length) el.append(h("p", { class: "small muted from-file" }, "From a file: ", rows.map((r) => `${r.file}, ${r.rows.toLocaleString()} readings from ${fmtEpoch(r.from, r.tz)} to ${fmtEpoch(r.to, r.tz)}, loaded ${fmtEpoch(r.ts, r.tz)}${r.who ? ` by ${r.who}` : ""}`).join("; ") + "."));
  }

  // ---- a points list (#539): made into points before any controller, then matched to a controller's objects
  async function listCard() {
    const f = document.querySelector("#points-list-form"), out = document.querySelector("#points-list-out"), el = document.querySelector("#points-list-waiting"), ok = latest("points-list");
    const [sites, all] = await Promise.all([readAll("site").then((r) => r.rows, () => []), api("GET", "/points/list").then((r) => r.data, () => [])]);
    if (!ok()) return;
    const waiting = all.filter((x) => !x.connected), siteName = (id) => (sites.find((s) => refVal(s.id) === id) || {}).dis || "";
    el.replaceChildren(...(all.length ? [h("p", {}, `${plural(all.length, "point")} made from a list: ${all.length - waiting.length} connected, ${waiting.length} not connected yet.`),
      waiting.length ? h("details", { open: waiting.length <= 12 }, h("summary", {}, "Not connected yet"), tableOf("waiting", ["Site", "Equipment", "Point", "Object", "List"], waiting.map((x) => [siteName(x.site), x.equip, x.dis, x.object || "", x.file]))) : ""] : []));
    if (!window.BalerUI.isEditor() || f.childElementCount) return;
    f.append(h("div", { class: "row wrap" }, h("label", {}, "File ", h("input", { name: "file", type: "file", accept: ".csv,text/csv", required: true })),
      h("label", {}, "Site ", h("select", { name: "site", required: true }, h("option", { value: "" }, "choose…"), ...sites.map((s) => h("option", { value: "@" + refVal(s.id) }, s.dis || refVal(s.id))))),
      h("button", { type: "submit" }, "Preview"), h("span", { class: "small list-msg", role: "status" })));
    f.onchange = () => out.replaceChildren();
    f.onsubmit = async (e) => {
      e.preventDefault();
      const say = (t) => { f.querySelector(".list-msg").textContent = t; }, file = f.file.files[0], req = { file: file.name, csv: await file.text(), site: f.site.value };
      let pv;
      try { ({ data: pv } = await api("POST", "/points/list", { ...req, dry_run: true })); } catch (e2) { say(e2.message); return; }
      say("");
      const fresh = pv.points.filter((x) => !x.exists);
      const go = h("button", { type: "button", class: "primary", id: "points-list-go", disabled: !fresh.length, onclick: async () => {
        go.disabled = true;
        try { const { data } = await api("POST", "/points/list", { ...req, dry_run: false }); notify(`${plural(data.made, "point")} made, waiting for a controller`, "done"); out.replaceChildren(); listCard(); } catch (e2) { say(e2.message); go.disabled = false; }
      } }, `Make ${plural(fresh.length, "point")}`);
      out.replaceChildren(tableOf("list-preview", ["Equipment", "Point", "Object", "Tags", ""], pv.points.map((x) => [x.equip, x.dis, x.object || "", x.tags.join(", "), x.exists ? "here already, left as it is" : "new"])),
        listed(`${plural(pv.not_imported.length, "row")} can't be used`, pv.not_imported.map((x) => `row ${x.row}${x.name ? `, ${x.name}` : ""}: ${x.why}`)), h("div", { class: "row" }, go));
    };
  }
  // in the connect form: which listed equipment this controller is. f.matched: { prefix, by: object -> its listed point, labels }
  async function planPick(f, pts, site) {
    const all = (await api("GET", "/points/list")).data.filter((x) => !x.connected && x.prefix.startsWith(`fbf/${site}/`));
    if (!all.length) return;
    const eq = new Map(all.map((x) => [x.equip_id, x])), out = h("div", { id: "plan-out" });
    const sel = h("select", { name: "plan" }, h("option", { value: "" }, "none: new points"), ...[...eq].map(([id, x]) => h("option", { value: id }, `${x.equip} (${plural(all.filter((y) => y.equip_id === id).length, "point")} waiting)`)));
    sel.onchange = async () => {
      f.matched = null; f.equip.readOnly = false; out.replaceChildren();
      if (!sel.value) return;
      const at = sel.value, { data } = await api("POST", "/points/list/match", { equip: at, objects: pts.map((p) => ({ object_identifier: p.object_identifier, name: p.dis || p.label, units: p.units })) });
      if (sel.value !== at) return;
      const hit = data.filter((m) => m.object);
      f.matched = { prefix: eq.get(at).prefix, by: Object.fromEntries(hit.map((m) => [m.object, m])), labels: new Set(data.map((m) => m.label)) };
      f.equip.value = eq.get(at).equip; f.equip.readOnly = true;
      f.querySelectorAll("[name=pick]").forEach((c) => { c.checked = !!f.matched.by[pts[Number(c.value)].object_identifier]; });
      f.oninput();
      out.replaceChildren(h("p", {}, `${hit.length} of ${plural(data.length, "listed point")} matched and ticked. Check them before connecting.`),
        tableOf("plan-match", ["Listed point", "Object", ""], data.map((m) => [m.dis, m.object ? `${(pts.find((p) => p.object_identifier === m.object) || {}).dis || ""} (${m.object})` : "–", m.why ? `not matched: ${m.why}` : ""])));
    };
    f.querySelector("#learn-load").before(h("div", {}, h("label", {}, "From the points list ", sel)), out);
  }
  // what a ticked object is sent as: the listed point it is, or itself, never under a listed point's own name
  function planned(f, p) {
    const m = f.matched && f.matched.by[p.object_identifier];
    if (m) return { label: m.label, dis: m.dis, ...(!p.units || p.units === "no-units" ? (m.unit ? { unit: m.unit } : {}) : {}) };
    return f.matched && f.matched.labels.has(p.label) ? { label: p.label + "-2" } : {};
  }

  window.BalerConnect = { listCard, planPick, planned, sourceForm, loadForm, pointNotes, siteState, sitesCard, rate, perMinute, estimateNote, loadCard, covNote, readingForm };
})();
