"""A connector that stops bringing data in opens an alarm (acceptance A9: the integrator saw per-point "Sensor not
reporting", and nothing in Alarms said the connection itself was down)."""
from __future__ import annotations

import json
import time

import pytest

from baler import record_edit
from baler.single import alarms, faults

oh = pytest.importorskip("openhay")


@pytest.fixture
def app(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    yield a
    a.close()


def _rules_pass(app, now=None):
    """What the server's rules loop runs each pass."""
    alarms.evaluate_all(app)
    try:
        from baler.single import connector_alarms
    except ImportError:  # before the connector check existed
        return
    connector_alarms.evaluate(app, now)


def _conn_row(app, cid="c1", name="Plant oBIX", kind="obix", enabled=True, last_ok=None, err_at=None,
              err="timed out", newest=None, schedule="every 60s", changed_at=None):
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM field_connections WHERE id = ?", (cid,))
        conn.execute("INSERT INTO field_connections (id, kind, name, key, settings, schedule, enabled, changed_at, "
                     "last_ok, last_error_at, last_error, newest_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (cid, kind, name, cid, "{}", schedule, int(enabled), changed_at, last_ok, err_at, err, newest))


def _open(app):
    return [a for a in alarms.list_alarms(app, "open") if a["source"] == "connector"]


def test_a_connection_whose_polls_fail_opens_a_connector_down_alarm_and_clears_when_it_answers(app):
    now = time.time()
    _conn_row(app, last_ok=now - 3600, err_at=now - 30, err="connection refused")
    _rules_pass(app, now)
    got = _open(app)
    assert len(got) == 1, alarms.list_alarms(app, "open")
    a = got[0]
    assert a["rule_name"] == "Connector down" and a["severity"] == "critical"
    assert a["point_dis"] == "Connection Plant oBIX"
    assert "Plant oBIX (obix) down: no good poll since" in a["message"] and "connection refused" in a["message"]
    # not an equipment fault: the fault history leaves it out
    assert not [g for g in faults.history(app, "today")["rows"] if str(g.get("rule_id", "")).startswith("connector:")]
    # answering again: cleared
    _conn_row(app, last_ok=now + 5, err_at=now - 30, newest=now + 5)
    _rules_pass(app, now + 10)
    assert _open(app) == []


def test_a_blip_is_not_an_outage_and_a_connection_turned_off_is_not_down(app):
    now = time.time()
    _conn_row(app, last_ok=now - 90, err_at=now - 30)  # one poll lost, within the grace
    _rules_pass(app, now)
    assert _open(app) == []
    _conn_row(app, last_ok=now - 3600, err_at=now - 30)
    _rules_pass(app, now)
    assert len(_open(app)) == 1
    _conn_row(app, enabled=False, last_ok=now - 3600, err_at=now - 30)  # an admin turned it off
    _rules_pass(app, now + 60)
    assert _open(app) == []


def test_a_connection_that_answers_but_brings_nothing_new_is_a_warning(app):
    now = time.time()
    _conn_row(app, last_ok=now - 10, err_at=None, newest=now - 7200)
    _rules_pass(app, now)
    (a,) = _open(app)
    assert a["severity"] == "warning" and "brought no new reading since" in a["message"]


def test_a_failing_haystack_source_opens_one(app):
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO haystack_sources (id, name, url, username, password, point_filter, equip_filter, "
                     "since, schedule, enabled, created_at, last_start, last_ok, last_error) "
                     "VALUES ('s1','JACE','https://127.0.0.1:1/','u','p','point','site or equip','2026-01-01',"
                     "'every 15min',1,?,?,0,'401 unauthorized')", (now - 86400, now - 60))
    _rules_pass(app, now)
    (a,) = _open(app)
    assert a["point_dis"] == "Haystack source JACE" and "401 unauthorized" in a["message"]


class _FakeWindrow:
    def __init__(self, answering=True, conns=(), status=200):
        self._answering, self.conns, self.status = answering, list(conns), status
        self.last_exit, self.restarts = {"code": 1, "at": time.time() - 400, "ran_s": 3.0}, 4

    def settings(self):
        return {"enabled": True}

    def answering(self):
        return self._answering

    def current(self):
        return None

    def call(self, method, path, body=None, timeout=30.0):
        return self.status, json.dumps(self.conns).encode(), "application/json"


def test_windrow_down_and_a_device_that_stopped_answering_open_alarms_on_its_equip(app, monkeypatch):
    from baler.single import connector_alarms, connectors

    monkeypatch.setattr(connectors, "installed", lambda: True)
    now = time.time()
    app.windrow = _FakeWindrow(answering=False)
    connector_alarms.evaluate(app, now)
    assert _open(app) == []  # just went: within the grace
    connector_alarms.evaluate(app, now + connector_alarms.GRACE_S + 1)
    (a,) = _open(app)
    assert a["point_dis"] == "BACnet/Modbus connector (Windrow)" and "4 restarts" in a["message"]

    from baler import ingest
    from baler.single import access

    site = "urn:site:t/main"
    equip = str(ingest.topic_prefix_to_equip_uri("windrow/dev-1200"))  # the equip ingest makes for the device
    record_edit.create_record(app.store, "site", site, {"dis": "Main", "tags": {"tz": "New_York"}})
    record_edit.create_record(app.store, "equip", equip, {"dis": "AHU-1 controller", "tags": {}}, link_to=site)
    app.windrow = _FakeWindrow(conns=[
        {"id": "d1", "topic_prefix": "windrow/dev-1200", "device_instance": 1200, "device_address": "10.0.0.12",
         "points": [1, 2, 3], "poll_status": {"state": "error", "last_value_at": now - 3600,
                                              "last_error": "no response (timeout)"}},
        {"id": "d2", "topic_prefix": "windrow/dev-1300", "device_instance": 1300, "device_address": "10.0.0.13",
         "points": [1, 2], "poll_status": {"state": "ok", "last_value_at": now - 5}}])
    connector_alarms.evaluate(app, now + 400)
    (a,) = _open(app)  # Windrow answers again (that one cleared); the dead device's alarm is on its equip
    assert a["point_dis"] == "AHU-1 controller" and "BACnet device 1200 at 10.0.0.12 not answering" in a["message"]
    # a user limited to the device's site sees it, as any alarm on their equipment
    sc = access.SiteScope(prefixes=(), sites=(site,), members=access._members(app, (site,)))
    assert [x["id"] for x in alarms.list_alarms(app, "open", sc) if x["source"] == "connector"] == [a["id"]]
    # a hiccup is not "back": one failed /connections call, or Windrow restarting, keeps the alarm as it is
    conns = app.windrow.conns
    for hiccup in (_FakeWindrow(conns=conns, status=502), _FakeWindrow(answering=False)):
        app.windrow = hiccup
        connector_alarms.evaluate(app, now + 460)
        assert [x["id"] for x in _open(app)] == [a["id"]], hiccup.__dict__
    # a device list that stays unreadable past the grace says so, on the connector, while the device's alarm holds
    app.windrow = _FakeWindrow(conns=conns, status=401)
    connector_alarms.evaluate(app, now + 470)
    connector_alarms.evaluate(app, now + 470 + connector_alarms.GRACE_S + 1)
    got = {x["point_dis"]: x for x in _open(app)}
    assert a["id"] in [x["id"] for x in got.values()], got
    assert "device list can't be read" in got.get("BACnet/Modbus connector (Windrow)", {}).get("message", ""), got
    # and it clears when the device answers again
    app.windrow = _FakeWindrow(conns=[{**c, "poll_status": {"state": "ok", "last_value_at": now + 500}} for c in conns])
    connector_alarms.evaluate(app, now + 900)
    assert _open(app) == []


def test_the_rules_loop_runs_the_connector_check():
    import inspect

    from baler.single import app as appmod

    assert "connector_alarms.evaluate(self)" in inspect.getsource(appmod)


def test_a_device_list_read_that_failed_before_a_restart_gets_its_grace_again(app, monkeypatch):
    """Review L1: one failed list read, then Windrow restarts; an hour later it answers and the first list read
    fails: that is a new failure, in its grace (no warning yet), not one that has lasted an hour."""
    from baler.single import connector_alarms, connectors

    monkeypatch.setattr(connectors, "installed", lambda: True)
    now = time.time()
    app.windrow = _FakeWindrow(status=401)
    connector_alarms.evaluate(app, now)  # one failed list read: in the grace
    app.windrow = _FakeWindrow(answering=False)
    connector_alarms.evaluate(app, now + 30)  # restarting
    app.windrow = _FakeWindrow(status=401)
    connector_alarms.evaluate(app, now + 4000)  # back: its first list read fails
    assert _open(app) == []
    connector_alarms.evaluate(app, now + 4000 + connector_alarms.GRACE_S + 1)
    (a,) = _open(app)
    assert "device list can't be read" in a["message"] and a["severity"] == "warning"
