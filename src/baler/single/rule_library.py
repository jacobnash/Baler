"""
Starter rules for single-node Baler: the faults most sites look for first,
written as ordinary rules (a Haystack filter plus Python, see alarms.py), so
they can be read, copied and changed like any other. SkySpark's equivalents
are its hvac rule helpers and the rules each integrator brings. Compose
Baler's fault detector has four of these as rule types (range, stuck,
stale; hunting in commissioning). Here every one is just code.

Limits are in the units most US sites trend (°F, inH2O); a site in °C edits
the numbers. Each rule looks at the last hour (the rule window).

    GET  /rules/library               the templates
    POST /rules/library/<key>         add one as a rule (admin): {severity?, enabled?}
"""

from __future__ import annotations

# Pair each point with the latest value of a sibling point on the same equip
# (a sensor and its setpoint, a heating valve and a cooling valve).
_PAIR = '''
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
'''

TEMPLATES: dict[str, dict] = {
    "stale": {
        "name": "Sensor not reporting", "family": "any", "severity": "warning",
        "filter": "point and his and sensor",
        "doc": "A sensor with no sample in the last hour.",
        "code": "{p: 'no data in the last hour' if p not in his or his[p].count() == 0 else None\n"
                " for p in points['id']}",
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
        "doc": "Zone air temperature below 60 °F or above 80 °F.",
        "code": "low, high = 60, 80\n"
                "{p: f'zone at {v:.1f}°, outside {low}-{high}' if v < low or v > high else None\n"
                " for p, v in latest.items()}",
    },
    "dat_deviation": {
        "name": "Discharge air temperature off setpoint", "family": "ahu", "severity": "warning",
        "filter": "discharge and air and temp and sensor",
        "doc": "An AHU's discharge air more than 5° from its discharge air setpoint.",
        "code": _PAIR + "sp = _by_point('discharge and air and temp and sp')\n"
                "{p: f'discharge air {latest[p] - s:+.1f}° from setpoint {s:.1f}' if abs(latest[p] - s) > 5 else None\n"
                " for p, s in sp.items()}",
    },
    "heat_cool": {
        "name": "Simultaneous heating and cooling", "family": "ahu", "severity": "critical",
        "filter": "heat and valve and cmd",
        "doc": "An AHU's heating and cooling valves both more than 10% open: energy wasted fighting itself.",
        "code": _PAIR + "cool = _by_point('cool and valve and cmd')\n"
                "{p: f'heating {latest[p]:.0f}% and cooling {c:.0f}% at once' if latest[p] > 10 and c > 10 else None\n"
                " for p, c in cool.items()}",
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
        "doc": "Chilled water leaving more than 2° above its setpoint.",
        "code": _PAIR + "sp = _by_point('chilled and water and leaving and temp and sp')\n"
                "{p: f'chilled water {latest[p] - s:+.1f}° over setpoint' if latest[p] - s > 2 else None\n"
                " for p, s in sp.items()}",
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
        "doc": "Filter pressure drop above 1.0 inH2O: change the filter.",
        "code": "{p: f'filter at {v:.2f} inH2O' if v > 1.0 else None for p, v in latest.items()}",
    },
}


def library() -> list[dict]:
    return [{"key": k, **{f: t[f] for f in ("name", "family", "severity", "filter", "doc", "code")}}
            for k, t in TEMPLATES.items()]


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
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at) VALUES (?,?,?,?,?,?,?)",
                         (rid, t["name"], t["filter"], t["code"], sev, 1 if req.get("enabled", True) else 0, time.time()))
        send_json(h, 200, {"ok": True, "id": rid})
