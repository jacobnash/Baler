"""Not judged is not clean (rule-engine audit G6, a merge blocker): where a rule is gated off by a missing input
(no run status, occupancy unknown, a trend too coarse, a unit missing) the equipment and its site say "not judged:
<reason>" in the fault history (GET /faults, `judgement`), on a dashboard's faults tile and in the page, apart from
what was judged and found clean, never counted as a fault. Before (b32cc67) such equipment showed nothing: the
same as clean.

The bench dataset (SMALL), its history in the last two days: S1's AHUs run (fan status 1) with discharge air on
setpoint; S2 has no fan or run status points at all, its discharge air 15 °F off setpoint."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
PASS = "correct-horse-9"


def _records():
    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    out = [r for r in recs if not (r["bid"].startswith("s2.") and r.get("run"))]  # S2: no fan or run status
    for r in out:
        if r["bid"] == "s1.ahu2":
            r["clinical"] = {"_kind": "marker"}  # it serves patient care (health and safety, the last test)
    return out


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import alarms, rule_packs
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("g6"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in _records()], "site")
    app.accounts.create_user("admin@example.com", PASS, "admin")
    end = datetime.fromtimestamp(time.time() // 900 * 900, UTC)
    rows, t = [], end - timedelta(days=2)
    # every other point of the AHUs and chillers reports a steady value (#466: an AHU whose points mostly don't report
    # is "not judged" on every page, as on Today): what is judged here is the rules' inputs below
    quiet = [(r["bid"], r.get("kind")) for r in _records() if r.get("point") and r.get("his") and r["bid"].count(".") == 2
             and r["bid"].split(".")[1] in ("ahu1", "ahu2", "ch1") and r["bid"].rsplit(".", 1)[1] not in
             ("dat", "datsp", "sfs", "chwst", "chwsp", "run")]
    while t <= end:
        rows += [(U + b, False if kind == "Bool" else 50.0, t, None) for b, kind in quiet]
        for s in ("s1", "s2"):
            for a in ("ahu1", "ahu2"):
                rows += [(U + f"{s}.{a}.dat", 55.0 if s == "s1" else 70.0, t, None),
                         (U + f"{s}.{a}.datsp", 55.0, t, None)]
        rows += [(U + "s1.ahu1.sfs", 1.0, t, None), (U + "s1.ahu2.sfs", 1.0, t, None)]
        rows += [(U + f"{s}.ch1.chwst", 44.0, t, None) for s in ("s1", "s2")]
        rows += [(U + f"{s}.ch1.chwsp", 44.0, t, None) for s in ("s1", "s2")]
        rows.append((U + "s1.ch1.run", True, t, None))
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    rule_packs.apply(app, ["ahu_dat_sp", "chw_supply_sp"], backfill_days=0)
    alarms.evaluate_all(app)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    app.close()


def _by_equip(j):
    return {e["equip_dis"]: e for e in j["equips"]}


def test_a_site_with_no_fan_or_run_point_shows_not_judged(live):
    """S2's AHUs (no fan status) and chiller (no run status): "not judged: no run status" for the gated rules,
    with the rules named; the site counts its points not judged. No fault is counted for them."""
    from baler.single import faults

    app, _ = live
    f = faults.history(app, "today")
    e = _by_equip(f["judgement"])
    for dis, rule in (("S2 AHU-1", "AHU discharge air off setpoint"), ("S2 CH-1", "Chilled water supply above setpoint")):
        assert e[dis]["state"] == "not_judged", e[dis]
        assert e[dis]["not_judged"] == [{"reason": "no run status", "rules": [rule], "detail": None}], e[dis]
        assert e[dis]["says"].startswith("not judged: no run status"), e[dis]["says"]
    s2 = next(s for s in f["judgement"]["by_site"] if s and s.endswith("s2"))
    assert f["judgement"]["by_site"][s2]["points_not_judged"] == 3  # two AHUs' discharge air and the chiller's water
    assert not [r for r in f["rows"] if r["site_dis"] == "S2"], "not judged is never a fault"
    assert f["judgement"]["points_not_judged"] == 3


def test_a_running_fan_and_no_fault_is_judged_clean(live):
    """S1 AHU-1: its fan runs and its discharge air is on setpoint: judged, no fault (not "not judged")."""
    from baler.single import faults

    app, _ = live
    e = _by_equip(faults.history(app, "today")["judgement"])
    assert e["S1 AHU-1"]["state"] == "healthy" and e["S1 AHU-1"]["says"] == "judged, no fault", e["S1 AHU-1"]
    assert e["S1 CH-1"]["state"] == "healthy", e["S1 CH-1"]


def test_the_api_and_a_dashboard_say_not_judged(live):
    """GET /faults carries the judgement; a dashboard's faults tile lists the equipment not judged, with the
    count, and how many were judged clean."""
    import requests

    from baler.single import dashboards

    app, base = live
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PASS}).json()["token"]
    got = requests.get(base + "/faults?range=today", headers={"Authorization": "Bearer " + tok}).json()
    assert got["judgement"]["points_not_judged"] == 3
    tile = dashboards._faults_tile(app, None, None, "today")
    assert tile["points_not_judged"] == 3 and tile["judged_clean"] >= 2
    assert any("not judged: no run status" in x for x in dashboards._not_judged_lines(tile))


def test_too_coarse_data_shows_not_judged(live):
    """A hunting rule on 15-minute trends: "not judged: data too coarse" on S1 AHU-1, which the rules it can
    judge find clean."""
    from baler.single import alarms, faults, rule_packs

    app, _ = live
    rule_packs.apply(app, ["ahu_dat_hunting"], backfill_days=0)
    alarms.evaluate_all(app)
    e = _by_equip(faults.history(app, "today")["judgement"])
    assert {"reason": "data too coarse", "rules": ["AHU discharge air temperature oscillating"]}.items() <= \
        e["S1 AHU-1"]["not_judged"][0].items(), e["S1 AHU-1"]
    # #466: checked on some of its checks is never "judged" (fully checked): it says how many
    assert "checked on 1 of 2 checks, no fault" in e["S1 AHU-1"]["says"], e["S1 AHU-1"]["says"]


def test_an_installed_old_form_says_not_judged_through_the_shared_helper(live):
    """Item 4 (deploy impact): Zone off setpoint as installed before the audit (`... & occupied()`, no fan gate)
    runs on the shared occupied(). On S2 (no occupancy sensor, no fan status) its zones were judged occupied before
    the audit (a fault at night); at b32cc67 silently not; now "not judged: occupancy unknown"."""
    from baler.single import alarms

    app, _ = live
    end = time.time() // 900 * 900
    rule = {"id": "old", "form": "frame", "pack_rule": "vav_zone_sp", "filter": "zone and air and temp and sensor",
            "lookback_min": 60,
            "code": "held((his - sib('zone and air and temp and sp')).abs().gt(3) & occupied(), 60)"}
    with app.pool.connection() as conn:
        from baler.single import history as hist

        at = datetime.fromtimestamp(end - 1800, UTC)
        hist.write_point_values(conn, [(U + "s2.ahu1.vav01.zat", 60.0, at, None),
                                       (U + "s2.ahu1.vav01.zatsp", 72.0, at, None)])
    res = alarms.evaluate(app, rule, datetime.fromtimestamp(end, UTC))
    assert res["ok"], res
    nj = {k.split("~2F")[-1].split("/")[-1].split(":")[-1]: v for k, v in res["not_judged"].items()}
    assert nj["s2.ahu1.vav01.zat"]["reason"].startswith("occupancy unknown"), nj


def test_the_fault_page_shows_not_judged(live):
    """tests/e2e/single_ui_rule_not_judged.js: the fault history says how many points are not judged and why, by
    equipment, before the faults, and lists what was judged clean apart. A screenshot goes to BALER_UI_SHOTS."""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    _app, base = live
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_rule_not_judged.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PASS,
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=180, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 4, r.stdout


# ------------------------------------------------------------------ review round 2, item 1: the paths that were silent
# (these change the fixture's rules, so they come after the tests above)

def test_a_window_rule_says_which_points_it_could_not_judge(live):
    """The starter template "Discharge air temperature off setpoint" (a window rule): S2's AHUs have no fan
    status, so "not judged: no run status" with the rule named; S1's are judged clean. Before: a window rule said
    nothing per point (record_judgement returned 0), so S2 showed nothing for it."""
    import uuid

    from baler.single import alarms, faults, rule_library

    app, _ = live
    t = rule_library.TEMPLATES["dat_deviation"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at) VALUES (?,?,?,?,?,1,?)",
                     (str(uuid.uuid4()), t["name"], t["filter"], t["code"], "warning", time.time()))
    alarms.evaluate_all(app)
    e = _by_equip(faults.history(app, "today")["judgement"])
    why = {x["reason"]: x["rules"] for x in e["S2 AHU-1"]["not_judged"]}
    assert t["name"] in why.get("no run status", []), e["S2 AHU-1"]
    # S1 AHU-1 (fan running, on setpoint) is judged by it: not among its rules not judged (the hunting rule above
    # still can't judge it)
    assert not [x for x in e["S1 AHU-1"]["not_judged"] if t["name"] in x["rules"]], e["S1 AHU-1"]


def test_a_rule_moved_to_a_periods_calc_still_says_not_judged(live):
    """A pack rule moved to a periods calc is judged by the calculations engine, not the rules loop: its run
    records each point's judgement, and the fault history shows it. Before: calc_periods never recorded it, and
    judgement() left out every moved rule."""
    from baler.single import alarms, calc_periods, calcs, faults
    from baler.single import history as hist

    app, _ = live
    rule = next(r for r in alarms.rules(app) if r.get("pack_rule") == "ahu_dat_sp")
    cid = calc_periods.migrate_rule(app, rule, "test")
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rule_judgement WHERE rule_id = ?", (rule["id"],))
    now = time.time() // 900 * 900 + 900
    rows = []
    for s in ("s1", "s2"):
        for a in ("ahu1", "ahu2"):
            rows += [(U + f"{s}.{a}.dat", 55.0 if s == "s1" else 70.0, datetime.fromtimestamp(now, UTC), None),
                     (U + f"{s}.{a}.datsp", 55.0, datetime.fromtimestamp(now, UTC), None)]
    rows += [(U + "s1.ahu1.sfs", 1.0, datetime.fromtimestamp(now, UTC), None),
             (U + "s1.ahu2.sfs", 1.0, datetime.fromtimestamp(now, UTC), None)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    d = calcs.get(app, cid)["definition"]
    calc_periods.run(app, cid, d, now_ms=int((now + 3600) * 1000))
    e = _by_equip(faults.history(app, "today")["judgement"])
    why = {x["reason"]: x["rules"] for x in e["S2 AHU-1"]["not_judged"]}
    assert rule["name"] in why.get("no run status", []), e["S2 AHU-1"]


def test_a_health_and_safety_finding_is_listed_first_with_no_cost(live):
    """tests/e2e/single_ui_health_safety.js: S1 AHU-2 serves patient care (`clinical`). Its discharge air fault
    is a health and safety finding: first on the fault page, its cost cell with no figure, no 0.00 and no "not
    costed"; S1 AHU-1's longer fault is an energy finding after it. A screenshot goes to BALER_UI_SHOTS."""
    from baler.single import alarms

    app, base = live
    rid = next(r["id"] for r in alarms.rules(app) if r.get("pack_rule") == "ahu_dat_sp")
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                     (rid, U + "s1.ahu1.dat", "off setpoint", "warning", now - 3 * 3600))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                     (rid, U + "s1.ahu2.dat", "off setpoint", "warning", now - 1800))
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_health_safety.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PASS,
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=180, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 3, r.stdout
