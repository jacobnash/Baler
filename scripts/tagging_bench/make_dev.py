"""Development datasets for the tagging workbench: Baler's demo sites and the calc-bench rig, stripped to the
shape a controller exposes (names, units, kinds, values, history; no Haystack tags), then made realistically
bad. The answers (the demo's own tags) go to truth.json beside them. Format: tagging-work/RAW-FORMAT.md.

    python scripts/tagging_bench/make_dev.py OUT_DIR [--rig RIG_DATA_DIR]

Four naming conventions, one per dataset (these are the *development* conventions: the held-back sites used
for the final measurement are generated separately and were not seen while building):

  hospital  BACnet, a device per equip (`AHU-1`), short hyphenated object names (`SA-T`, `CHW-VLV`)
  office    Niagara slot paths (`/Drivers/BacnetNetwork/RTU_2/points/DischAirTemp`), camel case
  school    a flat Modbus/SQL tag list, all caps with underscores (`SCH_AHU01_SAT`)
  rig       three sites, `Bldg{n}/AHU3/VAV14/ZNT`-style topics (the bench's 2,000 points, 240 VAVs)

Synthetic throughout: the history is Baler's demo simulation (or the bench rig's), not a building's.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from baler.single import demo, demo_sites

START = datetime(2026, 4, 6, tzinfo=timezone.utc)
END = datetime(2026, 4, 20, tzinfo=timezone.utc)
EQUIP_MARKERS = {"ahu": "ahu airHandlingEquip", "vav": "vav terminalUnit airTerminalUnit", "chiller": "chiller",
                 "pump": "pump chilled water", "boiler": "boiler hot water", "meter": "meter elec", "rtu": "rtu"}
SPEC = {"ahu": demo.AHU, "vav": demo.VAV, "chiller": demo.CHILLER, "pump": demo.PUMP, "boiler": demo.BOILER,
        "meter": demo.METER, "rtu": demo_sites.RTU}
_TYPE = {"ahu": "ahu", "vav": "vav", "ch": "chiller", "pump": "pump", "blr": "boiler", "mtr": "meter", "rtu": "rtu"}

# ---------------------------------------------------------------- naming conventions (development only)
HOSP = {"dat": "SA-T", "datsp": "SA-T-SP", "rat": "RA-T", "mat": "MA-T", "oat": "OA-T", "dap": "DSP", "dapsp": "DSP-SP",
        "sfs": "SF-S", "sfc": "SF-C", "sfspd": "SF-VFD", "ccv": "CHW-VLV", "hcv": "HW-VLV", "oad": "OA-DMPR",
        "rah": "RA-H", "filt": "FLT-DP", "zat": "ZN-T", "zatsp": "ZN-T-SP", "flow": "SA-FLOW", "flowsp": "SA-FLOW-SP",
        "dmp": "DMPR-POS", "rhv": "RH-VLV", "occ": "OCC", "chwst": "CHWS-T", "chwrt": "CHWR-T", "chwsp": "CHWS-SP",
        "kw": "KW", "run": "STATUS", "cmd": "ENABLE", "cwst": "CWS-T", "load": "LOAD", "spd": "VFD-SPD", "dp": "DP",
        "hwst": "HWS-T", "hwrt": "HWR-T", "hwsp": "HWS-SP", "fire": "FIRE-RATE", "gas": "GAS-FLOW", "kwh": "KWH",
        "v": "VOLTS", "pf": "PF"}
OFFICE = {"dat": "DischAirTemp", "datsp": "DischAirTempSp", "sfs": "SupplyFanStatus", "heat": "HeatStage1",
          "cool": "CoolStage1", "zat": "SpaceTemp", "zatsp": "SpaceTempSp", "occ": "OccMode", "kw": "kW",
          "kwh": "kWh", "v": "Volts", "pf": "PowerFactor"}
SCHOOL = {"dat": "SAT", "datsp": "SATSP", "rat": "RAT", "mat": "MAT", "oat": "OAT", "dap": "SSP", "dapsp": "SSPSP",
          "sfs": "SFST", "sfc": "SFSS", "sfspd": "SFSPD", "ccv": "CCV", "hcv": "HCV", "oad": "OAD", "rah": "RARH",
          "filt": "FILTDP", "kw": "KW", "kwh": "KWH", "v": "VOLT", "pf": "PF"}
RIG = {"dat": "DAT", "datsp": "DATSP", "rat": "RAT", "mat": "MAT", "oat": "OAT", "dap": "DSP", "dapsp": "DSPSP",
       "sfs": "SF_STS", "sfc": "SF_CMD", "sfspd": "SF_SPD", "ccv": "CLG_VLV", "hcv": "HTG_VLV", "oad": "OA_DMP",
       "rah": "RA_RH", "filt": "FILT_DP", "zat": "ZNT", "zatsp": "ZNT_SP", "flow": "AIRFLOW", "flowsp": "AIRFLOW_SP",
       "dmp": "DMP", "rhv": "RHT_VLV", "occ": "OCC_STS", "chwst": "CHWST", "chwrt": "CHWRT", "chwsp": "CHWST_SP",
       "kw": "KW", "run": "RUN", "cmd": "EN", "cwst": "CWST", "load": "LOAD", "spd": "SPD", "dp": "DP",
       "hwst": "HWST", "hwrt": "HWRT", "hwsp": "HWST_SP", "fire": "FIRE", "gas": "GAS", "kwh": "KWH", "v": "V",
       "pf": "PF"}

BACNET_UNITS = {"°F": "degrees-fahrenheit", "%": "percent", "inH₂O": "inches-of-water", "cfm": "cubic-feet-per-minute",
                "kW": "kilowatts", "kWh": "kilowatt-hours", "V": "volts", "%RH": "percent-relative-humidity",
                "psi": "pounds-force-per-square-inch", "ft³/h": "cubic-feet-per-hour", "_": "no-units", None: None}
CAPS_UNITS = {"°F": "DEG F", "%": "PCT", "inH₂O": "IN WC", "cfm": "CFM", "kW": "KW", "kWh": "KWH", "V": "VOLTS",
              "%RH": "%RH", "psi": "PSI", "ft³/h": "CFH", "_": "", None: None}
NIAGARA_UNITS = {"°F": "°F", "%": "%", "inH₂O": "in/wc", "cfm": "cfm", "kW": "kW", "kWh": "kWh", "V": "V",
                 "%RH": "%RH", "psi": "psi", "ft³/h": "ft³/h", "_": "null", None: None}


def _markers(text: str) -> list[str]:
    return sorted(text.split())


def _object_type(kind: str, markers: str, writable: bool) -> str:
    io = "output" if writable and ("cmd" in markers.split()) else "value" if writable else "input"
    return ("binary-" if kind == "Bool" else "analog-") + io


class Builder:
    def __init__(self, name: str, seed: int):
        self.name, self.rng, self.prng = name, np.random.default_rng(seed), random.Random(seed)
        self.points, self.hist, self.truth = [], {}, {"points": {}, "equips": {}, "sites": {}}

    def add_equip(self, key, typ, site, dis, air=None, plant=None):
        self.truth["equips"][key] = {"type": typ, "markers": _markers("equip " + EQUIP_MARKERS[typ]), "site": site,
                                     "dis": dis, "airRef": air, "plantRef": plant}

    def add_point(self, rec: dict, t_ms: np.ndarray, vals: np.ndarray, truth: dict):
        self.points.append(rec)
        self.hist[rec["key"]] = (t_ms, vals)
        self.truth["points"][rec["key"]] = {**truth, "defects": []}

    # ------------------------------------------------------------ defects
    def make_bad(self, rate: float = 0.22):
        """Plant the defects on about `rate` of the points, each recorded in truth."""
        keys = [p["key"] for p in self.points]
        by_key = {p["key"]: p for p in self.points}
        pick = self.prng.sample(keys, int(len(keys) * rate))
        kinds = ["cryptic", "unit_wrong", "unit_missing", "dead", "stuck", "kind_confused", "cov_gaps"]
        for i, k in enumerate(pick):
            p, tr = by_key[k], self.truth["points"][k]
            d = kinds[i % len(kinds)]
            t, v = self.hist[k]
            if d == "cryptic":
                p["description"] = p.get("dis") or p["name"] if self.prng.random() < 0.5 else None
                p["name"] = f"{'AV' if p['kind'] == 'Number' else 'BV'}-{self.prng.randint(1, 400)}"
                p["dis"] = None
            elif d == "unit_wrong" and p["unit"]:
                p["unit"] = {"°F": "°C", "%": "no-units", "cfm": "l/s", "kW": "W"}.get(tr["unit"], "no-units")
            elif d in ("unit_wrong", "unit_missing"):
                if not p["unit"]:
                    continue
                p["unit"], d = None, "unit_missing"
            elif d == "dead":
                cut = t[0] + 3 * 86_400_000
                self.hist[k] = (t[t < cut], v[t < cut])
            elif d == "stuck":
                v = v.copy()
                v[len(v) // 7:] = v[len(v) // 7]
                self.hist[k] = (t, v)
            elif d == "kind_confused":
                if p["kind"] == "Bool":
                    p["kind"] = "Str"
                    p["object_type"] = "character-string-value"
                    self.hist[k] = (t, np.where(v > 0.5, "ON", "OFF"))
                else:
                    p["kind"] = "Str"
                    self.hist[k] = (t, np.array([f"{x:.1f}" for x in v]))
            elif d == "cov_gaps":
                keep = self.rng.random(len(t)) < 0.15
                keep[0] = True
                self.hist[k] = (t[keep], v[keep])
            tr["defects"].append(d)
        # enums with no state text: every occupied point of one in three equips becomes a 3-state enum
        for p in self.points:
            tr = self.truth["points"][p["key"]]
            if tr["markers"] == ["occupied", "sensor"] and self.prng.random() < 0.35 and not tr["defects"]:
                t, v = self.hist[p["key"]]
                self.hist[p["key"]] = (t, np.where(v > 0.5, 1.0, 2.0))
                p.update(kind="Number", object_type="multi-state-input", state_text=None, unit=None)
                tr["defects"].append("enum_no_text")
        # duplicates: 2 % of points appear twice (a second integration of the same object)
        for k in self.prng.sample(keys, max(1, len(keys) // 50)):
            p = dict(by_key[k])
            nk = k + "~dup"
            p["key"] = nk
            p["path"] = (p["path"] or "") + "_1" if p.get("path") else None
            p["name"] = p["name"] + ("_1" if self.prng.random() < 0.5 else "")
            self.points.append(p)
            self.hist[nk] = self.hist[k]
            self.truth["points"][nk] = {**self.truth["points"][k], "defects": [f"duplicate_of:{k}"]}
        # a timezone problem: one device stamps its local time as UTC
        devs = sorted({p["device"]["name"] for p in self.points if p.get("device")})
        if devs:
            bad = self.prng.choice(devs)
            for p in self.points:
                if p.get("device") and p["device"]["name"] == bad:
                    t, v = self.hist[p["key"]]
                    off = pd.Timestamp(int(t[0]), unit="ms", tz="UTC").tz_convert(
                        self.truth["sites"][p["site"]]["tz"]).utcoffset().total_seconds() * 1000
                    self.hist[p["key"]] = (t + int(off), v)
                    self.truth["points"][p["key"]]["defects"].append("tz_wrong")

    def write(self, out: Path):
        d = out / self.name
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "points.jsonl", "w") as f:
            f.writelines(json.dumps(p) + "\n" for p in self.points)
        rows = []
        for k, (t, v) in self.hist.items():
            num = v.astype(float) if v.dtype.kind in "fbiu" else np.full(len(v), np.nan)
            text = None if v.dtype.kind in "fbiu" else v.astype(str)
            rows.append(pd.DataFrame({"key": k, "ts": t.astype(np.int64), "num": num,
                                      "text": text if text is not None else pd.Series([None] * len(v), dtype=object)}))
        pd.concat(rows, ignore_index=True).to_parquet(d / "history.parquet", index=False)
        (d / "truth.json").write_text(json.dumps(self.truth, indent=1, sort_keys=True))
        return len(self.points)


def _equip_type(bid: str) -> str:
    tail = bid.split(".")[-1]
    return _TYPE[tail.rstrip("0123456789")]


def _demo_points(recs):
    """(equip bid, point suffix, rec) for every point of a demo record list."""
    for r in recs:
        if r.get("point"):
            bid = r["bid"]
            yield bid.rsplit(".", 1)[0], bid.rsplit(".", 1)[1], r


def _spec_row(typ: str, suffix: str):
    return next(s for s in SPEC[typ] if s[0] == suffix)


def hospital(out: Path) -> int:
    b = Builder("hospital", 101)
    site = "Mercy General"
    b.truth["sites"][site] = {"tz": demo.IANA}
    t, v = demo.simulate(START, END)
    t_ms = (t * 1000).astype(np.int64)
    recs = demo.records()
    inst = 1000
    for r in recs:
        if r.get("equip"):
            bid = r["bid"]
            typ = _equip_type(bid)
            air = r["airRef"]["val"] if r.get("airRef") else None
            b.add_equip(bid, typ, site, r["dis"], air=air)
    for ebid, suf, r in _demo_points(recs):
        typ = _equip_type(ebid)
        _, dis, kind, unit, markers = _spec_row(typ, suf)
        eq = b.truth["equips"][ebid]["dis"]
        inst += 1
        writable = "sp" in markers.split() or "cmd" in markers.split()
        name = HOSP[suf]
        rec = {"key": r["bid"], "site": site, "source": "bacnet",
               "device": {"name": eq, "instance": 100000 + zlib.crc32(ebid.encode()) % 9000, "description": None, "vendor": "Acme Controls"},
               "path": None, "name": name, "dis": None,
               "description": dis if b.prng.random() < 0.6 else None,
               "unit": BACNET_UNITS.get(unit), "kind": kind, "object_type": _object_type(kind, markers, writable),
               "instance": inst % 100, "state_text": ["Off", "On"] if kind == "Bool" else None,
               "facets": None, "writable": writable, "tz": demo.IANA, "tags": {}}
        x = v[r["bid"]]
        b.add_point(rec, t_ms, x.astype(float), {"markers": _markers(markers), "equip": ebid, "unit": unit,
                                                 "kind": kind})
    b.make_bad()
    return b.write(out)


def _site_dataset(name: str, bid: str, site: str, conv: dict, style: str, seed: int, out: Path) -> int:
    b = Builder(name, seed)
    s = demo_sites._site(bid)
    b.truth["sites"][site] = {"tz": s["iana"]}
    t, v, _oat = demo_sites.simulate(bid, START, END)
    t_ms = (t * 1000).astype(np.int64)
    recs = [r for r in demo_sites.records() if r["bid"].split(".")[0] == bid]
    for r in recs:
        if r.get("equip"):
            b.add_equip(r["bid"], _equip_type(r["bid"]), site, r["dis"])
    for ebid, suf, r in _demo_points(recs):
        typ = _equip_type(ebid)
        _, dis, kind, unit, markers = _spec_row(typ, suf)
        eq = b.truth["equips"][ebid]["dis"]
        writable = "sp" in markers.split() or "cmd" in markers.split()
        n = ebid.split(".")[-1]
        if style == "niagara":
            folder = eq.replace("-", "_")
            name = conv[suf]
            rec = {"path": f"/Drivers/BacnetNetwork/{folder}/points/{name}", "name": name,
                   "dis": None if b.prng.random() < 0.5 else f"{eq} {dis}", "source": "niagara",
                   "device": {"name": folder, "instance": None, "description": None, "vendor": None},
                   "unit": NIAGARA_UNITS.get(unit), "facets": {"precision": 1} if kind == "Number" else
                   {"trueText": "On", "falseText": "Off"}}
        else:
            name = f"SCH_{n.upper().rstrip('0123456789')}{int(n.lstrip('abcdefghijklmnopqrstuvwxyz')):02d}_{conv[suf]}"
            rec = {"path": None, "name": name, "dis": None, "source": "modbus", "device": None,
                   "unit": CAPS_UNITS.get(unit), "facets": None}
        rec.update({"key": r["bid"], "site": site, "description": None, "kind": kind,
                    "object_type": None, "instance": None, "state_text": None, "writable": writable,
                    "tz": s["iana"], "tags": {}})
        b.add_point(rec, t_ms, v[r["bid"]].astype(float), {"markers": _markers(markers), "equip": ebid, "unit": unit,
                                                           "kind": kind})
    b.make_bad()
    return b.write(out)


def rig(out: Path, rig_dir: str) -> int:
    """The calc-bench rig (read-only copy): three sites, 279 equips, 2,004 points."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import history
    from baler.single.app import App

    app = App(rig_dir)
    b = Builder("rig", 404)
    sites = {str(s["id"].id): s for s in app.backend.read_filter("site", None)}
    n_of = {sid: i + 1 for i, sid in enumerate(sorted(sites))}
    for s in sites.values():
        b.truth["sites"][str(s["dis"])] = {"tz": "America/New_York"}
    eqs = {str(e["id"].id): e for e in app.backend.read_filter("equip", None)}
    for eid, e in eqs.items():
        bid = str(e["bid"])
        air = str(e["airRef"].id) if e.get("airRef") is not None else None
        b.add_equip(eid, _equip_type(bid), str(sites[str(e["siteRef"].id)]["dis"]), str(e["dis"]),
                    air=air)
    a_ms, z_ms = int(START.timestamp() * 1000), int(END.timestamp() * 1000)
    with app.pool.connection() as conn:
        for p in app.backend.read_filter("point and not computed", None):
            eid = str(p["equipRef"].id)
            e = eqs[eid]
            bid = str(p["bid"])
            _equip_type(str(e["bid"]))
            suf = bid.rsplit(".", 1)[1]
            markers = " ".join(sorted(k for k, x in p.items() if x is oh.MARKER and k not in ("point", "his")))
            sn = n_of[str(e["siteRef"].id)]
            parts = str(e["bid"]).split(".")[1:]
            topic = "/".join(x.upper() for x in parts)
            ts, vals = history.read_arrays(conn, ha.ref_to_uri("@" + str(p["id"].id)), a_ms, z_ms)
            if not len(ts):
                continue
            kind = str(p.get("kind") or "Number")
            rec = {"key": bid, "site": str(sites[str(e["siteRef"].id)]["dis"]), "source": "sql", "device": None,
                   "path": f"Bldg{sn}/{topic}/{RIG[suf]}", "name": RIG[suf], "dis": None, "description": None,
                   "unit": p.get("unit"), "kind": kind, "object_type": None, "instance": None, "state_text": None,
                   "facets": None, "writable": False, "tz": "America/New_York", "tags": {}}
            x = np.asarray([float(q) for q in vals], dtype=float)
            b.add_point(rec, np.asarray(ts, dtype=np.int64), x,
                        {"markers": markers.split(), "equip": eid, "unit": p.get("unit"), "kind": kind})
    app.close()
    b.make_bad(0.18)
    return b.write(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--rig")
    a = ap.parse_args(argv)
    out = Path(a.out)
    print("hospital", hospital(out))
    print("office", _site_dataset("office", "d2", "Lakeshore Office", OFFICE, "niagara", 202, out))
    print("school", _site_dataset("school", "d3", "Maple School", SCHOOL, "caps", 303, out))
    if a.rig:
        print("rig", rig(out, a.rig))
    return 0


if __name__ == "__main__":
    sys.exit(main())
