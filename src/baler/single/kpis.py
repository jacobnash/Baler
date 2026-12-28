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
  How a roll-up is declared, the further ones (weighted by area or by another KPI, ratio, min, max, none), the
  default when none is declared and a percentage's 0 to 100 bound are kpi_rollup's (#412). Every figure says how
  it was rolled up and over how many of its members (`rollup_text`, `members_counted`, `not_counted`).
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

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import calc_quality, kpi_rollup, units
from baler.single.kpi_rollup import OVER_TIME, ROLLUPS  # noqa: F401

DD = {"hdd": "HDD", "cdd": "CDD"}
SYSTEMS = {  # a quantity's unit in each display system; one not here (kWh, kW, %) is shown as stored
    "IP": {"temperature": "°F", "temperature differential": "Δ°F", "area": "ft²", "volumetric flow": "cfm",
           "volume": "gal", "length": "ft", "pressure": "inH₂O", "velocity": "ft/min", "mass": "lb",
           "energy per area": "kWh/ft²", "power per area": "W/ft²", "degree days": "°daysF"},
    "SI": {"temperature": "°C", "temperature differential": "Δ°C", "area": "m²", "volumetric flow": "L/s",
           "volume": "m³", "length": "m", "pressure": "kPa", "velocity": "m/s", "mass": "kg",
           "energy per area": "kWh/m²", "power per area": "W/m²", "degree days": "°daysC"},
}
# a KPI's degree-day base: the one its definition names (for every site, named in every label: HDD65°F), else
# each site's jurisdiction's (weather.DD_BASES by geoCountry; review round 2: 65 °F was used for every site). A
# site with no known jurisdiction, or one whose method isn't implemented (SE), is not judged, with why
from baler.single.weather import KIND_SAYS, dd_base_for, dd_not_judged
from baler.single.weather import kind as weather_kind

PER_SITE = None  # a base's value when each site takes its own jurisdiction's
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
    b = base or {"value": PER_SITE, "unit": "°F"}
    if b["value"] is PER_SITE:
        return f"{DD[n]}({b['unit']}, each site's base)"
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
            "dd_base": k.get("dd_base") or {"value": PER_SITE, "unit": "°F"}}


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


def membership(app) -> dict[str, list[dict]]:
    """The one set of every KPI's members (review 6 of 3e44df3, HIGH-1), {name: [record]}: each kpi point named so
    that an enabled calc's CURRENT version binds (calcs.outputs_state), and each one a script wrote with no calc.
    An output a version no longer binds (the second main meter a library upgrade dropped) keeps its history but is
    never a member: it is marked retired where it is shown. Every place a KPI is totalled, counted or listed reads
    this, and nothing else: the KPI page and every(), the KPI tiles (dashboards: KPI_MEMBERS), the KPI names the
    builder offers, the reports made from those."""
    from baler import haystack_api as ha
    from baler.single import calcs

    st = calcs.outputs_state(app)
    memo = getattr(app, "_kpi_membership", None)
    if memo is not None and memo[0] is st and memo[1] == app.store.generation:
        return memo[2]
    out: dict[str, list[dict]] = {}
    gone: dict[str, list[dict]] = {}
    both: dict[str, list[dict]] = {}
    for r in app.backend.read_filter("kpi and point", None):
        if not r.get("dis"):
            continue
        u = ha.ref_to_uri(r["id"].id)
        cid = calcs.calc_of(u)
        if u in (st.get("shared") or {}):  # a mixed history: no member, and every total says so (before anything
            name = (st.get("names") or {}).get(cid) if cid is not None else None  # else: nothing computes it now)
            both.setdefault(str(name or r["dis"]), []).append(r)
            continue
        if cid is not None and u not in st["bound"]:
            if u in st.get("deleted", {}):  # its calc deleted: no member, but a site it leaves is still said
                gone.setdefault(str(r["dis"]), []).append(r)
            continue  # retired: no calc computes it, so it isn't counted
        # a calc's output is its calc's KPI, by the calc: a renamed calc's points carry the old name until it next
        # computes (a switched-off one's for good), and that name may be another calc's by then (Baler#414)
        name = str((st.get("names") or {}).get(cid) or r["dis"]) if cid is not None else str(r["dis"])
        out.setdefault(name, []).append(r)  # a switched-off calc's outputs too (review 7, HIGH-A)
    if not st.get("fell_back"):  # one read with a noting unwritten (calcs.state) is never kept
        app._kpi_membership = (st, app.store.generation, out)
    app._kpi_deleted = gone
    app._kpi_shared = both
    return out


def shared_members(app, name: str) -> list[dict]:
    """The KPI's points more than one owner wrote (calcs.shared): not members, in no total; each site one of them
    has figures for over a range is named in the portfolio's left_out with why, never dropped silently."""
    membership(app)
    return list(getattr(app, "_kpi_shared", {}).get(name, []))


def deleted_members(app, name: str) -> list[dict]:
    """The KPI's points whose calc was deleted (calcs.outputs_state "deleted"): not members, but a site that had
    figures from them over a range is named in the portfolio's left_out ("calc deleted"), never dropped silently."""
    membership(app)
    return list(getattr(app, "_kpi_deleted", {}).get(name, []))


