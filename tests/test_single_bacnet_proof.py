"""BACnet end to end through the Windrow that single-node runs (Part 3 of "BACnet as a
first-class part of single-node"), against Windrow's mock device on 127.0.0.1 only:

1. discovery finds the device;
2. its points trend with their names and units;
3. a COV point and a polled point both arrive, each at its own pace;
4. a controller alarm (intrinsic reporting) arrives and clears;
5. a schedule is read and its week edited, with its exceptions untouched;
6. a write lands at the chosen priority in the controller's own array, and expires;
7. the device going quiet is shown, and after it answers again the history has no gap
   beyond the outage.

Each step asserts on what Baler holds (its records, history, alarm list, audit), not on
Windrow's word for it. Skipped where Windrow isn't installed."""

from __future__ import annotations

import itertools
import json
import os
import signal
import socket
import subprocess
import time

import pytest
from test_single_connectors import HAVE_WINDROW, WINDROW_PY, _port, _until, node  # noqa: F401 - node is a fixture

requests = pytest.importorskip("requests")

SPEC = [{"object_type": "analogValue", "instance": 1, "object_name": "Zone Air Temp", "description": "zone temp",
         "units": "degreesFahrenheit", "initial_value": 71.0, "behavior": "sensor"},
        {"object_type": "analogValue", "instance": 2, "object_name": "Zone Temp Setpoint", "description": "setpoint",
         "units": "degreesFahrenheit", "initial_value": 72.0, "behavior": "fixed"},
        {"object_type": "analogValue", "instance": 3, "object_name": "Return Air Temp", "description": "return air",
         "units": "degreesFahrenheit", "initial_value": 74.0, "behavior": "sensor"},
        {"object_type": "binaryValue", "instance": 1, "object_name": "Occupied", "description": "the schedule's output",
         "units": None, "initial_value": "inactive", "behavior": "fixed"}]
PREFIX = "fbf/site-a/ahu-1"
ZAT, SP, RAT = (f"urn:point:{PREFIX}/{x}" for x in ("Zone_Air_Temp", "Zone_Temp_Setpoint", "Return_Air_Temp"))
EQUIP = f"urn:equip:{PREFIX}"
POLL = 2  # the polled point's interval, s


def _ref(uri):
    from baler import haystack_api as ha

    return "@" + ha.uri_to_ref(uri)


def _times(app, uri, since=0.0) -> list[float]:
    """The point's sample times (s) in Baler's history."""
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT h.ts FROM hot h JOIN points p ON p.id = h.p WHERE p.uri = ? ORDER BY h.ts",
                            (uri,)).fetchall()
    return [t / 1000 if t > 1e11 else t for (t,) in rows if (t / 1000 if t > 1e11 else t) >= since]


