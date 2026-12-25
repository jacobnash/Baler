"""
Energy for single-node Baler: meters, tariffs, cost, degree days,
normalisation and weather-normalised baselines, per site and across a
portfolio.

Meters are found by their tags, no setup: a site's electricity is its
`elec meter` equips (its `siteMeter` if one is tagged, never a `submeterOf`
one), and from each meter its `elec energy` register (cumulative kWh) or,
with no register, its `elec power` points (kW, averaged per hour). A
chiller's own kW point is not a meter and is not counted.

From a register, each interval's use is its increase, put in the hour the
interval ends in (a reading at 13:00 closes 12:45-13:00). A fall is never
counted as negative use:
- past the point's `maxVal`, from above half of it to below, the register
  rolled over: the use is maxVal - before + after;
- otherwise it was reset or the meter replaced. That interval is estimated
  from the same meter's kW (their mean over it, times its length) and the
  estimate is reported; with no kW the interval is left out and the figure
  is marked doubtful.
Where a meter has both, the register is reconciled against its integrated
kW over the hours both cover. If they differ by more than 5 % the site's
figure is marked doubtful, with the two figures and the difference
(`doubtful`, `doubtful_reason`, `energy_check`). The register stays the
figure: it is what a utility bills from.

Tariffs are rates, assigned to sites (a site with none gets the default, if
one is marked default):

    {"name", "currency": "USD", "energy_rate": 0.12 (per kWh),
     "tou": [{"days": "weekdays"|"weekends"|"all", "from": "14:00", "to": "19:00", "rate": 0.25}],
     "demand_rate": 15.0 (per kW of each billing month's peak demand), "fixed_monthly": 50.0,
     "demand_interval_min": 15 | 30 | 60, "demand_window": "fixed" | "sliding",
     "gas_rate": 0.035 (per kWh of fuel; prices heating faults, baler.single.fault_cost)}

A period's cost is billed as a utility bills it, by calendar month in the
site's time zone:
- energy: each hour's kWh at that hour's rate (time-of-use in local time);
- demand: once a month, on that month's peak demand, the highest average
  kW over the tariff's demand interval (15 minutes unless it says 30 or 60;
  fixed intervals from the hour, or sliding windows), times demand_rate;
- fixed: fixed_monthly once a month, never prorated.
A meter's kW reading is the average over the interval it ends (a reading at
14:15 covers 14:00-14:15), as utilities stamp interval data; a point tagged
`hisIntervalStart` stamps the start instead and is read accordingly. Hours,
time-of-use periods and demand intervals all take the readings they end.
Demand and fixed are in the cost only for months the range and the meter's
data cover whole (a month with no readings costs nothing). A
range that covers part of a month (yesterday, this week) gets its energy
cost, and that month's demand and fixed charges are listed month to date
(`billing`, `cost_note`), not added: a day's cost never carries a month's
demand charge. Every month gets its peak and when it occurred (`peak_at`,
the start of the interval). (SkySpark's energy ext models bills in more
detail - blocks, ratchets, taxes; that is not here.)

Normalisation: kWh per unit of the site's `area` tag, and heating and
cooling degree days from the site's weather (baler.single.weather; base
65 °F or 18 °C by the temperature's unit).

Baseline (IPMVP option C, the usual whole-building model): daily kWh on a
baseline period, fitted by baler.single.mv against day type (weekday,
weekend) and heating and cooling degree days. The best of the candidate
models is chosen by CV(RMSE), among those whose slopes make physical sense.
It is checked against Guideline 14's limits, as LBNL's M&V 2.0 guidance
applies them, before any saving is claimed. The report period's expected
use comes from its own weather and days. Savings = expected - actual, with
Guideline 14's uncertainty at 90 %. A saving inside that band is not a
finding, and an unreliable model reports none.

    GET  /energy?range=pastMonth&sites=a,b            portfolio: per site kWh, peak kW, cost, kWh/area, HDD/CDD, daily kWh
    GET  /energy/baseline?site=..&baseline=2026-01-01..2026-06-30&range=pastMonth
    GET  /energy/tariffs     POST /energy/tariffs {..., default?, id?}     DELETE /energy/tariffs/<id>   (admin edits)
    POST /energy/sites {site, tariff_id|null}                                                          (admin)
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid

from baler.single import ranges

# Runs in the console's worker. Inputs: SITES (ids or None), RANGE, TARIFFS
# {site id: tariff or None}. Returns per-site figures and daily series.
TEMPLATE = r'''
import math

def _num(v, nd=3):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else round(v, nd)

_sites = read_all("site")
if SITES is not None and len(_sites):
    _sites = _sites[_sites["id"].isin(SITES)]
_meters = read_all("elec and meter and equip")
_pts = read_all("point and his and elec and (energy or power)")
_weather = read_all("weatherStation and equip")
_wpts = read_all("point and weather and air and temp")

def _meter_points(site):
    m = _meters[_meters["siteRef"] == site] if len(_meters) and "siteRef" in _meters else _meters.iloc[0:0]
    if "submeterOf" in m:
        m = m[m["submeterOf"].isna()]
    if "siteMeter" in m and m["siteMeter"].fillna(False).astype(bool).any():
        m = m[m["siteMeter"].fillna(False).astype(bool)]
    if not len(m) or not len(_pts) or "equipRef" not in _pts:
        return [], [], {}
    p = _pts[_pts["equipRef"].isin(m["id"])]
    energy = list(p[p["energy"].fillna(False).astype(bool)]["id"]) if "energy" in p else []
    power = list(p[p["power"].fillna(False).astype(bool)]["id"]) if "power" in p else []
    return energy, power, dict(zip(p["id"], p["equipRef"]))

TOL = 0.05  # register against integrated kW: a wider disagreement makes the figure doubtful

def _ends(h):
    """QA audit 3: a meter's kW reading is the average over the interval it ENDS (14:15 covers 14:00-14:15),
    as utilities and most meters stamp them. A point tagged hisIntervalStart stamps the start instead: its
    readings are moved to their interval's end (by the point's own reading interval), so every figure below
    (hourly kWh, TOU hours, demand intervals, the peak's time) takes one convention."""
    if "hisIntervalStart" not in _pts:
        return h
    starts = set(_pts[_pts["hisIntervalStart"].fillna(False).astype(bool)]["id"])
    for c in [c for c in h.columns if c in starts]:
        s = h[c].dropna()
        if len(s) > 1:
            step = pd.Series(s.index[1:] - s.index[:-1]).median()
            h[c] = s.set_axis(s.index + step).reindex(h.index.union(s.index + step))
    return h.sort_index()

def _by_end(s, freq):
    """Readings into intervals of `freq` by the interval each reading ends: (t, t + freq], labelled t."""
    return s.resample(freq, closed="right", label="left")

def _kwh_hours(kw):
    """Each hour's kWh from kW readings: each reading is its kW over its own interval (the shorter of the
    gaps before and after it, the first and last the usual interval nearby at most, so a gap isn't filled in and a change of cadence, such as the 1-minute
    fortnight, stays right), in the hour it ends. A partial hour is what was read, not its mean times the
    whole hour: an hour in progress with three of its four readings is three quarters of an hour, as the
    register's three steps are (QA audit 4 follow-up: every day in progress read doubtful by that gap)."""
    if isinstance(kw, pd.DataFrame):
        cols = [_kwh_hours(kw[c]) for c in kw.columns]
        return pd.concat(cols, axis=1).sum(axis=1, min_count=1) if cols else pd.Series(dtype=float)
    s = kw.dropna()
    if not len(s):
        return pd.Series(dtype=float)
    if len(s) == 1:
        return _by_end(s * 0.25, "1h").sum(min_count=1)  # one reading: taken as a quarter hour
    gap = pd.Series(s.index, index=s.index).diff().dt.total_seconds() / 3600
    # the ends have one neighbour: the usual interval there, the median of the nearby gaps (not the range's:
    # a month holding the demo's 1-minute fortnight has a 1-minute median, and its last 15-minute reading
    # counted one minute)
    usual = gap.rolling(5, min_periods=1).median().bfill()
    after = gap.shift(-1)
    w = pd.concat([gap.fillna(usual), after.fillna(usual)], axis=1).min(axis=1)
    return _by_end(s * w, "1h").sum(min_count=1)

def _kw_energy(kw, t0, t1):
    """kWh from a meter's kW samples over (t0, t1]: their mean times the hours, or None with no samples."""
    if kw is None:
        return None
    seg = kw[(kw.index > t0) & (kw.index <= t1)].dropna()
    if not len(seg):
        return None
    return float(seg.mean()) * (t1 - t0).total_seconds() / 3600

def _register_steps(s, kw, maxv, lo=None, hi=None):
    """A register's use per reading interval, indexed by the interval's end. A fall is never counted
    as negative use: past the register's maxVal it rolled over (maxVal - before + after); otherwise it
    was reset or the meter replaced, and the interval is estimated from the meter's kW, or left out
    (unrecovered) when there is no kW for it."""
    s = s.dropna().sort_index()
    d = s.diff().iloc[1:]
    info = {"resets": 0, "rollovers": 0, "estimated_kwh": 0.0, "unrecovered": 0}
    for t in d.index[d < 0]:
        if (lo is not None and t <= lo) or (hi is not None and t > hi):
            continue  # a margin reading's interval, outside the range: not this range's to count (QA audit 4)
        k = s.index.get_loc(t)
        before, after, t0 = float(s.iloc[k - 1]), float(s.iloc[k]), s.index[k - 1]
        if maxv and before > 0.5 * maxv and after < 0.5 * maxv:
            d[t] = maxv - before + after
            info["rollovers"] += 1
            continue
        info["resets"] += 1
        est = _kw_energy(kw, t0, t)
        if est is None:
            d[t] = float("nan")
            info["unrecovered"] += 1
        else:
            d[t] = est
            info["estimated_kwh"] += est
    return d, info

def _hourly(steps):
    """Per hour from per-interval use: a reading at 13:00 closes 12:45-13:00, so it belongs to 12:00-13:00."""
    return steps.resample("1h", closed="right", label="left").sum(min_count=1)

def _hourly_kwh(site, tz):
    """Each hour's kWh for the site, its kW (demand), the meter points used, and the check of the
    figure: registers reconciled against the same meters' integrated kW (see the module's docstring)."""
    energy, power, owner = _meter_points(site)
    parts, used = [], 0
    check = {"method": None, "register_kwh": None, "kw_kwh": None, "difference_pct": None, "resets": 0,
             "rollovers": 0, "estimated_kwh": 0.0, "unrecovered_intervals": 0, "doubtful_days": {}, "doubtful": False,
             "reasons": []}
    raw_kw, kw, kw_margin = None, None, None
    powers = []  # each meter's power, for demand: (kW samples, "sample") or (average over each interval, "interval")
    if power:  # a reading closes its interval: those in (start, end], read with an hour's margin for moved ones
        early = (pd.Timestamp(RANGE_START) - pd.Timedelta(hours=1)).isoformat()
        late = (pd.Timestamp(RANGE_END) + pd.Timedelta(hours=1)).isoformat()
        h = _ends(his_read(power, early, late, tz=tz).apply(pd.to_numeric, errors="coerce"))
        kw_margin = h  # with the margin: a reset at the range's edge is estimated from the kW around it
        h = h[(h.index > pd.Timestamp(RANGE_START)) & (h.index <= pd.Timestamp(RANGE_END))]
        raw_kw = h[[c for c in h.columns if h[c].notna().any()]]
        if len(raw_kw.columns):
            kw = _kwh_hours(raw_kw)
    with_register = set()
    if energy:  # an hour either side: the first interval's use is its increase over the reading before, and
        # the reading at the range's end (outside it, the end being exclusive) closes the last interval
        early = (pd.Timestamp(RANGE_START) - pd.Timedelta(hours=1)).isoformat()
        late = (pd.Timestamp(RANGE_END) + pd.Timedelta(hours=1)).isoformat()
        h = his_read(energy, early, late, tz=tz).apply(pd.to_numeric, errors="coerce")
        h = h[[c for c in h.columns if h[c].notna().any()]]
        reg_hours, kw_hours = [], []
        maxval = dict(zip(_pts["id"], _pts["maxVal"])) if "maxVal" in _pts else {}
        for c in h.columns:
            m = owner[c]
            mine = [p for p in (raw_kw.columns if raw_kw is not None else []) if owner.get(p) == m]
            mkw = raw_kw[mine].sum(axis=1, min_count=1) if mine else None
            wide = kw_margin[mine].sum(axis=1, min_count=1) if mine else None
            mv = maxval.get(c)
            steps, info = _register_steps(h[c], wide, float(mv) if isinstance(mv, (int, float)) and mv > 0 else None,
                                          pd.Timestamp(RANGE_START), pd.Timestamp(RANGE_END))
            steps = steps[(steps.index > pd.Timestamp(RANGE_START)) & (steps.index <= pd.Timestamp(RANGE_END))]
            for k in ("resets", "rollovers", "unrecovered"):
                check[k if k != "unrecovered" else "unrecovered_intervals"] += info[k]
            check["estimated_kwh"] += info["estimated_kwh"]
            reg_hours.append(_hourly(steps))
            if mkw is not None:
                kw_hours.append(_kwh_hours(mkw))
                powers.append((mkw, "sample"))
            else:  # no kW: the register's own average power over each interval, for demand
                idx = h[c].dropna().sort_index().index
                hrs = pd.Series((idx[1:] - idx[:-1]).total_seconds() / 3600, index=idx[1:])
                powers.append((steps / hrs.reindex(steps.index), "interval"))
            with_register.add(m)
            used += 1
        if reg_hours:
            reg = pd.concat(reg_hours, axis=1).sum(axis=1, min_count=1)
            parts.append(reg)
            check["method"] = "register"
            if kw_hours:  # reconcile on the hours both have
                kwr = pd.concat(kw_hours, axis=1).sum(axis=1, min_count=1)
                both = reg.dropna().index.intersection(kwr.dropna().index)
                R, K = float(reg[both].sum()), float(kwr[both].sum())
                if len(both) and K > 0:
                    pct = (R - K) / K * 100
                    check.update(register_kwh=_num(R, 1), kw_kwh=_num(K, 1), difference_pct=_num(pct, 1))
                    if abs(pct) > TOL * 100:
                        check["reasons"].append(f"the meter's register gives {R:,.1f} kWh and its kW "
                                                f"{K:,.1f} kWh for the same hours ({pct:+.1f} %)")
                # QA audit 4: each local day is reconciled too, so a wide range that holds a doubtful day says
                # so (one bad day is lost in a year's total); a register stuck near zero while kW reads the
                # load is a day far apart, whatever the range
                days = pd.DataFrame({"r": reg[both], "k": kwr[both]}).resample("1D").sum()
                bad = {}
                for day, x in days.iterrows():
                    if x["k"] > 0 and abs(x["r"] - x["k"]) > TOL * x["k"]:
                        bad[str(day.date())] = {"register_kwh": _num(x["r"], 1), "kw_kwh": _num(x["k"], 1),
                                                "difference_pct": _num((x["r"] - x["k"]) / x["k"] * 100, 1)}
                check["doubtful_days"] = bad
                if bad and not (abs(check["difference_pct"] or 0) > TOL * 100 and len(days) == 1):
                    shown = [f"{pd.Timestamp(d):%-d %b %Y} (register {v['register_kwh']:,.1f}, kW {v['kw_kwh']:,.1f} kWh, "
                             f"{v['difference_pct']:+.1f} %)" for d, v in list(bad.items())[:5]]
                    more = f" and {len(bad) - 5} more" if len(bad) > 5 else ""
                    check["reasons"].append(f"includes {len(bad)} doubtful day{'s' if len(bad) > 1 else ''}, "
                                            f"register and kW apart: " + "; ".join(shown) + more)
            n = check["resets"]
            if n:
                est = check["estimated_kwh"]
                check["reasons"].append(f"the register went backwards {n} time{'s' if n > 1 else ''}"
                                        + (f"; {est:,.1f} kWh of those intervals estimated from kW" if est else ""))
            if check["unrecovered_intervals"]:
                check["reasons"].append(f"{check['unrecovered_intervals']} interval(s) after a register fall "
                                        "have no kW to estimate from: their use is missing")
            check["doubtful"] = bool(check["unrecovered_intervals"]) or bool(check["doubtful_days"]) or (
                check["difference_pct"] is not None and abs(check["difference_pct"]) > TOL * 100)
            check["estimated_kwh"] = _num(check["estimated_kwh"], 1)
    if raw_kw is not None and len(raw_kw.columns):
        only = [c for c in raw_kw.columns if owner[c] not in with_register]  # a meter without a register: integrate kW
        if only:
            parts.append(_kwh_hours(raw_kw[only]))
            used += len(only)
            for m in sorted({owner[c] for c in only}):
                powers.append((raw_kw[[c for c in only if owner[c] == m]].sum(axis=1, min_count=1), "sample"))
            check["method"] = "register and kW" if check["method"] else "kW"
    kwh = pd.concat(parts, axis=1).sum(axis=1, min_count=1) if parts else pd.Series(dtype=float)
    return kwh, powers, used, check

def _demand(powers, minutes, window):
    """The site's demand: kW averaged over `minutes`, in fixed intervals from the hour or sliding, each
    labelled by the start of its interval. Meters are summed interval by interval."""
    parts = []
    for p, kind in powers:
        p = p.dropna()
        if not len(p):
            continue
        if window == "sliding":  # each window (t - minutes, t] at every reading, labelled by its start
            r = p.rolling(f"{minutes}min").mean()
            parts.append(r.set_axis(r.index - pd.Timedelta(minutes=minutes)))
        else:  # a reading (or a register's average over (t0, t]) belongs to the interval it ends in
            parts.append(_by_end(p, f"{minutes}min").mean())
    if not parts:
        return pd.Series(dtype=float)
    return pd.concat(parts, axis=1).sum(axis=1, min_count=1).dropna()

def _billing(demand, zone, t, kwh=None):
    """Each calendar month (the site's) the range touches: its peak demand and when, and its charges.
    A utility bills demand once a month on that month's peak, and the fixed charge once a month; a
    month the range only partly covers is billed monthly, so its figures are to date, not in the total.
    QA audit 7: a month is whole only if the meter's data also spans it (first reading by the month's start,
    last hourly bin to its end); a month with no readings at all costs nothing (`no_data`), so a range that
    starts before the first reading isn't billed fixed charges for months nothing was measured. Gaps inside
    the data's span are not checked here (the coverage and doubtful checks report those)."""
    r0 = pd.Timestamp(RANGE_START).tz_convert(zone)
    r1 = pd.Timestamp(RANGE_END).tz_convert(zone)
    rate = float(t.get("demand_rate") or 0) if t else 0.0
    fixed = float(t.get("fixed_monthly") or 0) if t else 0.0
    m = r0.normalize().replace(day=1)
    months = []
    have = kwh.dropna() if kwh is not None else None
    d0 = have.index.min() if have is not None and len(have) else None
    d1 = have.index.max() + pd.Timedelta(hours=1) if d0 is not None else None
    while m < r1:
        nxt = m + pd.offsets.MonthBegin(1)
        a, b = max(m, r0), min(nxt, r1)
        dm = demand[(demand.index >= a) & (demand.index < b)]
        peak = float(dm.max()) if len(dm) else None
        if have is not None and not len(have[(have.index >= a) & (have.index < b)]):
            months.append({"month": m.strftime("%Y-%m"), "whole": False, "no_data": True,
                           "from": a.isoformat(), "to": b.isoformat(), "peak_kw": None, "peak_at": None,
                           "demand_charge": None, "fixed_charge": None})
            m = nxt
            continue
        spanned = have is None or (d0 <= m and d1 >= nxt)
        months.append({"month": m.strftime("%Y-%m"), "whole": bool(r0 <= m and r1 >= nxt and spanned), "no_data": False,
                       "from": a.isoformat(), "to": b.isoformat(), "peak_kw": _num(peak, 1),
                       "peak_at": dm.idxmax().isoformat() if len(dm) else None,
                       "demand_charge": _num(peak * rate, 2) if peak is not None and t else None,
                       "fixed_charge": _num(fixed, 2) if t else None})
        m = nxt
    return months

def _rate(t, hour_index, off=()):
    """Each hour's rate. `off` is the site calendar's days (closed, holiday): a weekend for time of use."""
    base = pd.Series(float(t.get("energy_rate") or 0), index=hour_index)
    offm = hour_index.strftime("%Y-%m-%d").isin(list(off)) if len(off) else (hour_index.day_of_week < 0)
    for p in t.get("tou") or []:
        days = p.get("days", "all")
        wd = hour_index.day_of_week
        dmask = ((wd < 5) & ~offm) if days == "weekdays" else ((wd >= 5) | offm) if days == "weekends" else (wd >= 0)
        a, b = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in (p["from"], p["to"]))
        m = hour_index.hour * 60 + hour_index.minute
        tmask = (m >= a) & (m < b) if a < b else (m >= a) | (m < b)
        base[dmask & tmask] = float(p["rate"])
    return base