def names(app, scope=None) -> list[str]:
    """The KPIs there are (membership), those with a member in `scope` if one is given. One whose only points are
    shared (shared_members) is still one: it has no total, and says why, rather than vanishing from the list."""
    from baler import haystack_api as ha

    ms = membership(app)
    sh = getattr(app, "_kpi_shared", {})
    return sorted(n for n in {*ms, *sh}
                  if scope is None or any(scope.allows(ha.ref_to_uri(r["id"].id)) for r in ms.get(n, []) + sh.get(n, [])))


def members(app, name: str, recs: list[dict] | None = None) -> list[dict]:
    """Every member of the KPI `name` (membership), with its calc's current definition (a point a script wrote,
    with no calc, takes a summed, lower-is-better KPI's). `recs`: these points instead, read the same way."""
    from baler import haystack_api as ha
    from baler.single import calcs

    recs = membership(app).get(name, []) if recs is None else recs
    eqs = {}
    defs: dict[int, dict] = {}
    saved: dict[int, dict | None] = {}  # as saved, before what is read here changes in its copy
    out = []
    for r in recs:
        cid = _num(r.get("calcId"))
        # this install's calc only on its own output: a point pulled from another server carries that server's id
        cid = int(cid) if cid is not None and calcs.calc_of(ha.ref_to_uri(r["id"].id)) == int(cid) else None
        if cid is not None and cid not in defs:
            c = calcs.get(app, cid)
            defs[cid] = (c or {}).get("definition") or {**DEFAULT_DEF, "name": name}
            saved[cid] = (c or {}).get("definition")
        d = defs.get(cid) if cid is not None else {**DEFAULT_DEF, "name": name, "unit": r.get("unit")}
        site, equip = _ref(r.get("siteRef")), _ref(r.get("equipRef"))
        if site is None and equip is not None:  # an equip's KPI: its site from the equip
            if equip not in eqs:
                e = (app.backend.read_filter(f"id=={_hq.ref(equip)}", 1) or [None])[0]
                eqs[equip] = _ref(e.get("siteRef")) if e is not None else None
            site = eqs[equip]
        unit = kpi_rollup.unit_name(r.get("unit") if isinstance(r.get("unit"), str) else d.get("unit"))
        why = kpi_rollup.decide("sum", unit)[1]  # the one decision (#412)
        nt = calcs.untrusted(d) if cid is not None and "sum_refused" not in d else None
        if nt:  # its saved definition fails the never-sum check: not run, its stored figures not trusted
            d = defs[cid] = {**d, "sum_refused": nt}
        if cid is not None and why and "sum_refused" not in d:
            # a calc saved before the never-sum check whose own figures add up what doesn't add (a fold or an
            # expression summing a %, °F, ...): each day's figure means nothing, so it is refused, saying why
            try:
                calcs.no_sum({**d, "kpi": {**(d.get("kpi") or {}), "rollup": "mean"}}, unit)
            except calcs.CalcError as exc:
                d = defs[cid] = {**d, "sum_refused": f"{calcs.NOT_TRUSTED} ({exc})"}
        out.append({"uri": ha.ref_to_uri(r["id"].id), "calc": cid, "def": d, "saved": saved.get(cid), "site": site,
                    "equip": equip,
                    "unit": unit,
                    "target": ha.ref_to_uri(equip or site) if (equip or site) else None})
    # the roll-up and the bound each is read by, from the KPI's one effective unit (kpi_rollup.resolve_members,
    # #412): a sum of what doesn't add up (a %, a temperature, kW: saved before the check, or written by a script) is
    # averaged, and one not declared is flagged; rollup_note says which, the one wording every surface shows
    # (acceptance run 2: "Zone comfort 4335.4 %")
    return _one_definition(name, kpi_rollup.resolve_members(out))


def _one_definition(name: str, ms: list[dict]) -> list[dict]:
    """Two definitions of one name at one site are never one figure (#446): that site's members are refused, with
    the reason. Calcs that share the name, the expression and the level (a job's kpi() makes one per equip) are one
    definition, as long as no site or equip is computed twice."""
    by: dict = {}
    for m in ms:
        by.setdefault(m["site"], []).append(m)
    for sm in by.values():
        calc_ids = {m["calc"] for m in sm}
        made = {(m["calc"] and m["def"].get("expr"), m["equip"] is None) for m in sm}
        if len(calc_ids) < 2 or (len(made) == 1 and len({m["target"] for m in sm}) == len(sm)):
            continue
        who = [f"calc {c}" for c in sorted(c for c in calc_ids if c is not None)] + ["a script"] * (None in calc_ids)
        for m in sm:
            m["def"]["kpi"]["refused"] = (f"More than one KPI here is named {name!r} ({', '.join(who)}), and their "
                                          "figures are not added together, so no figure is shown. Rename or delete "
                                          "all but one.")
    return ms


def script_clash(app, name: str, owner: str) -> str | None:
    """Why a script can't write the KPI `name` for the record `owner` (a URI): a calc computes it there (#446)."""
    from baler import haystack_api as ha
    from baler.single import calcs

    for r in membership(app).get(name, []):
        u = ha.ref_to_uri(r["id"].id)
        cid = calcs.calc_of(u)
        if cid is not None and owner in calcs.point_owners(app, u):
            return f"calc {cid} already computes a KPI named {name!r} here: write this one under another name"
    return None


