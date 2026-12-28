// The Connectors page's figures and forms beyond connecting (app.js draws the page): how many messages a minute the
// BACnet driver sends, estimated and measured, with a limit for each network.
(function () {
  "use strict";
  const { h, api, notify, plural } = window.BalerUI;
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
        m.by.read_property_multiple > 0 ? `Reads of several points in one message: ${whole(m.by.read_property_multiple)} a minute. ` : "No device was read several points at a time. ",
        m.by.read_property > 0 ? `Reads of one point: ${whole(m.by.read_property)} a minute. ` : "",
        asked ? `Change of value: ${m.cov_live ?? 0} of ${plural(asked, "point")} subscribed, ${whole(m.by.cov_notifications)} changes a minute. ` : "",
      ] : "Measured: not yet (about half a minute after the driver starts).",
      failing ? h("span", { class: "warn" }, `${plural(failing, "point")} not answering.`) : m ? "No point is failing to answer." : ""),
      h("p", { class: "small muted" }, "The estimate takes a device's answer to hold 40 points. A message is one request this server sends (the device answers each) or one change a device sends. The driver counts them for all devices together, not for each. " +
        "How much a network can carry depends on its slowest part: Johnson Controls' Metasys BACnet Controller Integration Technical Bulletin is one source of guidance. A limit only warns; it stops nothing."));
  }

  window.BalerConnect = { rate, perMinute, estimateNote, loadCard };
})();