def _degree_days(site, tz, zone=None):
    w = _weather[_weather["siteRef"] == site] if len(_weather) and "siteRef" in _weather else _weather.iloc[0:0]
    if not len(w) or not len(_wpts) or "equipRef" not in _wpts:
        return None, None, None
    t = _wpts[_wpts["equipRef"].isin(w["id"])]
    if not len(t):
        return None, None, None
    unit = t["unit"].dropna().iloc[0] if "unit" in t and t["unit"].notna().any() else "°C"
    base = 65.0 if "F" in str(unit) else 18.0
    temps = his_read([t["id"].iloc[0]], RANGE_START, RANGE_END, tz=tz).iloc[:, 0].astype(float)
    if zone is not None:  # the site's days (the meters' zone), not the weather feed's UTC days
        temps = temps.tz_convert(zone)
    if not temps.notna().any():
        return None, None, None
    return degree_days(temps, base, "heating"), degree_days(temps, base, "cooling"), base

def _coverage(kwh):
    """Each local day's hours with readings, against the hours in that day (23 or 25 at a clock change).
    A meter read less often than hourly covers its reading interval: a bin then counts for that many hours."""
    if not len(kwh):
        return {}
    idx = kwh.index
    step = max(1.0, float(pd.Series(idx[1:] - idx[:-1]).median().total_seconds() / 3600)) if len(idx) > 1 else 1.0
    got = kwh.notna().resample("1D").sum() * step
    out = {}
    now = pd.Timestamp(NOW).tz_convert(idx.tz) if globals().get("NOW") else None
    for day, n in got.items():
        of = len(pd.date_range(day, day + pd.offsets.Day(1), freq="1h", inclusive="left"))
        n = min(float(n), float(of))
        if now is not None and day + pd.offsets.Day(1) > now:  # a day not over yet at the site: only its hours so far
            n = min(n, max(0.0, (now - day).total_seconds() / 3600), of - 0.01)
        out[str(day.date())] = (n, of)
    return out

