"""Point writes and schedules through Windrow's command channel (baler.single.writes),
against a stand-in Windrow on the embedded broker that answers as docs/command-channel.md
says the real one does: a timed override is commanded, read back, audited and relinquished
when its time is up; a schedule written for a while is put back, unless someone changed
it meanwhile; refusals are audited too; one site's credentials can't command another."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import socket
import threading
import time

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")
import paho.mqtt.client as mqtt

from baler.single import mqtt as sm

EQUIP = "urn:equip:fbf/site-a/ahu-1"
SP = "urn:point:fbf/site-a/ahu-1/zone-sp"
DAT = "urn:point:fbf/site-a/ahu-1/dat"
LIMITED = "urn:point:fbf/site-a/ahu-1/sat-sp"
FAN = "urn:point:fbf/site-a/ahu-1/fan-cmd"
MODE = "urn:point:fbf/site-a/ahu-1/mode"
EXTRA = [(LIMITED, "AHU-1 Supply Air Setpoint", {"kind": "Number", "unit": "°F", "minVal": 50, "maxVal": 65}),
         (FAN, "AHU-1 Fan Command", {"kind": "Bool"}),
         (MODE, "AHU-1 Mode", {"kind": "Str", "enum": "off,heat,cool"})] + [
    (f"urn:point:fbf/site-a/ahu-1/vav-{i}-sp", f"VAV-{i} Setpoint", {"kind": "Number"}) for i in range(1, 5)]
WEEK = {d: [{"time": "07:00:00", "value": "active"}, {"time": "18:00:00", "value": "inactive"}]
        for d in ("monday", "tuesday", "wednesday", "thursday", "friday")} | {"saturday": [], "sunday": []}


def _port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeWindrow:
    """Windrow's command channel for one instance: point_write keeps a 16-level array per
    topic and answers with the value read back; schedules are held as Windrow reads them."""

    def __init__(self, port, site="site-a", inst="w1", user="windrow@site-a"):
        self.site, self.inst = site, inst
        self.arrays: dict[str, dict[int, object]] = {}
        self.default = 72.0
        self.schedule = {"object": "schedule,1", "name": "occupancy", "weekly": copy.deepcopy(WEEK), "exceptions": [],
                         "default": "inactive", "effective_period": None}
        self.refuse = None  # an error to answer every command with
        self.seen: list[dict] = []
        self.topics: list[str] = []  # where each of `seen` arrived
        self.key = None  # the command key Baler signs this instance's commands with (set by `bare`)
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"windrow-{site}-{inst}")
        self.c.username_pw_set(user, "correct-horse-9")
        ready = threading.Event()
        self.c.on_connect = lambda c, u, f, rc, p: c.subscribe(f"cmd/{site}/{inst}/#", qos=1)
        self.c.on_subscribe = lambda *a: ready.set()
        self.c.on_message = self._on
        self.loop = sm.ClientLoop(self.c).connect("127.0.0.1", port)  # not loop_start: select() stops at fd 1024
        assert ready.wait(10)

    def present(self, topic):
        arr = self.arrays.get(topic) or {}
        return arr[min(arr)] if arr else self.default

    def _on(self, client, userdata, msg):
        if msg.topic.endswith(("/result", "/status")):
            return
        cmd = json.loads(msg.payload)
        self.seen.append(cmd)
        self.topics.append(msg.topic)
        out = {"action": cmd["action"], "request_id": cmd.get("request_id")}
        try:
            if self.refuse:
                raise RuntimeError(self.refuse)
            if cmd.get("expires_at") and cmd["expires_at"] < time.time():
                raise RuntimeError("command expired")
            out |= {"ok": True, "result": self._do(cmd)}
        except RuntimeError as exc:
            out |= {"ok": False, "error": str(exc)}
        client.publish(f"cmd/{self.site}/{self.inst}/result", json.dumps(out), qos=1)

    def _do(self, cmd):
        a = cmd["action"]
        if a == "point_write":
            v = cmd["value"]
            if isinstance(v, float) and not math.isfinite(v):
                raise RuntimeError("can't write it to an analog point: only a finite number")
            if cmd["priority"] == 17:  # the relinquish default, read before it's written (as Windrow does)
                previous, self.default = self.default, v
                return {"topic": cmd["topic"], "priority": 17, "value": v, "present_value": self.present(cmd["topic"]),
                        "previous_default": previous}
            arr = self.arrays.setdefault(cmd["topic"], {})
            if cmd["value"] is None:
                arr.pop(cmd["priority"], None)
            else:
                arr[cmd["priority"]] = cmd["value"]
            return {"topic": cmd["topic"], "priority": cmd["priority"], "value": cmd["value"],
                    "present_value": self.present(cmd["topic"])}
        if a == "list_connections":
            return [{"id": "c1", "topic_prefix": "fbf/site-a/ahu-1", "device_instance": 3456}]
        if a == "connection_schedules":
            assert cmd["id"] == "c1"
            return {"schedules": [copy.deepcopy(self.schedule)], "calendars": []}
        if a == "write_schedule":
            for k in ("weekly", "exceptions", "default", "effective_period"):
                if k in cmd:
                    self.schedule[k] = copy.deepcopy(cmd[k])
            return copy.deepcopy(self.schedule)
        raise RuntimeError(f"unknown action {a}")

    def close(self):
        self.loop.stop()


@pytest.fixture()
def bare(tmp_path):
    """A new install: commands off for every site."""
    from baler import ingest, record_edit
    from baler.single.app import App, make_server

    ingest._known_points.clear()
    app = App(tmp_path, graph_in_memory=True)
    for email, role in (("op@example.com", "operator"), ("viewer@example.com", "viewer"), ("admin@example.com", "admin")):
        app.accounts.create_user(email, "correct-horse-9", role)
    app.accounts.create_user("windrow@site-a", "correct-horse-9", "device")
    app.accounts.create_user("windrow@site-b", "correct-horse-9", "device")
    app.mqtt_anonymous = False
    app.mqtt = sm.Bridge(app, "127.0.0.1", _port(), "fbf/#")
    app.mqtt.start()
    # what Windrow's equip/tags and point tags make: the route on the equipment, `writable` on the setpoint
    record_edit.create_record(app.store, "equip", EQUIP, {"dis": "AHU-1", "tags": {
        "ahu": True, "windrowSite": "site-a", "windrowInstance": "w1"}})
    record_edit.create_record(app.store, "point", SP, {"dis": "AHU-1 Zone Setpoint", "tags": {
        "writable": True, "sp": True, "kind": "Number", "unit": "°F"}}, EQUIP)
    record_edit.create_record(app.store, "point", DAT, {"dis": "AHU-1 Discharge Air Temp", "tags": {
        "sensor": True, "kind": "Number"}}, EQUIP)
    for uri, dis, tags in EXTRA:
        record_edit.create_record(app.store, "point", uri, {"dis": dis, "tags": {"writable": True, **tags}}, EQUIP)
    win = FakeWindrow(app.mqtt.port)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(email="op@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    # Baler signs every command (baler.command_sign): a key for the instance, as an admin issues it
    got = requests.post(base + "/writes/keys", headers=hdr("admin@example.com"), json={"site": "site-a", "instance": "w1"})
    win.key = got.json().get("key") if got.status_code == 201 else None
    yield app, base, hdr, win
    win.close()
    srv.shutdown()
    app.mqtt.stop()
    app.close()


@pytest.fixture()
def site(bare):
    """Commands turned on for site-a, by an admin, as the UI does it."""
    _app, base, hdr, _win = bare
    r = requests.post(base + "/writes/sites", headers=hdr("admin@example.com"),
                      json={"site": "site-a", "enabled": True, "reason": "commissioning done"})
    assert r.status_code == 200 and r.json()["enabled"] is True, r.text
    return bare


def _ref(uri):
    from baler import haystack_api as ha

    return "@" + ha.uri_to_ref(uri)


def test_a_timed_override_is_commanded_audited_and_relinquished_when_its_time_is_up(site):
    app, base, hdr, win = site
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 68, "level": 8, "minutes": 30,
                                                             "reason": "tenant too warm"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["present_value"] == 68 and win.arrays["fbf/site-a/ahu-1/zone-sp"] == {8: 68}
    assert 29 * 60 < out["expires_at"] - time.time() <= 30 * 60
    cmd = win.seen[-1]
    assert cmd["action"] == "point_write" and cmd["topic"] == "fbf/site-a/ahu-1/zone-sp" and cmd["priority"] == 8
    assert cmd["expires_at"] > time.time()  # a queued command can't land late
    got = requests.get(base + "/writes", headers=hdr("viewer@example.com"), params={"point": _ref(SP)}).json()
    assert [(lv["level"], lv["value"], lv["who"]) for lv in got["levels"]] == [(8, 68, "op@example.com")]
    assert got["route"] == {"site": "site-a", "instance": "w1"}
    active = requests.get(base + "/writes/active", headers=hdr()).json()
    assert [(a["dis"], a["level"], a["value"]) for a in active] == [("AHU-1 Zone Setpoint", 8, 68)]
    assert got["tz"] == active[0]["tz"]  # the clock both logs' times are shown on (#607)

    assert app.writes.sweep()["relinquished"] == 0  # not yet
    done = app.writes.sweep(now=out["expires_at"] + 1)
    assert done == {"relinquished": 1, "reverted": 0, "failed": 0}
    assert win.arrays["fbf/site-a/ahu-1/zone-sp"] == {} and win.seen[-1]["value"] is None and win.seen[-1]["priority"] == 8
    assert app.writes.levels(SP) == []
    audit = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()
    assert [(a["action"], a["who"], a["value"], a["ok"]) for a in audit] == [("expire", "expiry", None, True),
                                                                              ("write", "op@example.com", 68, True)]
    assert audit[1]["reason"] == "tenant too warm" and audit[1]["result"]["present_value"] == 68
    assert audit[1]["before"]["levels"] == [] and audit[0]["before"]["levels"][0]["value"] == 68
    assert audit[0]["reason"] == "override ended (tenant too warm)"


def test_haystack_point_write_takes_the_same_audited_path(site):
    import openhay as oh

    app, base, hdr, win = site
    tok = hdr()["Authorization"]
    grid = {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": n} for n in ("id", "level", "val", "duration")],
            "rows": [{"id": {"_kind": "ref", "val": _ref(SP)[1:]}, "level": {"_kind": "number", "val": 8},
                      "val": {"_kind": "number", "val": 70}, "duration": {"_kind": "number", "val": 15, "unit": "min"}}]}
    r = requests.post(base + "/api/pointWrite", headers={"Authorization": tok, "Accept": "application/json"}, json=grid)
    assert r.status_code == 200 and "err" not in r.json().get("meta", {}), r.text
    assert win.arrays["fbf/site-a/ahu-1/zone-sp"] == {8: 70}
    arr = app.backend.point_write_array(oh.Ref(_ref(SP)[1:]))
    row8 = next(row for row in arr.rows if row["level"].val == 8)
    assert row8["val"].val == 70 and row8["who"] == "op@example.com" and 14 * 60 < row8["expires"].val <= 15 * 60
    a = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()[0]
    assert a["action"] == "pointWrite" and a["reason"].startswith("Haystack pointWrite") and a["ok"]
    assert a["who"] == "op@example.com"  # the verified caller, whatever the grid's `who` says


def test_refusals_say_why_and_a_site_refusal_is_audited(site):
    app, base, hdr, win = site
    post = lambda body: requests.post(base + "/writes", headers=hdr(), json={"reason": "test", **body})
    r = post({"point": _ref(DAT), "value": 50})
    assert r.status_code == 400 and "not writable" in r.json()["error"]
    r = post({"point": _ref(SP), "action": "relinquish", "level": 17})
    assert r.status_code == 400 and "not a priority level" in r.json()["error"]
    r = post({"point": _ref(SP), "value": 70, "minutes": 60 * 24 * 8})
    assert r.status_code == 400 and "7 days" in r.json()["error"]
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 70})
    assert r.status_code == 400 and "reason" in r.json()["error"]
    assert requests.post(base + "/writes", headers=hdr("viewer@example.com"),
                         json={"point": _ref(SP), "value": 70, "reason": "x"}).status_code == 403
    win.refuse = "device refused: write-access-denied"
    r = post({"point": _ref(SP), "value": 70, "minutes": 5})
    assert r.status_code == 502 and "write-access-denied" in r.json()["error"]
    assert app.writes.levels(SP) == []  # nothing recorded as held
    a = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()[0]
    assert a["ok"] is False and "write-access-denied" in a["error"] and a["value"] == 70


def test_an_expiry_the_site_cannot_take_now_is_retried(site):
    app, base, hdr, win = site
    out = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 66, "minutes": 1,
                                                               "reason": "test"}).json()
    win.refuse = "site busy"
    assert app.writes.sweep(now=out["expires_at"] + 1)["failed"] == 1
    assert app.writes.levels(SP) != []  # still held, so the next sweep tries again
    win.refuse = None
    assert app.writes.sweep(now=out["expires_at"] + 20)["relinquished"] == 1
    assert win.arrays["fbf/site-a/ahu-1/zone-sp"] == {}


def test_a_schedule_override_is_put_back_and_a_changed_one_is_left_alone(site):
    app, base, hdr, win = site
    got = requests.get(base + "/schedules", headers=hdr("viewer@example.com"), params={"equip": _ref(EQUIP)}).json()
    assert got["connection"] == "c1" and got["schedules"][0]["weekly"]["monday"][0]["time"] == "07:00:00"
    late = copy.deepcopy(WEEK)
    late["monday"] = [{"time": "06:00:00", "value": "active"}, {"time": "21:00:00", "value": "inactive"}]
    r = requests.post(base + "/schedules", headers=hdr(), json={"equip": _ref(EQUIP), "object": "schedule,1",
                                                                "weekly": late, "minutes": 120, "reason": "late event"})
    assert r.status_code == 200, r.text
    w = r.json()
    assert w["before"]["weekly"] == WEEK and w["held"]["weekly"] == late and win.schedule["weekly"] == late
    assert app.writes.sweep(now=w["revert_at"] + 1)["reverted"] == 1
    assert win.schedule["weekly"] == WEEK
    assert app.writes.schedule_writes(EQUIP)[0]["state"] == "reverted"

    # written again; then someone edits the controller's schedule; the revert must not undo their edit
    w = requests.post(base + "/schedules", headers=hdr(), json={"equip": _ref(EQUIP), "object": "schedule,1",
                                                                "weekly": late, "minutes": 60, "reason": "again"}).json()
    theirs = copy.deepcopy(late)
    theirs["friday"] = []
    win.schedule["weekly"] = theirs
    assert app.writes.sweep(now=w["revert_at"] + 1)["reverted"] == 1
    assert win.schedule["weekly"] == theirs
    row = app.writes.schedule_writes(EQUIP)[0]
    assert row["state"] == "conflict" and "changed since Baler wrote it" in row["note"]
    audit = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(EQUIP)}).json()
    assert [(a["action"], a["ok"]) for a in audit] == [("schedule revert", False), ("schedule", True),
                                                        ("schedule revert", True), ("schedule", True)]


def test_one_sites_credentials_cannot_command_another_site():
    acl = sm.TopicAcl.bound(type("B", (), {"prefix": "fbf/", "internal": ("baler-single-internal", "x")})())
    run = asyncio.run
    b = type("S", (), {"username": "windrow@site-b"})()
    assert run(acl.topic_filtering(session=b, topic="cmd/site-b/w1/result", action="publish"))
    assert run(acl.topic_filtering(session=b, topic="cmd/site-b/w1/#", action="subscribe"))
    assert not run(acl.topic_filtering(session=b, topic="cmd/site-a/w1/point-write", action="publish"))
    assert not run(acl.topic_filtering(session=b, topic="cmd/site-a/w1/#", action="subscribe"))
    assert not run(acl.topic_filtering(session=b, topic="cmd/+/+/result", action="subscribe"))
    plain = type("S", (), {"username": "site-a"})()  # Windrow's own convention: the username is the site id
    assert run(acl.topic_filtering(session=plain, topic="cmd/site-a/w1/result", action="publish"))


# ------------------------------------------------------------------ guard rails

def _hay_write(base, hdr, uri, level, val, email="op@example.com"):
    tok = hdr(email)["Authorization"]
    grid = {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": n} for n in ("id", "level", "val")],
            "rows": [{"id": {"_kind": "ref", "val": _ref(uri)[1:]}, "level": {"_kind": "number", "val": level},
                      "val": {"_kind": "number", "val": val}}]}
    r = requests.post(base + "/api/pointWrite", headers={"Authorization": tok, "Accept": "application/json"}, json=grid)
    meta = r.json().get("meta", {})
    return meta.get("dis") if "err" in meta else None


def test_commands_are_off_until_an_admin_turns_them_on_for_the_site(bare, monkeypatch):
    _app, base, hdr, win = bare
    body = {"point": _ref(SP), "value": 70, "reason": "test"}
    r = requests.post(base + "/writes", headers=hdr(), json=body)
    assert r.status_code == 403 and "commands are off for site site-a" in r.json()["error"]
    assert "commands are off" in _hay_write(base, hdr, SP, 8, 70)  # Haystack too
    assert win.seen == []  # nothing reached the site
    sites = requests.get(base + "/writes/sites", headers=hdr("viewer@example.com")).json()
    assert [(x["site"], x["enabled"]) for x in sites] == [("site-a", False)]
    on = {"site": "site-a", "enabled": True, "reason": "go live"}
    assert requests.post(base + "/writes/sites", headers=hdr(), json=on).status_code == 403  # operators can't
    assert requests.post(base + "/writes/sites", headers=hdr("admin@example.com"),
                         json={**on, "reason": ""}).status_code == 400  # say why
    assert requests.post(base + "/writes/sites", headers=hdr("admin@example.com"), json=on).json()["enabled"] is True
    assert requests.post(base + "/writes", headers=hdr(), json=body).status_code == 200
    audit = requests.get(base + "/writes/audit", headers=hdr()).json()
    enable = next(a for a in audit if a["action"] == "enable")
    assert enable["target"] == "site:site-a" and enable["who"] == "admin@example.com" and enable["reason"] == "go live"
    assert [a["action"] for a in audit if a["target"] == SP] == ["write", "refused", "refused"]

    # an analytics-only install: nothing commands, and an admin can't turn it on
    monkeypatch.setenv("BALER_WRITES", "off")
    assert requests.post(base + "/writes", headers=hdr(), json=body).status_code == 403
    r = requests.post(base + "/writes/sites", headers=hdr("admin@example.com"), json=on)
    assert r.status_code == 403 and "BALER_WRITES=off" in r.json()["error"]
    assert "switched off" in _hay_write(base, hdr, SP, 8, 71, "admin@example.com")
    # relinquishing what is held still works: putting things back is never blocked by the switch
    monkeypatch.delenv("BALER_WRITES")
    requests.post(base + "/writes/sites", headers=hdr("admin@example.com"), json={**on, "enabled": False})
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "action": "relinquish", "reason": "done"})
    assert r.status_code == 200 and win.arrays["fbf/site-a/ahu-1/zone-sp"] == {}


def test_the_switch_names_every_site_of_the_customers_it_affects(bare):
    """#493: "local" is the connector's name for itself; one connector can reach two buildings."""
    from baler import record_edit

    app, base, hdr, _ = bare
    got = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(SP)}).json()["site"]
    assert (got["serves"], got["unplaced"]) == ([], 1)  # nothing mapped yet
    for key, dis in (("harbor", "Harbor Point Tower"), ("pier", "Pier 9"), ("elm", "Elm Street")):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": dis, "tags": {}})
    for key, where, conn in (("a2", "harbor", "site-a"), ("a3", "pier", "site-a"), ("b1", "elm", "site-b")):
        record_edit.create_record(app.store, "equip", f"urn:equip:fbf/{conn}/{key}", {"dis": key, "tags": {
            "windrowSite": conn, "windrowInstance": "w1"}}, f"urn:site:test/{where}")
    got = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(SP)}).json()["site"]
    assert [s["dis"] for s in got["serves"]] == ["Harbor Point Tower", "Pier 9"] and got["unplaced"] == 1, got
    every = {s["site"]: [x["dis"] for x in s["serves"]] for s in requests.get(base + "/writes/sites", headers=hdr()).json()}
    assert every == {"site-a": ["Harbor Point Tower", "Pier 9"], "site-b": ["Elm Street"]}


