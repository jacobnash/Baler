"""
Did each building shut down over a closure, and what did it cost if it didn't (#561)?

    GET /energy/shutdown?from=&to=&sites=     each building over the days its own calendar has as closed (or a holiday)
                                              between two dates. Any role, for the sites they reach

Worked out from whole weekdays only (a weekend day is low whether or not anybody shut anything down):

    working   the median day's kWh of the working weekdays within NEAR_DAYS either side of the closure
    shut      the median day's kWh of the weekdays its calendar had closed in the LOOK_BACK days before; with fewer than
              MIN_DAYS of them, or when they were hardly lower than a working day, its weekend days near the closure
    actual    the mean day's kWh of the closure's weekdays

How far it went down is (working - actual) / (working - shut): "shut down" from DOWN, "partly" from PART, else "did not".
The extra energy is (actual - shut) x those days, and its cost is at the site's energy rate (savings.money). All of it is
an estimate: nothing is adjusted for the weather.

For a building that didn't fully shut down, the units whose run status was on for at least half of the closure's hours
with readings are named, and the findings that were happening for at least half of it. A unit that serves clinical
rooms, lab or collection spaces (health_safety.protected, #408) is never named, nor any finding on it: naming it
beside "did not shut down" and a cost is setback advice. How many were left out is said ("left_out").
"""

from __future__ import annotations

import datetime as dt
from statistics import median

import numpy as np

from baler import haystack_api as ha
from baler.single import access, energy, ranges, savings, site_calendar

LOOK_BACK, NEAR_DAYS, MIN_DAYS = 400, 28, 3
DOWN, PART = 0.75, 0.25
HARDLY = 0.85  # a level above this share of a working day is no shut-down level to judge by
SAYS = ("Estimates, not adjusted for the weather. Each building's weekdays in the closure are set between a working weekday near it and a "
        f"weekday of its earlier closures: at least {DOWN:.0%} of the way down is \"shut down\", at least {PART:.0%} is \"partly\". "
        "These two limits are Baler's own, not from a standard.")


def _level(daily: dict, days) -> tuple[float | None, int]:
    got = [daily[d] for d in days if d in daily]
    return (median(got) if got else None), len(got)


def judge(daily: dict[str, float], cal: dict[str, dict], first: str, last: str) -> dict:
    """The result for one building: `daily` its whole days' kWh, `cal` its calendar's days (site_calendar.days)."""
    if not cal:
        return {"result": "no calendar", "why": "no closed days or holidays are entered for this building"}
    shut_days = [d for d in cal if first <= d <= last]
    if not shut_days:
        return {"result": "not closed then", "why": "its calendar has no closed day between these dates"}
    kinds = {"closed"} if any(cal[d]["kind"] == "closed" for d in shut_days) else {"holiday"}
    week = lambda d: dt.date.fromisoformat(d).weekday() < 5
    here = sorted(d for d in shut_days if week(d) and d in daily)
    if not here:
        return {"result": "can't tell", "why": "no whole weekday of readings in the closure"}
    a, b = dt.date.fromisoformat(min(shut_days)), dt.date.fromisoformat(max(shut_days))
    near = [d for d in daily if d not in cal and (a - dt.timedelta(days=NEAR_DAYS)).isoformat() <= d <= (b + dt.timedelta(days=NEAR_DAYS)).isoformat()]
    working, n = _level(daily, [d for d in near if week(d)])
    if n < MIN_DAYS or not working:
        return {"result": "can't tell", "why": "too few working days with readings near the closure to compare with"}
    actual = sum(daily[d] for d in here) / len(here)
    out = {"days": len(here), "actual_day_kwh": round(actual, 1), "working_day_kwh": round(working, 1)}
    for says, ds in (("its earlier closures", [d for d in cal if d < a.isoformat() and cal[d]["kind"] in kinds and week(d)]),
                     ("its weekend days, having no earlier closure that went down to compare with", [d for d in near if not week(d)])):
        shut, n = _level(daily, ds)
        if n >= MIN_DAYS and shut <= HARDLY * working:
            break
    else:
        return {**out, "result": "can't tell", "why": "neither its earlier closures nor its weekends use much less than a working day"}
    down = (working - actual) / (working - shut)
    extra = max(0.0, (actual - shut) * len(here))
    return {**out, "result": "shut down" if down >= DOWN else "partly" if down >= PART else "did not", "down_pct": round(100 * down),
            "shut_day_kwh": round(shut, 1), "compared_with": says, "compared_days": n, "extra_kwh": round(extra, 1)}


