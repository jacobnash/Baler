"""
A deterministic synthetic building portfolio, as Hayson records, for tests.

Deterministic from a seed: the same seed gives the same records and the
same samples on every machine.

Shape (defaults): 3 sites, each with 4 AHUs, 20 VAVs per AHU, a plant of
2 chillers, 2 pumps and 2 boilers, and 3 electric meters. SMALL is the
shape the tests use. A year of history (2026, America/New_York) at 15
minutes can be generated per point from (seed, bid) alone.

Every record carries `bid`, a stable string id ("s1.ahu2.vav07.zat").
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

SEED = 20261221
TZ = "New_York"
IANA = "America/New_York"
YEAR_START = datetime(2026, 1, 1, tzinfo=ZoneInfo(IANA))
YEAR_END = datetime(2027, 1, 1, tzinfo=ZoneInfo(IANA))
INTERVAL_MIN = 15

SITES = [
    ("s1", "Riverside Hospital", 1),
    ("s2", "Northgate Clinic", 2),
    ("s3", "Eastside Offices", 3),
]

# (suffix, dis, kind, unit, markers, signal)
AHU_POINTS = [
    ("dat", "Discharge Air Temp", "Number", "°F", "discharge air temp sensor", ("temp", 55, 3, 2)),
    ("datsp", "Discharge Air Temp Setpoint", "Number", "°F", "discharge air temp sp", ("const", 55, 0, 0)),
    ("rat", "Return Air Temp", "Number", "°F", "return air temp sensor", ("temp", 72, 2, 1)),
    ("mat", "Mixed Air Temp", "Number", "°F", "mixed air temp sensor", ("temp", 62, 6, 2)),
    ("oat", "Outside Air Temp", "Number", "°F", "outside air temp sensor", ("outdoor", 55, 20, 3)),
    ("dap", "Duct Static Pressure", "Number", "inH₂O", "discharge air pressure sensor", ("temp", 1.5, 0.2, 0.05)),
    ("dapsp", "Duct Static Pressure Setpoint", "Number", "inH₂O", "discharge air pressure sp", ("const", 1.5, 0, 0)),
    ("sfs", "Supply Fan Status", "Bool", None, "discharge air fan run sensor", ("occ", 0, 0, 0)),
    ("sfc", "Supply Fan Command", "Bool", None, "discharge air fan run cmd", ("occ", 0, 0, 0)),
    ("sfspd", "Supply Fan Speed", "Number", "%", "discharge air fan speed sensor", ("pct", 60, 25, 3)),
    ("ccv", "Cooling Valve", "Number", "%", "cool valve cmd", ("pct", 30, 30, 5)),
    ("hcv", "Heating Valve", "Number", "%", "heat valve cmd", ("pct", 15, 15, 5)),
    ("oad", "Outside Air Damper", "Number", "%", "outside air damper cmd", ("pct", 30, 20, 3)),
    ("rah", "Return Air Humidity", "Number", "%RH", "return air humidity sensor", ("temp", 45, 8, 2)),
    ("filt", "Filter Differential Pressure", "Number", "inH₂O", "filter pressure sensor", ("temp", 0.6, 0.1, 0.02)),
]
VAV_POINTS = [
    ("zat", "Zone Air Temp", "Number", "°F", "zone air temp sensor", ("temp", 72, 1.5, 0.5)),
    ("zatsp", "Zone Air Temp Setpoint", "Number", "°F", "zone air temp sp", ("const", 72, 0, 0)),
    ("flow", "Discharge Air Flow", "Number", "cfm", "discharge air flow sensor", ("pct", 400, 150, 20)),
    ("flowsp", "Discharge Air Flow Setpoint", "Number", "cfm", "discharge air flow sp", ("pct", 400, 150, 0)),
    ("dmp", "Damper Position", "Number", "%", "damper cmd", ("pct", 50, 30, 5)),
    ("rhv", "Reheat Valve", "Number", "%", "reheat valve cmd", ("pct", 20, 20, 5)),
    ("occ", "Zone Occupied", "Bool", None, "occupied sensor", ("occ", 0, 0, 0)),
]
CHILLER_POINTS = [
    ("chwst", "Chilled Water Supply Temp", "Number", "°F", "leaving chilled water temp sensor", ("temp", 44, 1, 0.3)),
    ("chwrt", "Chilled Water Return Temp", "Number", "°F", "entering chilled water temp sensor", ("temp", 54, 2, 0.5)),
    ("chwsp", "Chilled Water Setpoint", "Number", "°F", "leaving chilled water temp sp", ("const", 44, 0, 0)),
    ("kw", "Chiller Power", "Number", "kW", "elec power sensor", ("load", 180, 120, 10)),
    ("run", "Chiller Run", "Bool", None, "run sensor", ("occ", 0, 0, 0)),
    ("cmd", "Chiller Enable", "Bool", None, "enable cmd", ("occ", 0, 0, 0)),
    ("cwst", "Condenser Water Supply Temp", "Number", "°F", "entering condenser water temp sensor", ("temp", 80, 4, 1)),
    ("load", "Chiller Load", "Number", "%", "load sensor", ("pct", 55, 30, 5)),
]
PUMP_POINTS = [
    ("run", "Pump Run", "Bool", None, "run sensor", ("occ", 0, 0, 0)),
    ("spd", "Pump Speed", "Number", "%", "speed sensor", ("pct", 70, 20, 3)),
    ("dp", "Differential Pressure", "Number", "psi", "water pressure sensor", ("temp", 15, 2, 0.5)),
    ("kw", "Pump Power", "Number", "kW", "elec power sensor", ("load", 12, 6, 1)),
]
BOILER_POINTS = [
    ("hwst", "Hot Water Supply Temp", "Number", "°F", "leaving hot water temp sensor", ("temp", 160, 8, 2)),
    ("hwrt", "Hot Water Return Temp", "Number", "°F", "entering hot water temp sensor", ("temp", 140, 8, 2)),
    ("hwsp", "Hot Water Setpoint", "Number", "°F", "leaving hot water temp sp", ("const", 160, 0, 0)),
    ("run", "Boiler Run", "Bool", None, "run sensor", ("occ", 0, 0, 0)),
    ("fire", "Firing Rate", "Number", "%", "fire rate sensor", ("pct", 40, 30, 5)),
    ("gas", "Gas Flow", "Number", "ft³/h", "gas flow sensor", ("load", 900, 600, 40)),
]
METER_POINTS = [
    ("kw", "Demand", "Number", "kW", "elec power sensor", ("load", 600, 350, 25)),
    ("kwh", "Energy", "Number", "kWh", "elec energy sensor", ("energy", 600, 350, 25)),
    ("v", "Voltage", "Number", "V", "elec volt sensor", ("temp", 480, 4, 1)),
    ("pf", "Power Factor", "Number", "_", "elec pf sensor", ("temp", 0.92, 0.03, 0.01)),
]


@dataclass(frozen=True)
class Shape:
    ahus: int = 4
    vavs_per_ahu: int = 20
    chillers: int = 2
    pumps: int = 2
    boilers: int = 2
    meters: int = 3
    sites: int = 3


SMALL = Shape(ahus=2, vavs_per_ahu=3, chillers=1, pumps=1, boilers=1, meters=1, sites=2)


M = {"_kind": "marker"}  # a Hayson Marker (plain JSON true is a Bool true)


def _markers(text: str) -> dict:
    return {m: M for m in text.split()}


def _sites(n: int) -> list[tuple[str, str, int]]:
    """The three named sites, then (for the scaling ladder) generated ones:
    s4 "Site 4", ... The first three never change."""
    return list(SITES[:n]) + [(f"s{i}", f"Site {i}", i) for i in range(len(SITES) + 1, n + 1)]


def shape_for_points(points: int) -> Shape:
    """The full shape with as many sites as `points` needs (668 per site)."""
    per = len(records(Shape(sites=1))) - 1 - sum(1 for r in records(Shape(sites=1)) if r.get("equip"))
    return Shape(sites=max(1, round(points / per)))


def records(shape: Shape = Shape()) -> list[dict]:
    """Every site, equip and point record, as Hayson dicts (markers {"_kind": "marker"}),
    refs as {"_kind": "ref", "val": bid} (Hayson), numbers as Hayson
    numbers. Sites first, then equips, then points (import order)."""
    out: list[dict] = []

    def ref(bid):
        return {"_kind": "ref", "val": bid}

    def equip(bid, dis, site, markers, extra=None):
        rec = {"id": ref(bid), "bid": bid, "dis": dis, "equip": M, "siteRef": ref(site), **_markers(markers)}
        rec.update(extra or {})
        out.append(rec)

    def points(equip_bid, site, spec):
        for suffix, dis, kind, unit, markers, signal in spec:
            bid = f"{equip_bid}.{suffix}"
            rec = {"id": ref(bid), "bid": bid, "dis": f"{equip_bid.upper()} {dis}", "point": M, "his": M,
                   "kind": kind, "tz": TZ, "equipRef": ref(equip_bid), "siteRef": ref(site), **_markers(markers),
                   "signal": signal[0]}
            if unit:
                rec["unit"] = unit
            out.append(rec)

    for sid, sdis, sn in _sites(shape.sites):
        out.append({"id": ref(sid), "bid": sid, "dis": sdis, "site": M, "tz": TZ,
                    "area": {"_kind": "number", "val": 120000 / sn, "unit": "ft²"},
                    "geoCity": ["Boston", "Albany", "Hartford"][(sn - 1) % 3], "geoCountry": "US"})
    equips: list[tuple[str, str, list]] = []
    for sid, _sdis, _sn in _sites(shape.sites):
        for a in range(1, shape.ahus + 1):
            ahu = f"{sid}.ahu{a}"
            equip(ahu, f"{sid.upper()} AHU-{a}", sid, "ahu airHandlingEquip")
            equips.append((ahu, sid, AHU_POINTS))
            for v in range(1, shape.vavs_per_ahu + 1):
                vav = f"{ahu}.vav{v:02d}"
                equip(vav, f"{sid.upper()} VAV-{a}-{v:02d}", sid, "vav terminalUnit airTerminalUnit",
                      {"airRef": ref(ahu)})
                equips.append((vav, sid, VAV_POINTS))
        for kind, n, spec, markers in (("ch", shape.chillers, CHILLER_POINTS, "chiller"),
                                       ("pump", shape.pumps, PUMP_POINTS, "pump chilled water"),
                                       ("blr", shape.boilers, BOILER_POINTS, "boiler hot water"),
                                       ("mtr", shape.meters, METER_POINTS, "meter elec")):
            for i in range(1, n + 1):
                bid = f"{sid}.{kind}{i}"
                equip(bid, f"{sid.upper()} {kind.upper()}-{i}", sid, markers)
                equips.append((bid, sid, spec))
    for bid, sid, spec in equips:
        points(bid, sid, spec)
    return out


def realistic(recs: list[dict]) -> list[dict]:
    """The bench records retagged as real sites tag them (rule-engine review): the bench was built to the rule
    packs' own tag sets, which is what hid their blind spots. On the first two sites:
    - s2.ahu1's VAVs point at their AHU by ahuRef (Baler's ref dialog writes it), not airRef;
    - s2.ahu2's supply fan status is `discharge fan run sensor` (no `air`, Haystack 3 style);
    - a rooftop unit, s1.rtu1, serving one zone itself: a zone temperature and a `fan run sensor`, no airRef;
    - s1.ch1 also carries its chilled water pump's run status (`pump run sensor`), listed before its own;
    - s1.ahu1's valves and damper are trended on change of value (hisMode "cov");
    - a clinical space: s2.ahu2's VAV-01 serves an operating room (`clinical`), so s2.ahu2 serves it too; and a lab:
      s1.rtu1 serves one (`lab`) (health_safety: no energy advice there). Baler's store has no space records (the
      import keeps sites, equips and points), so the marker is on the equipment serving the space.
    String enum statuses ("ON", "Running") are values, not tags: a fixture writes them."""
    out = []
    for r in recs:
        r = dict(r)
        bid = r["bid"]
        if bid.startswith("s2.ahu1.vav") and "airRef" in r and bid.count(".") == 2:
            r["ahuRef"] = r.pop("airRef")
        if bid == "s2.ahu2.sfs":
            r.pop("air", None)
        if bid in ("s1.ahu1.hcv", "s1.ahu1.ccv", "s1.ahu1.oad"):
            r["hisMode"] = "cov"
        if bid == "s2.ahu2.vav01":
            r["clinical"] = M
        if bid == "s1.ch1.run":
            out.append({"id": {"_kind": "ref", "val": "s1.ch1.chwp"}, "bid": "s1.ch1.chwp", "dis": "S1.CH1 CHW Pump Run",
                        "point": M, "his": M, "kind": "Bool", "tz": r.get("tz", TZ), "equipRef": r["equipRef"],
                        "siteRef": r["siteRef"], **_markers("chilled water pump run sensor")})
        out.append(r)
    site = next(r for r in out if r["bid"] == "s1")
    tz = site.get("tz", TZ)
    out.append({"id": {"_kind": "ref", "val": "s1.rtu1"}, "bid": "s1.rtu1", "dis": "S1 RTU-1", "equip": M,
                "siteRef": {"_kind": "ref", "val": "s1"}, **_markers("rtu airHandlingEquip lab")})
    for suffix, dis, kind, unit, tags in (("zat", "Zone Air Temp", "Number", "°F", "zone air temp sensor"),
                                          ("fan", "Fan Status", "Str", None, "fan run sensor")):
        rec = {"id": {"_kind": "ref", "val": f"s1.rtu1.{suffix}"}, "bid": f"s1.rtu1.{suffix}", "dis": f"S1.RTU1 {dis}",
               "point": M, "his": M, "kind": kind, "tz": tz, "equipRef": {"_kind": "ref", "val": "s1.rtu1"},
               "siteRef": {"_kind": "ref", "val": "s1"}, **_markers(tags)}
        if unit:
            rec["unit"] = unit
        out.append(rec)
    return out


def point_records(shape: Shape = Shape()) -> list[dict]:
    return [r for r in records(shape) if r.get("point")]


_SIGNALS = {s[0]: s[5] for spec in (AHU_POINTS, VAV_POINTS, CHILLER_POINTS, PUMP_POINTS, BOILER_POINTS, METER_POINTS)
            for s in spec}


def timestamps(start: datetime = YEAR_START, end: datetime = YEAR_END, interval_min: int = INTERVAL_MIN) -> np.ndarray:
    """Sample times in [start, end) as int64 epoch seconds, aligned to the
    interval from YEAR_START, so any span reproduces the same instants."""
    step = interval_min * 60
    base = int(YEAR_START.timestamp())
    first = base + -(-(int(start.timestamp()) - base) // step) * step
    return np.arange(first, int(end.timestamp()), step, dtype=np.int64)


def series(rec: dict, ts: np.ndarray, seed: int = SEED) -> np.ndarray:
    """The point's value at each epoch second in `ts`: float64, or bool for
    Bool points. Pure in (seed, bid, ts): noise is drawn per sample from a
    counter-based hash, so any slice of the year regenerates exactly."""
    kind, mid, amp, noise_amp = _SIGNALS_BY_BID(rec)
    h = zlib.crc32(f"{seed}:{rec['bid']}".encode())
    # local hour-of-day/day-of-year for the diurnal/seasonal shapes (EST, no
    # DST shift: the shape only has to be deterministic, not civil-exact)
    local = ts - 5 * 3600
    hour = (local % 86400) / 3600.0
    doy = (local // 86400) % 365
    occupied = (hour >= 6) & (hour < 19) & (((local // 86400) + 3) % 7 < 5)  # weekdays (1970-01-01 was a Thursday)
    if kind == "occ":
        return occupied ^ (_noise(h, ts) > 0.97)
    season = -np.cos(2 * np.pi * (doy - 15) / 365.0)  # -1 mid-January, +1 mid-July
    diurnal = np.sin(2 * np.pi * (hour - 9) / 24.0)
    n = (_noise(h, ts) - 0.5) * 2 * noise_amp
    phase = (h % 1000) / 1000.0
    if kind == "const":
        return np.full(ts.shape, float(mid))
    if kind == "outdoor":
        v = mid + amp * season + 8 * diurnal + n
    elif kind == "temp":
        v = mid + amp * 0.5 * season + amp * 0.5 * diurnal * (0.5 + phase) + n
    elif kind == "pct":
        v = np.clip(mid + amp * season * (0.5 + phase) + amp * 0.3 * diurnal + n, 0, 100 if mid <= 100 else None)
        v = v * occupied + (mid * 0.1) * ~occupied if mid > 100 else v
    elif kind in ("load", "energy"):
        v = np.maximum(0, mid + amp * season * 0.6 + amp * 0.4 * diurnal + n) * np.where(occupied, 1.0, 0.45)
        if kind == "energy":  # a register: cumulative kWh since the year began
            return np.round(np.cumsum(v * INTERVAL_MIN / 60.0) + _offset_kwh(rec, ts), 3)
    else:
        raise ValueError(kind)
    return np.round(v, 3)


def _offset_kwh(rec: dict, ts: np.ndarray) -> float:
    """A register's reading before ts[0], so a slice of the year continues
    the same running total the full year has (sum of every earlier sample)."""
    if not len(ts) or ts[0] <= int(YEAR_START.timestamp()):
        return 0.0
    earlier = timestamps(YEAR_START, datetime.fromtimestamp(int(ts[0]), ZoneInfo(IANA)))
    base = dict(rec)
    base["signal"] = "load"
    return float(np.sum(series(base, earlier) * INTERVAL_MIN / 60.0)) if len(earlier) else 0.0


def _SIGNALS_BY_BID(rec: dict):
    suffix = rec["bid"].rsplit(".", 1)[1]
    kind, mid, amp, noise = _SIGNALS[suffix]
    if rec.get("signal") == "load" and kind == "energy":
        kind = "load"
    return kind, mid, amp, noise


def _noise(h: int, ts: np.ndarray) -> np.ndarray:
    """Uniform [0, 1) per (point hash, timestamp): splitmix64 of the two."""
    x = (ts.astype(np.uint64) * np.uint64(0x9E3779B97F4A7C15)) ^ np.uint64(h * 0x632BE59BD9B4E019 & 0xFFFFFFFFFFFFFFFF)
    x ^= x >> np.uint64(30)
    x *= np.uint64(0xBF58476D1CE4E5B9)
    x ^= x >> np.uint64(27)
    x *= np.uint64(0x94D049BB133111EB)
    x ^= x >> np.uint64(31)
    return (x >> np.uint64(11)).astype(np.float64) / float(1 << 53)

