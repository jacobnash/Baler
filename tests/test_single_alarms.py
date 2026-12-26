"""Single-node rules and alarms (baler.single.alarms) end to end over HTTP:
a rule written in Python opens an alarm per matching point, ack records
who, and the alarm clears when the condition stops. Also the console's
sandbox limits and saved functions."""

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

    app = App(tmp_path_factory.mktemp("alarms"), graph_in_memory=True)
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


def _write_dat(app, value_by_bid: dict[str, float]):
    from baler.single import history as hist

    recs = {r["bid"]: r for r in app.backend.read_filter("discharge and air and temp and sensor", None)}
    now = datetime.now(UTC)
    rows = [(f"urn:point:haystack/site/{bid}", v, now - timedelta(minutes=m)) for bid, v in value_by_bid.items()
            for m in (20, 10)]
    assert all(bid in recs for bid in value_by_bid)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


def test_rule_opens_acks_and_clears_alarms(live):
    app, base, hdr = live
    h = hdr()
    _write_dat(app, {"s1.ahu1.dat": 70.0, "s1.ahu2.dat": 55.0})
    r = requests.post(base + "/rules", headers=h, json={
        "name": "Discharge air too warm", "filter": "discharge and air and temp and sensor",
        "code": "latest > 65", "severity": "critical"})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    test = requests.post(base + f"/rules/{rid}/test", headers=h).json()
    assert test["ok"] and len(test["matches"]) == 1, test
    assert requests.get(base + "/alarms", headers=h).json() == []  # test changes nothing
    run = requests.post(base + f"/rules/{rid}/run", headers=h).json()
    assert run["applied"] == {"opened": 1, "cleared": 0}
    alarms = requests.get(base + "/alarms", headers=h).json()
    assert len(alarms) == 1 and alarms[0]["point_dis"] == "S1.AHU1 Discharge Air Temp"
    assert alarms[0]["severity"] == "critical" and alarms[0]["cleared_at"] is None
    # viewers can see, not acknowledge
    assert requests.post(base + f"/alarms/{alarms[0]['id']}/ack", headers=hdr("viewer@example.com")).status_code == 403
    assert requests.post(base + f"/alarms/{alarms[0]['id']}/ack", headers=h).json() == {"ok": True}
    assert requests.get(base + "/alarms", headers=h).json()[0]["acked_by"] == "admin@example.com"
    # back to normal: cleared, and (acked + cleared) leaves the open list
    _write_dat(app, {"s1.ahu1.dat": 56.0})
    with app.pool.connection() as conn:  # first as if nobody had acknowledged it
        conn.execute("UPDATE alarms SET acked_at = NULL, acked_by = NULL")
    assert requests.post(base + f"/rules/{rid}/run", headers=h).json()["applied"] == {"opened": 0, "cleared": 1}
    assert requests.get(base + "/alarms?state=open", headers=h).json() == []  # cleared: not open
    assert len(requests.get(base + "/alarms?state=unacked", headers=h).json()) == 1  # but still to acknowledge
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET acked_at = 1, acked_by = 'admin@example.com'")
    assert requests.get(base + "/alarms?state=open", headers=h).json() == []
    assert requests.get(base + "/alarms?state=unacked", headers=h).json() == []
    assert len(requests.get(base + "/alarms?state=all", headers=h).json()) == 1


def test_rule_with_messages_and_bad_rules(live):
    app, base, hdr = live
    h = hdr()
    _write_dat(app, {"s2.ahu1.dat": 80.0})
    rid = requests.post(base + "/rules", headers=h, json={
        "name": "hot", "filter": "discharge and air and temp and sensor", "severity": "warning",
        "code": "(latest > 75).map({True: 'running hot', False: None})"}).json()["id"]
    res = requests.post(base + f"/rules/{rid}/test", headers=h).json()
    assert [m["message"] for m in res["matches"]] == ["running hot"]
    assert requests.post(base + "/rules", headers=h, json={"name": "x", "filter": "point", "code": "1 +",
                                                          "severity": "warning"}).status_code == 400
    rid = requests.post(base + "/rules", headers=h, json={"name": "boom", "filter": "point", "code": "1/0",
                                                         "severity": "info"}).json()["id"]
    assert "ZeroDivisionError" in requests.post(base + f"/rules/{rid}/test", headers=h).json()["error"]
    assert requests.post(base + "/rules", headers=hdr("viewer@example.com"),
                         json={"name": "v", "filter": "point", "code": "True", "severity": "info"}).status_code == 403


def test_console_limits_functions_and_admin_only(live, monkeypatch):
    app, base, hdr = live
    h = hdr()
    assert requests.post(base + "/script/run", headers=hdr("viewer@example.com"),
                         json={"code": "1"}).status_code == 403
    r = requests.post(base + "/script/run", headers=h, json={"code": "x = bytearray(4 * 1024**3)"}).json()
    assert not r["ok"] and "Memory" in r["error"]
    r = requests.post(base + "/script/run", headers=h, json={"code": "print('hi')\n1/0"}).json()
    assert r["error"].startswith("ZeroDivisionError") and r["stdout"] == "hi\n"
    assert requests.post(base + "/script/functions", headers=h,
                         json={"name": "double", "code": "def double(x):\n    return 2 * x\n"}).json()["ok"]
    assert requests.post(base + "/script/run", headers=h, json={"code": "fn.double(21)"}).json()["value"] == 42
    assert requests.post(base + "/script/functions", headers=h,
                         json={"name": "nope", "code": "x = 1"}).status_code == 400
    from baler.single import script

    monkeypatch.setattr(script, "WALL_S", 2.0)
    r = app.console.run("while True: pass", None, wall_s=2.0)
    assert not r["ok"] and "TimeoutError" in r["error"]
    # the resident-memory watchdog: under RLIMIT_DATA, over the cap -> stopped, said so
    monkeypatch.setattr(script, "MEM_MB", 300)
    r = app.console.run("import numpy as np\nx = np.ones(400 * 1024**2 // 8)\nimport time\ntime.sleep(5)", None)
    assert not r["ok"] and "300 MB resident" in r["error"]


def test_console_runs_at_most_its_concurrency_at_once(live, monkeypatch):
    """Each run is a worker process that may use BALER_SCRIPT_MEM_MB: the
    number at once is capped and a run that can't get a slot says busy."""
    import threading

    from baler.single import script

    app, _base, _hdr = live
    monkeypatch.setattr(app.console, "slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(script, "QUEUE_S", 0.5)
    first = []
    t = threading.Thread(target=lambda: first.append(app.console.run("import time\ntime.sleep(3)\n1", None)))
    t.start()
    time.sleep(1.0)
    r = app.console.run("2", None)
    assert not r["ok"] and r["error"].startswith("busy")
    t.join()
    assert first[0]["ok"] and first[0]["value"] == 1
    assert app.console.run("3", None)["value"] == 3  # the slot is free again


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="oom_score_adj is Linux")
def test_console_workers_are_the_oom_killers_first_choice(live):
    """If memory runs out regardless, the kernel kills a script, not the server."""
    app, _base, _hdr = live
    r = app.console.run("open('/proc/self/oom_score_adj').read().strip()", None)
    assert r["ok"] and r["value"] == "1000"