def _kept_running(app, site: str, start: float, end: float) -> list[dict]:
    """The site's units whose own run status was on for at least half of the hours it has readings for."""
    import openhay as oh

    from baler.single import evidence, fault_dates, history
    from baler.single import findings as fx

    where, uri = fx._point_map(app), access.to_uri(site)
    # its own status point only: one that reads its air handler's fan would name every box the fan serves
    mine = {p: e for e, p in fault_dates.run_status(app).items() if where.get(p) == (e, uri)}
    prot = _protected(app)
    mine = {p: e for p, e in mine.items() if ha.uri_to_ref(e) not in prot}  # #408: never a clinical unit
    if not mine:
        return []
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(p)) for p in mine])
    names = {access.to_uri(r["id"].id): str(r.get("dis") or r["id"].id) for r in app.backend.read_filter("equip", None)}
    a, b, out = start * 1000, end * 1000, []
    for (p, e), rec in zip(mine.items(), recs):
        with app.pool.connection() as conn:
            ts, vals = history.read_arrays(conn, p, int(a - 86_400_000), int(b))  # a day before: what stood as it began
        ts = np.asarray(ts, float)
        if not len(ts) or rec is None:
            continue
        till = np.minimum(np.append(ts[1:], b), ts + evidence._hold(ts, rec))  # each reading stands until here
        held = np.clip(till - np.maximum(ts, a), 0, None) / 3_600_000
        word = np.array([fault_dates._off_word(v) for v in history._as_list(vals)], dtype=object)
        on, known = float(held[word == 1.0].sum()), float(held[word != None].sum())
        if known and on >= 0.5 * known:
            out.append({"dis": names.get(e, e), "hours_on": round(on, 1), "hours": round(known, 1)})
    return sorted(out, key=lambda x: (-x["hours_on"], x["dis"]))


def _protected(app) -> set[str]:
    """#408: the ids a closure never names (health_safety.protected, as the engine's check reads it)."""
    from baler.single import faults

    return faults._protected(app)


def left_out(app, site: str) -> dict | None:
    """#408: how many of a site's units a closure leaves out as serving clinical rooms, in words; None for none."""
    from baler.single import health_safety as hs

    prot = _protected(app)
    if not prot:
        return None
    ref = ha.uri_to_ref(access.to_uri(site))
    units = [r for r in app.backend.read_filter("equip", None) if str(getattr(r.get("siteRef"), "id", "")).lstrip("@") == ref]
    n = sum(1 for r in units if hs.covers(prot, None, r["id"], r.get("siteRef"), r.get("spaceRef")))
    if not n:
        return None
    return {"units": n, "says": f"{n} unit{'s' if n != 1 else ''} serving clinical rooms (or a lab or collection space) "
                                f"{'are' if n != 1 else 'is'} left out: never named here, nor {'their' if n != 1 else 'its'} "
                                "findings, as they are not to be shut down. The building's energy and cost include them."}


