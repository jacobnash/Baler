"""KPIs over a period (todo/calculations-design.md F, step 5): roll-ups, normalising, goals with a band, units,
ranking.

A KPI is every `kpi` point with one name (a `kpi` calc makes one per target; a job's kpi() makes one calc per
site, all under the one name). Each holds one value per site-local day (the engine, calc_engine), with the day's
coverage in calc_quality. Read here, over a range:

- **Partial days** follow the calc's `quality.partial` rule: `exclude` (the default) leaves a partial day out and
  counts it; `include` takes it as it is; `prorate` scales a summed KPI's partial day up by its coverage (a mean
  is already a mean of what was covered, so it is taken as it is). The day in progress isn't stored under
  exclude: a range that holds it counts it as excluded, "in progress". A site's day counts only when every equip
  that should report it (between its first and last value in the range) has a value the rule lets in; one partial
  or missing leaves the whole site-day out (exclude, prorate) or lets it in as partial (include), so a sum over two
  meters never quietly becomes one. Every answer says how many days were left out, per site and in all.
- **A range** is at most MAX_DAYS (about five years); a compare reads one year more before it.
- **Roll-up** by the KPI's `rollup`: equip to site day by day, then over the period, then site to portfolio.
  Over time a `sum` KPI adds its days, `mean` and `area_mean` average them, `worst` takes the worst day (by
  `better`), `latest` the last value (each equip's own: one that stopped reporting gives its last). Across members (equips) and sites: `sum` adds, `mean` averages, `area_mean`
  weights each site by its area (a site with none is left out of the portfolio and listed), `worst` takes the
  worst, `latest` averages each one's latest. Equip values are stored and folded to the site on read; site
  values are stored; the portfolio is always folded on read.
- **Normalising** (`normalise=`, a comma list; the KPI's own `kpi.normalise` by default; `none` for raw):
  `area` divides by the site's `area` tag, in the display area unit; `hdd`/`cdd` by the site's heating or cooling
  degree days from its weather station (the day's mean outside air against the KPI's `dd_base`, 65 °F by
  default, in the display system: 65 °F is 18.33 °C), over the days the KPI counted; `param:<name>` by one of
  the calc's parameters (effective per site, so it can be overridden per site). Degree days only normalise a
  summed KPI (kWh per degree day; a mean comfort % per degree day means nothing). Per operating hour is refused:
  no site holds its operating hours (the site calendar has closed days and holidays only; occupancy is per equip).
  The normaliser's unit goes into the KPI's (kWh/ft²/CDD).
- **Units**: the display system (setting `display_units`, SI or IP; `units=` per request, or a unit by name)
  converts what it can (°F and °C, ft² and m², kWh and MWh); a member whose unit doesn't convert is refused, with
  the reason, and left out. Currencies are never converted or added: a KPI in several lists a total per currency.
- **Goal with a band** (`kpi.goal {value, band}`, kept as the calc's parameters `goal` and `goal_band`, so a site
  overrides them as any parameter, and changing them recomputes nothing): judged on the KPI's own view (its
  `normalise`, `area_unit`, `dd_base` and unit), whatever the request displays, on the per-day figure of a summed
  KPI not normalised by degree days (a goal of 1,200 kWh a day holds for a week or a year) and on the period's
  value otherwise, always in the KPI's own unit (units=MWh or display_units=IP never moves a mark). Shown in
  another unit, the goal takes the scale and offset (22 °C is 71.6 °F), the band the scale only. better lower: at or
  under the goal is within, up to goal + band near, past it outside; better higher the mirror. The portfolio of a
  summed KPI shown as a total isn't marked: the goal is a site's, the total is every site's.
- Degree-day units name the base: kWh/HDD65°F, kWh/HDD18.33°C.
- **Ranking**: the sites by the displayed per-day figure, best first, with coverage (sites in different currencies
  are ranked each within its own, `rank_in`); `compare=last_year` (the same
  dates a year before) or `trailing12` (the 12 months before the range) sets each site against its own past.

    GET /kpis?range=&sites=&normalise=&units=&area_unit=       every KPI, its portfolio value and marks
    GET /kpis?kpi=<name>&range=&sites=&normalise=&units=&area_unit=&compare=    one KPI: sites ranked, portfolio
    GET /kpis/peak?range=&sites=                                the coincident portfolio peak (energy.coincident)
"""

from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from baler.single import calc_quality, units

ROLLUPS = ("sum", "mean", "area_mean", "worst", "latest")
OVER_TIME = {"sum": "sum", "mean": "mean", "area_mean": "mean", "worst": "worst", "latest": "latest"}
DD = {"hdd": "HDD", "cdd": "CDD"}
SYSTEMS = {  # a quantity's unit in each display system; one not here (kWh, kW, %) is shown as stored
    "IP": {"temperature": "°F", "temperature differential": "Δ°F", "area": "ft²", "volumetric flow": "cfm",
           "volume": "gal", "length": "ft", "pressure": "inH₂O", "velocity": "ft/min", "mass": "lb",
           "energy per area": "kWh/ft²", "power per area": "W/ft²", "degree days": "°daysF"},
    "SI": {"temperature": "°C", "temperature differential": "Δ°C", "area": "m²", "volumetric flow": "L/s",
           "volume": "m³", "length": "m", "pressure": "kPa", "velocity": "m/s", "mass": "kg",
           "energy per area": "kWh/m²", "power per area": "W/m²", "degree days": "°daysC"},
}
DD_BASE = {"value": 65.0, "unit": "°F"}
HOURS_REFUSED = ("per operating hour isn't offered: no site holds its operating hours (the site calendar has "
                 "closed days and holidays only, and occupancy is per equip), so it would be invented")
COMPARE = ("last_year", "trailing12")
DAY_MS = 86_400_000


class KpiError(ValueError):
    """A request or definition the KPIs can't take: a 400, with the reason."""


class KpiNotFound(KpiError):
    pass


class KpiRangeError(KpiError):
    """The range itself can't be read (too long, past the calendar): every KPI's answer, so one 400."""


# ------------------------------------------------------------------ the view: normalisers and units