def test_someone_limited_to_one_site_is_not_told_the_other_sites_a_connector_serves(bare):
    """GET /schedules answers with the connector's switch: only the caller's own sites are named in it."""
    from baler import record_edit

    app, base, hdr, _ = bare
    for key, dis in (("harbor", "Harbor Point Tower"), ("pier", "Pier 9")):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": dis, "tags": {}})
        record_edit.create_record(app.store, "equip", f"urn:equip:fbf/site-a/{key}", {"dis": key, "tags": {
            "windrowSite": "site-a", "windrowInstance": "w1"}}, f"urn:site:test/{key}")
    app.accounts.create_user("pier@example.com", "correct-horse-9", "viewer", sites=["urn:site:test/pier"])

    class Driver:
        def command(self, site, inst, action, params=None, timeout=10):
            return [{"id": "c1", "topic_prefix": "fbf/site-a/pier"}] if action == "list_connections" else {"schedules": []}
    app.writes._commander = Driver()
    see = lambda who: requests.get(base + "/schedules", headers=hdr(who), params={"equip": "@urn:equip:fbf~2Fsite-a~2Fpier"})
    got = see("pier@example.com")
    assert got.status_code == 200, got.text
    assert [s["dis"] for s in got.json()["commands"]["serves"]] == ["Pier 9"] and got.json()["commands"]["unplaced"] == 0
    assert "harbor" not in got.text.lower()
    every = see("viewer@example.com").json()["commands"]  # one who isn't limited: both, and the unit on no site
    assert ([s["dis"] for s in every["serves"]], every["unplaced"]) == (["Harbor Point Tower", "Pier 9"], 1)


