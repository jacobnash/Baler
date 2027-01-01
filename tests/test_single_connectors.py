"""BACnet through Windrow run by single-node (baler.single.connectors): Baler starts
windrow.api as a child process when an admin turns BACnet on, on loopback, logged in to
Baler's own broker with a device account it made; the Connectors API reaches Windrow's
own API through Baler (reads for operators, changes for admins, never /write); a crashed
Windrow is started again.

The live part runs Windrow's mock BACnet device on 127.0.0.1 only (no traffic off the
box) and is skipped where Windrow isn't installed (BALER_WINDROW_PYTHON: a python with
windrow and bacpypes3; skipped when unset)."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from baler.single import connectors

WINDROW_PY = os.environ.get("BALER_WINDROW_PYTHON", "")
HAVE_WINDROW = bool(WINDROW_PY) and Path(WINDROW_PY).is_file() and subprocess.run(
    [WINDROW_PY, "-c", "import windrow.api, bacpypes3"], capture_output=True, check=False).returncode == 0
SPEC = [{"object_type": "analogValue", "instance": 1, "object_name": "Zone Air Temp", "description": "zone temp",
         "units": "degreesFahrenheit", "initial_value": 71.0, "behavior": "sensor"},
        {"object_type": "analogValue", "instance": 2, "object_name": "Zone Temp Setpoint", "description": "setpoint",
         "units": "degreesFahrenheit", "initial_value": 72.0, "behavior": "fixed"},
        {"object_type": "binaryValue", "instance": 1, "object_name": "Fan Status", "description": "fan",
         "units": None, "initial_value": "active", "behavior": "status"}]


def _port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _until(fn, what, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


def test_the_standard_image_includes_the_bacnet_driver_at_a_fixed_version():
    root = Path(__file__).resolve().parents[1]
    extras = re.search(r'pip install [^\n]*-e "\.\[([^\]]+)\]"', (root / "docker/single.Dockerfile").read_text())
    assert extras and "bacnet" in extras[1].split(",")
    # an archive, not git+https (the image has no git), of one full commit
    assert re.search(r'^bacnet = \["windrow @ https://github\.com/jacobnash/windrow/archive/[0-9a-f]{40}\.tar\.gz"\]$',
                     (root / "pyproject.toml").read_text(), re.MULTILINE)


def test_ci_installs_the_driver_the_live_tests_need():
    """#617: they skip where it is missing, so CI passed without running them."""
    ci = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
    unit = ci.split("  unit-shard:\n", 1)[1].split("\n  unit:\n", 1)[0]
    before = unit.split('- run: pytest -m "not integration"', 1)[0]
    assert "^bacnet = " in before and "import windrow.api, windrow.mock_device, bacpypes3" in before
    assert '"BALER_WINDROW_PYTHON=' in before and '"WINDROW_PYTHON=' in before  # both names the tests read


def test_only_reads_and_connection_changes_go_through_baler():
    assert connectors.allowed("GET", "connections") == "operator"
    assert connectors.allowed("GET", "connections/abc/alarms") == "operator"
    assert connectors.allowed("POST", "discover") == "admin"
    assert connectors.allowed("POST", "connections") == "admin"
    assert connectors.allowed("DELETE", "connections/abc") == "admin"
    assert connectors.allowed("POST", "write") is None  # commands go through Baler's guarded /writes
    assert connectors.allowed("GET", "connections/abc/def/ghi") is None
    assert connectors.allowed("PUT", "connections/abc") is None


def test_an_address_must_be_an_interface_of_this_host():
    assert connectors.check_address("127.0.0.1/8") == "127.0.0.1/8"
    assert connectors.check_address("127.0.0.1/8:47809") == "127.0.0.1/8:47809"
    for bad, says in (("127.0.0.1", "prefix"), ("203.0.113.9/24", "isn't an address of this host"),
                      ("10.0.0.5/24:99999", "ip/prefix"), ("nonsense", "ip/prefix")):
        with pytest.raises(ValueError, match=says):
            connectors.check_address(bad)
    assert any(i["loopback"] for i in connectors.interfaces())


@pytest.fixture()
def node(tmp_path, monkeypatch):
    from baler import ingest
    from baler.single import mqtt as sm
    from baler.single.app import App, make_server

    monkeypatch.setenv("BALER_WINDROW_PYTHON", WINDROW_PY)
    connectors._INSTALLED.clear()
    ingest._known_points.clear()
    app = App(tmp_path / "baler", graph_in_memory=True)
    for email, role in (("admin@example.com", "admin"), ("op@example.com", "operator"), ("viewer@example.com", "viewer")):
        app.accounts.create_user(email, "correct-horse-9", role)
    app.mqtt_anonymous = False
    app.mqtt = sm.Bridge(app, "127.0.0.1", _port(), "fbf/#")
    app.mqtt.start()
    app.windrow.start()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tokens = {}

    def hdr(email="admin@example.com"):
        if email not in tokens:
            tokens[email] = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tokens[email]}"}
    yield app, base, hdr
    app.windrow.stop()
    srv.shutdown()
    app.mqtt.stop()
    app.close()