_START0, _END0 = RANGE_START, RANGE_END
out = []
_POWERS = {}  # each site's meters' power, for the coincident portfolio peak (COINCIDENT)
for _, s in _sites.iterrows():
    sid = s["id"]
    RANGE_START, RANGE_END = SPANS.get(sid) or (_START0, _END0)  # this site's own range, in its zone
    tz = None  # each point's own zone (the server maps Haystack names): TOU hours are the meters' local hours
    kwh, powers, n, check = _hourly_kwh(sid, tz)
    _POWERS[sid] = powers
    row = {"site": sid, "dis": s.get("dis") or sid, "meter_points": n, "kwh": None, "peak_kw": None, "peak_at": None,
           "demand_interval_min": None, "demand_window": None,
           "energy_check": check, "doubtful": check["doubtful"], "doubtful_reason": "; ".join(check["reasons"]) if check["doubtful"] else None,
           "cost": None, "cost_energy": None, "cost_demand": None, "cost_fixed": None, "currency": None,
           "billing": [], "cost_note": None,
           "area": None, "kwh_per_area": None, "hdd": None, "cdd": None, "dd_base": None, "daily": {},
           "partial_days": {}, "daily_mean": None, "whole_days": 0}
    kwh = kwh.dropna()
    if len(kwh):
        t = TARIFFS.get(sid)
        minutes = int((t or {}).get("demand_interval_min") or 15)
        window = (t or {}).get("demand_window") or "fixed"
        demand = _demand(powers, minutes, window)
        if len(demand):
            demand = demand.tz_convert(kwh.index.tz)
            row.update(peak_kw=_num(demand.max(), 1), peak_at=demand.idxmax().isoformat())
        row.update(demand_interval_min=minutes, demand_window=window)
        row["kwh"] = _num(kwh.sum(), 1)
        row["daily"] = {str(k.date()): _num(v, 1) for k, v in kwh.resample("1D").sum().items()}
        row["tz"] = str(kwh.index.tz)
        # QA B6: a day the data covers only in part is marked, with its hours; daily means and the baseline
        # leave it out, so a five-hour first day doesn't drag an average down
        cov = _coverage(kwh)
        row["partial_days"] = {d: {"hours": round(n, 2), "of": of} for d, (n, of) in cov.items() if n < of}
        whole = [v for d, v in row["daily"].items() if v is not None and d not in row["partial_days"]]
        row["daily_mean"] = _num(sum(whole) / len(whole), 1) if whole else None
        row["whole_days"] = len(whole)
        months = _billing(demand, kwh.index.tz, t, kwh)
        row["billing"] = months
        if t:
            rates = _rate(t, kwh.index, set(OFF.get(sid) or []))
            e = float((kwh * rates).sum())
            whole = [mo for mo in months if mo["whole"]]
            charged = float(t.get("demand_rate") or 0) > 0 or float(t.get("fixed_monthly") or 0) > 0
            d = sum(mo["demand_charge"] or 0 for mo in whole) if whole or not charged else None
            f = sum(mo["fixed_charge"] or 0 for mo in whole) if whole or not charged else None
            partial = [mo for mo in months if not mo["whole"] and not mo.get("no_data")]
            if charged and partial:
                cur = t.get("currency") or "USD"
                row["cost_note"] = ("demand and fixed charges are billed by calendar month, so they are in the cost only for "
                    "whole months the meter's data spans. Not included, month to date: " + "; ".join(
                        f"{mo['month']}: peak {mo['peak_kw']:,.1f} kW, {mo['demand_charge']:,.2f} demand and "
                        f"{mo['fixed_charge']:,.2f} fixed for the month" if mo["peak_kw"] is not None
                        else f"{mo['month']}: {mo['fixed_charge']:,.2f} fixed for the month" for mo in partial) + f" ({cur})")
            row.update(cost_energy=_num(e, 2), cost_demand=_num(d, 2), cost_fixed=_num(f, 2),
                       cost=_num(e + (d or 0) + (f or 0), 2), currency=t.get("currency") or "USD", tariff=t.get("name"))
    area = s.get("area")
    if isinstance(area, (int, float)) and area > 0:
        row["area"] = area
        row["kwh_per_area"] = _num(row["kwh"] / area, 4) if row["kwh"] is not None else None
    hdd, cdd, base = _degree_days(sid, tz, getattr(kwh.index, "tz", None) if len(kwh) else None)
    if hdd is not None:
        row.update(hdd=_num(hdd.sum(), 1), cdd=_num(cdd.sum(), 1), dd_base=base,
                   daily_hdd={str(k.date()): _num(v, 2) for k, v in hdd.items()},
                   daily_cdd={str(k.date()): _num(v, 2) for k, v in cdd.items()})
    out.append(row)
