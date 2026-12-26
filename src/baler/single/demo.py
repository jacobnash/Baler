"""A demo site whose history follows a control sequence, with faults planted
at known times: the data the rule packs' first run is judged against.

A synthetic dataset that draws every point on its own from season, hour
and noise (as tests/synthetic_dataset.py does) is right for timing reads
and wrong for fault rules: its heating and cooling valves overlap most of the year, so
"heating and cooling at once" fires on every AHU. Here the points come from
one simple simulation per site:

* outside air: season, day and a slow random walk;
* schedule: weekdays 06:00 to 19:00 occupied, fans start at 05:00;
* AHU: discharge setpoint reset from 55°F (warm) to 65°F (cold), an
  economizer that mixes to setpoint minus 2°F of fan heat, minimum 20%
  outside air, then a heating or a cooling valve (never both) for the rest;
* VAV: zones held at 72°F occupied and floating toward 68 to 76°F with a
  45-minute lag otherwise; flow and reheat follow the load;
* plant: chillers staged on cooling load, boilers on outside air, pumps
  with the chillers; a meter that adds it all up.

Planted faults (PLANTED), each on one equip for a stated window: an AHU
heating valve stuck at 40% in late spring (heating and cooling fight), an outside air
damper stuck at minimum (free cooling missed), a leaking heating valve in
summer (cooling saturates, discharge air high), a frozen return air sensor,
a zone sensor that stops reporting, and a chiller enabled but tripped.
Everything else is clean, so a rule that fires on it is a false positive.

The meter's use against outside air is a V near 40°F, not a cooling line: the
20 % minimum outside air acts as an economizer low limit, so below about 27°F
the mixed air is warmer than the discharge setpoint and the chillers run more
the colder it gets; from about 30 to 50°F the economizer carries the load.
Real buildings with an economizer lockout do this. The baseline finds a
cooling balance point near 41°F and notes it as unusually low (QA portfolio
audit 8); the history is left as it is.

    from baler.single import demo
    planted = demo.build(app)            # records and a year of history
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from baler.single import write_guard

TZ, IANA = "New_York", "America/New_York"
YEAR = 2026
STEP_MIN = 15
SEED = 7

M = {"_kind": "marker"}


def _ref(bid):
    return {"_kind": "ref", "val": bid}


# (suffix, dis, kind, unit, markers)
AHU = [("dat", "Discharge Air Temp", "Number", "°F", "discharge air temp sensor"),
       ("datsp", "Discharge Air Temp Setpoint", "Number", "°F", "discharge air temp sp"),
       ("rat", "Return Air Temp", "Number", "°F", "return air temp sensor"),
       ("mat", "Mixed Air Temp", "Number", "°F", "mixed air temp sensor"),
       ("oat", "Outside Air Temp", "Number", "°F", "outside air temp sensor"),
       ("dap", "Duct Static Pressure", "Number", "inH₂O", "discharge air pressure sensor"),
       ("dapsp", "Duct Static Pressure Setpoint", "Number", "inH₂O", "discharge air pressure sp"),
       ("sfs", "Supply Fan Status", "Bool", None, "discharge air fan run sensor"),
       ("sfc", "Supply Fan Command", "Bool", None, "discharge air fan run cmd"),
       ("sfspd", "Supply Fan Speed", "Number", "%", "discharge air fan speed sensor"),
       ("ccv", "Cooling Valve", "Number", "%", "cool valve cmd"),
       ("hcv", "Heating Valve", "Number", "%", "heat valve cmd"),
       ("oad", "Outside Air Damper", "Number", "%", "outside air damper cmd"),
       ("rah", "Return Air Humidity", "Number", "%RH", "return air humidity sensor"),
       ("filt", "Filter Differential Pressure", "Number", "inH₂O", "filter pressure sensor")]
VAV = [("zat", "Zone Air Temp", "Number", "°F", "zone air temp sensor"),
       ("zatsp", "Zone Air Temp Setpoint", "Number", "°F", "zone air temp sp"),
       ("flow", "Discharge Air Flow", "Number", "cfm", "discharge air flow sensor"),
       ("flowsp", "Discharge Air Flow Setpoint", "Number", "cfm", "discharge air flow sp"),
       ("dmp", "Damper Position", "Number", "%", "damper cmd"),
       ("rhv", "Reheat Valve", "Number", "%", "reheat valve cmd"),
       ("occ", "Zone Occupied", "Bool", None, "occupied sensor")]
CHILLER = [("chwst", "Chilled Water Supply Temp", "Number", "°F", "leaving chilled water temp sensor"),
           ("chwrt", "Chilled Water Return Temp", "Number", "°F", "entering chilled water temp sensor"),
           ("chwsp", "Chilled Water Setpoint", "Number", "°F", "leaving chilled water temp sp"),
           ("kw", "Chiller Power", "Number", "kW", "elec power sensor"),
           ("run", "Chiller Run", "Bool", None, "run sensor"),
           ("cmd", "Chiller Enable", "Bool", None, "enable cmd"),
           ("cwst", "Condenser Water Supply Temp", "Number", "°F", "entering condenser water temp sensor"),
           ("load", "Chiller Load", "Number", "%", "load sensor")]
PUMP = [("run", "Pump Run", "Bool", None, "run sensor"),
        ("spd", "Pump Speed", "Number", "%", "speed sensor"),
        ("dp", "Differential Pressure", "Number", "psi", "water pressure sensor"),
        ("kw", "Pump Power", "Number", "kW", "elec power sensor")]
BOILER = [("hwst", "Hot Water Supply Temp", "Number", "°F", "leaving hot water temp sensor"),
          ("hwrt", "Hot Water Return Temp", "Number", "°F", "entering hot water temp sensor"),
          ("hwsp", "Hot Water Setpoint", "Number", "°F", "leaving hot water temp sp"),
          ("run", "Boiler Run", "Bool", None, "run sensor"),
          ("fire", "Firing Rate", "Number", "%", "fire rate sensor"),
          ("gas", "Gas Flow", "Number", "ft³/h", "gas flow sensor")]
METER = [("kw", "Demand", "Number", "kW", "elec power sensor"),
         ("kwh", "Energy", "Number", "kWh", "elec energy sensor"),
         ("v", "Voltage", "Number", "V", "elec volt sensor"),
         ("pf", "Power Factor", "Number", "_", "elec pf sensor")]

SITE, SITE_DIS = "d1", "Demo Hospital"
AHUS, VAVS, CHILLERS, BOILERS = 4, 5, 2, 2


def _local(day: str) -> float:
    return pd.Timestamp(day, tz=IANA).timestamp()


# rule key -> (equip bid, point bid or None, window start, end, what was planted)
PLANTED = [
    ("ahu_heat_cool", "d1.ahu2", None, "2026-05-18", "2026-06-08",
     "heating valve stuck at 40% in late spring: the cooling valve opens to hold discharge air"),
    ("ahu_econ_missed", "d1.ahu3", None, "2026-04-13", "2026-05-11",
     "outside air damper stuck at its 20% minimum through a mild spring"),
    ("ahu_cool_saturated", "d1.ahu4", None, "2026-06-15", "2026-07-15",
     "heating valve leaking 10°F of heat in summer: cooling saturates on hot afternoons"),
    ("sensor_flat", "d1.ahu1", "d1.ahu1.rat", "2026-10-05", "2026-10-19", "return air sensor frozen at 71.8°F"),
    ("sensor_stale", "d1.ahu1.vav03", "d1.ahu1.vav03.zat", "2026-11-02", "2026-11-09",
     "zone sensor stops reporting for a week"),
    ("chiller_mismatch", "d1.ch2", None, "2026-08-10", "2026-08-12", "chiller 2 enabled but tripped"),
]
# what else a planted fault is expected to set off on its own equip (not a false positive)
CONSEQUENCES = {"ahu_cool_saturated": ["ahu_dat_sp"]}


def _q(val, unit):
    return {"_kind": "number", "val": val, "unit": unit}


# nameplate ratings, for fault cost (baler.single.fault_cost): a 90,000 ft² hospital, about 300 ft² a ton.
# coolingCapacity and heatingCapacity are Haystack tags; designAirFlow and ratedPower are this install's own
RATINGS = {
    "ahu": {"coolingCapacity": _q(60, "tonref"), "heatingCapacity": _q(600, "kBtu/h"), "designAirFlow": _q(20000, "cfm")},
    "vav": {"heatingCapacity": _q(20, "kBtu/h"), "designAirFlow": _q(800, "cfm")},
    "ch": {"coolingCapacity": _q(200, "tonref"), "ratedPower": _q(130, "kW")},
    "blr": {"heatingCapacity": _q(1500, "kBtu/h")},
    "pump": {"ratedPower": _q(15, "hp")},
}


def records() -> list[dict]:
    out: list[dict] = [{"id": _ref(SITE), "bid": SITE, "dis": SITE_DIS, "site": M, "tz": TZ,
                        "area": {"_kind": "number", "val": 90000, "unit": "ft²"}, "geoCity": "Boston", "geoCountry": "US",
                        "weatherSimulated": M}]
    equips: list[tuple[str, list]] = []

    def equip(bid, dis, markers, extra=None):
        out.append({"id": _ref(bid), "bid": bid, "dis": dis, "equip": M, "siteRef": _ref(SITE),
                    **{m: M for m in markers.split()}, **(extra or {})})

    for a in range(1, AHUS + 1):
        ahu = f"{SITE}.ahu{a}"
        equip(ahu, f"AHU-{a}", "ahu airHandlingEquip", RATINGS["ahu"])
        equips.append((ahu, AHU))
        for v in range(1, VAVS + 1):
            vav = f"{ahu}.vav{v:02d}"
            equip(vav, f"VAV-{a}-{v:02d}", "vav terminalUnit airTerminalUnit", {"airRef": _ref(ahu), **RATINGS["vav"]})
            equips.append((vav, VAV))
    for kind, n, spec, markers in (("ch", CHILLERS, CHILLER, "chiller"), ("pump", CHILLERS, PUMP, "pump chilled water"),
                                   ("blr", BOILERS, BOILER, "boiler hot water"), ("mtr", 1, METER, "meter elec siteMeter")):
        for i in range(1, n + 1):
            bid = f"{SITE}.{kind}{i}"
            equip(bid, f"{kind.upper()}-{i}", markers, RATINGS.get(kind))
            equips.append((bid, spec))
    for bid, spec in equips:
        for suffix, dis, kind, unit, markers in spec:
            rec = {"id": _ref(f"{bid}.{suffix}"), "bid": f"{bid}.{suffix}", "dis": f"{bid.split('.', 1)[1].upper()} {dis}",
                   "point": M, "his": M, "kind": kind, "tz": TZ, "equipRef": _ref(bid), "siteRef": _ref(SITE),
                   **{m: M for m in markers.split()}}
            if unit:
                rec["unit"] = unit
            out.append(rec)
    return out


_STEP = [STEP_MIN]  # the step simulate() is running at, minutes


def _walk(rng, n, sigma, keep):
    """A slow random walk pulled back to zero (AR(1)); sigma and keep are per 15 minutes."""
    r = _STEP[0] / 15
    sigma, keep = sigma * math.sqrt(r), keep ** r
    e = rng.normal(0, sigma, n)
    x = np.empty(n)
    acc = 0.0
    for i in range(n):
        acc = keep * acc + e[i]
        x[i] = acc
    return x


def _lag(target, minutes):
    """First-order lag of each column toward `target` (time by column)."""
    k = 1 - np.exp(-_STEP[0] / minutes)
    out = np.empty_like(target)
    cur = target[0].copy()
    for i in range(len(target)):
        cur += k * (target[i] - cur)
        out[i] = cur
    return out


def _between(t, a, b):
    return (t >= _local(a)) & (t < _local(b))


def simulate(start: datetime | None = None, end: datetime | None = None, seed: int = SEED,
             step_min: int = STEP_MIN) -> tuple[np.ndarray, dict]:
    """(epoch seconds, {point bid: values}); NaN where a point stored nothing."""
    start = start or datetime(YEAR, 1, 1, tzinfo=timezone.utc)
    end = end or min(datetime(YEAR + 1, 1, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
    _STEP[0] = step_min
    idx = pd.date_range(pd.Timestamp(start).tz_convert("UTC").ceil(f"{step_min}min"), pd.Timestamp(end).tz_convert("UTC"),
                        freq=f"{step_min}min", inclusive="left")
    t = ((idx - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(np.int64)
    loc = idx.tz_convert(IANA)
    n = len(t)
    rng = np.random.default_rng(seed)
    hour = loc.hour.values + loc.minute.values / 60
    weekday = loc.day_of_week.values < 5
    season = -np.cos(2 * np.pi * (loc.day_of_year.values - 20) / 365.0)  # -1 late January, +1 late July
    oat = 52 + 24 * season + 8 * np.sin(2 * np.pi * (hour - 9) / 24) + _walk(rng, n, 0.6, 0.995)
    occ = weekday & (hour >= 6) & (hour < 19)
    fan = weekday & (hour >= 5) & (hour < 19)
    v: dict[str, np.ndarray] = {}

    def noise(s):
        return rng.normal(0, s, n)

    cool_load = np.zeros(n)
    heat_load = np.zeros(n)
    fan_kw = np.zeros(n)
    for a in range(1, AHUS + 1):
        b = f"{SITE}.ahu{a}"
        rat_true = np.where(fan, 72.5 + 0.8 * season, 70 + 4 * season) + _walk(rng, n, 0.05, 0.98)
        datsp = np.clip(65 - (oat - 40) * 0.5, 55, 65)
        target = datsp - 2  # mixed air target: setpoint less fan heat
        damper_stuck = _between(t, *PLANTED[1][3:5]) if b == "d1.ahu3" else np.zeros(n, bool)
        leak = np.where(_between(t, *PLANTED[2][3:5]), 10.0, 0.0) if b == "d1.ahu4" else 0.0
        stuck_heat = _between(t, *PLANTED[0][3:5]) if b == "d1.ahu2" else np.zeros(n, bool)
        heat_extra = leak + np.where(stuck_heat, 40 / 100 * 15, 0.0)
        target = target - heat_extra  # the loop sees discharge air, so it mixes lower to offset unwanted heat
        econ = (oat < rat_true - 1) & ~damper_stuck
        oaf = np.where(econ, np.clip((rat_true - target) / np.maximum(rat_true - oat, 0.1), 0.2, 1.0), 0.2)
        mat_true = oaf * oat + (1 - oaf) * rat_true
        need = mat_true + 2 - datsp + heat_extra  # >0: cooling, <0: heating (°F across the coil)
        ccv_raw = np.clip(need / 26 * 100, 0, 100)
        hcv = np.where(need < -0.3, np.clip(-need / 15 * 100, 0, 100), 0.0)
        ccv = np.where(need > 0.3, ccv_raw, 0.0)
        hcv = np.where(stuck_heat, 40.0, hcv)
        short = np.maximum(need - 26, 0)  # cooling the coil couldn't do
        dat = np.where(fan, datsp + short + noise(0.35), rat_true - 3 + noise(0.3))
        on = fan.astype(float)
        v[f"{b}.dat"] = dat
        v[f"{b}.datsp"] = datsp
        rat = rat_true + noise(0.15)
        if b == "d1.ahu1":
            rat = np.where(_between(t, *PLANTED[3][3:5]), 71.8, rat)
        v[f"{b}.rat"] = rat
        v[f"{b}.mat"] = np.where(fan, mat_true, rat_true - 1) + noise(0.3)
        v[f"{b}.oat"] = oat + noise(0.3)
        v[f"{b}.dap"] = on * 1.5 + noise(0.04)
        v[f"{b}.dapsp"] = np.full(n, 1.5)
        v[f"{b}.sfs"] = fan.copy()
        v[f"{b}.sfc"] = fan.copy()
        load = np.clip(np.abs(need) / 20, 0, 1)
        v[f"{b}.sfspd"] = on * (40 + 45 * load) + noise(0.8) * on
        v[f"{b}.ccv"] = on * ccv
        # with the fan off the outside air damper is shut (0 % is right), but below 38 °F the heating valve
        # opens to keep the coil from freezing: 30 % at 29 °F, up to 60 % (QA B10 saw everything at 0 % at 29 °F)
        freeze = (1 - on) * np.clip((38 - oat) / 18 * 60, 0, 60)
        v[f"{b}.hcv"] = on * hcv + freeze
        heat_load += freeze / 100 * 0.25
        v[f"{b}.oad"] = on * oaf * 100
        v[f"{b}.rah"] = 42 + 9 * season + noise(1.5)
        days = (t - t[0]) / 86400
        v[f"{b}.filt"] = 0.45 + 0.35 * ((days + 23 * a) % 90) / 90 + 0.1 * on + noise(0.01)
        cool_load += on * ccv / 100
        heat_load += on * hcv / 100
        fan_kw += on * (15 + 25 * load)
        # VAVs on this AHU
        for z in range(1, VAVS + 1):
            q = f"{b}.vav{z:02d}"
            free = 72 - 4 * (season < 0) * (-season) + 4 * (season > 0) * season
            zat = _lag(np.where(fan, 72.0, free)[:, None], 45)[:, 0] + noise(0.15)
            zload = np.clip((oat - 55) / 35, 0, 1) * 0.7 + 0.3 * occ
            flowsp = np.where(fan, 150 + 450 * zload, 0.0)
            flow = np.maximum(flowsp * (1 + noise(0.03)) + noise(3), 0)
            v[f"{q}.zat"] = zat
            if q == "d1.ahu1.vav03":
                v[f"{q}.zat"] = np.where(_between(t, *PLANTED[4][3:5]), np.nan, zat)
            v[f"{q}.zatsp"] = np.full(n, 72.0)
            v[f"{q}.flow"] = flow
            v[f"{q}.flowsp"] = flowsp
            v[f"{q}.dmp"] = np.clip(flow / 700 * 100, 0, 100)
            v[f"{q}.rhv"] = np.where(occ, np.clip((50 - oat) * 1.5, 0, 60), 0.0)
            v[f"{q}.occ"] = occ.copy()
            heat_load += v[f"{q}.rhv"] / 100 * 0.1
    # chilled water: chiller 1 leads on any cooling, chiller 2 lags above half the plant
    frac = np.clip(cool_load / AHUS, 0, 1)
    lead = frac > 0.02
    lag = frac > 0.5
    lag = _lag(lag.astype(float)[:, None], 30)[:, 0] > 0.5  # no short cycling
    trip = _between(t, *PLANTED[5][3:5])
    for i, cmd in ((1, lead), (2, lag)):
        c = f"{SITE}.ch{i}"
        run = cmd & ~trip if i == 2 else cmd.copy()
        share = np.where(lag & run, frac / 2, frac) if i == 1 else np.where(run, frac / 2, 0)
        if i == 1:
            share = np.where(lag & trip, frac, share)  # the lead carries the plant while the lag is tripped
        r = run.astype(float)
        chwst = np.where(run, 44 + noise(0.3), 52 + 6 * season + noise(0.3))
        v[f"{c}.chwst"] = chwst
        v[f"{c}.chwrt"] = np.where(run, chwst + 6 + 6 * np.clip(share * 2, 0, 1), chwst + noise(0.2))
        v[f"{c}.chwsp"] = np.full(n, 44.0)
        v[f"{c}.kw"] = r * (60 + 240 * np.clip(share * 2, 0, 1)) + r * noise(2)
        v[f"{c}.run"] = run
        v[f"{c}.cmd"] = cmd.copy()
        v[f"{c}.cwst"] = np.where(run, 72 + 12 * np.clip(share * 2, 0, 1), 65 + 10 * season) + noise(0.5)
        v[f"{c}.load"] = r * np.clip(np.clip(share * 200, 0, 98) + noise(0.8), 0, 100)
        p = f"{SITE}.pump{i}"
        v[f"{p}.run"] = run.copy()
        v[f"{p}.spd"] = r * (55 + 35 * np.clip(share * 2, 0, 1)) + r * noise(1)
        v[f"{p}.dp"] = r * 15 + noise(0.2)
        v[f"{p}.kw"] = r * (8 + 10 * np.clip(share * 2, 0, 1) + noise(0.2))
    chiller_kw = v[f"{SITE}.ch1.kw"] + v[f"{SITE}.ch2.kw"] + v[f"{SITE}.pump1.kw"] + v[f"{SITE}.pump2.kw"]
    # hot water: boilers on below 60°F outside (and while any reheat or heating coil calls), lag below 30°F
    heat_on = _lag((oat < 60).astype(float)[:, None], 60)[:, 0] > 0.5
    for i, cmd in ((1, heat_on), (2, heat_on & (_lag((oat < 30).astype(float)[:, None], 60)[:, 0] > 0.5))):
        bo = f"{SITE}.blr{i}"
        r = cmd.astype(float)
        fire = r * np.clip(np.clip((62 - oat) * 1.6, 15, 98) + noise(0.8), 0, 100)
        hwst = np.where(cmd, 160 + noise(1.2), 110 + 10 * season + noise(1))
        v[f"{bo}.hwst"] = hwst
        v[f"{bo}.hwrt"] = np.where(cmd, hwst - 12 - 8 * fire / 100, hwst - 1 + noise(0.3))
        v[f"{bo}.hwsp"] = np.full(n, 160.0)
        v[f"{bo}.run"] = cmd.copy()
        v[f"{bo}.fire"] = fire
        v[f"{bo}.gas"] = fire * 12 + r * noise(4)
    kw = 240 + 220 * occ + fan_kw + chiller_kw + noise(6)
    v[f"{SITE}.mtr1.kw"] = kw
    v[f"{SITE}.mtr1.kwh"] = np.round(np.cumsum(kw * step_min / 60), 2)
    v[f"{SITE}.mtr1.v"] = 480 + noise(1.5)
    v[f"{SITE}.mtr1.pf"] = 0.93 + noise(0.006)
    for k, x in v.items():
        if x.dtype != bool:
            v[k] = np.round(x.astype(float), 3)
    return t, v


# ------------------------------------------------------------ 1-minute fortnight: hunting and short cycling

FAST_START, FAST_END = "2026-12-01", "2026-12-15"
# (rule, point bid, start, end, period s or None, amplitude or None, loop kind or None)
FAST_PLANTED = [
    ("ahu_valve_hunting", "d1.ahu1.oad", "2026-12-02 08:00", "2026-12-04 18:00", 300, 12.0, "hunting"),
    ("ahu_dat_hunting", "d1.ahu1.dat", "2026-12-02 08:00", "2026-12-04 18:00", 300, 0.6, "hunting"),
    ("ahu_static_hunting", "d1.ahu2.dap", "2026-12-03 10:00", "2026-12-10 12:00", 120, 0.12, "hunting"),
    ("ahu_fan_hunting", "d1.ahu2.sfspd", "2026-12-03 10:00", "2026-12-10 12:00", 120, 6.0, "hunting"),
    ("vav_damper_hunting", "d1.ahu1.vav01.dmp", "2026-12-09 07:00", "2026-12-09 18:00", 720, 18.0, "output hunting"),
    ("vav_zone_oscillation", "d1.ahu1.vav02.zat", "2026-12-10 07:00", "2026-12-11 18:00", 1800, 0.8, "hunting"),
    ("vav_damper_hunting", "d1.ahu2.vav01.dmp", "2026-12-14 08:00", "2026-12-14 16:00", 120, 4.0, "output hunting"),
    ("ahu_valve_hunting", "d1.ahu3.oad", "2026-12-01 08:00", "2026-12-01 17:00", 720, 5.0, "output hunting"),
    ("vav_zone_oscillation", "d1.ahu2.vav03.zat", "2026-12-08 08:00", "2026-12-08 17:00", 900, 0.9, "setpoint-driven"),
    ("chiller_cycling", "d1.ch1.run", "2026-12-03 13:00", "2026-12-03 17:00", None, None, None),
    ("boiler_cycling", "d1.blr1.run", "2026-12-10 00:00", "2026-12-11 00:00", None, None, None),
]
# not faults, on purpose: none of these may fire
FAST_NOT_FAULTS = [
    ("setpoint step and settling", "d1.ahu4.dat", "2026-12-02 10:00", "2026-12-02 15:00"),
    ("a disturbance: the zone swings at 20 minutes while its damper holds", "d1.ahu2.vav02.zat",
     "2026-12-07 08:00", "2026-12-07 17:00"),
    ("noisy zone sensor", "d1.ahu4.vav01.zat", FAST_START, FAST_END),
    ("outside air damper held at 100%", "d1.ahu4.oad", "2026-12-03 10:00", "2026-12-03 16:00"),
    ("chiller staging, proper run times", "d1.ch2.run", "2026-12-04 08:00", "2026-12-04 18:00"),
    ("boiler trips once and restarts", "d1.blr2.run", "2026-12-11 06:00", "2026-12-11 18:00"),
]
# 2-minute oscillations need faster than 1-minute samples: these are trended by change of value
FAST_COV = {"d1.ahu2.dap": 0.01, "d1.ahu2.sfspd": 0.5, "d1.ahu2.vav01.dmp": 1.0}


def _wave(t, period, amp, a, b, shape="sine", on=None):
    ph = 2 * np.pi * (t - a) / period
    y = np.sin(ph) if shape == "sine" else (2 / np.pi) * np.arcsin(np.sin(ph))
    m = (t >= a) & (t < b)
    if on is not None:
        m &= on
    return np.where(m, amp * y, 0.0)


def _w(t, a, b):
    return (t >= _local(a)) & (t < _local(b))


def plant_fast(t: np.ndarray, v: dict, seed: int = SEED + 1) -> dict:
    """The planted 1-minute cases, on a fortnight simulated at 1 minute (changes `v` in place).
    Returns {bid: (t, x)} for the points trended by change of value."""
    rng = np.random.default_rng(seed)
    fan1, fan2, fan3 = (v[f"d1.ahu{i}.sfs"].astype(bool) for i in (1, 2, 3))
    occ = v["d1.ahu1.vav02.occ"].astype(bool)

    def lt(x):
        return _local(x)
    # AHU-1: outside air damper loop hunting at 5 minutes, discharge air swinging with it
    a, b = lt("2026-12-02 08:00"), lt("2026-12-04 18:00")
    v["d1.ahu1.oad"] = np.clip(np.maximum(v["d1.ahu1.oad"], 30 * fan1) + _wave(t, 300, 12, a, b, on=fan1), 0, 100)
    v["d1.ahu1.dat"] = v["d1.ahu1.dat"] + _wave(t + 40, 300, 0.6, a, b, on=fan1)
    # 2-minute waves alias away on a 1-minute grid, so these are added on a 10-second grid in _cov
    fast_waves = {"d1.ahu2.dap": [], "d1.ahu2.sfspd": [], "d1.ahu2.vav01.dmp": []}
    # AHU-2: duct static and fan speed hunting at 2 minutes, in 2-hour bursts on three days
    for day in ("2026-12-03", "2026-12-08", "2026-12-10"):
        a, b = lt(f"{day} 10:00"), lt(f"{day} 12:00")
        fast_waves["d1.ahu2.dap"].append((0, 120, 0.12, a, b))
        fast_waves["d1.ahu2.sfspd"].append((20, 120, 6.0, a, b))
    # VAV-1-01 damper at 12 minutes, triangle (a limit cycle), one day
    a, b = lt("2026-12-09 07:00"), lt("2026-12-09 18:00")
    v["d1.ahu1.vav01.dmp"] = np.clip(v["d1.ahu1.vav01.dmp"] + _wave(t, 720, 18, a, b, "tri"), 0, 100)
    # VAV-1-02 zone at 30 minutes with its reheat valve, two occupied days
    a, b = lt("2026-12-10 07:00"), lt("2026-12-11 18:00")
    v["d1.ahu1.vav02.zat"] = v["d1.ahu1.vav02.zat"] + _wave(t + 300, 1800, 0.8, a, b, on=occ)
    v["d1.ahu1.vav02.rhv"] = np.clip(v["d1.ahu1.vav02.rhv"] + _wave(t, 1800, 20, a, b, on=occ), 0, 100)
    # VAV-2-01 damper: small 2-minute bursts, 45 minutes each
    for h in ("08:00", "10:00", "13:00", "15:00"):
        a = lt(f"2026-12-14 {h}")
        fast_waves["d1.ahu2.vav01.dmp"].append((0, 120, 4.0, a, a + 2700))
    # AHU-3 outside air damper at 12 minutes, small and noisy
    a, b = lt("2026-12-01 08:00"), lt("2026-12-01 17:00")
    v["d1.ahu3.oad"] = np.clip(np.maximum(v["d1.ahu3.oad"], 30 * fan3) + _wave(t, 720, 5, a, b, on=fan3)
                               + np.where(fan3, rng.normal(0, 1.5, len(t)), 0), 0, 100)
    # a disturbance: VAV-2-02's zone swings at 20 minutes while its damper holds
    a, b = lt("2026-12-07 08:00"), lt("2026-12-07 17:00")
    v["d1.ahu2.vav02.zat"] = v["d1.ahu2.vav02.zat"] + _wave(t, 1200, 0.8, a, b)
    # setpoint-driven: VAV-2-03's setpoint swings at 15 minutes (bad reset logic); the zone follows
    a, b = lt("2026-12-08 08:00"), lt("2026-12-08 17:00")
    v["d1.ahu2.vav03.zatsp"] = v["d1.ahu2.vav03.zatsp"] + _wave(t, 900, 1.0, a, b)
    v["d1.ahu2.vav03.zat"] = v["d1.ahu2.vav03.zat"] + _wave(t - 60, 900, 0.9, a, b)
    v["d1.ahu2.vav03.dmp"] = np.clip(v["d1.ahu2.vav03.dmp"] + _wave(t - 120, 900, 8, a, b), 0, 100)
    # chiller 1 short cycling: 4 minutes on, 6 off, for 4 hours
    a, b = lt("2026-12-03 13:00"), lt("2026-12-03 17:00")
    cyc = ((t - a) % 600) < 240
    _run(v, "ch1", np.where((t >= a) & (t < b), cyc, v["d1.ch1.run"]), rng)
    # boiler 1 short cycling: 8 on, 7 off, all day
    a, b = lt("2026-12-10 00:00"), lt("2026-12-11 00:00")
    _boil(v, "blr1", np.where((t >= a) & (t < b), ((t - a) % 900) < 480, v["d1.blr1.run"]), rng)
    # not faults: a setpoint step on AHU-4 and its damped settling (6-minute natural period, zeta 0.3)
    a, b = lt("2026-12-02 10:00"), lt("2026-12-02 14:00")
    step = np.where((t >= a) & (t < b), -5.0, 0.0)
    v["d1.ahu4.datsp"] = v["d1.ahu4.datsp"] + step
    wn, z = 2 * np.pi / 360, 0.3
    wd = wn * math.sqrt(1 - z * z)
    for t0, size in ((a, -5.0), (b, 5.0)):
        s_ = np.clip(t - t0, 0, None)
        resp = np.exp(-z * wn * s_) * (np.cos(wd * s_) + z / math.sqrt(1 - z * z) * np.sin(wd * s_))
        v["d1.ahu4.dat"] = v["d1.ahu4.dat"] - np.where(t >= t0, size * resp, 0.0)
    v["d1.ahu4.dat"] = v["d1.ahu4.dat"] + step
    v["d1.ahu4.vav01.zat"] = v["d1.ahu4.vav01.zat"] + rng.normal(0, 0.4, len(t))
    v["d1.ahu4.oad"] = np.where(_w(t, "2026-12-03 10:00", "2026-12-03 16:00") & v["d1.ahu4.sfs"].astype(bool),
                                100.0, v["d1.ahu4.oad"])
    a, b = lt("2026-12-04 08:00"), lt("2026-12-04 18:00")
    _run(v, "ch2", np.where((t >= a) & (t < b), ((t - a) % 3900) < 2700, v["d1.ch2.run"]), rng)
    a, b = lt("2026-12-11 06:00"), lt("2026-12-11 18:00")
    trip = _w(t, "2026-12-11 10:00", "2026-12-11 10:03")
    _boil(v, "blr2", np.where((t >= a) & (t < b), ~trip, v["d1.blr2.run"]), rng)
    for k, x in v.items():
        if x.dtype != bool:
            v[k] = np.round(x.astype(float), 3)
    gate = {"d1.ahu2.dap": fan2, "d1.ahu2.sfspd": fan2}
    return {bid: _cov(t, v[bid], inc, fast_waves[bid], gate.get(bid)) for bid, inc in FAST_COV.items()}


def _run(v, c, run, rng):
    run = run.astype(bool)
    n = len(run)
    v[f"d1.{c}.run"] = run
    v[f"d1.{c}.cmd"] = run.copy()
    v[f"d1.{c}.chwst"] = np.where(run, 44 + rng.normal(0, 0.3, n), v[f"d1.{c}.chwst"])
    v[f"d1.{c}.chwrt"] = np.where(run, v[f"d1.{c}.chwst"] + 7, v[f"d1.{c}.chwrt"])
    v[f"d1.{c}.kw"] = np.where(run, 150 + rng.normal(0, 2, n), 0.0)
    v[f"d1.{c}.load"] = np.where(run, 50 + rng.normal(0, 0.8, n), 0.0)
    p = c.replace("ch", "pump")
    v[f"d1.{p}.run"] = run.copy()
    v[f"d1.{p}.spd"] = np.where(run, 70 + rng.normal(0, 1, n), 0.0)
    v[f"d1.{p}.kw"] = np.where(run, 12 + rng.normal(0, 0.2, n), 0.0)
    v[f"d1.{p}.dp"] = np.where(run, 15, 0) + rng.normal(0, 0.2, n)


def _boil(v, b, run, rng):
    run = run.astype(bool)
    n = len(run)
    fire = np.where(run, np.clip(np.maximum(v[f"d1.{b}.fire"], 40) + rng.normal(0, 0.8, n), 0, 100), 0.0)
    v[f"d1.{b}.run"] = run
    v[f"d1.{b}.fire"] = fire
    v[f"d1.{b}.gas"] = fire * 12 + np.where(run, rng.normal(0, 4, n), 0)
    v[f"d1.{b}.hwst"] = np.where(run, 160 + rng.normal(0, 1.2, n), v[f"d1.{b}.hwst"])
    v[f"d1.{b}.hwrt"] = np.where(run, v[f"d1.{b}.hwst"] - 12 - 8 * fire / 100, v[f"d1.{b}.hwrt"])


def _cov(t, x, inc, waves=(), on=None, heartbeat=900.0, fine_s=10.0):
    """A change-of-value trend of a signal: the 1-minute simulation on a 10-second grid, plus the
    fast waves (shift, period, amplitude, start, end) computed at that resolution, sent when it moves
    by `inc` or every `heartbeat` seconds."""
    tf = np.arange(t[0], t[-1] + 60, fine_s)
    xf = np.interp(tf, t, x)
    if on is not None:  # the waves only while the equipment runs
        on = np.interp(tf, t, on.astype(float)) > 0.5
    for sh, per, amp, a, b in waves:
        xf = xf + _wave(tf + sh, per, amp, a, b, on=on)
    keep = [0]
    last, lt_ = xf[0], tf[0]
    for i in range(1, len(tf)):
        if abs(xf[i] - last) >= inc or tf[i] - lt_ >= heartbeat:
            keep.append(i)
            last, lt_ = xf[i], tf[i]
    k = np.array(keep)
    return tf[k], np.round(xf[k], 3)


def write(app, t: np.ndarray, values: dict) -> int:
    """Store the simulated history; returns how many samples were written."""
    from baler.single import history

    recs = {r["bid"]: r for r in records() if r.get("point")}
    n = 0
    with app.pool.connection() as conn, history.writer("engine", "demo"):  # data the demo makes up
        for bid, x in values.items():
            unit = recs[bid].get("unit")
            ok = ~np.isnan(x) if x.dtype != bool else np.ones(len(x), bool)
            uri = f"urn:point:haystack/demo/{bid}"
            vals = x[ok].tolist() if x.dtype == bool else x[ok].astype(float).tolist()
            rows = list(zip([uri] * len(vals), vals, (t[ok] * 1000).tolist(), [unit] * len(vals)))  # ts as epoch ms
            history.write_point_values(conn, rows)
            n += len(rows)
    return n


def build(app, start: datetime | None = None, end: datetime | None = None, fast: bool = True,
          sites: bool = True) -> dict:
    """Import the demo site and write its history. Returns the planted faults. With `sites`, the office
    and the school too (baler.single.demo_sites), each with its own planted faults."""
    import json

    import openhay as oh

    from baler.haystack_import import import_records

    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(records()))]
    import_records(app.store, rows, "demo")
    t, v = simulate(start, end)
    cov = {}
    a, b = _local(FAST_START), _local(FAST_END)
    if fast and len(t) and t[0] <= a and t[-1] >= b - STEP_MIN * 60:  # the 1-minute fortnight, spliced in place of its 15-minute samples
        t, v, cov = splice_fast(t, v)
    n = write(app, t, v)
    if cov:
        n += write_cov(app, cov)
    n += weather(app)
    out = {"samples": n, "planted": planted()}
    if sites:
        from baler.single import demo_sites

        more = demo_sites.build(app, start, end)
        out["samples"] += more["samples"]
        out["planted"] += more["planted"]
    return out


OAT = f"urn:point:haystack/demo/{SITE}.ahu1.oat"


def weather(app, since_ms: int | None = None) -> int:
    """The site's weather station gets the simulated outside air (AHU-1's OAT), so energy
    baselines see the weather that drove the meter, not Boston's real weather. The site is
    marked `weatherSimulated`, which keeps baler.single.weather from syncing over it. With
    `since_ms`, only samples from then on; without, the station's history is replaced."""
    import json

    from baler import haystack_api as ha
    from baler.single import history
    from baler.single import weather as wx

    recs = app.backend.read_filter(f"site and dis=={json.dumps(SITE_DIS)}", 1)
    if not recs:
        return 0
    site = ha.ref_to_uri("@" + recs[0]["id"].id)
    temp, _ = wx._ensure_station(app, site, SITE_DIS)
    with app.pool.connection() as conn, history.writer("engine", "demo"):  # data the demo makes up
        if since_ms is None:
            history.delete_point_history(conn, temp)
            conn.execute("DELETE FROM weather_sites WHERE site_uri = ?", (site,))
        ts, vals = history.read_arrays(conn, OAT, since_ms)
        ok = ~np.isnan(vals)
        rows = list(zip([temp] * int(ok.sum()), vals[ok].tolist(), ts[ok].tolist(), ["°F"] * int(ok.sum())))
        history.write_point_values(conn, rows)
    return len(rows)