def test_operators_write_in_their_band_and_life_safety_levels_are_refused(site):
    _app, base, hdr, _win = site
    post = lambda level, email="op@example.com", value=70: requests.post(
        base + "/writes", headers=hdr(email), json={"point": _ref(SP), "value": value, "level": level, "reason": "t"})
    assert post(8).status_code == 200 and post(16).status_code == 200
    r = post(17)  # the relinquish default: an admin action of its own, not a level
    assert r.status_code == 400 and "POST /writes/default" in r.json()["error"]
    r = post(5)
    assert r.status_code == 403 and "below the write floor" in r.json()["error"]
    assert "critical equipment control" in r.json()["error"]
    r = post(1)
    assert r.status_code == 403 and "below the write floor" in r.json()["error"]
    assert "below the write floor" in _hay_write(base, hdr, SP, 6, 70)
    requests.post(base + "/writes/sites", headers=hdr("admin@example.com"),
                  json={"site": "site-a", "high_levels": True, "reason": "commissioning the AHU interlocks"})
    r = post(5)
    assert r.status_code == 403 and "outside the operators' band 8-16" in r.json()["error"]
    assert "outside the operators' band" in _hay_write(base, hdr, SP, 6, 70)
    assert post(5, "admin@example.com").status_code == 200
    r = post(2, "admin@example.com")
    assert r.status_code == 403 and "doesn't allow life-safety levels" in r.json()["error"]
    requests.post(base + "/writes/sites", headers=hdr("admin@example.com"),
                  json={"site": "site-a", "life_safety": True, "reason": "fire marshal test"})
    assert post(2, "admin@example.com").status_code == 200
    assert post(2).status_code == 403  # still only an admin's
    # a band an admin narrows
    requests.post(base + "/writes/sites", headers=hdr("admin@example.com"),
                  json={"site": "site-a", "operator_min": 10, "operator_max": 12, "reason": "night shift"})
    assert post(8).status_code == 403 and post(11).status_code == 200
    # relinquishing a level outside the band is refused as writing it is
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "action": "relinquish", "level": 5, "reason": "t"})
    assert r.status_code == 403
    got = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(SP)}).json()
    assert got["allowed_levels"] == [10, 11, 12] and got["meanings"]["8"] == "manual operator"


