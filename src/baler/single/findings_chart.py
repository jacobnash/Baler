"""A finding's frozen chart, drawn from its snapshot alone (never from live data), as SVG for pages and as PNG for
email and spreadsheets. Fault periods are shaded; gaps are gaps (a line never bridges missing data). Series in
the flagged point's unit share its scale; others are drawn dashed on their own scale, said in the legend. No two
lines share both colour and style (#499): past six lines the colours come round again with another dash pattern.

No dependencies: the PNG is written with zlib and struct, with no text in it; its legend is the caption beside it."""

from __future__ import annotations

import math
import struct
import zlib
from html import escape

COLORS = [(11, 107, 203), (230, 81, 0), (46, 125, 50), (142, 36, 170), (0, 131, 143), (121, 85, 72)]
# A line's dash pattern (on, off, ... in pixels or points) and its name in the legend: the first of each kind is the
# one every chart drew before (solid on the main scale, dashed on its own); a colour used again takes the next.
MAIN_STYLES = [([], "solid"), ([2, 2], "dotted"), ([8, 2, 2, 2], "dash-dot")]
OWN_STYLES = [([4, 3], "dashed"), ([9, 3], "long dashes"), ([2, 5], "sparse dots")]
SHADE = (255, 224, 178)
GRID = (225, 228, 232)


def _hex(c) -> str:
    return "#{:02x}{:02x}{:02x}".format(*c)


def _scales(snap: dict) -> tuple[list[dict], str | None]:
    """Each drawable series with its y range; the flagged point's unit is the main scale."""
    series = [s for s in snap.get("series") or [] if s.get("t") and any(v is not None for v in s.get("v") or [])]
    main_unit = next((s.get("unit") for s in series if s.get("role") == "flagged"), None)
    by_unit: dict = {}
    for s in series:
        vals = [v for v in s["v"] if v is not None]
        u = s.get("unit") if s.get("unit") == main_unit else ("own", s["point"])
        lo, hi = by_unit.get(u, (min(vals), max(vals)))
        by_unit[u] = (min(lo, min(vals)), max(hi, max(vals)))
    out, used = [], {}
    for i, s in enumerate(series):
        u = s.get("unit") if s.get("unit") == main_unit else ("own", s["point"])
        lo, hi = by_unit[u]
        if not math.isfinite(hi - lo) or not math.isfinite((hi - lo) * 1.2):
            continue  # values so far apart a scale can't hold them: left off the chart, said in the legend
        if hi - lo < 1e-9:
            lo, hi = lo - 1, hi + 1
        pad = (hi - lo) * 0.08
        main, c = u == main_unit, i % len(COLORS)
        tier = used[main, c] = used.get((main, c), -1) + 1  # how many lines of this kind already wear this colour
        styles = MAIN_STYLES if main else OWN_STYLES
        dash, how = styles[tier % len(styles)]
        out.append({**s, "lo": lo - pad, "hi": hi + pad, "main": main, "color": COLORS[c], "dash": dash, "how": how,
                    "tier": tier})
    return out, main_unit


def _runs(s: dict):
    """Unbroken stretches of (t seconds, v): split at nulls and at gaps longer than 3 intervals (10 min at least)."""
    gap = max(3 * (s.get("interval_s") or 0), 600) * 1000
    if s.get("averaged_s"):
        gap = max(gap, 3 * s["averaged_s"] * 1000)
    run, prev = [], None
    for t, v in zip(s["t"], s["v"]):
        if v is None or (prev is not None and t - prev > gap):
            if len(run) > 0:
                yield run
            run = []
        if v is not None:
            run.append((t / 1000, v))
        prev = t
    if run:
        yield run


