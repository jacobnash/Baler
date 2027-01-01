"""What an hour of a fault costs, from the equipment it is on and the site's tariff.

A flat figure per rule can't be right across a 2,000 cfm rooftop unit and a
40,000 cfm hospital air handler, so a pack rule's cost is a model: a fraction
of one or more energy streams of the equipment in fault, priced at the site's
tariff.

    streams   cool   thermal kW of cooling: electricity at the tariff, divided by a chiller COP
              heat   thermal kW of heating: fuel (gas) at the tariff's gas_rate, divided by boiler efficiency
              eheat  electric heat (resistance, heat pump auxiliary): electricity at the tariff
              fan    electric kW of the equipment's fans
              pump   electric kW of the pump
              elec   the equipment's whole electric draw

A stream's size comes from, in order: what is measured (the equipment's own
`elec and power` point, averaged over the fault), then its rating tags
(`coolingCapacity`, `heatingCapacity`, `designAirFlow` at about 1 W per cfm of
fan, `ratedPower`), then a stated default for that kind of equipment. A
fraction is fixed per rule, or measured where the rule names the point (the
heating valve's mean opening while heating and cooling fight, say). Each
row says which of these it used, as its basis.

No tariff, no figure: a stream is priced only at a rate the site's own tariff
gives (energy_rate, gas_rate), in the tariff's currency. A stream with no rate
is left out and named; a fault with no priced stream is not costed, never
priced at a default rate.

A rule a person has given a cost per hour keeps that figure: their number,
not the model's. Faults with no energy cost (comfort, a dead sensor, wear)
cost 0 and say what the risk is instead.

SkySpark doesn't price faults; its sparks carry a cost only if the rule's
author computes one. This is the simpler, stated version: rough, but sized
to the equipment, and every figure shows its working.
"""

from __future__ import annotations

import math
import weakref

import numpy as np

from baler import hisquery as _hq  # record ids into filters: _hq.ref

COP = {"cool": 3.5, "rtu": 3.0}        # kW of cooling per kW of electricity (chiller plant; packaged unit)
BOILER_EFF = 0.85
# No rate is ever assumed (rule-engine audit): a stream the site's tariff has no rate for (energy_rate for
# electricity, gas_rate for fuel) is not costed, and says so; a site with no tariff costs nothing at all.
# A guessed 0.12 USD/kWh read as a real figure on a site billed in EUR, or at 0.30.
W_PER_CFM = 1.0                         # fan power per cfm of design airflow (ASHRAE 90.1's order of magnitude)

# stated sizes when the equipment carries no rating and nothing is measured: a mid-size hospital or office
DEFAULTS = {
    "ahu": {"cool": 350.0, "heat": 300.0, "fan": 30.0, "label": "a 30,000 cfm air handler (100 tons cooling)"},
    "rtu": {"cool": 70.0, "heat": 60.0, "eheat": 15.0, "fan": 4.0, "label": "a 20-ton rooftop unit"},
    "vav": {"heat": 8.0, "cool": 8.0, "fan": 0.5, "label": "an 800 cfm VAV box with 8 kW of reheat"},
    "chiller": {"cool": 1400.0, "elec": 250.0, "label": "a 400-ton chiller"},
    "boiler": {"heat": 900.0, "label": "a 3,000 kBtu/h boiler"},
    "pump": {"pump": 15.0, "label": "a 20 hp pump"},
    "meter": {"elec": 0.0, "label": "the meter's measured load"},
}