def test_settings_are_an_admins_and_checked(node):
    _app, base, hdr = node
    st = requests.get(base + "/connectors", headers=hdr("op@example.com")).json()
    assert st["settings"]["enabled"] is False and st["running"] is False and st["interfaces"]
    assert "brokerRefused" not in st  # every site's device names: admins only
    assert requests.get(base + "/connectors", headers=hdr()).json()["brokerRefused"] == {}
    assert requests.get(base + "/connectors", headers=hdr("viewer@example.com")).status_code == 403
    post = lambda body, email="admin@example.com": requests.post(base + "/connectors/bacnet", headers=hdr(email), json=body)
    assert post({"enabled": True, "address": "127.0.0.1/8"}, "op@example.com").status_code == 403
    r = post({"enabled": True})
    assert r.status_code == 400 and "pick the network interface" in r.json()["error"]
    r = post({"enabled": True, "address": "203.0.113.9/24"})
    assert r.status_code == 400 and "isn't an address of this host" in r.json()["error"]
    r = post({"site": "a b"})
    assert r.status_code == 400 and "short id" in r.json()["error"]
    r = post([1])
    assert r.status_code == 400
    r = requests.get(base + "/connectors/bacnet/api/connections", headers=hdr("op@example.com"))
    assert r.status_code == 503 and "turn BACnet on" in r.json()["error"]  # off: nothing to reach
    r = requests.post(base + "/connectors/bacnet/api/write", headers=hdr(), json={})
    assert r.status_code == 403 and "guarded writes" in r.json()["error"]
    r = requests.post(base + "/connectors/bacnet", headers=hdr(), data=b"{not json")
    assert r.status_code == 400 and "isn't valid JSON" in r.json()["error"]
    assert requests.post(base + "/connectors/bacnet/api/discover", headers=hdr("op@example.com"), json={}).status_code == 403

    # every change and every refused attempt is in the audit, newest first; operators may read it
    assert requests.get(base + "/connectors/audit", headers=hdr("viewer@example.com")).status_code == 403
    for _ in range(40):  # a refusal is answered, then written to the audit: on a busy machine the row can be a moment behind
        rows = requests.get(base + "/connectors/audit", headers=hdr("op@example.com")).json()["rows"]
        got = [(r["who"], r["action"], r["ok"], r["error"]) for r in rows]
        if got[0][1] == "POST discover":
            break
        time.sleep(0.05)
    assert got[0] == ("op@example.com", "POST discover", False, "admins only"), got
    assert ("admin@example.com", "settings", False, "the request body isn't valid JSON") in got
    assert ("op@example.com", "settings", False, "admins only") in got
    assert ("admin@example.com", "settings", False, "pick the network interface for BACnet first") in got
    refused = next(r for r in rows if r["who"] == "op@example.com" and r["action"] == "settings")
    assert refused["detail"] == {"enabled": True, "address": "127.0.0.1/8"}  # what was tried, too


def _driver(app, monkeypatch):
    """The driver's connections, held in memory: (what it was asked to change, the connections by id). Among those,
    "silent": it doesn't answer; "refuse": the status of every change; "before": called with each request first."""
    sent, held = [], {}

    def call(method, path, body=None, timeout=30.0):
        if held.get("before"):
            held["before"](method, path, timeout)
        if held.get("silent"):
            return 502, b'{"error": "Windrow didn\'t answer"}', "application/json"
        rows = {k: v for k, v in held.items() if isinstance(v, dict)}
        if method == "GET":
            return 200, json.dumps([] if "modbus" in path else list(rows.values())).encode(), "application/json"
        body = body and json.loads(body)
        sent.append((method, path, body))
        if held.get("refuse"):
            return held["refuse"], b'{"error": "no"}', "application/json"
        cid = path.split("/")[-1] if method != "POST" else f"c{len(rows) + 1}"
        if "reason" in (body or {}):
            return 400, b'{"error": "reason is not a field"}', "application/json"
        if method == "DELETE":
            held.pop(cid)
        else:
            held[cid] = {**rows.get(cid, {}), **(body or {}), "id": cid}
        return 201 if method == "POST" else 200, json.dumps({"id": cid}).encode(), "application/json"
    monkeypatch.setattr(app.windrow, "call", call)
    monkeypatch.setattr(app.windrow, "running", lambda: True)
    return sent, held


def test_a_connection_that_receives_alarms_is_moved_stopped_and_switched_off_under_the_same_guard(node, monkeypatch):
    app, base, hdr = node
    _sent, held = _driver(app, monkeypatch)
    conn = lambda m, body=None, cid="c1": requests.request(m, f"{base}/connectors/bacnet/api/connections/{cid}", headers=hdr(), json=body)
    switch = lambda on, why: requests.post(base + "/writes/sites", headers=hdr(), json={"site": "local", "enabled": on, "reason": why})
    held["c1"] = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "device_address": "10.0.0.5", "forward_alarms": True}
    held["c2"] = {"id": "c2", "topic_prefix": "fbf/local/ahu-2", "device_address": "10.0.0.6"}
    rows = lambda: [(a["action"], a["value"], a["ok"], a["reason"]) for a in requests.get(
        base + "/writes/audit", headers=hdr(), params={"point": "urn:equip:fbf/local/ahu-1"}).json()]

    # commands off: it isn't registered at another controller, whichever field would do it
    assert conn("PATCH", {"device_address": "10.0.0.9"}).status_code == 403 and held["c1"]["device_address"] == "10.0.0.5"
    for body in ({"device_address": "10.0.0.9"}, {"device_name": "ahu-one"}, {"device_address": "10.0.0.9", "forward_alarms": True}):
        r = conn("PATCH", {**body, "reason": "controller replaced"})
        assert r.status_code == 403 and "commands are off" in r.json()["error"], r.text
    assert conn("PATCH", {"device_address": "10.0.0.9"}, "c2").ok  # one that only reads moves freely
    assert conn("PATCH", {"poll_interval": 30}).ok
    assert conn("PATCH", {"device_address": "10.0.0.9"}, "nope").status_code == 404
    held["silent"] = True
    r = conn("PATCH", {"device_address": "10.0.0.9", "reason": "controller replaced"})
    assert r.status_code == 503 and "isn't changed" in r.json()["error"], r.text  # what it does now can't be read
    del held["silent"]
    assert held["c1"]["device_address"] == "10.0.0.5" and rows()[0] == ("refused", "receive alarms", False, "controller replaced")

    assert switch(True, "signed off").ok
    assert conn("PATCH", {"device_address": "10.0.0.9"}).status_code == 400  # a reason
    assert conn("PATCH", {"device_address": "10.0.0.9", "reason": "controller replaced"}).ok
    assert rows()[0] == ("receive alarms", "on, at 10.0.0.9", True, "controller replaced")
    # off with a reason, on again (on the equipment, not "connections/c1"), and stopped: each is a row
    assert conn("PATCH", {"forward_alarms": False, "reason": "noisy"}).ok
    assert conn("PATCH", {"forward_alarms": True, "reason": "tuned"}).ok
    assert conn("DELETE").ok
    assert rows()[:3] == [("receive alarms", "off", True, None), ("receive alarms", "on", True, "tuned"),
                          ("receive alarms", "off", True, "noisy")]


