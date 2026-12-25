"""
Starter calculations for single-node Baler (calculations step 7): the numbers most sites want first, written as
ordinary calcs (calcs.py), so they can be read, copied and changed like any other. Each says what it is, which
equips or sites it runs on (a targets filter), the points it needs on each (its inputs, by role), its unit and
its shape. Nothing here is a new kind of calc: the engine runs them as it runs one typed in the editor.

Units: each input names the unit the expression wants, so a point in another unit of the same kind is converted
(L/s to cfm, °C to °F) and one of another kind is refused for that target, with the reason (calcs.bind). The
output's unit is checked against the expression's at save, as any calc's is.

A template whose points no target here has is not installed: it says what it needs ("fits no equips here;
needs a chilled water flow sensor"). One that fits some of its targets is installed, and the targets left out
are listed with the reason, as the calc's own page lists them.

Daily figures (run hours, cycles, free cooling, comfort) are on the site's local day. Run hours are time-weighted:
each reading's state counts until the next reading, for at most an hour, so a 1-minute trend and a 15-minute one
give the same hours. The hour cap cuts both ways: a gap in the data counts as running for at most its first hour,
and a change-of-value trend silent for more than an hour while on undercounts (give such a point a heartbeat, or
copy the calc and change the cap). A missing or masked reading is unknown, not off: it starts no cycle.

Left out: fault hours and fault cost per site and day. A KPI can't read a periods calc (a rule's fault periods)
yet: the input that would carry them is in the design (A, "rules feed calcs") and not in the engine. Fault hours
and cost per site are on the Alarms tab and the faults dashboard tile.

    GET  /calcs/library              the templates, each with how many targets it fits here and what the rest need
    POST /calcs/library/<key>        add one as a calc (admin); it backfills on the engine's next pass, as any new calc
"""

from __future__ import annotations

import threading

from baler.single import calcs

TEMP = "°F"


def _in(flt: str, unit: str | None = None) -> dict:
    return {"filter": flt, **({"unit": unit} if unit else {})}


# a 0/1 reading held until the next reading (at most an hour), in hours; `x` is the readings, NaN where unknown
_HELD = ("x = x.dropna()\n"
         "held = x.index.to_series().diff().dt.total_seconds().clip(upper=3600) / 3600\n"
         "result = (x.shift() * held).resample('1D').sum()")
# a 0/1 state from readings, unknown (NaN) where the reading is: a gap or a masked span is not "off"
_STATE = "{s}.astype(float).gt({at}).astype(float).where({s}.notna())"