# rule key -> ([(stream, fraction or (filter on the equip, fallback fraction))], what the fraction stands for)
# A fraction measured from a point is that point's mean over the fault, in percent, over 100.
MODELS: dict[str, tuple[list, str]] = {
    "ahu_dat_sp": ([("cool", 0.10)], "a tenth of the cooling, chasing the wrong discharge temperature"),
    "ahu_static_sp": ([("fan", 0.15)], "fan power rises with duct pressure: 15% more"),
    "ahu_heat_cool": ([("heat", ("heat and valve and cmd", 0.3)), ("cool", ("heat and valve and cmd", 0.3))],
                      "the heating valve's opening, as heat added and the same heat cooled away again"),
    "ahu_econ_missed": ([("cool", 0.25)], "the quarter of the cooling load that outside air could carry"),
    "ahu_excess_oa": ([("cool", 0.15)], "15% more cooling, for outside air beyond the minimum"),
    "ahu_mat_bounds": ([], "a sensor fault: it misleads the economizer, no direct energy"),
    "ahu_fan_mismatch": ([], "a trip or a failed belt: comfort risk, no direct energy"),
    "ahu_fan_24h": ([("fan", 1.0), ("cool", 0.10)], "the whole fan, and a tenth of the cooling, when it should be off"),
    "ahu_filter": ([("fan", 0.10)], "10% more fan power through a loaded filter"),
    "ahu_cool_saturated": ([("cool", 0.20)], "a fifth of the cooling beyond what the coil can give: extra chiller time"),
    "ahu_valve_hunting": ([("heat", 0.02), ("cool", 0.02)], "valves chasing each other: a little of each, and wear"),
    "ahu_static_hunting": ([("fan", 0.05)], "a fan chasing a moving setpoint: 5%, and wear"),
    "ahu_fan_hunting": ([("fan", 0.05)], "speed swings: 5% of the fan, and drive wear"),
    "ahu_dat_hunting": ([("heat", 0.02), ("cool", 0.02)], "coils working against each other: a little of each"),
    "ahu_humidity": ([], "comfort and mould risk, no direct energy"),
    "ahu_humidity_low": ([], "comfort risk: dry air, no direct energy"),
    "vav_zone_sp": ([], "comfort, not energy"),
    "vav_zone_cold": ([], "comfort, not energy"),
    "vav_zone_hot": ([], "comfort, not energy"),
    "vav_flow_sp": ([], "comfort and ventilation, not energy"),
    "vav_damper_pinned": ([("fan", 1.0)], "the box's share of fan power, kept on all the time"),
    "vav_reheat_cooling": ([("heat", ("reheat and valve and cmd", 0.5)), ("cool", ("reheat and valve and cmd", 0.5))],
                           "the reheat valve's opening, as heat added to a warm zone and cooled away again"),
    "vav_occupied_no_flow": ([], "ventilation and comfort, not energy"),
    "vav_damper_hunting": ([], "actuator wear; the zone swings with it"),
    "vav_zone_oscillation": ([], "comfort, not energy"),
    "chw_supply_sp": ([], "comfort risk across every air handler it serves"),
    "chw_low_dt": ([("elec", 0.10)], "more flow and an extra chiller staged: a tenth of the plant's power"),
    "chw_cond_warm": ([("elec", 0.10)], "about 10% more compressor power per ton"),
    "chiller_mismatch": ([], "a tripped chiller: comfort risk while the others carry the load"),
    "chiller_cycling": ([("elec", 0.03)], "start-up losses: about 5 minutes of full power per start"),
    "pump_cycling": ([], "motor and starter wear"),
    "plant_cycling_kw": ([("elec", 0.03)], "start-up losses and wear"),
    "hw_supply_low": ([], "comfort risk in heating season"),
    "hw_low_dt": ([("heat", 0.03)], "condensing boilers lose efficiency on warm return water: 3%"),
    "boiler_warm_weather": ([("heat", 0.15)], "firing at a sixth or so of capacity when no heat is needed"),
    "boiler_cycling": ([("heat", 0.02)], "purge losses at each start"),
    "rtu_dat_sp": ([("cool", 0.10)], "a tenth of the cooling, chasing the wrong discharge temperature"),
    "rtu_heat_cool": ([("heat", ("heat and cmd", 0.3)), ("cool", ("heat and cmd", 0.3))],
                      "the heating command, as heat added and cooled away again"),
    "rtu_compressor_cycling": ([("cool", 0.02)], "start-up losses and compressor wear"),
    "hp_aux_heat_mild": ([("eheat", 0.67)], "resistance heat where the heat pump would do at a third of the power"),
    "rtu_fan_24h": ([("fan", 1.0)], "the whole fan when it should be off"),
    "meter_night_load": ([("elec", 0.30)], "the share of the night load above a normal base: 30% of the measured load"),
    "meter_demand_spike": ([], "a new monthly peak sets the demand charge: see the tariff"),
    "meter_pf": ([], "utility power factor penalties, if the tariff has them"),
    "meter_voltage": ([], "equipment damage risk"),
    "meter_register_back": ([], "energy reports undercount"),
    "sensor_stale": ([], "no data, no analytics for this point"),
    "sensor_flat": ([], "no data, no analytics for this point"),
    "sensor_temp_range": ([], "misleads every rule that uses it"),
    "sensor_humidity_range": ([], "misleads every rule that uses it"),
}


# #476: the faults that are a unit running when it should be off. Their cost counts only the fault's hours outside
# the unit's schedule as Baler knows it: its own occupancy sensor (`occupied and sensor`, 0 = unoccupied), and the
# site calendar's closed days and holidays (off all day). With no occupancy sensor no schedule is known: the cost is
# a range, from the calendar's off hours alone (Baler has no default occupied hours to count the rest by) to every
# hour, never one figure. (The rules themselves are unchanged: they still say whether the fault exists.)
OFF_SCHEDULE = frozenset({"ahu_fan_24h", "rtu_fan_24h"})
OCCUPANCY = "occupied and sensor"
# #618: the faults that cost a share of the cooling alone. Their cooling is priced only in the cooling season as the
# fan models above define it: the fault's time while the unit's own cooling command reads on (in_season()). Never a
# tenth of the cooling in December: a fault while the cooling is off costs nothing, and time with no cooling command
# reading is left out, and said so.
COOL_SEASON = frozenset({"ahu_dat_sp", "ahu_econ_missed", "ahu_excess_oa", "ahu_cool_saturated", "rtu_dat_sp"})
# In those models a seasonal stream (cooling, heating) is priced only for the share of the priced time the unit's own
# signal shows it on; with no such signal it is left out, and said so. Never a tenth of the cooling in December.
SEASON = {"cool": ("cool and cmd", "cooling"), "heat": ("heat and cmd", "heating")}
ON_ABOVE = 0.5  # a command reading above this is on (a 0/1 status, or a valve open more than half a percent)
# #476 review H1: an occupancy or command reading as the point stores it: a number, a bool, or one of these words
# (an enum point's own state names count when they are one of them). Anything else is no data, never a guess.
WORDS = {"occupied": True, "unoccupied": False, "on": True, "off": False, "true": True, "false": False,
         "active": True, "inactive": False}
LOOK_S = 7 * 86400  # read this far before a span too: the reading in force at its start, and the gaps validity measures