def point_bounds(app) -> dict[str, tuple[str, str]]:
    """{a KPI point's uri: (how its KPI is bounded: "refuse", the KPI's name)} for every member of a
    percentage KPI that is bounded (kpi_rollup.rule), so what reads KPI points without the KPI views (a chart, table
    or function tile: script.Console) applies the same bound. Kept with the membership it was made from."""
    ms = membership(app)
    memo = getattr(app, "_kpi_bounds", None)
    if memo is not None and memo[0] is ms:
        return memo[1]
    out = {}
    for n in ms:
        for m in members(app, n):
            b = kpi_rollup.bound(m["def"])
            if b:
                out[m["uri"]] = (b, n)
    app._kpi_bounds = (ms, out)
    return out


def bounded_record(app, rec: dict) -> dict:
    """A KPI point's record as a tile may show it (bounded_read, for its current value): a curVal outside 0 to 100
    that its KPI's bound refuses is taken off and the record marked notTrusted with the reason. Any other record as
    it is."""
    from baler import haystack_api as ha

    b = point_bounds(app).get(ha.ref_to_uri(rec["id"].id)) if rec.get("point") is not None else None
    v = _num(rec.get("curVal")) if b else None
    if v is None or not kpi_rollup.outside(v):
        return rec
    out = {k: x for k, x in rec.items() if k != "curVal"}
    out.setdefault("notTrusted", kpi_rollup.not_trusted(f"a figure of {b[1]}", v))
    return out


def bounded_read(app, uri: str, vals, refused: float | None = None):
    """(a KPI point's values as a tile may show them, {mark: why} or None): a figure outside 0 to 100 of a KPI
    whose bound refuses it is not a figure (NaN, or `refused`: a chart tile asks for inf, to tell it from no
    data), not trusted, with the reason. Any other point, and values in range, as they are."""
    import numpy as np

    b = point_bounds(app).get(uri)
    if not b or not isinstance(vals, np.ndarray) or vals.dtype.kind != "f" or not len(vals):
        return vals, None
    bad = (vals < -kpi_rollup.TOL) | (vals > 100 + kpi_rollup.TOL)
    if not bad.any():
        return vals, None
    worst = float(vals[bad][np.argmax(np.abs(vals[bad] - 50))])
    vals = vals.copy()
    vals[bad] = np.nan if refused is None else refused
    return vals, {"notTrusted": kpi_rollup.not_trusted(f"a figure of {b[1]}", worst)}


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
    out = {"values": {}, "excluded": {}, "prorated": 0, "partial_included": 0, "partial": set(), "off_day": 0}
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
            # a KPI is one value a site-local day, stamped at the day's start: a script's value stamped elsewhere is
            # no day's figure. Counted, so the page says so and never reads "no whole day yet" over stored values
            out["off_day"] += v is not None and m["calc"] is None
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
    if how in ("min", "max"):
        return min(vals) if how == "min" else max(vals)
    return sum(vals) / len(vals)  # mean, and latest across members (each one's latest)


def _across(rollup: str) -> str:
    """How a site's members fold on one day (weighted and ratio are pooled apart, kpi_rollup.pooled)."""
    return "mean" if rollup in ("area_mean", "latest", "weighted", "ratio", "none") else rollup


def _weights(app, conn, k: dict, site: str | None, days, now_ms: int) -> dict | None:
    """{target: {day: weight}} from the KPI this one is weighted by (or the ratio's denominator), at one site."""
    name = kpi_rollup.weight_kpi(k)
    if not name:
        return None
    return {m["target"]: member_days(conn, m, days, now_ms)["values"] for m in members(app, name) if m["site"] == site}