def test_the_audit_names_the_site_and_the_connection_and_a_mapping_is_in_it(node, monkeypatch):
    """#506: what was stopped is named, not "a connection"; equipment put on a site is recorded; each row about
    equipment gives its site; a search for one address keeps the address."""
    from baler import record_edit
    from baler.ingest import topic_prefix_to_equip_uri

    app, base, hdr = node
    _sent, held = _driver(app, monkeypatch)
    api = base + "/connectors/bacnet/api/"
    record_edit.create_record(app.store, "site", "urn:site:hq", {"dis": "HQ", "tags": {"tz": "New_York"}})
    equip = str(topic_prefix_to_equip_uri("fbf/local/ahu-1"))
    record_edit.create_record(app.store, "equip", equip, {"dis": "AHU-1", "tags": {}})
    held["c1"] = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "device_address": "10.0.0.5"}
    r = requests.post(base + "/connectors/map", headers=hdr(), json={"equip": equip, "site": "urn:site:hq"})
    assert r.status_code == 200, r.text
    assert requests.delete(api + "connections/c1", headers=hdr()).status_code == 200
    requests.post(api + "discover", headers=hdr(), json={"address": "10.0.0.5"})
    rows = requests.get(base + "/connectors/audit", headers=hdr()).json()["rows"]
    by = {r["action"]: r for r in rows}
    assert (by["DELETE connections/c1"]["target"], by["DELETE connections/c1"]["site"]) == ("fbf/local/ahu-1", "HQ")
    assert (by["map"]["who"], by["map"]["equip"], by["map"]["site"]) == ("admin@example.com", "AHU-1", "HQ")
    assert by["POST discover"]["detail"] == {"address": "10.0.0.5"} and by["POST discover"]["site"] is None


def test_the_drivers_traffic_is_measured_and_a_limit_is_kept_without_restarting_it(node, monkeypatch):
    """#541: messages a minute from the driver's own counters, and a limit for each network."""
    app, base, hdr = node
    counts = {"read_property": 0, "read_property_multiple": 10, "cov_notifications": 4, "cov_subscriptions": 1}
    monkeypatch.setattr(app.windrow, "running", lambda: True)
    monkeypatch.setattr(app.windrow, "call", lambda *a, **k: (200, json.dumps({"bacnet_requests": counts}).encode(), "application/json"))
    restarts = []
    monkeypatch.setattr(app.windrow, "restart", lambda: restarts.append(1))
    now = [1000.0]
    monkeypatch.setattr(connectors.time, "time", lambda: now[0])
    connectors.sample_load(app)
    assert connectors.load(app) is None  # one sample says nothing about a rate
    now[0] += 120
    counts |= {"read_property_multiple": 50, "cov_notifications": 10}
    connectors.sample_load(app)
    monkeypatch.undo()
    got = connectors.load(app)
    assert (got["per_minute"], got["by"]["read_property_multiple"], got["by"]["cov_notifications"], got["seconds"]) == (23.0, 20.0, 3.0, 120)
    assert requests.get(base + "/connectors", headers=hdr("op@example.com")).json()["load"]["cov_live"] == 1

    monkeypatch.setattr(app.windrow, "restart", lambda: restarts.append(1))
    post = lambda limits, who="admin@example.com": requests.post(base + "/connectors/bacnet", headers=hdr(who), json={"limits": limits})
    assert post({"": 600, "5": None}).json()["limits"] == {"": 600} and not restarts
    assert post({"5": 0}).status_code == 400 and post({"x": 5}).status_code == 400 and post({"5": 9}, "op@example.com").status_code == 403


def test_a_point_that_falls_back_from_change_of_value_is_known_and_a_live_connection_is_edited_by_admins(node, monkeypatch):
    """#542: the driver's log is where it says a point is polled instead; and a connection's points are set through the
    audited route, admins only."""
    app, base, hdr = node
    note = app.windrow.note_cov
    note("COV not available for analog-value,1 (no COV); polling it every 60s\n")
    note("COV subscribe failed for analog-value,2 (1x): TimeoutError(); polling every 60s")
    note("COV subscribe failed for analog-value,3 (1x): TimeoutError(); polling every 60s")
    note("COV subscribed for analog-value,3 (lifetime 300s)")
    assert requests.get(base + "/connectors", headers=hdr()).json()["cov_polled"] == {"analog-value,1": "refused", "analog-value,2": "failing"}

    sent, held = _driver(app, monkeypatch)
    held["c1"] = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "points": []}
    pts = {"points": [{"object_identifier": "analog-value,1", "label": "a", "subscribe_cov": True, "his_collect_cov": 0.5}]}
    patch = lambda who: requests.patch(base + "/connectors/bacnet/api/connections/c1", headers=hdr(who), json=pts).status_code
    assert (patch("op@example.com"), sent) == (403, []) and patch("admin@example.com") == 200
    assert sent == [("PATCH", "connections/c1", pts)]
    row = requests.get(base + "/connectors/audit", headers=hdr()).json()["rows"][0]
    assert (row["who"], row["ok"], row["detail"], row["target"]) == ("admin@example.com", True, pts, "fbf/local/ahu-1")


def test_turning_commands_off_ends_receiving_alarms_even_if_the_driver_is_silent_then(node, monkeypatch):
    app, base, hdr = node
    _sent, held = _driver(app, monkeypatch)
    monkeypatch.setattr(app.windrow, "restart", lambda: None)
    assert requests.post(base + "/connectors/bacnet", headers=hdr(), json={"address": "127.0.0.1/8"}).ok
    switch = lambda on, why: requests.post(base + "/writes/sites", headers=hdr(), json={"site": "local", "enabled": on, "reason": why})
    ahu = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "device_address": "10.0.0.5", "forward_alarms": True}
    rows = lambda: [(a["who"], a["value"], a["reason"]) for a in requests.get(
        base + "/writes/audit", headers=hdr(), params={"point": "urn:equip:fbf/local/ahu-1"}).json()]
    held["c1"] = dict(ahu)
    assert switch(True, "signed off").json()["alarms_pending"] is False and held["c1"]["forward_alarms"] is True
    assert switch(False, "season over").json()["alarms_pending"] is False
    assert held["c1"]["forward_alarms"] is False and rows() == [("admin@example.com", "off", "season over")]

    held["c1"] = dict(ahu)
    assert switch(True, "again").ok
    held["silent"] = True
    got = switch(False, "leak").json()
    assert got["enabled"] is False and got["alarms_pending"] is True  # off all the same
    app.writes.sweep()
    del held["silent"]
    app.writes.sweep()
    assert held["c1"]["forward_alarms"] is False and rows()[0] == ("admin@example.com", "off", "leak")
    held["c1"] = dict(ahu)
    app.writes.sweep()
    assert held["c1"]["forward_alarms"] is True  # done once, not a standing watch


