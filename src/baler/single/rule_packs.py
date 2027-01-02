"""
Rule packs for single-node Baler: fault rules grouped by equipment type,
switched on a pack at a time, each run over the history already stored so a
new or migrated site shows its faults and their cost in its first hour.

Every rule here is a frame rule (alarms.py): one pandas expression over a
whole period, a time-by-point frame that is True (or a message) where the
point is in fault. The same code is the live check (its last row) and the
backfill (all of it), so a year replays in one pass. A rule sees:

    points      the records its filter matches (one column of `his` each)
    his, raw    their history: values carried forward while valid (baler.single.validity) / as stored
    sib(f)      the same equip's point matching filter f, lined up with his
    site_oat()  each point's site's outside air temperature (a sensor, else weather)
    held(c, m)  c true for the whole of the last m minutes
    stale(m)    no stored sample in the last m minutes, judged at the time the rule runs (a source that
                delivers in batches: m longer than its batch interval)
    silent(m=None, factor=None)  the point's own reading no longer valid (m: this rule's floor, in minutes)
    reversals(m, deadband), changes(m)   direction / on-off changes in the last m minutes
    occupied()  the equip's occupancy sensor, true where occupied; with none, its air handler running (unknown: false)
    running(f, air=False)  the run status matching f (the equip's, or its airRef's) reads on (unknown: false)
    covered(d)  true once a point has d days of stored history (rolling windows filled)
    local_hour()                          each row's hour of the day, local

Units: limits are written in °F, Δ°F, inH2O and cfm (WORKING_UNITS); each
point is converted to them as it is read, from its unit tag, so a site in °C,
Pa or L/s needs no edit. An edited rule is judged on its values as stored. A
temperature, pressure, flow or power point with no unit tag is not judged.

Every value a rule reads beside its target (sib, site_oat, upstream, running, occupied) and the target itself
is its latest reading only while that reading is valid (baler.single.validity), else unknown: @@VALIDITY@@. The
floor and the multiple are our defaults, not from a standard: the site's `validity` setting (Settings) moves
them for every rule, a rule's parameters validity_floor_minutes and validity_factor for that rule (its tuning
table). A point with one reading ever is learning its rate: not judged.

Not judged: where an input is unknown (no run status, one gone quiet,
occupancy unknown, a unit missing, a trend too coarse) the rule doesn't fire
and the point is recorded as not judged, with the reason (alarms.judgement),
so it never reads as clean.

Costs are a default basis per hour of fault, stated in each rule ("about 15
kW of heating and cooling fighting, at $0.12/kWh") and editable per rule;
they make the fault list rankable, not a bill. Compose's commissioning
checks (GL36-style economizer, hunting) and Haystack conventions were the
starting point; SkySpark ships no rule library, its integrators bring one.

    GET  /rules/packs                      the packs, each rule with how many points it applies to here
    POST /rules/packs/apply {rules: [key], backfill_days: 365}   switch rules on and run them over history (admin)
"""

from __future__ import annotations

from baler.single import validity as _validity

__doc__ = __doc__.replace("@@VALIDITY@@", _validity.allowance_range())  # the rule's numbers from validity's constants

import functools
import json
import re
import time
import uuid

from baler.single import write_guard

# Run gating and start-up delay (rule-engine audit): a rule about how equipment runs counts only while it is
# known to run. The gates fail closed: an equip with no run status (or none read yet) is not judged, where they
# used to read "no status" as running (.fillna(1)) and judged a unit that may have been off. They sit inside
# held(): held(cond & running, 30) can't be true until 30 minutes after a start, so the persistence is also the
# start-up delay. A fault about what is off (fan_24h, mismatch, no flow) is not gated.
# running() (alarms.FRAME_HELPERS) notes each point whose status is unknown, so it shows as "not judged: no run
# status" (or "run status stale") rather than as clean; a status whose reading is no longer valid
# (baler.single.validity: a polled one past a multiple of its own measured gap, a change-of-value one past its own
# allowance with its equipment quiet) is unknown, so a status that has gone quiet isn't trusted forever (audit G6, G7, round 5).
# FAN_STATUS and RUN_STATUS (alarms.FRAME_HELPERS) are filters in order of preference: `discharge fan run sensor`,
# `supply fan run sensor`, `fan status` as well as `discharge air fan run sensor` (review H3)
FAN_ON = "running(FAN_STATUS)"
# a zone's unit running: its own fan (a single-zone or constant-volume unit, an RTU), else its air handler's
# (airRef, else ahuRef: review H1, H2)
VAV_ON = "running(FAN_STATUS, air=True)"
RUN_ON = "running(RUN_STATUS)"
_GATES_WAS = {FAN_ON: "sib('discharge and air and fan and run and sensor').fillna(1).astype(bool)",
              RUN_ON: "sib('run and sensor').fillna(1).astype(float).eq(1)"}


def _was_gate(code: str) -> str:
    for now, was in _GATES_WAS.items():
        code = code.replace(now, was)
    return code
NO_VENT = "~ventilation_required()"  # code-required airflow (hospital, lab, criticalVentilation) is not waste


# Judged every 15 minutes unless the rule says otherwise. A rule whose alarm is only useful quickly (a unit off
# when it should run, a failed sensor, a safety limit) is judged more often: its step (seconds) is shorter.
QUICK = 60


# Every pack rule is a frame rule, and every value it reads (its target too) stands only while valid
# (baler.single.validity): each declares the two validity settings as parameters, so its tuning table takes them
# per site, equip type or point (round 7, L2). Their default is none of their own: the site's `validity` setting
# stands until an override sets one (the frame's _vset).
VALIDITY_PARAMS = {
    "validity_floor_minutes": {"type": "number", "unit": "min", "default": None, "min": 1, "max": 10080,
                               "inherits": "the site's validity setting (floor_minutes)",
                               "doc": "how long a reading stands at least, whatever its gap (minutes)"},
    "validity_factor": {"type": "number", "default": None, "min": 1, "max": 20,
                        "inherits": "the site's validity setting (factor)",
                        "doc": "a reading stands this many times its usual gap"},
}


def _r(key, name, desc, needs, flt, code, severity="warning", cost=0.0, basis="", lookback=60, fast=False, was=(),
       step=900, each=False, kinds=None):
    # was: the rule's earlier code, so a copy installed before a fix is known as the pack's, not as edited
    # each: judged a point at a time (each() below)
    if not was and _was_gate(code) != code:
        was = [_was_gate(code)]
    return {"key": key, "name": name, "description": desc, "needs": needs, "filter": flt, "code": code,
            "severity": severity, "cost_per_hour": cost, "cost_basis": basis, "lookback_min": lookback,
            "fast": fast, "was": list(was), "step": step, "thresholds": OWN, "each": each,
            "params": {k: dict(v) for k, v in VALIDITY_PARAMS.items()}, **({"kinds": tuple(kinds)} if kinds else {})}


OWN = ("Thresholds are Baler's own choice, not taken from a published guideline (ASHRAE Guideline 36, NIST APAR, "
       "PNNL re-tuning); some are tighter or looser than those (todo/rule-engine-audit.md).")
HUNT = ("Spectral: over sliding windows the trend is detrended and tapered, and one period has to stand well above "
        "the rest of the spectrum and explain most of the movement, in three windows in a row. Setpoint steps, "
        "start-ups, daily patterns, sensor noise and a valve held at 0 or 100 don't count. Needs 1-minute or "
        "change-of-value trends; a 15-minute trend is reported as too coarse to judge. Seeing a 1.5-minute "
        "period needs samples every 22 s or less (4 a cycle). The periods, persistence (3 windows) and prominence are "
        "Baler's own, not a standard's.")
HUNT_LOOK = 6 * 60  # three 3-hour windows an hour apart, and some margin


def _hunt(key, name, what, needs, flt, cost, basis, loop=None):
    code = "hunting_frame()"
    extra = ""
    if loop and loop[1]:
        code = f"hunting_frame(setpoint={loop[0]!r}, outputs={list(loop[1])!r})"
        extra = (" When the loop's output holds steady while this swings, it is a disturbance passing through and "
                 "is not reported; when the setpoint swings at the same period, the setpoint logic is named instead.")
    elif loop:
        code = f"hunting_frame(setpoint={loop[0]!r})"
        extra = " When the setpoint swings at the same period, the setpoint logic is named instead of the tuning."
    return _r(key, name, f"{what} oscillating: a steady period between 1.5 and 45 minutes. {HUNT}{extra}", needs, flt,
              code, cost=cost, basis=basis, lookback=HUNT_LOOK, fast=True)


