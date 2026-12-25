"""Hunting and short cycling, each the way an engineer would judge it.

Two different problems:

* **Hunting** (modulating loops: valves, dampers, fan and pump speed, duct
  static, discharge and zone temperature). A spectral question. Over sliding
  windows at three scales the signal is detrended, tapered (Hann) and its
  spectrum taken; a window counts when one peak stands well above the rest of
  the band and a sine at that period explains much of the window's variance.
  Three such windows in a row, at the same period, make an episode. Each
  episode reports its period, amplitude (half the typical peak-to-peak swing),
  when it started and ended, how many cycles and how much actuator travel,
  since travel is what wears a valve out.

* **Short cycling** (on/off equipment: compressors, chillers, boilers, pumps,
  fans). An event question. Starts and stops come from a run status, or from
  edges in kW or speed when there is none; a start is a *short cycle* when the
  run that follows is shorter than `min_on` or the stop before it shorter than
  `min_off`. Three short cycles within an hour make an episode, so a single
  trip and restart is not cycling, and equipment that stages often but runs
  properly each time is not cycling either.

What a trend can show is stated, not guessed: a regular trend sampled every
`dt` cannot show an oscillation shorter than about 4·dt, so a 15-minute trend
gets the verdict "too coarse to judge hunting" with the sampling it needs,
never "no hunting". Change-of-value trends (uneven samples) are judged on a
zero-order-hold resample, which is what a COV value means between changes;
`bench` in tests compares that with Lomb-Scargle on the raw samples.

Not hunting, by construction: a setpoint step and its settling (fewer than
three windows of persistent periodicity), start-up ramps and daily or weekly
patterns (detrended, and longer than the longest period searched, 45 min), a
noisy sensor (no peak stands out; little variance explained), a valve held at
0 or 100 (no variance).

Pure numpy; times are epoch seconds.
"""

from __future__ import annotations

import math

import numpy as np

# periods searched (s): 1.5 to 45 minutes; HVAC loop hunting sits in 1-30 min
P_MIN, P_MAX = 90.0, 45 * 60.0
# (window s, shortest period s, longest period s): a period is judged in a window holding 4 to 20 cycles
SCALES = ((30 * 60, P_MIN, 7.5 * 60), (90 * 60, 7.5 * 60, 22.5 * 60), (180 * 60, 22.5 * 60, P_MAX))
PERSIST = 3            # windows in a row at the same period
SAME_PERIOD = 0.15     # "the same period": within 15%
MIN_R2 = 0.45          # a sine at the peak explains at least this share of the window's variance
MIN_PROMINENCE = 6.0   # peak power over the band's median power
SAMPLES_PER_CYCLE = 4  # a regular trend shows periods of 4 samples and longer


# ------------------------------------------------------------ sampling

def sampling(t: np.ndarray) -> dict:
    """How a trend was sampled, and the shortest period it can show."""
    t = np.asarray(t, float)
    if len(t) < 3:
        return {"samples": len(t), "median_s": None, "irregular": False, "shortest_period_s": None}
    d = np.diff(t)
    d = d[d > 0]
    med = float(np.median(d)) if len(d) else None
    # change-of-value: gaps spread widely (quiet hours between bursts of changes)
    irregular = bool(len(d) > 10 and np.percentile(d, 90) > 4 * max(np.percentile(d, 10), 1e-9))
    shortest = None if med is None else (SAMPLES_PER_CYCLE * float(np.percentile(d, 10)) if irregular
                                         else SAMPLES_PER_CYCLE * med)
    return {"samples": len(t), "median_s": med, "irregular": irregular, "shortest_period_s": shortest}


def coarse_verdict(s: dict) -> str | None:
    """None when the trend can show hunting; else the reason, in words."""
    if s["median_s"] is None:
        return "too few samples to judge"
    if s["shortest_period_s"] > P_MAX:
        return (f"trend too coarse to judge: samples every {_dur(s['median_s'])} show nothing faster than "
                f"{_dur(s['shortest_period_s'])}; hunting is usually 1 to 30 minutes, so this needs "
                f"1-minute (or change-of-value) data")
    return None


# ------------------------------------------------------------ spectra

def _hann(t, t0, w):
    return 0.5 - 0.5 * np.cos(2 * np.pi * (t - t0) / w)


def _detrend(t, x):
    a = np.vstack([t - t.mean(), np.ones_like(t)]).T
    coef, *_ = np.linalg.lstsq(a, x, rcond=None)
    return x - a @ coef


