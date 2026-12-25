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

A rule a person has given a cost per hour keeps that figure: their number,
not the model's. Faults with no energy cost (comfort, a dead sensor, wear)
cost 0 and say what the risk is instead.

SkySpark doesn't price faults; its sparks carry a cost only if the rule's
author computes one. This is the simpler, stated version: rough, but sized
to the equipment, and every figure shows its working.
"""

from __future__ import annotations

import math

import numpy as np

COP = {"cool": 3.5, "rtu": 3.0}        # kW of cooling per kW of electricity (chiller plant; packaged unit)
BOILER_EFF = 0.85
GAS_RATE = 0.035                        # per kWh of fuel, about 1.03 per therm, when the tariff has no gas_rate
ELEC_RATE = 0.12                        # per kWh, when the site has no tariff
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


def _kw(v) -> float | None:
    """A rating as kW (thermal or electric), from Haystack's units; None if it isn't one."""
    val = getattr(v, "val", v)
    unit = (getattr(v, "unit", None) or "").lower()
    if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
        return None
    return float(val) * {"tonref": 3.517, "ton": 3.517, "tons": 3.517, "tr": 3.517, "kbtu/h": 0.2931,
                         "mbh": 0.2931, "btu/h": 0.0002931, "kw": 1.0, "w": 0.001, "hp": 0.7457,
                         "mw": 1000.0, "": 1.0}.get(unit, math.nan)


def _kind(rec: dict) -> str | None:
    for k in ("chiller", "boiler", "pump", "vav", "rtu", "ahu", "meter"):
        if rec.get(k) is not None:
            return k
    if rec.get("heatPump") is not None:
        return "rtu"
    return None


class Pricer:
    """Costs per hour for fault rows, with their working. One per summary: it caches
    equipment, their points and tariffs."""

    def __init__(self, app):
        from baler.single import energy

        self.app = app
        self._tariffs = energy.tariff_for_sites
        self._recs: dict = {}
        self._points: dict = {}
        self._tariff: dict = {}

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
                rows = self.app.backend.read_filter(f"point and equipRef==@{equip} and ({flt})", 50)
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
        if kw and not math.isnan(kw):
            return kw, f"{tag} {kw:,.0f} kW"
        if stream == "fan":
            v = rec.get("designAirFlow")
            cfm = getattr(v, "val", v)
            if isinstance(cfm, (int, float)) and not isinstance(cfm, bool) and cfm > 0:
                kw = cfm * W_PER_CFM / 1000
                return kw, f"designAirFlow {cfm:,.0f} cfm at {W_PER_CFM:g} W/cfm = {kw:,.1f} kW"
        d = DEFAULTS.get(kind or "", {})
        if stream in d and d[stream] > 0:
            return d[stream], f"no rating: {d['label']} assumed, {d[stream]:,.0f} kW"
        return None, f"no {stream} size known"

    def per_hour(self, rule_key: str | None, equip: str | None, site: str | None, spans: list) -> dict | None:
        """{cost_per_hour, basis, currency} for a pack rule's fault on an equip, or None (no model)."""
        if rule_key not in MODELS or not spans:
            return None
        streams, what = MODELS[rule_key]
        t = self.tariff(site)
        cur = t.get("currency") or "USD"
        elec = float(t.get("energy_rate") or 0) or None
        elec_note = f"{elec:g} {cur}/kWh" if elec else f"no tariff: {ELEC_RATE:g} {cur}/kWh assumed"
        elec = elec or ELEC_RATE
        gas = float(t.get("gas_rate") or 0) or GAS_RATE
        gas_note = (f"gas {gas:g} {cur}/kWh" if t.get("gas_rate") else f"gas {GAS_RATE:g} {cur}/kWh assumed (about 1.03/therm)")
        if not streams:  # QA B8: no energy model is "not costed", never 0.00 (which reads as "costs nothing")
            return {"cost_per_hour": None, "basis": what, "currency": cur, "not_costed": f"not an energy fault: {what}"}
        total, parts, sized = 0.0, [], 0
        kind = _kind(self._rec(equip)) if equip else None
        for stream, frac in streams:
            if isinstance(frac, tuple):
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
                c = f * kw / cop * elec
                parts.append(f"cooling {snote} × {fnote} ÷ COP {cop:g} × {elec_note}")
            elif stream == "heat":
                c = f * kw / BOILER_EFF * gas
                parts.append(f"heating {snote} × {fnote} ÷ {BOILER_EFF:.0%} boiler × {gas_note}")
            else:
                c = f * kw * elec
                parts.append(f"{stream} {snote} × {fnote} × {elec_note}")
            total += c
        basis = f"{what}: " + "; ".join(parts)
        if not sized:  # nothing to size it by: unknown, not zero
            return {"cost_per_hour": None, "basis": basis, "currency": cur,
                    "not_costed": "the equipment's size isn't known: " + "; ".join(parts)}
        # the exact rate for the arithmetic, rounded only for show: a cost is hours x the mean fraction x a
        # constant, which adds up across months, and rounding the rate first made the months not sum to the
        # year (QA B10: 1,215.06 against 1,213.76)
        return {"cost_per_hour": round(total, 2), "exact_per_hour": total, "basis": basis, "currency": cur}