def parse_normalise(v, d: dict | None = None) -> list[str]:
    """A normalise list (a list, or comma text) checked: area, hdd or cdd (not both), param:<name>."""
    if v is None or v == "" or v == "none" or v == []:
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v) or len(v) > 3:
        raise KpiError("normalise is a list of up to 3 of area, hdd, cdd, param:<name> (or none)")
    out = []
    for x in v:
        if x in ("hour", "hours", "operating_hour"):
            raise KpiError(HOURS_REFUSED)
        if x not in ("area", "hdd", "cdd") and not x.startswith("param:"):
            raise KpiError(f"normalise: {x!r} isn't one of area, hdd, cdd, param:<name> (or none)")
        if x.startswith("param:") and d is not None:
            p = (d.get("params") or {}).get(x[6:])
            if p is None or p["type"] != "number":
                raise KpiError(f"normalise: {d.get('name', 'the calc')} has no number parameter {x[6:]!r}")
        if x in out:
            raise KpiError(f"normalise: {x} twice")
        out.append(x)
    if "hdd" in out and "cdd" in out:
        raise KpiError("normalise: hdd or cdd, not both")
    if d is not None and any(x in DD for x in out) and OVER_TIME[(d.get("kpi") or {}).get("rollup", "sum")] != "sum":
        raise KpiError(f"normalise: a KPI that folds by {(d.get('kpi') or {}).get('rollup')} isn't normalised per "
                       "degree day; only a summed one (kWh) is")
    return out


def _currency(u) -> bool:
    return bool(u) and (units.dimension(u) or "").startswith("currency:")


def _dd_unit(base_unit: str) -> str:
    return "°daysF" if base_unit == "°F" else "°daysC"


def _dd_label(n: str, base: dict | None) -> str:
    """HDD65°F, CDD18.33°C: the kind, the base and its unit, so SI and IP degree days can't be taken for each other."""
    b = base or DD_BASE
    return f"{DD[n]}{b['value']:g}{b['unit']}"


def _unit_text(num: str | None, norm: list[str], area_unit: str | None, d: dict | None, per_day: bool,
               dd_base: dict | None = None) -> str:
    out = num or ""
    for n in norm:
        if n == "area":
            out += f"/{area_unit}"
        elif n in DD:
            out += f"/{_dd_label(n, dd_base)}"
        else:
            p = ((d or {}).get("params") or {}).get(n[6:]) or {}
            out += f"/{p.get('unit') or n[6:]}"
    return out + ("/day" if per_day else "")


def _per_day(d: dict, norm: list[str]) -> bool:
    """A summed KPI not normalised by degree days is judged and ranked per day: a week's total and a year's
    are not comparable, a day's mean is."""
    return OVER_TIME[(d.get("kpi") or {}).get("rollup", "sum")] == "sum" and not any(n in DD for n in norm)


def home(d: dict) -> dict:
    """The KPI's own view: what its goal is judged in."""
    k = d.get("kpi") or {}
    norm = list(k.get("normalise") or [])
    return {"normalise": norm, "num_unit": units.name(d.get("unit")), "area_unit": k.get("area_unit") or "ft²",
            "dd_base": k.get("dd_base") or DD_BASE}


def home_unit(d: dict) -> str:
    h = home(d)
    return _unit_text(h["num_unit"], h["normalise"], h["area_unit"], d, _per_day(d, h["normalise"]), h["dd_base"]) or "no unit"


def display_system(app) -> str:
    from baler.single import site_settings

    return site_settings.get(app, "display_units")


def _shown_unit(u: str | None, system: str | None) -> str | None:
    if not u or not system:
        return units.name(u)
    return SYSTEMS[system].get(units.dimension(u) or "", units.name(u))


# ------------------------------------------------------------------ members and their days

def _num(v):
    try:
        f = float(getattr(v, "val", v))
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _ref(v) -> str | None:
    return str(v.id) if v is not None and hasattr(v, "id") else None


DEFAULT_DEF = {"shape": "kpi", "kpi": {"rollup": "sum", "better": "lower"}, "quality": {}, "params": {}}


def members(app, name: str) -> list[dict]:
    """Every kpi point named `name`, with its calc's current definition (a point a script wrote, with no calc,
    takes a summed, lower-is-better KPI's)."""
    from baler import haystack_api as ha
    from baler.single import calcs

    recs = app.backend.read_filter("kpi and point and dis==" + json.dumps(name), None)
    eqs = {}
    defs: dict[int, dict] = {}
    out = []
    for r in recs:
        cid = _num(r.get("calcId"))
        cid = int(cid) if cid is not None else None
        if cid is not None and cid not in defs:
            c = calcs.get(app, cid)
            defs[cid] = (c or {}).get("definition") or {**DEFAULT_DEF, "name": name}
        d = defs.get(cid) if cid is not None else {**DEFAULT_DEF, "name": name, "unit": r.get("unit")}
        site, equip = _ref(r.get("siteRef")), _ref(r.get("equipRef"))
        if site is None and equip is not None:  # an equip's KPI: its site from the equip
            if equip not in eqs:
                e = (app.backend.read_filter(f"id==@{equip}", 1) or [None])[0]
                eqs[equip] = _ref(e.get("siteRef")) if e is not None else None
            site = eqs[equip]
        out.append({"uri": ha.ref_to_uri(r["id"].id), "calc": cid, "def": d, "site": site, "equip": equip,
                    "unit": units.name(r.get("unit") if isinstance(r.get("unit"), str) else d.get("unit")),
                    "target": ha.ref_to_uri(equip or site) if (equip or site) else None})
    return out


MAX_DAYS = 5 * 366 + 1  # a range of about five years at most; a compare reads at most one year more before it


def _span_days(first: str, last: str) -> int:
    try:
        return (date.fromisoformat(last) - date.fromisoformat(first)).days + 1
    except (TypeError, ValueError) as exc:
        raise KpiRangeError(f"the range's dates can't be read: {exc}") from None


@lru_cache(maxsize=16)
def _all_days(first: str, last: str, tz: str) -> tuple[tuple[str, int, int], ...]:
    """((date, start ms, end ms)) for each local day first..last (sites sharing a zone share them: worked out
    once; the span is capped, so an entry is at most a few thousand days)."""
    if _span_days(first, last) > MAX_DAYS + 400:
        raise KpiRangeError(f"a range is at most {MAX_DAYS} days")
    z = ZoneInfo(tz)
    out = []
    d = date.fromisoformat(first)
    end = date.fromisoformat(last)
    while d <= end:
        n = d + timedelta(days=1)
        out.append((d.isoformat(), int(datetime(d.year, d.month, d.day, tzinfo=z).timestamp() * 1000),
                    int(datetime(n.year, n.month, n.day, tzinfo=z).timestamp() * 1000)))
        d = n
    return tuple(out)


def _local_days(first: str, last: str, tz: str, now_ms: int) -> tuple[tuple[str, int, int], ...]:
    """The local days first..last that have begun by now."""
    import bisect

    days = _all_days(first, last, tz)
    return days[:bisect.bisect_left([d[1] for d in days], now_ms)]


