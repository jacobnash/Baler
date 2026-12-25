"""BACnet through Windrow run by single-node (baler.single.connectors): Baler starts
windrow.api as a child process when an admin turns BACnet on, on loopback, logged in to
Baler's own broker with a device account it made; the Connectors API reaches Windrow's
own API through Baler (reads for operators, changes for admins, never /write); a crashed
Windrow is started again.

The live part runs Windrow's mock BACnet device on 127.0.0.1 only (no traffic off the
box) and is skipped where Windrow isn't installed (BALER_WINDROW_PYTHON, default
/mnt/data/single-node/venv-windrow-work/bin/python)."""

from __future__ import annotations

import json
import os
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

WINDROW_PY = os.environ.get("BALER_WINDROW_PYTHON", "/mnt/data/single-node/venv-windrow-work/bin/python")
HAVE_WINDROW = Path(WINDROW_PY).exists() and subprocess.run(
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
    rows = requests.get(base + "/connectors/audit", headers=hdr("op@example.com")).json()["rows"]
    got = [(r["who"], r["action"], r["ok"], r["error"]) for r in rows]
    assert got[0] == ("op@example.com", "POST discover", False, "admins only"), got
    assert ("admin@example.com", "settings", False, "the request body isn't valid JSON") in got
    assert ("op@example.com", "settings", False, "admins only") in got
    assert ("admin@example.com", "settings", False, "pick the network interface Windrow speaks BACnet on first") in got
    refused = next(r for r in rows if r["who"] == "op@example.com" and r["action"] == "settings")
    assert refused["detail"] == {"enabled": True, "address": "127.0.0.1/8"}  # what was tried, too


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
        assert st["running"] and any("started Windrow" in line for line in st["log"])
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
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 13, r.stdout
    finally:
        dev.terminate()
        dev.wait(10)