def legend(snap: dict) -> list[str]:
    """One line per series: colour, name, unit, its scale when it isn't the main one; then the shading."""
    series, main_unit = _scales(snap)
    names = ["blue", "orange", "green", "purple", "teal", "brown"]
    out = []
    for s in series:
        unit = s.get("unit") or ""
        if s["main"]:
            scale = f" ({s['how']})" if s["tier"] else ""
        else:
            scale = f" ({s['how']}, its own scale {s['lo']:.4g} to {s['hi']:.4g} {unit})"
        out.append(f"{names[COLORS.index(s['color'])]}: {s['dis']} ({s['role']}), {unit}{scale}".replace(", )", ")"))
    w = snap.get("window") or {}
    out.append(f"shaded: in fault; window {w.get('start_local')} to {w.get('end_local')}")
    if main_unit is not None and any(s["main"] for s in series):
        lo = min(s["lo"] for s in series if s["main"])
        hi = max(s["hi"] for s in series if s["main"])
        out.append(f"scale {lo:.4g} to {hi:.4g} {main_unit}")
    if any(s.get("averaged_s") for s in series):
        out.append("some series averaged into buckets: " + ", ".join(
            f"{s['dis']} every {s['averaged_s']} s" for s in series if s.get("averaged_s")))
    drawn = {s["point"] for s in series}
    left = [s.get("dis") or s.get("point") for s in snap.get("series") or []
            if s.get("t") and any(v is not None for v in s.get("v") or []) and s.get("point") not in drawn]
    if left:
        out.append("not drawn, their values too far apart for a scale: " + ", ".join(map(str, left)))
    gaps = sum(len(s.get("gaps") or []) for s in snap.get("series") or [])
    if gaps:
        out.append(f"{gaps} gap{'s' if gaps != 1 else ''} in the data, left blank")
    return out