def member_days(conn, m: dict, days: list[tuple[str, int, int]], now_ms: int) -> dict:
    """One member's days in the span after its calc's partial rule: {"values": {date: value}, "excluded": {date:
    why}, "prorated": n, "partial_included": n}."""
    from baler.single import history

    s = calc_quality.settings(m["def"])
    rule = s["partial"]
    summed = OVER_TIME[(m["def"].get("kpi") or {}).get("rollup", "sum")] == "sum"
    out = {"values": {}, "excluded": {}, "prorated": 0, "partial_included": 0, "partial": set()}
    if not days:
        return out
    a, b = days[0][1], days[-1][2]
    ts, vals = history.read_arrays(conn, m["uri"], a, b)
    q = {r[0]: r[1:] for r in calc_quality.rows(conn, m["uri"], a, b)}
    starts = {d0: k for k, d0, _ in days}
    for t, v in zip(ts.tolist(), list(vals)):
        k = starts.get(int(t))
        v = _num(v)
        if k is None or v is None:
            continue
        cov, ok, n = q.get(int(t), (None, None, None))
        if calc_quality.is_partial(cov, ok, n, s):
            if rule == "exclude":
                out["excluded"][k] = calc_quality.says(cov, ok, n, s)
                continue
            if rule == "prorate" and summed:
                share = cov if cov is not None else (ok / n if n else None)
                if not share:
                    out["excluded"][k] = "nothing covered: can't be prorated"
                    continue
                v = v / share
                out["prorated"] += 1
            else:
                out["partial_included"] += 1
                out["partial"].add(k)
        out["values"][k] = v
    last = days[-1]
    if rule == "exclude" and last[2] > now_ms and last[0] not in out["values"]:
        out["excluded"][last[0]] = "in progress"  # the engine stores the day once it has ended
    return out


def _fold(vals: list[float], how: str, better: str) -> float | None:
    if not vals:
        return None
    if how == "sum":
        return sum(vals)
    if how == "worst":
        return max(vals) if better == "lower" else min(vals)
    return sum(vals) / len(vals)  # mean, and latest across members (each one's latest)


# ------------------------------------------------------------------ degree days

def _weather_points(app) -> dict[str, tuple[str, str | None]]:
    """{site id: (temp point uri, unit)} for sites with a weather station."""
    from baler import haystack_api as ha

    stations = {_ref(e["id"]): _ref(e.get("siteRef")) for e in app.backend.read_filter("weatherStation and equip", None)}
    out = {}
    for p in app.backend.read_filter("point and weather and air and temp", None):
        site = _ref(p.get("siteRef")) or stations.get(_ref(p.get("equipRef")))
        if site and site not in out:
            out[site] = (ha.ref_to_uri(p["id"].id), p.get("unit") if isinstance(p.get("unit"), str) else None)
    return out


def degree_days(conn, point: str, unit: str | None, days: list[tuple[str, int, int]], base: dict, kind: str) -> dict:
    """{date: degree days} for each local day with readings: the day's mean temperature (converted to the base's
    unit) against the base; heating below it, cooling above."""
    import numpy as np

    from baler.single import history

    if not days:
        return {}
    ts, vals = history.read_arrays(conn, point, days[0][1], days[-1][2])
    if not len(ts) or not isinstance(vals, np.ndarray) or vals.dtype.kind != "f":
        return {}
    vals = units.convert(vals, unit or base["unit"], base["unit"])
    edges = np.array([d[1] for d in days] + [days[-1][2]], dtype=np.int64)
    idx = np.searchsorted(edges, ts, side="right") - 1
    out = {}
    ok = ~np.isnan(vals)
    sums = np.bincount(idx[ok], weights=vals[ok], minlength=len(days))
    counts = np.bincount(idx[ok], minlength=len(days))
    for i, (k, _a, _b) in enumerate(days):
        if i < len(counts) and counts[i]:
            mean = sums[i] / counts[i]
            out[k] = max(base["value"] - mean, 0.0) if kind == "hdd" else max(mean - base["value"], 0.0)
    return out


# ------------------------------------------------------------------ one KPI over a span

def _site_records(app) -> dict[str, dict]:
    return {str(r["id"].id): r for r in app.backend.read_filter("site", None)}


def _check_sites(app, sites: list[str] | None) -> list[str] | None:
    if not sites:
        return None
    known = _site_records(app)
    out = []
    for s in sites:
        s = s.lstrip("@")
        got = [k for k in known if k == s] or [k for k in known if k.endswith((":" + s, "/" + s, "." + s))]
        if len(got) != 1:
            raise KpiError(f"no site {s!r}" if not got else f"{s!r} names {len(got)} sites: give its id")
        out.append(got[0])
    return out


def _spans(app, rng: str, sites: list[str], now: datetime, recs: dict) -> dict[str, dict]:
    """Each site's range in its own zone: resolved once per zone (sites sharing a tz share their dates)."""
    from baler.single import ranges

    out, by_zone = {}, {}
    for s in sites:
        z = (recs.get(s) or {}).get("tz")
        z = z if isinstance(z, str) else None
        if z not in by_zone:
            by_zone[z] = ranges.resolve(app, rng, [s], now=now)
        out[s] = by_zone[z]
    return out


def _shift(span: dict, how: str) -> dict:
    """The same site's past: the same dates a year before, or the 12 months before the range."""
    a, b = date.fromisoformat(span["first"]), date.fromisoformat(span["last"])

    def back(x: date, years: int = 1) -> date:
        if x.year - years < 1:
            raise KpiRangeError(f"compare: there is no year before {x.year}")
        try:
            return x.replace(year=x.year - years)
        except ValueError:  # 29 February
            return x.replace(year=x.year - years, day=28)
    if how == "last_year":
        return {**span, "first": back(a).isoformat(), "last": back(b).isoformat()}
    return {**span, "first": back(a).isoformat(), "last": (a - timedelta(days=1)).isoformat()}


class _View:
    """What one request displays: normalisers, the numerator's unit, the area unit, the degree-day base."""

    def __init__(self, norm, num_unit, area_unit, dd_base, explicit=False):
        self.norm, self.num_unit, self.area_unit, self.dd_base = norm, num_unit, area_unit, dd_base
        self.explicit = explicit  # the numerator's unit was asked for by name