def _dis(app, m: dict) -> str:
    r = (app.backend.read_filter(f"id=={_hq.ref(m['equip'] or m['site'])}", 1) or [{}])[0]
    return str(r.get("dis") or m["equip"] or m["site"])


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
           "goal": None, "off_day": 0}

    def site_unit(u):
        cur = {m["unit"] for m in ms if _currency(m["unit"])}
        if _currency(u) and len(cur) == 1 and not (u is view.num_unit and view.explicit):
            return next(iter(cur))  # a site's money stays in its own currency
        return u
    num_unit, home_num = site_unit(view.num_unit), site_unit(homev.num_unit)
    wts = _weights(app, conn, k, ms[0]["site"], days, now_ms)
    members = []  # (member, its days, (scale, offset) to the view, to the KPI's own unit or None)
    for m in ms:
        if m["def"].get("sum_refused"):  # its own daily figures sum what doesn't add: left out, and why
            row["refused"].append({"point": m["uri"], "unit": m["unit"], "reason": m["def"]["sum_refused"]})
            continue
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
        row["off_day"] += got["off_day"]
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
        across = _across(rollup)
        by_view = {day: _fold(vs, across, better) for day, vs in in_view.items()}
        by_home = {day: _fold(vs, across, better) for day, vs in in_home.items()}
    by_w = None
    unweighed: dict[str, list[str]] = {}  # why a day has no figure for want of a weight -> the days (kpi_rollup.weigh)
    if wts is not None:  # pooled: each member's day weighed by the other KPI's figure for it (a ratio of totals)
        by_w, wname = {}, kpi_rollup.weight_kpi(k)
        for day in sorted(by_view):
            # a member with no weight that day, or a zero one, contributes nothing and the day still counts
            ps = [(got["values"][day], (wts.get(m["target"]) or {}).get(day), fv, fh)
                  for m, got, fv, fh in members if day in got["values"]]
            v, tw, wwhy = kpi_rollup.weigh([(v * f[0] + f[1], w) for v, w, f, _fh in ps], wname)
            if wwhy:  # every weight zero or missing, or one negative: no figure that day, for its own reason
                unweighed.setdefault(wwhy, []).append(day)
                del by_view[day]
                by_home.pop(day, None)
                continue
            by_view[day], by_w[day] = v, tw
            if day in by_home:
                by_home[day] = kpi_rollup.weigh([(v * f[0] + f[1], w) for v, w, _fv, f in ps if f is not None], wname)[0]
    row["unweighed"] = unweighed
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
                base = v.dd_base
                if base["value"] is PER_SITE:  # the site's jurisdiction's base, in the view's unit
                    c = (site_rec or {}).get("geoCountry")
                    got = dd_base_for(c, base["unit"])
                    if got is None:
                        return None, None, None, None, f"not judged: {dd_not_judged(c, base['unit'])}"
                    base = {"value": got, "unit": base["unit"]}
                dd = degree_days(conn, w[0], w[1], days, base, n)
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
        elif over == "weighted":
            val = kpi_rollup.pooled([(dvals[x], by_w[x]) for x in sorted(dvals)])
        else:
            val = _fold(xs, over, better)
        val = val / den
        rate = val / len(xs) if _per_day(d, v.norm) else val
        return val, rate, den, _unit_text(v.num_unit, v.norm, v.area_unit, d, False, v.dd_base), None

    val, rate, den, utext, why = figure(view, by_view, [x[0] for x in last_view])
    if val is None and unweighed:  # no day could be weighed: the real reason, not "no days counted"
        why = "; ".join(f"{len(x)} day{'' if len(x) == 1 else 's'} left out: {w}" for w, x in unweighed.items())
    row.update(value=_r(val), rate=_r(rate),
               unit=utext or _unit_text(num_unit, view.norm, view.area_unit, d, False, view.dd_base),
               rate_unit=_unit_text(num_unit, view.norm, view.area_unit, d, _per_day(d, view.norm), view.dd_base),
               not_shown=why, _num=None if val is None else val * den, _den=den, _days=row["days_counted"],
               # the page's own figure for each counted day, [day, figure] in order: what a KPI tile folds its own
               # way (#412). Only where each day has one (not divided by something summed over the range)
               _daily=None if val is None or view.norm else [[x, by_view[x]] for x in sorted(by_view)])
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
    # how many members the figure covers, and a figure that can't stand (#412)
    row["members"], row["weight"] = len(ms), _r(sum(by_w.values())) if by_w else None
    out_ = [(m, got) for m, got, _fv, _fh in members if not any(x in by_view for x in got["values"])]
    row["members_counted"] = len(members) - len(out_)
    row["not_counted"] = [{"point": m["uri"], "reason": "none of its days counted" if got["values"] or got["excluded"]
                           else "no figure in this range"} for m, got in out_]
    why, b = None, kpi_rollup.bound(d)
    if k.get("refused"):  # no figure can be made (a roll-up that isn't one, no weight, no one unit): said, not raised
        why = row["no_figure"] = k["refused"]
    elif row["off_day"]:
        # a script's values not stamped at the start of a site's day are no day's figure: a figure made of the
        # rest would be wrong (hourly kWh: one hour a day counted), so the site has none (#412 review, H1)
        why = row["no_figure"] = kpi_rollup.off_day(row["off_day"])
    elif rollup == "none" and len(ms) > 1:  # no figure, said as such: never "good" (#412 review, M3)
        why = row["no_figure"] = kpi_rollup.NOT_ROLLED.format(what=kpi_rollup.noun(d, 1))
    elif b:
        bad = next(((m, x, got["values"][x]) for m, got, _fv, _fh in members for x in sorted(got["values"])
                    if x in by_view and kpi_rollup.outside(got["values"][x])), None)
        off = bad[2] if bad else val if not view.norm and kpi_rollup.outside(val) else None
        if off is not None:
            # one member's day out of range: the roll-up that holds it is wrong, even where it lands in range
            why = (kpi_rollup.not_trusted(f"{_dis(app, bad[0])} on {bad[1]}", bad[2]) if bad
                   else kpi_rollup.not_trusted("the site's figure", val))
            if k.get("bound_from") != "calc" and val is not None and not view.norm:
                # nobody chose this bound on this calc (a % from before the bound, the library's, relative
                # humidity): the last version showed a figure here, so the page says so, never just a dash; the
                # number itself is not repeated (a figure that can't be trusted is never shown)
                row["was_shown"] = True
                why = f"{kpi_rollup.was_shown()}: {why.removeprefix('not trusted: ')}"
            row["not_trusted"] = why
    if why:
        row.update(value=None, rate=None, not_shown=why, status=None, status_reason=why, _daily=None)
        if row.get("goal"):  # nothing is judged against the goal: no figure stands
            row["goal"] = {**row["goal"], "judged": None}
    row["rollup_text"] = kpi_rollup.site_text(d, row)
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
    base = (d.get("kpi") or {}).get("dd_base")
    want = "°F" if system == "IP" else "°C"
    base = ({"value": round(float(units.convert(base["value"], base["unit"], want)), 2), "unit": want} if base
            else {"value": PER_SITE, "unit": want})
    return _View(norm, num, au, base, explicit=bool(units_arg) and units_arg not in SYSTEMS), system


