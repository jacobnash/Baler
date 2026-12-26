"""
Starter rules for single-node Baler: the faults most sites look for first,
written as ordinary rules (a Haystack filter plus Python, see alarms.py), so
they can be read, copied and changed like any other. SkySpark's equivalents
are its hvac rule helpers and the rules each integrator brings. Compose
Baler's fault detector has four of these as rule types (range, stuck,
stale; hunting in commissioning). Here every one is just code.

Limits are in the units most US sites trend (°F, inH2O); a site in °C edits
the numbers. Each rule looks at the last hour (the rule window; Sensor not
reporting is the Sensor health pack's silent() instead: one definition of
stale), and a fault is
the whole hour in fault (every reading in it, the first no later than half an
hour in, so a 15- to 30-minute trend counts), never one reading; a rule about
how equipment runs judges only while its fan or run status says it runs, and
one about a zone only while its occupancy sensor says occupied (no status
point: not judged). The rule packs (rule_packs.py) are the fuller versions.

    GET  /rules/library               the templates
    POST /rules/library/<key>         add one as a rule (admin): {severity?, enabled?}
"""

from __future__ import annotations

# Pair each point with the latest value of a sibling point on the same equip
# (a sensor and its setpoint, a heating valve and a cooling valve).
_PAIR = '''
NOT_JUDGED = globals().get('NOT_JUDGED', {})  # alarms' window run starts it empty: {point id: why not judged}
_WORDS = {'on': 1, 'true': 1, 'run': 1, 'running': 1, 'start': 1, 'occupied': 1, 'active': 1, 'yes': 1,
          'off': 0, 'false': 0, 'stop': 0, 'stopped': 0, 'unoccupied': 0, 'inactive': 0, 'no': 0}

def _sibling(flt):
    sib = read_all(flt)
    if not len(sib) or not len(his) or 'equipRef' not in sib or 'equipRef' not in points:
        return {}
    sh = his_read(list(sib['id']), str(his.index.min()), str(his.index.max() + pd.Timedelta(seconds=1)))
    last = sh.ffill().iloc[-1] if len(sh) else pd.Series(dtype=float)
    return {e: float(last[i]) for i, e in zip(sib['id'], sib['equipRef']) if i in last and last[i] == last[i]}

def _by_point(flt):
    by_equip = _sibling(flt)
    return {p: by_equip[e] for p, e in zip(points['id'], points['equipRef']) if e in by_equip and p in latest}

def _along(flt):
    # each point's same-equip sibling (filter `flt`) over the hour, carried onto the point's own readings
    sib = read_all(flt)
    if not len(sib) or not len(his) or 'equipRef' not in sib or 'equipRef' not in points:
        return {}
    sh = his_read(list(sib['id']), str(his.index.min() - pd.Timedelta(hours=1)), str(his.index.max() + pd.Timedelta(seconds=1)))
    by = {}
    for i, e in zip(sib['id'], sib['equipRef']):
        if i in sh:
            by.setdefault(e, sh[i].dropna())
    out = {}
    for p, e in zip(points['id'], points['equipRef']):
        if e in by and p in his:
            mine = his[p].dropna().index
            v = by[e].reindex(by[e].index.union(mine)).ffill().reindex(mine)
            # a status stored as text ("On", "Running") reads as 1 and 0 (review H3)
            out[p] = pd.to_numeric(v.astype(object).map(lambda x: _WORDS.get(x.strip().lower(), x) if isinstance(x, str) else x),
                                   errors='coerce')
    return out

def _all_hour(p, cond):
    # true at every one of the point's readings in the hour (at least one), the first of them no later than half
    # an hour in, so the value carried between them covers the hour: persistence, not one sample. A 15-, 20- or
    # 30-minute trend with a sample missed can be judged (review M10: 4 readings were required, so a 20- or
    # 30-minute trend never could). A change-of-value point that stored nothing this hour is not judged here
    s = his[p].dropna() if p in his else pd.Series(dtype=float)
    if not len(s):
        return _nj(p, 'no reading in the hour')
    start = globals().get('window_start')
    if start is not None and s.index[0] - pd.Timestamp(start).tz_convert(s.index.tz) > pd.Timedelta(minutes=31):
        return _nj(p, 'no reading in the first half hour (trend too slow, or change of value)')
    return bool(cond.reindex(s.index).fillna(False).astype(bool).all())

def _nj(p, why):
    # not judged, and why (review round 2: a window rule's points were never said to be not judged): the first
    # reason a point meets is the one shown; False, so the rule's condition reads "no fault" for it
    NOT_JUDGED.setdefault(str(p), why)
    return False

def _has(p, d, why):
    # the point has the sibling the rule needs (a setpoint, a cooling valve): else not judged, said so
    return p in d or _nj(p, why)

def _on(p, gate, why='no run status'):
    # the equip's run (or occupancy) status, on the point's readings: 1 (or "On", "Running") is on; none, or no
    # reading of it, is not judged (`why`)
    g = gate.get(p)
    idx = his[p].dropna().index if p in his else pd.DatetimeIndex([])
    if g is None or not g.notna().any():
        _nj(p, why)
        return pd.Series(False, index=idx)
    return g.eq(1)

def _first(*flts):
    # each point's sibling by the first of the filters its equip has a point for, most specific first
    out = {}
    for flt in flts:
        for p, v in _along(flt).items():
            out.setdefault(p, v)
    return out

def _fan():
    # the equip's supply fan status (review H3: `discharge fan run sensor`, `supply fan`, any fan run sensor)
    return _first('discharge and air and fan and run and sensor', 'discharge and fan and run and sensor',
                  'supply and fan and run and sensor', 'fan and run and sensor and not exhaust and not return')
'''