def _expected(got: dict, days) -> set[str]:
    """The days a member should report: those it has a value or a left-out mark on, and the gaps between its first
    and last value in the span. Before its first value and after its last it wasn't there (not yet, or no longer)."""
    have = [k for k, _a, _b in days if k in got["values"]]
    out = set(got["values"]) | set(got["excluded"])
    if have:
        out |= {k for k, _a, _b in days if have[0] <= k <= have[-1]}
    return out


def _site_figures(app, conn, name, ms: list[dict], span: dict, view: _View, homev: _View, weather: dict,
                  site_rec: dict | None, params: dict, now_ms: int, with_goal: bool = True) -> dict:
    """One site's KPI over its span, in the view, and its goal's mark, judged in the KPI's own view and unit.

    A site's day counts only when every member that should report that day (_expected) has a value its partial
    rule lets in; else the whole site-day follows the rule: a member partial or missing leaves it out under exclude
    (and prorate, which can't scale a missing value), and lets it in, counted as partial, under include."""
    d = ms[0]["def"]
    k = d.get("kpi") or {}
    rollup, better = k.get("rollup", "sum"), k.get("better", "lower")
    rule = calc_quality.settings(d)["partial"]
    over = OVER_TIME[rollup]
    days = _local_days(span["first"], span["last"], span["tz"], now_ms)
    row = {"days_in_range": len(days), "days_counted": 0, "excluded_days": 0, "excluded": {}, "prorated_days": 0,
           "partial_days_included": 0, "refused": [], "value": None, "rate": None, "unit": None, "status": None,
           "goal": None}

    def site_unit(u):
        cur = {m["unit"] for m in ms if _currency(m["unit"])}
        if _currency(u) and len(cur) == 1 and not (u is view.num_unit and view.explicit):
            return next(iter(cur))  # a site's money stays in its own currency
        return u
    num_unit, home_num = site_unit(view.num_unit), site_unit(homev.num_unit)
    members = []  # (member, its days, (scale, offset) to the view, to the KPI's own unit or None)
    for m in ms:
        try:
            fv = units.factor(m["unit"], num_unit) if num_unit or m["unit"] else (1.0, 0.0)
        except units.UnitError as exc:
            row["refused"].append({"point": m["uri"], "unit": m["unit"], "reason": f"{exc}: left out"})
            continue
        try:
            fh = units.factor(m["unit"], home_num) if home_num or m["unit"] else (1.0, 0.0)
        except units.UnitError:
            fh = None
        got = member_days(conn, m, days, now_ms)
        members.append((m, got, fv, fh))
        row["prorated_days"] += got["prorated"]
    excluded: dict[str, set] = {}
    in_view: dict[str, list[float]] = {}
    in_home: dict[str, list[float]] = {}
    last_view: list = []  # each member's own latest counted day and value (rollup latest)
    if len(members) == 1:  # one equip (or the site itself): its own days are the site's, no per-day check
        _m, got, fv, fh = members[0]
        for k2, why in got["excluded"].items():
            excluded.setdefault("in progress" if why == "in progress" else "partial", set()).add(k2)
        row["partial_days_included"] = len(got["partial"])
        days_v = sorted(got["values"])
        by_view = {day: got["values"][day] * fv[0] + fv[1] for day in days_v}
        by_home = {} if fh is None else {day: got["values"][day] * fh[0] + fh[1] for day in days_v}
        if days_v:
            last_view.append((by_view[days_v[-1]], by_home.get(days_v[-1])))
    else:
        expected = [_expected(got, days) for _m, got, _fv, _fh in members]
        counted = set()
        for k2, _a, _b in days:
            short = [(got, k2 in got["excluded"]) for (_m, got, _fv, _fh), exp in zip(members, expected)
                     if k2 in exp and k2 not in got["values"]]
            if not any(k2 in exp for exp in expected):
                continue
            if short:
                why = "in progress" if any(got["excluded"].get(k2) == "in progress" for got, _x in short) else \
                    "partial" if len(members) == 1 else "partial: a member partial or missing"
                if rule in ("exclude", "prorate") or why == "in progress":
                    excluded.setdefault(why, set()).add(k2)
                    continue
                row["partial_days_included"] += 1
            elif any(k2 in got["partial"] for _m, got, _fv, _fh in members):
                row["partial_days_included"] += 1
            counted.add(k2)
        for (_m, got, fv, fh), _exp in zip(members, expected):
            mine = [x for x in sorted(got["values"]) if x in counted]
            for day in mine:
                v = got["values"][day]
                in_view.setdefault(day, []).append(v * fv[0] + fv[1])
                if fh is not None:
                    in_home.setdefault(day, []).append(v * fh[0] + fh[1])
            if mine:
                v = got["values"][mine[-1]]
                last_view.append((v * fv[0] + fv[1], None if fh is None else v * fh[0] + fh[1]))
        across = "mean" if rollup in ("area_mean", "latest") else "worst" if rollup == "worst" else rollup
        by_view = {day: _fold(vs, across, better) for day, vs in in_view.items()}
        by_home = {day: _fold(vs, across, better) for day, vs in in_home.items()}
    row["excluded"] = {w: sorted(x) for w, x in excluded.items()}
    row["excluded_days"] = len(set().union(*excluded.values())) if excluded else 0
    row["days_counted"] = len(by_view)
    row["coverage"] = round(len(by_view) / len(days), 3) if days else None
    row["unit"] = row["num_unit"] = num_unit

    def figure(v: _View, by_day: dict, latest: list):
        """(value over the period, per-day figure, denominator, unit text, why not)."""
        if not by_day:
            return None, None, None, None, "no days counted"
        dvals = by_day
        den = 1.0
        for n in v.norm:
            if n == "area":
                a = (site_rec or {}).get("area")
                au = getattr(a, "unit", None)
                if _num(a) is None or _num(a) <= 0:
                    return None, None, None, None, "the site has no area tag"
                if not au:
                    return None, None, None, None, f"the site's area ({_num(a):g}) has no unit: it can't be shown in {v.area_unit}"
                try:
                    den *= units.convert(_num(a), au, v.area_unit)
                except units.UnitError as exc:
                    return None, None, None, None, f"the site's area: {exc}"
            elif n in DD:
                w = weather.get("pt")
                if not w:
                    return None, None, None, None, "the site has no weather station: no degree days"
                dd = degree_days(conn, w[0], w[1], days, v.dd_base, n)
                dvals = {k3: x for k3, x in dvals.items() if k3 in dd}
                tot = sum(dd[k3] for k3 in dvals)
                if not dvals:
                    return None, None, None, None, "no weather on the days counted"
                if tot <= 0:
                    return None, None, None, None, f"no {'heating' if n == 'hdd' else 'cooling'} degree days in the period"
                den *= tot
            else:
                pv = params.get(n[6:])
                if not isinstance(pv, (int, float)) or pv <= 0:
                    return None, None, None, None, f"parameter {n[6:]} is {pv!r} here: not a positive number"
                den *= pv
        xs = [dvals[x] for x in sorted(dvals)]
        if over == "latest":  # each member's own latest value, then their mean (the docstring's "each one's latest")
            ls = [x for x in latest if x is not None]
            if not ls:
                return None, None, None, None, "no days counted"
            val = sum(ls) / len(ls)
        else:
            val = _fold(xs, over, better)
        val = val / den
        rate = val / len(xs) if _per_day(d, v.norm) else val
        return val, rate, den, _unit_text(v.num_unit, v.norm, v.area_unit, d, False, v.dd_base), None

    val, rate, den, utext, why = figure(view, by_view, [x[0] for x in last_view])
    row.update(value=_r(val), rate=_r(rate),
               unit=utext or _unit_text(num_unit, view.norm, view.area_unit, d, False, view.dd_base),
               rate_unit=_unit_text(num_unit, view.norm, view.area_unit, d, _per_day(d, view.norm), view.dd_base),
               not_shown=why, _num=None if val is None else val * den, _den=den, _days=row["days_counted"])
    if with_goal and "goal" in params:
        g, band = params.get("goal"), params.get("goal_band") or 0
        hv = _View(homev.norm, home_num, homev.area_unit, homev.dd_base)
        _hv, judged, _hd, _hu, hwhy = figure(hv, by_home, [x[1] for x in last_view])
        row["goal"] = {"value": g, "band": band, "unit": home_unit(d), "judged": _r(judged),
                       "basis": "per day" if _per_day(d, homev.norm) else "the period's value"}
        if judged is None:
            row["status_reason"] = f"no value to judge: {hwhy}"
        else:
            row["status"] = mark(judged, g, band, better)
        shown = goal_in_view(g, band, homev, view, home_num, num_unit)
        if shown:
            row["goal"]["shown"] = {**shown, "unit": row["rate_unit"]}
    return row