def kpi(app, name: str, rng: str = "pastMonth", sites: list[str] | None = None, normalise=None,
        units_arg: str | None = None, area_unit: str | None = None, compare: str | None = None,
        now: datetime | None = None, daily: bool = False) -> dict:
    """One KPI over a range: each site's figures, ranked, and the portfolio's roll-up. `daily`: each site also
    carries `daily`, [day, figure] for each counted day in order (None where it has no figure, or the view divides
    by something), the figures a KPI tile folds its own way (dashboards._kpi_marks)."""
    t0 = time.perf_counter()
    if compare not in (None, "", *COMPARE):
        raise KpiError(f"compare is {' or '.join(COMPARE)}")
    sites = _check_sites(app, sites)
    ms = members(app, name)
    sh = members(app, name, shared_members(app, name))  # in no total; with no member, they still say what the KPI is
    if not ms and not sh:
        raise KpiNotFound(f"no KPI named {name!r}")
    rollups = {(m["def"].get("kpi") or {}).get("rollup", "sum") for m in ms or sh}
    betters = {(m["def"].get("kpi") or {}).get("better", "lower") for m in ms or sh}
    if len(rollups) > 1 or len(betters) > 1:
        raise KpiError(kpi_rollup.differ_text(name, ms or sh))
    # a site refused for itself (_one_definition) doesn't speak for the KPI
    d = next((m["def"] for m in ms if not (m["def"].get("kpi") or {}).get("refused")), (ms or sh)[0]["def"])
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
    dropped = _dropped_by_deletion(app, name, rng, sites, set(by_site), now, now_ms, recs)
    dropped += _shared_left_out(app, sh, rng, sites, now, now_ms, recs)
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
    _doubtful_energy(app, rows, rng, view, now)
    _marks(app, rows, by_site, spans, now_ms)
    port = portfolio(rows, d, view, recs, dropped)
    # how many of a site's points are left out of its figure (a mixed history): a site with one isn't fully covered
    for x in rows:
        x["points_left_out"] = sum(1 for e in dropped if e.get("point") and e["site"] == x["site"])
    port["points_left_out"] = len({e["point"] for e in dropped if e.get("point")})
    # a member written under two names by the server before Baler#414 (calcs.caution): counted, with the caution;
    # a member computed without a mixed point its filter or `all` matched: counted, saying which (Baler#414)
    from baler import haystack_api as ha
    from baler.single import calcs

    ost = calcs.outputs_state(app)
    sus, wo = ost.get("suspected") or {}, ost.get("without") or {}
    port["cautions"], port["without"] = [], []
    for x in rows:
        sm = by_site.get(x["site"]) or []
        x["cautions"] = [sus[m["uri"]] for m in sm if m["uri"] in sus]
        kind = weather_kind(recs.get(x["site"]), (weather.get(x["site"]) or (None,))[0]) if any(n in DD for n in view.norm) else None
        if kind and x["value"] is not None:  # a figure per degree day says when its weather isn't measured (#536)
            x["cautions"].append(f"its degree days are from {KIND_SAYS[kind]}")
            port["cautions"].append({"site": x["site"], "dis": x["dis"], "point": weather[x["site"]][0], "caution": x["cautions"][-1]})
        x["without"] = [f"computed without {w}" for m in sm for w in wo.get(m["uri"], [])]
        port["cautions"] += [{"site": x["site"], "dis": x["dis"], "point": ha.uri_to_ref(m["uri"]), "caution": sus[m["uri"]]}
                             for m in sm if m["uri"] in sus]
        port["without"] += [{"site": x["site"], "dis": x["dis"], "point": ha.uri_to_ref(m["uri"]),
                             "left_out": wo[m["uri"]]} for m in sm if m["uri"] in wo]
    for x in rows:
        for k in ("_num", "_den", "_days"):
            x.pop(k, None)
        days_ = x.pop("_daily", None)
        if daily:
            x["daily"] = days_
    return {"kpi": name, "range": rng, "rollup": next(iter(rollups)), "better": better, "over_time": OVER_TIME[next(iter(rollups))],
            "rollup_note": next((m["def"]["kpi"]["rollup_note"] for m in ms if (m["def"].get("kpi") or {}).get("rollup_note")), None),
            # the routine note (nothing made differently from what was saved): a page says it once, with a count
            "rollup_routine": not any((m["def"].get("kpi") or {}).get("rollup_note")
                                      and not (m["def"].get("kpi") or {}).get("rollup_routine") for m in ms)
            and any((m["def"].get("kpi") or {}).get("rollup_routine") for m in ms),
            "bound": kpi_rollup.bound(d), "weight": (d.get("kpi") or {}).get("weight"),
            "partial_rule": sorted({calc_quality.settings(m["def"])["partial"] for m in ms}),
            "normalise": view.norm, "units": system, "unit": view.num_unit, "area_unit": view.area_unit,
            "dd_base": (None if not any(n in DD for n in view.norm) else
                        f"each site's jurisdiction's, in {view.dd_base['unit']}" if view.dd_base["value"] is PER_SITE
                        else f"{view.dd_base['value']:g} {view.dd_base['unit']}"),
            "value_unit": _unit_text(view.num_unit, view.norm, view.area_unit, d, False, view.dd_base),
            "rate_unit": _unit_text(view.num_unit, view.norm, view.area_unit, d, _per_day(d, view.norm), view.dd_base),
            "goal_unit": home_unit(d) if "goal" in (d.get("params") or {}) else None,
            "sites": rows, "portfolio": port, "library": _library(app, ms),
            "read_ms": round((time.perf_counter() - t0) * 1000, 1)}