@pytest.fixture()
def receiving(node, monkeypatch):
    """BACnet set up on site local, with commands on and one connection that receives alarms: (app, held, switch, rows,
    calls to the connectors' API)."""
    app, base, hdr = node
    _sent, held = _driver(app, monkeypatch)
    monkeypatch.setattr(app.windrow, "restart", lambda: None)
    monkeypatch.setattr(connectors, "ALARMS_S", 1.0, raising=False)
    admin = hdr()
    call = lambda m, path, body=None: requests.request(m, base + "/connectors/bacnet" + path, headers=admin, json=body)
    switch = lambda on, why, site="local": requests.post(base + "/writes/sites", headers=admin,
                                                        json={"site": site, "enabled": on, "reason": why}).json()
    rows = lambda: [(a["who"], a["value"], a["ok"], a["reason"]) for a in requests.get(
        base + "/writes/audit", headers=admin, params={"point": "urn:equip:fbf/local/ahu-1"}).json()]
    assert call("POST", "", {"address": "127.0.0.1/8"}).ok and switch(True, "signed off")["enabled"]
    held["c1"] = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "device_address": "10.0.0.5", "forward_alarms": True}
    yield app, held, switch, rows, call
    held.pop("before", None)


def _blocks(held, when):
    """The driver holds the first request `when` picks: (it has it, let it go)."""
    has, go = threading.Event(), threading.Event()

    def before(method, path, _timeout):
        if when(method, path) and not has.is_set():
            has.set()
            go.wait(20)
    held["before"] = before
    return has, go


def test_a_sweep_under_way_stops_when_commands_are_turned_on_again(receiving):
    app, held, switch, rows, _call = receiving
    held["silent"] = True
    assert switch(False, "leak")["alarms_pending"] is True
    del held["silent"]
    has, go = _blocks(held, lambda m, p: m == "GET" and p == "connections")
    t = threading.Thread(target=connectors.alarms_off_again, args=(app,))
    t.start()
    assert has.wait(10)
    got = switch(True, "leak fixed")
    go.set()
    t.join(10)
    app.writes.sweep()
    assert held["c1"]["forward_alarms"] is True, "turned off after commands were on again"
    assert rows() == [] and got["enabled"] and "doesn't start receiving" in got["alarms"]


def test_alarms_being_turned_on_while_commands_go_off_do_not_stay_on(receiving):
    app, held, switch, rows, call = receiving
    held["c1"]["forward_alarms"] = False
    has, go = _blocks(held, lambda m, p: m == "PATCH")
    t = threading.Thread(target=call, args=("PATCH", "/api/connections/c1", {"forward_alarms": True, "reason": "wanted"}))
    t.start()
    assert has.wait(10)
    began = time.time()
    got, took = switch(False, "leak"), time.time() - began
    go.set()
    t.join(10)
    app.writes.sweep()
    assert held["c1"]["forward_alarms"] is False, "left on with commands off"
    assert got["alarms_pending"] is True and "keeps trying" in got["alarms"] and took < 5
    assert rows() == [("admin@example.com", "off", True, "leak"), ("admin@example.com", "on", True, "wanted")]


def test_turning_commands_on_leaves_what_a_later_turning_off_asked_for(receiving, monkeypatch):
    app, held, switch, _rows, _call = receiving
    real, order = connectors.commands_switched, []

    def overtaken(app_, site, on, *a):
        """Between "on" saving its switch and its last step, another admin turns commands off."""
        if on and not order:
            order.append("off")
            held["silent"] = True
            assert switch(False, "leak")["alarms_pending"] is True
            del held["silent"]
        return real(app_, site, on, *a)
    monkeypatch.setattr(connectors, "commands_switched", overtaken)
    assert switch(True, "leak fixed")["enabled"] is False and order == ["off"]
    app.writes.sweep()
    assert held["c1"]["forward_alarms"] is False, "left on with commands off and nothing pending"


def test_a_change_does_not_wait_on_a_driver_that_hangs_on_another(receiving):
    _app, held, _switch, _rows, call = receiving
    has, go = _blocks(held, lambda m, p: m == "PATCH")
    t = threading.Thread(target=call, args=("PATCH", "/api/connections/c1", {"poll_interval": 30}))
    t.start()
    assert has.wait(10)
    began = time.time()
    got = [call("PATCH", "/api/connections/c1", {"poll_interval": 40}), call("POST", "/retry/c1")]
    took = time.time() - began
    go.set()
    t.join(10)
    assert [r.status_code for r in got] == [503, 503] and took < 10, (got, took)
    assert all("another change to a connection is under way" in r.json()["error"] for r in got)
    assert held["c1"]["poll_interval"] == 30 and call("PATCH", "/api/connections/c1", {"poll_interval": 40}).ok


def test_a_connection_that_never_answers_does_not_keep_the_others_receiving(receiving, monkeypatch):
    app, held, switch, _rows, _call = receiving
    for n in ("2", "3"):
        held["c" + n] = {**held["c1"], "id": "c" + n, "topic_prefix": "fbf/local/ahu-" + n}
    dead, real = {"connections/c1", "connections/c2"}, app.windrow.call
    monkeypatch.setattr(app.windrow, "call", lambda m, p, body=None, timeout=30.0:
                        (502, b"{}", "application/json") if m == "PATCH" and p in dead else real(m, p, body, timeout))
    on = lambda: [c for c in ("c1", "c2", "c3") if held[c]["forward_alarms"]]
    assert switch(False, "leak")["alarms_pending"] is True
    app.writes.sweep()
    app.writes.sweep()
    assert on() == ["c1", "c2"]
    dead.remove("connections/c2")  # it answers again; c1 still doesn't
    app.writes.sweep()
    app.writes.sweep()
    assert on() == ["c1"]


def test_moving_the_connector_to_a_site_with_commands_off_ends_receiving_alarms(receiving):
    _app, held, switch, rows, call = receiving
    other = switch(False, "over", "north")  # not the connector's site
    assert switch(True, "signed off", "north")["enabled"] and held["c1"]["forward_alarms"] is True
    assert call("POST", "", {"site": "north"}).ok and held["c1"]["forward_alarms"] is True  # commands are on there too
    r = call("POST", "", {"site": "south"})
    assert held["c1"]["forward_alarms"] is False, "left on at a site with commands off"
    assert r.json()["alarms_pending"] is False
    assert other["alarms_pending"] is None and "doesn't run that connector" in other["alarms"]
    assert rows() == [("admin@example.com", "off", True, "the connector was moved to site south, where commands are off")]