def goal_in_view(g: float, band: float, homev: _View, view: _View, home_num, num_unit) -> dict | None:
    """The goal and band in the view's units, when the view is normalised as the KPI's own: the value takes the
    numerator's scale and offset (22 °C is 71.6 °F), the band only the scale (a width). None when it can't be."""
    if list(homev.norm) != list(view.norm) or not (home_num and num_unit):
        return None
    try:
        f, o = units.factor(home_num, num_unit)
        if "area" in view.norm:
            f /= units.factor(homev.area_unit, view.area_unit)[0]
        if any(n in DD for n in view.norm):
            f /= units.factor(_dd_unit(homev.dd_base["unit"]), _dd_unit(view.dd_base["unit"]))[0]
    except units.UnitError:
        return None
    if o and view.norm:  # an offset unit divided by something: no affine way across
        return None
    return {"value": _r(g * f + o), "band": _r(band * f)}


def mark(v: float, goal: float, band: float, better: str) -> str:
    """within, near or outside the goal."""
    gap = (v - goal) if better == "lower" else (goal - v)
    if gap <= 1e-9 * max(1.0, abs(goal)):
        return "within"
    return "near" if gap <= band + 1e-9 * max(1.0, abs(band)) else "outside"


def _r(v, nd: int = 6):
    return None if v is None or not math.isfinite(v) else round(v, nd)


def _effective(app, cid: int | None, d: dict, targets: list[str]) -> dict[str, dict]:
    """{target uri: {param: value}}: every parameter's effective value (overrides and defaults)."""
    from baler.single import calc_params

    if cid is None or not d.get("params"):
        return {}
    with app.pool.connection() as conn:
        ovs = [o for o in calc_params.overrides(conn, cid) if o["param"] in d["params"]]
    ctx = {t: c for t, c in calc_params.context(app, d).items() if t in targets}
    return {t: {k: v["value"] for k, v in row.items()} for t, row in calc_params.effective(d, ovs, ctx).items()}


def _site_params(ms: list[dict], eff: dict) -> tuple[dict, str | None]:
    """The parameters one site's members share; a parameter they disagree on is dropped, with the reason."""
    vals = [eff.get(m["target"]) or {k: p["default"] for k, p in (m["def"].get("params") or {}).items()} for m in ms]
    if not vals:
        return {}, None
    out, why = dict(vals[0]), None
    for k in list(out):
        if any(v.get(k) != out[k] for v in vals[1:]):
            out.pop(k)
            why = f"its equips' {k} differ"
    return out, why


def view_of(app, d: dict, normalise=None, units_arg: str | None = None, area_unit: str | None = None) -> tuple[_View, str]:
    """The request's view of KPI `d` and the display system it used."""
    system = display_system(app)
    num = units.name(d.get("unit"))
    if units_arg:
        if units_arg in SYSTEMS:
            system = units_arg
        elif units.unit(units_arg) is None:
            raise KpiError(f"units is SI, IP or a unit's name: {units_arg!r} is none of them")
        else:
            if not units.compatible(units_arg, num):
                raise KpiError(f"units: {d.get('name')} is in {num or 'no unit'}, which doesn't convert to {units_arg} "
                               f"({units.dimension(num) or 'no unit'} against {units.dimension(units_arg)})")
            num = units.name(units_arg)
    if not units_arg or units_arg in SYSTEMS:
        num = _shown_unit(num, system)
    if area_unit:
        if units.dimension(area_unit) != "area":
            raise KpiError(f"area_unit is a unit of area (ft², m²), not {area_unit!r}")
        au = units.name(area_unit)
    else:
        au = SYSTEMS[system]["area"]
    norm = parse_normalise(normalise, d) if normalise is not None else list((d.get("kpi") or {}).get("normalise") or [])
    base = (d.get("kpi") or {}).get("dd_base") or DD_BASE
    want = "°F" if system == "IP" else "°C"
    base = {"value": round(float(units.convert(base["value"], base["unit"], want)), 2), "unit": want}
    return _View(norm, num, au, base, explicit=bool(units_arg) and units_arg not in SYSTEMS), system