def _faults_through(app, site: str, start: float, end: float) -> list[dict]:
    """The findings that were happening for at least half of the closure; none on a unit serving clinical rooms, and
    none withheld (findings.withheld_gate, #408)."""
    from baler.single import findings as fx
    from baler.single import health_safety as hs

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT f.id, f.number, f.title, f.equip_dis, a.opened_at, a.cleared_at, f.kind, f.rule_id, f.subject, "
                            "f.site FROM findings f JOIN finding_occurrences o "
                            "ON o.finding_id = f.id JOIN alarms a ON a.id = o.alarm_id WHERE f.site = ? AND a.opened_at < ? AND "
                            "(a.cleared_at IS NULL OR a.cleared_at > ?) ORDER BY f.number, a.opened_at", (access.to_uri(site), end, start)).fetchall()
    gate, prot = fx.withheld_gate(app), _protected(app)
    rows = [r[:6] for r in rows if not gate(dict(zip(("kind", "rule_id", "subject", "site"), r[6:])))
            and not hs.covers(prot, ha.uri_to_ref(r[8]) if r[8] else None, None, ha.uri_to_ref(r[9]) if r[9] else None)]
    by: dict[int, dict] = {}
    for i, n, title, equip, opened, cleared in rows:
        f = by.setdefault(i, {"id": i, "number": n, "title": title, "equip_dis": equip, "seconds": 0.0, "to": start})
        x, y = max(opened, f["to"]), min(cleared or end, end)  # two of its points at once are counted once
        f["seconds"], f["to"] = f["seconds"] + max(0.0, y - x), max(f["to"], y)
    return [{k: v for k, v in f.items() if k not in ("seconds", "to")} for f in by.values() if f["seconds"] >= 0.5 * (end - start)]


def check(app, sites: list[str], first: dt.date, last: dt.date) -> list[dict]:
    names = {r["id"].id: str(r.get("dis") or r["id"].id) for r in app.backend.read_filter("site", None)}
    cals = {s: site_calendar.days(app, s) for s in sites}
    read = [s for s in sites if any(first.isoformat() <= d <= last.isoformat() for d in cals[s])]
    wide, here = {}, {}
    if read:
        a, b = first - dt.timedelta(days=LOOK_BACK), last + dt.timedelta(days=NEAR_DAYS)
        wide = {r["site"]: r for r in energy.summary(app, f"{a}..{b}", read)["sites"]}
        e = energy.summary(app, f"{first}..{last}", read)
        here = {r["site"]: r for r in e["sites"]}
    tariffs, out = energy.tariff_for_sites(app, sites), []
    for s in sites:
        x = wide.get(s) or {}
        daily = {d: v for d, v in (x.get("daily") or {}).items() if v is not None and d not in (x.get("partial_days") or {})}
        r = {"site": s, "dis": names.get(s, s), **judge(daily, cals[s], first.isoformat(), last.isoformat())}
        if "extra_kwh" in r:
            r["money"] = savings.money(tariffs[s], here.get(s) or {}, r["extra_kwh"], None)
            if x.get("doubtful"):
                r["caution"] = f"doubtful meter readings: {x['doubtful_reason']}"
        if r["result"] in ("partly", "did not"):
            days = sorted(d for d in cals[s] if first.isoformat() <= d <= last.isoformat())
            own = ranges.resolve(app, f"{days[0]}..{days[-1]}", [s])
            r["running"], r["findings"] = _kept_running(app, s, own["start"], own["end"]), _faults_through(app, s, own["start"], own["end"])
            r["left_out"] = left_out(app, s)  # #408: said, never silently
        out.append(r)
    order = ("did not", "partly", "can't tell", "shut down", "not closed then", "no calendar")
    return sorted(out, key=lambda r: (order.index(r["result"]), -r.get("extra_kwh", 0), r["dis"]))


def register(app) -> None:
    from baler.single.app import require, send_json
    from baler.single.compare import chosen

    @app.route("GET", "/energy/shutdown")
    def get_shutdown(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            sites = chosen(app, claims, query)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        a, b = (site_calendar._date((query.get(k) or [""])[0], k) for k in ("from", "to"))
        if b < a or (b - a).days + 1 > site_calendar.MAX_DAYS:
            raise ValueError(f"to is on or after from, and at most {site_calendar.MAX_DAYS} days in all")
        send_json(h, 200, {"from": a.isoformat(), "to": b.isoformat(), "says": SAYS, "sites": check(app, sites, a, b)})
