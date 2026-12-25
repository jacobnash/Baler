"""Scheduled jobs on single-node (baler.single.jobs): a saved function called
from a job, a computed history that recomputes only what's new, schedules,
failures recorded, and admin-only edits."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

UTC = timezone.utc


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("jobs"), graph_in_memory=True)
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
    yield app, base, hdr
    srv.shutdown()
    app.close()


def test_schedules_parse_and_fall_due():
    from baler.single import jobs

    assert jobs.parse_schedule("every 15min") == ("every", 900)
    assert jobs.parse_schedule("Every 2 h") == ("every", 7200)
    assert jobs.parse_schedule("daily 06:30") == ("daily", 390)
    for bad in ("every 5s", "hourly", "daily 25:00", ""):
        with pytest.raises(ValueError):
            jobs.parse_schedule(bad)
    t = datetime(2026, 12, 21, 7, 0, tzinfo=UTC).timestamp()
    assert jobs.next_due("every 15min", t) == t + 900
    assert datetime.fromtimestamp(jobs.next_due("daily 06:30", t), UTC) == datetime(2026, 12, 22, 6, 30, tzinfo=UTC)
    assert datetime.fromtimestamp(jobs.next_due("daily 08:00", t), UTC) == datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


def test_a_job_computes_a_history_incrementally_with_a_saved_function(live):
    from baler import haystack_api as ha
    from baler.single import history as hist

    app, base, hdr = live
    h = hdr()
    sat = "urn:point:haystack/site/s1.ahu1.dat"
    t0 = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(hours=2)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(sat, 50.0 + i, t0 + timedelta(minutes=15 * i)) for i in range(4)])
    # a saved function the job calls (fn.<name>), as an Axon func is called from a task
    r = requests.post(base + "/script/functions", headers=h, json={
        "name": "to_celsius", "code": "def to_celsius(s):\n    return (s - 32) * 5 / 9\n", "doc": "F to C"})
    assert r.status_code == 200, r.text
    code = ("start = last_run or '2000-01-01'\n"
            "p = read('dis==\"S1.AHU1 Discharge Air Temp\"')\n"
            "his = his_read([p['id']], start, now)\n"
            "derive('S1.AHU1 discharge C', fn.to_celsius(his.iloc[:, 0]), unit='°C')\n"
            "print(f'{len(his)} new samples')\n")
    r = requests.post(base + "/jobs", headers=h, json={"name": "discharge in C", "code": code,
                                                       "schedule": "every 15min"})
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["next_run"] > time.time() + 800 and job["last_start"] is None
    run = requests.post(base + f"/jobs/{job['id']}/run", headers=h).json()
    assert run["ok"], run
    assert run["summary"] == "4 new samples"
    pts = app.backend.read_filter('dis=="S1.AHU1 discharge C"', None)
    assert len(pts) == 1 and "derived" in pts[0]
    uri = ha.ref_to_uri(pts[0]["id"].id)

    def held():
        with app.pool.connection() as conn:
            return [round(float(v), 3) for v in hist.read_arrays(conn, uri, 0, 2**42)[1]]
    assert held() == [round((50 + i - 32) * 5 / 9, 3) for i in range(4)]
    # a new sample: the next run reads only what came after the last successful run
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(sat, 212.0, datetime.now(UTC) + timedelta(seconds=1))])
    time.sleep(1.5)
    run = requests.post(base + f"/jobs/{job['id']}/run", headers=h).json()
    assert run["ok"] and run["summary"] == "1 new samples", run
    assert len(held()) == 5 and held()[-1] == 100.0
    listed = requests.get(base + "/jobs", headers=h).json()
    assert listed[0]["last_ok"] is True and listed[0]["last_summary"] == "1 new samples"
    runs = requests.get(base + f"/jobs/{job['id']}/runs", headers=h).json()
    assert [x["summary"] for x in runs] == ["1 new samples", "4 new samples"]


def test_the_scheduler_runs_due_jobs_and_records_failures(live):
    from baler.single import jobs

    app, base, hdr = live
    h = hdr()
    ok = requests.post(base + "/jobs", headers=h, json={"name": "count sites", "code": "len(read_all('site'))",
                                                        "schedule": "every 1min"}).json()
    bad = requests.post(base + "/jobs", headers=h, json={"name": "broken", "code": "1/0",
                                                         "schedule": "daily 03:00"}).json()
    off = requests.post(base + "/jobs", headers=h, json={"name": "off", "code": "1", "schedule": "every 1min",
                                                         "enabled": False}).json()
    later = time.time() + 2 * 86400
    started = jobs.tick(app, later)
    assert set(started) >= {ok["id"], bad["id"]} and off["id"] not in started
    deadline = time.time() + 60
    while time.time() < deadline and (app.jobs_running or jobs.get(app, bad["id"])["last_start"] is None):
        time.sleep(0.2)
    got = {j["name"]: j for j in requests.get(base + "/jobs", headers=h).json()}
    assert got["count sites"]["last_ok"] is True and got["count sites"]["last_summary"] == str(len(app.backend.read_filter("site", None)))
    assert got["broken"]["last_ok"] is False and "ZeroDivisionError" in got["broken"]["last_error"]
    assert got["broken"]["last_success"] is None
    assert got["off"]["last_start"] is None
    # each was rescheduled from the tick, not run again at once
    assert got["count sites"]["next_run"] == pytest.approx(later + 60)
    assert jobs.tick(app, later + 1) == []


def test_a_filter_with_no_match_reads_an_empty_history(live):
    """The demo's KPI job failed with KeyError: 'id' at a site with no zone temperature points:
    read_all gave a frame with no columns, and his_read of it fell over."""
    _app, base, hdr = live
    h = hdr()
    code = ("none = read_all('nothingIsTaggedThis')\n"
            "df = his_read(none, 'today')\n"
            "print(len(none), list(none.columns), len(df.columns), len(df))")
    job = requests.post(base + "/jobs", headers=h, json={"name": "no match", "code": code, "schedule": "daily 04:00"}).json()
    r = requests.post(base + f"/jobs/{job['id']}/run", headers=h).json()
    assert r["ok"], r.get("traceback")
    assert r["stdout"].strip() == "0 ['id', 'dis'] 0 0"


def test_jobs_are_admin_only_to_change_and_reject_bad_input(live):
    _, base, hdr = live
    h, v = hdr(), hdr("viewer@example.com")
    assert requests.get(base + "/jobs", headers=v).status_code == 200
    assert requests.post(base + "/jobs", headers=v, json={"name": "x", "code": "1",
                                                          "schedule": "every 1h"}).status_code == 403
    for body, msg in (({"name": "x", "code": "1", "schedule": "hourly"}, "schedule"),
                      ({"name": "x", "code": "def (", "schedule": "every 1h"}, ""),
                      ({"name": "", "code": "1", "schedule": "every 1h"}, "name")):
        r = requests.post(base + "/jobs", headers=h, json=body)
        assert r.status_code == 400 and msg in r.text
    jid = requests.post(base + "/jobs", headers=h, json={"name": "tmp", "code": "1", "schedule": "every 1h"}).json()["id"]
    assert requests.delete(base + f"/jobs/{jid}", headers=v).status_code == 403
    assert requests.delete(base + f"/jobs/{jid}", headers=h).json() == {"deleted": 1}
    assert requests.post(base + f"/jobs/{jid}/run", headers=h).status_code == 404


def test_kpis_per_site_from_a_job_and_a_rule_that_calls_a_saved_function(live):
    from baler.single import alarms

    app, base, hdr = live
    h = hdr()
    requests.post(base + "/script/functions", headers=h, json={
        "name": "too_warm", "code": "def too_warm(v, limit=65):\n    return v > limit\n"})
    # a KPI per site, written by a job: one point per site, tagged kpi, under its site
    code = ("idx = pd.date_range(now, periods=1, tz='UTC')\n"
            "for _, s in read_all('site').iterrows():\n"
            "    n = len(read_all(f'equip and siteRef==@{s[\"id\"]}'))\n"
            "    kpi('Equipment count', pd.Series([float(n)], index=idx), site=s)\n")
    job = requests.post(base + "/jobs", headers=h, json={"name": "kpis", "code": code, "schedule": "daily 01:00"}).json()
    run = requests.post(base + f"/jobs/{job['id']}/run", headers=h).json()
    assert run["ok"], run
    sites = {s["id"].id for s in app.backend.read_filter("site", None)}
    kpis = app.backend.read_filter('kpi and dis=="Equipment count"', None)
    assert {k["siteRef"].id for k in kpis} == sites and len(kpis) == len(sites)
    assert all(k["curVal"].val > 0 for k in kpis)
    # a rule calls the saved function, as an Axon rule calls a func
    res = alarms.evaluate(app, {"id": "r", "name": "warm", "filter": "discharge and air and temp and sensor",
                                "code": "latest.map(fn.too_warm)", "severity": "warning"})
    assert res["ok"], res
