"""
Rule packs for single-node Baler: fault rules grouped by equipment type,
switched on a pack at a time, each run over the history already stored so a
new or migrated site shows its faults and their cost in its first hour.

Every rule here is a frame rule (alarms.py): one pandas expression over a
whole period, a time-by-point frame that is True (or a message) where the
point is in fault. The same code is the live check (its last row) and the
backfill (all of it), so a year replays in one pass. A rule sees:

    points      the records its filter matches (one column of `his` each)
    his, raw    their history: values carried forward / as stored
    sib(f)      the same equip's point matching filter f, lined up with his
    site_oat()  each point's site's outside air temperature (a sensor, else weather)
    held(c, m)  c true for the whole of the last m minutes
    stale(m)    no stored sample in the last m minutes
    reversals(m, deadband), changes(m)   direction / on-off changes in the last m minutes
    occupied()  the equip's occupancy sensor, true where occupied (true where it has none)
    covered(d)  true once a point has d days of stored history (rolling windows filled)
    local_hour()                          each row's hour of the day, local

Units: temperatures in °F, pressures in inH2O, as most US sites trend; a
site in °C edits the numbers (the rule is then its own, an ordinary rule).

Costs are a default basis per hour of fault, stated in each rule ("about 15
kW of heating and cooling fighting, at $0.12/kWh") and editable per rule;
they make the fault list rankable, not a bill. Compose's commissioning
checks (GL36-style economizer, hunting) and Haystack conventions were the
starting point; SkySpark ships no rule library, its integrators bring one.

    GET  /rules/packs                      the packs, each rule with how many points it applies to here
    POST /rules/packs/apply {rules: [key], backfill_days: 365}   switch rules on and run them over history (admin)
"""

from __future__ import annotations

import time
import uuid

FAN_ON = "sib('discharge and air and fan and run and sensor').fillna(1).astype(bool)"


# Judged every 15 minutes unless the rule says otherwise. A rule whose alarm is only useful quickly (a unit off
# when it should run, a failed sensor, a safety limit) is judged more often: its step (seconds) is shorter.
QUICK = 60


def _r(key, name, desc, needs, flt, code, severity="warning", cost=0.0, basis="", lookback=60, fast=False, was=(),
       step=900):
    # was: the rule's earlier code, so a copy installed before a fix is known as the pack's, not as edited
    return {"key": key, "name": name, "description": desc, "needs": needs, "filter": flt, "code": code,
            "severity": severity, "cost_per_hour": cost, "cost_basis": basis, "lookback_min": lookback,
            "fast": fast, "was": list(was), "step": step}


HUNT = ("Spectral: over sliding windows the trend is detrended and tapered, and one period has to stand well above "
        "the rest of the spectrum and explain most of the movement, in three windows in a row. Setpoint steps, "
        "start-ups, daily patterns, sensor noise and a valve held at 0 or 100 don't count. Needs 1-minute or "
        "change-of-value trends; a 15-minute trend is reported as too coarse to judge.")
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
            f"{min_off // 60} minutes. A single trip and restart, or staging with proper run times, is not cycling."
            + (" From kW or speed, on equipment with no run status." if analog else ""))
    return _r(key, name, desc, needs, flt,
              f"short_cycles(min_on={min_on}, min_off={min_off}{', analog=True' if analog else ''})",
              cost=cost, basis=basis, lookback=120, fast=True)


