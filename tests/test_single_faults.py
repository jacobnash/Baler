"""Fault history on single-node (baler.single.faults): each rule's alarms as
hours and cost per equip over a period, overlapping alarms counted once,
clipped to the period, rolled up per site and rule, and as a dashboard tile."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

H = 3600.0


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("faults"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(email="admin@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    h = hdr()
    rid = {}
    for name, cost in (("DAT off setpoint", 12.5), ("Stale point", None)):
        r = requests.post(base + "/rules", headers=h, json={"name": name, "filter": "point", "code": "latest > 1e9",
                                                            "severity": "warning", "cost_per_hour": cost})
        assert r.status_code == 200, r.text
        rid[name] = r.json()["id"]
    now = time.time()
    rows = [  # (rule, point, opened hours ago, cleared hours ago or None)
        ("DAT off setpoint", "s1.ahu1.dat", 10, 6),     # 4 h
        ("DAT off setpoint", "s1.ahu1.datsp", 8, 4),    # overlaps the one above on the same AHU: 6 h in all
        ("DAT off setpoint", "s2.ahu1.dat", 3, None),   # still open: 3 h so far
        ("Stale point", "s1.ahu1.dat", 400, 2),         # began before the period: clipped to it
    ]
    with app.pool.connection() as conn:
        for name, pt, a, b in rows:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                         "VALUES (?,?,?,?,?,?)", (rid[name], f"urn:point:haystack/site/{pt}", name, "warning",
                                                  now - a * H, None if b is None else now - b * H))
    yield app, base, hdr, rid
    srv.shutdown()
    app.close()


def test_hours_and_cost_per_equip_with_overlaps_merged_and_clipped(live):
    _, base, hdr, _ = live
    f = requests.get(base + "/faults", headers=hdr("viewer@example.com"), params={"range": "pastWeek"}).json()
    rows = {(r["rule"], r["equip_dis"]): r for r in f["rows"]}
    dat1 = rows[("DAT off setpoint", "S1 AHU-1")]
    assert dat1["points"] == 2 and dat1["occurrences"] == 2 and not dat1["open"]
    assert dat1["hours"] == pytest.approx(6.0, abs=0.01) and dat1["cost"] == pytest.approx(75.0, abs=0.2)
    assert len(dat1["intervals"]) == 1  # merged
    # QA B10: times as ISO 8601 with the offset (New York here), the epoch seconds as *_ts
    assert f["start"].endswith(("-05:00", "-04:00")) and dat1["intervals"][0][0].endswith(("-05:00", "-04:00"))
    assert datetime.fromisoformat(f["start"]).timestamp() == f["start_ts"]
    f = {**f, "start": f["start_ts"], "end": f["end_ts"],
         "rows": [{**r, "intervals": r["intervals_ts"]} for r in f["rows"]]}
    rows = {(r["rule"], r["equip_dis"]): r for r in f["rows"]}
    dat2 = rows[("DAT off setpoint", "S2 AHU-1")]
    assert dat2["open"] and dat2["hours"] == pytest.approx(3.0, abs=0.02) and dat2["site_dis"] == "Northgate Clinic"
    stale = rows[("Stale point", "S1 AHU-1")]
    assert stale["cost"] is None and stale["intervals"][0][0] == pytest.approx(f["start"], abs=1)
    assert stale["hours"] == pytest.approx((f["end"] - f["start"]) / H - 2, abs=0.02)
    assert f["rows"][0]["equip_dis"] == "S1 AHU-1" and f["rows"][0]["cost"] == pytest.approx(75.0, abs=0.2)  # costliest first
    sites = {s["site_dis"]: s for s in f["by_site"]}
    assert sites["Riverside Hospital"]["faults"] == 2 and sites["Northgate Clinic"]["cost"] == pytest.approx(37.5, abs=0.3)
    assert f["totals"]["cost"] == pytest.approx(112.5, abs=0.5)


def test_scope_a_short_period_and_bad_input(live):
    _, base, hdr, rid = live
    h = hdr()
    north = requests.post(base + "/script/run", headers=h, json={
        "code": "read('site and dis==\"Northgate Clinic\"')['id']"}).json()["value"]
    f = requests.get(base + "/faults", headers=h, params={"range": "pastWeek", "sites": north}).json()
    assert [r["equip_dis"] for r in f["rows"]] == ["S2 AHU-1"]
    today = requests.get(base + "/faults", headers=h, params={"range": "2000-01-01"}).json()
    assert today["rows"] == [] and today["totals"]["cost"] is None
    assert requests.get(base + "/faults", headers=h, params={"range": "soonish"}).status_code == 400
    r = requests.post(base + "/rules", headers=h, json={"name": "x", "filter": "point", "code": "False",
                                                        "severity": "info", "cost_per_hour": -1})
    assert r.status_code == 400
    assert [x["cost_per_hour"] for x in requests.get(base + "/rules", headers=h).json()
            if x["id"] == rid["DAT off setpoint"]] == [12.5]


def test_a_faults_tile_on_a_dashboard(live):
    _, base, hdr, _ = live
    h = hdr()
    did = requests.post(base + "/dashboards", headers=h, json={
        "name": "Faults", "range": "pastWeek", "tiles": [{"type": "faults", "title": "Fault cost"}]}).json()["id"]
    v = requests.get(base + f"/dashboards/{did}/data", headers=h).json()
    d = v["tiles"][0]["data"]
    assert d["kind"] == "faults" and d["totals"]["cost"] == pytest.approx(112.5, abs=0.5), d
    page = requests.get(base + f"/dashboards/{did}/report", headers=h).text
    assert "fault hours" in page and "S1 AHU-1" in page


def test_the_cost_column_is_added_to_an_older_database(tmp_path):
    import sqlite3

    from baler.single.db import Pool

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE rules (id TEXT PRIMARY KEY, name TEXT NOT NULL, filter TEXT NOT NULL, code TEXT NOT NULL,"
                " severity TEXT NOT NULL DEFAULT 'warning', enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL)")
    con.execute("INSERT INTO rules VALUES ('r', 'old', 'point', 'False', 'info', 1, 0)")
    con.commit()
    con.close()
    pool = Pool(path)
    with pool.connection() as conn:
        assert conn.execute("SELECT name, cost_per_hour FROM rules").fetchall() == [("old", None)]
    Pool(path)  # a second open doesn't add it twice


def test_a_controllers_alarm_is_on_its_equip_and_site_in_the_sites_currency(tmp_path):
    """Portfolio audit 1: the demo's controller-alarm row (0.036 h) had no site and no currency. The
    controller's equip is on its site by a stored siteRef tag; its point now carries the site (tz 12),
    and a row with no cost model still has its site's currency. Hand-worked: one alarm of 0.5 h on the
    Toronto site, whose tariff is in CAD: one row, 0.5 h, Toronto, CAD, not costed."""
    from rdflib import URIRef

    from baler import haystack_api as ha
    from baler import ingest, record_edit
    from baler.bacnet_alarms import RULE_ID as CONTROLLER
    from baler.haystack_import import import_records
    from baler.single import energy, faults
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    try:
        import_records(app.store, [{"id": oh.Ref("tor"), "site": oh.MARKER, "dis": "Toronto School", "tz": "Toronto"}],
                       "t")
        site = app.backend.read_filter("site", None)[0]
        equip, point = "urn:equip:fbf/ctl/ahu", "urn:point:fbf/ctl/ahu/dat"
        record_edit.create_record(app.store, "equip", equip, {"dis": "Controller AHU", "tags": {"ahu": True}})
        record_edit.create_record(app.store, "point", point, {"dis": "DAT", "tags": {"sensor": True}}, equip)
        app.store.add_many(ingest.tag_triples(URIRef(equip), {"siteRef": site["id"]}))
        t = energy.save_tariff(app, {"name": "Toronto Hydro", "currency": "CAD", "energy_rate": 0.13})
        energy.assign(app, site["id"].id, t["id"])
        now = time.time()
        out = faults.summarize(app, [(CONTROLLER, point, now - 3600, now - 1800, 0)], now - 7200, now, {})
        rows = out["rows"] if isinstance(out, dict) and "rows" in out else out
        assert len(rows) == 1
        r = rows[0]
        assert (r["rule"], r["equip"], r["site"], r["site_dis"]) == ("Controller alarm", ha.uri_to_ref(equip),
                                                                     site["id"].id, "Toronto School")
        assert (r["hours"], r["currency"], r["cost"]) == (0.5, "CAD", None)
    finally:
        app.close()