def test_a_value_must_fit_the_point_before_it_is_sent(site):
    _app, base, hdr, win = site
    post = lambda uri, value: requests.post(base + "/writes", headers=hdr(),
                                            json={"point": _ref(uri), "value": value, "reason": "t"})
    r = post(LIMITED, 72)
    assert r.status_code == 400 and "outside AHU-1 Supply Air Setpoint's range (50–65 °F" in r.json()["error"]
    assert post(LIMITED, "warm").status_code == 400
    assert post(LIMITED, 55).status_code == 200
    r = post(FAN, "maybe")
    assert r.status_code == 400 and "active or inactive" in r.json()["error"]
    assert post(FAN, "on").status_code == 200
    r = post(MODE, "turbo")
    assert r.status_code == 400 and "off, heat, cool" in r.json()["error"]
    assert post(MODE, "cool").status_code == 200
    sent = [(c["topic"].rsplit("/", 1)[1], c["value"]) for c in win.seen if c["action"] == "point_write"]
    assert sent == [("sat-sp", 55), ("fan-cmd", True), ("mode", 3)]  # nothing out of range was sent
    refused = [a for a in requests.get(base + "/writes/audit", headers=hdr()).json() if a["action"] == "refused"]
    assert len(refused) == 4
    got = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(LIMITED)}).json()
    assert got["limits"] == {"kind": "Number", "min": 50, "max": 65, "unit": "°F", "states": None}