def _cycle(key, name, what, needs, flt, min_on, min_off, cost, basis, analog=False):
    desc = (f"{what} starting three or more times in an hour with runs under {min_on // 60} minutes or rests under "
            f"{min_off // 60} minutes. A single trip and restart, or staging with proper run times, is not cycling. "
            f"The limits are Baler's own; a trend slower than half the shortest run is too coarse to judge."
            + (" From kW or speed, on equipment with no run status." if analog else ""))
    return _r(key, name, desc, needs, flt,
              f"short_cycles(min_on={min_on}, min_off={min_off}{', analog=True' if analog else ''})",
              cost=cost, basis=basis, lookback=120, fast=True)


PACKS: list[dict] = [
    {"key": "ahu", "name": "Air handlers", "kinds": ("ahu",), "rules": [
        _r("ahu_dat_sp", "AHU discharge air off setpoint",
           "Discharge air more than 5°F from its setpoint for 30 minutes while the supply fan runs.",
           ["discharge air temp sensor", "discharge air temp sp"],
           "discharge and air and temp and sensor and equipRef->ahu",
           f"held((his - sib('discharge and air and temp and sp')).abs().gt(5) & {FAN_ON}, 30)",
           cost=1.5, basis="about 12 kW of extra heating or cooling at $0.12/kWh"),
        _r("ahu_static_sp", "AHU duct static off setpoint",
           "Duct static pressure more than 0.3 inH2O from setpoint for 30 minutes while the fan runs.",
           ["discharge air pressure sensor", "discharge air pressure sp"],
           "discharge and air and pressure and sensor and equipRef->ahu",
           f"held((his - sib('discharge and air and pressure and sp')).abs().gt(0.3) & {FAN_ON}, 30)",
           cost=0.6, basis="about 5 kW of fan energy at $0.12/kWh"),
        _r("ahu_heat_cool", "AHU heating and cooling at once",
           "Heating and cooling valves both above 10% for 30 minutes: the unit is fighting itself.",
           ["heat valve cmd", "cool valve cmd"], "heat and valve and cmd and equipRef->ahu",
           f"held(his.gt(10) & sib('cool and valve and cmd').gt(10) & {FAN_ON}, 30)",
           was=["held(his.gt(10) & sib('cool and valve and cmd').gt(10), 30)"], severity="critical", cost=1.8, basis="about 15 kW of opposing heating and cooling at $0.12/kWh"),
        _r("ahu_econ_missed", "AHU not using free cooling",
           "Cooling valve above 10% while it is 2°F or more cooler outside than the return air (and above 45°F), "
           "but the outside air damper is below 50%, for 30 minutes.",
           ["cool valve cmd", "outside air temp", "return air temp sensor", "outside air damper cmd"],
           "cool and valve and cmd and equipRef->ahu",
           "oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
           "rat = sib('return and air and temp and sensor')\n"
           f"held(his.gt(10) & oat.lt(rat - 2) & oat.gt(45) & sib('outside and air and damper and cmd').lt(50) & {FAN_ON}, 30)",
           was=[("oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
                "rat = sib('return and air and temp and sensor')\n"
                "held(his.gt(10) & oat.lt(rat - 2) & oat.gt(45) & sib('outside and air and damper and cmd').lt(50), 30)")],
           cost=1.2, basis="about 10 kW of mechanical cooling that outside air could do, at $0.12/kWh"),
        _r("ahu_excess_oa", "AHU bringing in hot outside air",
           "Outside air damper above 50% while it is 2°F or more warmer outside than the return air and the unit "
           "is cooling, for 30 minutes.",
           ["outside air damper cmd", "outside air temp", "return air temp sensor", "cool valve cmd"],
           "outside and air and damper and cmd and equipRef->ahu",
           "oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
           "held(his.gt(50) & oat.gt(sib('return and air and temp and sensor') + 2) & sib('cool and valve and cmd').gt(10)"
           f" & {FAN_ON} & {NO_VENT}, 30)",
           was=[("oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
                "held(his.gt(50) & oat.gt(sib('return and air and temp and sensor') + 2) & sib('cool and valve and cmd').gt(10), 30)")],
           cost=1.0, basis="about 8 kW of extra cooling load at $0.12/kWh"),
        _r("ahu_mat_bounds", "AHU mixed air outside its possible range",
           "Mixed air more than 3°F outside the range between outside and return air for 30 minutes: "
           "a sensor fault or a damper not doing what it reports.",
           ["mixed air temp sensor", "outside air temp", "return air temp sensor"],
           "mixed and air and temp and sensor and equipRef->ahu",
           "oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
           "rat = sib('return and air and temp and sensor')\n"
           "lo, hi = np.fmin(oat, rat), np.fmax(oat, rat)\n"
           f"held((his.lt(lo - 3) | his.gt(hi + 3)) & {FAN_ON}, 30)",
           severity="info", cost=0.2, basis="a bad sensor misleads economizer control; small direct cost"),
        _r("ahu_fan_mismatch", "AHU fan commanded but not running (or the reverse)",
           "Supply fan status differs from its command for 15 minutes.",
           ["discharge air fan run sensor", "discharge air fan run cmd"],
           "discharge and air and fan and run and sensor and equipRef->ahu",
           "cmd = sib('discharge and air and fan and run and cmd')\n"
           "held(cmd.notna() & his.astype(float).ne(cmd.astype(float)), 15)",
           severity="critical", cost=0.5, basis="comfort risk; a trip or a failed belt", step=QUICK),
        _r("ahu_fan_24h", "AHU fan running around the clock",
           "Supply fan on for 24 hours straight: no unoccupied setback.",
           ["discharge air fan run sensor"], "discharge and air and fan and run and sensor and equipRef->ahu",
           f"held(his.astype(float).eq(1) & {NO_VENT}, 1440)", lookback=1500, was=["held(his.astype(float).eq(1), 1440)"],
           cost=1.0, basis="about 8 kW of fan and conditioning overnight at $0.12/kWh"),
        _r("ahu_filter", "AHU filter loaded",
           "Filter pressure drop above 1.0 inH2O for an hour: change the filter.",
           ["filter pressure sensor"], "filter and pressure and sensor",
           "held(his.gt(1.0), 60)", severity="info", cost=0.15, basis="about 1 kW of extra fan energy"),
        _r("ahu_cool_saturated", "AHU cooling valve wide open and still warm",
           "Cooling valve above 95% for 2 hours with discharge air 2°F or more above setpoint: undersized, "
           "starved of chilled water, or a stuck valve.",
           ["cool valve cmd", "discharge air temp sensor", "discharge air temp sp"],
           "cool and valve and cmd and equipRef->ahu",
           "dat = sib('discharge and air and temp and sensor')\n"
           f"held(his.gt(95) & dat.gt(sib('discharge and air and temp and sp') + 2) & {FAN_ON}, 120)",
           was=[("dat = sib('discharge and air and temp and sensor')\n"
                "held(his.gt(95) & dat.gt(sib('discharge and air and temp and sp') + 2), 120)")],
           cost=0.5, basis="comfort risk; extra chiller run time", lookback=120),
        _hunt("ahu_valve_hunting", "AHU valve or damper hunting", "A valve or damper command",
              ["valve or damper cmd, 1-minute"], "(valve or damper) and cmd and equipRef->ahu", 0.3,
              "actuator wear; about 2 kW of heating and cooling chasing each other",
              loop=("discharge and air and temp and sp", [])),
        _hunt("ahu_static_hunting", "AHU duct static hunting", "Duct static pressure",
              ["discharge air pressure sensor, 1-minute"], "discharge and air and pressure and sensor and equipRef->ahu",
              0.3, "fan energy and VAV boxes chasing a moving supply"),
        _hunt("ahu_fan_hunting", "AHU fan speed hunting", "Supply fan speed",
              ["fan speed sensor or cmd, 1-minute"], "fan and speed and (sensor or cmd) and equipRef->ahu", 0.2,
              "drive and belt wear; fan energy"),
        _hunt("ahu_dat_hunting", "AHU discharge air temperature oscillating", "Discharge air temperature",
              ["discharge air temp sensor, 1-minute", "its setpoint and valve or damper cmds, 1-minute"],
              "discharge and air and temp and sensor and equipRef->ahu", 0.3,
              "unstable supply to every zone; coil valves working against each other",
              loop=("discharge and air and temp and sp", ["cool and valve and cmd", "heat and valve and cmd",
                                                          "outside and damper and cmd"])),
        _r("ahu_humidity", "AHU return air humid",
           "Return air humidity above 60% for 2 hours.",
           ["return air humidity sensor"], "return and air and humidity and sensor", "held(his.gt(60), 120)",
           severity="info", cost=0.0, basis="comfort and mould risk", lookback=120),
        # #413: the same check at the other end. 30% is Baler's own limit, as the 60% above is: edit the rule to move it
        _r("ahu_humidity_low", "AHU return air dry",
           "Return air humidity below 30% for 2 hours.",
           ["return air humidity sensor"], "return and air and humidity and sensor", "held(his.lt(30), 120)",
           severity="info", cost=0.0, basis="comfort risk: dry air", lookback=120),
    ]},
    {"key": "vav", "name": "VAV and terminal units", "kinds": ("vav",), "rules": [
        _r("vav_zone_sp", "Zone off setpoint",
           "Zone temperature more than 3°F from its setpoint for an hour while the zone is occupied.",
           ["zone air temp sensor", "zone air temp sp", "occupied sensor (if any)"], "zone and air and temp and sensor",
           f"held((his - sib('zone and air and temp and sp')).abs().gt(3) & occupied() & {VAV_ON}, 60)",
           was=["held((his - sib('zone and air and temp and sp')).abs().gt(3) & occupied(), 60)"],
           cost=0.2, basis="comfort complaints"),
        _r("vav_zone_cold", "Zone too cold", "Zone below 65°F for an hour while occupied and its air handler runs.", ["zone air temp sensor"],
           "zone and air and temp and sensor", f"held(his.lt(65) & occupied() & {VAV_ON}, 60)", was=["held(his.lt(65), 60)"], cost=0.1, basis="comfort complaints"),
        _r("vav_zone_hot", "Zone too warm", "Zone above 80°F for an hour while occupied and its air handler runs.", ["zone air temp sensor"],
           "zone and air and temp and sensor", f"held(his.gt(80) & occupied() & {VAV_ON}, 60)", was=["held(his.gt(80), 60)"], cost=0.1, basis="comfort complaints"),
        _r("vav_flow_sp", "VAV airflow off setpoint",
           "Airflow more than 25% (and 50 cfm) from its setpoint for 30 minutes while the zone is occupied.",
           ["discharge air flow sensor", "discharge air flow sp", "occupied sensor (if any)"],
           "discharge and air and flow and sensor and equipRef->vav",
           "sp = sib('discharge and air and flow and sp')\n"
           "err = (his - sp).abs()\n"
           f"held(err.gt(0.25 * sp.abs()) & err.gt(50) & occupied() & {VAV_ON}, 30)", cost=0.1,
           was=[("sp = sib('discharge and air and flow and sp')\nerr = (his - sp).abs()\n"
                "held(err.gt(0.25 * sp.abs()) & err.gt(50) & occupied(), 30)")], basis="comfort; fan energy"),
        _r("vav_damper_pinned", "VAV damper pinned open",
           "Damper commanded above 95% for an hour: the zone is starved or the box undersized.",
           ["damper cmd"], "damper and cmd and equipRef->vav", f"held(his.gt(95) & {VAV_ON} & {NO_VENT}, 60)", severity="info",
           was=["held(his.gt(95), 60)"],
           cost=0.1, basis="raises duct static for the whole AHU"),
        _r("vav_reheat_cooling", "VAV reheating a zone that is already warm",
           "Reheat valve above 20% while the zone is more than 1°F above setpoint, for 30 minutes.",
           ["reheat valve cmd", "zone air temp sensor", "zone air temp sp"], "reheat and valve and cmd",
           "zat = sib('zone and air and temp and sensor')\n"
           f"held(his.gt(20) & zat.gt(sib('zone and air and temp and sp') + 1) & {VAV_ON}, 30)",
           was=[("zat = sib('zone and air and temp and sensor')\n"
                "held(his.gt(20) & zat.gt(sib('zone and air and temp and sp') + 1), 30)")],
           cost=0.4, basis="about 3 kW of reheat at $0.12/kWh"),
        _r("vav_occupied_no_flow", "Occupied zone with no airflow",
           "The zone reports occupied but airflow is under 10% of setpoint for 30 minutes.",
           ["occupied sensor", "discharge air flow sensor", "discharge air flow sp"],
           "discharge and air and flow and sensor and equipRef->vav",
           "occ = sib('occupied and sensor').fillna(0).astype(float).eq(1)\n"
           "held(occ & his.lt(0.1 * sib('discharge and air and flow and sp')), 30)",
           cost=0.1, basis="comfort and ventilation"),
        _hunt("vav_damper_hunting", "VAV damper hunting", "A VAV damper command", ["damper cmd, 1-minute"],
              "damper and cmd and equipRef->vav", 0.1, "actuator wear; the zone swings with it",
              loop=("zone and air and temp and sp", [])),
        _hunt("vav_zone_oscillation", "Zone temperature oscillating", "Zone temperature",
              ["zone air temp sensor, 1-minute", "its setpoint, damper and reheat cmds, 1-minute"],
              "zone and air and temp and sensor", 0.1, "comfort complaints",
              loop=("zone and air and temp and sp", ["damper and cmd", "reheat and valve and cmd"])),
    ]},
    {"key": "chw", "name": "Chilled water plant", "kinds": ("chiller",), "rules": [
        _r("chw_supply_sp", "Chilled water supply above setpoint",
           "Chilled water leaving more than 2°F above setpoint for 30 minutes while the chiller runs.",
           ["leaving chilled water temp sensor", "leaving chilled water temp sp", "run sensor"],
           "leaving and chilled and water and temp and sensor",
           f"run = {RUN_ON}\n"
           "held(his.gt(sib('leaving and chilled and water and temp and sp') + 2) & run, 30)",
           cost=1.0, basis="comfort risk across every AHU it serves"),
        _r("chw_low_dt", "Chilled water low delta T",
           "Return minus supply below 5°F for an hour while the chiller runs: too much flow for the load.",
           ["leaving chilled water temp sensor", "entering chilled water temp sensor"],
           "leaving and chilled and water and temp and sensor",
           f"run = {RUN_ON}\n"
           "held((sib('entering and chilled and water and temp and sensor') - his).lt(5) & run, 60)",
           cost=2.5, basis="about 20 kW of extra pumping and chiller staging at $0.12/kWh"),
        _r("chw_cond_warm", "Condenser water too warm",
           "Condenser water entering above 90°F for an hour: towers not keeping up.",
           ["entering condenser water temp sensor"], "entering and condenser and water and temp and sensor",
           "held(his.gt(90), 60)", cost=2.0, basis="about 15 kW of lost chiller efficiency"),
        _r("chiller_mismatch", "Chiller enabled but not running (or the reverse)",
           "Chiller run status differs from its enable command for 15 minutes.",
           ["run sensor", "enable cmd"], "run and sensor and equipRef->chiller",
           "cmd = sib('enable and cmd')\nheld(cmd.notna() & his.astype(float).ne(cmd.astype(float)), 15)",
           severity="critical", cost=1.0, basis="a tripped chiller", step=QUICK),
        _cycle("chiller_cycling", "Chiller short cycling", "The chiller", ["run sensor (events or 1-minute)"],
               "run and sensor and equipRef->chiller", 900, 600, 0.5, "compressor wear; a start costs about 5 minutes of full power"),
        _cycle("pump_cycling", "Pump short cycling", "The pump", ["run sensor (events or 1-minute)"],
               "run and sensor and equipRef->pump", 300, 120, 0.1, "motor and starter wear"),
        _cycle("plant_cycling_kw", "Plant equipment short cycling (from power)", "The machine",
               ["elec power sensor on a chiller, pump or boiler, 1-minute"],
               "elec and power and sensor and (equipRef->chiller or equipRef->pump or equipRef->boiler)", 600, 300,
               0.4, "wear and start-up losses", analog=True),
    ]},
    {"key": "hw", "name": "Boilers and hot water", "kinds": ("boiler",), "rules": [
        _r("hw_supply_low", "Hot water supply below setpoint",
           "Hot water leaving more than 10°F below setpoint for 30 minutes while the boiler runs.",
           ["leaving hot water temp sensor", "leaving hot water temp sp", "run sensor"],
           "leaving and hot and water and temp and sensor",
           f"run = {RUN_ON}\n"
           "held(his.lt(sib('leaving and hot and water and temp and sp') - 10) & run, 30)",
           cost=0.5, basis="comfort risk in heating season"),
        _r("hw_low_dt", "Hot water low delta T",
           "Supply minus return below 10°F for 2 hours while firing above 20%.",
           ["leaving hot water temp sensor", "entering hot water temp sensor", "fire rate sensor"],
           "leaving and hot and water and temp and sensor",
           "held((his - sib('entering and hot and water and temp and sensor')).lt(10) & sib('fire and sensor').gt(20), 120)",
           cost=0.8, basis="extra pumping; condensing boilers lose efficiency", lookback=120),
        _r("boiler_warm_weather", "Boiler firing in warm weather",
           "Boiler firing above 10% while it is above 65°F outside, for an hour.",
           ["fire rate sensor", "outside air temp (sensor or weather)"], "fire and sensor and equipRef->boiler",
           "held(his.gt(10) & site_oat().gt(65), 60)", cost=1.5, basis="about 50 kBtu/h of gas at $1/therm"),
        _cycle("boiler_cycling", "Boiler short cycling", "The boiler", ["run sensor (events or 1-minute)"],
               "run and sensor and equipRef->boiler", 600, 300, 0.3, "purge losses and wear"),
    ]},
    {"key": "rtu", "name": "Heat pumps and rooftop units", "kinds": ("rtu", "heatPump"), "rules": [
        _r("rtu_dat_sp", "RTU discharge air off setpoint",
           "Discharge air more than 5°F from setpoint for 30 minutes while the fan runs.",
           ["discharge air temp sensor", "discharge air temp sp"],
           "discharge and air and temp and sensor and (equipRef->rtu or equipRef->heatPump)",
           f"held((his - sib('discharge and air and temp and sp')).abs().gt(5) & {FAN_ON}, 30)",
           cost=0.8, basis="about 6 kW at $0.12/kWh"),
        _r("rtu_heat_cool", "RTU heating and cooling at once",
           "Heating and cooling both commanded for 15 minutes.", ["heat cmd", "cool cmd"],
           "heat and cmd and (equipRef->rtu or equipRef->heatPump)",
           "held(his.astype(float).gt(0) & sib('cool and cmd').astype(float).gt(0), 15)",
           severity="critical", cost=1.0, basis="about 8 kW of opposing heating and cooling"),
        _cycle("rtu_compressor_cycling", "Compressor short cycling", "A compressor",
               ["compressor run sensor (events or 1-minute)"], "compressor and run and sensor", 300, 180, 0.4,
               "compressor wear"),
        _r("hp_aux_heat_mild", "Heat pump on auxiliary heat in mild weather",
           "Auxiliary (resistance) heat on while it is above 40°F outside, for 30 minutes.",
           ["aux heat cmd", "outside air temp (sensor or weather)"], "aux and heat and cmd",
           "held(his.astype(float).gt(0) & site_oat().gt(40), 30)", cost=1.2,
           basis="about 10 kW of resistance heat at $0.12/kWh", kinds=("heatPump",)),
        _r("rtu_fan_24h", "RTU fan running around the clock", "Supply fan on for 24 hours straight.",
           ["fan run sensor"], "fan and run and sensor and (equipRef->rtu or equipRef->heatPump)",
           f"held(his.astype(float).eq(1) & {NO_VENT}, 1440)", lookback=1500, was=["held(his.astype(float).eq(1), 1440)"],
           cost=0.5, basis="about 4 kW overnight"),
    ]},
    {"key": "meter", "name": "Meters and energy", "kinds": ("meter",), "rules": [
        _r("meter_night_load", "High load overnight",
           "Demand between midnight and 5am above 60% of the past week's peak.", ["elec power sensor on a meter"],
           "elec and power and sensor and equipRef->meter",
           f"h = local_hour()\n(h.lt(5) & his.gt(0.6 * raw.rolling('7D').max()) & covered(6) & {NO_VENT}).where(h.lt(5), False)",
           was=["h = local_hour()\n(h.lt(5) & his.gt(0.6 * raw.rolling('7D').max()) & covered(6)).where(h.lt(5), False)"],
           lookback=7 * 1440, cost=3.0, basis="the excess over a normal night base load, at $0.12/kWh"),
        _r("meter_demand_spike", "New demand peak",
           "Demand more than 15% above the highest reading of the past four weeks: a new peak that sets the "
           "month's demand charge.", ["elec power sensor on a meter"],
           "elec and power and sensor and equipRef->meter",
           "his.gt(1.15 * raw.shift(1).rolling('28D').max()) & covered(27)", lookback=28 * 1440, severity="info",
           cost=0.0, basis="a new monthly peak sets the demand charge; see the tariff"),
        _r("meter_pf", "Low power factor", "Power factor below 0.85 for an hour.", ["elec pf sensor"],
           "elec and pf and sensor", "held(his.lt(0.85), 60)", severity="info", cost=0.2,
           basis="utility power factor penalties"),
        _r("meter_voltage", "Voltage out of range",
           "Voltage more than 10% from the past week's median for 15 minutes.", ["elec volt sensor"],
           "elec and volt and sensor", "held((his / raw.rolling('7D').median() - 1).abs().gt(0.1) & covered(1), 15)",
           lookback=7 * 1440, severity="critical", cost=0.0, basis="equipment damage risk", step=300),
        _r("meter_register_back", "Energy register went backwards",
           "A cumulative kWh register reading lower than the one before: a reset, a swap or a bad meter.",
           ["elec energy sensor"], "elec and energy and sensor", "raw.diff().lt(0)", severity="info",
           cost=0.0, basis="energy reports undercount"),
    ]},
    {"key": "sensors", "name": "Sensor health", "kinds": (), "rules": [
        _r("sensor_stale", "Sensor not reporting",
           "The point's reading is no longer valid: nothing stored for " + _validity.allowance_range() + " (the "
           "floor and the multiple are our defaults, not from a standard: the site's validity setting, or this "
           "rule's validity_floor_minutes and validity_factor in its tuning table). A point with one reading ever is "
           "learning its rate: not judged. A change-of-value point holding steady sends nothing, and that isn't a "
           "dead sensor while its equipment reports.",
           ["any sensor with history"], "point and his and sensor", "silent()", lookback=1440, cost=0.0, was=["silent(60)"],
           basis="no data, no analytics for this point", step=300, each=True),
        _r("sensor_flat", "Sensor flatlined",
           "A numeric sensor's value unchanged for 6 hours across at least 12 readings: frozen or disconnected. "
           "A reading held at exactly 0 is a stopped machine (kW, speed, firing rate), not counted.",
           ["numeric sensor with history"], "point and his and sensor and kind==\"Number\"",
           # max - min, not std: a rolling std carries residue from earlier in the frame (7.9e-5 on a value
           # frozen after a noisy month), so a long replay missed what a live minute found
           "w = raw.rolling('6h')\n(w.max() - w.min()).lt(1e-6) & w.count().ge(12) & his.ne(0)", lookback=360,
           severity="info", cost=0.0, basis="no data, no analytics for this point",
           was=["w = raw.rolling('6h')\nw.std().lt(1e-6) & w.count().ge(12) & his.ne(0)"], each=True),
        _r("sensor_temp_range", "Temperature reading impossible",
           "A temperature below -40 or above 250 (°F): a wiring fault or a wrong unit.", ["temp sensor"],
           "temp and sensor and point", "his.lt(-40) | his.gt(250)", severity="info", cost=0.0,
           basis="misleads every rule that uses it", each=True),
        _r("sensor_humidity_range", "Humidity reading impossible", "A humidity below 0% or above 100%.",
           ["humidity sensor"], "humidity and sensor and point", "his.lt(0) | his.gt(100)", severity="info",
           cost=0.0, basis="misleads every rule that uses it", each=True),
    ]},
]