def _freqs(p_lo, p_hi, w):
    df = 1.0 / (8 * w)  # 8x oversampled against the window's resolution
    return np.arange(1.0 / p_hi, 1.0 / p_lo + df, df)


def spectrum_fft(t, x, t0, w, p_lo, p_hi, grid_s=None):
    """Zero-order-hold resample onto an even grid, then a tapered, zero-padded rFFT."""
    grid_s = grid_s or max(min(p_lo / 8, np.median(np.diff(t)) if len(t) > 1 else p_lo / 8), 5.0)
    g = np.arange(t0, t0 + w, grid_s)
    idx = np.clip(np.searchsorted(t, g, side="right") - 1, 0, len(t) - 1)
    y = _detrend(g, x[idx]) * _hann(g, t0, w)
    n = len(g)
    nfft = 1 << math.ceil(math.log2(n * 8))
    p = np.abs(np.fft.rfft(y, nfft)) ** 2
    f = np.fft.rfftfreq(nfft, grid_s)
    band = (f >= 1 / p_hi) & (f <= 1 / p_lo)
    return f[band], p[band]


def spectrum_ls(t, x, t0, w, p_lo, p_hi):
    """Lomb-Scargle on the raw (uneven) samples, tapered."""
    y = _detrend(t, x) * _hann(t, t0, w)
    y = y - y.mean()
    f = _freqs(p_lo, p_hi, w)
    om = 2 * np.pi * f[:, None]
    tau = np.arctan2(np.sin(2 * om * t).sum(1), np.cos(2 * om * t).sum(1)) / (2 * om[:, 0])
    arg = om * (t[None, :] - tau[:, None])
    c, s = np.cos(arg), np.sin(arg)
    p = (c @ y) ** 2 / np.maximum((c * c).sum(1), 1e-12) + (s @ y) ** 2 / np.maximum((s * s).sum(1), 1e-12)
    return f, p


def _sine_fit(t, x, f):
    """Amplitude and the share of variance a sine at f explains (after detrending)."""
    y = _detrend(t, x)
    a = np.vstack([np.cos(2 * np.pi * f * t), np.sin(2 * np.pi * f * t), np.ones_like(t)]).T
    coef, *_ = np.linalg.lstsq(a, y, rcond=None)
    resid = y - a @ coef
    var = float(np.var(y))
    r2 = 1 - float(np.var(resid)) / var if var > 0 else 0.0
    return float(math.hypot(coef[0], coef[1])), r2


def _peak(f, p):
    """Peak frequency, refined by a parabola through the top three bins."""
    i = int(np.argmax(p))
    if 0 < i < len(p) - 1:
        a, b, c = np.log(p[i - 1] + 1e-30), np.log(p[i] + 1e-30), np.log(p[i + 1] + 1e-30)
        den = a - 2 * b + c
        off = 0.5 * (a - c) / den if den else 0.0
        return float(f[i] + off * (f[1] - f[0])), i
    return float(f[i]), i


# ------------------------------------------------------------ hunting

def _windows(t, x, method, deadband, p_floor=P_MIN):
    """Every flagged window: (scale, start, end, period, amplitude, r2, prominence)."""
    out = []
    for w, p_lo, p_hi in SCALES:
        p_lo = max(p_lo, p_floor)
        if p_lo >= p_hi:
            continue
        step = w / 3
        # windows on the clock (multiples of the hop since the epoch), not from the first sample: the same
        # windows whatever span is read, so a replay and a live judgement agree on a moment
        t0 = np.floor(t[0] / step) * step
        while t0 + w <= t[-1] + step / 2:
            a, b = np.searchsorted(t, t0), np.searchsorted(t, t0 + w)
            # a COV value holds from its last change, so the window starts from the sample before it
            a = max(a - 1, 0)
            tt, xx = t[a:b], x[a:b]
            # this window's own sampling must show the scale's shortest period (trends change resolution)
            local = np.median(np.diff(tt)) if len(tt) > 2 else np.inf
            if len(tt) >= 8 and SAMPLES_PER_CYCLE * local <= p_lo * 1.01 and np.ptp(xx) > 2 * deadband:
                # the whole band the window can show, so the background is not the peak's own lobe
                wide = (max(p_floor, P_MIN * 0.5), w / 2)
                if method == "ls":
                    f, p = spectrum_ls(tt, xx, t0, w, *wide)
                else:
                    f, p = spectrum_fft(tt, xx, t0, w, *wide)
                inband = (f >= 1 / p_hi) & (f <= 1 / p_lo)
                if inband.sum() > 2 and p[inband].max() > 0:
                    k = np.flatnonzero(inband)
                    fp, i = _peak(f[k], p[k])
                    i = k[i]
                    lobe = np.abs(f - f[i]) <= 3 / w  # Hann main lobe and a little more
                    bg = np.median(p[~lobe]) if (~lobe).sum() > 4 else np.median(p)
                    prom = float(p[i] / max(bg, 1e-30))
                    # a real peak falls away on its long-period side too: a step, a ramp or a start-up
                    # leaks power that keeps rising toward long periods, and its in-band maximum is
                    # only the band's edge
                    side = (f < fp) & (f >= fp / 1.5)
                    falls = side.any() and p[side].min() < 0.5 * p[i]
                    amp, r2 = _sine_fit(tt, xx, fp)
                    if falls and r2 >= MIN_R2 and prom >= MIN_PROMINENCE and amp >= deadband:
                        out.append((w, t0, t0 + w, 1 / fp, amp, r2, prom))
            t0 += step
    return out