def test_a_driver_that_does_not_answer_holds_a_sweep_up_once_and_is_said_once(receiving):
    app, held, switch, rows, _call = receiving
    held["c2"] = {**held["c1"], "id": "c2", "topic_prefix": "fbf/local/ahu-2"}
    asked = []
    held["before"] = lambda m, p, timeout: asked.append((m, p, timeout))
    held["silent"] = True
    assert switch(False, "leak")["alarms_pending"] is True
    del held["silent"]
    held["refuse"] = 502
    for _ in range(3):
        del asked[:]
        app.writes.sweep()
        assert [m for m, _p, _t in asked] == ["GET", "PATCH"] and all(t <= 5 for _m, _p, t in asked), asked  # not c2 as well
    assert [r[1:3] for r in rows()] == [("off", False)]
    del held["refuse"]
    app.writes.sweep()
    assert not held["c1"]["forward_alarms"] and not held["c2"]["forward_alarms"] and rows()[0][1:3] == ("off", True)


def test_notices_say_which_connector_isnt_doing_its_work_and_who_stopped_it(node, monkeypatch):
    """What another page can show without asking the driver (#489)."""
    from baler import record_edit

    app, base, hdr = node
    _sent, held = _driver(app, monkeypatch)
    monkeypatch.setattr(app.windrow, "restart", lambda: None)
    monkeypatch.setattr(connectors, "installed", lambda: True)
    assert connectors.notices(app) == []  # never set up
    for key in ("harbor", "pier"):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": key, "tags": {}})
        record_edit.create_record(app.store, "equip", f"urn:equip:fbf/local/{key}", {"dis": f"AHU {key}", "tags": {
            "windrowSite": "local", "windrowInstance": "baler"}}, f"urn:site:test/{key}")
        held[key] = {"id": key, "topic_prefix": f"fbf/local/{key}", "device_address": "10.0.0.5"}
    post = lambda on: requests.post(base + "/connectors/bacnet", headers=hdr(), json={"enabled": on, "address": "127.0.0.1/8"})
    assert post(True).ok and connectors.notices(app) == []
    H, P = "urn:site:test/harbor", "urn:site:test/pier"

    assert requests.delete(base + "/connectors/bacnet/api/connections/pier", headers=hdr()).ok
    got = connectors.notices(app)
    assert [(n["connector"], n["name"], n["sites"], n["state"], n["by"]) for n in got] == [
        ("pier", "AHU pier", [P], "stopped_by_hand", "admin@example.com")] and time.time() - got[0]["since"] < 60
    assert connectors.notices(app, [H]) == [] and connectors.notices(app, [P]) == [{**got[0], "by": None}]
    assert requests.post(base + "/connectors/bacnet/api/connections", headers=hdr(), json={"topic_prefix": "fbf/local/pier/"}).ok
    assert connectors.notices(app) == []  # made there again

    monkeypatch.setattr(app.windrow, "running", lambda: False)
    app.windrow.last_exit = {"code": 1, "at": 1000.0, "ran_s": 1}
    assert connectors.notices(app) == [{"connector": "bacnet", "name": "BACnet", "sites": [H, P], "state": "driver_not_running",
                                        "since": 1000.0, "by": None}]
    assert connectors.notices(app, [H])[0]["sites"] == [H]  # the other site isn't named
    monkeypatch.setattr(connectors, "installed", lambda: False)
    assert [(n["state"], n["since"]) for n in connectors.notices(app)] == [("driver_missing", None)]
    assert post(False).ok
    assert [(n["state"], n["by"]) for n in connectors.notices(app)] == [("stopped_by_hand", "admin@example.com")]


def test_receiving_a_controllers_alarms_follows_the_command_switch(node, monkeypatch):
    """#492: it writes to the controller, so: commands on, a reason, and a row in the write audit."""
    app, base, hdr = node
    sent, _held = _driver(app, monkeypatch)
    add = lambda **more: requests.post(base + "/connectors/bacnet/api/connections", headers=hdr(), json={
        "device_address": "10.0.0.5", "device_instance": 7, "topic_prefix": "fbf/local/ahu-1", "points": [], **more})
    r = add(forward_alarms=True, reason="fire panel alarms")
    assert r.status_code == 403 and "changes the controller" in r.json()["error"] and "commands are off" in r.json()["error"], r.text
    assert sent == []
    assert add().status_code == 201  # reading alone never needs the switch
    assert requests.post(base + "/writes/sites", headers=hdr(), json={"site": "local", "enabled": True, "reason": "signed off"}).ok
    r = add(forward_alarms=True)
    assert r.status_code == 400 and "say why" in r.json()["error"] and len(sent) == 1, r.text
    assert add(forward_alarms=True, reason="fire panel alarms").status_code == 201
    assert sent[-1][2]["forward_alarms"] is True and "reason" not in sent[-1][2]
    rows = requests.get(base + "/writes/audit", headers=hdr(), params={"point": "urn:equip:fbf/local/ahu-1"}).json()
    assert [(a["who"], a["action"], a["ok"], a["reason"]) for a in rows] == [
        ("admin@example.com", "receive alarms", True, "fire panel alarms"), ("admin@example.com", "refused", False, None),
        ("admin@example.com", "refused", False, "fire panel alarms")], rows
    # taking it off again is never refused
    assert requests.post(base + "/writes/sites", headers=hdr(), json={"site": "local", "enabled": False, "reason": "done"}).ok
    assert requests.patch(base + "/connectors/bacnet/api/connections/c1", headers=hdr(), json={"forward_alarms": False}).ok
    assert requests.patch(base + "/connectors/bacnet/api/connections/c2", headers=hdr(), json={"forward_alarms": False, "reason": "done"}).ok