TEMPLATES: dict[str, dict] = {
    "vav_airflow_pct": {
        "name": "VAV airflow, % of setpoint", "shape": "series", "targets": "vav and equip",
        "description": "Measured discharge airflow as a percentage of its setpoint, every 15 minutes. Around 100 % "
                       "when the box tracks; well under it, the box is starved or the damper stuck. Left out "
                       "while the setpoint is zero (the box is off).",
        "inputs": {"flow": _in("discharge and air and flow and sensor", "cfm"),
                   "sp": _in("discharge and air and flow and sp", "cfm")},
        "needs": {"flow": "discharge air flow sensor", "sp": "discharge air flow setpoint"},
        "expr": "flow / sp.where(sp > 0) * 100", "interval": "15min", "fold": "mean", "unit": "%", "precision": 1,
    },
    "coil_air_dt": {
        "name": "AHU air ΔT across the coils", "shape": "series", "targets": "ahu and equip",
        "description": "Mixed air minus discharge air, every 15 minutes: positive while the unit cools, negative "
                       "while it heats. With the fan off both sensors read the same air, a few degrees apart.",
        "inputs": {"mat": _in("mixed and air and temp and sensor", TEMP),
                   "dat": _in("discharge and air and temp and sensor", TEMP)},
        "needs": {"mat": "mixed air temp sensor", "dat": "discharge air temp sensor"},
        "expr": "mat - dat", "interval": "15min", "fold": "mean", "unit": "Δ°F", "precision": 2,
    },
    "chw_dt": {
        "name": "Chilled water ΔT", "shape": "series", "targets": "chiller and equip",
        "description": "Chilled water return minus supply across a chiller, every 15 minutes. A low ΔT while the "
                       "chiller runs is the classic sign of too much flow or fouled coils.",
        "inputs": {"chwr": _in("entering and chilled and water and temp and sensor", TEMP),
                   "chws": _in("leaving and chilled and water and temp and sensor", TEMP)},
        "needs": {"chwr": "entering (return) chilled water temp sensor",
                  "chws": "leaving (supply) chilled water temp sensor"},
        "expr": "chwr - chws", "interval": "15min", "fold": "mean", "unit": "Δ°F", "precision": 2,
    },
    "chw_tons": {
        "name": "Chilled water tons", "shape": "series", "targets": "chiller and equip",
        "description": "Cooling delivered, from chilled water flow and ΔT: gpm × ΔT°F / 24 (500 BTU/h per gpm·°F, "
                       "12,000 BTU/h a ton), every 15 minutes.",
        "inputs": {"flow": _in("chilled and water and flow and sensor", "gal/min"),
                   "chwr": _in("entering and chilled and water and temp and sensor", TEMP),
                   "chws": _in("leaving and chilled and water and temp and sensor", TEMP)},
        "needs": {"flow": "chilled water flow sensor", "chwr": "entering (return) chilled water temp sensor",
                  "chws": "leaving (supply) chilled water temp sensor"},
        "expr": "flow * (chwr - chws) / 24", "interval": "15min", "fold": "mean", "unit": "tonref", "precision": 1,
    },
    "fan_run_hours": {
        "name": "AHU fan run hours a day", "shape": "series", "targets": "ahu and equip",
        "description": "Hours a day the supply fan ran, from its run status. Against the schedule's hours, it shows "
                       "a unit left on overnight or at weekends.",
        "inputs": {"fan": _in("discharge and air and fan and run and sensor")},
        "needs": {"fan": "supply fan run status"},
        "expr": "x = " + _STATE.format(s="fan", at=0.5) + "\n" + _HELD,
        "interval": "1day", "fold": "expr", "unit": "hr", "precision": 2,
    },
    "heat_valve_cycles": {
        "name": "AHU heating valve openings a day", "shape": "series", "targets": "ahu and equip",
        "description": "How many times a day the heating valve opened past open_above (5 % unless changed). A few "
                       "a day is normal; one exactly every working day through warm weather is a valve held open.",
        "inputs": {"valve": _in("heat and valve and cmd", "%")},
        "needs": {"valve": "heating valve command"},
        "params": {"open_above": {"type": "number", "unit": "%", "default": 5, "min": 0, "max": 100,
                                  "doc": "the valve counts as open above this"}},
        "expr": "opened = " + _STATE.format(s="valve", at="open_above") + ".dropna().diff().clip(lower=0)\n"
                "result = opened.resample('1D').sum()",
        "interval": "1day", "fold": "expr", "unit": None, "precision": 0,
    },
    "starts_a_day": {
        "name": "Chiller and boiler starts a day", "shape": "series", "targets": "(chiller or boiler) and equip",
        "description": "How many times a day the chiller or boiler started (its run status went from off to on). "
                       "Dozens a day is short cycling: compressor and burner wear.",
        "inputs": {"run": _in("run and sensor")},
        "needs": {"run": "run status"},
        "expr": "started = " + _STATE.format(s="run", at=0.5) + ".dropna().diff().clip(lower=0)\n"
                "result = started.resample('1D').sum()",
        "interval": "1day", "fold": "expr", "unit": None, "precision": 0,
    },
    "econ_hours": {
        "name": "AHU economizer free-cooling hours a day", "shape": "series", "targets": "ahu and equip",
        "description": "Hours a day the supply fan ran with the outside air damper open past min_open (25 % unless "
                       "changed): the economizer bringing in outside air. None for weeks of mild weather is a damper "
                       "stuck at its minimum.",
        "inputs": {"fan": _in("discharge and air and fan and run and sensor"),
                   "oad": _in("outside and air and damper and cmd", "%")},
        "needs": {"fan": "supply fan run status", "oad": "outside air damper command"},
        "params": {"min_open": {"type": "number", "unit": "%", "default": 25, "min": 0, "max": 100,
                                "doc": "the damper counts as economizing above this (set it above the minimum position)"}},
        # quarter hours, so the two inputs line up whatever each one's own interval; a quarter counts when the fan
        # ran most of it with the damper open past min_open, each input held for at most an hour of quarters
        "expr": "f = pd.concat({'fan': fan.astype(float), 'oad': oad}, axis=1).resample('15min').mean().ffill(limit=4)\n"
                "x = (f['fan'].gt(0.5) & f['oad'].gt(min_open)).astype(float).where(f.notna().all(axis=1))\n"
                "result = x.resample('1D').sum() / 4",
        "interval": "1day", "fold": "expr", "unit": "hr", "precision": 2,
    },
    "zone_comfort": {
        "name": "Zone comfort, % of occupied time in band", "shape": "series", "targets": "vav and equip",
        "description": "The share of the day's occupied time the zone was within band (2 °F unless changed) of its "
                       "setpoint, in 15-minute steps. Time with no zone reading isn't counted either way; a day with "
                       "no occupied time has no value.",
        "inputs": {"zat": _in("zone and air and temp and sensor", TEMP), "sp": _in("zone and air and temp and sp", TEMP),
                   "occ": _in("occupied and sensor")},
        "needs": {"zat": "zone air temp sensor", "sp": "zone air temp setpoint", "occ": "occupied status"},
        "params": {"band": {"type": "number", "unit": "Δ°F", "default": 2, "min": 0, "max": 20,
                            "doc": "how far from setpoint still counts as comfortable"}},
        "expr": "f = pd.concat({'t': zat, 'sp': sp, 'occ': occ}, axis=1).resample('15min').mean()\n"
                "f[['sp', 'occ']] = f[['sp', 'occ']].ffill(limit=4)\n"
                "ok = (f['t'] - f['sp']).abs().le(band).astype(float).where(f['t'].notna() & f['sp'].notna())\n"
                "result = ok.where(f['occ'].gt(0.5)).resample('1D').mean() * 100",
        "interval": "1day", "fold": "expr", "unit": "%", "precision": 1,
    },
    "meter_kwh": {
        "name": "Meter kWh a day", "shape": "kpi", "targets": "elec and meter and equip and not submeterOf",
        "description": "Each electric meter's kWh per site-local day, from its energy register (the register's "
                       "rise; a reset is not counted as negative use). A KPI: summed to the site and the portfolio. "
                       "Submeters (submeterOf) are left out, so a site's sum doesn't count them twice.",
        "inputs": {"e": _in("elec and energy and sensor", "kWh")},
        "needs": {"e": "energy register (kWh)"},
        "expr": "result = e.diff().clip(lower=0).resample('1D').sum()",
        "fold": "expr", "unit": "kWh", "precision": 1, "kpi": {"rollup": "sum", "better": "lower"},
    },
    "meter_peak_kw": {
        "name": "Meter peak kW a day", "shape": "kpi", "targets": "elec and meter and equip and not submeterOf",
        "description": "Each electric meter's highest demand reading in the site-local day (submeters left out). A "
                       "KPI that keeps the worst (highest) day over a period: the period's peak. A site with two main "
                       "meters shows the higher one's, and across sites the highest site's peak: not a coincident "
                       "one (that is the KPIs page's peak).",
        "inputs": {"kw": _in("elec and power and sensor", "kW")},
        "needs": {"kw": "demand (kW)"},
        "expr": "kw", "fold": "max", "unit": "kW", "precision": 1, "kpi": {"rollup": "worst", "better": "lower"},
    },
    "eui": {
        "name": "Energy use intensity", "shape": "kpi", "targets": "site",
        "description": "The site's kWh per ft² of floor area (its area tag), from its meters as the Energy page "
                       "counts them. Read over a year (pastYear) it is the annual EUI in kWh/ft².",
        "inputs": {"e": {"energy": "daily"}},
        "needs": {"e": "a site meter (energy or power points), and the site's area tag"},
        "expr": "e", "fold": "expr", "unit": "kWh", "precision": 1,
        "kpi": {"rollup": "sum", "better": "lower", "normalise": ["area"], "area_unit": "ft²"},
    },
    "kwh_per_cdd": {
        "name": "kWh per cooling degree day", "shape": "kpi", "targets": "site",
        "description": "The site's kWh over its cooling degree days (base 65 °F, from its weather station), over "
                       "the period read: how much the building spends per unit of cooling weather. Compare it "
                       "summer to summer; in a month with no cooling degree days it has no value.",
        "inputs": {"e": {"energy": "daily"}},
        "needs": {"e": "a site meter (energy or power points), and a weather station for the site"},
        "expr": "e", "fold": "expr", "unit": "kWh", "precision": 1,
        "kpi": {"rollup": "sum", "better": "lower", "normalise": ["cdd"], "dd_base": {"value": 65, "unit": "°F"}},
    },
}

