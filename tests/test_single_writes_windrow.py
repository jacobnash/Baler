"""Point writes and schedules end to end with the real Windrow: Windrow's mock BACnet
device (bacpypes3, loopback UDP), windrow.api with its command channel on, connected to
single-node's embedded broker as a device account, and single-node Baler. Baler creates
the connection over the command channel, ingests what Windrow publishes, overrides the
setpoint for a while and relinquishes it, then changes the occupancy schedule and puts
it back. Skipped where Windrow isn't installed (WINDROW_PYTHON: a python with Windrow,
bacpypes3 pinned and its renamed names fixed, branch baler-single-node; the release before
that needs start-up shims; skipped when unset)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

WINDROW_PY = os.environ.get("WINDROW_PYTHON", "")
if not WINDROW_PY or not Path(WINDROW_PY).is_file() or subprocess.run([WINDROW_PY, "-c", "import windrow, bacpypes3"],
                                                   capture_output=True, check=False).returncode != 0:
    pytest.skip("Windrow isn't installed here", allow_module_level=True)

PREFIX = "fbf/site-a/ahu-1"
EQUIP, SP = f"urn:equip:{PREFIX}", f"urn:point:{PREFIX}/zone-sp"
SPEC = [{"object_type": "analogValue", "instance": 2, "object_name": "zone-sp", "description": "zone setpoint",
         "units": "degreesFahrenheit", "initial_value": 72.0, "behavior": "fixed"},
        {"object_type": "binaryValue", "instance": 1, "object_name": "occ", "description": "occupied",
         "units": None, "initial_value": "inactive", "behavior": "fixed"}]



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


@pytest.fixture()  # per test: under xdist, other modules' tests run between these and reset the broker's app
def live(tmp_path_factory):
    from baler import ingest
    from baler.single import mqtt as sm
    from baler.single.app import App, make_server

    tmp = tmp_path_factory.mktemp("windrow")
    ingest._known_points.clear()
    app = App(tmp / "baler", graph_in_memory=True)
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.writes.set_site("site-a", {"who": "admin@example.com", "key": "user:test"}, "end-to-end test", enabled=True)
    app.accounts.create_user("windrow@site-a", "correct-horse-9", "device")
    key = app.command_keys.issue("site-a", "w1", None)  # Windrow verifies every command with it
    app.mqtt_anonymous = False
    app.mqtt = sm.Bridge(app, "127.0.0.1", _port(), "fbf/#")
    app.mqtt.start()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    (tmp / "spec.json").write_text(json.dumps(SPEC))
    dev_port = _port(socket.SOCK_DGRAM)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "WINDROW_"))}
    procs = [subprocess.Popen([WINDROW_PY, "-m", "windrow.mock_device", "--address", f"127.0.0.1/8:{dev_port}",
                               "--instance", "3456", "--site-spec", str(tmp / "spec.json"), "--schedules"],
                              cwd=tmp, env=env, stdout=open(tmp / "device.out", "w"), stderr=subprocess.STDOUT)]  # noqa: SIM115 - the child owns it
    procs.append(subprocess.Popen(
        [WINDROW_PY, "-m", "windrow.api", "--address", f"127.0.0.1/8:{_port(socket.SOCK_DGRAM)}", "--instance", "999",
         "--host", "127.0.0.1", "--port", str(_port()), "--mqtt-host", "127.0.0.1", "--mqtt-port", str(app.mqtt.port),
         "--mqtt-username", "windrow@site-a", "--mqtt-password", "correct-horse-9", "--site-id", "site-a",
         "--instance-id", "w1", "--state-file", str(tmp / "conns.json"), "--modbus-state-file", str(tmp / "modbus.json"),
         "--devices-state-file", str(tmp / "devices.json"), "--announce-state-file", str(tmp / "announce.json"),
         "--bacnet-discovery-interval", "0"],  # the command counter: windrow-command-counter.json in its cwd
        cwd=tmp, env={**env, "WINDROW_COMMAND_KEY": key, "PYTHONUNBUFFERED": "1"}, stdout=open(tmp / "windrow.log", "w"), stderr=subprocess.STDOUT))  # noqa: SIM115

    def hdr():
        tok = requests.post(base + "/auth/login", json={"email": "op@example.com", "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    try:
        cmd = app.writes.commander
        _until(lambda: ("site-a", "w1") in cmd.statuses(), "Windrow's status heartbeat")
        cmd.command("site-a", "w1", "create_connection", {
            "device_address": f"127.0.0.1:{dev_port}", "device_instance": 3456, "topic_prefix": PREFIX, "poll_interval": 1,
            "priority_interval": 5,  # batched reads (ReadPropertyMultiple), the default, priority arrays included
            "points": [{"object_identifier": "analog-value,2", "label": "zone-sp"},
                       {"object_identifier": "binary-value,1", "label": "occ"}]}, timeout=30)
        yield app, base, hdr, tmp
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(10)
        srv.shutdown()
        app.mqtt.stop()
        app.close()


def _rec(app, uri):
    import openhay as oh

    from baler import haystack_api as ha

    got = app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))])
    return got[0] if got and got[0] is not None else None


def _cur(app):
    r = _rec(app, SP) or {}
    v = r.get("curVal")
    return getattr(v, "val", v)


def _ref(uri):
    from baler import haystack_api as ha

    return "@" + ha.uri_to_ref(uri)


def test_a_setpoint_override_reaches_the_controller_and_is_relinquished(live):
    app, base, hdr, tmp = live
    _until(lambda: (_rec(app, EQUIP) or {}).get("windrowSite") == "site-a" and "writable" in (_rec(app, SP) or {}),
           "Windrow's equip and point tags in Baler")
    _until(lambda: _cur(app) == 72.0, "the setpoint's reading (72)")
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 65, "level": 8, "minutes": 10,
                                                             "reason": "end to end"})
    assert r.status_code == 200, r.text + (tmp / "windrow.log").read_text()[-2000:]
    out = r.json()
    assert out["present_value"] == 65  # read back from the controller after the WriteProperty
    _until(lambda: _cur(app) == 65.0, "the overridden reading (65)")
    # the controller's own array, as Windrow reports it: Baler's level 8 is what commands it now
    _until(lambda: (app.writes.controller(SP) or {}).get("active") == 8, "the controller's array showing level 8")
    assert app.writes.sweep(now=out["expires_at"] + 1)["relinquished"] == 1
    try:
        _until(lambda: _cur(app) == 72.0, "the reading back at 72 after the relinquish")
    except AssertionError:
        with app.pool.connection() as conn:
            seen = conn.execute("SELECT * FROM points WHERE uri = ?", (SP,)).fetchall()
        raise AssertionError(f"DIAG {seen}; controller {app.writes.controller(SP)}; stats {app.mqtt.stats}; "
                             f"audit {app.writes.levels(SP)}; windrow: {(tmp / 'windrow.log').read_text()[-1500:]}") from None
    audit = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()
    assert [(a["action"], a["ok"]) for a in audit] == [("expire", True), ("write", True)]
    assert audit[0]["result"]["present_value"] == 72


def test_windrow_runs_only_what_baler_signed(live):
    """Item 8a, part 7: the broker's ACL alone doesn't keep a point write out (amqtt has sent a last will it
    never checked). With the site's own device account - rights the ACL grants - a last will planted on the
    command topic, an unsigned command, a replay of Baler's own signed command, a stale one and one signed with
    another site's key are each refused by Windrow and write nothing; Baler's signed write works."""
    import base64

    import paho.mqtt.client as mqtt

    from baler import command_sign

    app, base, hdr, tmp = live
    _until(lambda: "writable" in (_rec(app, SP) or {}) and _cur(app) == 72.0, "the setpoint at 72")
    port, results, captured = app.mqtt.port, [], []

    def on_message(c, u, msg):
        (results if msg.topic.endswith("/result") else captured).append(json.loads(msg.payload))

    ready = threading.Event()
    obs = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="observer", clean_session=True)
    obs.username_pw_set("windrow@site-a", "correct-horse-9")
    obs.on_connect = lambda c, u, f, rc, p: c.subscribe([("cmd/site-a/w1/result", 1), ("cmd/site-a/w1/point-write", 1)])
    obs.on_subscribe = lambda *a: ready.set()
    obs.on_message = on_message
    obs.connect("127.0.0.1", port)
    obs.loop_start()
    assert ready.wait(10)

    def outcome(request_id, what):
        return _until(lambda: next((r for r in results if r.get("request_id") == request_id), None), what, timeout=15)

    def write(value, request_id):
        return {"action": "point_write", "topic": SP[len("urn:point:"):], "value": value, "priority": 8,
                "request_id": request_id, "expires_at": time.time() + 60}

    try:
        # a last will on the command topic, left by dropping the connection
        planted = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="planter", clean_session=True)
        planted.username_pw_set("windrow@site-a", "correct-horse-9")
        planted.will_set("cmd/site-a/w1/point-write", json.dumps(write(50, "will-1")), qos=1)
        up = threading.Event()
        planted.on_connect = lambda *a: up.set()
        planted.connect("127.0.0.1", port)
        planted.loop_start()
        assert up.wait(10)
        planted.socket().close()  # dropped, not disconnected: the broker sends the will
        assert outcome("will-1", "Windrow's answer to the planted will").get("refused") == "unsigned", results
        planted.loop_stop()
        # an unsigned command, published with the device account's own ACL rights
        obs.publish("cmd/site-a/w1/point-write", json.dumps(write(50, "unsigned-1")), qos=1).wait_for_publish(10)
        assert outcome("unsigned-1", "the answer to an unsigned command").get("refused") == "unsigned", results
        # Baler's own signed write works
        r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 65, "level": 8,
                                                                 "minutes": 10, "reason": "signed"})
        assert r.status_code == 200, r.text + (tmp / "windrow.log").read_text()[-2000:]
        assert r.json()["present_value"] == 65
        signed = _until(lambda: next((c for c in captured if c.get("value") == 65 and "sig" in c), None),
                        "Baler's signed command, as the device account sees it")
        # ... once: the same message again is a replay
        obs.publish("cmd/site-a/w1/point-write", json.dumps({**signed}), qos=1).wait_for_publish(10)
        _until(lambda: [x for x in results if x.get("request_id") == signed["request_id"] and x.get("refused")],
               "the answer to the replay")
        assert [x.get("refused") for x in results if x.get("request_id") == signed["request_id"]] == [None, "replayed"]
        with app.pool.connection() as conn:
            kid, raw = conn.execute("SELECT kid, key FROM command_keys WHERE site = 'site-a' AND instance = 'w1' "
                                    "AND revoked_at IS NULL").fetchone()
        key = base64.b64decode(raw)
        topic = "cmd/site-a/w1/point-write"
        stale = command_sign.sign(key, kid, 10_000, int((time.time() - 600) * 1000), topic, "site-a", "w1",
                                  write(50, "stale-1"))
        obs.publish(topic, json.dumps(stale), qos=1).wait_for_publish(10)
        assert outcome("stale-1", "the answer to a stale command").get("refused") == "stale", results
        other_kid, other = command_sign.decode_key(app.command_keys.issue("site-b", "w1", None))
        foreign = command_sign.sign(other, other_kid, 10_001, int(time.time() * 1000), topic, "site-a", "w1",
                                    write(50, "other-1"))
        obs.publish(topic, json.dumps(foreign), qos=1).wait_for_publish(10)
        assert outcome("other-1", "the answer to another site's key").get("refused") == "bad_mac", results
        time.sleep(2)  # time for a refused command to have acted, had it been run
        end = time.time() + 30  # the controller's own state arrives with a poll: wait for it, not for a fixed time
        while not app.writes.controller(SP) and time.time() < end:
            time.sleep(0.2)
        assert _cur(app) == 65.0 and (app.writes.controller(SP) or {}).get("active") == 8
        assert not [x for x in results if x.get("ok") and x.get("request_id") != signed["request_id"]], results
        log = (tmp / "windrow.log").read_text()
        assert "command refused (unsigned)" in log and "command refused (replayed)" in log
        assert raw not in log and base64.urlsafe_b64encode(key).decode().rstrip("=") not in log
    finally:
        obs.loop_stop()
        obs.disconnect()


def test_a_new_relinquish_default_reaches_the_controller_and_the_reading_follows(live):
    """QA R2: with no level held, setting the default to 73 then 72 left the reading at its old
    value. The write landed (the controller's relinquish-default held it); the simulated controller
    didn't apply it, as a real one does when every level is empty. Fixed in Windrow's mock (clone a4d4559)."""
    app, base, _hdr, tmp = live
    _until(lambda: "writable" in (_rec(app, SP) or {}) and _cur(app) == 72.0, "the setpoint at 72, no level held")
    _until(lambda: (app.writes.controller(SP) or {}).get("active") is None, "the controller holding no level")
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()["token"]
    for value, before in ((73, 72.0), (72, 73.0)):  # a default is an admin's
        r = requests.post(base + "/writes/default", headers={"Authorization": f"Bearer {tok}"}, json={
            "point": _ref(SP), "value": value, "reason": "new default for the zone", "confirm": True})
        assert r.status_code == 200, r.text + (tmp / "windrow.log").read_text()[-2000:]
        out = r.json()
        assert (out["previous"], out["present_value"]) == (before, value), out  # the controller's own answers
        _until(lambda v=value: _cur(app) == float(v), f"the reading at the new default ({value})")


def test_the_occupancy_schedule_is_changed_on_the_controller_and_put_back(live):
    app, base, hdr, _ = live
    _until(lambda: _rec(app, EQUIP), "the equipment")
    got = requests.get(base + "/schedules", headers=hdr(), params={"equip": _ref(EQUIP)})
    assert got.status_code == 200, got.text
    sched = next(s for s in got.json()["schedules"] if s["object"] == "schedule,1")
    before = sched["weekly"]
    assert before["monday"], before  # the mock's weekdays 07:00-18:00
    late = copy.deepcopy(before)
    late["saturday"] = [{"time": "09:00:00", "value": "active"}, {"time": "13:00:00", "value": "inactive"}]
    r = requests.post(base + "/schedules", headers=hdr(), json={"equip": _ref(EQUIP), "object": "schedule,1", "weekly": late,
                                                                "minutes": 60, "reason": "Saturday open house"})
    assert r.status_code == 200, r.text
    w = r.json()
    assert w["held"]["weekly"]["saturday"] == late["saturday"]  # what the controller holds, read back
    assert app.writes.sweep(now=w["revert_at"] + 1)["reverted"] == 1
    now = requests.get(base + "/schedules", headers=hdr(), params={"equip": _ref(EQUIP)}).json()
    assert next(s for s in now["schedules"] if s["object"] == "schedule,1")["weekly"] == before
    assert now["writes"][0]["state"] == "reverted"


def _playwright() -> bool:
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_commands_and_schedules_in_a_browser(live):
    """tests/e2e/single_ui_writes.js: write and relinquish a setpoint, change and put back a schedule,
    and a viewer's read-only view of both."""
    app, base, hdr, _ = live
    if not app.accounts.get_user_by_email("viewer@example.com"):
        app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    app.writes.set_site("site-a", {"who": "admin@example.com", "key": "user:test"}, "the browser turns it on", enabled=False)
    _until(lambda: _rec(app, SP) and "writable" in _rec(app, SP), "the setpoint in Baler")
    # the connector's equipment is on two of the customer's sites: its switch affects both (#493)
    from baler import record_edit

    for key, dis, tz in (("harbor", "Harbor Point Tower", "Los_Angeles"), ("pier", "Pier 9", "New_York")):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": dis, "tags": {"tz": tz}})
    record_edit.create_record(app.store, "equip", "urn:equip:fbf/site-a/ahu-2", {"dis": "AHU-2", "tags": {
        "windrowSite": "site-a", "windrowInstance": "w1"}}, "urn:site:test/pier")
    r = requests.post(base + "/connectors/map", headers=hdr(), json={"equip": _ref(EQUIP), "site": "@urn:site:test/harbor"})
    assert r.status_code == 200, r.text
    # something other than Baler holds level 14 (a panel, another system): straight to Windrow, not through Baler
    app.writes.commander.point_write("site-a", "w1", SP[len("urn:point:"):], 72, 14)
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_writes.js"
    env = {**os.environ, "BASE": base, "PASS": "correct-horse-9", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
    r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 33, r.stdout