def _dropped_by_deletion(app, name: str, rng: str, sites, have: set, now, now_ms: int, recs: dict) -> list[dict]:
    """Sites in scope whose figures for the range came from a deleted calc's points (deleted_members) and that
    have no member left: each named in left_out, "calc deleted", so the page never reads "all computed" over them
    (review 7, HIGH-A). A site that still has a member keeps its row; that member's figures stand for it."""
    from baler.single import history

    by: dict[str, list[str]] = {}
    for r in deleted_members(app, name):
        sid = _ref(r.get("siteRef"))
        if sid and sid not in have and (sites is None or sid in sites):
            by.setdefault(sid, []).append(ha_uri(r))
    if not by:
        return []
    spans = _spans(app, rng, sorted(by), now, recs)
    out = []
    with app.pool.connection() as conn:
        for sid, us in sorted(by.items()):
            days = _local_days(spans[sid]["first"], spans[sid]["last"], spans[sid]["tz"], now_ms)
            if days and any(len(history.read_arrays(conn, u, days[0][1], days[-1][2])[0]) for u in us):
                out.append({"site": sid, "dis": str((recs.get(sid) or {}).get("dis") or sid),
                            "reason": "calc deleted: its figures for this site are no longer counted"})
    return out


def _shared_left_out(app, sh: list[dict], rng: str, sites, now, now_ms: int, recs: dict) -> list[dict]:
    """The sites in scope of the KPI's shared points (`sh`: shared_members, as members reads them) that have
    figures in the range: each named in left_out with the point, its owners and why (calcs.shared's `says`).
    `point` is the point left out: a site may still have a figure of its own from another member, and then it
    stays computed (calc_status.rollup_says tells the two apart)."""
    from baler import haystack_api as ha
    from baler.single import calcs, history

    info = calcs.shared(app)  # its writers as noted: a record gone since has no site to name, the rest still do
    rec = calcs.state(app)["recomputing"]  # a target computing again: its values went, so it is said whatever the range
    by: dict[str, list[str]] = {}
    eqs: dict[str, str | None] = {}
    for m in sh:
        mine = (info.get(m["uri"]) or {}).get("owners") or ([rec[m["uri"]]["target"]] if m["uri"] in rec else [])
        for o in mine:
            sid = ha.uri_to_ref(o)
            if sid not in recs:  # an equip's: its site, as members() has it
                if sid not in eqs:
                    e = (app.backend.read_filter(f"id=={_hq.ref(sid)}", 1) or [None])[0]
                    eqs[sid] = _ref(e.get("siteRef")) if e is not None else None
                sid = eqs[sid]
            if sid in recs and (sites is None or sid in sites) and m["uri"] not in by.setdefault(sid, []):
                by[sid].append(m["uri"])
    spans = _spans(app, rng, sorted(by), now, recs)
    out = []
    with app.pool.connection() as conn:
        for sid, us in sorted(by.items()):
            days = _local_days(spans[sid]["first"], spans[sid]["last"], spans[sid]["tz"], now_ms)
            out += [{"site": sid, "dis": str((recs.get(sid) or {}).get("dis") or sid),
                     "reason": calcs.shared_says(app, u), "point": ha.uri_to_ref(u)}  # in the caller's words
                    for u in us if u in rec or days and len(history.read_arrays(conn, u, days[0][1], days[-1][2])[0])]
    return out


def ha_uri(r: dict) -> str:
    from baler import haystack_api as ha

    return ha.ref_to_uri(r["id"].id)


def _library(app, ms: list[dict]) -> list[dict]:
    """The KPI's calcs installed from the library that differ from the current template (calc_library.matches):
    edited by their owner, so left as they are by the upgrade, and said."""
    from baler.single import calc_library

    out, seen = [], set()
    for m in ms:
        if m["calc"] is None or m["calc"] in seen:
            continue
        seen.add(m["calc"])
        got = calc_library.matches({"id": m["calc"], "definition": m["saved"]}, app) if m.get("saved") else None
        if got and got["differs"]:
            out.append({"calc": m["calc"], **got})
    return out