def _episodes(flags):
    """Runs of PERSIST or more windows in a row (same scale) at the same period, merged across scales."""
    eps = []
    by_scale: dict = {}
    for fl in flags:
        by_scale.setdefault(fl[0], []).append(fl)
    for w, fls in by_scale.items():
        run: list = []
        for fl in fls:
            if run and abs(fl[1] - run[-1][1] - w / 3) < 1 and abs(fl[3] / run[-1][3] - 1) <= SAME_PERIOD:
                run.append(fl)
                continue
            if len(run) >= PERSIST:
                eps.append(run)
            run = [fl]
        if len(run) >= PERSIST:
            eps.append(run)
    spans = sorted(((r[0][1], r[-1][2], r) for r in eps), key=lambda e: e[0])
    merged: list = []
    for a, b, r in spans:
        if merged and a <= merged[-1][1] and abs(np.median([x[3] for x in r]) /
                                                 np.median([x[3] for x in merged[-1][2]]) - 1) <= 0.25:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]), merged[-1][2] + r)
        else:
            merged.append((a, b, r))
    return merged


def _turns(t, x, deadband):
    """Indices of the extrema where the signal reverses, ignoring moves within deadband."""
    turns = []
    direction = 0
    ext = 0
    for i in range(1, len(x)):
        if direction == 0:
            if abs(x[i] - x[0]) > deadband:
                direction, ext = (1 if x[i] > x[0] else -1), i
        elif direction == 1:
            if x[i] >= x[ext]:
                ext = i
            elif x[ext] - x[i] > deadband:
                turns.append(ext)
                direction, ext = -1, i
        else:
            if x[i] <= x[ext]:
                ext = i
            elif x[i] - x[ext] > deadband:
                turns.append(ext)
                direction, ext = 1, i
    return turns