def test_an_operator_cant_widen_a_limit_so_a_value_outside_it_is_still_refused(site):
    """The limits check_value holds a command to are the stored point's (writes.point reads the record): an
    operator's change to them is refused on every path (edit.command_affecting, write_guard), so the value outside
    the range is still refused and never sent."""
    _app, base, hdr, win = site
    ref = _ref(LIMITED)
    for path, body in (("/records", {"id": ref, "set": {"maxVal": 100}}), ("/records", {"id": ref, "remove": ["maxVal"]})):
        r = requests.patch(base + path, headers=hdr(), json=body)
        assert r.status_code == 403 and "an admin edit in the record editor" in r.json()["error"], r.text
    for body in ({"ids": [ref], "set": {"maxVal": 100}}, {"ids": [ref], "remove": ["maxVal"]}):
        assert requests.post(base + "/records/bulk", headers=hdr(), json=body).status_code == 400
    for op in ({"op": "tags", "id": LIMITED, "set": {"maxVal": 100}}, {"op": "tags", "id": LIMITED, "remove": ["maxVal"]},
               {"op": "tags", "id": EQUIP, "set": {"windrowInstance": "w2"}}):
        r = requests.post(base + "/tagging/apply", headers=hdr(), json={"ops": [op], "dry_run": False})
        assert r.status_code == 400 and "an admin edit in the record editor" in r.text, r.text
    r = requests.post(base + "/writes", headers=hdr(), json={"point": ref, "value": 72, "reason": "t"})
    assert r.status_code == 400 and "outside AHU-1 Supply Air Setpoint's range (50–65 °F" in r.json()["error"]
    assert not [c for c in win.seen if c["action"] == "point_write" and c["value"] == 72]


def test_bulk_edit_refuses_what_a_command_depends_on_itself_in_its_own_words(site):
    """POST /records/bulk's own check (before the write guard): setting a commandable marker, a route or a limit, or
    taking a limit away, is refused for every caller with a 400 that says it is not a bulk edit, dry run or not, and
    nothing is changed."""
    _app, base, hdr, _win = site
    ref = _ref(LIMITED)
    for who in ("op@example.com", "admin@example.com"):
        for edit_ in ({"set": {"maxVal": 100}}, {"remove": ["maxVal"]}, {"set": {"writable": True}},
                      {"set": {"windrowInstance": "w2"}}):
            for dry in (False, True):
                r = requests.post(base + "/records/bulk", headers=hdr(who), json={"ids": [ref], **edit_, "dry_run": dry})
                assert r.status_code == 400 and "not a bulk edit; nothing was changed" in r.json()["error"], (who, edit_, dry, r.text)
    r = requests.post(base + "/writes", headers=hdr(), json={"point": ref, "value": 72, "reason": "t"})
    assert r.status_code == 400 and "outside AHU-1 Supply Air Setpoint's range (50–65 °F" in r.json()["error"]


def test_a_range_holds_whatever_kind_the_point_says_it_is(site):
    """minVal/maxVal hold a command to the range on their own: an operator may change a point's kind or take its
    bacnetObjectType off (neither is what a command depends on), and the range still holds every value sent."""
    _app, base, hdr, win = site
    ref = _ref(LIMITED)
    r = requests.patch(base + "/records", headers=hdr(), json={"id": ref, "set": {"kind": "Str"},
                                                               "remove": ["bacnetObjectType"]})
    assert r.status_code == 200, r.text
    r = requests.patch(base + "/records", headers=hdr(), json={"id": ref, "remove": ["kind"]})
    assert r.status_code == 200, r.text
    for value in (72, "72", "warm"):
        r = requests.post(base + "/writes", headers=hdr(), json={"point": ref, "value": value, "reason": "t"})
        assert r.status_code == 400, (value, r.text)
    assert not [c for c in win.seen if c["action"] == "point_write"]