def state_of(v, enum: list | None = None) -> bool | None:
    """On (True), off (False) or no data (None) for one stored reading: a number above ON_ABOVE is on (an enum
    point's number is its state's index, read by the state's name); a bool as it is; WORDS by name."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if not math.isfinite(v):
            return None
        if enum:
            i = int(v)
            return WORDS.get(enum[i].strip().lower()) if i == v and 0 <= i < len(enum) else None
        return v > ON_ABOVE
    if isinstance(v, str):
        s = v.strip().lower()
        if s in WORDS:
            return WORDS[s]
        try:
            x = float(s)
        except ValueError:
            return None
        return state_of(x, enum)
    return None


def _minus(spans: list, cuts: list) -> list[list[float]]:
    """The parts of spans (sorted, merged) outside cuts (sorted, merged)."""
    out = []
    for a, b in spans:
        x = a
        for c, d in cuts:
            if d <= x or c >= b:
                continue
            if c > x:
                out.append([x, c])
            x = max(x, d)
        if x < b:
            out.append([x, b])
    return out


def _clip(spans: list, cuts: list) -> list[list[float]]:
    """The parts of spans (sorted, merged) that lie inside cuts (sorted, merged), as merged [a, b] lists."""
    out, j = [], 0
    for a, b in spans:
        while j < len(cuts) and cuts[j][1] <= a:
            j += 1
        k = j
        while k < len(cuts) and cuts[k][0] < b:
            x, y = max(a, cuts[k][0]), min(b, cuts[k][1])
            if y > x:
                out.append([x, y])
            k += 1
    return out


def _merged(spans) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _runs(starts, ends) -> list[list[float]]:
    """_merged for spans given as sorted start and end arrays (numpy)."""
    if not len(starts):
        return []
    ends = np.maximum.accumulate(ends)
    brk = np.nonzero(starts[1:] > ends[:-1])[0]
    return [[float(x), float(y)] for x, y in zip(np.concatenate([starts[:1], starts[brk + 1]]),
                                                np.concatenate([ends[brk], ends[-1:]]))]


def _hours(spans) -> float:
    return sum(b - a for a, b in spans) / 3600


# Power units the unit database doesn't hold, each stated (never read from a letter: MBH is the US trade's thousand
# Btu/h, kBtu/h the same quantity). "ton" alone is a mass in the database and is not taken for a refrigeration ton.
_KW_EXTRA = {"kBtu/h": 0.29307107, "MBH": 0.29307107}


def _kw(v) -> float | None:
    """A rating as kW (thermal or electric), by its unit through the unit database (tonref, BTU/h, hp, W, MW ...)
    or _KW_EXTRA; None if it has no unit or one that isn't a power: a bare number is not assumed to be kW."""
    from baler.single import units

    val = getattr(v, "val", v)
    unit = getattr(v, "unit", None) or ""
    if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
        return None
    extra = {k.lower(): f for k, f in _KW_EXTRA.items()}.get(unit.lower())
    if extra:
        return float(val) * extra
    try:
        return float(units.convert(float(val), unit, "kW"))
    except units.UnitError:
        return None


def _cfm(v) -> float | None:
    """An airflow rating in cfm, by its unit (L/s, m³/h, cfm ...); None with no unit or one that isn't a flow."""
    from baler.single import units

    val = getattr(v, "val", v)
    if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
        return None
    try:
        return float(units.convert(float(val), getattr(v, "unit", None) or "", "cfm"))
    except units.UnitError:
        return None


def _kind(rec: dict) -> str | None:
    for k in ("chiller", "boiler", "pump", "vav", "rtu", "ahu", "meter"):
        if rec.get(k) is not None:
            return k
    if rec.get("heatPump") is not None:
        return "rtu"
    return None


_SHARED: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # app -> what the graph gave, until it changes


def _shared(app) -> dict:
    """The equipment records and their points a Pricer read, kept until the graph next changes (#478: the findings
    list prices every finding on each read; the records and points don't change between reads)."""
    gen = (id(app.store), getattr(app.store, "generation", None))
    got = _SHARED.get(app)
    if got is None or got["gen"] != gen or gen[1] is None:
        got = {"gen": gen, "recs": {}, "points": {}}
        try:
            _SHARED[app] = got
        except TypeError:  # an app that can't be weakly referenced: nothing shared
            pass
    return got