def _smooth(t, x, a, b, period):
    """The span on an even grid (each value held from its sample, as a trend is), averaged over an
    eighth of a period: noise on dense samples no longer adds turns, and a sine keeps 97% of its swing."""
    if len(t) < 2:
        return t, x
    g = max(min(float(np.median(np.diff(t))), period / 16), 1.0)
    tg = np.arange(max(a, t[0]), b, g)
    if len(tg) < 4:
        return t, x
    xg = x[np.clip(np.searchsorted(t, tg, "right") - 1, 0, len(x) - 1)]
    n = round(period / 8 / g)
    if n > 1:
        k = np.ones(n) / n
        xg = np.convolve(np.pad(xg, (n // 2, n - 1 - n // 2), mode="edge"), k, mode="valid")
    return tg, xg


def _describe(t, x, a, b, flags):
    """An episode in an engineer's terms: period, amplitude, start, end, cycles, travel."""
    best = max(flags, key=lambda fl: fl[5])  # the window a sine fits best
    period = float(np.median([fl[3] for fl in flags if abs(fl[3] / best[3] - 1) <= SAME_PERIOD]))
    amp_fit = float(np.median([fl[4] for fl in flags]))
    i, j = np.searchsorted(t, a), np.searchsorted(t, b)
    tt, xx = _smooth(t[max(i - 1, 0):j], x[max(i - 1, 0):j], a, b, period)
    tr = _turns(tt, xx, 0.6 * amp_fit)
    # keep the turns that keep time with the period (half a period apart, give or take)
    good = [k for k in range(1, len(tr)) if 0.3 * period <= tt[tr[k]] - tt[tr[k - 1]] <= 0.8 * period]
    if good:
        k0, k1 = good[0] - 1, good[-1]
        start, end = float(tt[tr[k0]]), float(tt[tr[k1]])
        # the peaks themselves from the samples near each turn (the smoothed copy blunts them)
        raw = t[max(i - 1, 0):j], x[max(i - 1, 0):j]
        near = max(period / 8, 1.5 * float(np.median(np.diff(raw[0]))) if len(raw[0]) > 1 else 0.0)

        def peak(k, hi):
            lo_t, hi_t = tt[tr[k]] - near, tt[tr[k]] + near
            m = (raw[0] >= lo_t) & (raw[0] <= hi_t)
            return (raw[1][m].max() if hi else raw[1][m].min()) if m.any() else xx[tr[k]]
        ext = {k: peak(k, xx[tr[k]] > xx[tr[k - 1]] if k else xx[tr[0]] > xx[tr[1]]) for k in range(len(tr))} \
            if len(tr) > 1 else {}
        swings = [abs(ext[k] - ext[k - 1]) / 2 for k in good]
        # peak to peak keeps the wave's shape (a triangle, a square) but noise on the peaks inflates it;
        # where the sine fit leaves noise above a fifth of the swing (R² under 0.9), the fit's amplitude
        amplitude = float(np.median(swings)) if np.median([fl[5] for fl in flags]) >= 0.9 else amp_fit
        cycles = (end - start) / period  # not the turns counted: noise adds turns on a slow wave
    else:
        start, end, amplitude, cycles = float(a), float(b), amp_fit, (b - a) / period
    # the actuator's travel in the oscillation: four amplitudes a cycle (sample-to-sample noise left out)
    travel = 4 * amplitude * cycles
    return {"start": start, "end": end, "period_s": round(period, 1), "amplitude": round(amplitude, 4),
            "cycles": round(cycles, 1), "travel": round(travel, 2),
            "strength": round(float(np.median([fl[5] for fl in flags])), 2), "best_window": [best[1], best[2]]}


JOIN_GAP_S = 3600  # same-period episodes closer than this are one (noise breaks the run of windows)


def _join(eps: list[dict]) -> list[dict]:
    out: list[dict] = []
    for e in sorted(eps, key=lambda e: e["start"]):
        p = out[-1] if out else None
        if p and e["start"] - p["end"] < JOIN_GAP_S and abs(e["period_s"] / p["period_s"] - 1) <= SAME_PERIOD:
            w1, w2 = p["cycles"], e["cycles"]
            out[-1] = {**(p if p["strength"] >= e["strength"] else e),
                       "start": p["start"], "end": max(p["end"], e["end"]),
                       "period_s": round((p["period_s"] * w1 + e["period_s"] * w2) / (w1 + w2), 1),
                       "amplitude": round((p["amplitude"] * w1 + e["amplitude"] * w2) / (w1 + w2), 4),
                       "cycles": round(w1 + w2, 1), "travel": round(p["travel"] + e["travel"], 2),
                       "strength": max(p["strength"], e["strength"])}
        else:
            out.append(e)
    return out


def hunting(t, x, deadband: float = 0.0, method: str = "fft") -> dict:
    """Episodes of hunting in one series. `deadband`: the smallest swing worth a verdict, in the
    series' units (valves and dampers ~1%, temperatures ~0.2°F, duct static ~0.03 inH2O)."""
    t = np.asarray(t, float)
    x = np.asarray(x, float)
    ok = np.isfinite(t) & np.isfinite(x)
    t, x = t[ok], x[ok]
    order = np.argsort(t, kind="stable")
    t, x = t[order], x[order]
    s = sampling(t)
    why = coarse_verdict(s)
    if why:
        return {"verdict": "too_coarse", "reason": why, "sampling": s, "episodes": []}
    flags = _windows(t, x, method, deadband, max(P_MIN, s["shortest_period_s"] or P_MIN))
    eps = _join([_describe(t, x, a, b, r) for a, b, r in _episodes(flags)])
    eps = [e for e in eps if e["amplitude"] >= deadband and e["cycles"] >= 3]
    note = None
    if s["shortest_period_s"] > P_MIN:
        note = (f"samples every {_dur(s['median_s'])}: oscillations faster than "
                f"{_dur(s['shortest_period_s'])} can't be seen")
    return {"verdict": "hunting" if eps else "steady", "reason": note, "sampling": s, "episodes": eps}


def evidence(t, x, episode: dict, method: str = "fft") -> dict:
    """The spectrum of an episode's best window, for the evidence view: frequencies (as periods in
    minutes), power normalised to the band's median, and the peak."""
    t = np.asarray(t, float)
    x = np.asarray(x, float)
    a, b = episode["best_window"]
    w = b - a
    i, j = max(np.searchsorted(t, a) - 1, 0), np.searchsorted(t, b)
    f, p = (spectrum_ls if method == "ls" else spectrum_fft)(t[i:j], x[i:j], a, w, P_MIN, P_MAX)
    med = max(float(np.median(p)), 1e-30)
    return {"period_min": (1 / f / 60).round(3).tolist(), "power": (p / med).round(3).tolist(),
            "peak_min": round(episode["period_s"] / 60, 2)}


def loop(series: dict) -> dict:
    """A loop's verdict from its setpoint, controlled variable and output (any may be missing):
    which of them oscillate, and at what period. Hunting is the output and the controlled
    variable at one period with a steady setpoint; a setpoint swinging at that period drives
    it; a controlled variable swinging while the output holds is a disturbance passing through."""
    res = {k: hunting(*v[:2], deadband=v[2]) for k, v in series.items() if v is not None}
    per = {k: (r["episodes"][0]["period_s"] if r["episodes"] else None) for k, r in res.items()}

    def same(a, b):
        return a is not None and b is not None and abs(a / b - 1) <= SAME_PERIOD
    sp, cv, out = per.get("setpoint"), per.get("cv"), per.get("output")
    if sp is not None and (same(sp, cv) or same(sp, out)):
        kind = "setpoint-driven"
    elif out is not None and (cv is None and "cv" not in res or same(out, cv)):
        kind = "hunting"
    elif out is not None:
        kind = "output hunting" if cv is None else "hunting"
    elif cv is not None:
        kind = "disturbance" if "output" in res else "oscillating"
    else:
        kind = "steady"
    return {"kind": kind, "periods_s": per, "parts": res}


# ------------------------------------------------------------ short cycling

def on_from_analog(t, x, floor: float | None = None) -> np.ndarray:  # t kept for symmetry with cycling()
    """On/off from kW or speed: on above a threshold between the off level and the running level,
    with hysteresis, for equipment that has no run status."""
    x = np.asarray(x, float)
    hi = float(np.nanpercentile(x, 95))
    lo = float(np.nanpercentile(x, 5))
    th = floor if floor is not None else lo + 0.3 * (hi - lo)
    if hi - lo <= 0:
        return np.zeros(len(x), bool)
    on = np.zeros(len(x), bool)
    state = x[0] > th
    for i, v in enumerate(x):
        if state and v < th - 0.1 * (hi - lo):
            state = False
        elif not state and v > th + 0.1 * (hi - lo):
            state = True
        on[i] = state
    return on


def cycling(t, on, min_on: float = 600, min_off: float = 300, per_hour: int = 3) -> dict:
    """Episodes of short cycling from an on/off series (times in s). A start is short when the run
    after it lasts under `min_on` or the stop before it under `min_off`; `per_hour` short starts
    within an hour make an episode."""
    t = np.asarray(t, float)
    on = np.asarray(on).astype(bool)
    if len(t) < 3:
        return {"verdict": "too_coarse", "reason": "too few samples to judge", "episodes": [], "starts": 0}
    d = np.diff(t)
    med = float(np.median(d))
    # recorded on change (each sample a new state, maybe with heartbeats) shows every start, however far apart
    on_change = float(np.mean(on[1:] != on[:-1])) >= 0.5
    regular = not (len(d) > 10 and np.percentile(d, 90) > 4 * max(np.percentile(d, 10), 1e-9))
    if not on_change and regular and med > min_on / 2:
        return {"verdict": "too_coarse", "starts": None, "episodes": [],
                "reason": (f"trend too coarse to judge: samples every {_dur(med)} can't show runs shorter than "
                           f"{_dur(2 * med)}; short cycling needs on/off events (change of value) or data every "
                           f"{_dur(min_on / 4)}")}
    ch = np.flatnonzero(on[1:] != on[:-1]) + 1
    starts = [i for i in ch if on[i]]
    stops = [i for i in ch if not on[i]]
    rows = []
    for i in starts:
        nxt = next((j for j in stops if j > i), None)
        prv = max((j for j in stops if j < i), default=None)
        run = (t[nxt] - t[i]) if nxt is not None else None
        rest = (t[i] - t[prv]) if prv is not None else None
        short = (run is not None and run < min_on) or (rest is not None and rest < min_off)
        rows.append((t[i], run, rest, short))
    shorts = np.array([r[0] for r in rows if r[3]])
    eps = []
    k = 0
    while k < len(shorts):
        j = k
        while j + 1 < len(shorts) and shorts[j + 1] - shorts[j] <= 3600 / per_hour * 1.5:
            j += 1
        win = shorts[k:j + 1]
        dense = any(np.sum((win >= a) & (win < a + 3600)) >= per_hour for a in win)
        if dense:
            inside = [r for r in rows if win[0] <= r[0] <= win[-1]]
            runs = [r[1] for r in inside if r[1] is not None]
            rests = [r[2] for r in inside if r[2] is not None and r[0] > win[0]]
            end = win[-1] + (min(runs[-1], min_on) if runs else 0)  # not the normal run that may follow
            hours = max((end - win[0]) / 3600, 1 / 60)
            eps.append({"start": float(win[0]), "end": float(end), "starts": len(inside),
                        "starts_per_hour": round(len(inside) / max(hours, 1.0) if hours >= 1 else len(inside), 1),
                        "median_on_s": round(float(np.median(runs)), 1) if runs else None,
                        "median_off_s": round(float(np.median(rests)), 1) if rests else None,
                        "short_starts": len(win)})
        k = j + 1
    return {"verdict": "cycling" if eps else "steady", "reason": None, "starts": len(starts), "episodes": eps,
            "min_on_s": min_on, "min_off_s": min_off}


# ------------------------------------------------------------ words

def _dur(s: float) -> str:
    if s is None:
        return "?"
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        m = s / 60
        return f"{m:.0f} min" if abs(m - round(m)) < 0.05 or m >= 10 else f"{m:.1f} min"
    return f"{s / 3600:.1f} h"


def words_hunting(ep: dict, unit: str = "") -> str:
    u = f" {unit}" if unit else ""
    return (f"Oscillating every {_dur(ep['period_s'])}, ±{ep['amplitude']:.3g}{u}, for {_dur(ep['end'] - ep['start'])} "
            f"({ep['cycles']:.0f} cycles, {ep['travel']:.4g}{u} of travel).")


def words_cycling(ep: dict) -> str:
    return (f"{ep['starts']} starts in {_dur(ep['end'] - ep['start'])} ({ep['starts_per_hour']:.3g} an hour), "
            f"typically on {_dur(ep['median_on_s'])} and off {_dur(ep['median_off_s'])}.")


# ------------------------------------------------------------ defaults and pandas glue

_DEADBANDS = {"%": 1.0, "°F": 0.3, "°C": 0.15, "inH₂O": 0.03, "inH2O": 0.03, "Pa": 7.0, "psi": 0.2, "cfm": 25.0,
              "L/s": 12.0, "Hz": 0.5, "%RH": 1.0}


def default_deadband(unit: str | None, values=None) -> float:
    """The smallest swing worth a verdict, by unit (else 1% of the series' usual range)."""
    if unit in _DEADBANDS:
        return _DEADBANDS[unit]
    if values is not None and len(values):
        v = np.asarray(values, float)
        v = v[np.isfinite(v)]
        if len(v):
            return max(0.01 * float(np.percentile(v, 95) - np.percentile(v, 5)), 1e-6)
    return 0.0


def _epoch(index) -> np.ndarray:
    import pandas as pd

    return ((index - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)).to_numpy(np.int64) / 1000.0


def hunting_series(s, deadband: float | None = None, unit: str | None = None, method: str = "fft") -> dict:
    """`hunting` on a pandas Series with a tz-aware index."""
    s = s.dropna()
    v = s.astype(float).to_numpy()
    return hunting(_epoch(s.index), v, deadband if deadband is not None else default_deadband(unit, v), method)


def cycling_series(s, min_on: float = 600, min_off: float = 300, per_hour: int = 3, analog: bool | None = None) -> dict:
    """`cycling` on a pandas Series: a Bool run status, or kW/speed (`analog`) turned into on/off."""
    s = s.dropna()
    if analog is None:
        analog = s.dtype != bool and not set(np.unique(s.astype(float).to_numpy())) <= {0.0, 1.0}
    v = s.astype(float).to_numpy()
    on = on_from_analog(_epoch(s.index), v) if analog else v > 0.5
    return cycling(_epoch(s.index), on, min_on, min_off, per_hour)