def test_the_controllers_own_priority_array_shows_what_is_commanding_it(site):
    app, base, hdr, win = site
    # Windrow reports the controller's array with a reading (Windrow#25)
    win.c.publish("fbf/site-a/ahu-1/zone-sp", json.dumps({"point": "zone-sp", "value": 60, "ts": time.time(),
                                                           "priority": {"active": 5, "levels": {"5": 60, "16": 70}}}), qos=1)
    for _ in range(100):
        got = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(SP)}).json()
        if got["controller"]:
            break
        time.sleep(0.05)
    assert got["controller"]["active"] == 5 and got["controller"]["levels"] == {"5": 60, "16": 70}
    import openhay as oh

    # Haystack's pointWrite read says the same as the Command card: levels the controller holds that Baler doesn't
    # (acceptance: the API array showed nothing at level 10 while the screen said the controller held it)
    requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 66, "level": 8, "reason": "warm"})
    arr = {int(r["level"].val): r for r in app.backend.point_write_array(oh.Ref(_ref(SP)[1:]))}
    assert arr[5].get("who") == "the controller: not Baler" and arr[5]["val"].val == 60 and arr[5]["reported"].unit == "s"
    assert arr[16]["val"].val == 70 and arr[16]["who"] == "the controller: not Baler"
    assert arr[8]["val"].val == 66 and arr[8]["who"] == "op@example.com"
    assert arr[10].get("val") is None and arr[10].get("who") is None
    # and the reading itself is stored: the array riding on it must not break ingest (it once rolled the write back)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM points WHERE uri = ?", (SP,)).fetchone()[0] == 1
    assert app.mqtt.stats["errors"] == 0


def test_an_override_that_ran_out_while_baler_was_down_ends_at_start_up(site):
    from baler.single import writes

    app, base, hdr, win = site
    requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 66, "minutes": 30, "reason": "warm"})
    with app.pool.connection() as conn:  # Baler was stopped; the override ran out an hour ago
        conn.execute("UPDATE point_write_levels SET expires_at = ?", (time.time() - 3600,))
    active = requests.get(base + "/writes/active", headers=hdr()).json()
    assert active[0]["overdue"] is True  # the UI warns about it
    writes.start(app)  # what start-up runs: the first sweep at once, not after 15 s
    for _ in range(100):
        if not app.writes.levels(SP):
            break
        time.sleep(0.05)
    assert app.writes.levels(SP) == [] and win.arrays["fbf/site-a/ahu-1/zone-sp"] == {}
    a = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()[0]
    assert a["action"] == "expire" and "60 min late: Baler wasn't running" in a["reason"]


def test_one_caller_cannot_command_a_building_at_once(site, monkeypatch):
    from baler.single import writes

    _app, base, hdr, _win = site
    monkeypatch.setattr(writes, "MAX_POINTS", 3)
    vavs = [f"urn:point:fbf/site-a/ahu-1/vav-{i}-sp" for i in range(1, 5)]
    post = lambda uri, email="op@example.com", **kw: requests.post(
        base + "/writes", headers=hdr(email), json={"point": _ref(uri), "value": 70, "reason": "script", **kw})
    assert [post(u).status_code for u in vavs[:3]] == [200, 200, 200]
    r = post(vavs[3])
    assert r.status_code == 409 and "more than 3 needs an admin to confirm" in r.json()["error"]
    assert r.json()["needs_confirm"] is False  # an operator can't confirm it
    assert post(vavs[0]).status_code == 200  # the same points again are fine
    # an admin's own reach is capped the same way until they confirm
    for u in vavs[:3]:
        post(u, "admin@example.com")
    r = post(vavs[3], "admin@example.com")
    assert r.status_code == 409 and r.json()["needs_confirm"] is True
    assert post(vavs[3], "admin@example.com", confirm=True).status_code == 200

    monkeypatch.setattr(writes, "RATE_PER_MIN", 5)
    codes = [post(vavs[0], "admin@example.com").status_code for _ in range(3)]
    assert codes[-1] == 429, codes  # 4 sent already this minute, then 1 more; the next is refused
    r = post(vavs[0], "admin@example.com")
    assert "the limit is 5 a minute" in r.json()["error"]


def test_a_number_that_isnt_finite_is_refused_on_every_route(site):
    """NaN passes every range comparison (each is false), so it got through the range check."""
    app, base, hdr, win = site
    post = lambda uri, value: requests.post(base + "/writes", headers=hdr(),
                                            json={"point": _ref(uri), "value": value, "level": 8, "reason": "t"})
    for uri in (SP, LIMITED):  # with and without minVal/maxVal
        for bad in ("NaN", "nan", "Infinity", "-inf"):
            r = post(uri, bad)
            assert r.status_code == 400 and "only a finite number" in r.json()["error"], (uri, bad, r.text)
    # a bare NaN token, as Python's and some clients' JSON writers send it
    r = requests.post(base + "/writes", headers={**hdr(), "Content-Type": "application/json"},
                      data='{"point": "' + _ref(SP) + '", "value": NaN, "level": 8, "reason": "t"}')
    assert r.status_code == 400 and "only a finite number" in r.json()["error"]
    # Haystack's own NaN
    tok = hdr()["Authorization"]
    grid = {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": n} for n in ("id", "level", "val")],
            "rows": [{"id": {"_kind": "ref", "val": _ref(SP)[1:]}, "level": {"_kind": "number", "val": 8},
                      "val": {"_kind": "number", "val": "NaN"}}]}
    r = requests.post(base + "/api/pointWrite", headers={"Authorization": tok, "Accept": "application/json"}, json=grid)
    assert "only a finite number" in r.json()["meta"]["dis"]
    assert win.arrays.get("fbf/site-a/ahu-1/zone-sp", {}) == {} and app.writes.levels(SP) == []
    assert not any(c.get("action") == "point_write" for c in win.seen)  # nothing reached the controller
    refused = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()
    assert refused and all(a["action"] == "refused" for a in refused)


def test_json_answers_never_carry_nan(site):
    from baler.single.app import finite

    assert finite({"a": [1.0, float("nan"), {"b": float("inf")}]}) == {"a": [1.0, None, {"b": None}]}
    app, base, hdr, _win = site
    app.writes.audit("t", "note", SP, value=float("nan"), reason="stored before the guard")
    r = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)})
    import json

    def bare(tok):
        raise AssertionError(f"a bare {tok} in the JSON")
    # valid JSON (no bare NaN token); the audit keeps what was sent as text (QA regression 6)
    assert json.loads(r.text, parse_constant=bare)[0]["value"] == "NaN"