def _doubtful_energy(app, rows: list[dict], rng: str, view, now) -> None:
    """An energy KPI at a site whose metered energy the Energy view flags doubtful over the same range carries
    that flag (row["doubtful"]), so its data reads uncertain, never "good" beside a "doubtful" (acceptance run
    3). Other KPIs are not touched. If the check can't run, the KPI says so rather than reading good."""
    if units.dimension(view.num_unit) != "energy" or not rows:
        return
    from baler.single import energy

    # checked over the days the KPI counts: a site whose day in progress is left out is checked up to that day,
    # so doubt confined to today doesn't mark a figure that leaves today out (review of 65a6f5f, M2)
    groups: dict = {}
    for x in rows:
        busy = set((x.get("excluded") or {}).get("in progress") or [])
        if not busy:
            groups.setdefault(None, []).append(x)
            continue
        days = [dd for dd in _all_days(x["first"], x["last"], x["tz"]) if dd[0] not in busy]
        if days:  # none: nothing counted, nothing to doubt
            groups.setdefault((days[0][1] / 1000, days[-1][2] / 1000), []).append(x)
    for window, xs in groups.items():
        try:  # energy.summary is memoised: the KPIs over one range, and the tiles after them, share a run
            e = energy.summary(app, rng, [x["site"] for x in xs], *(window or ()))
        except Exception as exc:  # noqa: BLE001 - the KPI still shows; its data can't be called good
            for x in xs:
                x["doubtful"] = f"the energy data check couldn't run ({type(exc).__name__})"
            continue
        bad = {r["site"]: r.get("doubtful_reason") or "doubtful" for r in e.get("sites") or [] if r.get("doubtful")}
        for x in xs:
            if x["site"] in bad:
                x["doubtful"] = bad[x["site"]]


def _marks(app, rows: list[dict], by_site: dict, spans: dict, now_ms: int) -> None:
    """Each site's data status and goal result (calc_status.kpi_status) from its figures and the health of the
    calcs that feed it, and where its Explain opens: the site's last whole day in the range. A site whose data
    failed or is waiting has no goal result: its `status` is cleared too, and `status_reason` says why."""
    from baler.single import calc_status, calcs, history
    from baler.single.findings import site_tz

    tz = site_tz(app, None)
    with app.pool.connection() as conn:
        for x in rows:
            sm = [m for m in by_site.get(x["site"], []) if m["calc"] is not None]
            states = [(m["def"].get("name") or f"calc {m['calc']}", calc_status.state(conn, m["calc"], [m["target"]], tz))
                      for m in sm]
            # a switched-off calc's figures count for the days it computed; once its newest is past the freshness
            # budget at the range's end (calcs.stale, the one budget), the site is "switched off (stale)": its
            # figure is shown, never totalled as current (review 7, HIGH-A)
            sp = spans[x["site"]]
            all_days = _local_days(sp["first"], sp["last"], sp["tz"], now_ms)
            cut = min(all_days[-1][2], now_ms) if all_days else now_ms
            for m, (n, st) in zip(sm, states):
                if st["state"] != "off":
                    continue
                got = history.value_before(conn, m["uri"], cut)
                last = got[0] if got else None
                if calcs.stale(last, calcs.INTERVALS.get(m["def"].get("interval") or "1day"), cut):
                    day = datetime.fromtimestamp(last / 1000, ZoneInfo(sp["tz"] or "UTC")).date().isoformat() \
                        if last else None
                    x["switched_off_stale"] = (f"calc switched off (stale): {n}, last computed {day}" if day else
                                               f"calc switched off (stale): {n}, nothing computed in range")
                    x["switched_off_days"] = [dd[0] for dd in all_days if (last is None or dd[1] > last)
                                              and dd[2] <= now_ms]
            x.update(calc_status.kpi_status(x, states))
            if x["data_status"] in ("failed", "waiting") and x.get("status"):
                x["status"], x["status_reason"] = None, f"not judged: {x['data_status']}"
            nc = x.get("not_counted")
            if x.get("not_trusted") or x.get("no_figure"):  # a percentage out of 0 to 100, or a roll-up that can't be made (#412): no figure, and why
                x.update(data_status="failed", data_says=x.get("not_trusted") or x["no_figure"], goal_result=None,
                         goal_says="not judged: there is no trustworthy figure")
            elif nc and x["data_status"] in ("good", "uncertain"):  # a member with no figure is said, not dropped
                says = (f"{len(nc)} of {x['members']} {kpi_rollup.noun(by_site[x['site']][0]['def'], x['members'])} "
                        f"not counted: {nc[0]['reason']}")
                x.update(data_status="uncertain",
                         data_says=says if x["data_status"] == "good" else f"{x['data_says']}; {says}")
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


def counted(r: dict) -> bool:
    """Whether a site's figure goes into a total (the KPI page's, every()'s, a KPI tile's): it has one, and it isn't
    a switched-off calc's past its freshness budget ("switched off (stale)": shown, never totalled as current)."""
    return r.get("value") is not None and not r.get("switched_off_stale")