SHOWN = ("name", "shape", "targets", "description", "inputs", "needs", "params", "expr", "interval", "fold", "unit",
         "precision", "kpi")


def definition(key: str) -> dict:
    """The template as POST /calcs takes it."""
    t = TEMPLATES[key]
    return {k: t[k] for k in ("name", "shape", "targets", "description", "inputs", "params", "expr", "interval",
                              "fold", "unit", "precision", "kpi") if t.get(k) is not None}


def unit_shown(key: str) -> str:
    """The unit its values read in: a KPI's over a period, with what it is normalised by (kWh/ft²); "count"."""
    from baler.single import kpis

    d = calcs.parse(definition(key))
    if d["shape"] != "kpi":
        return d["unit"] or "count"
    h = kpis.home(d)
    return kpis._unit_text(h["num_unit"], h["normalise"], h["area_unit"], d, False, h["dd_base"])


def _what(d: dict, n: int) -> str:
    return ("site" if d["targets"].strip() == "site" else "equip") + ("" if n == 1 else "s")


def fit(app, key: str) -> dict:
    """How the template binds here: {targets, fits, says, left_out: [{target, dis, needs}]}, nothing stored."""
    t = TEMPLATES[key]
    d = calcs.parse(definition(key))
    b = calcs.bind(app, d)
    left = []
    for row in b["bound"]:
        if row["problems"]:
            needs = []
            for n, spec in t["inputs"].items():
                if n in row["inputs"]:
                    continue
                unit = any(p.startswith(f"{n}: ") for p in row["problems"])  # there, in a unit that won't convert
                needs.append(f"{t['needs'].get(n, n)} in {spec['unit']} or a unit that converts to it" if unit
                             else t["needs"].get(n, n))
            left.append({"target": row["target"], "dis": row["dis"], "problems": row["problems"], "needs": needs})
    what = _what(d, b["targets"] if b["fits"] == b["targets"] else 2)
    if b["fits"] == b["targets"] and b["fits"]:
        says = f"fits {b['fits']} {what} here"
    else:
        lacking = sorted({x for r in left for x in r["needs"]}) or sorted({p for r in left for p in r["problems"]})
        says = (f"fits {b['fits']} of {b['targets']} {what} here" if b["fits"] else f"fits no {what} here") + \
            (f"; needs {', '.join(lacking)}" if lacking else f"; nothing here matches {d['targets']}")
    return {"targets": b["targets"], "fits": b["fits"], "says": says, "left_out": left}