def test_an_override_without_a_duration_ends_after_an_hour(site):
    app, base, hdr, _win = site
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 70, "level": 8, "reason": "t"})
    assert r.status_code == 200 and 59 * 60 < r.json()["expires_at"] - time.time() <= 60 * 60
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 70, "level": 9, "minutes": None,
                                                             "reason": "t"})
    assert r.status_code == 200 and r.json()["expires_at"] is not None
    # Haystack pointWrite without a duration: Baler's default too, at level 8 and at any other
    assert _hay_write(base, hdr, SP, 8, 71) is None and _hay_write(base, hdr, SP, 10, 71) is None
    exp = {lv["level"]: lv["expires_at"] for lv in app.writes.levels(SP)}
    assert all(e is not None and 59 * 60 < e - time.time() <= 60 * 60 for e in exp.values()), exp
    # an override that never ends: asked for, by an admin only, and shown as permanent
    perm = {"point": _ref(SP), "value": 69, "level": 11, "permanent": True, "reason": "plant room"}
    r = requests.post(base + "/writes", headers=hdr(), json=perm)
    assert r.status_code == 403 and "only an admin" in r.json()["error"]
    r = requests.post(base + "/writes", headers=hdr("admin@example.com"), json=perm)
    assert r.status_code == 200 and r.json()["expires_at"] is None and r.json()["permanent"] is True
    r = requests.post(base + "/writes", headers=hdr("admin@example.com"), json={**perm, "minutes": 5})
    assert r.status_code == 400 and "not both" in r.json()["error"]
    for bad in ("60", True, 0, -5, 10081, "NaN"):
        r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": 70, "minutes": bad, "reason": "t"})
        assert r.status_code == 400 and "minutes is a number" in r.json()["error"], (bad, r.text)


def test_a_relinquish_is_never_capped_and_an_admin_can_confirm_past_the_rate(site, monkeypatch):
    from baler.single import writes

    _app, base, hdr, _win = site
    monkeypatch.setattr(writes, "RATE_PER_MIN", 3)
    post = lambda email="op@example.com", **kw: requests.post(
        base + "/writes", headers=hdr(email), json={"point": _ref(SP), "level": 8, "reason": "t", **kw})
    assert [post(value=70 + i).status_code for i in range(3)] == [200, 200, 200]
    r = post(value=74)
    assert r.status_code == 429 and r.json()["needs_confirm"] is False
    assert 1 <= int(r.headers["Retry-After"]) <= 60 and "the next is allowed in" in r.json()["error"]
    assert post(action="relinquish").status_code == 200  # ending it is never capped
    assert post(action="relinquish", level=9).status_code == 200
    for i in range(3):
        post("admin@example.com", value=70 + i)
    r = post("admin@example.com", value=75)
    assert r.status_code == 429 and r.json()["needs_confirm"] is True
    assert post("admin@example.com", value=75, confirm=True).status_code == 200


def test_the_relinquish_default_is_its_own_admin_action_and_can_be_put_back(site):
    app, base, hdr, win = site
    r = requests.post(base + "/writes", headers=hdr("admin@example.com"),
                      json={"point": _ref(SP), "value": 72, "level": 17, "minutes": 30, "reason": "t"})
    assert r.status_code == 400 and "relinquish default" in r.json()["error"]  # not through the write form
    post = lambda value, email="admin@example.com": requests.post(
        base + "/writes/default", headers=hdr(email), json={"point": _ref(SP), "value": value, "reason": "season change"})
    assert post(74, "op@example.com").status_code == 403
    r = post(74)
    assert r.status_code == 200 and r.json() == {"point": SP, "default": 74, "previous": 72.0, "present_value": 74}
    assert win.default == 74 and app.writes.levels(SP) == []  # untimed, and not an override
    got = requests.get(base + "/writes", headers=hdr("admin@example.com"), params={"point": _ref(SP)}).json()
    assert got["default"]["value"] == 74 and got["default"]["previous"] == 72.0 and got["can_set_default"] is True
    assert 17 not in got["allowed_levels"]
    assert post(got["default"]["previous"]).json()["previous"] == 74 and win.default == 72.0  # put back
    a = requests.get(base + "/writes/audit", headers=hdr(), params={"point": _ref(SP)}).json()
    assert [(x["action"], x["value"], x["before"]) for x in a[:2]] == [
        ("set default", 72.0, {"default": 74}), ("set default", 74, {"default": 72.0})]
    assert _hay_write(base, hdr, SP, 17, 73) is not None  # an operator through Haystack: refused
    assert _hay_write(base, hdr, SP, 17, 73, "admin@example.com") is None and win.default == 73


def test_a_level_17_left_with_the_overrides_is_moved_out_at_start(tmp_path):
    """Before level 17 was its own action it sat in the active list with an end time nothing acted on."""
    from baler.single import writes
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO point_write_levels (point_uri, level, value, who, reason, written_at, expires_at) "
                     "VALUES (?, 17, '72', 'qa', 't', 1, 2)", (SP,))
    writes.register(app)
    assert app.writes.levels(SP) == []
    with app.pool.connection() as conn:
        note = conn.execute("SELECT reason FROM write_audit WHERE target = ? AND action = 'note'", (SP,)).fetchone()[0]
    assert "level 17 = 72 (set by qa) is the point's relinquish default" in note
    app.close()