def portfolio(rows: list[dict], d: dict, view: _View, recs: dict, dropped: list[dict] | None = None) -> dict:
    """The sites folded to one figure by the KPI's rollup. Currencies are never added: a KPI whose members are in
    several is totalled per currency. `dropped`: sites with no row whose figures went with a deleted calc."""
    k = d.get("kpi") or {}
    rollup, better = k.get("rollup", "sum"), k.get("better", "lower")
    got = [r for r in rows if counted(r)]
    out = {"value": None, "rate": None, "sites": len(got), "left_out": list(dropped or []),
           "excluded_days": sum(r["excluded_days"] for r in rows),
           "days_counted": sum(r["days_counted"] for r in rows), "marks": {}}
    from baler.single import calc_status

    for r in rows:
        if r["value"] is None:
            out["left_out"].append({"site": r["site"], "dis": r["dis"], "reason": r.get("not_shown") or "no value"})
        elif not counted(r):
            out["left_out"].append({"site": r["site"], "dis": r["dis"], "reason": r["switched_off_stale"]})
        if r.get("status"):
            out["marks"][r["status"]] = out["marks"].get(r["status"], 0) + 1
        elif r.get("goal") is not None or r.get("status_reason"):
            out["marks"]["not judged"] = out["marks"].get("not judged", 0) + 1
    out.update(calc_status.rollup_says(rows, out["left_out"]))  # the sites on both axes, in a sentence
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
    if left:
        out["left_out"] += left
        out.update(calc_status.rollup_says(rows, out["left_out"]))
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
    # how it was rolled up, in words made from the roll-up used; a percentage out of 0 to 100 is no figure (#412)
    n = len(got) - len(left)
    out["rollup_text"] = kpi_rollup.portfolio_text(d, rows, n)
    b = kpi_rollup.bound(d)
    out["bounded"] = b == "refuse"
    off = next((v for v in (val, rate) if kpi_rollup.outside(v)), None) if b and not view.norm else None
    if k.get("refused"):
        out["not_shown"] = k["refused"]
    elif off is not None:
        why = kpi_rollup.not_trusted("the portfolio's figure", val)
        if k.get("bound_from") != "calc":
            out["was_shown"] = True
            why = f"{kpi_rollup.was_shown()}: {why.removeprefix('not trusted: ')}"
        out["not_trusted"] = out["not_shown"] = why
        out.update(value=None, rate=None, status=None, status_reason=why, rollup_text=f"{why}. {out['rollup_text']}")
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
    if rollup == "none":  # not rolled up: one site's figure is its own, several have no combined one
        return (got[0]["value"], got[0]["rate"], left) if len(got) == 1 else (None, None, left)
    if rollup in ("min", "max"):
        pick = min if rollup == "min" else max
        return pick(r["value"] for r in got), pick(r["rate"] for r in got), left
    if rollup in ("weighted", "ratio"):  # by the other KPI's total at each site: the ratio of totals
        return (kpi_rollup.pooled([(r["value"], r["weight"]) for r in got]),
                kpi_rollup.pooled([(r["rate"], r["weight"]) for r in got]), left)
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
        out.append({key: k[key] for key in ("kpi", "rollup", "rollup_note", "rollup_routine", "bound", "better",
                                            "normalise", "unit", "value_unit", "rate_unit", "goal_unit", "portfolio",
                                            "library")}
                   | {"sites": len(k["sites"]), "excluded_days": k["portfolio"]["excluded_days"],
                      "site_marks": [{x2: r.get(x2) for x2 in ("site", "dis", "value", "data_status", "data_says",
                                                               "goal_result", "goal_says", "explain", "not_shown")}
                                     for r in k["sites"]]})
    out += _not_run(app, rng, sites, {x["kpi"] for x in out})
    return {"range": rng, "kpis": out, "read_ms": round((time.perf_counter() - t0) * 1000, 1)}


def _not_run(app, rng: str, sites: list[str] | None, listed: set[str]) -> list[dict]:
    """KPI calcs with nothing computed yet (no KPI point is made before a first pass): each site they apply to,
    waiting (or failed, if the calc is), each one click from Explain over its last whole day in the range."""
    from baler import haystack_api as ha
    from baler.single import calc_status, calcs
    from baler.single.findings import site_tz

    tz = site_tz(app, None)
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
                e = (app.backend.read_filter(f"id=={_hq.ref(site)}", 1) or [None])[0]
                site = _ref(e.get("siteRef")) if e is not None else None
            if site in recs and (sites is None or site in sites):
                by.setdefault(site, []).append(t["target"])
        rows = []
        for site, targets in by.items():
            b = {"target": targets[0]}
            with app.pool.connection() as conn:
                st = calc_status.state(conn, cid, targets, tz)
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
                    "normalise": [], "unit": kpi_rollup.unit_name(d.get("unit")),
                    "value_unit": kpi_rollup.unit_name(d.get("unit")), "rate_unit": None,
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
        if not sc.site_refs:  # no site: nothing, as access.narrow_sites (an empty list reads as every site below)
            raise KpiNotFound("no such site")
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