# a rule's kinds: its own, else its pack's (the sensor health pack judges points, not equipment: none)
RULES = {r["key"]: {**r, "pack": p["key"], "pack_name": p["name"], "kinds": tuple(r.get("kinds") or p["kinds"])}
         for p in PACKS for r in p["rules"]}

# The units the pack's limits are written in. A pack rule (its code still the pack's own) reads every point in
# these, converted as read from the point's unit tag (alarms.FRAME_HELPERS): a site trending °C, Pa or L/s is
# judged on the same limits, its history and tags untouched. A difference of two converted temperatures is in Δ°F
# (×1.8 from Δ°C, no offset). A rule a person has edited is judged on its values as stored.
WORKING_UNITS = {"temperature": "°F", "temperature differential": "Δ°F", "pressure": "inH₂O",
                 "volumetric flow": "cfm", "power": "kW"}


# What a rule judged a point at a time may say (per_point): its point's own values (raw, his), its own silence
# (silent: its arguments plain numbers), time windows over its readings (rolling with a time span such as '6h' over
# bare `raw`, or a name assigned from bare `raw`, then a reduction of the window), comparisons and arithmetic of
# these with each other and with numbers. A window counts the frame's rows, a row for a stamp of any point: raw is
# empty (NaN) at the other points' rows, so a window of it sees the point's own readings alone, but `his` (carried
# to every row), a fill of raw, or raw.isna()/notna() is not, and a window over them counts the neighbours' rows
# (review r2 H1). So no window over anything but bare raw. And none longer than the rule's lookback: a replay
# reads the lookback (and a pad) before each piece of its time, and a busy chunk is cut into more pieces than a
# point alone, so a longer window would see less history at a cut among others than alone (review r3 H1b). Nothing
# that reads another point (sib, site_oat, occupied, running...), rows of the frame (diff, shift, a window of N
# rows), every column or the whole time at once (axis=, a reduction not over a window, .T, indexing), and no
# statement but a plain assignment.
_PP_NAMES = frozenset({"raw", "his"})
_PP_OWN_CALLS = frozenset({"silent"})  # (not stale(): no pack rule uses it, so it is not shown to qualify)
_PP_ELEMENTWISE = frozenset({"lt", "gt", "le", "ge", "ne", "eq", "abs", "notna", "isna", "notnull", "isnull",
                             "fillna", "astype", "round", "clip"})