def test_an_existing_connection_starts_receiving_alarms_under_the_command_switch(node, monkeypatch):
    """#620, what the row's Receive alarms sends: refused with commands off, without a reason and to an operator; each
    refusal and the start are in the write audit, on the equipment; turning commands on starts nothing by itself."""
    app, base, hdr = node
    sent, held = _driver(app, monkeypatch)
    monkeypatch.setattr(app.windrow, "restart", lambda: None)
    assert requests.post(base + "/connectors/bacnet", headers=hdr(), json={"address": "127.0.0.1/8"}).ok
    held["c1"] = {"id": "c1", "topic_prefix": "fbf/local/ahu-1", "device_address": "10.0.0.5", "forward_alarms": False}
    start = lambda who="admin@example.com", **more: requests.patch(
        base + "/connectors/bacnet/api/connections/c1", headers=hdr(who), json={"forward_alarms": True, **more})
    switch = lambda on: requests.post(base + "/writes/sites", headers=hdr(), json={"site": "local", "enabled": on, "reason": "season"})
    rows = lambda: [(a["who"], a["action"], a["value"], a["ok"], a["reason"]) for a in requests.get(
        base + "/writes/audit", headers=hdr(), params={"point": "urn:equip:fbf/local/ahu-1"}).json()]
    admin = "admin@example.com"

    r = start(reason="panel alarms")
    assert r.status_code == 403 and "commands are off" in r.json()["error"] and sent == [], r.text
    assert switch(True).ok and sent == [] and held["c1"]["forward_alarms"] is False
    for body in ({}, {"reason": "  "}):
        r = start(**body)
        assert r.status_code == 400 and "say why" in r.json()["error"] and sent == [], r.text
    assert start("op@example.com", reason="panel alarms").status_code == 403 and sent == []
    assert start(reason="panel alarms").ok and held["c1"]["forward_alarms"] is True
    assert sent == [("PATCH", "connections/c1", {"forward_alarms": True})]
    assert rows() == [(admin, "receive alarms", "on", True, "panel alarms"), (admin, "refused", "receive alarms", False, None),
                      (admin, "refused", "receive alarms", False, None), (admin, "refused", "receive alarms", False, "panel alarms")]
    # commands off ends it, and on again leaves it off until it is asked for
    assert switch(False).ok and held["c1"]["forward_alarms"] is False
    assert switch(True).ok and held["c1"]["forward_alarms"] is False
    assert start(reason="panel alarms").ok and held["c1"]["forward_alarms"] is True