def splice_fast(t: np.ndarray, v: dict) -> tuple[np.ndarray, dict, dict]:
    """The year at 15 minutes with the fortnight FAST_START..FAST_END at 1 minute, planted;
    the change-of-value points are left out of the merged arrays and returned separately."""
    a, b = _local(FAST_START), _local(FAST_END)
    tf, vf = simulate(datetime.fromtimestamp(a, timezone.utc), datetime.fromtimestamp(b, timezone.utc),
                      seed=SEED + 2, step_min=1)
    cov = plant_fast(tf, vf)
    _STEP[0] = STEP_MIN
    keep = (t < a) | (t >= b)
    after = t >= b
    k = f"{SITE}.mtr1.kwh"  # the energy register keeps counting across the joins
    base = v[k][~after & keep][-1] if (keep & ~after).any() else 0.0
    vf[k] = np.round(vf[k] - vf[k][0] + base, 2)
    rest = v[k][after]
    if len(rest):
        v[k] = np.where(after, v[k] - rest[0] + vf[k][-1] + (rest[1] - rest[0] if len(rest) > 1 else 0), v[k])
    order = np.concatenate([t[keep & ~after], tf, t[after]])
    out = {}
    for bid, x in v.items():
        if bid in cov:
            x = x.astype(float) if x.dtype != bool else x
            out[bid] = np.concatenate([x[keep & ~after], np.full(len(tf), np.nan), x[after]])
        else:
            out[bid] = np.concatenate([x[keep & ~after], vf[bid].astype(x.dtype) if x.dtype == bool else vf[bid],
                                       x[after]])
    return order, out, cov