@pytest.mark.skipif(not HAVE_WINDROW, reason="Windrow isn't installed here")
def test_bacnet_proof_through_windrow_run_by_single_node(node, tmp_path, monkeypatch):  # noqa: F811
    from baler.single import connectors

    app, base, hdr = node
    monkeypatch.setattr(connectors, "WHOIS_GAP", 0)  # the device takes a moment to start: discovery is retried
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    dev_port = _port(socket.SOCK_DGRAM)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "WINDROW_"))}

    def start_device():
        return subprocess.Popen([WINDROW_PY, "-m", "windrow.mock_device", "--address", f"127.0.0.1/8:{dev_port}",
                                 "--instance", "3456", "--site-spec", str(tmp_path / "spec.json"), "--schedules",
                                 "--intrinsic-reporting"], cwd=tmp_path, env=env,
                                stdout=open(tmp_path / "device.log", "a"), stderr=subprocess.STDOUT)
    dev = start_device()
    get = lambda path, email="admin@example.com", **params: requests.get(base + path, headers=hdr(email), params=params)
    api = lambda m, path, body=None: requests.request(m, f"{base}/connectors/bacnet/api/{path}", headers=hdr(),
                                                      json=body, timeout=130)

    def rec(uri):
        rows = requests.get(base + "/api/read", headers={**hdr(), "Accept": "application/json"},
                            params={"filter": f"id=={_ref(uri)}"}).json().get("rows", [])
        return rows[0] if rows else None

    def why():
        return f"\nwindrow: {chr(10).join(app.windrow.log)[-3000:]}\ndevice: {(tmp_path / 'device.log').read_text()[-1500:]}"

    try:
        r = requests.post(base + "/connectors/bacnet", headers=hdr(), json={
            "enabled": True, "address": f"127.0.0.1/8:{_port(socket.SOCK_DGRAM)}", "site": "site-a"})
        assert r.status_code == 200, r.text
        _until(lambda: api("GET", "status").status_code == 200, "Windrow answering through Baler")

        # 1. discovery
        found = _until(lambda: api("POST", "discover", {"address": f"127.0.0.1:{dev_port}", "timeout": 3}).json(),
                       "the device answering Who-Is", 60)
        assert [d["device_instance"] for d in found] == [3456], found
        learned = {p["dis"]: p for p in api("POST", "learn", {"device_address": found[0]["address"],
                                                              "device_instance": 3456}).json()}
        assert {"Zone Air Temp", "Zone Temp Setpoint", "Return Air Temp"} <= set(learned), learned.keys()
        pick = lambda name, **extra: {**{k: learned[name][k] for k in ("object_identifier", "label", "dis", "units")}, **extra}
        # receiving the controller's alarms changes the controller: it follows the command switch (#492)
        assert requests.post(base + "/writes/sites", headers=hdr(), json={
            "site": "site-a", "enabled": True, "reason": "proof"}).status_code == 200
        r = api("POST", "connections", {
            "reason": "proof: alarms", "device_address": found[0]["address"], "device_instance": 3456, "topic_prefix": PREFIX,
            "poll_interval": 30, "forward_alarms": True, "points": [
                pick("Zone Air Temp", subscribe_cov=True), pick("Zone Temp Setpoint", poll_interval=POLL),
                pick("Return Air Temp", poll_interval=POLL)]})
        assert r.status_code in (200, 201), r.text
        conn_id = r.json()["id"]

        # 2. names and units
        _until(lambda: all((rec(u) or {}).get("curVal") is not None for u in (ZAT, SP, RAT)), "all three readings", 60)
        for uri, name in ((ZAT, "Zone Air Temp"), (SP, "Zone Temp Setpoint"), (RAT, "Return Air Temp")):
            r0 = rec(uri)
            assert r0["dis"] == name and r0["unit"] == "°F" and r0["curVal"]["unit"] == "°F", r0
            assert r0["equipRef"]["val"] == EQUIP.replace("/", "~2F"), r0

        # 3. COV and polling: the COV point follows the device's changes (every 5 s) although its fallback
        # poll is 300 s, and the polled point arrives every POLL s. Waits on the samples arriving, with a
        # deadline far inside 300 s, rather than counting what a fixed 20 s held: on a loaded machine (the
        # full suite in parallel) the same behaviour is slower, not different (it failed that way twice).
        t0 = time.time()
        def at_least(uri, n):
            got = _times(app, uri, t0)
            return got if len(got) >= n else None
        cov = _until(lambda: at_least(ZAT, 3), "3 COV samples", 90)
        polled = _until(lambda: at_least(RAT, 8), "8 polled samples", 90)
        cov_s = cov[2] - t0
        spacing = sorted(b - a for a, b in itertools.pairwise(polled))[len(polled) // 2 - 1]
        m = {"cov_3_samples_s": round(cov_s, 1), "polled_median_spacing_s": round(spacing, 2)}
        assert cov_s < 120, f"COV samples: {cov}" + why()  # the 300 s fallback poll couldn't have given these
        assert spacing <= 2 * POLL, f"polled samples: {polled}" + why()
        conns = api("GET", "connections").json()
        assert next(c for c in conns if c["id"] == conn_id)["poll_status"]["state"] == "ok"

        # 6. (with 4) a write at level 8 for 15 s: the controller's array holds it at 8; 90 °F is past the
        # setpoint's high limit (82), so the controller raises an alarm, which clears when the write expires
        _until(lambda: (rec(SP) or {}).get("writable"), "the setpoint marked writable")
        write_at = time.time()
        r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 90, "level": 8,
                                                                 "minutes": 0.25, "reason": "proof: alarm"})
        assert r.status_code == 200, r.text + why()
        out = r.json()
        assert out["present_value"] == 90 and out["level"] == 8, out
        _until(lambda: (app.writes.controller(SP) or {}).get("active") == 8, "the controller's array showing level 8")
        assert (app.writes.controller(SP) or {})["levels"].get(8) == 90, app.writes.controller(SP)

        def alarm():
            with app.pool.connection() as conn:
                return conn.execute("SELECT message, opened_at, cleared_at FROM alarms WHERE rule_id = 'bacnet:alarm' "
                                    "AND point_uri = ?", (SP,)).fetchall()
        try:
            opened = _until(lambda: alarm() or None, "the controller's alarm in Baler's list", 30)
        except AssertionError:
            raise AssertionError("no alarm" + why() + f"\nmqtt {app.mqtt.stats}") from None
        assert len(opened) == 1 and opened[0][2] is None, opened
        m["alarm_opened_after_s"] = round(opened[0][1] - write_at, 1)
        listed = get("/alarms", "viewer@example.com").json()
        listed = listed.get("alarms", listed) if isinstance(listed, dict) else listed
        assert any(a.get("rule_id") == "bacnet:alarm" for a in listed), listed

        time.sleep(max(0.0, out["expires_at"] - time.time()) + 0.5)
        assert app.writes.sweep()["relinquished"] == 1  # the real clock, not a faked one
        _until(lambda: (rec(SP) or {}).get("curVal", {}).get("val") == 72.0, "the setpoint back at 72")
        _until(lambda: (app.writes.controller(SP) or {}).get("active") is None, "level 8 gone from the array")
        _until(lambda: alarm()[0][2] is not None, "the alarm cleared", 30)
        m["alarm_cleared_after_expiry_s"] = round(alarm()[0][2] - out["expires_at"], 1)
        audit = get("/writes/audit", point=_ref(SP)).json()
        assert [(a["action"], a["ok"]) for a in audit][:2] == [("expire", True), ("write", True)], audit

        # 5. the schedule: read, change Saturday, and the exceptions are what they were
        got = get("/schedules", equip=_ref(EQUIP))
        assert got.status_code == 200, got.text
        sched = next(s for s in got.json()["schedules"] if s["object"] == "schedule,1")
        exceptions, weekly = sched["exceptions"], sched["weekly"]
        assert len(exceptions) == 2 and weekly["monday"], sched  # the mock's holidays and half day
        weekly["saturday"] = [{"time": "09:00:00", "value": "active"}, {"time": "13:00:00", "value": "inactive"}]
        r = requests.post(base + "/schedules", headers=hdr(), json={"equip": _ref(EQUIP), "object": "schedule,1",
                                                                    "weekly": weekly, "reason": "proof"})
        assert r.status_code == 200, r.text
        now = next(s for s in get("/schedules", equip=_ref(EQUIP)).json()["schedules"] if s["object"] == "schedule,1")
        assert now["weekly"]["saturday"] == weekly["saturday"] and now["exceptions"] == exceptions, now

        # 7. the device stops answering for ~20 s: shown as an error, then ok again, and the polled
        # point's history has no gap beyond the outage
        before = _times(app, RAT)
        dev.send_signal(signal.SIGSTOP)
        down_at = time.time()

        def state():
            c = next(c for c in api("GET", "connections").json() if c["id"] == conn_id)
            return c["poll_status"]

        def failing():
            s = state()
            return s if s["state"] in ("error", "partial") else None
        shown = _until(failing, "the outage shown on the connection", 40)
        assert shown["last_error"] == "the device didn't answer in time" and shown["failing_count"] >= 1, shown
        m["outage_shown_after_s"] = round(time.time() - down_at, 1)
        time.sleep(max(0.0, 20 - (time.time() - down_at)))
        dev.send_signal(signal.SIGCONT)
        up_at = time.time()
        _until(lambda: state()["state"] == "ok", "the connection ok again", 60)
        time.sleep(10)
        after = _times(app, RAT, before[-1] if before else 0)
        assert after and after[0] >= down_at - POLL - 1, (before[-3:], after[:3])
        gaps = [(a, b) for a, b in itertools.pairwise(after) if b - a > 3 * POLL + 6]  # a slow poll under load isn't a gap
        # the one gap allowed spans the outage (plus a poll's timeout either side)
        assert len(gaps) <= 1, gaps
        if gaps:
            a, b = gaps[0]
            assert a <= up_at and b >= down_at and b - a <= (up_at - down_at) + 3 * POLL + 10, (gaps, down_at, up_at)
        assert after[-1] > up_at + 5, "readings resumed after the outage"
        m |= {"outage_s": round(up_at - down_at, 1), "gap_s": round(gaps[0][1] - gaps[0][0], 1) if gaps else 0,
              "largest_other_gap_s": round(max((b - a for a, b in itertools.pairwise(after) if (a, b) not in gaps), default=0), 1)}

        # 8. the controller restarts, forgetting its alarm recipients: once it answers again Windrow registers
        # again (not within the hour), and the next alarm still arrives
        dev.terminate()
        dev.wait(10)
        _until(failing, "the restart shown on the connection", 40)
        dev = start_device()
        _until(lambda: state()["state"] == "ok", "the connection ok after the restart", 60)
        _until(lambda: sum("checking it still sends us its alarms" in line for line in app.windrow.log) >= 1,
               "Windrow re-checking the alarm registration", 30)
        r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 90, "level": 8, "minutes": 5,
                                                                 "reason": "proof: alarm after a restart", "confirm": True})
        assert r.status_code == 200, r.text + why()
        _until(lambda: len(alarm()) == 2 and alarm()[1][2] is None, "the alarm after the restart", 30)
        r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "action": "relinquish", "level": 8,
                                                                 "reason": "proof: done"})
        assert r.status_code == 200, r.text
        _until(lambda: alarm()[1][2] is not None, "that alarm cleared by the relinquish", 30)

        # 9. commands off: the driver also takes itself off the controller's alarm lists, and it is in the audit
        r = requests.post(base + "/writes/sites", headers=hdr(), json={"site": "site-a", "enabled": False, "reason": "proof: over"})
        assert r.status_code == 200 and r.json()["alarms_pending"] is False, r.text + why()
        assert next(c for c in api("GET", "connections").json() if c["id"] == conn_id)["forward_alarms"] is False
        off = get("/writes/audit", point=_ref(EQUIP)).json()[0]
        assert (off["action"], off["value"], off["ok"]) == ("receive alarms", "off", True), off
        r = api("PATCH", f"connections/{conn_id}", {"forward_alarms": True, "reason": "proof"})
        assert r.status_code == 403, r.text
        print("measured:", json.dumps(m))
    finally:
        dev.send_signal(signal.SIGCONT)
        dev.terminate()
        dev.wait(10)
