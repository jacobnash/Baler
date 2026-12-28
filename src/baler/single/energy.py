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
one is marked default). Every role reads them, a person limited to some sites
only those that price their sites; only an admin changes them.
BALER_HIDE_TARIFF_RATES=1 shows the rates to admins only (others see which
tariff prices a site, and the costs). On a flat tariff a rate can still be
worked out from a total: a site's cost divided by its kWh.

A tariff:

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
the END of the interval, as readings and utility interval data are stamped:
`peak_at_is` says so). (SkySpark's energy ext models bills in more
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
    POST /energy/limits {site, cv_rmse_pct, nmbe_pct, source, reason}: the fit limits a site's programme requires;
         both null: back to the defaults (admin; every change is kept, with who and when, in baseline_limits)
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid

from baler.single import ranges, units

# One meter, one figure (review of fbe78e4, H1): the one function that books a register's rises to local days, run
# by the Energy program below and handed to every calc expression (calc_engine, as rise_days). A rise belongs to
# the day of the reading that closes it, (00:00, 24:00] as a utility reads a meter: a reading at 00:00 closes the
# day before. A day is whole when the meter's readings cover all of it at their usual interval. A rise over a gap
# (an interval longer than 1.5 times the usual one, judged against its 49 neighbours) is booked whole on its closing
# day, never prorated (that would invent data), and covers none of its time: so a gap over a midnight leaves both
# days not whole. So does an interval over a fall (a reset or a rollover): the Energy view estimates its use (from
# kW, or past maxVal), which a calc can't, so neither calls those days whole.
RISES = r'''
def _next_day(d):
    """The local midnight after day `d` (a tz-aware day start); where the clock changes at 00:00, that day's first
    hour (a calendar day's offset would ask pandas for a time that doesn't exist, and raise)."""
    import pandas as pd

    return (d.tz_localize(None) + pd.Timedelta(days=1)).tz_localize(d.tz, ambiguous=True, nonexistent="shift_forward")


def _rolled(before, after, maxv):
    """Whether a fall from `before` to `after` is the register rolling over past its maxVal: from above half of it
    to below. Its use is then maxv - before + after. The one rule, for the Energy view and every calc."""
    return bool(maxv) and before > 0.5 * maxv and after < 0.5 * maxv


def rise_days(e, steps=None, usual=None, maxv=None):
    """kWh per local day from a register `e` (readings, tz-aware index): each rise on the day of the reading that
    closes it. `steps`: each interval's use by its closing reading (default: the rises; a fall past the register's
    maxVal, `maxv` or else e.attrs["maxVal"] as the calc engine hands it over from the point's record, is a
    rollover, booked as maxv - before + after (_rolled); any other fall as none). An interval over a fall, rollover
    or not, leaves its days not whole. The result's attrs["coverage"] is each day's share covered by readings at the
    usual interval (1.0: whole)."""
    import numpy as np
    import pandas as pd

    if maxv is None:
        maxv = (getattr(e, "attrs", None) or {}).get("maxVal")
    s = e.dropna().sort_index()
    s = s[~s.index.duplicated(keep="last")]
    if steps is None:
        d = s.diff().iloc[1:]
        steps = d.clip(lower=0)
        if maxv:
            v = s.to_numpy(dtype=float)
            for i in np.flatnonzero(d.to_numpy() < 0):
                if _rolled(v[i], v[i + 1], maxv):
                    steps.iloc[i] = maxv - v[i] + v[i + 1]
    steps = steps.dropna() if steps is not None else pd.Series(dtype=float)
    out = pd.Series(dtype=float)
    out.attrs["coverage"] = {}
    if len(s) < 2 or not len(steps):
        return out
    tz = s.index.tz

    def midnight(x):  # the local day's start; a zone whose clock changes at 00:00 starts that day at 01:00
        if isinstance(x, pd.DatetimeIndex):
            return x.tz_localize(None).normalize().tz_localize(tz, ambiguous=np.ones(len(x), dtype=bool),
                                                               nonexistent="shift_forward")
        return x.tz_localize(None).normalize().tz_localize(tz, ambiguous=True, nonexistent="shift_forward")

    def next_midnight(d):
        return (d.tz_localize(None) + pd.Timedelta(days=1)).tz_localize(tz, ambiguous=True, nonexistent="shift_forward")

    ends = s.index[1:]
    length = (ends - s.index[:-1]).total_seconds().to_numpy()
    if usual is None:  # each interval against its neighbours' (49 readings, as the calc engine's coverage has it):
        # a meter that changes cadence is judged by its cadence at the time, not by a window's median
        usual = pd.Series(length).rolling(49, center=True, min_periods=1).median().to_numpy()
    # an interval over a gap, or over a fall (a reset, a replaced meter, a rollover: what was used in it is a
    # guess at best), covers none of its time: its days are not whole
    ok = (length <= 1.5 * usual) & (s.diff().iloc[1:].to_numpy() >= 0)
    day_of_end = midnight(steps.index - pd.Timedelta(1, "ns"))
    out = steps.groupby(day_of_end).sum(min_count=1).astype(float)
    if not len(out):
        return out
    # each day's covered seconds, from the running total of good intervals' time C(t): C(day end) - C(day start)
    t0 = s.index[:-1].as_unit("ns").asi8
    t1 = ends.as_unit("ns").asi8
    good = np.where(ok, (t1 - t0).astype(float), 0.0)
    cum = np.concatenate([[0.0], np.cumsum(good)])

    def C(t):  # good time before instant t (ns)
        i = np.searchsorted(t1, t, side="left")  # the interval holding t (ends after it), or len: past the last
        i = np.minimum(i, len(t1) - 1)
        inside = np.clip(t - t0[i], 0, (t1 - t0)[i]).astype(float)
        base = cum[i]
        return np.where(t >= t1[-1], cum[-1], base + np.where(ok[i], inside, 0.0))

    days = out.index
    nxt = pd.DatetimeIndex([next_midnight(d) for d in days])
    a_ns, b_ns = days.as_unit("ns").asi8, nxt.as_unit("ns").asi8
    share = (C(b_ns) - C(a_ns)) / ((b_ns - a_ns).astype(float))
    cov = {d: float(min(1.0, max(0.0, x))) for d, x in zip(days, share)}
    out.attrs["coverage"] = cov
    return out
'''

# Runs in the console's worker. Inputs: SITES (ids or None), RANGE, TARIFFS
# {site id: tariff or None}. Returns per-site figures and daily series.
TEMPLATE = RISES + r'''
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
    # the site's meters as energy.site_meters picks them (METERS: its siteMeter, else its main meters)
    _M = globals().get("METERS")
    if _M is not None:
        m = _meters[_meters["id"].isin(_M.get(site) or [])] if len(_meters) else _meters
    else:  # a caller that didn't say: the same rule, here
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

def _scaled(h):
    """Readings in kWh (kW): each column times its point's factor (SCALE, from its unit: a Wh register's / 1000)."""
    sc = globals().get("SCALE") or {}
    for c in h.columns:
        if c in sc:
            h[c] = h[c] * sc[c]
    return h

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
        if _rolled(before, after, maxv):  # the one rule (RISES), as rise_days books it for a calc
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
        h = _scaled(_ends(his_read(power, early, late, tz=tz).apply(pd.to_numeric, errors="coerce")))
        kw_margin = h  # with the margin: a reset at the range's edge is estimated from the kW around it
        h = h[(h.index > pd.Timestamp(RANGE_START)) & (h.index <= pd.Timestamp(RANGE_END))]
        raw_kw = h[[c for c in h.columns if h[c].notna().any()]]
        if len(raw_kw.columns):
            kw = _kwh_hours(raw_kw)
    with_register = set()
    booked = {"days": [], "other": None}  # register meters' days by rise_days; kW-only meters' hours
    if energy:  # an hour either side: the first interval's use is its increase over the reading before, and
        # the reading at the range's end (outside it, the end being exclusive) closes the last interval
        early = (pd.Timestamp(RANGE_START) - pd.Timedelta(hours=1)).isoformat()
        late = (pd.Timestamp(RANGE_END) + pd.Timedelta(hours=1)).isoformat()
        h = _scaled(his_read(energy, early, late, tz=tz).apply(pd.to_numeric, errors="coerce"))
        _B = globals().get("BEFORE") or {}
        # its reading before, further back; only for a register read in the range (one with no reading in it isn't
        # this range's: its kW stands in, as before)
        for c in [c for c in energy if _B.get(c) and pd.Timestamp(_B[c]) < pd.Timestamp(early)
                  and c in h and h[c].notna().any()]:
            b = _scaled(his_read([c], _B[c], early, tz=tz).apply(pd.to_numeric, errors="coerce"))
            if len(b) and c in b:
                h = pd.concat([b[[c]].tz_convert(h.index.tz) if len(h) else b[[c]], h]).sort_index()
                h = h[~h.index.duplicated(keep="last")]
        h = h[[c for c in h.columns if h[c].notna().any()]]
        reg_hours, kw_hours = [], []
        maxval = dict(zip(_pts["id"], _pts["maxVal"])) if "maxVal" in _pts else {}
        maxval = {k: v * (globals().get("SCALE") or {}).get(k, 1.0) if isinstance(v, (int, float)) else v
                  for k, v in maxval.items()}  # in kWh, as the register's readings are now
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
            booked["days"].append(rise_days(h[c], steps, maxv=float(mv) if isinstance(mv, (int, float)) and mv > 0
                                             else None))  # the day each rise is booked to (RISES), and the cover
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
            booked["other"] = parts[-1]
            used += len(only)
            for m in sorted({owner[c] for c in only}):
                powers.append((raw_kw[[c for c in only if owner[c] == m]].sum(axis=1, min_count=1), "sample"))
            check["method"] = "register and kW" if check["method"] else "kW"
    kwh = pd.concat(parts, axis=1).sum(axis=1, min_count=1) if parts else pd.Series(dtype=float)
    return kwh, powers, used, check, booked

def _demand(powers, minutes, window):
    """The site's demand: kW averaged over `minutes`, in fixed intervals from the hour or sliding, each
    labelled by the END of its interval, as a meter's readings and a utility's interval data are (a 15-minute
    demand at 14:15 is 14:00-14:15). Before, demand was labelled by its start while every reading is stamped
    at its end, so a peak's time read 15 minutes early beside the readings it came from (rule-engine audit).
    Meters are summed interval by interval."""
    parts = []
    for p, kind in powers:
        p = p.dropna()
        if not len(p):
            continue
        if window == "sliding":  # each window (t - minutes, t] at every reading, labelled by its end, t
            parts.append(p.rolling(f"{minutes}min").mean())
        else:  # a reading (or a register's average over (t0, t]) belongs to the interval it ends in
            r = _by_end(p, f"{minutes}min").mean()
            parts.append(r.set_axis(r.index + pd.Timedelta(minutes=minutes)))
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
        dm = demand[(demand.index > a) & (demand.index <= b)]  # an interval ending at midnight on the 1st: the month before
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
                       "peak_at": dm.idxmax().isoformat() if len(dm) else None, "peak_at_is": "interval end",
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
    _W = globals().get("WEATHER")
    if _W is not None:  # the site's station's outside air, as the app assigned it (energy._weather_by_site)
        t = _wpts[_wpts["id"] == _W[site]] if site in _W and len(_wpts) and "id" in _wpts else _wpts.iloc[0:0]
        if not len(t):
            return None, None, None
        return _dd_from(t, tz, zone, site)
    w = _weather[_weather["siteRef"] == site] if len(_weather) and "siteRef" in _weather else _weather.iloc[0:0]
    if not len(w) or not len(_wpts) or "equipRef" not in _wpts:
        return None, None, None
    t = _wpts[_wpts["equipRef"].isin(w["id"])]
    if not len(t):
        return None, None, None
    return _dd_from(t, tz, zone, site)

def _dd_from(t, tz, zone, site):
    # the base of the site's jurisdiction (its geoCountry: weather.DD_BASES, 65 °F US, 15.5 °C UK) in the weather
    # point's own unit, not guessed from an "F" in the unit's name; no jurisdiction or no temperature unit: no
    # degree days, and the row says why
    unit = t["unit"].dropna().iloc[0] if "unit" in t and t["unit"].notna().any() else None
    from baler.single.weather import dd_base_for, dd_not_judged
    row_site = _sites[_sites["id"] == site]
    country = row_site["geoCountry"].iloc[0] if "geoCountry" in row_site and len(row_site) else None
    base = dd_base_for(country, unit)
    if base is None:  # no jurisdiction, one whose method isn't implemented (SE), or no temperature unit: said
        return None, None, dd_not_judged(country, unit)
    temps = his_read([t["id"].iloc[0]], RANGE_START, RANGE_END, tz=tz).iloc[:, 0].astype(float)
    if zone is not None:  # the site's days, not the weather feed's UTC days
        temps = temps.tz_convert(zone)
    if not temps.notna().any():
        return None, None, None
    return degree_days(temps, base, "heating"), degree_days(temps, base, "cooling"), (base, unit)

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
        of = len(pd.date_range(day, _next_day(day), freq="1h", inclusive="left"))
        n = min(float(n), float(of))
        if now is not None and _next_day(day) > now:  # a day not over yet at the site: only its hours so far
            n = min(n, max(0.0, (now - day).total_seconds() / 3600), of - 0.01)
        out[str(day.date())] = (n, of)
    return out

_START0, _END0 = RANGE_START, RANGE_END
out = []
_POWERS = {}  # each site's meters' power, for the coincident portfolio peak (COINCIDENT)
for _, s in _sites.iterrows():
    sid = s["id"]
    RANGE_START, RANGE_END = SPANS.get(sid) or (_START0, _END0)  # this site's own range, in its zone
    tz = ZONES.get(sid)  # the site's clock, whatever zone its points are tagged with: days, months and TOU hours (#614)
    kwh, powers, n, check, booked = _hourly_kwh(sid, tz)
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
            row.update(peak_kw=_num(demand.max(), 1), peak_at=demand.idxmax().isoformat(), peak_at_is="interval end")
        row.update(demand_interval_min=minutes, demand_window=window)
        row["kwh"] = _num(kwh.sum(), 1)
        # each day's kWh: a register's rises by rise_days (the day of the reading that closes each), a kW-only
        # meter's hours by the hour's day
        days = [x.tz_convert(kwh.index.tz) for x in booked["days"] if len(x)]
        if booked["other"] is not None and len(booked["other"].dropna()):
            days.append(booked["other"].dropna().tz_convert(kwh.index.tz).resample("1D").sum(min_count=1))
        daily = pd.concat(days, axis=1).sum(axis=1, min_count=1).sort_index() if days else kwh.resample("1D").sum()
        row["daily"] = {str(k.date()): _num(v, 1) for k, v in daily.items()}
        row["tz"] = str(kwh.index.tz)
        # QA B6: a day the data covers only in part is marked, with its hours; daily means and the baseline
        # leave it out, so a five-hour first day doesn't drag an average down. A register's day is whole only as
        # rise_days says (a gap over a midnight leaves both days not whole: review of fbe78e4, H1)
        if booked["days"] and booked["other"] is None:  # registers only: whole exactly as rise_days says, the
            # figure the meters' KPI (meter_kwh) leaves out its not-whole days by: a day is whole when every
            # meter's is (one meter, one figure)
            cov = {}
            now = pd.Timestamp(NOW).tz_convert(kwh.index.tz) if globals().get("NOW") else None
            for day in daily.index:
                of = len(pd.date_range(day, _next_day(day), freq="1h", inclusive="left"))
                c = min((x.attrs.get("coverage", {}).get(day, 0.0) for x in booked["days"]), default=0.0)
                n = of if c >= 0.999 else round(c * of, 2)
                if now is not None and _next_day(day) > now:  # not over yet at the site
                    n = min(n, max(0.0, (now - day).total_seconds() / 3600), of - 0.01)
                cov[str(day.date())] = (n, of)
        else:
            cov = _coverage(kwh)
        for x in booked["days"] if booked["other"] is not None else []:
            for day, c in x.attrs.get("coverage", {}).items():
                k = str(day.date())
                if c < 0.999 and k in cov:
                    cov[k] = (min(cov[k][0], round(c * cov[k][1], 2)), cov[k][1])
                elif c < 0.999:
                    of = len(pd.date_range(day, _next_day(day), freq="1h", inclusive="left"))
                    cov[k] = (round(c * of, 2), of)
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
    if hdd is None and isinstance(base, str):
        row["dd_not_judged"] = base  # "not judged: degree-day base unknown", never a guessed base
    if hdd is not None:
        row.update(hdd=_num(hdd.sum(), 1), cdd=_num(cdd.sum(), 1), dd_base=base[0], dd_base_unit=base[1],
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
            "gas_rate": money("gas_rate"),  # per kWh of fuel, for heating faults (none: they are not costed)
            "is_default": bool(req.get("default"))}


def rates_hidden() -> bool:
    """BALER_HIDE_TARIFF_RATES=1: this deployment shows tariff rates to admins only (a tenant or occupant site,
    where the rates are the landlord's business). By default every role sees them read-only: an energy manager
    checks a bill against them (acceptance run 3). Which tariff prices a site still shows; costs are unchanged. On a
    flat tariff a rate can still be worked out from a total: a site's cost divided by its kWh."""
    return os.environ.get("BALER_HIDE_TARIFF_RATES", "").strip().lower() in ("1", "true", "yes")


RATES_HIDDEN = "rates are hidden on this installation"
_RATE_KEYS = frozenset(("energy_rate", "demand_rate", "fixed_monthly", "gas_rate", "tou"))  # dropped
_CHARGE_KEYS = frozenset(("cost_energy", "cost_demand", "cost_fixed", "demand_charge", "fixed_charge"))  # nulled
_RATE_TEXT_KEYS = frozenset(("cost_note", "cost_basis"))  # text that states a rate or a charge: replaced
# #476 review L3: a cost per hour is a rate times a size: hidden too (fault rows, a finding's cost)
_CHARGE_KEYS = _CHARGE_KEYS | {"cost_per_hour", "exact_per_hour"}
# a finding's evidence assumptions that state a rate (their value and source; "hours priced" keeps its hours)
_RATE_FACTS = frozenset(("cost per hour", "tariff", "hours priced"))


def hide_rates(claims: dict | None) -> bool:
    """Whether what goes to `claims` leaves the rates out: BALER_HIDE_TARIFF_RATES=1 and not an admin. None is a
    report for arbitrary recipients (emailed, scheduled, the printable page): hidden whenever the setting is on."""
    return rates_hidden() and (claims or {}).get("role") != "admin"


def redact(obj):
    """`obj` (any JSON-able value) with nothing a rate can be worked out from: no rates (energy, time of use,
    demand, fixed, gas), no charge breakdown (cost_energy, cost_demand, cost_fixed; a month's demand and fixed
    charges), and no basis text (cost_note, cost_basis) but RATES_HIDDEN in its place. Costs stay: totals, per
    site, per fault. A dict that lost something says rates_hidden. Every JSON answer to a non-admin goes
    through it when the rates are hidden (app.send_json), and the reports through it always then."""
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out, hit = {}, False
    cost = "formula" in obj  # #476 review L3: a finding's cost: the figure and its hours, never its rate
    fact = obj.get("what") in _RATE_FACTS and set(obj) >= {"what", "value"}
    for k, v in obj.items():
        if cost and k in ("formula", "basis", "tariff"):
            out[k], hit = (obj.get("formula_no_rate") if k == "formula" else None) or RATES_HIDDEN, True
        elif cost and k in ("cost_per_hour", "exact_per_hour", "formula_no_rate"):
            out[k], hit = None, True
        elif fact and k in ("value", "source") and not (k == "value" and obj["what"] == "hours priced"):
            out[k], hit = RATES_HIDDEN, True
        elif k in _RATE_KEYS:
            hit = True
        elif k in _CHARGE_KEYS:
            out[k], hit = None, True
        elif k in _RATE_TEXT_KEYS and isinstance(v, str) and v:
            out[k], hit = RATES_HIDDEN, True
        else:
            out[k] = redact(v)
    if hit:
        out["rates_hidden"] = True
    return out


def tariffs(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, body, is_default FROM tariffs ORDER BY created_at").fetchall()
        sites = conn.execute("SELECT site_ref, tariff_id FROM site_tariffs").fetchall()
    by = {}
    for s, t in sites:
        by.setdefault(t, []).append(s)
    return [{"id": r[0], **json.loads(r[1]), "default": bool(r[2]), "sites": by.get(r[0], [])} for r in rows]


def visible_tariffs(app, sc) -> list[dict]:
    """The tariffs a caller may read, each with the sites it prices: every one, or for a caller limited to some sites
    only those that price one of theirs, naming no other site (#594). The default counts when it prices a site of
    theirs, one with no tariff of its own."""
    from baler.single import access

    ts = tariffs(app)
    if not access.limited(sc):
        return ts
    chosen = {access.to_uri(s) for t in ts for s in t["sites"]}
    on_default = any(s not in chosen for s in sc.sites)
    ts = [{**t, "sites": [s for s in t["sites"] if sc.allows_site(s)]} for t in ts]
    return [t for t in ts if t["sites"] or (t["default"] and on_default)]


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


def site_meters(meters: list) -> list:
    """The site's meters, the one definition (review 4 of c20b640, M4): of its electric meter equips, its siteMeter
    if it tags one, else every main meter (not a submeterOf one). For the Energy view (METERS), the Energy input of a
    calc (calcs._meter_points) and the targets of "Meter kWh a day" (pick: site meters) alike, so a site's KPI and
    its Energy view add up the same meters."""
    by_site: dict[str, list] = {}
    for m in meters:
        if m.get("submeterOf") is None:
            by_site.setdefault(str(getattr(m.get("siteRef"), "id", "")), []).append(m)
    out = []
    for ms in by_site.values():
        tagged = [m for m in ms if m.get("siteMeter")]
        out += tagged or ms
    return out


def _meters_by_site(app, ids: list[str]) -> dict:
    want = set(ids)
    out: dict[str, list] = {}
    for m in site_meters(app.backend.read_filter("elec and meter and equip", None)):
        sid = str(getattr(m.get("siteRef"), "id", ""))
        if sid in want:
            out.setdefault(sid, []).append(str(m["id"].id))
    return out


def _weather_by_site(app, ids: list[str]) -> dict:
    """{site id: the outside air temp point its degree days are read from}: the first (by id) weather air temp point
    of a weather station equip under the site. Handed to the program (WEATHER), so it is in the summary's memo key:
    a station assigned to another site is another run (review 4 of c20b640)."""
    want = set(ids)
    st = {str(e["id"].id): str(getattr(e.get("siteRef"), "id", ""))
          for e in app.backend.read_filter("weatherStation and equip", None)}
    out: dict[str, str] = {}
    for p in sorted(app.backend.read_filter("point and weather and air and temp", None), key=lambda r: str(r["id"].id)):
        sid = st.get(str(getattr(p.get("equipRef"), "id", "")))
        if sid in want and sid not in out:
            out[sid] = str(p["id"].id)
    return out


def _scales(app) -> dict:
    """{point id: factor} for each meter register or power point not already in kWh or kW: its readings times the
    factor are kWh (kW), as a calc's input converts them (units.factor). One meter, one figure: a Wh register books
    the same kWh in the Energy view as in "Meter kWh a day" (review 4 of c20b640, M4)."""
    out = {}
    for r in app.backend.read_filter("point and his and elec and (energy or power)", None):
        u = r.get("unit")
        to = "kWh" if r.get("energy") else "kW"
        if not isinstance(u, str) or not u or u == to:
            continue
        try:
            f, _o = units.factor(u, to)
        except units.UnitError:
            continue
        if f != 1.0:
            out[str(r["id"].id)] = f
    return out


def _site_ids(app) -> list[str]:
    return [r["id"].id for r in app.backend.read_filter("site", 5000)]


def inputs(app, rng: str = "pastMonth", sites: list | None = None, start: float | None = None,
           end: float | None = None) -> tuple[dict | None, dict]:
    """What TEMPLATE reads, for the Energy page and for a script's energy() alike: the range resolved for
    each site in its own zone (QA B5), the sites' zones, and their tariffs."""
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
                      "ZONES": {sid: ranges.zone_of(app, [sid]) for sid in ids},
                      "NOW": iso(_now()), "BEFORE": _before(app, ids, start, spans),
                      "TARIFFS": tariff_for_sites(app, ids), "OFF": site_calendar.off_days(app, ids),
                      "METERS": _meters_by_site(app, ids), "SCALE": _scales(app),
                      "WEATHER": _weather_by_site(app, ids), "_START": start, "_END": end}


def recompute_days(app) -> None:
    """Once, on a file from before #614: every calc of a site's daily energy is computed again over everything its
    meters have. Its days may have been cut on the meter points' tagged clock; the engine alone would put new days,
    cut on the site's, after them, with the hours between counted twice. Only the note of how far each target was
    computed goes: the engine then replaces the values whole. A version staged beside the live one is staged again."""
    from baler.single import calc_versions

    with app.pool.connection() as conn, conn.transaction():
        if not conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('energy_site_days', ?)", (str(time.time()),)).rowcount:
            return
        had: dict[int, list[int]] = {}
        for cid, v, d in conn.execute("SELECT v.calc_id, v.version, v.definition FROM calc_versions v JOIN calcs c "
                                      "ON c.id = v.calc_id WHERE c.shape != 'periods'").fetchall():
            if any(isinstance(x, dict) and "energy" in x for x in (json.loads(d).get("inputs") or {}).values()):
                had.setdefault(cid, []).append(v)
        for cid, vs in had.items():
            targets = [t for (t,) in conn.execute("SELECT target FROM calc_spans WHERE calc_id = ? UNION SELECT target "
                                                  "FROM calc_stage_spans WHERE calc_id = ?", (cid, cid)).fetchall()]
            if not targets:
                continue
            for v in vs:
                conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND version = ?", (cid, v))
            calc_versions.stage_again(conn, cid, "energy days are now cut on the site's clock (#614): computed again",
                                      targets, "", tuple(vs))  # "": no one staged point to drop, they are replaced whole


def _before(app, ids: list[str], start: float, spans: dict) -> dict:
    """Each register's last reading before its site's range starts (point id -> ISO time): the range's first rise
    is the increase over it, however long before (review of fbe78e4, H2: a fixed hour's margin lost the rise over a
    longer gap, so an energy calc worked out piece by piece differed from one worked out at once)."""
    from datetime import datetime, timezone

    from baler.single import history

    want = set(ids)
    out = {}
    with app.pool.connection() as conn:
        for r in app.backend.read_filter("point and his and elec and energy", 20000):
            site = r.get("siteRef")
            sid = getattr(site, "id", None)
            if sid not in want:
                continue
            a = spans.get(sid, [None])[0]
            a_ms = int((datetime.fromisoformat(a).timestamp() if a else start) * 1000)
            got = history.value_before(conn, access_uri(r["id"].id), a_ms)
            if got is not None:
                out[r["id"].id] = datetime.fromtimestamp(got[0] / 1000, timezone.utc).isoformat()
    return out


def access_uri(ref: str) -> str:
    from baler import haystack_api as ha

    return ha.ref_to_uri(ref)


MEMO_TTL_S = 30.0  # a summary is reused this long for the same inputs (no history or record written since)
_MEMO: dict = {}
_MEMO_LOCK = threading.Lock()
_HIS_VERSION: dict = {}  # point uri -> how many history writes or deletes it has had (history.LISTENERS)
_READS: dict = {}  # app token -> (store generation, the uris the program reads, the sites' timezones)


_HIS_LOCK = threading.Lock()


def _his_written(uris) -> None:
    with _HIS_LOCK:  # from writer threads: a lost increment would keep a key across a write
        for u in uris:
            _HIS_VERSION[u] = _HIS_VERSION.get(u, 0) + 1


def _reads(app, token) -> tuple:
    """The points the program reads (registers, power, outside air temperature: TEMPLATE's read_all filters) and the
    sites' timezones, per store generation."""
    gen = getattr(app.store, "generation", None)
    got = _READS.get(token)
    if got is None or got[0] != gen or gen is None:
        uris = sorted({access_uri(r["id"].id) for f in ("point and his and elec and (energy or power)",
                                                         "point and weather and air and temp")
                       for r in app.backend.read_filter(f, 20000)})
        tzs = sorted({r.get("tz") for r in app.backend.read_filter("site", 5000) if isinstance(r.get("tz"), str)})
        got = _READS[token] = (gen, uris, tzs)
    return got[1], got[2]


def _memo_key(app, rng: str, v: dict) -> tuple:
    """What a summary is worked out from: the sites, the range's instants, the tariffs, the closed days, the records
    (store.generation), the history of the points the program reads (each one's write count: a sample to another
    point, a calc's output say, keeps the run; review of fbe78e4, M7) and each site's local date (a day closes at
    the site's midnight). Not NOW: a range running to now ends "now" in the key, the day's data being keyed by its
    history. And whose run it is (the role
    that starts it, script.STARTED_BY; None: the engine's): a run is reused only by the same role, so whether a
    role's request runs the program (and is refused it, under confinement) is as before."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from baler import haystack_api as ha
    from baler.single import history, script

    if _his_written not in history.LISTENERS:
        history.LISTENERS.append(_his_written)
    now = datetime.fromisoformat(v["NOW"]).timestamp() if v.get("NOW") else None

    def to_now(x):  # a range running to now ends "now": what it holds moves with the history keyed below
        try:
            return "now" if now is not None and abs(datetime.fromisoformat(x).timestamp() - now) <= 5 else x
        except (TypeError, ValueError):
            return x

    w = {k: x for k, x in v.items() if k != "NOW"}
    if "RANGE_END" in w:
        w["RANGE_END"] = to_now(w["RANGE_END"])
    if isinstance(w.get("_END"), (int, float)) and now is not None and abs(w["_END"] - now) <= 5:
        w["_END"] = "now"
    if isinstance(w.get("SPANS"), dict):
        w["SPANS"] = {k: [x[0], to_now(x[1])] if isinstance(x, (list, tuple)) and len(x) == 2 else x
                      for k, x in w["SPANS"].items()}
    body = json.dumps(w, sort_keys=True, default=str)
    token = getattr(app, "_energy_memo", None)
    if token is None:  # this app's own (an id() is reused once an app is gone)
        token = app._energy_memo = uuid.uuid4().hex
    uris, tzs = _reads(app, token)
    dates = tuple(datetime.now(ZoneInfo(ha._iana(z))).date().isoformat() for z in tzs or [ha.DEFAULT_TZ])
    return (token, (script.STARTED_BY.get() or {}).get("role"), getattr(app.store, "generation", None),
            tuple(_HIS_VERSION.get(u, 0) for u in uris), dates, rng, body)


def summary(app, rng: str = "pastMonth", sites: list | None = None, start: float | None = None,
            end: float | None = None) -> dict:
    """The Energy view's figures. One run is reused for MEMO_TTL_S by every caller with the same inputs (each energy
    KPI checks its sites' data against it, and a dashboard's tiles again: review of 65a6f5f, M2); a history write,
    a record change, a tariff or calendar change is a new key. Callers get their own copy."""
    import copy

    resolved, v = inputs(app, rng, sites, start, end)
    key = _memo_key(app, rng, v)
    now = time.monotonic()
    with _MEMO_LOCK:
        hit = _MEMO.get(key)
    if hit and now - hit[0] < MEMO_TTL_S:
        return copy.deepcopy(hit[1])
    out = _summary(app, rng, resolved, v)
    with _MEMO_LOCK:
        for k in [k for k, (t, _x) in _MEMO.items() if now - t >= MEMO_TTL_S]:
            del _MEMO[k]
        if len(_MEMO) < 64:
            _MEMO[key] = (now, copy.deepcopy(out))
    return out


def _months_words(months: list[str]) -> str:
    """The months named, runs of consecutive ones as a range ("2026-01 to 2026-03, 2026-05"; #477 review L4: never a
    range over a month that isn't in the figure)."""
    runs: list[list[str]] = []
    for m in months:
        y, n = int(m[:4]), int(m[5:7])
        if runs:
            py, pn = int(runs[-1][-1][:4]), int(runs[-1][-1][5:7])
            if (y, n) == (py + (pn == 12), pn % 12 + 1):
                runs[-1].append(m)
                continue
        runs.append([m])
    return ", ".join(r[0] if len(r) == 1 else f"{r[0]} to {r[-1]}" for r in runs)


def cost_includes(row: dict) -> str | None:
    """What a site's cost adds up (#477), from the breakdown it was summed from: energy always; the demand and
    fixed charges of the whole months in it (`billing`), never those of a month the period only partly covers.
    Names months, never an amount, so it says nothing a rate can be worked out from. None without a cost."""
    if row.get("cost") is None:
        return None
    months = row.get("billing") or []
    charges = [k for k in ("demand", "fixed") if any((m.get(f"{k}_charge") or 0) > 0 for m in months)]
    if not charges:
        return "energy (the tariff has no demand or fixed charge)"
    c = " and ".join(charges)
    are = "are" if len(charges) > 1 else "is"
    whole = [m["month"] for m in months if m.get("whole")]
    part = [m["month"] for m in months if not m.get("whole") and not m.get("no_data")]
    if not part:
        return f"energy, {c}" if len(charges) > 1 else f"energy and {c}"
    if not whole:
        return f"energy only: {c} {are} billed by calendar month, and no whole month is in this period"
    span = _months_words(whole)
    return (f"energy, and {c} for the whole months only ({span}); {c} for {', '.join(part)} {are} not included "
            "(billed by calendar month)")


def _tagged_elsewhere(app, meters: dict, zones: dict) -> dict:
    """{site id: the time zones its meter points are tagged with whose clock isn't the site's (#614)}."""
    from baler import haystack_api as ha

    site_of = {m: sid for sid, ms in meters.items() for m in ms}
    out: dict[str, set] = {}
    for p in app.backend.read_filter("point and his and elec and (energy or power)", None):
        sid, tz = site_of.get(str(getattr(p.get("equipRef"), "id", ""))), p.get("tz")
        if sid is None or not isinstance(tz, str):
            continue
        try:
            same = ranges.shared([ha._iana(tz), zones[sid]])
        except ValueError:  # a name no zone has
            same = None
        if not same:
            out.setdefault(sid, set()).add(tz)
    return out


PER_AREA = {"kwh_per_ft2": "ft²", "kwh_per_m2": "m²"}


def _area_in(r: dict, unit: str) -> float | None:
    """A site's area in `unit`; None with no area, no kWh, or an area whose own unit isn't one."""
    from baler.single import units

    if not r.get("area") or not r.get("area_unit") or r.get("kwh") is None:
        return None
    try:
        return float(units.convert(r["area"], r["area_unit"], unit))
    except units.UnitError:
        return None


def _summary(app, rng: str, resolved, v: dict) -> dict:
    v = dict(v)
    start, end = v.pop("_START"), v.pop("_END")
    from baler.single import history

    with history.own("energy summary"):  # outside a request: a saved function's top-level writes are the summary's
        res = app.console.run("import json\n" + TEMPLATE + COINCIDENT, None, wall_s=300, cpu_s=300, variables=v)
    if not res.get("ok"):
        raise _failed(res)
    rows, peak = res["value"]["rows"], res["value"]["coincident"]
    # QA B10: every figure says what it is per. A site's area carries its unit (ft², m²); kWh per area is per that
    from baler.single import weather

    area_unit, site_rec = {}, {}
    for rec in app.backend.read_filter("site", 5000):
        site_rec[rec["id"].id] = rec
        a = rec.get("area")
        area_unit[rec["id"].id] = getattr(a, "unit", None) or None
    size: dict = {}
    for r in rows:
        r["area_unit"] = area_unit.get(r["site"]) if r.get("area") else None
        r["kwh_per_area_unit"] = f"kWh/{r['area_unit']}" if r["area_unit"] else ("kWh per area" if r.get("area") else None)
        # the same figure in either unit, so sites recorded in ft² and m² can be shown and ranked in one (#558)
        for k, u in PER_AREA.items():
            size[k, r["site"]] = a = _area_in(r, u)
            r[k] = round(r["kwh"] / a, 6) if a else None
        # from the base's own unit, not from whether the number is over 40
        # the unit's own name (units.name: "degF", "fahrenheit" are °F), never a guess from an "F" in it
        from baler.single import units as _units
        u = r.get("dd_base_unit")
        r["weather_kind"] = weather.kind(site_rec.get(r["site"]), v["WEATHER"].get(r["site"]))  # simulated, estimated (#536)
        r["degree_day_unit"] = f"{_units.name(u)}·day" if u and r.get("dd_base") is not None else None
    tot = {k: round(sum(r[k] for r in rows if r.get(k) is not None), 2) if any(r.get(k) is not None for r in rows)
           else None for k in ("kwh", "cost", "cost_energy", "cost_demand", "cost_fixed")}
    area = sum(r["area"] for r in rows if r.get("area") and r.get("kwh") is not None)
    units = {r["area_unit"] for r in rows if r.get("area") and r.get("kwh") is not None}
    # sites measured in different units (ft² and m²) don't add up to one area
    used = sum(r["kwh"] for r in rows if r.get("area") and r.get("kwh") is not None)  # of the sites that area is of
    tot["kwh_per_area"] = round(used / area, 4) if area and len(units) == 1 else None
    tot["kwh_per_area_unit"] = f"kWh/{next(iter(units))}" if len(units) == 1 and None not in units else None
    tot["area_note"] = "sites' areas are in different units: no total per area" if len(units) > 1 else None
    for k in PER_AREA:  # the use of the sites with an area, over their area
        sized = [(r["kwh"], size[k, r["site"]]) for r in rows if size[k, r["site"]]]
        tot[k] = round(sum(x for x, _a in sized) / sum(a for _x, a in sized), 6) if sized else None
    # QA audit 6: a site whose demand or fixed is null (months only partly covered) makes the total
    # unknown, not 0.00: the total is null with the sites' notes, as on the site rows
    costed = [r for r in rows if r.get("cost") is not None]
    for k in ("cost_demand", "cost_fixed"):
        if any(r.get(k) is None for r in costed):
            tot[k] = None
    notes = [r for r in rows if r.get("cost_note")]
    tot["cost_note"] = "; ".join(f"{r['dis']}: {r['cost_note']}" for r in notes) or None
    for r in rows:
        r["cost_includes"] = cost_includes(r)
    said = [r for r in rows if r["cost_includes"]]
    tot["cost_includes"] = (None if not said else said[0]["cost_includes"]
                            if len({r["cost_includes"] for r in said}) == 1
                            else "per site: " + "; ".join(f"{r['dis']}: {r['cost_includes']}" for r in said))
    from baler import haystack_api as ha

    other = _tagged_elsewhere(app, v["METERS"], v["ZONES"])
    own = ha._site_tzs(app.store, {ha.ref_to_uri(sid) for sid in other})  # a site's record reads a default it doesn't hold
    tot["zone_note"] = ("days, months and time-of-use hours are on each site's own clock, not the time zone its meter "
                        "points are tagged with: " + "; ".join(
                            (f"{r['dis']} is on {v['ZONES'][r['site']]} time" if ha.ref_to_uri(r["site"]) in own else
                             f"{r['dis']} has no time zone set, so the server's, {v['ZONES'][r['site']]}, is used")
                            + ", its meter points are tagged "
                            f"{' and '.join(sorted(other[r['site']]))}" for r in rows if r["site"] in other)
                        ) if other else None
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
    from baler.single import history

    with history.own("energy summary"):  # outside a request: a saved function's top-level writes are the summary's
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


def limits_for(app, site: str) -> dict:
    """The model-fit limits a site's baselines are held to: its own, when an admin set some, else the defaults;
    `says` is where they come from, for a reader who will quote them."""
    from baler.single import mv

    with app.pool.connection() as conn:
        row = conn.execute("SELECT cv_rmse_pct, nmbe_pct, source, reason, set_by, set_at FROM baseline_limits "
                           "WHERE site_ref = ? ORDER BY id DESC LIMIT 1", (site,)).fetchone()
    both = "CV(RMSE) under {:g} % and NMBE within ±{:g} %"
    default = both.format(mv.CV_MAX, mv.NMBE_MAX)
    if row is None or row[0] is None:
        # the edition is cited for the uncertainty formula only: which one the limits are from was never recorded
        return {"cv_rmse_pct": mv.CV_MAX, "nmbe_pct": mv.NMBE_MAX, "own": False,
                "says": f"Limits: {default}, from ASHRAE Guideline 14 as LBNL's M&V 2.0 guidance applies it to daily "
                        "models. Which edition of either document these two limits are from is not confirmed: check "
                        "before quoting them. The uncertainty formula is from ASHRAE Guideline 14-2014, Annex B."}
    cv, nmbe, source, reason, by, at = row
    return {"cv_rmse_pct": cv, "nmbe_pct": nmbe, "own": True, "source": source, "reason": reason, "set_by": by,
            "set_at": at, "says": f"This site's own limits: {both.format(cv, nmbe)}, from {source}. Reason: {reason}. "
                                  f"Baler's defaults are {default}. The uncertainty formula is from ASHRAE Guideline "
                                  "14-2014, Annex B."}


def set_limits(app, req: dict, who: str | None) -> dict:
    """An admin's limits for one site, checked: {site, cv_rmse_pct, nmbe_pct, source, reason}; both null: the defaults."""
    site, cv, nmbe = req.get("site"), req.get("cv_rmse_pct"), req.get("nmbe_pct")
    if not isinstance(site, str) or site not in _site_ids(app):
        raise ValueError("no such site")
    said = {}
    for k in ("source", "reason"):
        v = req.get(k)
        if v is not None and not isinstance(v, str):
            raise ValueError(f"{k} must be text")
        said[k] = " ".join((v or "").split()).rstrip(".")
        if len(said[k]) > 200:
            raise ValueError(f"{k} is at most 200 characters")
    if not said["reason"]:
        raise ValueError("a reason is required")
    if cv is not None or nmbe is not None:
        for k, v, top in (("cv_rmse_pct", cv, 100), ("nmbe_pct", nmbe, 20)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.01 <= v <= top:
                raise ValueError(f"{k} is a percentage from 0.01 to {top}; send both limits, or both null for the defaults")
        if not said["source"]:
            raise ValueError("a source is required: the document, its edition and clause")
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("INSERT INTO baseline_limits (site_ref, cv_rmse_pct, nmbe_pct, source, reason, set_by, set_at) "
                     "VALUES (?,?,?,?,?,?,?)", (site, cv, nmbe, said["source"] or None, said["reason"], who, time.time()))
    return limits_for(app, site)


def asked(app, sc, query: dict) -> tuple[str, dict, dict]:
    """(site, baseline period, report period) of a request's ?site=&baseline=&range=, every one checked before anything
    runs: a malformed request is refused having run no code (the walker found it ran the energy job first)."""
    from baler.single import access

    site = (query.get("site") or [""])[0]
    if access.limited(sc) and not sc.allows_site(site):
        raise access.NotFound("no such site")
    if not site:
        raise ValueError("site is required")
    if site not in _site_ids(app):
        raise access.NotFound("no such site")
    if not (query.get("baseline") or [""])[0].strip():
        raise ValueError("baseline is required, e.g. baseline=2026-01-01..2026-06-30")
    b = ranges.resolve(app, query["baseline"][0], [site])
    r = ranges.resolve(app, (query.get("range") or ["pastMonth"])[0], [site])
    if not (b["start"] < b["end"] and r["start"] < r["end"]):
        raise ValueError("each period needs its start before its end")
    return site, b, r


def finish(out: dict, claims: dict) -> None:
    """A baseline() answer for whoever asked: who made a change is not for a viewer, as /records/edits."""
    from baler.single import occupancy

    if claims.get("role") == "viewer":
        out["limits"].pop("set_by", None)
        for o in out["report"]["occupancy"]:
            o.pop("by")
    out["report"]["occupancy_says"] = [occupancy.says(o) for o in out["report"]["occupancy"]]


def baseline(app, site: str, base_start: float, base_end: float, start: float, end: float, detail: bool = False,
             rows: list | None = None) -> dict:
    """Daily kWh on the baseline period against day type and weather, the best
    of the candidate models (baler.single.mv), its checks, and the report
    period's expected use, saving and uncertainty; a finding's worth at the site's tariff (savings.money). `detail`:
    every day's inputs too, for a report the figure can be worked out from. `rows`: the site's summary rows for the
    baseline, the report period and the days around it, when many sites were read together (compare.compare)."""
    from baler.single import mv, occupancy, savings, site_calendar

    b, r, ctx = rows or (None, None, None)
    if rows is None:
        b = summary(app, sites=[site], start=base_start, end=base_end)["sites"]
        r = summary(app, sites=[site], start=start, end=end)["sites"]
    # the days around the report period, for two load levels (QA portfolio audit 2): a closure comes back
    pad = mv.RUN_CONTEXT * 86400
    if rows is None:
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

    limits = limits_for(app, site)
    try:
        f = mv.fit(*series(b), base=b.get("dd_base"), calendar=cal, cv_max=limits["cv_rmse_pct"],
                   nmbe_max=limits["nmbe_pct"])
    except ValueError as exc:
        n = len(b.get("partial_days") or {})
        raise ValueError(f"{exc}" + (f"; {n} partial day{'s' if n != 1 else ''} left out (readings for only part "
                                     "of the day)" if n else "")) from exc
    cd, ca, ch, cc = series(ctx[0]) if ctx else ([], [], None, None)
    opened = occupancy.records(app, site)
    rep = mv.savings(f, *series(r), calendar=cal, context={"days": cd, "actual": ca, "hdd": ch, "cdd": cc},
                     opened=occupancy.days(opened))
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
    # #468: always said, so a reader knows whether closures were accounted for
    kinds = [cal[d]["kind"] for d in {*series(b)[0], *series(r)[0]} if d in cal]
    counts = [f"{n} {what}{'s' if n != 1 else ''}" for n, what in
              ((kinds.count("closed"), "closed day"), (kinds.count("holiday"), "holiday")) if n]
    rep["calendar"] = (f"Site calendar used: it has {' and '.join(counts)} in the baseline and this period." if kinds else
                       "Site calendar not used: it has no closed days or holidays in the baseline or this period, so "
                       "every weekday counts as a working day.")
    on = series(r)[0]
    rep["occupancy"] = [o for o in opened if on and o["from"] <= on[-1] and o["to"] >= on[0]]  # #608: who confirmed it
    model["degree_day_unit"] = b.get("degree_day_unit")
    model["weather_kind"] = b.get("weather_kind") if f["weather"] else None
    # the days compared in both: whole ones, less the closed days a model left out
    shared = sorted((set(series(b)[0]) - set(f["closed_days_left_out"]))
                    & (set(series(r)[0]) - set(rep["closed_days_left_out"])))
    rep["overlap"] = (f"The baseline and this period share {len(shared)} day{'s' if len(shared) != 1 else ''} "
                      f"({shared[0]}{' to ' + shared[-1] if len(shared) > 1 else ''}), so those days are partly compared "
                      "with themselves and a change can look smaller than it is. Choose a baseline that ends before "
                      "this period starts.") if shared else None
    out = {"site": site, "dis": r["dis"], "limits": limits, "model": model, "report": rep,
           "money": savings.money(tariff_for_sites(app, [site])[site], r, abs(rep["savings_kwh"]), rep["uncertainty_kwh"])
           if rep["finding"] else None,
           "cautions": [f"The meter readings of the {w} are doubtful: {x['doubtful_reason']}." for w, x in
                        (("baseline", b), ("report period", r)) if x.get("doubtful")]}
    if detail:
        def inputs_of(x, keep, *cols):  # each compared day: its type, the model's terms for it, and `cols`
            days, _y, hdd, cdd = series(x)
            days, hdd, cdd = zip(*(z for z in zip(days, hdd or [0.0] * len(days), cdd or [0.0] * len(days)) if z[0] in keep))
            w = mv._weekend(days, cal)
            terms = [c for _n, c in mv._columns(best["spec"], w, mv.np.array(hdd), mv.np.array(cdd))[1:]]
            kind = lambda d, i: (cal.get(d) or {}).get("kind") or ("weekend" if w[i][0] else "weekday")
            return [[d, kind(d, i), *(round(float(c[i]), 4) for c in terms), *(c[d] for c in cols)] for i, d in enumerate(days)]
        out["inputs"] = {"coefficients": best["coefficients"],
                         "baseline": inputs_of(b, set(series(b)[0]) - set(f["closed_days_left_out"]), b["daily"]),
                         "report": inputs_of(r, {d["day"] for d in rep["daily"]}, {d["day"]: d["expected"] for d in rep["daily"]}, r["daily"])
                         if rep["daily"] else []}
    return out


# ------------------------------------------------------------------ routes

def register(app) -> None:
    from baler import hisquery
    from baler.single import access, measured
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
            send_json(h, 200, {**e, "not_measured": measured.energy_says(measured.about(app, sites)), "start": ranges.iso(e["start"], zone), "end": ranges.iso(e["end"], zone),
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
        if part == "tariffs":
            ts = visible_tariffs(app, sc)
            if claims.get("role") != "admin" and rates_hidden():
                ts = [{k: t[k] for k in ("id", "name", "currency", "default", "sites") if k in t} | {"rates_hidden": True}
                      for t in ts]
            send_json(h, 200, ts)
        elif part == "baseline":
            try:
                site, b, r = asked(app, sc, query)
                out = baseline(app, site, b["start"], b["end"], r["start"], r["end"])
                finish(out, claims)
                send_json(h, 200, {**out, "tz": r["tz"]})
            except access.NotFound as exc:
                send_json(h, 404, {"error": str(exc)})
            except (hisquery.HisQueryError, ValueError) as exc:
                send_json(h, 400, {"error": str(exc)})
            except EnergyError as exc:
                send_json(h, 500, {"error": str(exc)})
        else:
            send_json(h, 404, {"error": "not found"})

    @app.route("POST", "/energy/", "/energy/(tariffs|sites|limits)")
    def post_sub(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        part = path.strip("/").split("/")[1]
        req = json_body(h)
        try:
            if part == "tariffs":
                send_json(h, 200, save_tariff(app, req))
            elif part == "limits":
                from baler.single.edit import _who

                send_json(h, 200, set_limits(app, req if isinstance(req, dict) else {}, _who(app, claims)))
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