_PP_WINDOW = frozenset({"max", "min", "count", "std", "mean", "sum", "median", "var"})


def per_point(code: str, lookback_min: int | None = None) -> bool:
    """Whether a frame rule's code judges each point on that point's own readings alone (see _PP_* above): its
    answer for a point at a moment comes from the point's readings and the moment, so it may be judged among any
    other points, in chunks of a few (alarms._FRAME). Conservative: anything not known to qualify doesn't. A time
    window is taken only with a span (a fixed time, as pandas reads '6h') no longer than `lookback_min`, the
    rule's lookback; without it, no window."""
    import ast

    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return False
    names: set = set(_PP_NAMES)
    windows: set = set()
    raws: set = {"raw"}  # raw, and names assigned from bare raw (x = raw)

    def within(span) -> bool:  # the window's span fits the lead-in the frame reads before each piece
        if lookback_min is None:
            return False
        try:
            import pandas as pd

            t = pd.Timedelta(span)
        except (ValueError, TypeError):
            return False
        return pd.Timedelta(0) < t <= pd.Timedelta(minutes=int(lookback_min))

    def window(n) -> bool:  # raw.rolling('6h'): a time window over a point's own readings, nothing in between
        return (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "rolling"
                and not n.keywords and len(n.args) == 1 and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, str) and within(n.args[0].value)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id in raws) or (isinstance(n, ast.Name) and n.id in windows)

    def const(n) -> bool:
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            return const(n.operand)
        return isinstance(n, ast.Constant) and isinstance(n.value, (int, float, bool, str, type(None)))

    def expr(n) -> bool:
        if const(n):
            return True
        if isinstance(n, ast.Name):
            return n.id in names
        if isinstance(n, ast.BinOp):
            return isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.BitAnd, ast.BitOr, ast.BitXor)) and \
                expr(n.left) and expr(n.right)
        if isinstance(n, ast.UnaryOp):
            return isinstance(n.op, (ast.Invert, ast.USub, ast.UAdd)) and expr(n.operand)
        if isinstance(n, ast.Compare):
            return expr(n.left) and all(expr(c) for c in n.comparators)
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                return n.func.id in _PP_OWN_CALLS and all(const(a) for a in n.args) and \
                    all(k.arg is not None and const(k.value) for k in n.keywords)
            if not isinstance(n.func, ast.Attribute) or n.keywords:
                return False
            attr, recv = n.func.attr, n.func.value
            if attr in _PP_WINDOW:
                return window(recv) and not n.args
            if attr in _PP_ELEMENTWISE:
                return expr(recv) and all(expr(a) for a in n.args)
        return False

    body = list(tree.body)
    if not body or not isinstance(body[-1], ast.Expr):
        return False
    for st in body:
        if isinstance(st, ast.Expr) and expr(st.value):
            continue
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) and \
                st.targets[0].id not in _PP_NAMES | _PP_OWN_CALLS:
            t = st.targets[0].id
            if window(st.value):
                windows.add(t)
                names.discard(t)
                raws.discard(t)
                continue
            if expr(st.value):
                names.add(t)
                windows.discard(t)
                if isinstance(st.value, ast.Name) and st.value.id in raws:
                    raws.add(t)
                else:
                    raws.discard(t)
                continue
        return False
    return True