def add_fast(app) -> dict:
    """Into an existing demo (`build` before 1-minute data existed): replace FAST_START..FAST_END
    with the planted 1-minute fortnight. The energy register keeps its 15-minute samples, so it
    runs on unbroken across the fortnight."""
    from baler.single import history

    a, b = _local(FAST_START), _local(FAST_END)
    tf, vf = simulate(datetime.fromtimestamp(a, timezone.utc), datetime.fromtimestamp(b, timezone.utc),
                      seed=SEED + 2, step_min=1)
    cov = plant_fast(tf, vf)
    _STEP[0] = STEP_MIN
    reg = f"{SITE}.mtr1.kwh"
    vf.pop(reg)
    removed = 0
    with app.pool.connection() as conn, history.writer("engine", "demo"):  # data the demo makes up
        for bid in vf:
            removed += history.delete_point_range(conn, f"urn:point:haystack/demo/{bid}", int(a * 1000), int(b * 1000))
    n = write(app, tf, {k: v for k, v in vf.items() if k not in cov}) + write_cov(app, cov)
    return {"removed": removed, "samples": n, "planted": fast_planted()}


def write_cov(app, cov: dict) -> int:
    return sum(write(app, tc, {bid: xc}) for bid, (tc, xc) in cov.items())


def fast_planted() -> list[dict]:
    """The 1-minute fortnight's planted cases: rule, point, window (local), period s, amplitude, kind."""
    return [{"rule": r, "point": p, "start": a, "end": b, "period_s": per, "amplitude": amp, "kind": k}
            for r, p, a, b, per, amp, k in FAST_PLANTED]