def library(app, claims: dict | None = None) -> list[dict]:
    viewer = (claims or {}).get("role") == "viewer"  # as GET /calcs: viewers read outputs, not expressions
    have = {c["name"]: c["id"] for c in calcs.all_calcs(app)}
    out = []
    for k, t in TEMPLATES.items():
        row = {"key": k, **{f: t.get(f) for f in SHOWN}}
        if viewer:
            row.pop("expr"), row.pop("params")
        row["unit_shown"] = unit_shown(k)
        row["fit"] = fit(app, k)
        row["installed"] = have.get(t["name"])
        out.append(row)
    return out


class NotInstalled(calcs.CalcError):
    pass


_ADDING = threading.Lock()


def install(app, key: str, who: str) -> dict:
    """Add template `key` as a calc: refused (NotInstalled) when it fits nothing here or is already installed.
    The engine's next pass backfills it over the history its inputs have, as any new calc."""
    if key not in TEMPLATES:
        raise calcs.NotFound("no such template (GET /calcs/library)")
    t = TEMPLATES[key]
    with _ADDING:  # check then save, one at a time: a double click or two admins at once make one calc
        return _install(app, key, t, who)


def _install(app, key: str, t: dict, who: str) -> dict:
    have = [c for c in calcs.all_calcs(app) if c["name"] == t["name"]]
    if have:
        raise NotInstalled(f"already installed as calc {have[0]['id']}: open it there (copy it to make another)")
    f = fit(app, key)
    if not f["fits"]:
        raise NotInstalled(f"{t['name']}: {f['says']}")
    saved = calcs.save(app, {**definition(key), "note": f"from the library ({key})"}, who)
    return {**saved, "fit": f, "calc": calcs.get(app, saved["id"]),
            "says": f"{t['name']} added as calc {saved['id']}: {f['says']}. It backfills on the next pass."}


def register(app) -> None:
    from baler.single.app import require, send_json

    @app.route("GET", "/calcs/library")
    def get_library(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            from baler.single import access

            out = library(app, claims)
            sc = access.scope(app, claims)
            if access.limited(sc):  # how far a template fits is counted over every site: not said to a limited user
                for row in out:
                    row["fit"] = {"fits": None, "says": "", "left_out": []}
            send_json(h, 200, out)

    @app.route("POST", "/calcs/library/", "/calcs/library/{id}")
    def add_from_library(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        from baler.single.edit import _who as who_is  # a key by its name, never its id
        who = who_is(app, claims) or claims["sub"]
        try:
            send_json(h, 200, install(app, path.rstrip("/").rsplit("/", 1)[1], who))
        except calcs.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except NotInstalled as exc:
            send_json(h, 409, {"error": str(exc)})
        except calcs.SampleFailed as exc:  # the expression failed on its sample here: what it tried, as POST /calcs
            send_json(h, 400, {"error": str(exc), "tried": exc.tried})
        except calcs.CalcError as exc:
            send_json(h, 400, {"error": str(exc)})