def each(rule: dict) -> bool:
    """Whether `rule` is judged a point at a time (#404): a pack rule marked `each` whose code still judges a point
    on its own readings alone (per_point): the pack's code, or a copy edited within what per_point allows (review
    H4: an edited copy of "Sensor flatlined", 6 h -> 4 h, fell back to one frame of every point, and no pass of it
    finished at 600 points). Such a rule's answer for a point comes from that point alone, so the engine judges
    its points in chunks of a few (alarms._FRAME), and a rule over a whole estate needs no more memory than one
    over a building; a point's periods are the ones it has alone (tests/test_single_calcs_each.py). A rule that
    compares points, or one not shown not to, runs in one frame as before."""
    spec = RULES.get(rule.get("pack_rule") or "")
    return bool(spec and spec.get("each") and per_point(rule.get("code") or "", int(rule.get("lookback_min") or 60)))


def working_units(rule: dict) -> dict | None:
    spec = RULES.get(rule.get("pack_rule") or "")
    code = (rule.get("code") or "").strip()
    if spec and code in [spec["code"].strip(), *[w.strip() for w in spec.get("was", [])]]:
        return dict(WORKING_UNITS)
    return None


def applicability(app) -> dict[str, int]:
    """How many points each rule's filter matches here."""
    out = {}
    for key, r in RULES.items():
        try:
            out[key] = len(app.backend.read_filter(r["filter"], 100000))
        except Exception:  # noqa: BLE001 - a filter this backend can't read applies to nothing
            out[key] = 0
    return out


def coverage(app, flt: str, days: float = 7) -> dict:
    """For a rule that needs fast trends: of the points it applies to, how many have trends that can show what it
    looks for, judged on the last `days` of history by the shortest period each can show (4 samples a cycle,
    cycling.sampling): fast, the whole 1.5 to 45 minutes; partial, only the slower end (5-minute data shows 20
    minutes and longer, 1-minute data 4 minutes and longer); coarse, none of it."""
    from baler import haystack_api as ha
    from baler.single import cycling, history

    try:
        recs = app.backend.read_filter(flt, 100000)
    except Exception:  # noqa: BLE001 - a filter this backend can't read applies to nothing
        return {"fast": 0, "partial": 0, "coarse": 0, "empty": 0}
    since = int((time.time() - days * 86400) * 1000)
    out = {"fast": 0, "partial": 0, "coarse": 0, "empty": 0}
    with app.pool.connection() as conn:
        for r in recs:
            ts, _ = history.read_arrays(conn, ha.ref_to_uri(r["id"].id), since, None)
            if len(ts) < 3:
                out["empty"] += 1
                continue
            sm = cycling.sampling(ts / 1000.0)
            # before: any regular trend at 5 minutes or less counted as fast, so 5-minute data was offered as able
            # to see 1.5-minute hunting it can't (rule-engine audit)
            shortest = sm["shortest_period_s"] or 1e9
            out["fast" if shortest <= cycling.P_MIN else "partial" if shortest <= cycling.P_MAX else "coarse"] += 1
    return out


def packs(app) -> list[dict]:
    from baler.single import alarms, fault_cost

    counts = applicability(app)
    installed = {r["pack_rule"]: r["id"] for r in alarms.rules(app) if r.get("pack_rule")}
    return [{"key": p["key"], "name": p["name"],
             "rules": [{**{k: r[k] for k in ("key", "name", "description", "needs", "filter", "severity", "thresholds")},
                        "cost_basis": fault_cost.MODELS.get(r["key"], ([], r["cost_basis"]))[1],
                        "cost_streams": [x[0] for x in fault_cost.MODELS.get(r["key"], ([], ""))[0]],
                        "points": counts[r["key"]], "installed": r["key"] in installed,
                        "rule_id": installed.get(r["key"]), "fast": r["fast"], "step": r["step"],
                        **({"trends": coverage(app, r["filter"])} if r["fast"] and counts[r["key"]] else {})}
                       for r in p["rules"]]} for p in PACKS]