@pytest.mark.skipif(not HAVE_WINDROW, reason="Windrow isn't installed here")
def test_bacnet_end_to_end_through_windrow_run_by_baler(node, tmp_path):
    from baler import record_edit

    app, base, hdr = node
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    dev_port = _port(socket.SOCK_DGRAM)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "WINDROW_"))}
    dev = subprocess.Popen([WINDROW_PY, "-m", "windrow.mock_device", "--address", f"127.0.0.1/8:{dev_port}",
                            "--instance", "3456", "--site-spec", str(tmp_path / "spec.json")], cwd=tmp_path, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        wr_port = _port(socket.SOCK_DGRAM)
        r = requests.post(base + "/connectors/bacnet", headers=hdr(), json={
            "enabled": True, "address": f"127.0.0.1/8:{wr_port}", "site": "site-a"})
        assert r.status_code == 200, r.text
        api = lambda m, path, body=None, email="admin@example.com": requests.request(
            m, f"{base}/connectors/bacnet/api/{path}", headers=hdr(email), json=body, timeout=130)
        _until(lambda: api("GET", "status", email="op@example.com").status_code == 200, "Windrow answering through Baler")
        st = requests.get(base + "/connectors", headers=hdr()).json()
        assert st["running"] and any("started the BACnet driver" in line for line in st["log"])
        assert app.accounts.get_user_by_email("windrow@site-a")["role"] == "device"
        assert oct((Path(app.data) / "windrow" / "device.json").stat().st_mode & 0o777) == "0o600"

        # discovery (a directed Who-Is: a broadcast on loopback doesn't come back to this host)
        assert api("POST", "discover", {"address": f"127.0.0.1:{dev_port}"}, "op@example.com").status_code == 403
        found = api("POST", "discover", {"address": f"127.0.0.1:{dev_port}", "timeout": 5}).json()
        assert [d["device_instance"] for d in found] == [3456], found
        # Who-Is again straight away: refused, so a repeated click can't flood slow devices behind a router
        r = api("POST", "discover", {"address": f"127.0.0.1:{dev_port}", "timeout": 5})
        assert r.status_code == 429 and 25 <= int(r.headers["Retry-After"]) <= 30, (r.status_code, r.headers)
        assert "try again in" in r.json()["error"]
        learned = api("POST", "learn", {"device_address": found[0]["address"], "device_instance": 3456}).json()
        by_name = {p["dis"]: p for p in learned}
        assert by_name["Zone Air Temp"]["units"] in ("degrees-fahrenheit", "degreesFahrenheit"), by_name
        assert by_name["Zone Air Temp"]["label"] == "Zone_Air_Temp"  # a topic segment: the name is its dis

        # trend two points: one by COV, one polled
        r = api("POST", "connections", {
            "device_address": found[0]["address"], "device_instance": 3456, "topic_prefix": "fbf/site-a/ahu-9",
            "poll_interval": 2, "points": [
                {**{k: by_name["Zone Air Temp"][k] for k in ("object_identifier", "label", "dis", "units")}, "subscribe_cov": True},
                {k: by_name["Zone Temp Setpoint"][k] for k in ("object_identifier", "label", "dis", "units")}]})
        assert r.status_code in (200, 201), r.text
        conn_id = r.json()["id"]
        read = lambda: requests.get(base + "/api/read", headers={**hdr(), "Accept": "application/json"},
                                    params={"filter": "point and equipRef"}).json().get("rows", [])
        try:
            rows = _until(lambda: [r for r in read() if r.get("curVal") is not None] if len(
                [r for r in read() if r.get("curVal") is not None]) == 2 else None, "both points' readings", 60)
        except AssertionError:
            print("\n".join(app.windrow.log), app.mqtt.stats, read(), sep="\n")
            raise
        recs = {r["dis"]: r for r in rows}
        assert set(recs) == {"Zone Air Temp", "Zone Temp Setpoint"}, recs.keys()
        assert recs["Zone Air Temp"]["unit"] == "°F" and recs["Zone Air Temp"]["curVal"]["unit"] == "°F"
        assert "temp" in recs["Zone Air Temp"] and "sensor" in recs["Zone Air Temp"]  # Windrow's tag proposals
        conns = api("GET", "connections", email="op@example.com").json()
        health = next(c for c in conns if c["id"] == conn_id)["poll_status"]
        assert health["state"] in ("ok", "partial") and health["last_value_at"], health
        # an operator can't stop it, but can read it again now
        assert api("DELETE", f"connections/{conn_id}", email="op@example.com").status_code == 403
        r = requests.post(f"{base}/connectors/bacnet/retry/{conn_id}", headers=hdr("op@example.com"))
        assert r.status_code == 200 and r.json() == {"ok": True, "id": conn_id}, r.text
        assert requests.post(f"{base}/connectors/bacnet/retry/nope", headers=hdr("op@example.com")).status_code == 404
        rows = requests.get(base + "/connectors/audit", headers=hdr("op@example.com")).json()["rows"]
        got = [(r["who"], r["action"], r["ok"]) for r in rows]
        assert got[:2] == [("op@example.com", "retry", True), ("op@example.com", f"DELETE connections/{conn_id}", False)], got
        assert ("admin@example.com", "POST connections", True) in got and ("admin@example.com", "POST discover", True) in got
        assert ("admin@example.com", "POST discover", False) in got  # the rate-limited one
        assert next(r for r in rows if r["action"] == "POST connections")["detail"]["topic_prefix"] == "fbf/site-a/ahu-9"

        # onto a site, named, with a template's equip tags
        record_edit.create_record(app.store, "site", "urn:site:test/hq", {"dis": "HQ", "tags": {"tz": "New_York"}})
        tpl = next(t for t in requests.get(base + "/records/templates", headers=hdr()).json()
                   if "ahu" in (t.get("equip") or {}))
        r = requests.post(base + "/connectors/map", headers=hdr("op@example.com"), json={
            "equip": "@urn:equip:fbf/site-a/ahu-9", "site": "@urn:site:test/hq", "dis": "AHU-9", "template": tpl["id"]})
        assert r.status_code == 200, r.text
        rows = read()
        assert rows and all(r["siteRef"]["val"] == "urn:site:test~2Fhq" for r in rows), rows
        eq = requests.get(base + "/api/read", headers={**hdr(), "Accept": "application/json"},
                          params={"filter": "equip and ahu"}).json()["rows"]
        assert [(e["dis"], e["siteRef"]["val"]) for e in eq] == [("AHU-9", "urn:site:test~2Fhq")]
        assert requests.post(base + "/connectors/map", headers=hdr("op@example.com"), json={
            "equip": "@urn:equip:fbf/site-a/ahu-9", "site": "@urn:equip:fbf/site-a/ahu-9"}).status_code == 400

        # Windrow dies: Baler starts it again, and the connection carries on (it's in Windrow's state file)
        pid = app.windrow.proc.pid
        os.kill(pid, signal.SIGKILL)
        _until(lambda: app.windrow.running() and app.windrow.proc.pid != pid, "Windrow restarted", 30)
        assert app.windrow.restarts == 1
        _until(lambda: api("GET", "connections", email="op@example.com").status_code == 200, "Windrow back")
        assert [c["id"] for c in api("GET", "connections").json()] == [conn_id]

        # turned off: Windrow stops
        requests.post(base + "/connectors/bacnet", headers=hdr(), json={"enabled": False})
        _until(lambda: not app.windrow.running(), "Windrow stopped", 20)
    finally:
        dev.terminate()
        dev.wait(10)


@pytest.mark.skipif(not HAVE_WINDROW, reason="Windrow isn't installed here")
def test_the_connectors_page_in_a_browser(node, tmp_path):
    """tests/e2e/single_ui_connectors.js: BACnet on, discovery, objects with names and units, two points
    trended (one by COV), health and last value, mapped onto a site; operator and viewer views."""
    from baler import record_edit

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base, _ = node
    record_edit.create_record(app.store, "site", "urn:site:test/hq", {"dis": "HQ", "tags": {"tz": "New_York"}})
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    dev_port = _port(socket.SOCK_DGRAM)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "WINDROW_"))}
    dev = subprocess.Popen([WINDROW_PY, "-m", "windrow.mock_device", "--address", f"127.0.0.1/8:{dev_port}",
                            "--instance", "3456", "--site-spec", str(tmp_path / "spec.json")], cwd=tmp_path, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_connectors.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": "correct-horse-9",
                                                       "DEV": f"127.0.0.1:{dev_port}", "WPORT": str(_port(socket.SOCK_DGRAM)),
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr + "\n".join(app.windrow.log)
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 35, r.stdout
        # the listed points are the ones that read: no second record beside them, one unit each
        import openhay as oh

        ahu = [r for r in app.backend.read_filter("point and equipRef->dis==\"AHU 20\"", None)]
        assert sorted((r["dis"], "curVal" in r) for r in ahu) == [("Fan Status", True), ("Return Temp", False), ("Zone Temp", True)], ahu
        zone = next(r for r in ahu if r["dis"] == "Zone Temp")
        assert (zone["unit"], zone["siteRef"].id.endswith("hq"), isinstance(zone["curVal"], oh.Number)) == ("°F", True, True)
    finally:
        dev.terminate()
        dev.wait(10)


# --- a connector that rejects the arguments it is started with says so (issue 392) -------------------------------
# A stand-in for the connector's Python: it answers the "is it installed" probe, then parses the arguments Baler
# starts Windrow with as a build that knows the options listed in knows.json beside it, and serves Windrow's API.
_FAKE = """#!{python}
import argparse, json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
if sys.argv[1] == "-c":
    sys.exit(0)
p = argparse.ArgumentParser(prog="windrow.api")
for a in json.load(open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "knows.json"))):
    p.add_argument(a)
args = p.parse_args(sys.argv[3:])
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"[]" if "connections" in self.path else b"{{}}"
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a):
        pass
HTTPServer(("127.0.0.1", int(args.port)), H).serve_forever()
"""
_ALL = ["--host", "--port", "--mqtt-host", "--mqtt-port", "--site-id", "--instance-id", "--address", "--state-file",
        "--modbus-state-file", "--devices-state-file", "--announce-state-file", "--command-state-file"]
_OLDER = [a for a in _ALL if a != "--command-state-file"]  # a build from before the command counter


@pytest.fixture()
def older_connector(tmp_path, monkeypatch):
    """A node whose connector is an older build than the server expects, turned on. Gives (app, get, update):
    get(path, who) reads as that account; update() installs the build that goes with the server."""
    import sys

    from baler.single import mqtt as sm
    from baler.single.app import App, make_server

    fake = tmp_path / "fake-python"
    fake.write_text(_FAKE.format(python=sys.executable))
    fake.chmod(0o755)
    (tmp_path / "knows.json").write_text(json.dumps(_OLDER))
    monkeypatch.setenv("BALER_WINDROW_PYTHON", str(fake))
    connectors._INSTALLED.clear()
    app = App(tmp_path / "baler", graph_in_memory=True)
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    app.accounts.create_user("view@example.com", "correct-horse-9", "viewer")
    app.mqtt_anonymous = False
    app.mqtt = sm.Bridge(app, "127.0.0.1", _port(), "fbf/#")
    app.mqtt.start()
    app.windrow.start()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tokens = {}

    def get(path="/connectors", who="op"):
        if who not in tokens:
            tokens[who] = requests.post(base + "/auth/login", json={"email": f"{who}@example.com",
                                                                     "password": "correct-horse-9"}).json()["token"]
        return requests.get(base + path, headers={"Authorization": f"Bearer {tokens[who]}"})
    app.windrow.save({"enabled": True, "address": "127.0.0.1/8", "site": "plant-7"}, "test")
    yield app, get, lambda: (tmp_path / "knows.json").write_text(json.dumps(_ALL))
    app.windrow.stop()
    srv.shutdown()
    app.mqtt.stop()
    app.close()


def _connector_alarms(app):
    with app.pool.connection() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM alarms WHERE cleared_at IS NULL "
                                           "AND point_uri = 'urn:baler:connector/windrow/process'")]