out
'''


# Run after TEMPLATE: the portfolio's coincident peak (design F, portfolio audit item 9). Each site's demand in
# fixed 15-minute intervals (as _demand has it, whatever its tariff's own interval), summed instant by instant
# over the sites, then the highest. Only instants every site with demand reported count: a site missing at an
# instant would make the sum low there, not high, but the peak would then be a guess, so it is left out and the
# instants left out are counted. Not the sum of the sites' own peaks, which happen at different times.
COINCIDENT = r'''
def _coincident():
    parts = {}
    for sid, p in _POWERS.items():
        dm = _demand(p, 15, "fixed")
        if len(dm):
            parts[sid] = dm.tz_convert("UTC")
    if not parts:
        return {"peak_kw": None, "at": None, "sites": 0, "interval_min": 15, "instants_left_out": 0,
                "site_peaks_sum_kw": None, "at_peak": {}}
    df = pd.concat(parts, axis=1)
    whole = df.dropna()
    tot = whole.sum(axis=1)
    if not len(tot):
        return {"peak_kw": None, "at": None, "sites": len(parts), "interval_min": 15,
                "instants_left_out": int(len(df)), "site_peaks_sum_kw": _num(sum(float(x.max()) for x in parts.values()), 1),
                "at_peak": {}, "note": "no instant had every site's demand"}
    at = tot.idxmax()
    return {"peak_kw": _num(tot.max(), 1), "at": at.isoformat(), "sites": len(parts), "interval_min": 15,
            "instants_left_out": int(len(df) - len(whole)),
            "site_peaks_sum_kw": _num(sum(float(x.max()) for x in parts.values()), 1),
            "at_peak": {str(k): _num(v, 1) for k, v in whole.loc[at].items()}}

