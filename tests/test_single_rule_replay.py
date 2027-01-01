"""A rule replayed over stored history (alarms.replay / backfill): an
unsaved rule tested over past days, a saved one backfilled into fault
history (never notified, never in the alarm list), a starter rule that
reads a sibling setpoint, and re-backfilling replaces rather than doubles."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc
DAT = "s1.ahu1.dat"


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("replay"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    # three days of 15-minute samples: discharge air 55 against a 55 setpoint,
    # except 75 from 30 h ago until 20 h ago (a 10-hour fault)
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    t0 = now - timedelta(days=3)
    fault = (now - timedelta(hours=30), now - timedelta(hours=20))
    rows = []
    for i in range(3 * 96):
        t = t0 + timedelta(minutes=15 * i)
        rows.append((f"urn:point:haystack/site/{DAT}", 75.0 if fault[0] <= t < fault[1] else 55.0, t))
        rows.append(("urn:point:haystack/site/s1.ahu1.datsp", 55.0, t))
        rows.append(("urn:point:haystack/site/s1.ahu1.sfs", True, t))  # the fan runs (the templates' gate)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    yield app, base, {"Authorization": f"Bearer {tok['token']}"}, fault
    srv.shutdown()
    app.close()


RULE = {"name": "DAT over 70", "filter": "discharge and air and temp and sensor", "code": "latest > 70",
        "severity": "warning", "cost_per_hour": 10}


def test_an_unsaved_rule_over_the_past_days_stores_nothing(live):
    app, base, h, fault = live
    r = requests.post(base + "/rules/history-test", headers=h, json={**RULE, "days": 3, "step_min": 15})
    res = r.json()
    assert r.status_code == 200 and res["ok"], r.text
    assert res["errors"] == 0 and res["points"] >= 2 and res["steps"] == 3 * 96
    rows = res["faults"]["rows"]
    assert [x["equip_dis"] for x in rows] == ["S1 AHU-1"]
    # the window is the last hour, so `latest` sees the fault from its first sample to the last one
    assert rows[0]["hours"] == pytest.approx(10.0, abs=0.3) and rows[0]["cost"] == pytest.approx(100, abs=3)
    (a, b), = rows[0]["intervals"]
    assert a == pytest.approx(fault[0].timestamp(), abs=900) and b == pytest.approx(fault[1].timestamp(), abs=900)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM alarms").fetchone()[0] == 0


def test_a_backfill_shows_in_fault_history_not_in_alarms_and_replaces_itself(live):
    from baler.single import alarms, notify

    app, base, h, _ = live
    rid = requests.post(base + "/rules", headers=h, json=RULE).json()["id"]
    first = requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3, "step_min": 15}).json()
    assert first["ok"] and first["stored"] == 1 and first["replaced"] == 0, first
    again = requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3, "step_min": 15}).json()
    assert again["stored"] == 1 and again["replaced"] == 1
    f = requests.get(base + "/faults", headers=h, params={"range": "pastWeek"}).json()
    row, = [x for x in f["rows"] if x["rule_id"] == rid]
    assert row["backfilled"] == 1 and row["hours"] == pytest.approx(10.0, abs=0.3) and row["cost"] > 90
    assert alarms.list_alarms(app, "all") == [] and requests.get(base + "/alarms?state=all", headers=h).json() == []
    requests.post(base + "/notify/targets", headers=h, json={"name": "hook", "kind": "webhook",
                                                             "target": "http://127.0.0.1:9/x", "min_severity": "info"})
    assert notify.owed(app, now=time.time()) == []  # a backfill is history: nobody is paged for it


def test_a_starter_rule_that_reads_a_sibling_setpoint(live):
    from baler.single.rule_library import TEMPLATES

    _, base, h, _ = live
    t = TEMPLATES["dat_deviation"]
    res = requests.post(base + "/rules/history-test", headers=h, json={
        "filter": t["filter"], "code": t["code"], "days": 3}).json()
    assert res["ok"] and res["errors"] == 0, res
    row, = res["faults"]["rows"]
    assert row["equip_dis"] == "S1 AHU-1" and row["hours"] == pytest.approx(10.0, abs=1.1)


def test_bad_requests(live):
    _, base, h, _ = live
    for body in ({"filter": "point", "code": "x ="}, {"filter": "", "code": "True"},
                 {**RULE, "days": 0}, {**RULE, "step_min": 1}, {**RULE, "start": "yesterday"}):
        r = requests.post(base + "/rules/history-test", headers=h, json=body)
        assert r.status_code == 400 or not r.json()["ok"], (body, r.text)
    assert requests.post(base + "/rules/nope/backfill", headers=h, json={"days": 1}).status_code == 404


@pytest.mark.parametrize("start", [datetime(2026, 12, 31, 12, 7, 30, tzinfo=UTC),  # over 1 January
                                   datetime(2027, 2, 28, 0, 0, 1, tzinfo=UTC)])     # over 1 March
def test_a_replay_over_the_turn_of_a_month_keeps_its_steps_from_its_start(live, start):
    """Jan 1 2027: each month began its steps again at its midnight, so three days from a time off the
    month's grid took 289 steps, not 288, and judged at a time the run's own steps never reach."""
    from baler.single import alarms

    app = live[0]
    t0 = start.timestamp()
    res = alarms.replay(app, {**RULE, "id": "t"}, t0, t0 + 86400, step_s=900)
    assert res["ok"] and res["steps"] == 96, res