def test_a_connector_that_rejects_a_start_argument_says_so_in_its_state_and_its_alarm_until_it_is_updated(older_connector):
    from baler.single import connector_alarms, notify

    app, get, update = older_connector
    problem = _until(lambda: get().json()["problem"], "the state to say why the connector isn't running", 20)
    # the state the Connectors page shows: what happened, the option's name, the version mismatch, what to do
    assert "The BACnet driver rejected its start arguments" in problem and "does not know --command-state-file" in problem
    assert "Update it to the version this server expects" in problem and "older or different" in problem
    assert get().json()["running"] is False
    # the alarm: open at once (a refused start is no blip), in the same words, for a viewer too
    connector_alarms.evaluate(app)
    (msg,) = _connector_alarms(app)
    assert msg.startswith("BACnet/Modbus connector can't start: ") and problem in msg, msg
    # a notification's subject is cut at 200 characters: what happened, what to do and the option are before that
    subject = notify._subject_body("open", {"severity": "critical", "message": msg, "point_dis": "x"})[0]
    assert "Update it to the version this server expects" in subject and "--command-state-file" in subject, subject
    assert "not answering" not in msg
    seen = get("/alarms?state=open", "view")
    assert seen.status_code == 200 and "does not know --command-state-file" in seen.text, seen.text
    # the option's name only, never the value it was started with (a path in the server's data directory)
    assert "command-counter.json" not in problem + seen.text and str(app.windrow.dir) not in problem + seen.text
    # the connector is updated: it is started again by itself, the state says nothing more and the alarm clears
    update()
    _until(lambda: get().json()["running"], "the updated connector to answer", 60)
    assert get().json()["problem"] is None
    connector_alarms.evaluate(app)
    assert _connector_alarms(app) == []


def test_a_connector_that_then_exits_for_another_reason_is_no_longer_called_a_version_mismatch(older_connector, tmp_path):
    app, get, _ = older_connector
    _until(lambda: get().json()["problem"], "the state to say why the connector isn't running", 20)
    (tmp_path / "knows.json").write_text("not json")  # the stand-in now crashes (exit 1) before it reads its arguments
    _until(lambda: app.windrow.last_exit["code"] == 1 and get().json()["problem"] is None, "the old cause to go", 20)


def test_a_restart_forgets_why_the_last_start_failed_and_the_child_is_told_not_to_colour_its_output(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from baler.single.app import App

    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PYTHON_COLORS", "1")
    app = App(tmp_path / "baler", graph_in_memory=True)
    try:
        w = app.windrow
        w.fault = {"arguments": [], "ran_s": 0.4, "since": time.time()}
        w.restart()  # what saving the settings does
        assert w.fault is None
        monkeypatch.setattr(app, "mqtt", SimpleNamespace(port=1883))
        _, env = w.command({**connectors.DEFAULTS, "address": "127.0.0.1/8"})
        assert env["NO_COLOR"] == "1" and not {"FORCE_COLOR", "PYTHON_COLORS"} & set(env)
    finally:
        app.mqtt = None
        app.close()


def test_the_connectors_page_shows_why_a_connector_that_rejects_its_arguments_is_not_running(older_connector):
    """tests/e2e/single_ui_connector_fault.js."""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, get, _ = older_connector
    problem = _until(lambda: get().json()["problem"], "the state to say why the connector isn't running", 20)
    app.windrow.stop()  # the page reads the state again: keep it as it is
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_connector_fault.js"
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=300, check=False,
                       env={**os.environ, "BASE": get().url.rsplit("/connectors", 1)[0], "PASS": "correct-horse-9",
                            "SHOTS": os.environ.get("BALER_UI_SHOTS", "")})
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"Off: {problem}" in r.stdout and "starting" not in r.stdout, r.stdout


def test_only_an_option_the_connector_does_not_know_is_called_a_version_mismatch():
    argv = ["python", "-m", "windrow.api", "--port", "5555", "--site-id", "plant-7", "--state-file", "/data/w/c.json"]
    # what a real Windrow prints: 29 lines of usage, then the error (more than the log tail the page keeps)
    real = (Path(__file__).resolve().parent / "fixtures" / "windrow_argparse_refusal.txt").read_text().splitlines()
    assert len(real) == 30
    # an option this server didn't pass is not repeated (the connector's words never reach the alarm)
    found = connectors.start_fault(2, argv, real)
    assert found == {"arguments": []}
    assert "zz-unknown" not in connectors.fault_text(found) and "older or different" in connectors.fault_text(found)
    refusal = "api.py: error: unrecognized arguments: --state-file /data/w/c.json --site-id plant-7"
    found = connectors.start_fault(2, argv, [real[0], refusal])
    assert found["arguments"] == ["--state-file", "--site-id"]
    assert "/data" not in connectors.fault_text(found) and "plant-7" not in connectors.fault_text(found)
    # any other exit, or another refusal of the parser's (a value it won't take), is not a version mismatch
    assert connectors.start_fault(1, argv, [real[0], refusal]) is None
    assert connectors.start_fault(2, argv, [refusal]) is None
    assert connectors.start_fault(2, argv, [real[0], "api.py: error: argument --port: invalid int value: 'x'"]) is None


def test_a_start_fault_is_over_once_a_later_start_stays_up_though_it_never_answers(tmp_path, monkeypatch):
    from baler.single.app import App

    app = App(tmp_path / "baler", graph_in_memory=True)
    try:
        w = app.windrow
        w.fault = {"arguments": [], "ran_s": 0.4, "since": time.time() - 600}
        monkeypatch.setattr(w, "running", lambda: True)
        w.started_at = time.time() - connectors.QUICK_S + 2
        assert w.current() is not None  # just started: it may yet refuse again
        w.started_at = time.time() - connectors.QUICK_S - 1
        assert w.current() is None and w.fault is None
    finally:
        app.close()
