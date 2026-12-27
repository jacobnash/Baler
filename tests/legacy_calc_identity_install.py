"""Builds an install as the server before Baler#414 left it, by RUNNING that server's code: run with PYTHONPATH on the
source tree of the last commit before the fix (tests/test_single_calc_identity_legacy.py does, from `git archive`). Nothing here
adds a graph edge or a span by hand: records are made as an admin makes them, snapshots through the console's own
derive_point call, calc outputs by the engine's tick. Prints what it made, and the figures that code showed.

    python legacy_calc_identity_install.py <data dir>
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import openhay as oh

from baler import haystack_api as ha
from baler import record_edit
from baler.haystack_import import import_records
from baler.single import calc_engine, calc_versions, calcs, kpis, script
from baler.single import history as hist
from baler.single.app import App

DAY = datetime(2026, 6, 1, tzinfo=timezone.utc)
NOW = datetime(2026, 6, 3, 0, 30, tzinfo=timezone.utc)
RNG = "2026-06-01..2026-06-02"
WHO = "admin@example.com"
NAMES = {"east": "Eastfield", "west": "Westbrook"}
KPI = {"shape": "kpi", "inputs": {"e": "elec and energy"}, "expr": "e", "fold": "sum", "unit": "kWh",
       "kpi": {"rollup": "sum", "better": "lower"}}


def _rec(i, dis, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": dis}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def recs(src):
    n = NAMES[src]
    return [_rec("hq", n, site=True, tz="UTC", **({"thirdx": True} if src == "west" else {})),
            _rec("ahu-3", f"{n} AHU-3", equip=True, ahu=True, siteRef="@hq"),
            _rec("m", f"{n} Meter", equip=True, meter=True, elec=True, siteRef="@hq"),
            _rec("kwh", f"{n} kWh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m", siteRef="@hq",
                 tz="UTC", elec=True, energy=True)]


def uri(src, i):
    return f"urn:equip:haystack:{src}:{i}"


def ref(src, i):
    return ha.uri_to_ref(uri(src, i))


def derive_point(app, name, **kw):
    return ha.ref_to_uri(script.Console._call(SimpleNamespace(app=app), {"op": "derive_point", "name": name, **kw}, None))


def write(app, point, value, day=0, hour=0):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(point, value, DAY + timedelta(days=day, hours=hour), None)])


def figure(app, name):
    try:
        k = kpis.kpi(app, name, RNG, now=NOW)
    except kpis.KpiError as exc:
        return {"error": str(exc)}
    return {"total": k["portfolio"]["value"], "says": k["portfolio"].get("says"),
            "sites": {r["dis"]: r["value"] for r in k["sites"]}}


def main(data):
    app = App(data)
    for src in NAMES:
        import_records(app.store, [oh.from_hayson(r) for r in recs(src)], src)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(f"urn:point:haystack/{src}/kwh", v, DAY + timedelta(hours=h), "kWh")
                                       for src, v in (("east", 2.0), ("west", 5.0)) for h in range(49)])
    out = {"range": RNG}
    tick = lambda: calc_engine.tick(app, NOW.timestamp() * 1000)

    # Works: a site and an equip of one key, both there when the calc first runs
    record_edit.create_record(app.store, "site", "urn:site:works", {"dis": "Works", "tags": {"works": True, "tz": "UTC"}})
    record_edit.create_record(app.store, "equip", "urn:equip:works", {"dis": "Works press", "tags": {"works": True}})
    works = calcs.save(app, {**KPI, "name": "Works kWh", "targets": "works",
                             "inputs": {"e": "@" + ha.uri_to_ref("urn:point:haystack/east/kwh")}}, WHO)["id"]
    # Plant: the equip computed first, the site of the same key made later
    record_edit.create_record(app.store, "site", "urn:site:plant", {"dis": "Plant", "tags": {"plant": True, "tz": "UTC"}})
    plant = calcs.save(app, {**KPI, "name": "Plant kWh", "targets": "plant",
                             "inputs": {"e": "@" + ha.uri_to_ref("urn:point:haystack/east/kwh")}}, WHO)["id"]
    solo = calcs.save(app, {**KPI, "name": "Daily kWh", "targets": "site and dis==\"Eastfield\""}, WHO)["id"]
    tick()
    record_edit.create_record(app.store, "equip", "urn:equip:plant", {"dis": "Plant boiler", "tags": {"plant": True}})
    tick()
    out["calcs"] = {"works": works, "plant": plant, "solo": solo}
    out["outputs"] = {"works": calcs.output_uri(works, "urn:site:works"), "plant": calcs.output_uri(plant, "urn:site:plant")}

    # Use: both sites' kpi('Use', series) wrote one point (the same last part of their ids): 10 was Eastfield's,
    # 40 Westbrook's
    use = [derive_point(app, "Use", site=ref(s, "hq"), unit="kWh", tags={"kpi": True}) for s in NAMES]
    assert use[0] == use[1], use
    write(app, use[0], 10.0, day=0)
    write(app, use[0], 40.0, day=1)
    # Snap: both AHUs' derive_once('Snap', series) wrote one point
    snap = [derive_point(app, "Snap", equip=ref(s, "ahu-3"), unit="kW") for s in NAMES]
    assert snap[0] == snap[1], snap
    write(app, snap[0], 1.0, hour=1)
    write(app, snap[0], 2.0, hour=2)
    # Load: one equip's snapshot (kW) and its KPI (kWh) of the same name: two points, as that code made them
    load = derive_point(app, "Load", equip=ref("east", "ahu-3"), unit="kW")
    load_kpi = derive_point(app, "Load", equip=ref("east", "ahu-3"), unit="kWh", tags={"kpi": True})
    assert load != load_kpi, (load, load_kpi)
    write(app, load, 700.0, hour=12)
    write(app, load_kpi, 6.0, day=0)
    # Own: a KPI snapshot only Westbrook wrote
    own = derive_point(app, "Own", site=ref("west", "hq"), unit="kWh", tags={"kpi": True})
    write(app, own, 7.0, day=0)
    out["points"] = {"use": use[0], "snap": snap[0], "load": load, "load_kpi": load_kpi, "own": own}
    # Gas: one site's script wrote KPI snapshots 'Gas A/B' (1 a day) and 'Gas A-B' (100 a day), which that code named
    # one point (the same slug)
    gas = [derive_point(app, n, site=ref("east", "hq"), unit="kWh", tags={"kpi": True}) for n in ("Gas A/B", "Gas A-B")]
    assert gas[0] == gas[1], gas
    for day, v in ((0, 1.0), (1, 100.0)):
        write(app, gas[0], v, day=day)
    out["points"]["gas"] = gas[0]
    # Daily energy: one site's script named its KPI snapshot 'Daily Energy' on day 0 and corrected the capitals the
    # next day: one series, renamed, which that code kept in one point with both names on its record (as Gas)
    daily = [derive_point(app, n, site=ref("east", "hq"), unit="kWh", tags={"kpi": True})
             for n in ("Daily Energy", "Daily energy")]
    assert daily[0] == daily[1], daily
    write(app, daily[0], 10.0, day=0)
    write(app, daily[1], 10.0, day=1)
    out["points"]["daily"] = daily[0]
    # calcs computed from Plant's mixed output: by the calc (Chain), by a reference to the point (Ref), by a filter
    # that matches it (Pick); and one more step on (Next, from Chain)
    plant_out = calcs.output_uri(plant, "urn:site:plant")
    one = {**KPI, "targets": "site and plant", "expr": "a"}
    chain = calcs.save(app, {**one, "name": "Chain kWh", "inputs": {"a": {"calc": plant}}}, WHO)["id"]
    by_ref = calcs.save(app, {**one, "name": "Ref kWh", "inputs": {"a": "@" + ha.uri_to_ref(plant_out)}}, WHO)["id"]
    pick = calcs.save(app, {**one, "name": "Pick kWh", "inputs": {"a": f"kpi and calcId=={plant}"}}, WHO)["id"]
    tick()
    nxt = calcs.save(app, {**one, "name": "Next kWh", "inputs": {"a": {"calc": chain}}}, WHO)["id"]
    tick()
    out["chain"] = {"chain": chain, "ref": by_ref, "pick": pick, "next": nxt}
    out["chain_outputs"] = {k: calcs.output_uri(c, "urn:site:plant") for k, c in out["chain"].items()}
    out["chain_before"] = {n: figure(app, n) for n in ("Chain kWh", "Ref kWh", "Pick kWh", "Next kWh")}
    # UseX: a KPI snapshot both sites wrote (mixed), tagged as 49 sound meters at Eastfield are (meterx) and as
    # Other is (kwhx or otherx); calcs beside it that never resolve to it (its owners are linked, it has no siteRef)
    # and one that does by reference (RefUse), and Third, on Westbrook, from All50's Eastfield output
    import_records(app.store, [oh.from_hayson(_rec(f"mx{i}", f"MX{i}", point=True, his=True, kind="Number", unit="kWh",
                                                   siteRef="@hq", tz="UTC", meterx=True)) for i in range(49)]
                   + [oh.from_hayson(_rec("otherx", "OtherX", point=True, his=True, kind="Number", unit="kWh",
                                          siteRef="@hq", tz="UTC", otherx=True))], "east")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(f"urn:point:haystack/east/mx{i}", 1.0, DAY + timedelta(hours=h), "kWh")
                                       for i in range(49) for h in range(48)]
                                + [("urn:point:haystack/east/otherx", 5.0, DAY + timedelta(hours=h), "kWh")
                                   for h in range(48)])
    usex = [derive_point(app, "UseX", site=ref(s, "hq"), unit="kWh", tags={"kpi": True, "meterx": True, "kwhx": True})
            for s in NAMES]
    assert usex[0] == usex[1], usex
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(usex[0], 1000.0, DAY + timedelta(hours=h), None) for h in range(48)])
    out["points"]["usex"] = usex[0]
    east = {**KPI, "targets": 'site and dis=="Eastfield"'}
    deps = {"OtherX": calcs.save(app, {**east, "name": "OtherX", "inputs": {"e": "otherx"}}, WHO)["id"],
            "All50": calcs.save(app, {**east, "name": "All50", "inputs": {"e": {"all": "meterx"}}, "fold": "expr",
                                      "expr": "result = e.sum(axis=1).resample('1D').sum()"}, WHO)["id"],
            "First": calcs.save(app, {**east, "name": "First", "inputs": {"e": "kwhx or otherx"}}, WHO)["id"],
            "RefUse": calcs.save(app, {**east, "name": "RefUse", "inputs": {"e": "@" + ha.uri_to_ref(usex[0])}}, WHO)["id"]}
    tick()
    deps["Third"] = calcs.save(app, {**KPI, "name": "Third", "targets": "site and thirdx", "inputs": {
        "e": "@" + ha.uri_to_ref(calcs.output_uri(deps["All50"], uri("east", "hq")))}}, WHO)["id"]
    tick()
    out["deps"] = deps
    out["deps_before"] = {n: figure(app, n) for n in deps}
    # a new version of Plant kWh (twice the figure), staged beside the live one and waiting to be accepted
    plant_def = calcs.get(app, plant)["definition"]
    staged = calcs.save(app, {**plant_def, "id": plant, "expr": "e * 2"}, WHO)
    for _ in range(5):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    out["pending"] = {"version": staged["version"], "state": calc_versions.stage_row(app, plant, staged["version"])["state"]}
    out["before"] = {n: figure(app, n) for n in ("Works kWh", "Plant kWh", "Daily kWh", "Use", "Load", "Own")}
    with app.pool.connection() as conn:
        out["spans"] = sorted({(r[0], r[1]) for r in conn.execute("SELECT calc_id, target FROM calc_spans")})
    out["states"] = {n: calcs.get(app, c)["status"]["state"] for n, c in out["calcs"].items()}
    app.close()
    print("LEGACY " + json.dumps(out))


if __name__ == "__main__":
    try:  # the graph refuses a write by no named path (write_guard): this script's are a test's setup, as conftest says
        from baler.single import write_guard
    except ImportError:
        write_guard = None
    if write_guard is not None:
        write_guard.MACHINES.setdefault("test", "a test's own setup and the functions it calls directly")
        write_guard.CTX.set(write_guard.Writer("test"))
    with hist.writer("machine", "legacy install"):
        main(sys.argv[1])