TEMPLATES: dict[str, dict] = {
    # the one definition of stale (round 7, L3): the pack's sensor_stale, silent() (baler.single.validity), not an
    # hour of its own; a frame rule
    "stale": {
        "name": "Sensor not reporting", "family": "any", "severity": "warning",
        "filter": "point and his and sensor", "form": "frame", "lookback_min": 1440,
        "doc": "A sensor whose reading is no longer valid (silent(): baler.single.validity, as the Sensor health "
               "pack's rule).",
        "code": "silent()",
    },
    "flatline": {
        "name": "Temperature sensor flatlined", "family": "any", "severity": "info",
        "filter": "point and his and sensor and temp",
        "doc": "A temperature that hasn't moved at all for an hour (4+ samples): a stuck or failed sensor.",
        "code": "{p: 'flat for an hour' if his[p].count() >= 4 and his[p].std() < 0.01 else None for p in his.columns}",
    },
    "zone_temp_range": {
        "name": "Zone temperature out of range", "family": "vav", "severity": "warning",
        "filter": "zone and air and temp and sensor",
        "doc": "Zone air temperature below 60 °F or above 80 °F for the whole hour while its occupancy sensor says "
               "occupied (a zone with no occupancy sensor is not judged: the pack's vav_zone_cold uses its AHU).",
        "code": _PAIR + "low, high = 60, 80\n"
                "occ = _along('occupied and sensor')\n"
                "{p: f'zone at {latest[p]:.1f}°, outside {low}-{high}'\n"
                " if _all_hour(p, (his[p].lt(low) | his[p].gt(high)) & _on(p, occ, 'occupancy unknown: no occupancy sensor'))\n"
                " else None for p in points['id']}",
    },
    "dat_deviation": {
        "name": "Discharge air temperature off setpoint", "family": "ahu", "severity": "warning",
        "filter": "discharge and air and temp and sensor",
        "doc": "An AHU's discharge air more than 5° from its discharge air setpoint for the whole hour, with the "
               "supply fan running.",
        "code": _PAIR + "sp = _by_point('discharge and air and temp and sp')\n"
                "spt, fan = _along('discharge and air and temp and sp'), _fan()\n"
                "{p: f'discharge air {latest[p] - sp[p]:+.1f}° from setpoint {sp[p]:.1f}'\n"
                " if _has(p, sp, 'no discharge air setpoint') and _has(p, spt, 'no discharge air setpoint in the hour')\n"
                " and _all_hour(p, (his[p] - spt[p]).abs().gt(5) & _on(p, fan)) else None\n"
                " for p in points['id']}",
    },
    "heat_cool": {
        "name": "Simultaneous heating and cooling", "family": "ahu", "severity": "critical",
        "filter": "heat and valve and cmd",
        "doc": "An AHU's heating and cooling valves both more than 10% open for the whole hour with the supply fan "
               "running: energy wasted fighting itself.",
        "code": _PAIR + "cool = _by_point('cool and valve and cmd')\n"
                "cv, fan = _along('cool and valve and cmd'), _fan()\n"
                "{p: f'heating {latest[p]:.0f}% and cooling {cool[p]:.0f}% at once'\n"
                " if _has(p, cool, 'no cooling valve') and _has(p, cv, 'no cooling valve reading in the hour')\n"
                " and _all_hour(p, his[p].gt(10) & cv[p].gt(10) & _on(p, fan)) else None\n"
                " for p in points['id']}",
    },
    "hunting": {
        "name": "Damper or valve hunting", "family": "any", "severity": "warning",
        "filter": "cmd and damper",
        "doc": "A command that reversed direction more than 10 times in an hour (by more than 1%): a "
               "poorly tuned loop wearing out its actuator. Copy it with `cmd and valve` for valves.",
        "code": "def _reversals(s):\n"
                "    d = s.dropna().diff()\n"
                "    d = d[d.abs() > 1]\n"
                "    return int((np.sign(d).diff().abs() == 2).sum())\n"
                "{p: f'{n} reversals in an hour' if (n := _reversals(his[p])) > 10 else None for p in his.columns}",
    },
    "damper_pinned": {
        "name": "VAV damper pinned open", "family": "vav", "severity": "info",
        "filter": "cmd and damper and not outside",
        "doc": "A VAV damper commanded above 95% for the whole hour: the zone is starved or the box undersized.",
        "code": "{p: 'damper above 95% all hour' if his[p].count() >= 4 and his[p].min() > 95 else None\n"
                " for p in his.columns}",
    },
    "chw_supply": {
        "name": "Chilled water supply above setpoint", "family": "plant", "severity": "warning",
        "filter": "chilled and water and leaving and temp and sensor",
        "doc": "Chilled water leaving more than 2° above its setpoint for the whole hour while the chiller runs.",
        "code": _PAIR + "sp = _by_point('chilled and water and leaving and temp and sp')\n"
                "spt, run = _along('chilled and water and leaving and temp and sp'), _first('run and sensor and not pump and not fan', 'run and sensor')\n"
                "{p: f'chilled water {latest[p] - sp[p]:+.1f}° over setpoint'\n"
                " if _has(p, sp, 'no chilled water setpoint') and _has(p, spt, 'no chilled water setpoint in the hour')\n"
                " and _all_hour(p, (his[p] - spt[p]).gt(2) & _on(p, run)) else None\n"
                " for p in points['id']}",
    },
    "short_cycling": {
        "name": "Equipment short cycling", "family": "plant", "severity": "warning",
        "filter": "run and sensor",
        "doc": "Run status changing more than 6 times in an hour.",
        "code": "{p: f'{n} starts and stops in an hour' if (n := int((his[p].dropna().astype(float).diff().abs() > 0).sum())) > 6\n"
                " else None for p in his.columns}",
    },
    "filter_dp": {
        "name": "Filter differential pressure high", "family": "ahu", "severity": "info",
        "filter": "filter and pressure and sensor",
        "doc": "Filter pressure drop above 1.0 inH2O for the whole hour: change the filter.",
        "code": "{p: f'filter at {v:.2f} inH2O' if his[p].count() >= 4 and his[p].dropna().gt(1.0).all() else None\n"
                " for p, v in latest.items()}",
    },
}


def library() -> list[dict]:
    return [{"key": k, **{f: t[f] for f in ("name", "family", "severity", "filter", "doc", "code")},
             "form": t.get("form", "window"), "lookback_min": t.get("lookback_min", 60)} for k, t in TEMPLATES.items()]


def register(app) -> None:
    import time
    import uuid

    from baler.single.app import json_body, require, send_json

    @app.route("GET", "/rules/library")
    def get_library(h, app, path, query, body):
        if require(h, app):
            send_json(h, 200, library())

    @app.route("POST", "/rules/library/", "/rules/library/{id}")
    def add_from_library(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        t = TEMPLATES.get(path.rsplit("/", 1)[1])
        if t is None:
            send_json(h, 404, {"error": "no such template (GET /rules/library)"})
            return
        req = json_body(h) if h.headers.get("Content-Length") not in (None, "0") else {}
        sev = req.get("severity") or t["severity"]
        rid = str(uuid.uuid4())
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (rid, t["name"], t["filter"], t["code"], sev, 1 if req.get("enabled", True) else 0, time.time(),
                          t.get("form", "window"), t.get("lookback_min", 60)))
        send_json(h, 200, {"ok": True, "id": rid})