def kpi(app, name: str, rng: str = "pastMonth", sites: list[str] | None = None, normalise=None,
        units_arg: str | None = None, area_unit: str | None = None, compare: str | None = None,
        now: datetime | None = None) -> dict:
    """One KPI over a range: each site's figures, ranked, and the portfolio's roll-up."""
    t0 = time.perf_counter()
    if compare not in (None, "", *COMPARE):
        raise KpiError(f"compare is {' or '.join(COMPARE)}")
    sites = _check_sites(app, sites)
    ms = members(app, name)
    if not ms:
        raise KpiNotFound(f"no KPI named {name!r}")
    rollups = {(m["def"].get("kpi") or {}).get("rollup", "sum") for m in ms}
    betters = {(m["def"].get("kpi") or {}).get("better", "lower") for m in ms}
    if len(rollups) > 1 or len(betters) > 1:
        raise KpiError(f"the calcs named {name!r} fold up differently ({', '.join(sorted(rollups | betters))}): "
                       "give them one rollup and one better")
    d = ms[0]["def"]
    view, system = view_of(app, d, normalise, units_arg, area_unit)
    h = home(d)
    homev = _View(h["normalise"], h["num_unit"], h["area_unit"], h["dd_base"])
    now = now or datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    by_site: dict[str, list[dict]] = {}
    for m in ms:
        if m["site"] and (sites is None or m["site"] in sites):
            by_site.setdefault(m["site"], []).append(m)
    recs = _site_records(app)
    spans = _spans(app, rng, sorted(by_site), now, recs)
    for sp in spans.values():
        if _span_days(sp["first"], sp["last"]) > MAX_DAYS:
            raise KpiRangeError(f"a range is at most {MAX_DAYS} days (about five years): {sp['first']}..{sp['last']} is "
                           f"{_span_days(sp['first'], sp['last'])}")
    weather = _weather_points(app) if any(n in DD for n in view.norm + homev.norm) else {}
    eff: dict[str, dict] = {}
    for cid in {m["calc"] for m in ms}:
        dd = next(m["def"] for m in ms if m["calc"] == cid)
        eff.update(_effective(app, cid, dd, [m["target"] for m in ms if m["calc"] == cid]))
    rows = []
    better = next(iter(betters))
    with app.pool.connection() as conn:
        for sid, sm in by_site.items():
            params, pwhy = _site_params(sm, eff)
            # each currency stands alone: a member in another currency than the view is its own group
            row = _site_figures(app, conn, name, sm, spans[sid], view, homev, {"pt": weather.get(sid)}, recs.get(sid),
                                params, now_ms)
            if pwhy and row["goal"] is None and any("goal" in (m["def"].get("params") or {}) for m in sm):
                row["status_reason"] = pwhy
            r = recs.get(sid) or {}
            row.update(site=sid, dis=r.get("dis") or sid, tz=spans[sid]["tz"], first=spans[sid]["first"],
                       last=spans[sid]["last"], members=len(sm))
            if compare:
                past = _site_figures(app, conn, name, sm, _shift(spans[sid], compare), view, homev,
                                     {"pt": weather.get(sid)}, recs.get(sid), params, now_ms, with_goal=False)
                ch = None
                if past["rate"] not in (None, 0) and row["rate"] is not None:
                    ch = (row["rate"] - past["rate"]) / abs(past["rate"]) * 100
                row["past"] = {"compare": compare, "first": _shift(spans[sid], compare)["first"],
                               "last": _shift(spans[sid], compare)["last"], "value": past["value"], "rate": past["rate"],
                               "days_counted": past["days_counted"], "coverage": past["coverage"],
                               "change_pct": _r(ch, 2),
                               "better": None if ch is None or abs(ch) < 1e-9 else ((ch < 0) == (better == "lower"))}
            rows.append(row)
    # ranking: best per-day figure first; sites with none last. Sites in different currencies aren't comparable:
    # each currency is ranked on its own (rank_in names it)
    curs = sorted({x["num_unit"] for x in rows if x["rate"] is not None and _currency(x["num_unit"])})
    group = (lambda x: x["num_unit"] if _currency(x["num_unit"]) else "") if len(curs) > 1 else (lambda x: "")
    rows.sort(key=lambda x: (group(x), x["rate"] is None, (x["rate"] or 0) * (1 if better == "lower" else -1),
                             str(x["dis"])))
    n: dict[str, int] = {}
    for x in rows:
        if x["rate"] is not None:
            n[group(x)] = n.get(group(x), 0) + 1
            x["rank"] = n[group(x)]
            if len(curs) > 1:
                x["rank_in"] = group(x)
        else:
            x["rank"] = None
    _marks(app, rows, by_site, spans, now_ms)
    port = portfolio(rows, d, view, recs)
    for x in rows:
        for k in ("_num", "_den", "_days"):
            x.pop(k, None)
    return {"kpi": name, "range": rng, "rollup": next(iter(rollups)), "better": better, "over_time": OVER_TIME[next(iter(rollups))],
            "partial_rule": sorted({calc_quality.settings(m["def"])["partial"] for m in ms}),
            "normalise": view.norm, "units": system, "unit": view.num_unit, "area_unit": view.area_unit,
            "dd_base": f"{view.dd_base['value']:g} {view.dd_base['unit']}" if any(n in DD for n in view.norm) else None,
            "value_unit": _unit_text(view.num_unit, view.norm, view.area_unit, d, False, view.dd_base),
            "rate_unit": _unit_text(view.num_unit, view.norm, view.area_unit, d, _per_day(d, view.norm), view.dd_base),
            "goal_unit": home_unit(d) if "goal" in (d.get("params") or {}) else None,
            "sites": rows, "portfolio": port, "read_ms": round((time.perf_counter() - t0) * 1000, 1)}