{"rows": out, "coincident": _coincident()}
'''


class EnergyError(RuntimeError):
    status = 500  # 403: the run was refused (code confinement), not a failure


def _failed(res: dict) -> EnergyError:
    exc = EnergyError(res.get("error") or "energy failed", res.get("traceback"))
    if res.get("refused"):
        exc.status = 403
    return exc


# ------------------------------------------------------------------ tariffs

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _clean_tariff(req: dict) -> dict:
    name = str(req.get("name") or "").strip()
    if not name:
        raise ValueError("a tariff needs a name")

    def money(k, default=0.0):
        v = req.get(k, default)
        if v in (None, ""):
            v = default
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{k} is a number, 0 or more")
        return float(v)
    tou = []
    for p in req.get("tou") or []:
        if not isinstance(p, dict) or p.get("days", "all") not in ("all", "weekdays", "weekends") \
                or not _TIME.match(str(p.get("from", ""))) or not _TIME.match(str(p.get("to", ""))):
            raise ValueError('a time-of-use period is {"days": all|weekdays|weekends, "from": "HH:MM", "to": "HH:MM", "rate"}')
        r = p.get("rate")
        if not isinstance(r, (int, float)) or isinstance(r, bool) or not math.isfinite(r) or r < 0:
            raise ValueError("a time-of-use rate is a number, 0 or more")
        tou.append({"days": p.get("days", "all"), "from": p["from"], "to": p["to"], "rate": float(r)})
    cur = str(req.get("currency") or "USD").strip().upper()
    if not re.match(r"^[A-Z]{3}$", cur):
        raise ValueError("currency is a 3-letter code")
    minutes = req.get("demand_interval_min", 15)
    if minutes in (None, ""):
        minutes = 15
    if minutes not in (15, 30, 60) or isinstance(minutes, bool):
        raise ValueError("demand_interval_min is 15, 30 or 60: the minutes the utility averages demand over")
    window = req.get("demand_window") or "fixed"
    if window not in ("fixed", "sliding"):
        raise ValueError("demand_window is fixed (intervals from the hour) or sliding (any run of that many minutes)")
    return {"name": name, "currency": cur, "energy_rate": money("energy_rate"), "tou": tou,
            "demand_rate": money("demand_rate"), "fixed_monthly": money("fixed_monthly"),
            "demand_interval_min": int(minutes), "demand_window": window,
            "gas_rate": money("gas_rate"),  # per kWh of fuel, for heating faults (0: fault_cost's stated default)
            "is_default": bool(req.get("default"))}


def tariffs(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, body, is_default FROM tariffs ORDER BY created_at").fetchall()
        sites = conn.execute("SELECT site_ref, tariff_id FROM site_tariffs").fetchall()
    by = {}
    for s, t in sites:
        by.setdefault(t, []).append(s)
    return [{"id": r[0], **json.loads(r[1]), "default": bool(r[2]), "sites": by.get(r[0], [])} for r in rows]


def save_tariff(app, req: dict) -> dict:
    t = _clean_tariff(req)
    tid = str(req.get("id") or uuid.uuid4())
    default = t.pop("is_default")
    with app.pool.connection() as conn, conn.transaction():
        if default:
            conn.execute("UPDATE tariffs SET is_default = 0")
        conn.execute("INSERT INTO tariffs (id, body, is_default, created_at) VALUES (?,?,?,?) ON CONFLICT (id) "
                     "DO UPDATE SET body = excluded.body, is_default = excluded.is_default",
                     (tid, json.dumps(t), int(default), time.time()))
    return next(x for x in tariffs(app) if x["id"] == tid)


def assign(app, site: str, tariff_id: str | None) -> None:
    with app.pool.connection() as conn, conn.transaction():
        if tariff_id is None:
            conn.execute("DELETE FROM site_tariffs WHERE site_ref = ?", (site,))
            return
        if not conn.execute("SELECT 1 FROM tariffs WHERE id = ?", (tariff_id,)).fetchone():
            raise ValueError("no such tariff")
        conn.execute("INSERT OR REPLACE INTO site_tariffs (site_ref, tariff_id) VALUES (?,?)", (site, tariff_id))


def tariff_for_sites(app, sites: list[str]) -> dict:
    ts = {t["id"]: t for t in tariffs(app)}
    default = next((t for t in ts.values() if t["default"]), None)
    with app.pool.connection() as conn:
        chosen = dict(conn.execute("SELECT site_ref, tariff_id FROM site_tariffs").fetchall())
    return {s: (ts.get(chosen[s]) if s in chosen else default) for s in sites}


# ------------------------------------------------------------------ figures

def _now() -> float:
    """The server's clock, as the Energy program sees it (NOW): a day that hasn't ended at a site is partial."""
    import time as _t

    return _t.time()


def _site_ids(app) -> list[str]:
    return [r["id"].id for r in app.backend.read_filter("site", 5000)]


def inputs(app, rng: str = "pastMonth", sites: list | None = None, start: float | None = None,
           end: float | None = None) -> tuple[dict | None, dict]:
    """What TEMPLATE reads, for the Energy page and for a script's energy() alike: the range resolved for
    each site in its own zone (QA B5), and the sites' tariffs."""
    from datetime import datetime, timezone

    ids = sites or _site_ids(app)
    resolved = None
    iso = lambda x: datetime.fromtimestamp(x, timezone.utc).isoformat()
    spans = {}
    if start is None or end is None:  # each site over its own local days (QA B5)
        resolved = ranges.resolve_sites(app, rng, ids)
        start, end = resolved["start"], resolved["end"]
        spans = {sid: [iso(x["start"]), iso(x["end"])] for sid, x in resolved["sites"].items()}
    from baler.single import site_calendar

    return resolved, {"SITES": sites or None, "RANGE_START": iso(start), "RANGE_END": iso(end), "SPANS": spans,
                      "NOW": iso(_now()),
                      "TARIFFS": tariff_for_sites(app, ids), "OFF": site_calendar.off_days(app, ids),
                      "_START": start, "_END": end}


def summary(app, rng: str = "pastMonth", sites: list | None = None, start: float | None = None,
            end: float | None = None) -> dict:
    resolved, v = inputs(app, rng, sites, start, end)
    start, end = v.pop("_START"), v.pop("_END")
    res = app.console.run("import json\n" + TEMPLATE + COINCIDENT, None, wall_s=300, cpu_s=300, variables=v)
    if not res.get("ok"):
        raise _failed(res)
    rows, peak = res["value"]["rows"], res["value"]["coincident"]
    # QA B10: every figure says what it is per. A site's area carries its unit (ft², m²); kWh per area is per that
    area_unit = {}
    for rec in app.backend.read_filter("site", 5000):
        a = rec.get("area")
        area_unit[rec["id"].id] = getattr(a, "unit", None) or None
    for r in rows:
        r["area_unit"] = area_unit.get(r["site"]) if r.get("area") else None
        r["kwh_per_area_unit"] = f"kWh/{r['area_unit']}" if r["area_unit"] else ("kWh per area" if r.get("area") else None)
        r["degree_day_unit"] = (f"°{'F' if (r.get('dd_base') or 0) > 40 else 'C'}·day" if r.get("dd_base") is not None else None)
    tot = {k: round(sum(r[k] for r in rows if r.get(k) is not None), 2) if any(r.get(k) is not None for r in rows)
           else None for k in ("kwh", "cost", "cost_energy", "cost_demand", "cost_fixed")}
    area = sum(r["area"] for r in rows if r.get("area") and r.get("kwh") is not None)
    units = {r["area_unit"] for r in rows if r.get("area") and r.get("kwh") is not None}
    # sites measured in different units (ft² and m²) don't add up to one area
    tot["kwh_per_area"] = round(tot["kwh"] / area, 4) if area and tot["kwh"] is not None and len(units) == 1 else None
    tot["kwh_per_area_unit"] = f"kWh/{next(iter(units))}" if len(units) == 1 and None not in units else None
    tot["area_note"] = "sites' areas are in different units: no total per area" if len(units) > 1 else None
    # QA audit 6: a site whose demand or fixed is null (months only partly covered) makes the total
    # unknown, not 0.00: the total is null with the sites' notes, as on the site rows
    costed = [r for r in rows if r.get("cost") is not None]
    for k in ("cost_demand", "cost_fixed"):
        if any(r.get(k) is None for r in costed):
            tot[k] = None
    notes = [r for r in rows if r.get("cost_note")]
    tot["cost_note"] = "; ".join(f"{r['dis']}: {r['cost_note']}" for r in notes) or None
    doubtful = [r for r in rows if r.get("doubtful")]
    tot["doubtful"] = bool(doubtful)
    tot["doubtful_reason"] = "; ".join(f"{r['dis']}: {r['doubtful_reason']}" for r in doubtful) or None
    currencies = sorted({r["currency"] for r in rows if r.get("currency")})
    tot["currency"] = currencies[0] if len(currencies) == 1 else (None if not currencies else "mixed")
    tot["cost_by_currency"] = None
    if len(currencies) > 1:  # QA B11: USD and CAD are never added into one figure
        tot["cost_by_currency"] = {c: {k: (None if k in ("cost_demand", "cost_fixed") and any(
                                           r.get(k) is None for r in costed if r.get("currency") == c)
                                           else round(sum(r[k] for r in rows if r.get("currency") == c and r.get(k) is not None), 2))
                                       for k in ("cost", "cost_energy", "cost_demand", "cost_fixed")} for c in currencies}
        for k in ("cost", "cost_energy", "cost_demand", "cost_fixed"):
            tot[k] = None
        tot["currency_note"] = (f"costs are in {' and '.join(currencies)}: each currency is totalled on its own, "
                                "not added together")
    rows.sort(key=lambda r: -(r.get("kwh") or 0))
    tot["coincident_peak_kw"], tot["coincident_peak_at"] = peak["peak_kw"], peak["at"]
    tot["coincident"] = peak
    return {"range": rng, "resolved": resolved, "start": start, "end": end, "sites": rows, "totals": tot,
            "units": {"kwh": "kWh", "peak_kw": "kW", "cost": "the row's currency", "daily": "kWh per local day",
                      "kwh_per_area": "kWh per the site's area unit (kwh_per_area_unit)", "hdd": "degree days (degree_day_unit)",
                      "cdd": "degree days (degree_day_unit)"}}


def coincident(app, rng: str = "pastMonth", sites: list | None = None) -> dict:
    """The portfolio's coincident peak over the range: the sum of the sites' demand at each instant, then the
    highest, with its time (COINCIDENT)."""
    resolved, v = inputs(app, rng, sites)
    start, end = v.pop("_START"), v.pop("_END")
    res = app.console.run("import json\n" + TEMPLATE + COINCIDENT, None, wall_s=300, cpu_s=300, variables=v)
    if not res.get("ok"):
        raise _failed(res)
    peak = res["value"]["coincident"]
    zone = (resolved or {}).get("tz") or "UTC"
    if peak["at"]:
        from datetime import datetime

        peak["at"] = ranges.iso(datetime.fromisoformat(peak["at"]).timestamp(), zone)
    return {"range": rng, "start": ranges.iso(start, zone), "end": ranges.iso(end, zone), "unit": "kW", **peak,
            "resolved": ranges.public(resolved)}


def baseline(app, site: str, base_start: float, base_end: float, start: float, end: float) -> dict:
    """Daily kWh on the baseline period against day type and weather, the best
    of the candidate models (baler.single.mv), its checks, and the report
    period's expected use, saving and uncertainty."""
    from baler.single import mv, site_calendar

    b = summary(app, sites=[site], start=base_start, end=base_end)["sites"]
    r = summary(app, sites=[site], start=start, end=end)["sites"]
    # the days around the report period, for two load levels (QA portfolio audit 2): a closure comes back
    pad = mv.RUN_CONTEXT * 86400
    ctx = summary(app, sites=[site], start=start - pad, end=min(end + pad, time.time()))["sites"]
    cal = site_calendar.days(app, site)
    if not b or not r or not b[0]["daily"]:
        raise ValueError("no meter data for that site in the baseline period")
    b, r = b[0], r[0]

    def series(x):
        # whole days only (QA B6): a day with readings for part of it would read as a day of low use
        days = sorted(d for d, v in x["daily"].items() if v is not None and d not in (x.get("partial_days") or {}))
        y = [x["daily"][d] for d in days]
        if x.get("daily_hdd") is None:
            return days, y, None, None
        return days, y, [x["daily_hdd"].get(d) or 0.0 for d in days], [x["daily_cdd"].get(d) or 0.0 for d in days]

    try:
        f = mv.fit(*series(b), base=b.get("dd_base"), calendar=cal)
    except ValueError as exc:
        n = len(b.get("partial_days") or {})
        raise ValueError(f"{exc}" + (f"; {n} partial day{'s' if n != 1 else ''} left out (readings for only part "
                                     "of the day)" if n else "")) from exc
    cd, ca, ch, cc = series(ctx[0]) if ctx else ([], [], None, None)
    rep = mv.savings(f, *series(r), calendar=cal, context={"days": cd, "actual": ca, "hdd": ch, "cdd": cc})
    best = f["best"]

    def stats(c):
        return {"kind": c["name"], "terms": c["terms"], "balance_points": c["balance_points"], "coefficients": {k: round(v, 4) for k, v in c["coefficients"].items()},
                "r2": None if c["r2"] is None else round(c["r2"], 4),
                "cv_rmse_pct": None if c["cv_rmse_pct"] is None else round(c["cv_rmse_pct"], 2),
                "nmbe_pct": None if c["nmbe_pct"] is None else round(c["nmbe_pct"], 3) + 0.0,
                "held_out_cv_pct": None if c.get("held_out_cv_pct") is None else round(c["held_out_cv_pct"], 2),
                "sign_problems": c["sign_problems"]}
    model = {**stats(best), "days": f["days"], "weekend_days": f["weekend_days"], "weather": f["weather"],
             "checks": f["checks"], "reliable": f["reliable"], "reason": f["reason"], "notes": f["notes"],
             "closed_days": f["closed_days"], "closed_days_left_out": f["closed_days_left_out"], "level_runs": f["level_runs"],
             "candidates": [stats(c) for c in f["candidates"]]}
    model["partial_days_left_out"] = sorted(b.get("partial_days") or {})
    rep["partial_days_left_out"] = sorted(r.get("partial_days") or {})
    return {"site": site, "dis": r["dis"], "model": model, "report": rep}


# ------------------------------------------------------------------ routes

def register(app) -> None:
    from baler import hisquery
    from baler.single import access
    from baler.single.app import json_body, require, send_json, text

    def arg(query, k):
        v = (query.get(k) or [""])[0]
        return [x for x in v.split(",") if x] or None

    @app.route("GET", "/energy")
    def get_energy(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            sites = access.narrow_sites(access.scope(app, claims), arg(query, "sites"))
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        try:
            e = summary(app, (query.get("range") or ["pastMonth"])[0], sites)
            zone = (e.get("resolved") or {}).get("tz") or "UTC"  # QA B10: ISO 8601 with offset, epoch kept as *_ts
            send_json(h, 200, {**e, "start": ranges.iso(e["start"], zone), "end": ranges.iso(e["end"], zone),
                               "start_ts": e["start"], "end_ts": e["end"], "resolved": ranges.public(e.get("resolved"))})
        except hisquery.HisQueryError as exc:
            send_json(h, 400, {"error": str(exc)})
        except EnergyError as exc:
            send_json(h, exc.status, {"error": exc.args[0], "traceback": exc.args[1] if len(exc.args) > 1 else None})

    @app.route("GET", "/energy/", "/energy/(tariffs|baseline)")
    def get_sub(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc = access.scope(app, claims)
        part = path.strip("/").split("/")[1]
        if part == "tariffs":  # a tariff is shared; which sites it prices, only the caller's
            send_json(h, 200, [{**t, "sites": [x for x in t.get("sites") or [] if sc.allows_site(x)]}
                               if access.limited(sc) else t for t in tariffs(app)])
        elif part == "baseline":
            try:
                site = (query.get("site") or [""])[0]
                if access.limited(sc) and not sc.allows_site(site):
                    send_json(h, 404, {"error": "no such site"})
                    return
                # every parameter checked before anything runs: a malformed request is a 400 that ran no
                # code (the walker found it ran the energy job first, then refused the parameters)
                if not site:
                    raise ValueError("site is required")
                if site not in _site_ids(app):
                    send_json(h, 404, {"error": "no such site"})
                    return
                if not (query.get("baseline") or [""])[0].strip():
                    raise ValueError("baseline is required, e.g. baseline=2026-01-01..2026-06-30")
                b = ranges.resolve(app, (query.get("baseline") or [""])[0], [site])
                r = ranges.resolve(app, (query.get("range") or ["pastMonth"])[0], [site])
                bs, be, rs, re_ = b["start"], b["end"], r["start"], r["end"]
                if not (bs < be and rs < re_):
                    raise ValueError("each period needs its start before its end")
                send_json(h, 200, baseline(app, site, bs, be, rs, re_))
            except (hisquery.HisQueryError, ValueError) as exc:
                send_json(h, 400, {"error": str(exc)})
            except EnergyError as exc:
                send_json(h, 500, {"error": str(exc)})
        else:
            send_json(h, 404, {"error": "not found"})

    @app.route("POST", "/energy/", "/energy/(tariffs|sites)")
    def post_sub(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        part = path.strip("/").split("/")[1]
        req = json_body(h)
        try:
            if part == "tariffs":
                send_json(h, 200, save_tariff(app, req))
            elif part == "sites":
                site, tariff = text(req, "site"), req.get("tariff_id")
                if not site:
                    raise ValueError("send {site, tariff_id}")
                if tariff is not None and not isinstance(tariff, str):
                    raise ValueError("tariff_id must be text (or null, for none)")
                assign(app, site, tariff)
                send_json(h, 200, {"ok": True})
            else:
                send_json(h, 404, {"error": "not found"})
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("DELETE", "/energy/tariffs/", "/energy/tariffs/{id}")
    def del_tariff(h, app, path, query, body):
        if require(h, app, "admin"):
            tid = path.rsplit("/", 1)[1]
            with app.pool.connection() as conn, conn.transaction():
                conn.execute("DELETE FROM site_tariffs WHERE tariff_id = ?", (tid,))
                n = conn.execute("DELETE FROM tariffs WHERE id = ?", (tid,)).rowcount
            send_json(h, 200 if n else 404, {"deleted": bool(n)} if n else {"deleted": False, "error": "no such tariff"})