def apply(app, keys: list[str], backfill_days: float = 365) -> dict:
    """Switch the rules on (an ordinary rule each, editable) and backfill
    each over the history stored for the last `backfill_days`."""
    from baler.single import alarms

    unknown = [k for k in keys if k not in RULES]
    if unknown:
        raise ValueError(f"no such rule: {', '.join(unknown)}")
    installed = {r["pack_rule"]: r for r in alarms.rules(app) if r.get("pack_rule")}
    now = time.time()
    start = now - backfill_days * 86400 if backfill_days else None
    out = []
    t0 = time.perf_counter()
    for k in keys:
        spec = RULES[k]
        rule = installed.get(k)
        if rule is None:
            rid = str(uuid.uuid4())
            with app.pool.connection() as conn:
                conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, cost_per_hour, "
                             "form, lookback_min, pack_rule, description) VALUES (?,?,?,?,?,1,?,?,'frame',?,?,?)",
                             (rid, spec["name"], spec["filter"], spec["code"], spec["severity"], now,
                              None, spec["lookback_min"], k, spec["description"]))  # cost: the model's (fault_cost)
            rule = next(r for r in alarms.rules(app) if r["id"] == rid)
        elif not rule.get("calc_id"):
            # a re-install is the pack's, not a person's edit (round-3 review): the pack's code back, the edit mark
            # cleared, so later pack versions upgrade it again. pack_upgraded_at changes in the same UPDATE, which
            # is how the rules_code_edited trigger tells the pack's writes from a person's
            # The code it replaces is kept in the record (round 5: a person's edit was gone for good), and shown
            # with the rule (GET /rules: `replaced`), where the rule editor offers it back (restoring it is an edit)
            with app.pool.connection() as conn, conn.transaction():
                old = conn.execute("SELECT code FROM rules WHERE id = ?", (rule["id"],)).fetchone()[0]
                conn.execute("UPDATE rules SET code = ?, lookback_min = max(coalesce(lookback_min, 0), ?), "
                             "pack_upgraded_at = ?, code_edited_at = NULL WHERE id = ?",
                             (spec["code"], spec["lookback_min"], now, rule["id"]))
                conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES "
                             "(?, ?, 'rule-reinstall', 'system', ?)",
                             (now, f"rule:{rule['id']}", json.dumps(
                                 {"text": f"pack rule {k} installed again: the pack's code",
                                  **({"replaced_code": old} if (old or "").strip() != spec["code"].strip() else {})})))
            rule = next(r for r in alarms.rules(app) if r["id"] == rule["id"])
        res = {"key": k, "rule_id": rule["id"], "name": rule["name"]}
        if start is not None:
            b = alarms.backfill(app, rule, start, now, step_s=900, present=True)  # up to when it began
            res.update({x: b.get(x) for x in ("ok", "stored", "seconds", "points", "error")})
        out.append(res)
    if start is not None:  # the switch-on is done: the live loop looks from now (#396)
        alarms.replays_done(app, [r["rule_id"] for r in out], now)
    on = {r["pack_rule"] for r in alarms.rules(app) if r.get("pack_rule") and r.get("enabled")}
    if start is not None and on <= set(keys):  # every site there now has been checked by every switched-on rule
        _mark(app, _his_points(app))
    return {"rules": out, "seconds": round(time.perf_counter() - t0, 2), "backfill_days": backfill_days}


def replaced(app) -> dict[str, list[dict]]:
    """{rule id: [{ts, code}], newest first}: the code a re-install of its pack rule replaced (a person's edit), kept
    so it can be restored (GET /rules shows it with the rule; saving it back is an ordinary edit)."""
    out: dict[str, list[dict]] = {}
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT ts, entity_uri, detail FROM record_edits WHERE action = 'rule-reinstall' "
                            "ORDER BY ts DESC").fetchall()
    for ts, uri, detail in rows:
        try:
            d = json.loads(detail)
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and d.get("replaced_code"):
            out.setdefault(uri.removeprefix("rule:"), []).append({"ts": ts, "code": d["replaced_code"]})
    return out


SITES_SCHEMA = """CREATE TABLE IF NOT EXISTS rule_pack_sites (
    site_ref TEXT PRIMARY KEY, his_points INTEGER NOT NULL, checked_at REAL NOT NULL)"""
CATCH_UP_DAYS = 365


def _his_points(app) -> dict[str, int]:
    """Each site's points with stored history: what the switched-on pack rules have to check. Counted
    from the history itself, not the `his` tag, which an import carries before any history arrives."""
    from baler import haystack_api as ha

    with app.pool.connection() as conn:
        stored = {r[0] for r in conn.execute("SELECT uri FROM points WHERE last_ts IS NOT NULL")}
    out: dict[str, int] = {}
    for r in app.backend.read_filter("point and siteRef", None):
        ref = getattr(r.get("siteRef"), "id", None)
        if ref and ha.ref_to_uri(r["id"].id) in stored:
            out[ref] = out.get(ref, 0) + 1
    return out


def _mark(app, counts: dict[str, int]) -> None:
    now = time.time()
    with app.pool.connection() as conn:
        for site, n in counts.items():
            conn.execute("INSERT INTO rule_pack_sites (site_ref, his_points, checked_at) VALUES (?,?,?) "
                         "ON CONFLICT (site_ref) DO UPDATE SET his_points = excluded.his_points, "
                         "checked_at = excluded.checked_at", (site, n, now))


def catch_up(app, backfill_days: float = CATCH_UP_DAYS) -> dict:
    """Portfolio audit 1: a site that arrives after the packs were switched on (an import, the record
    editor, a source pulled, a mapped controller) gets them too. The live rules see its new data
    anyway; this replays each switched-on pack rule over the site's stored history, once, and again
    when the site gains points with history. Only that site's faults are replaced."""
    from baler.single import alarms

    rules = [r for r in alarms.rules(app) if r.get("pack_rule") and r.get("enabled")]
    if not rules:
        return {"sites": {}}
    counts = _his_points(app)
    with app.pool.connection() as conn:
        done = dict(conn.execute("SELECT site_ref, his_points FROM rule_pack_sites").fetchall())
    due = {s: n for s, n in counts.items() if n > done.get(s, 0)}
    now = time.time()
    out = {}
    for site, n in due.items():
        res = [alarms.backfill(app, r, now - backfill_days * 86400, now, step_s=900, site=site, present=True)
               for r in rules]
        alarms.replays_done(app, [r["id"] for r in rules], now, site)  # this site's catch-up is done: its own (#396)
        out[site] = {"rules": len(rules), "stored": sum(x.get("stored") or 0 for x in res),
                     "errors": [x.get("error") for x in res if not x.get("ok")]}
        _mark(app, {site: n})  # a rule that failed is the rule's to fix; the next new point tries again
    return {"sites": out}


def start(app, every: float = 600.0) -> None:
    import threading

    def loop():
        while not app._stop.wait(every):
            try:
                got = catch_up(app)
                for site, r in got["sites"].items():
                    print(f"rule packs: {site} checked by {r['rules']} rules, {r['stored']} faults found"
                          + (f", errors: {r['errors']}" if r["errors"] else ""), flush=True)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                print(f"rule packs: {exc}", flush=True)
    threading.Thread(target=write_guard.machine_target("engine", loop), name="rule-packs", daemon=True).start()


def drop_flat_costs(app) -> int:
    """Pack rules switched on before fault_cost carried the old flat figure per hour; where it is still
    that figure, nobody chose it: clear it, so the equipment-sized model prices the fault. A figure
    a person changed stays theirs."""
    n = 0
    with app.pool.connection() as conn:
        for k, r in RULES.items():
            n += conn.execute("UPDATE rules SET cost_per_hour = NULL WHERE pack_rule = ? AND cost_per_hour = ?",
                              (k, r["cost_per_hour"])).rowcount
    return n


def upgrade_installed(app) -> list[str]:
    """Installed pack rules still on an earlier form of the pack's code (one of the rule's `was`) take the current
    code: the migration that goes with the rule-engine audit's gates (review M9). The shared helpers (occupied(),
    the carry, units) changed under the stored code anyway, so an old form would run with half the fix.

    Only the code changes; the lookback is raised to the pack's if it is shorter, never lowered; the name,
    description and severity stay the person's (review round 2, item 2). A rule is upgraded only from a form
    in `was` (so once per pack version), and never one whose code a person changed (`code_edited_at`, set by the
    rules_code_edited trigger): a deliberate edit back to an old form sticks, until the rule is installed again
    from the pack (apply), which clears it. Each upgrade is a `rule-upgrade`
    row in record_edits. A rule moved to a periods calc gets the pack's code as a pending version of its calc,
    accepted by a person as any version is (upgrade_moved). Returns the rules changed."""
    changed = []
    now = time.time()
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, pack_rule, code, lookback_min FROM rules WHERE pack_rule IS NOT NULL "
                            "AND calc_id IS NULL AND code_edited_at IS NULL").fetchall()
        for rid, key, code, look in rows:
            spec = RULES.get(key)
            if not spec or (code or "").strip() not in [w.strip() for w in spec.get("was", [])]:
                continue
            new_look = max(int(look or 0), int(spec["lookback_min"]))
            with conn.transaction():
                conn.execute("UPDATE rules SET code = ?, lookback_min = ?, pack_upgraded_at = ? WHERE id = ?",
                             (spec["code"], new_look, now, rid))
                conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES "
                             "(?, ?, 'rule-upgrade', 'system', ?)",
                             (now, f"rule:{rid}", f"pack rule {key}: code brought up to the pack's (gates, not-judged)"
                              + (f"; lookback {look} -> {new_look} min" if new_look != (look or 0) else "")))
            changed.append(rid)
    return changed + upgrade_moved(app)