class Pricer:
    """Costs per hour for fault rows, with their working. One per summary: it caches tariffs; the equipment and
    their points are kept for the app until the graph changes (_shared)."""

    def __init__(self, app):
        from baler.single import energy

        self.app = app
        self._tariffs = energy.tariff_for_sites
        shared = _shared(app)
        self._recs: dict = shared["recs"]
        self._offs: dict = {}
        self._points: dict = shared["points"]
        self._tariff: dict = {}
        self._his: dict = {}  # point -> (from, to, times s, values): readings read for the spans asked (prefetch)
        self._st: dict = {}  # point -> (from, to, on spans, off spans): states() over all the readings read
        self._vset: tuple | None = None

    def _rec(self, ref: str) -> dict:
        if ref not in self._recs:
            import openhay as oh

            got = self.app.backend.read_ids([oh.Ref(ref)])
            self._recs[ref] = got[0] if got and got[0] else {}
        return self._recs[ref]

    def _equip_points(self, equip: str, flt: str) -> list[str]:
        key = (equip, flt)
        if key not in self._points:
            try:
                rows = self.app.backend.read_filter(f"point and equipRef=={_hq.ref(equip)} and ({flt})", 50)
            except Exception:  # noqa: BLE001 - a filter this backend can't read finds nothing
                rows = []
            self._points[key] = [r["id"].id for r in rows]
        return self._points[key]

    def _mean(self, equip: str, flt: str, spans: list) -> float | None:
        """Mean of the equip's first point matching `flt` over the spans, or None."""
        from baler import haystack_api as ha
        from baler.single import history

        for pid in self._equip_points(equip, flt):
            with self.app.pool.connection() as conn:
                ts, vals = history.read_arrays(conn, ha.ref_to_uri(pid), int(spans[0][0] * 1000), int(spans[-1][1] * 1000) + 1)
            if not len(ts):
                continue
            v = np.asarray(vals, dtype=float)
            t = np.asarray(ts, dtype=float) / 1000
            inside = np.zeros(len(t), bool)
            for a, b in spans:
                inside |= (t >= a) & (t <= b)
            if inside.any() and np.isfinite(v[inside]).any():
                return float(np.nanmean(v[inside]))
        return None

    def tariff(self, site: str | None) -> dict:
        if site not in self._tariff:
            t = self._tariffs(self.app, [site]).get(site) if site else None
            self._tariff[site] = t or {}
        return self._tariff[site]

    def size(self, equip: str, stream: str, spans: list) -> tuple[float | None, str]:
        rec = self._rec(equip) if equip else {}
        kind = _kind(rec)
        if stream in ("elec", "fan", "pump"):
            kw = self._mean(equip, "elec and power and sensor", spans) if equip else None
            if kw is not None and kw > 0:
                return kw, f"measured {kw:,.1f} kW"
        tag = {"cool": "coolingCapacity", "heat": "heatingCapacity", "eheat": "heatingCapacity",
               "pump": "ratedPower", "elec": "ratedPower", "fan": "ratedPower"}[stream]
        kw = _kw(rec.get(tag))
        if kw:
            return kw, f"{tag} {kw:,.0f} kW"
        if stream == "fan":
            cfm = _cfm(rec.get("designAirFlow"))  # before: the number read as cfm whatever its unit (L/s, m³/h)
            if cfm:
                kw = cfm * W_PER_CFM / 1000
                return kw, f"designAirFlow {cfm:,.0f} cfm at {W_PER_CFM:g} W/cfm = {kw:,.1f} kW"
        d = DEFAULTS.get(kind or "", {})
        if stream in d and d[stream] > 0:
            return d[stream], f"no rating: {d['label']} assumed, {d[stream]:,.0f} kW"
        return None, f"no {stream} size known"

    def _off(self, site: str | None) -> list[str]:
        """The site calendar's closed days and holidays (review round 2: TOU priced them as working days)."""
        if not site:
            return []
        if site not in self._offs:
            from baler.single import site_calendar

            self._offs[site] = sorted(site_calendar.days(self.app, site))
        return self._offs[site]

    def calendar(self, site: str | None) -> dict:
        """The site calendar's days, {"YYYY-MM-DD": {"kind", "label"}} (closed wins over holiday)."""
        if not site:
            return {}
        key = ("days", site)
        if key not in self._offs:
            from baler.single import site_calendar

            self._offs[key] = site_calendar.days(self.app, site)
        return self._offs[key]

    def tzinfo(self, site: str | None):
        """The site's zone (its tz tag), else UTC."""
        import datetime as dt
        import zoneinfo

        import openhay as oh

        rec = self._rec(site) if site else {}
        try:
            z = oh.haystack_tz(str(rec.get("tz"))) if rec.get("tz") else "UTC"
            return z if isinstance(z, dt.tzinfo) else zoneinfo.ZoneInfo(str(getattr(z, "key", z)))
        except Exception:  # noqa: BLE001 - an unknown zone: UTC
            return dt.timezone.utc

    def closed_in(self, site: str | None, spans: list) -> tuple[list[list[float]], list[dict]]:
        """The parts of spans on the site calendar's closed days and holidays (whole local days), and those days:
        [{"date", "kind", "label"}]."""
        import datetime as dt

        cal = self.calendar(site)
        if not cal or not spans:
            return [], []
        tz = self.tzinfo(site)
        day = dt.datetime.fromtimestamp(spans[0][0], tz).date()
        last = dt.datetime.fromtimestamp(spans[-1][1], tz).date()
        cuts, days = [], []
        while day <= last:
            e = cal.get(day.isoformat())
            if e:
                a = dt.datetime.combine(day, dt.time(), tz).timestamp()
                b = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), tz).timestamp()
                if _clip(spans, [[a, b]]):
                    cuts.append([a, b])
                    days.append({"date": day.isoformat(), "kind": e["kind"], "label": e.get("label")})
            day += dt.timedelta(days=1)
        return _clip(spans, cuts), days

    def _validity(self) -> tuple[float, float]:
        """(factor, floor s): the site's `validity` setting, the one the "Sensor not reporting" rule judges by."""
        if self._vset is None:
            from baler.single import site_settings, validity

            v = site_settings.get(self.app, "validity") or {}
            self._vset = (float(v.get("factor", validity.FACTOR)),
                          float(v.get("floor_minutes", validity.FLOOR_S / 60)) * 60)
        return self._vset

    def _is_cov(self, pid: str) -> bool:
        rec = self._rec(pid)
        return any(str(rec.get(t)).lower() == "cov" for t in ("hisMode", "hisInterpolate")) \
            or rec.get("cov") is not None

    def _mates(self, pid: str) -> list[str]:
        """The other points of a change-of-value point's equipment (it holds while they report: validity)."""
        eq = getattr(self._rec(pid).get("equipRef"), "id", None)
        return [p for p in self._equip_points(eq, "his") if p != pid] if eq else []

    def prefetch(self, wants: list[tuple[str, float, float]]) -> None:
        """Read, together, each point's readings over [a - LOOK_S, b) for wants [(point, a, b)], and a
        change-of-value point's equipment's (#476 review M4: a page of fan faults read each one's occupancy and
        cooling command one point, and one query, at a time)."""
        from baler import haystack_api as ha
        from baler.single import history

        need: dict = {}

        def want(p, a, b):
            lo, hi = a - LOOK_S, b
            got = self._his.get(p)
            if got and got[0] <= lo and got[1] >= hi:
                return
            cur = need.get(p)
            need[p] = (min(lo, cur[0]), max(hi, cur[1])) if cur else (lo, hi)

        for p, a, b in wants:
            want(p, a, b)
            if self._is_cov(p):
                for m in self._mates(p):
                    want(m, a, b)
        if not need:
            return
        uris = {ha.ref_to_uri(p): p for p in need}
        with self.app.pool.connection() as conn:
            got = history.read_many(conn, {u: (int(need[p][0] * 1000), int(need[p][1] * 1000) + 1)
                                           for u, p in uris.items()})
        for u, p in uris.items():
            ts, vals = got.get(u, (np.empty(0, np.int64), []))
            self._his[p] = (need[p][0], need[p][1], np.asarray(ts, float) / 1000, list(vals))

    def _series(self, pid: str, a: float, b: float) -> tuple[np.ndarray, list]:
        """The point's readings (not null) over [a - LOOK_S, b): times s, values as stored."""
        got = self._his.get(pid)
        if not got or got[0] > a - LOOK_S or got[1] < b:
            self.prefetch([(pid, a, b)])
            got = self._his[pid]
        t, v = got[2], got[3]
        keep = [i for i, x in enumerate(v) if x is not None and a - LOOK_S <= t[i] < b]
        return t[keep], [v[i] for i in keep]

    def _reporting(self, pids: list[str], a: float, b: float) -> list[list[float]]:
        """When these points, taken as one stream, have a reading that stands (validity's polled rule)."""
        from baler.single import validity

        t = np.unique(np.concatenate([self._series(p, a, b)[0] for p in pids])) if pids else np.empty(0)
        if not len(t):
            return []
        factor, floor = self._validity()
        ends = np.minimum(validity.held_until(t, factor, floor), np.append(t[1:], np.inf))
        return _merged([[x, y] for x, y in zip(t.tolist(), ends.tolist())])

    def states(self, pid: str, a: float, b: float) -> tuple[list, list]:
        """(on spans, off spans) inside [a, b] by the point's readings: each reading (state_of) stands until the
        next one, and no longer than the "Sensor not reporting" rule calls it valid (validity.held_until: the same
        setting); a change-of-value point's beyond its own allowance while its equipment reports. Time in neither is
        no data: before the first reading, past a reading's validity, or a reading that can't be read. Worked out
        once over all the readings read for the point (a fault, then its past week: one pass), then clipped."""
        got, c = self._his.get(pid), self._st.get(pid)
        if not c or c[0] > a or c[1] < b:
            lo, hi = (got[0] + LOOK_S, got[1]) if got and got[0] + LOOK_S <= a and got[1] >= b else (a, b)
            c = self._st[pid] = (lo, hi, *self._states(pid, lo, hi))
        return _clip([[a, b]], c[2]), _clip([[a, b]], c[3])

    def _states(self, pid: str, a: float, b: float) -> tuple[list, list]:
        from baler.single import validity

        t, vals = self._series(pid, a, b)
        if not len(t):
            return [], []
        rec = self._rec(pid)
        enum = [x for x in str(rec.get("enum")).split(",")] if isinstance(rec.get("enum"), str) else None
        factor, floor = self._validity()
        cov = self._is_cov(pid)
        nxt = np.append(t[1:], np.inf)
        ends = np.minimum(validity.held_until(t, factor, floor, cov), nxt)
        if not cov and enum is None:  # numbers (and bools): state_of for all of them at once
            try:
                v = np.asarray(vals, dtype=float)
            except (TypeError, ValueError):  # words among them: one by one below
                v = None
            if v is not None:
                ok, up = np.isfinite(v), v > ON_ABOVE
                return (_clip([[a, b]], _runs(t[ok & up], ends[ok & up])),
                        _clip([[a, b]], _runs(t[ok & ~up], ends[ok & ~up])))
        mates = self._reporting(self._mates(pid), a, b) if cov and bool((ends < nxt).any()) else []
        on, off = [], []
        for x, e, n, v in zip(t.tolist(), ends.tolist(), nxt.tolist(), vals):
            s = state_of(v, enum)
            if s is None:
                continue
            seg = [[x, e]] + (_clip([[e, min(n, b)]], mates) if cov and n > e else [])
            (on if s else off).extend(seg)
        return _clip([[a, b]], _merged(on)), _clip([[a, b]], _merged(off))

    def signal(self, equip: str | None, flt: str, spans: list) -> dict | None:
        """The first of the equip's points matching `flt` with a reading over the spans: {"point" (its name), "on",
        "off"} (spans inside `spans`), or None."""
        if not equip or not spans:
            return None
        a, b = spans[0][0], spans[-1][1]
        for pid in self._equip_points(equip, flt):
            on, off = self.states(pid, a, b)
            on, off = _clip(spans, on), _clip(spans, off)
            if on or off:
                return {"point": str(self._rec(pid).get("dis") or pid), "on": on, "off": off}
        return None

    def schedule(self, equip: str | None, site: str | None, spans: list) -> dict:
        """#476: the fault's spans by the unit's schedule as Baler knows it. The site calendar's closed days and
        holidays are off all day, whatever the sensor reads; the rest by the unit's occupancy sensor (off: outside
        the schedule). {"priced": the spans known to be outside it, "in_schedule": known inside it, "unknown": no
        occupancy data (no sensor, before its first reading, past a reading's validity, an unreadable reading),
        "closed": the calendar's days, "sensor": its name or None, "source": words}."""
        cal_spans, closed = self.closed_in(site, spans)
        rest = _minus(spans, cal_spans)
        occ = self.signal(equip, OCCUPANCY, rest) if rest else None
        unocc, inside = (occ["off"], occ["on"]) if occ else ([], [])
        unknown = _minus(rest, _merged(unocc + inside))
        days = ", ".join(f"{d['date']} ({d['kind']}{': ' + d['label'] if d.get('label') else ''})" for d in closed)
        cal = (f"the site calendar's off days ({days}), priced in full whatever the sensor reads" if closed
               else "the site calendar (no day of this period marked closed)")
        src = (f"the unit's occupancy sensor ({occ['point']}) and {cal}" if occ else
               f"{cal}; the unit has no occupancy sensor with readings (Baler has no default occupied hours)")
        return {"priced": _merged(cal_spans + unocc), "in_schedule": inside, "unknown": unknown, "closed": closed,
                "sensor": occ["point"] if occ else None, "source": src}

    @staticmethod
    def _wall(secs, zone):
        """Local wall-clock seconds of UTC epoch seconds, when the zone's offset is one over them all (most faults:
        no clock change inside); None otherwise."""
        import datetime as dt
        import zoneinfo

        if not len(secs):
            return secs
        try:
            tz = zone if isinstance(zone, dt.tzinfo) else zoneinfo.ZoneInfo(str(getattr(zone, "key", zone)))
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            return None
        offs = {dt.datetime.fromtimestamp(int(x), tz).utcoffset() for x in (secs.min(), secs.max())}
        if len(offs) != 1:
            return None
        off = int(next(iter(offs)).total_seconds())
        # one offset at both ends need not mean none between (a span over a whole summer): checked at each day
        days = np.arange(int(secs.min()), int(secs.max()) + 1, 86400)
        if len(days) > 1 and any(int(dt.datetime.fromtimestamp(int(x), tz).utcoffset().total_seconds()) != off
                                 for x in days):
            return None
        return secs + off

    def elec_rate(self, t: dict, site: str | None, spans: list,
                  over: str = "the fault's hours") -> tuple[float | None, str, str | None]:
        """The electricity rate over a fault's spans: (rate, how it was read, what is left unpriced). With
        time-of-use periods (review M8: a TOU-only tariff costed nothing), each quarter hour of the fault at the
        rate in force then, in the site's local time (a site calendar's closed day or holiday is a weekend day, as the
        energy page has it: energy._rate), and their
        mean; a quarter hour with no rate (outside every period, and no energy_rate) is left out and said so."""
        flat = float(t.get("energy_rate") or 0) or None
        tou = t.get("tou") or []
        if not tou or not spans:
            return flat, "", None
        total = sum(b - a for a, b in spans)
        if total <= 0:
            return flat, "", None
        priced, known = self.rate_integral(site, spans, t)
        if known <= 0:
            return None, "", "electricity: not costed, no time-of-use period or energy_rate covers the fault's hours"
        share = known / total
        left = None if share >= 1 - 1e-12 else (f"electricity: {1 - share:.0%} of the fault's hours fall outside "
                                                f"every time-of-use period and the tariff has no energy_rate: not costed")
        # the hours with no rate add nothing, and are said so; the mean times the hours is the integral, exactly
        return priced / total, f"time-of-use, the mean over {over} in {self._zone(site)} time", left

    def _zone(self, site: str | None):
        import openhay as oh

        rec = self._rec(site) if site else {}
        try:
            z = oh.haystack_tz(str(rec.get("tz"))) if rec.get("tz") else "UTC"
        except Exception:  # noqa: BLE001 - an unknown zone: UTC, said in the basis
            z = "UTC"
        return getattr(z, "key", z)

    def rate_integral(self, site: str | None, spans: list, t: dict | None = None) -> tuple[float, float]:
        """(the electricity rate integrated over the spans, in rate x seconds; the seconds that have a rate): each
        stretch of time at the rate in force in it, cut at every local midnight and time-of-use boundary (#476 review
        M1: not one mean rate over a fault's quarter hours, which charged another fault's peak hours to it)."""
        import datetime as dt
        import zoneinfo

        t = self.tariff(site) if t is None else t
        flat = float(t.get("energy_rate") or 0) or None
        tou = t.get("tou") or []
        spans = [[a, b] for a, b in spans if b > a]
        if not spans:
            return 0.0, 0.0
        if not tou:
            s = sum(b - a for a, b in spans)
            return ((flat or 0.0) * s, s if flat else 0.0)
        try:
            tz = zoneinfo.ZoneInfo(str(self._zone(site)))
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            tz = dt.timezone.utc
        mins = sorted({0} | {int(v.split(":")[0]) * 60 + int(v.split(":")[1]) for p in tou for v in (p["from"], p["to"])})
        d0 = dt.datetime.fromtimestamp(spans[0][0], tz).date() - dt.timedelta(days=1)
        d1 = dt.datetime.fromtimestamp(spans[-1][1], tz).date() + dt.timedelta(days=1)
        cuts, d = [], d0
        while d <= d1:
            cuts += [dt.datetime(d.year, d.month, d.day, m // 60, m % 60, tzinfo=tz).timestamp() for m in mins if m < 1440]
            d += dt.timedelta(days=1)
        cuts = np.unique(np.asarray(cuts, float))
        lo, hi = [], []
        for a, b in spans:
            inner = cuts[(cuts > a) & (cuts < b)]
            edges = np.concatenate(([a], inner, [b]))
            lo.append(edges[:-1])
            hi.append(edges[1:])
        lo, hi = np.concatenate(lo), np.concatenate(hi)
        rate = self._rates(np.floor((lo + hi) / 2).astype(np.int64), site, t)
        has = ~np.isnan(rate)
        return float(np.sum(np.where(has, rate, 0.0) * (hi - lo))), float(np.sum((hi - lo)[has]))

    def _rates(self, secs: np.ndarray, site: str | None, t: dict) -> np.ndarray:
        """The electricity rate in force at each of `secs` (epoch seconds), NaN where none is: time of use in the
        site's local time, a site calendar's closed day or holiday a weekend day (as energy._rate has it)."""
        import pandas as pd

        flat = float(t.get("energy_rate") or 0) or None
        tou = t.get("tou") or []
        zone = self._zone(site)
        ns = secs.astype(np.int64) * 10**9
        wall = self._wall(secs, zone)
        if wall is None:  # the zone's offset changes inside the spans (a clock change): pandas, stamp by stamp
            loc = pd.DatetimeIndex(ns.view("M8[ns]")).tz_localize("UTC").tz_convert(zone)
            wall = loc.tz_localize(None).asi8 // 10**9  # local wall-clock seconds
        rate = np.full(len(wall), flat if flat is not None else np.nan)
        m = (wall % 86400) // 60
        day = wall // 86400
        wd = (day + 3) % 7  # 1970-01-01 was a Thursday: Monday is 0
        off = self._off(site)
        offm = np.isin(day, [(np.datetime64(d) - np.datetime64("1970-01-01")).astype(int) for d in off]) if off \
            else np.zeros(len(wall), bool)
        for p in tou:
            days = p.get("days", "all")
            dm = ((wd < 5) & ~offm) if days == "weekdays" else ((wd >= 5) | offm) if days == "weekends" else (wd >= 0)
            x, y = (int(v.split(":")[0]) * 60 + int(v.split(":")[1]) for v in (p["from"], p["to"]))
            tm = (m >= x) & (m < y) if x < y else (m >= x) | (m < y)
            rate[np.asarray(dm & tm)] = float(p["rate"])
        return rate

    def per_hour(self, rule_key: str | None, equip: str | None, site: str | None, spans: list,
                 rate_spans: list | None = None, rate_over: str = "the fault's hours") -> dict | None:
        """{cost_per_hour, basis, currency} for a pack rule's fault on an equip, or None (no model). rate_spans: the
        hours the electricity rate is the mean over (default the fault's, spans), named in the basis by rate_over."""
        if rule_key not in MODELS or not spans:
            return None
        streams, what = MODELS[rule_key]
        t = self.tariff(site)
        cur = t.get("currency") or None
        if not streams:  # QA B8: no energy model is "not costed", never 0.00 (which reads as "costs nothing")
            return {"cost_per_hour": None, "basis": what, "currency": cur, "not_costed": f"not an energy fault: {what}"}
        if not t:
            return {"cost_per_hour": None, "basis": what, "currency": None,
                    "not_costed": "no tariff for this site: give it one (Energy, tariffs) to cost its faults"}
        elec, elec_how, elec_left = self.elec_rate(t, site, spans if rate_spans is None else rate_spans, rate_over)
        gas = float(t.get("gas_rate") or 0) or None
        total, parts, sized, unpriced, by_stream, unrated = 0.0, [], 0, [], {}, 0
        left_out: list[str] = []  # #476: seasonal parts left out (no signal to show their season)
        seasonal: dict = {}  # #476: stream -> (its command's filter, its word), priced only while that reads on
        coef: dict = {}  # stream -> (kW of electricity or fuel per hour of fault, "elec" or "gas"): the rate apart
        if elec_left and elec is not None and any(st != "heat" for st, _ in streams):
            unpriced.append(elec_left)  # part of the hours: the rest is priced, and the cost is partial
        kind = _kind(self._rec(equip)) if equip else None
        for stream, frac in streams:
            rate, rate_name = (gas, "gas_rate") if stream == "heat" else (elec, "energy_rate")
            if rate is None:
                unrated += 1
                unpriced.append(f"{stream}: not costed, " + (elec_left.split(", ", 1)[-1] if stream != "heat" and elec_left
                                                             else f"the tariff has no {rate_name}"))
                continue
            note = f"{'gas ' if stream == 'heat' else ''}{rate:.4g} {cur or ''}/kWh".replace(" /", "/") + (
                f" ({elec_how})" if stream != "heat" and elec_how else "")
            if (rule_key in OFF_SCHEDULE or rule_key in COOL_SEASON) and stream in SEASON:  # #476, #618: only in
                # its season: the caller (off_schedule, in_season) prices it only over the time its command reads on
                f, fnote = frac, f"{frac:.0%} while its {SEASON[stream][1]} command reads on"
                seasonal[stream] = SEASON[stream]
            elif isinstance(frac, tuple):
                flt, fallback = frac
                m = self._mean(equip, flt, spans) if equip else None
                f, fnote = ((max(0.0, min(m, 100.0)) / 100, f"{m:.0f}% measured") if m is not None
                            else (fallback, f"{fallback:.0%} assumed (no {flt} point)"))
            else:
                f, fnote = frac, f"{frac:.0%}"
            kw, snote = self.size(equip, stream, spans)
            if kw is None:
                parts.append(f"{stream}: {snote}")
                continue
            sized += 1
            if stream == "cool":
                cop = COP["rtu"] if kind == "rtu" else COP["cool"]
                c = f * kw / cop * rate
                parts.append(f"cooling {snote} × {fnote} ÷ COP {cop:g} × {note}")
            elif stream == "heat":
                c = f * kw / BOILER_EFF * rate
                parts.append(f"heating {snote} × {fnote} ÷ {BOILER_EFF:.0%} boiler × {note}")
            else:
                c = f * kw * rate
                parts.append(f"{stream} {snote} × {fnote} × {note}")
            total += c
            by_stream[stream] = by_stream.get(stream, 0.0) + c
            k0 = coef.get(stream, (0.0, None))[0]
            coef[stream] = (k0 + c / rate, "gas" if stream == "heat" else "elec")
        parts += unpriced
        basis = f"{what}: " + "; ".join(parts)
        # not costed: by why each stream wasn't (review round 2: a fault partly unpriced and partly unsized was
        # said to have "no rate", as the count of reasons, not of streams, was compared)
        if not sized and unrated == len(streams):
            return {"cost_per_hour": None, "basis": basis, "currency": cur,
                    "not_costed": "no rate in the site's tariff: " + "; ".join(unpriced)}
        if not sized and unrated:
            return {"cost_per_hour": None, "basis": basis, "currency": cur,
                    "not_costed": "the equipment's size isn't known and the tariff lacks a rate: " + "; ".join(parts)}
        if not sized:  # nothing to size it by: unknown, not zero
            return {"cost_per_hour": None, "basis": basis, "currency": cur,
                    "not_costed": "the equipment's size isn't known: " + "; ".join(parts)}
        # the exact rate for the arithmetic, rounded only for show: a cost is hours x the mean fraction x a
        # constant, which adds up across months, and rounding the rate first made the months not sum to the
        # year (QA B10: 1,215.06 against 1,213.76)
        # streams: the cost per hour on each energy stream, so faults on the same equipment at the same time
        # don't count the same stream twice (faults.summarize)
        return {"cost_per_hour": round(total, 2), "exact_per_hour": total, "basis": basis, "currency": cur,
                "streams": by_stream, "coef": coef, **({"seasonal": seasonal} if seasonal else {}),
                **({"left_out": left_out} if left_out else {}),
                **({"partial": "; ".join(unpriced)} if unpriced else {})}

    def stream_cost(self, site: str | None, coef: tuple, spans: list) -> float:
        """One energy stream's cost over spans: its kW (coef) at the rate in force in each stretch of them."""
        kw, kind = coef
        if kind == "gas":
            return kw * float(self.tariff(site).get("gas_rate") or 0) * _hours(spans)
        return kw * self.rate_integral(site, spans)[0] / 3600

    def _season(self, equip: str | None, price: dict, stream: str, spans: list) -> tuple[list, list, str]:
        """A seasonal part's time inside spans: (on: its command reads on, read: it has any reading, its word)."""
        flt, word = price["seasonal"][stream]
        sig = self.signal(equip, flt, spans)
        on = sig["on"] if sig else []
        return on, _merged(on + (sig["off"] if sig else [])), word

    @staticmethod
    def _left(word: str, gap: list) -> str:
        return (f"{word} left out for {_hours(gap):,.3f} h: no {word} command reading then "
                f"(a seasonal part is priced only while its command reads on)")

    def in_season(self, rule_key: str, equip: str | None, site: str | None, intervals: list) -> dict | None:
        """#618: a fault that costs a share of the cooling (COOL_SEASON), priced only over its time while the unit's
        cooling command reads on (the fan models' season check, off_schedule): per_hour's answer with "parts"
        [{"what", "stream", "iv", "hours", "cost"}], "hours_priced", "read" (any seasonal reading at all),
        "measured" (every hour had one) and "cool_left" (the time left out for want of a reading, said)."""
        price = self.per_hour(rule_key, equip, site, intervals)
        out = {"price": price}
        if not price or price.get("cost_per_hour") is None:
            return out
        parts, left, measured, read_any = [], [], True, False
        for stream, c in price["coef"].items():
            if stream in price.get("seasonal", {}):
                iv, read, word = self._season(equip, price, stream, intervals)
                gap = _minus(intervals, read)
                measured, read_any = measured and not gap, read_any or bool(read)
                if gap:
                    left.append(self._left(word, gap))
                what = f"{word} (while its command reads on)"
            else:
                iv, what = intervals, {"fan": "fan", "elec": "load", "pump": "pump"}.get(stream, stream)
            parts.append({"what": what, "stream": stream, "iv": iv, "hours": _hours(iv),
                          "cost": self.stream_cost(site, c, iv)})
        priced = _merged([x for p in parts for x in p["iv"]])
        if priced and (self.tariff(site).get("tou") or []) and priced != _merged(list(intervals)):
            # #618 review: on a time-of-use tariff the basis quotes the mean rate over the hours priced, the rate the
            # cost is worked out at, not the mean over the whole fault (its figures are those worked out above)
            again = self.per_hour(rule_key, equip, site, intervals, rate_spans=priced,
                                  rate_over="the hours priced (while its cooling command reads on)")
            if again and again.get("cost_per_hour") is not None:
                out["price"] = {**price, "basis": again["basis"]}
        out.update(parts=parts, hours_priced=_hours(priced), read=read_any, measured=measured, cool_left=left)
        return out

    def off_schedule(self, rule_key: str, equip: str | None, site: str | None, intervals: list) -> dict | None:
        """#476: a fault of a unit running when it should be off, priced only over its time outside the unit's
        schedule (schedule()): each part, fan and the seasonal one, over its own time at the rate in force then
        (#476 review H2, H3, M1). A seasonal part (cooling) counts only the time its command reads on (held as
        validity holds a reading); time its command has no reading is left out of it and said. Hours with no
        occupancy data are neither priced nor called inside the schedule: with any, the cost is a range, from the
        known hours alone to those plus the unknown ones. per_hour's answer with: "parts" [{"what", "hours", "cost"}],
        "exact" (the cost) or "range" [low, high], and the hours."""
        sched = self.schedule(equip, site, intervals)
        price = self.per_hour(rule_key, equip, site, intervals)
        out = {"schedule": sched, "price": price}
        if not price or price.get("cost_per_hour") is None:
            return out
        priced, unknown = sched["priced"], sched["unknown"]
        both = _merged(priced + unknown)
        parts, hi_parts, left = [], [], []
        measured = True
        for stream, c in price["coef"].items():
            if stream in price.get("seasonal", {}):
                on, read, word = self._season(equip, price, stream, both)
                measured = measured and not _minus(priced, read)  # every priced hour had a command reading
                gap = _minus(both, read)  # left out of the figure, or of either end of a range
                if gap:
                    left.append(self._left(word, gap))
                lo_iv, hi_iv = _clip(priced, on), _clip(both, on)
                what = f"{word} (while its command reads on)"
            else:
                lo_iv, hi_iv, what = priced, both, {"fan": "fan", "elec": "load", "pump": "pump"}.get(stream, stream)
            parts.append({"what": what, "stream": stream, "iv": lo_iv, "hours": _hours(lo_iv),
                          "cost": self.stream_cost(site, c, lo_iv)})
            hi_parts.append(self.stream_cost(site, c, hi_iv) if unknown else None)
        out.update(parts=parts, hours_priced=_hours(priced), hours_in_schedule=_hours(sched["in_schedule"]),
                   hours_unknown=_hours(unknown), measured=measured and bool(price.get("seasonal")),
                   cool_left=left)
        low = sum(p["cost"] for p in parts)
        if unknown:
            out["range"] = [low, sum(hi_parts)]
        else:
            out["exact"] = low
        return out