def _marks(app, rows: list[dict], by_site: dict, spans: dict, now_ms: int) -> None:
    """Each site's data status and goal result (calc_status.kpi_status) from its figures and the health of the
    calcs that feed it, and where its Explain opens: the site's last whole day in the range. A site whose data
    failed or is waiting has no goal result: its `status` is cleared too, and `status_reason` says why."""
    from baler.single import calc_status

    with app.pool.connection() as conn:
        for x in rows:
            sm = [m for m in by_site.get(x["site"], []) if m["calc"] is not None]
            states = [(m["def"].get("name") or f"calc {m['calc']}", calc_status.state(conn, m["calc"], [m["target"]]))
                      for m in sm]
            x.update(calc_status.kpi_status(x, states))
            if x["data_status"] in ("failed", "waiting") and x.get("status"):
                x["status"], x["status_reason"] = None, f"not judged: {x['data_status']}"
            x["calcs"] = [{"id": m["calc"], **st} for m, (_n, st) in zip(sm, states)]
            if not sm:
                continue
            sp = spans[x["site"]]
            busy = set((x.get("excluded") or {}).get("in progress") or [])
            days = [dd for dd in _local_days(sp["first"], sp["last"], sp["tz"], now_ms) if dd[0] not in busy]
            if days:
                key, a, b = days[-1]
                x["explain"] = {"calc": sm[0]["calc"], "target": sm[0]["target"], "day": key,
                                "at": (a + b) // 2}


def portfolio(rows: list[dict], d: dict, view: _View, recs: dict) -> dict:
    """The sites folded to one figure by the KPI's rollup. Currencies are never added: a KPI whose members are in
    several is totalled per currency."""
    k = d.get("kpi") or {}
    rollup, better = k.get("rollup", "sum"), k.get("better", "lower")
    got = [r for r in rows if r["value"] is not None]
    out = {"value": None, "rate": None, "sites": len(got), "left_out": [], "excluded_days": sum(r["excluded_days"] for r in rows),
           "days_counted": sum(r["days_counted"] for r in rows), "marks": {}}
    from baler.single import calc_status

    out.update(calc_status.rollup_says(rows))  # the sites on both axes, in a sentence
    for r in rows:
        if r["value"] is None:
            out["left_out"].append({"site": r["site"], "dis": r["dis"], "reason": r.get("not_shown") or "no value"})
        if r.get("status"):
            out["marks"][r["status"]] = out["marks"].get(r["status"], 0) + 1
        elif r.get("goal") is not None or r.get("status_reason"):
            out["marks"]["not judged"] = out["marks"].get("not judged", 0) + 1
    curs = sorted({r["num_unit"] for r in got if _currency(r["num_unit"])})
    if len(curs) > 1:  # QA B11, as Energy: USD and CAD are never added into one figure
        out["note"] = f"in {' and '.join(curs)}: each currency is totalled on its own, not added together"
        out["by_currency"] = {}
        for c in curs:
            v, rt, _left = _fold_sites([r for r in got if r["num_unit"] == c], rollup, better, view, recs)
            out["by_currency"][c] = {"value": _r(v), "rate": _r(rt),
                                     "unit": _unit_text(c, view.norm, view.area_unit, d, False, view.dd_base)}
        return out
    val, rate, left = _fold_sites(got, rollup, better, view, recs)
    out["left_out"] += left
    out.update(value=_r(val), rate=_r(rate))
    goals = {json.dumps([r["goal"]["value"], r["goal"]["band"]]) for r in rows if r.get("goal")}
    if goals and rollup == "sum" and not view.norm:
        # the goal is each site's (1,200 kWh a day): the portfolio's figure is the sites' total, not one site's
        out["status_reason"] = "per-site goal; the portfolio is a total: it isn't marked against one site's goal"
    elif len(goals) == 1 and rate is not None:
        g = next(r["goal"] for r in rows if r.get("goal"))
        if g.get("shown"):  # the portfolio's figure is judged in the view, where the goal can be shown
            out["goal"] = g["shown"]
            out["status"] = mark(rate, g["shown"]["value"], g["shown"]["band"], better)
        else:
            out["status_reason"] = f"the goal is in {g['unit']}: shown so, the portfolio's mark is in each site's"
    elif len(goals) > 1:
        out["status_reason"] = "the sites' goals differ: each site has its own mark"
    if out.get("status") and (out["by_data_status"]["failed"] or out["by_data_status"]["waiting"]):
        # some sites have no trustworthy figure: the portfolio's isn't judged against its goal either
        out["status"], out["status_reason"] = None, "not judged: " + out["says"].split(";")[0]
    return out


def _fold_sites(got: list[dict], rollup: str, better: str, view: _View, recs: dict) -> tuple:
    """(value, per-day figure, sites left out) across sites."""
    left = []
    if not got:
        return None, None, left
    if rollup == "sum":
        if any(n == "area" or n.startswith("param:") for n in view.norm):
            # an area (or a count of beds) adds up across sites: the portfolio's kWh over its whole area. Per degree
            # day as well: over the sum of each site's area times its own degree days
            den = sum(r["_den"] for r in got)
            val = sum(r["_num"] for r in got) / den
            rate = val if any(n in DD for n in view.norm) else sum(r["_num"] / r["_days"] for r in got) / den
        else:  # raw, or per degree day alone (degree days don't add across sites; each site's kWh per its own do)
            val = sum(r["value"] for r in got)
            rate = sum(r["rate"] for r in got)
        return val, rate, left
    if rollup == "area_mean":
        ws = []
        for r in got:
            a = (recs.get(r["site"]) or {}).get("area")
            try:
                w = units.convert(_num(a), getattr(a, "unit", None), view.area_unit) if _num(a) else None
            except units.UnitError:
                w = None
            if not w:
                left.append({"site": r["site"], "dis": r["dis"], "reason": "no area in a unit of area: not weighted in"})
            else:
                ws.append((w, r))
        if not ws:
            return None, None, left
        tw = sum(w for w, _ in ws)
        return (sum(w * r["value"] for w, r in ws) / tw, sum(w * r["rate"] for w, r in ws) / tw, left)
    if rollup == "worst":
        pick = max if better == "lower" else min
        return pick(r["value"] for r in got), pick(r["rate"] for r in got), left
    return (sum(r["value"] for r in got) / len(got), sum(r["rate"] for r in got) / len(got), left)


def names(app) -> list[str]:
    return sorted({str(r.get("dis")) for r in app.backend.read_filter("kpi and point", None) if r.get("dis")})


def every(app, rng: str = "pastMonth", sites: list[str] | None = None, normalise=None, units_arg: str | None = None,
          area_unit: str | None = None) -> dict:
    """Every KPI's portfolio figure and marks over the range."""
    t0 = time.perf_counter()
    sites = _check_sites(app, sites)
    if units_arg and units_arg not in SYSTEMS and units.unit(units_arg) is None:
        raise KpiError(f"units is SI, IP or a unit's name: {units_arg!r} is none of them")
    if area_unit and units.dimension(area_unit) != "area":
        raise KpiError(f"area_unit is a unit of area (ft², m²), not {area_unit!r}")
    if normalise is not None:
        parse_normalise(normalise)
    out = []
    for n in names(app):
        try:
            k = kpi(app, n, rng, sites, normalise, units_arg, area_unit)
        except KpiNotFound:
            continue
        except KpiRangeError:
            raise
        except KpiError as exc:  # this KPI can't be shown so (a unit that doesn't convert): said, the others go on
            out.append({"kpi": n, "error": str(exc)})
            continue
        out.append({key: k[key] for key in ("kpi", "rollup", "better", "normalise", "unit", "value_unit", "rate_unit",
                                            "goal_unit", "portfolio")}
                   | {"sites": len(k["sites"]), "excluded_days": k["portfolio"]["excluded_days"],
                      "site_marks": [{x2: r.get(x2) for x2 in ("site", "dis", "value", "data_status", "data_says",
                                                               "goal_result", "goal_says", "explain")}
                                     for r in k["sites"]]})
    out += _not_run(app, rng, sites, {x["kpi"] for x in out})
    return {"range": rng, "kpis": out, "read_ms": round((time.perf_counter() - t0) * 1000, 1)}


def _not_run(app, rng: str, sites: list[str] | None, listed: set[str]) -> list[dict]:
    """KPI calcs with nothing computed yet (no KPI point is made before a first pass): each site they apply to,
    waiting (or failed, if the calc is), each one click from Explain over its last whole day in the range."""
    from baler import haystack_api as ha
    from baler.single import calc_status, calcs

    with app.pool.connection() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM calcs WHERE shape = 'kpi' ORDER BY id")]
    out = []
    recs, now = None, datetime.now(timezone.utc)
    for cid in ids:
        c = calcs.get(app, cid)
        d = (c or {}).get("definition") or {}
        if not d.get("name") or d["name"] in listed:
            continue
        try:
            bound = calcs.bind(app, d, cid)["bound"]
        except calcs.CalcError:
            continue
        recs = recs if recs is not None else _site_records(app)
        by: dict[str, list[str]] = {}  # site -> its targets
        for t in bound:
            site = ha.uri_to_ref(t["target"])
            if site not in recs:  # an equip's KPI: its site from the equip, as members() has it
                e = (app.backend.read_filter(f"id==@{site}", 1) or [None])[0]
                site = _ref(e.get("siteRef")) if e is not None else None
            if site in recs and (sites is None or site in sites):
                by.setdefault(site, []).append(t["target"])
        rows = []
        for site, targets in by.items():
            b = {"target": targets[0]}
            with app.pool.connection() as conn:
                st = calc_status.state(conn, cid, targets)
            x = {"site": site, "dis": str(recs[site].get("dis") or site), "value": None, "days_counted": 0}
            x.update(calc_status.kpi_status(x, [(d["name"], st)]))
            sp = _spans(app, rng, [site], now, recs)[site]
            days = [dd for dd in _local_days(sp["first"], sp["last"], sp["tz"], int(now.timestamp() * 1000))
                    if dd[2] <= now.timestamp() * 1000]
            if days:
                key, a, b2 = days[-1]
                x["explain"] = {"calc": cid, "target": b["target"], "day": key, "at": (a + b2) // 2}
            rows.append(x)
        listed.add(d["name"])
        k = d.get("kpi") or {}
        out.append({"kpi": d["name"], "rollup": k.get("rollup", "sum"), "better": k.get("better", "lower"),
                    "normalise": [], "unit": d.get("unit"), "value_unit": d.get("unit"), "rate_unit": None,
                    "goal_unit": None, "not_run": True, "sites": len(rows), "excluded_days": 0,
                    "portfolio": {"value": None, "rate": None, "marks": {}, **calc_status.rollup_says(rows)},
                    "site_marks": rows})
    return out


# ------------------------------------------------------------------ routes

def register(app) -> None:
    from baler import hisquery
    from baler.single.app import require, send_json

    def one(query, k, limit=200):
        v = query.get(k)
        if not v:
            return None
        if len(v) > 1:
            raise KpiError(f"{k} is given once")
        if len(v[0]) > limit:
            raise KpiError(f"{k} is at most {limit} characters")
        return v[0]

    def mine(claims, sites):
        """The sites a request covers, within a site-limited caller's (a site of theirs, by id or the end of
        its id, as _check_sites reads one); KpiNotFound for any other, as for one that doesn't exist."""
        from baler.single import access

        sc = access.scope(app, claims)
        if not access.limited(sc):
            return sites
        if not sites:
            return sc.site_refs
        out = []
        for s in sites:
            s = s.lstrip("@")
            got = [k for k in sc.site_refs if k == s] or [k for k in sc.site_refs if k.endswith((":" + s, "/" + s, "." + s))]
            if len(got) != 1:
                raise KpiNotFound(f"no site {s!r}")
            out.append(got[0])
        return out

    @app.route("GET", "/kpis")
    def get_kpis(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            unknown = sorted(set(query) - {"kpi", "range", "sites", "normalise", "units", "area_unit", "compare"})
            if unknown:
                raise KpiError(f"{', '.join(unknown)}: not something /kpis takes (kpi, range, sites, normalise, units, "
                               "area_unit, compare)")
            rng = one(query, "range") or "pastMonth"
            sites = mine(claims, [x for x in (one(query, "sites", 5000) or "").split(",") if x] or None)
            args = {"normalise": one(query, "normalise"), "units_arg": one(query, "units"),
                    "area_unit": one(query, "area_unit")}
            name = one(query, "kpi")
            if name is not None:
                send_json(h, 200, kpi(app, name, rng, sites, compare=one(query, "compare"), **args))
            else:
                if one(query, "compare"):
                    raise KpiError("compare is for one KPI: give kpi=<name>")
                send_json(h, 200, every(app, rng, sites, **args))
        except KpiNotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except (KpiError, hisquery.HisQueryError) as exc:
            send_json(h, 400, {"error": str(exc)})
        except (ValueError, OverflowError) as exc:  # a date out of what a calendar holds (year 1, year 9999)
            send_json(h, 400, {"error": f"the range can't be read: {exc}"})

    @app.route("GET", "/kpis/", "/kpis/peak")
    def get_peak(h, app, path, query, body):
        from baler.single import energy

        claims = require(h, app)
        if not claims:
            return
        try:
            unknown = sorted(set(query) - {"range", "sites"})
            if unknown:
                raise KpiError(f"{', '.join(unknown)}: not something /kpis/peak takes (range, sites)")
            rng = one(query, "range") or "pastMonth"
            sites = _check_sites(app, mine(claims, [x for x in (one(query, "sites", 5000) or "").split(",") if x] or None))
            send_json(h, 200, energy.coincident(app, rng, sites))
        except KpiNotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except (KpiError, hisquery.HisQueryError) as exc:
            send_json(h, 400, {"error": str(exc)})
        except (ValueError, OverflowError) as exc:  # a date out of what a calendar holds (year 1, year 9999)
            send_json(h, 400, {"error": f"the range can't be read: {exc}"})
        except energy.EnergyError as exc:
            send_json(h, exc.status, {"error": exc.args[0]})