def svg(snap: dict, width: int = 640, height: int = 220) -> str:
    """The chart as SVG text, with its axis times and scale written on it."""
    w = snap.get("window") or {}
    a, b = w.get("start"), w.get("end")
    series, main_unit = _scales(snap)
    if not a or not b or b <= a:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
    L, R, T, B = 48, 8, 8, 28
    pw, ph = width - L - R, height - T - B
    x = lambda t: L + (t - a) / (b - a) * pw
    parts = [(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" role="img" '
             f'aria-label="evidence chart">'), (f'<rect x="{L}" y="{T}" width="{pw}" height="{ph}" fill="#fff" '
             'stroke="#d0d7de"/>')]
    for fa, fb in snap.get("faults") or []:
        parts.append(f'<rect x="{x(fa):.1f}" y="{T}" width="{max(1.0, x(fb) - x(fa)):.1f}" height="{ph}" '
                     f'fill="{_hex(SHADE)}"/>')
    for s in series:
        y = lambda v, s=s: T + ph - (v - s["lo"]) / (s["hi"] - s["lo"]) * ph
        dash = f' stroke-dasharray="{" ".join(map(str, s["dash"]))}"' if s["dash"] else ""
        for run in _runs(s):
            pts = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in run)
            if len(run) == 1:
                parts.append(f'<circle cx="{x(run[0][0]):.1f}" cy="{y(run[0][1]):.1f}" r="1.5" fill="{_hex(s["color"])}"/>')
            else:
                parts.append(f'<polyline fill="none" stroke="{_hex(s["color"])}" stroke-width="1.5"{dash} points="{pts}"/>')
    mains = [s for s in series if s["main"]]
    if mains:
        lo, hi = min(s["lo"] for s in mains), max(s["hi"] for s in mains)
        u = escape(main_unit or "")
        parts.append(f'<text x="{L - 4}" y="{T + 10}" font-size="10" text-anchor="end">{hi:.4g} {u}</text>')
        parts.append(f'<text x="{L - 4}" y="{T + ph}" font-size="10" text-anchor="end">{lo:.4g} {u}</text>')
    parts.append(f'<text x="{L}" y="{height - 8}" font-size="10">{escape(str(w.get("start_local") or ""))}</text>')
    parts.append(f'<text x="{L + pw}" y="{height - 8}" font-size="10" text-anchor="end">'
                 f'{escape(str(w.get("end_local") or ""))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def png(snap: dict, width: int = 560, height: int = 180) -> bytes:
    """The same chart as a PNG (no text: legend() is its caption)."""
    px = bytearray(b"\xff" * (width * height * 3))

    def put(x, y, c):
        if 0 <= x < width and 0 <= y < height:
            i = (y * width + x) * 3
            px[i:i + 3] = bytes(c)

    def line(x0, y0, x1, y1, c, dash=()):
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, n, cycle = dx + dy, 0, sum(dash)
        while True:
            at, on = n % cycle if cycle else 0, True
            for k, part in enumerate(dash):  # on for the first part, off for the next, and so on
                if at < part:
                    on = k % 2 == 0
                    break
                at -= part
            if on:
                put(x0, y0, c)
                put(x0, y0 + 1, c)
            n += 1
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    w = snap.get("window") or {}
    a, b = w.get("start"), w.get("end")
    if a and b and b > a:
        L, R, T, B = 4, 4, 4, 4
        pw, ph = width - L - R, height - T - B
        X = lambda t: int(L + (t - a) / (b - a) * pw)
        for fa, fb in snap.get("faults") or []:
            for xx in range(X(fa), max(X(fb), X(fa) + 1)):
                for yy in range(T, T + ph):
                    put(xx, yy, SHADE)
        for k in range(5):
            yy = T + int(ph * k / 4)
            for xx in range(L, L + pw):
                put(xx, yy, GRID)
        series, _main = _scales(snap)
        for s in series:
            Y = lambda v, s=s: int(T + ph - (v - s["lo"]) / (s["hi"] - s["lo"]) * ph)
            for run in _runs(s):
                prev = None
                for t, v in run:
                    p = (X(t), Y(v))
                    if prev:
                        line(prev[0], prev[1], p[0], p[1], s["color"], s["dash"])
                    else:
                        put(p[0], p[1], s["color"])
                    prev = p
    raw = b"".join(b"\x00" + bytes(px[y * width * 3:(y + 1) * width * 3]) for y in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def pdf_ops(snap: dict, x0: float, y0: float, width: float, height: float, text) -> str:
    """The same chart as PDF drawing operators in the box (x0, y0) to (x0 + width, y0 + height), PDF points with
    y up: vector lines, so it prints sharp. text(x, y, s, size, right=False) gives the operators for one label."""
    w = snap.get("window") or {}
    a, b = w.get("start"), w.get("end")
    if not a or not b or b <= a:
        return ""
    L, B = 52, 14
    px, py, pw, ph = x0 + L, y0 + B, width - L - 4, height - B - 4
    X = lambda t: px + (t - a) / (b - a) * pw
    rgb = lambda c: " ".join(f"{v / 255:.3f}" for v in c)
    out = ["q", f"{rgb((255, 255, 255))} rg {px:.1f} {py:.1f} {pw:.1f} {ph:.1f} re f"]
    for fa, fb in snap.get("faults") or []:
        lo, hi = max(X(fa), px), min(X(fb), px + pw)
        if hi >= lo:
            out.append(f"{rgb(SHADE)} rg {lo:.1f} {py:.1f} {max(0.7, hi - lo):.1f} {ph:.1f} re f")
    out.append(f"{rgb(GRID)} RG 0.4 w")
    for k in range(5):
        yy = py + ph * k / 4
        out.append(f"{px:.1f} {yy:.1f} m {px + pw:.1f} {yy:.1f} l S")
    out.append(f"{rgb((208, 215, 222))} RG 0.6 w {px:.1f} {py:.1f} {pw:.1f} {ph:.1f} re S")
    series, main_unit = _scales(snap)
    out.append("1 J 1 j 1.1 w")
    for s in series:
        Y = lambda v, s=s: py + (v - s["lo"]) / (s["hi"] - s["lo"]) * ph
        out.append(f"{rgb(s['color'])} RG {rgb(s['color'])} rg " + f"[{' '.join(map(str, s['dash']))}] 0 d")
        for run in _runs(s):
            if len(run) == 1:
                t, v = run[0]
                out.append(f"{X(t) - 0.8:.1f} {Y(v) - 0.8:.1f} 1.6 1.6 re f")
                continue
            path = [f"{X(t):.2f} {Y(v):.2f} {'m' if i == 0 else 'l'}" for i, (t, v) in enumerate(run)]
            out.append(" ".join(path) + " S")
    out.append("[] 0 d 0 g")
    mains = [s for s in series if s["main"]]
    if mains:
        lo, hi = min(s["lo"] for s in mains), max(s["hi"] for s in mains)
        u = main_unit or ""
        out.append(text(px - 3, py + ph - 6, f"{hi:.4g} {u}", 7, right=True))
        out.append(text(px - 3, py, f"{lo:.4g} {u}", 7, right=True))
    out.append(text(px, y0 + 2, str(w.get("start_local") or ""), 7))
    out.append(text(px + pw, y0 + 2, str(w.get("end_local") or ""), 7, right=True))
    out.append("Q")
    return "\n".join(out)