def test_levels_1_to_7_are_refused_for_everyone_until_an_admin_turns_high_levels_on(site):
    """The write floor (orchestrator, Dec 24): a second gate on top of commands being off, per site, audited."""
    _app, base, hdr, _win = site
    admin = hdr("admin@example.com")
    post = lambda level, h=admin, **kw: requests.post(base + "/writes", headers=h, json={
        "point": _ref(SP), "value": 70, "level": level, "reason": "commissioning test", **kw})
    for level in (1, 2, 3, 5, 7):
        r = post(level)
        assert r.status_code == 403 and "below the write floor" in r.json()["error"], (level, r.json())
    assert post(8).status_code == 200
    got = requests.get(base + "/writes", headers=admin, params={"point": _ref(SP)}).json()
    assert got["allowed_levels"] == list(range(8, 17))
    # the operators' band can't reach below 8 while the floor is on
    r = requests.post(base + "/writes/sites", headers=admin, json={"site": "site-a", "operator_min": 5,
                                                                   "reason": "let the night shift use 5"})
    assert r.status_code >= 400 and "need high levels on" in r.json()["error"]
    # turned on, with a reason, audited with before and after
    r = requests.post(base + "/writes/sites", headers=admin, json={"site": "site-a", "high_levels": True,
                                                                   "reason": "commissioning the AHU interlocks"})
    assert r.status_code == 200 and r.json()["high_levels"] is True
    audit = requests.get(base + "/writes/audit", headers=admin, params={"limit": 50}).json()
    rows = audit if isinstance(audit, list) else audit.get("rows", audit.get("audit", []))
    row = next(a for a in rows if a.get("target") == "site:site-a" and "high_levels" in str(a.get("value")))
    assert '"high_levels": true' in str(row["value"]).replace("True", "true") or row["value"]["high_levels"] is True
    assert post(5).status_code == 200 and post(3).status_code == 200
    assert post(2).status_code == 403  # 1 and 2 still need life safety
    # off again: a level Baler holds can still be ended by an admin, never written
    requests.post(base + "/writes/sites", headers=admin, json={"site": "site-a", "high_levels": False,
                                                               "reason": "commissioning done"})
    assert post(5).status_code == 403
    r = requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "action": "relinquish", "level": 5,
                                                             "reason": "done with the test"})
    assert r.status_code == 403  # an operator's no more than before
    r = requests.post(base + "/writes", headers=admin, json={"point": _ref(SP), "action": "relinquish", "level": 5,
                                                             "reason": "commissioning done"})
    assert r.status_code == 200, r.json()
    r = requests.post(base + "/writes", headers=admin, json={"point": _ref(SP), "action": "relinquish", "level": 6,
                                                             "reason": "nothing held there"})
    assert r.status_code == 403 and "below the write floor" in r.json()["error"]


def test_a_band_saved_before_the_floor_never_blocks_turning_commands_off(tmp_path):
    from baler.single.app import App
    from baler.single.writes import WriteError

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        with a.pool.connection() as conn:  # saved before the floor: operators' band 5-16 (3-16 was allowed then)
            conn.execute("INSERT INTO write_sites (site, enabled, life_safety, operator_min, operator_max) "
                         "VALUES ('s1', 1, 0, 5, 16)")
        by = {"who": "admin@example.com", "role": "admin", "key": "user:1"}
        try:
            a.writes.set_site("s1", by, "emergency: stop all commands", enabled=False)
        except WriteError as exc:
            raise AssertionError(f"turning commands off was refused: {exc}") from None
        assert a.writes.site("s1")["enabled"] is False
        from baler.single.writes import allowed_levels

        assert 5 not in allowed_levels("operator", {**a.writes.site("s1"), "enabled": True})  # the floor clips it
        with pytest.raises(WriteError, match="within 8-16"):  # setting the band itself is still checked
            a.writes.set_site("s1", by, "band", operator_min=5)
    finally:
        a.close()


def _in_hand(base, head):
    r = requests.get(base + "/writes/in-hand", headers=head)
    assert r.status_code == 200, r.text
    return r.json(), [p for s in r.json() for p in s["points"]]


def test_what_is_left_in_hand_is_listed_with_its_start_until_it_is_released(site):
    """#399: a level a person holds is listed, Baler's own as Baler's; the controller's schedule is not."""
    app, base, hdr, _win = site
    sites, held = _in_hand(base, hdr())
    assert held == [] and [s["reporting"] for s in sites] == [0] * len(sites)  # nothing reports: said, not "none"
    t0 = time.time()
    for topic, levels in (("dat", {"16": 55}), ("dat", {"16": 55, "8": 60}), ("mode", {"16": "heat", "6": "heat"}),
                          ("fan-cmd", {"8": 1})):
        app.writes.note_priority(f"fbf/site-a/ahu-1/{topic}", {"active": min(map(int, levels)), "levels": levels})
    _sites, held = _in_hand(base, hdr())
    got = {p["point"]: p for p in held}
    assert set(got) == {_ref(DAT)[1:], _ref(FAN)[1:]}, held  # not the point following its schedule
    dat, fan = got[_ref(DAT)[1:]], got[_ref(FAN)[1:]]
    assert dat["value"] == 60 and dat["level"] == 8 and dat["by"] == "controller" and dat["who"] is None
    assert dat["since_known"] and t0 <= dat["since"] <= time.time()
    assert not fan["since_known"]  # already held when first seen: since then at the latest
    app.writes.note_priority("fbf/site-a/ahu-1/dat", {"active": 8, "levels": {"16": 56, "8": 61}})
    assert next(p for p in _in_hand(base, hdr())[1] if p["dis"] == dat["dis"])["since"] == dat["since"]  # still the same hold
    app.writes.note_priority("fbf/site-a/ahu-1/dat", {"active": 16, "levels": {"16": 56, "8": None}})
    assert [p["point"] for p in _in_hand(base, hdr())[1]] == [_ref(FAN)[1:]]


def test_a_level_baler_holds_is_labelled_as_balers_once_and_goes_when_released(site):
    app, base, hdr, _win = site
    post = lambda **k: requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "reason": "warm", **k})
    assert post(value=66).status_code == 200
    app.writes.note_priority("fbf/site-a/ahu-1/zone-sp", {"active": 8, "levels": {"8": 66, "16": 70}})  # the controller says it too
    _s, held = _in_hand(base, hdr())
    assert [(p["by"], p["who"], p["value"], p["reason"]) for p in held] == [("baler", "op@example.com", 66, "warm")]
    assert held[0]["expires_at"] > time.time()
    assert post(action="relinquish", level=8).status_code == 200
    assert _in_hand(base, hdr())[1] == []  # at once, though the controller's last report still has it


def test_a_person_limited_to_some_sites_sees_nothing_in_hand_elsewhere(site):
    app, base, hdr, _win = site
    app.writes.note_priority("fbf/site-a/ahu-1/dat", {"active": 8, "levels": {"8": 60}})
    assert len(_in_hand(base, hdr())[1]) == 1
    app.accounts.create_user("far@example.com", "correct-horse-9", "operator", sites=["urn:site:elsewhere"])
    assert _in_hand(base, hdr("far@example.com")) == ([], [])