PACKS: list[dict] = [
    {"key": "ahu", "name": "Air handlers", "rules": [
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
           "held(his.gt(10) & sib('cool and valve and cmd').gt(10), 30)",
           severity="critical", cost=1.8, basis="about 15 kW of opposing heating and cooling at $0.12/kWh"),
        _r("ahu_econ_missed", "AHU not using free cooling",
           "Cooling valve above 10% while it is 2°F or more cooler outside than the return air (and above 45°F), "
           "but the outside air damper is below 50%, for 30 minutes.",
           ["cool valve cmd", "outside air temp", "return air temp sensor", "outside air damper cmd"],
           "cool and valve and cmd and equipRef->ahu",
           "oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
           "rat = sib('return and air and temp and sensor')\n"
           "held(his.gt(10) & oat.lt(rat - 2) & oat.gt(45) & sib('outside and air and damper and cmd').lt(50), 30)",
           cost=1.2, basis="about 10 kW of mechanical cooling that outside air could do, at $0.12/kWh"),
        _r("ahu_excess_oa", "AHU bringing in hot outside air",
           "Outside air damper above 50% while it is 2°F or more warmer outside than the return air and the unit "
           "is cooling, for 30 minutes.",
           ["outside air damper cmd", "outside air temp", "return air temp sensor", "cool valve cmd"],
           "outside and air and damper and cmd and equipRef->ahu",
           "oat = sib('outside and air and temp and sensor').fillna(site_oat())\n"
           "held(his.gt(50) & oat.gt(sib('return and air and temp and sensor') + 2) & sib('cool and valve and cmd').gt(10), 30)",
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
           "held(his.astype(float).eq(1), 1440)", lookback=1500,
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
           "held(his.gt(95) & dat.gt(sib('discharge and air and temp and sp') + 2), 120)",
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
    ]},
    {"key": "vav", "name": "VAV and terminal units", "rules": [
        _r("vav_zone_sp", "Zone off setpoint",
           "Zone temperature more than 3°F from its setpoint for an hour while the zone is occupied.",
           ["zone air temp sensor", "zone air temp sp", "occupied sensor (if any)"], "zone and air and temp and sensor",
           "held((his - sib('zone and air and temp and sp')).abs().gt(3) & occupied(), 60)",
           cost=0.2, basis="comfort complaints"),
        _r("vav_zone_cold", "Zone too cold", "Zone below 65°F for an hour.", ["zone air temp sensor"],
           "zone and air and temp and sensor", "held(his.lt(65), 60)", cost=0.1, basis="comfort complaints"),
        _r("vav_zone_hot", "Zone too warm", "Zone above 80°F for an hour.", ["zone air temp sensor"],
           "zone and air and temp and sensor", "held(his.gt(80), 60)", cost=0.1, basis="comfort complaints"),
        _r("vav_flow_sp", "VAV airflow off setpoint",
           "Airflow more than 25% (and 50 cfm) from its setpoint for 30 minutes while the zone is occupied.",
           ["discharge air flow sensor", "discharge air flow sp", "occupied sensor (if any)"],
           "discharge and air and flow and sensor and equipRef->vav",
           "sp = sib('discharge and air and flow and sp')\n"
           "err = (his - sp).abs()\n"
           "held(err.gt(0.25 * sp.abs()) & err.gt(50) & occupied(), 30)", cost=0.1, basis="comfort; fan energy"),
        _r("vav_damper_pinned", "VAV damper pinned open",
           "Damper commanded above 95% for an hour: the zone is starved or the box undersized.",
           ["damper cmd"], "damper and cmd and equipRef->vav", "held(his.gt(95), 60)", severity="info",
           cost=0.1, basis="raises duct static for the whole AHU"),
        _r("vav_reheat_cooling", "VAV reheating a zone that is already warm",
           "Reheat valve above 20% while the zone is more than 1°F above setpoint, for 30 minutes.",
           ["reheat valve cmd", "zone air temp sensor", "zone air temp sp"], "reheat and valve and cmd",
           "zat = sib('zone and air and temp and sensor')\n"
           "held(his.gt(20) & zat.gt(sib('zone and air and temp and sp') + 1), 30)",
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
    {"key": "chw", "name": "Chilled water plant", "rules": [
        _r("chw_supply_sp", "Chilled water supply above setpoint",
           "Chilled water leaving more than 2°F above setpoint for 30 minutes while the chiller runs.",
           ["leaving chilled water temp sensor", "leaving chilled water temp sp", "run sensor"],
           "leaving and chilled and water and temp and sensor",
           "run = sib('run and sensor').fillna(1).astype(float).eq(1)\n"
           "held(his.gt(sib('leaving and chilled and water and temp and sp') + 2) & run, 30)",
           cost=1.0, basis="comfort risk across every AHU it serves"),
        _r("chw_low_dt", "Chilled water low delta T",
           "Return minus supply below 5°F for an hour while the chiller runs: too much flow for the load.",
           ["leaving chilled water temp sensor", "entering chilled water temp sensor"],
           "leaving and chilled and water and temp and sensor",
           "run = sib('run and sensor').fillna(1).astype(float).eq(1)\n"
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
    {"key": "hw", "name": "Boilers and hot water", "rules": [
        _r("hw_supply_low", "Hot water supply below setpoint",
           "Hot water leaving more than 10°F below setpoint for 30 minutes while the boiler runs.",
           ["leaving hot water temp sensor", "leaving hot water temp sp", "run sensor"],
           "leaving and hot and water and temp and sensor",
           "run = sib('run and sensor').fillna(1).astype(float).eq(1)\n"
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
    {"key": "rtu", "name": "Heat pumps and rooftop units", "rules": [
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
           basis="about 10 kW of resistance heat at $0.12/kWh"),
        _r("rtu_fan_24h", "RTU fan running around the clock", "Supply fan on for 24 hours straight.",
           ["fan run sensor"], "fan and run and sensor and (equipRef->rtu or equipRef->heatPump)",
           "held(his.astype(float).eq(1), 1440)", lookback=1500, cost=0.5, basis="about 4 kW overnight"),
    ]},
    {"key": "meter", "name": "Meters and energy", "rules": [
        _r("meter_night_load", "High load overnight",
           "Demand between midnight and 5am above 60% of the past week's peak.", ["elec power sensor on a meter"],
           "elec and power and sensor and equipRef->meter",
           "h = local_hour()\n(h.lt(5) & his.gt(0.6 * raw.rolling('7D').max()) & covered(6)).where(h.lt(5), False)",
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
    {"key": "sensors", "name": "Sensor health", "rules": [
        _r("sensor_stale", "Sensor not reporting",
           "No reading stored for an hour, or for three times as long as the point usually goes quiet if that is "
           "longer: a change-of-value point holding steady sends nothing, and that isn't a dead sensor.",
           ["any sensor with history"], "point and his and sensor", "silent(60)", lookback=1440, cost=0.0,
           basis="no data, no analytics for this point", step=300),
        _r("sensor_flat", "Sensor flatlined",
           "A numeric sensor's value unchanged for 6 hours across at least 12 readings: frozen or disconnected. "
           "A reading held at exactly 0 is a stopped machine (kW, speed, firing rate), not counted.",
           ["numeric sensor with history"], "point and his and sensor and kind==\"Number\"",
           # max - min, not std: a rolling std carries residue from earlier in the frame (7.9e-5 on a value
           # frozen after a noisy month), so a long replay missed what a live minute found
           "w = raw.rolling('6h')\n(w.max() - w.min()).lt(1e-6) & w.count().ge(12) & his.ne(0)", lookback=360,
           severity="info", cost=0.0, basis="no data, no analytics for this point",
           was=["w = raw.rolling('6h')\nw.std().lt(1e-6) & w.count().ge(12) & his.ne(0)"]),
        _r("sensor_temp_range", "Temperature reading impossible",
           "A temperature below -40 or above 250 (°F): a wiring fault or a wrong unit.", ["temp sensor"],
           "temp and sensor and point", "his.lt(-40) | his.gt(250)", severity="info", cost=0.0,
           basis="misleads every rule that uses it"),
        _r("sensor_humidity_range", "Humidity reading impossible", "A humidity below 0% or above 100%.",
           ["humidity sensor"], "humidity and sensor and point", "his.lt(0) | his.gt(100)", severity="info",
           cost=0.0, basis="misleads every rule that uses it"),
    ]},
]

RULES = {r["key"]: {**r, "pack": p["key"], "pack_name": p["name"]} for p in PACKS for r in p["rules"]}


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
    """For a rule that needs fast trends: of the points it applies to, how many have trends that can
    show what it looks for (1-minute or change-of-value), judged on the last `days` of history."""
    from baler import haystack_api as ha
    from baler.single import cycling, history

    try:
        recs = app.backend.read_filter(flt, 100000)
    except Exception:  # noqa: BLE001 - a filter this backend can't read applies to nothing
        return {"fast": 0, "coarse": 0, "empty": 0}
    since = int((time.time() - days * 86400) * 1000)
    out = {"fast": 0, "coarse": 0, "empty": 0}
    with app.pool.connection() as conn:
        for r in recs:
            ts, _ = history.read_arrays(conn, ha.ref_to_uri(r["id"].id), since, None)
            if len(ts) < 3:
                out["empty"] += 1
                continue
            sm = cycling.sampling(ts / 1000.0)
            out["fast" if sm["irregular"] or (sm["median_s"] or 1e9) <= 300 else "coarse"] += 1
    return out


def packs(app) -> list[dict]:
    from baler.single import alarms, fault_cost

    counts = applicability(app)
    installed = {r["pack_rule"]: r["id"] for r in alarms.rules(app) if r.get("pack_rule")}
    return [{"key": p["key"], "name": p["name"],
             "rules": [{**{k: r[k] for k in ("key", "name", "description", "needs", "filter", "severity")},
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
        res = {"key": k, "rule_id": rule["id"], "name": rule["name"]}
        if start is not None:
            b = alarms.backfill(app, rule, start, now, step_s=900)
            res.update({x: b.get(x) for x in ("ok", "stored", "seconds", "points", "error")})
        out.append(res)
    on = {r["pack_rule"] for r in alarms.rules(app) if r.get("pack_rule") and r.get("enabled")}
    if start is not None and on <= set(keys):  # every site there now has been checked by every switched-on rule
        _mark(app, _his_points(app))
    return {"rules": out, "seconds": round(time.perf_counter() - t0, 2), "backfill_days": backfill_days}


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
        res = [alarms.backfill(app, r, now - backfill_days * 86400, now, step_s=900, site=site) for r in rules]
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
    threading.Thread(target=loop, name="rule-packs", daemon=True).start()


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


def register(app) -> None:
    from baler.single.app import json_body, require, send_json

    with app.pool.connection() as conn:
        conn.execute(SITES_SCHEMA)
    drop_flat_costs(app)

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