def planted() -> list[dict]:
    return [{"rule": r, "equip": e, "point": p, "start": a, "end": b, "what": w, "site": SITE, "tz": IANA,
             "also": CONSEQUENCES.get(r, [])} for r, e, p, a, b, w in PLANTED]


def feed(app, now: datetime | None = None) -> int:
    """Bring the demo's history up to now: simulate from the newest stored sample. The demo is
    otherwise frozen at build time, and live rules then see every sensor go quiet (an alarm
    per sensor that opens, then clears on the next build). Returns samples written."""
    with app.pool.connection() as conn:
        last = conn.execute("SELECT MAX(last_ts) FROM points WHERE uri LIKE ?",
                            (f"urn:point:haystack/demo/{SITE}.%",)).fetchone()[0]
    now = now or datetime.now(timezone.utc)
    if last is None or now.timestamp() - last / 1000 < STEP_MIN * 60:
        return 0
    # a day of lead-in so the random walks and lags settle before the samples kept. The seed follows
    # the window: with one seed every run drew the same noise for its newest step, so kW repeated one
    # value (QA saw 525.554 for hours).
    t, v = simulate(datetime.fromtimestamp(last / 1000 - 86400, timezone.utc), now,
                    seed=SEED + int(last // 1000 // (STEP_MIN * 60)))
    keep = t > last // 1000
    if not keep.any():
        return 0
    out = {k: x[keep] for k, x in v.items()}
    # the register carries on from its last stored reading by the kept kW. simulate() counts it up from
    # zero at its own start, so each run used to restart it near zero (QA: 3,913,729 to 7,935)
    from baler.single import history

    reg = f"{SITE}.mtr1.kwh"
    with app.pool.connection() as conn:
        ts, vals = history.read_arrays(conn, f"urn:point:haystack/demo/{reg}", int(last) - 86_400_000)
    ok = ~np.isnan(vals) if len(vals) else np.array([], bool)
    if ok.any():
        before, at = float(vals[ok][-1]), int(ts[ok][-1]) // 1000
        kw = out[f"{SITE}.mtr1.kw"]
        hours = np.diff(np.concatenate([[at], t[keep]])) / 3600  # each kept step's interval
        out[reg] = np.round(before + np.cumsum(kw * hours), 2)
    n = write(app, t[keep], out) + weather(app, since_ms=int(last) + 1)
    from baler.single import demo_sites

    if demo_sites.present(app):  # the office and the school, each from its own newest sample
        n += demo_sites.feed(app, now)
    return n


def start_feed(app, every: float = 300.0) -> None:
    """BALER_DEMO_LIVE=1: keep the demo's history current, every few minutes, in the background."""
    import threading

    def loop():
        while True:
            try:
                n = feed(app)
                if n:
                    print(f"demo feed: {n} samples", flush=True)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                print(f"demo feed: {exc}", flush=True)
            if app._stop.wait(every):
                return

    threading.Thread(target=write_guard.machine_target("device", loop), name="demo-feed", daemon=True).start()