def upgrade_moved(app) -> list[str]:
    """Pack rules moved to a periods calc whose live definition is still the move's (no version saved since) and
    an earlier form of the pack's code: the pack's code as a pending version, shown beside the live one until a
    person accepts it (calc_versions: nothing goes live unaccepted). Once per calc (record_edits
    `calc-upgrade`). Returns "calc:<id>" for each."""
    import json

    from baler.single import calc_versions, calcs

    out = []
    now = time.time()
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, v.version, v.definition, v.note FROM calcs c JOIN calc_versions v ON "
                            "v.calc_id = c.id AND v.version = c.version WHERE c.shape = 'periods'").fetchall()
        for cid, ver, defn, note in rows:
            d = json.loads(defn)
            spec = RULES.get(d.get("pack_rule") or "")
            if (not spec or not str(note or "").startswith("moved from rule")
                    or (d.get("expr") or "").strip() not in [w.strip() for w in spec.get("was", [])]):
                continue
            if conn.execute("SELECT 1 FROM record_edits WHERE entity_uri = ? AND action = 'calc-upgrade'",
                            (f"calc:{cid}",)).fetchone():
                continue
            nd = {**d, "expr": spec["code"], "lookback_min": max(int(d.get("lookback_min") or 0), int(spec["lookback_min"]))}
            why = f"pack rule {d['pack_rule']}: the pack's code (gates, not-judged), to accept"
            with conn.transaction():
                v = conn.execute("SELECT max(version) FROM calc_versions WHERE calc_id = ?", (cid,)).fetchone()[0] + 1
                conn.execute("INSERT INTO calc_versions (calc_id, version, definition, state, saved_by, saved_at, note) "
                             "VALUES (?, ?, ?, 'pending', 'system', ?, ?)", (cid, v, json.dumps(nd), now, why))
                calc_versions.open_pending(conn, cid, v, why, auto_accept=False, who="system")
                calcs.audit_calc(conn, cid, "version-created", "system", {"state": "pending", "upgrade": d["pack_rule"]},
                                 version=v, before={"expr": d["expr"]}, after={"expr": nd["expr"]}, reason=why)
                conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES "
                             "(?, ?, 'calc-upgrade', 'system', ?)", (now, f"calc:{cid}", why))
            out.append(f"calc:{cid}")
    return out


def _says_points(flt: str) -> str:
    """A point filter in words: "discharge and air and temp and sp and equipRef->ahu" is "discharge air temp sp"."""
    import re

    f = re.sub(r"\(\s*equipRef->\w+(\s+or\s+equipRef->\w+)*\s*\)", "", flt)
    f = re.sub(r"(and\s+)?equipRef->\w+", "", f)
    f = re.sub(r"\bpoint\b", "", f)
    return " ".join(w for w in re.split(r"\s+and\s+|\s+", f) if w and w != "and").strip()


_KIND_REF = re.compile(r"equipRef->(\w+)")
_SIB = re.compile(r"sib\('([^']+)'\)(\.fillna)?")


def kinds(key: str | None, flt: str | None = None) -> tuple[str, ...]:
    """The kinds of equipment a rule judges (#466), a property of the rule, never a list of rule names: the kinds its
    filter names (`flt`, the filter it runs with; else its pack's filter: equipRef->ahu), else, for a pack rule, its
    own or its pack's (PACKS "kinds"). () for a rule about points wherever they are (the sensor health pack, a rule
    a person wrote whose filter names no kind of equipment): such a rule never makes a unit judged."""
    spec = RULES.get(key or "") or {}
    for f in (flt, spec.get("filter")):
        got = tuple(dict.fromkeys(_KIND_REF.findall(f or "")))
        if got:
            return got
    return tuple(spec.get("kinds") or ())


def point_filter(flt: str) -> str:
    """A rule's target filter without its equipment part: what a point of the unit has to match."""
    return re.sub(r"\s*and\s*\(?equipRef->\w+(\s*or\s*equipRef->\w+)*\)?", "", flt or "").strip()


def sibs_needed(code: str | None) -> list[str]:
    """The filters a rule's code reads beside its target with sib() and has no fallback for (.fillna): without a
    point matching one on the unit, the rule can't run on it."""
    return sorted({f for f, fill in _SIB.findall(code or "") if not fill})


def needs(key: str) -> tuple[tuple[str, ...], list[str]]:
    """(the equipment kinds a pack rule judges, the sibling point filters its code reads with sib())."""
    spec = RULES[key]
    return kinds(key), _SIB_ANY.findall(spec["code"])


_SIB_ANY = re.compile(r"sib\('([^']+)'\)")


def sibs_read(code: str | None) -> list[str]:
    """Every filter a rule's code reads beside its target with sib(), with a fallback or not (#474: a point it
    reads is a point its result depends on)."""
    return sorted(set(_SIB_ANY.findall(code or "")))


# #456: what each frame helper (alarms.FRAME_HELPERS) reads beside the rule's target, for a finding's evidence. Every
# public helper is listed (a test walks the real list, so a new one fails until it is here). None: it reads no other
# point (the target's own readings, or tags: ventilation_required's criticalVentilation and primaryFunction, whose
# absence is an answer, not a gap). Otherwise where the point it reads is: "own" (the same unit), "supplier" (the
# unit's air handler: airRef, else ahuRef), "site" (the unit's site), "status" (a run status: the unit's own, or with
# air=True its air handler's where it has one), and for the helpers that read fixed filters of their own, the kind.
HELPER_READS = {
    "sib": "own", "upstream": "supplier", "site_oat": "site", "running": "status", "occupied": "occupancy",
    "hunting_frame": "loop", "short_cycles": "run status",
    "held": None, "stale": None, "silent": None, "reversals": None, "changes": None, "covered": None,
    "local_hour": None, "ventilation_required": None,
}


@functools.cache
def _fixed_reads(helper: str) -> tuple:
    """The filters a frame helper reads of its own accord (the string, or the FAN_STATUS / RUN_STATUS name, it passes
    to _read, _sib, sib or _status), read from alarms.FRAME_HELPERS itself, in the order it reads them."""
    import ast

    from baler.single import alarms

    for node in ast.parse(alarms.FRAME_HELPERS).body:
        if isinstance(node, ast.FunctionDef) and node.name == helper:
            return tuple(c.args[0].value if isinstance(c.args[0], ast.Constant) else c.args[0].id
                         for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                         and c.func.id in ("_read", "_sib", "sib", "_status") and c.args
                         and isinstance(c.args[0], (ast.Constant, ast.Name)))
    return ()


def _filters_of(node) -> tuple[str, ...] | None:
    """A helper's filter argument as written: a string, a tuple or list of them, or FAN_STATUS / RUN_STATUS."""
    import ast

    from baler.single.fault_dates import _helper_filters

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    if isinstance(node, ast.Name) and node.id in ("FAN_STATUS", "RUN_STATUS"):
        return _helper_filters(node.id)
    if isinstance(node, (ast.Tuple, ast.List)) and node.elts and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return tuple(e.value for e in node.elts)
    return None


def _status_words(flts: tuple[str, ...]) -> str:
    from baler.single.fault_dates import _helper_filters

    return ("supply fan status" if flts == _helper_filters("FAN_STATUS") else
            "run status" if flts == _helper_filters("RUN_STATUS") else _says_points(flts[0]))


