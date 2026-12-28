// Trend chart for single-node Baler: <canvas>, no libraries. Used by the
// point browser and the Python console.
//
//   BalerChart.draw(el, series, {start, end, zone, says})
//     series: [{name, unit, bool, t: Float64Array (epoch ms, ascending),
//               v: Float64Array (NaN = gap), color?, faint? (thin and dashed: a band's edge),
//               dots? (a ring at each value, for a few marked points), of? (another series: this one takes its colour)}]
//     zone: the IANA zone of the one site (or sites sharing it) the series are from; left out, the pages' zone.
//           The chart names its zone under the time axis; `says` replaces those words.
//     Every line is named above the plot, with its colour and dash (`legend: false`: the page has its own);
//     `shaded` says there what the bands are.
//
// Every series is downsampled to the pixel width (min/max/first/last per
// pixel column), so a year of 15-minute data (35,040 samples) draws as
// ~1000 columns. One y axis per unit, alternating left/right; Bool series
// share a 0/1 axis and draw as step lines. Hover (mouse or touch) shows
// the nearest value of every series at that time.
(function () {
  "use strict";
  // Okabe-Ito, the colour-blind-safe set, less its yellow and black (neither reads on both paper and charcoal)
  const COLORS = ["#009E73", "#D55E00", "#0072B2", "#E69F00", "#CC79A7", "#56B4E9"];
  // each line its own dash as well as its own colour, so lines are told apart without colour (#499): 6 and 5 have no
  // common factor, so 30 lines go by before a pair comes round again
  const DASHES = [[], [7, 3], [2, 3], [9, 3, 2, 3], [14, 4]];
  const AXIS_W = 50, PAD_T = 10, PAD_B = 38;  // under the plot: the times, then the units and the zone the times are in
  const MIN = 60e3, HOUR = 3600e3, DAY = 86400e3;
  const T_STEPS = [MIN, 5 * MIN, 15 * MIN, 30 * MIN, HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR,
    DAY, 2 * DAY, 7 * DAY, 14 * DAY, 30 * DAY, 91 * DAY, 182 * DAY, 365 * DAY];
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function niceStep(span, n) {
    const raw = span / Math.max(1, n);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / mag;
    return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * mag;
  }

  // Plain digits a person can read: grouped above 10,000 ("5,354,123 kWh", never "5.35e+6"); only tiny values
  // (below 0.001) fall back to exponent form.
  function fmtNum(v) {
    if (!Number.isFinite(v)) return "–";
    const a = Math.abs(v);
    if (a !== 0 && a < 1e-3) return v.toExponential(2);
    if (a >= 1e4) return v.toLocaleString("en-US", { maximumFractionDigits: a >= 1e6 ? 0 : 1 });
    return String(+v.toFixed(a >= 100 ? 1 : a >= 1 ? 2 : 3));
  }

  // Every time on every page is formatted here, in one zone, and a full time names it (#407): the sites' zone
  // (app.js sets it at sign-in, from /auth/me), never the browser's. wall/unwall are the same clock for a
  // datetime-local input ("2026-12-24T07:42").
  // One zone a sign-in (the sites' shared one, else the install's), but where `z` is given: one site's own (#473)
  const newFmt = (z) => Object.assign(new Intl.DateTimeFormat("en-US", { timeZone: z, hourCycle: "h23", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit", timeZoneName: "short" }), { zone: z });
  let fmt = newFmt("UTC");
  const made = new Map();
  const fmtIn = (z) => {
    if (!z) return fmt;
    if (!made.has(z)) {
      let f = null;
      try { f = newFmt(z); } catch (e) { /* a zone this browser has no rules for: the pages' zone */ }
      made.set(z, f);
    }
    return made.get(z) || fmt;
  };
  function setZone(z) { fmt = newFmt("UTC"); fmt = fmtIn(z); }
  const parts = (ms, z) => Object.fromEntries(fmtIn(z).formatToParts(ms).map((p) => [p.type, p.value]));
  const wall = (ms, z) => { const p = parts(ms, z); return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`; };
  const zoneOff = (ms, z) => ms - (ms % MIN) - Date.parse(wall(ms, z) + "Z");  // UTC minus the zone's clock, in ms
  // when the zone's clock reads `u` (the reading, as if it were UTC); a reading the clocks skip is that much after the
  // change, so a day whose midnight is skipped (Santiago) starts as the change does, not an hour before it
  const atWall = (u, z) => {
    const a = u + zoneOff(u, z), b = u + zoneOff(a, z);
    return b - zoneOff(b, z) === u ? b : Math.max(a, b);
  };
  const unwall = (s, z) => { const u = Date.parse(s + "Z"); return Number.isNaN(u) ? NaN : atWall(u, z); };
  // a time the server or a script gave: by its own offset, else (a daily figure's day, a script's times without a
  // zone) on the zone's clock. Date.parse alone would read those on the browser's
  const parse = (s) => (/T.*(Z|[+-]\d\d:?\d\d)$/.test(s) ? Date.parse(s) : unwall(s));

  function fmtTime(ms, full, z) {
    const p = parts(ms, z), hm = `${p.hour}:${p.minute}`;
    return full ? `${p.year}-${p.month}-${p.day} ${hm} ${p.timeZoneName}` : hm === "00:00" ? `${MON[p.month - 1]} ${+p.day}` : hm;
  }
  // "times in EST", as the times in the text beside it say it; both names where the clocks change on the chart
  // ("EDT/EST"); a zone English has no letters for is named: "times in Asia/Tokyo (GMT+9)", or `short`, "times in GMT+9"
  function zoneSays(times, z, short) {
    const names = [...new Set(times.map((t) => parts(t, z).timeZoneName))].join("/");
    return `times in ${!short && /GMT[+-]/.test(names) ? `${fmtIn(z).zone} (${names})` : names}`;
  }

  // The one zone these zones share, else null: the same by their rules from 2000 to 2037, not by their names
  // (US/Eastern is America/New_York), as the server compares them (ranges.shared) (#607)
  const clocks = new Map();
  function clockOf(z) {
    if (!clocks.has(z)) {
      const at = (t) => { const p = parts(t, z); return `${Date.parse(`${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}Z`) - t} ${p.timeZoneName}`; };
      const out = [];
      let now = "";
      for (let t = Date.UTC(2000, 0, 1), was = t; t < Date.UTC(2038, 0, 1); was = t, t += 7 * DAY) {
        if (at(t) === now) continue;
        let lo = was, hi = t;
        while (hi - lo > MIN) { const mid = lo + Math.floor((hi - lo) / 2 / MIN) * MIN; if (at(mid) === now) lo = mid; else hi = mid; }
        now = at(t);
        out.push(`${hi} ${now}`);
      }
      clocks.set(z, out.join());
    }
    return clocks.get(z);
  }
  function sharedZone(zones) {
    const names = [...new Set(zones)].sort();
    if (!names.length || names.some((z) => !z)) return null;
    // a zone this browser has no rules for reads as the pages' own: only its name can tell it apart
    return names.length === 1 || (names.every((z) => fmtIn(z).zone === z) && names.every((z) => clockOf(z) === clockOf(names[0]))) ? names[0] : null;
  }

  // Index of the sample nearest t (binary search).
  function nearest(t, x) {
    let lo = 0, hi = t.length - 1;
    if (hi < 0) return -1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (t[mid] < x) lo = mid + 1; else hi = mid;
    }
    if (lo > 0 && Math.abs(t[lo - 1] - x) <= Math.abs(t[lo] - x)) lo--;
    return lo;
  }

  // Per pixel column: {first, last, min, max} of the finite values, or a
  // gap marker. Exposed for tests/reuse.
  function downsample(t, v, t0, t1, cols) {
    const first = new Float64Array(cols).fill(NaN), last = new Float64Array(cols).fill(NaN);
    const min = new Float64Array(cols).fill(Infinity), max = new Float64Array(cols).fill(-Infinity);
    const gap = new Uint8Array(cols);
    const span = t1 - t0 || 1;
    for (let i = 0; i < t.length; i++) {
      const c = Math.floor(((t[i] - t0) / span) * cols);
      if (c < 0 || c >= cols) continue;
      const y = v[i];
      if (!Number.isFinite(y)) { gap[c] = 1; continue; }
      if (Number.isNaN(first[c])) first[c] = y;
      last[c] = y;
      if (y < min[c]) min[c] = y;
      if (y > max[c]) max[c] = y;
    }
    return { first, last, min, max, gap };
  }

  function draw(el, series, opts = {}) {
    let base = el.querySelector("canvas.base");
    if (!base) {
      base = document.createElement("canvas"); base.className = "base";
      const over = document.createElement("canvas"); over.className = "over";
      const zone = document.createElement("div"); zone.className = "chart-zone";
      const names = document.createElement("div"); names.className = "legend small";
      el.append(names, base, over, zone);
      bindHover(el, over);
      if (window.ResizeObserver) {
        let w = 0;
        new ResizeObserver(() => { if (el.clientWidth !== w && el._chart) { w = el.clientWidth; render(el); } }).observe(el);
      }
    }
    const used = new Set();
    series.forEach((s, i) => {
      const own = s.of ? s.of.color : s.color;
      let j = i, pair;
      do {
        s.color = own || COLORS[j % COLORS.length]; s.dash = DASHES[j % DASHES.length];
        pair = `${s.color} ${s.dash}`; j++;
      } while ((used.has(pair) || (s.faint && !s.dash.length)) && j < i + COLORS.length * DASHES.length);
      used.add(pair);
    });
    el._chart = { series, opts };
    const named = (mark, text) => { const x = document.createElement("span"); x.append(mark, text); return x; };
    const legend = opts.legend === false ? [] : series.map((s) => named(swatch(s), `${s.name}${s.unit ? ` (${s.unit})` : ""}`));
    if (opts.shaded) legend.push(named(swatch({ band: opts.bands[0].color }), `shaded: ${opts.shaded}`));
    el.querySelector(".legend").replaceChildren(...legend);
    render(el);
  }

  // a series as it is drawn, for a legend: its colour and its dash, or a ring (dots), or a shaded band
  function swatch(s) {
    const make = (tag, at) => { const x = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const k in at) x.setAttribute(k, at[k]); return x; };
    const svg = make("svg", { class: "line", width: 30, height: 10, "aria-hidden": "true" });
    svg.append(s.band ? make("rect", { width: 30, height: 10, fill: s.band, opacity: 0.35 })
      : s.dots ? make("circle", { cx: 15, cy: 5, r: 4, fill: "none", stroke: s.color, "stroke-width": 2 })
        : make("line", { x1: 0, x2: 30, y1: 5, y2: 5, stroke: s.color, "stroke-width": s.faint ? 1 : 2, "stroke-dasharray": s.dash.join(" ") }));
    return svg;
  }

  function render(el) {
    const { series, opts } = el._chart;
    const base = el.querySelector("canvas.base"), over = el.querySelector("canvas.over"), zone = el.querySelector(".chart-zone");
    zone.textContent = "";
    const dpr = window.devicePixelRatio || 1;
    el.style.height = "";  // the plot keeps the page's height; the names go above it
    const W = el.clientWidth, H = el.clientHeight, top = el.querySelector(".legend").offsetHeight;
    if (top) el.style.height = `${el.offsetHeight + top}px`;
    for (const c of [base, over]) { c.style.top = `${top}px`; c.style.height = `${H}px`; c.width = Math.round(W * dpr); c.height = Math.round(H * dpr); }
    const ctx = base.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const fg = getComputedStyle(el).color || "#333";
    ctx.font = "11px system-ui, sans-serif";

    // time span
    let t0 = opts.start, t1 = opts.end;
    if (t0 === undefined || t1 === undefined) {
      let lo = Infinity, hi = -Infinity;
      for (const s of series) if (s.t.length) { lo = Math.min(lo, s.t[0]); hi = Math.max(hi, s.t[s.t.length - 1]); }
      if (t0 === undefined) t0 = lo;
      if (t1 === undefined) t1 = hi;
    }
    if (!series.length || !Number.isFinite(t0) || !Number.isFinite(t1)) {
      ctx.fillStyle = fg; ctx.fillText(series.length ? "no data in this range" : "nothing to chart", 12, 24);
      el._geom = null;
      return;
    }
    if (t1 <= t0) { t0 -= HOUR; t1 += HOUR; }

    // axes: one per unit, Bool series share one
    const axes = new Map();
    for (const s of series) {
      const key = s.bool ? "\u0000bool" : s.unit || "";
      if (!axes.has(key)) axes.set(key, { key, unit: s.bool ? "" : s.unit || "", bool: !!s.bool, lo: Infinity, hi: -Infinity, color: s.color });
      const ax = axes.get(key);
      s.axis = ax;
      if (s.bool) { ax.lo = 0; ax.hi = 1; continue; }
      for (let i = 0; i < s.v.length; i++) {
        const y = s.v[i];
        if (s.t[i] < t0 || s.t[i] > t1 || !Number.isFinite(y)) continue;
        if (y < ax.lo) ax.lo = y;
        if (y > ax.hi) ax.hi = y;
      }
      for (const l of s.limits || []) { ax.lo = Math.min(ax.lo, l.v); ax.hi = Math.max(ax.hi, l.v); }  // a limit is always in view
    }
    const axList = [...axes.values()];
    let nl = 0, nr = 0;
    axList.forEach((ax, i) => { ax.side = i % 2 ? "right" : "left"; ax.slot = i % 2 ? nr++ : nl++; });
    const padL = Math.max(1, nl) * AXIS_W, padR = nr ? nr * AXIS_W : 12;
    const pw = Math.max(10, W - padL - padR), ph = Math.max(10, H - PAD_T - PAD_B);
    const X = (t) => padL + ((t - t0) / (t1 - t0)) * pw;

    // y scales
    for (const ax of axList) {
      if (ax.bool) { ax.lo = -0.1; ax.hi = 1.1; }
      else {
        if (!Number.isFinite(ax.lo)) { ax.lo = 0; ax.hi = 1; }
        if (ax.hi === ax.lo) { ax.lo -= 1; ax.hi += 1; }
        const step = niceStep(ax.hi - ax.lo, Math.max(2, Math.floor(ph / 50)));
        ax.step = step;
        ax.lo = Math.floor(ax.lo / step) * step; ax.hi = Math.ceil(ax.hi / step) * step;
      }
      ax.Y = (y) => PAD_T + ph - ((y - ax.lo) / (ax.hi - ax.lo)) * ph;
    }

    // frame + gridlines of the first axis
    ctx.strokeStyle = fg; ctx.fillStyle = fg;
    ctx.globalAlpha = 0.25; ctx.strokeRect(padL + 0.5, PAD_T + 0.5, pw, ph);
    ctx.globalAlpha = 1;
    for (const ax of axList) {
      const x = ax.side === "left" ? padL - ax.slot * AXIS_W : padL + pw + ax.slot * AXIS_W;
      ctx.textAlign = ax.side === "left" ? "right" : "left";
      const tx = ax.side === "left" ? x - 4 : x + 4;
      ctx.fillStyle = axList.length > 1 ? ax.color : fg;
      const ticks = ax.bool ? [0, 1] : [];
      if (!ax.bool) for (let y = ax.lo; y <= ax.hi + ax.step / 2; y += ax.step) ticks.push(y);
      for (const y of ticks) {
        const py = Math.round(ax.Y(y)) + 0.5;
        ctx.fillText(ax.bool ? (y ? "on" : "off") : fmtNum(y), tx, py + 4);
        if (ax === axList[0]) { ctx.globalAlpha = 0.1; ctx.beginPath(); ctx.moveTo(padL, py); ctx.lineTo(padL + pw, py); ctx.strokeStyle = fg; ctx.stroke(); ctx.globalAlpha = 1; }
      }
      if (ax.unit) { ctx.fillText(ax.unit, tx, PAD_T + ph + 29); }
    }
    ctx.fillStyle = fg;

    // time ticks (aligned in the zone's time: each is found on its clock, so they stay on the hour and the day
    // across a clock change; an hour the clocks skip has no tick of its own)
    const want = Math.max(2, Math.floor(pw / 90));
    const step = T_STEPS.find((s) => (t1 - t0) / s <= want) || T_STEPS[T_STEPS.length - 1];
    const shown = [t0];
    ctx.textAlign = "center";
    for (let w = Math.ceil((t0 - zoneOff(t0, opts.zone)) / step) * step; ; w += step) {
      const t = atWall(w, opts.zone);
      if (t > t1) break;
      if (t < t0 || (shown.length > 1 && t <= shown[shown.length - 1])) continue;
      shown.push(t);
      const x = Math.round(X(t)) + 0.5;
      ctx.globalAlpha = 0.1; ctx.beginPath(); ctx.moveTo(x, PAD_T); ctx.lineTo(x, PAD_T + ph); ctx.stroke(); ctx.globalAlpha = 1;
      const says = step >= DAY ? fmtTime(w, false, "UTC") : fmtTime(t, false, opts.zone);
      ctx.fillText(says, Math.min(x, W - 2 - ctx.measureText(says).width / 2), PAD_T + ph + 15);  // the last one kept whole
    }
    zone.style.right = `${padR}px`;  // clear of a right-hand axis's unit
    zone.style.maxWidth = `${pw}px`;
    // the ticks alone can all fall in one season of a chart over years: times spread over it are asked too
    const asked = [...shown, ...Array.from({ length: 24 }, (_, i) => t0 + ((t1 - t0) * (i + 1)) / 24)].sort((a, b) => a - b);
    zone.textContent = opts.says || zoneSays(asked, opts.zone);
    if (!opts.says && zone.scrollWidth > zone.clientWidth) zone.textContent = zoneSays(asked, opts.zone, true);

    // series
    ctx.save();
    ctx.beginPath(); ctx.rect(padL, PAD_T, pw, ph); ctx.clip();
    // shaded spans (opts.bands: [{start, end} in ms, strong?]): an episode, a fault
    for (const b of opts.bands || []) {
      const xa = Math.max(padL, X(b.start)), xb = Math.min(padL + pw, X(b.end));
      if (xb <= xa) continue;
      ctx.fillStyle = b.color || "#e8590c"; ctx.globalAlpha = b.strong ? 0.22 : 0.1;
      ctx.fillRect(xa, PAD_T, Math.max(2, xb - xa), ph);
      ctx.globalAlpha = 1;
    }
    // a series' declared limits (s.limits: [{v, label}]): a dashed line each, its words at the right (#413)
    ctx.textAlign = "right"; ctx.lineWidth = 1.5; ctx.setLineDash([8, 4]);
    for (const s of series) for (const l of s.limits || []) {
      const y = Math.round(s.axis.Y(l.v)) + 0.5;
      ctx.strokeStyle = ctx.fillStyle = "#c92a2a";
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.fillText(l.label, padL + pw - 4, y < PAD_T + 16 ? y + 13 : y - 4);
    }
    ctx.setLineDash([]);
    ctx.fillStyle = fg;
    const cols = Math.max(1, Math.round(pw));
    for (const s of series) {
      const d = downsample(s.t, s.v, t0, t1, cols);
      const Y = s.axis.Y;
      ctx.strokeStyle = s.color; ctx.lineWidth = s.faint ? 1 : 1.5; ctx.lineJoin = "round"; ctx.setLineDash(s.dash);
      ctx.beginPath();
      let pen = false, prevY = 0;
      for (let c = 0; c < cols; c++) {
        if (Number.isNaN(d.first[c])) { if (d.gap[c]) pen = false; continue; }
        const x = padL + c + 0.5;
        if (s.bool) {
          if (pen) { ctx.lineTo(x, prevY); } else { ctx.moveTo(x, Y(d.first[c])); }
          ctx.lineTo(x, Y(d.first[c]));
          if (d.min[c] !== d.max[c]) { ctx.lineTo(x, Y(d.min[c])); ctx.lineTo(x, Y(d.max[c])); }
          prevY = Y(d.last[c]);
          ctx.lineTo(x, prevY);
        } else {
          if (pen) ctx.lineTo(x, Y(d.first[c])); else ctx.moveTo(x, Y(d.first[c]));
          if (d.min[c] !== d.max[c]) { ctx.lineTo(x, Y(d.min[c])); ctx.lineTo(x, Y(d.max[c])); }
          ctx.lineTo(x, Y(d.last[c]));
        }
        pen = true;
      }
      if (s.bool && pen) ctx.lineTo(Math.min(padL + pw, X(t1)), prevY);
      ctx.stroke();
      if (s.dots) { // a few marked values (doubtful days): a ring at each, drawn whether or not its neighbours are
        ctx.setLineDash([]); ctx.lineWidth = 2;
        for (let i = 0; i < s.t.length; i++) {
          if (!Number.isFinite(s.v[i]) || s.t[i] < t0 || s.t[i] > t1) continue;
          ctx.beginPath(); ctx.arc(X(s.t[i]), Y(s.v[i]), 5, 0, 7); ctx.stroke();
        }
      }
    }
    ctx.restore();
    el._geom = { t0, t1, padL, pw, ph, X };
  }

  function bindHover(el, over) {
    const tip = document.getElementById("tip");
    const clear = () => { over.getContext("2d").clearRect(0, 0, over.width, over.height); if (tip) tip.hidden = true; };
    const move = (ev) => {
      const g = el._geom;
      if (!g || !el._chart) return;
      const r = over.getBoundingClientRect();
      const px = ev.clientX - r.left;
      if (px < g.padL || px > g.padL + g.pw) { clear(); return; }
      const t = g.t0 + ((px - g.padL) / g.pw) * (g.t1 - g.t0);
      const dpr = window.devicePixelRatio || 1;
      const ctx = over.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, over.width, over.height);
      ctx.strokeStyle = getComputedStyle(el).color; ctx.globalAlpha = 0.5;
      ctx.beginPath(); ctx.moveTo(Math.round(px) + 0.5, PAD_T); ctx.lineTo(Math.round(px) + 0.5, PAD_T + g.ph); ctx.stroke();
      ctx.globalAlpha = 1;
      const lines = [];
      let tShown = t;
      for (const s of el._chart.series) {
        let i = nearest(s.t, t);
        if (s.bool && i > 0 && s.t[i] > t) i--; // a status holds until it changes
        if (i < 0) continue;
        if (lines.length === 0) tShown = s.t[i];
        const v = s.v[i];
        const x = g.X(s.t[i]), y = s.axis.Y(v);
        if (Number.isFinite(v)) { ctx.fillStyle = s.color; ctx.beginPath(); ctx.arc(x, y, 3, 0, 7); ctx.fill(); }
        const txt = s.bool ? (v ? "on" : v === 0 ? "off" : "–") : `${fmtNum(v)}${s.unit ? " " + s.unit : ""}`;
        lines.push(`<div><span style="color:${s.color}">■</span> ${esc(s.name)}: <b>${esc(txt)}</b></div>`);
      }
      if (!tip) return;
      tip.innerHTML = `<div>${esc(fmtTime(tShown, true, el._chart.opts.zone))}</div>` + lines.join("");
      tip.hidden = false;
      const tw = tip.offsetWidth;
      tip.style.left = `${Math.max(4, Math.min(window.innerWidth - tw - 4, ev.clientX + (ev.clientX + tw + 20 > window.innerWidth ? -tw - 12 : 12)))}px`;
      tip.style.top = `${ev.clientY + 12}px`;
    };
    over.addEventListener("pointermove", move);
    over.addEventListener("pointerdown", move);
    over.addEventListener("pointerleave", clear);
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }

  window.BalerChart = { draw, downsample, nearest, fmtTime, fmtNum, COLORS, swatch, setZone, sharedZone, wall, unwall, parse };
})();