def inputs(code: str | None) -> list[dict]:
    """#456: every input a frame rule's code reads beside its target, from the code itself (parsed, so any quoting or
    spacing reads the same): each {"input": words, "filters", "on": own | air | supplier | site, "blocks": whether the
    rule can't judge without it, "alone": read on its own somewhere (else only as one of "alt": groups of sources that
    stand in for one another: sib(...).fillna(site_oat()), occupied()'s sensor else fan status), "if_missing": what its absence means when it doesn't block, "optional": the
    optional component's name (OPTIONAL_COMPONENTS), "unread": why it can't be checked (a filter not written out)}."""
    import ast

    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return [{"input": "the rule's inputs", "filters": [], "on": "own", "blocks": True, "alt": None,
                 "if_missing": None, "optional": None, "unread": "the rule's code could not be read"}]
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def alt_of(call):
        """The fillna() call this helper call stands in or falls back in, when the other side is a helper too."""
        p = parent.get(call)
        if isinstance(p, ast.Attribute) and p.attr == "fillna" and isinstance(parent.get(p), ast.Call):
            other = parent[p].args[0] if parent[p].args else None
        elif isinstance(p, ast.Call) and isinstance(p.func, ast.Attribute) and p.func.attr == "fillna" and call in p.args:
            other = p.func.value
        else:
            return None, None
        if isinstance(other, ast.Call) and isinstance(other.func, ast.Name) and HELPER_READS.get(other.func.id):
            return id(parent[p] if isinstance(p, ast.Attribute) else p), None
        if isinstance(other, ast.Constant):
            return None, f"the rule reads none as {other.value!r}"
        return None, None

    out: dict[tuple, dict] = {}

    def add(flts, on, blocks, words=None, alt=None, if_missing=None, unread=None):
        flts = tuple(flts or ())
        k = (on, flts) if flts else (on, unread, len(out))
        row = out.setdefault(k, {"input": words or (_says_points(flts[0]) if flts else "an input"), "filters": list(flts),
                                 "on": on, "blocks": False, "alone": False, "alt": [], "if_missing": None,
                                 "unread": unread, "optional": _optional(flts[0]) if len(flts) == 1 and on == "own" else None})
        row["blocks"] |= blocks
        if alt is None:
            row["alone"] = True
            row["if_missing"] = row["if_missing"] or if_missing
        else:
            row["alt"].append(alt)

    calls = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and HELPER_READS.get(n.func.id)), key=lambda n: (n.lineno, n.col_offset))
    for node in calls:
        name, kw = node.func.id, {k.arg: k.value for k in node.keywords if k.arg}

        def arg(i, k, node=node, kw=kw):
            return node.args[i] if len(node.args) > i else kw.get(k)
        alt, default = alt_of(node)
        say = f"{name}()'s filter is not written out in the rule's code"
        if name in ("sib", "upstream"):
            flts = _filters_of(arg(0, "flt"))
            on = HELPER_READS[name]
            words = f"{_says_points(flts[0])} on its air handler" if flts and on == "supplier" else None
            add(flts, on, True, words or (None if flts else f"an input read with {name}()"), alt, default,
                None if flts else say)
        elif name == "site_oat":
            add(_fixed_reads(name)[:1], "site", True, "the site's outside air temp (a sensor or weather)", alt, default)
        elif name == "running":
            flts = _filters_of(arg(0, "flt"))
            air = arg(1, "air")
            air = isinstance(air, ast.Constant) and bool(air.value)
            words = (_status_words(flts) + (" (its air handler's, where it has one)" if air else "")) if flts else \
                "a run status read with running()"
            add(flts, "air" if air else "own", True, words, alt, default, None if flts else say)
        elif name == "occupied":
            occ, fan = _fixed_reads(name)[:2]
            group = ("occupied", id(node))
            add((occ,), "own", True, _says_points(occ), group)
            add(_filters_of(ast.Name(fan)), "air", True, _status_words(_filters_of(ast.Name(fan))) +
                " (its air handler's, where it has one)", group)
        elif name == "hunting_frame":
            sp, outs = arg(1, "setpoint"), arg(2, "outputs")
            if sp is not None and not (isinstance(sp, ast.Constant) and sp.value is None):
                flts = _filters_of(sp)
                add(flts, "own", False, None, None, "judged without it: a swing the setpoint drives is not named",
                    None if flts else say)
            if outs is not None:
                flts = _filters_of(outs)
                for f in flts or ():
                    add((f,), "own", False, None, None, "judged without it: a swing this output doesn't share is "
                                                        "not left out as a disturbance")
                if flts is None:
                    add((), "own", False, "the loop outputs", unread=say)
        elif name == "short_cycles":
            analog = arg(3, "analog")
            if isinstance(analog, ast.Constant) and analog.value:
                add(_fixed_reads(name)[:1], "own", False, None, None, "none: judged on this reading (with one, the run "
                                                                     "status is judged instead)")
    return list(out.values())


def as_shipped(key: str | None, code: str | None) -> bool:
    """Whether a rule's code is still the pack rule `key`'s own test: the pack's code now, or one of its earlier
    forms (`was`). A person's edit to the code makes it another test; a setting changed through the pack's own
    parameters (its tuning overrides) leaves the code as it is, so it still counts (#474: a point is stuck only on
    the evidence of "Sensor flatlined" as shipped)."""
    spec = RULES.get(key or "")
    if not spec or code is None:
        return False
    return code.strip() in {c.strip() for c in (spec["code"], *spec.get("was", []))}


def can_run(flt: str, code: str | None, point_markers: list, has_target: bool | None = None) -> dict:
    """THE one answer (#466) to "can this rule run on a unit with these points": Tagging (tagbase.runnable), Today
    and Alarms (unit_health) ask it. `flt` the rule's target filter, `code` its code, `point_markers` a set of
    markers for each of the unit's points; `has_target` whether a point of the unit matches the filter, when the
    caller has read the filter itself (the store's answer, not this marker test). {"runs": bool, "missing":
    [filters, the optional components' apart], "lacking": [every filter it lacks], "why": words, "not_applicable":
    component names}. A missing optional component (OPTIONAL_COMPONENTS) makes the rule not applicable to the unit,
    not a gap: "runs" False, "missing" empty."""
    got = _can_run(flt, code, frozenset(frozenset(m) for m in point_markers), has_target)
    return {**got, "missing": list(got["missing"]), "lacking": list(got["lacking"]),
            "not_applicable": list(got["not_applicable"])}


@functools.lru_cache(maxsize=65536)
def _can_run(flt: str, code: str | None, point_markers: frozenset, has_target: bool | None) -> dict:
    """can_run, worked out once for each rule and each set of points: units built alike share the answer (a census
    of thousands of units asks it for every rule about each one's kind)."""
    from baler.single.tagbase import matches

    base = point_filter(flt)
    tgt = has_target if has_target is not None else any(matches(set(m), base) for m in point_markers)
    lack = ([] if tgt else [base]) + [f for f in sibs_needed(code) if not any(matches(set(m), f) for m in point_markers)]
    opt = [c for c in (_optional(f) for f in lack) if c]
    missing = [f for f in lack if not _optional(f)]
    if missing:
        why = f"insufficient points ({', '.join(_says_points(f) for f in missing)})"
    elif opt:
        why = "; ".join(not_applicable_reason(c) for c in opt)
    else:
        why = None
    return {"runs": not lack, "missing": tuple(missing), "lacking": tuple(lack), "why": why,
            "not_applicable": tuple(opt)}


# Components a unit may simply not have (a cooling-only VAV has no reheat valve; an AHU without an economizer no
# outside air damper): a rule that looks for one on a unit without it is "not applicable", not "not judged" (round-3
# review, the orchestrator's call). One table; the point filter (as a rule writes it) -> the component's name.
OPTIONAL_COMPONENTS = {
    "reheat and valve and cmd": "reheat valve",
    "heat and valve and cmd": "heating valve",
    "outside and air and damper and cmd": "outside air (economizer) damper",
    "humidifier and cmd": "humidifier",
    "preheat and valve and cmd": "preheat valve",
}


def _optional(flt: str) -> str | None:
    words = {w for w in flt.replace("(", " ").replace(")", " ").split() if w not in ("and",) and "->" not in w}
    for f, name in OPTIONAL_COMPONENTS.items():
        if set(f.split(" and ")) == words:
            return name
    return None


def not_applicable_reason(name: str) -> str:
    return f"not applicable: no {name} point (if it has one, it isn't pointed)"


def register(app) -> None:
    from baler.single.app import json_body, require, send_json

    with app.pool.connection() as conn:
        conn.execute(SITES_SCHEMA)
    drop_flat_costs(app)
    upgrade_installed(app)

    @app.route("GET", "/rules/packs")
    def get_packs(h, app, path, query, body):
        if require(h, app):
            send_json(h, 200, packs(app))

    @app.route("POST", "/rules/packs/apply")
    def post_apply(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        req = json_body(h)
        keys = req.get("rules")
        days = req.get("backfill_days", 365)
        if not isinstance(keys, list) or not keys or not isinstance(days, (int, float)) or not 0 <= days <= 800:
            send_json(h, 400, {"error": "send {rules: [rule keys], backfill_days: 0 to 800}"})
            return
        try:
            send_json(h, 200, apply(app, [str(k) for k in keys], float(days)))
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
