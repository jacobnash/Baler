"""Single-node's embedded MQTT broker (baler.single.mqtt): who may connect,
and a published reading becomes history."""
import asyncio
import json
import socket
import threading
import time

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
import paho.mqtt.client as mqtt

from baler.single import mqtt as sm


def _port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture()
def bridge(tmp_path):
    yield from running_bridge(tmp_path)


def running_bridge(tmp_path):
    """An app with a broker on a loopback port (also test_single_mqtt_broker_regressions.py's fixture)."""
    from baler import ingest
    from baler.single.app import App

    ingest._known_points.clear()  # process-wide: points the last test's app made

    app = App(tmp_path, graph_in_memory=True)
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    app.accounts.create_user("windrow@site-a", "correct-horse-9", "device")
    app.mqtt_anonymous = False  # as on a non-loopback bind
    b = sm.Bridge(app, "127.0.0.1", _port(), "fbf/#")
    b.start()
    yield app, b
    b.stop()
    app.close()


def _connect(port, user=None, pw=None):
    rc = []
    done = threading.Event()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    if user:
        c.username_pw_set(user, pw)
    c.on_connect = lambda cl, u, f, reason, p: (rc.append(reason), done.set())
    c.connect("127.0.0.1", port)
    c.loop_start()
    done.wait(10)
    return c, (rc[0] if rc else None)


def test_only_device_accounts_connect(bridge):
    """A device password opens the broker only; operator and admin passwords,
    which are UI logins, are refused (MQTT sends them in the clear)."""
    _, b = bridge
    for user, pw, ok in [("windrow@site-a", "correct-horse-9", True), ("windrow@site-a", "wrong", False),
                         ("op@example.com", "correct-horse-9", False),
                         ("viewer@example.com", "correct-horse-9", False), (None, None, False)]:
        c, rc = _connect(b.port, user, pw)
        c.loop_stop()
        c.disconnect()
        assert (rc is not None and not rc.is_failure) is ok, (user, pw, rc)


def test_a_device_account_is_not_a_login(bridge):
    app, _ = bridge
    assert app.accounts.login("windrow@site-a", "correct-horse-9") is None  # /auth/login
    assert app.accounts.lookup("windrow@site-a") == (None, None)  # SCRAM
    assert app.accounts.login("op@example.com", "correct-horse-9") is not None


def test_a_device_stays_in_the_ingest_and_command_trees(bridge):
    _, b = bridge
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    got, done = {}, threading.Event()

    def on_subscribe(client, userdata, mid, reasons, properties):
        got[mid] = [r.is_failure for r in reasons]
        if len(got) == 3:
            done.set()

    c.on_subscribe = on_subscribe
    mids = {c.subscribe(t, qos=1)[1]: t for t in ("#", "cmd/site-a/windrow-1/#", "$SYS/#")}
    done.wait(10)
    c.loop_stop()
    c.disconnect()
    assert {mids[m]: f for m, f in got.items()} == {"#": [True], "cmd/site-a/windrow-1/#": [False], "$SYS/#": [True]}
    acl = sm.TopicAcl.bound(b)
    run = asyncio.run
    dev = type("S", (), {"username": "windrow@site-a"})()
    assert run(acl.topic_filtering(session=dev, topic="fbf/site-a/ahu-1/dat", action="publish"))
    assert not run(acl.topic_filtering(session=dev, topic="other/x", action="publish"))


def test_the_broker_listens_on_loopback_unless_told(tmp_path, monkeypatch):
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    monkeypatch.setenv("BALER_MQTT_PORT", str(_port()))
    monkeypatch.delenv("BALER_MQTT_HOST", raising=False)
    b = sm.start(app)
    try:
        assert b.host == "127.0.0.1" and app.mqtt_anonymous
    finally:
        b.stop()
        app.close()


def test_a_published_reading_becomes_history(bridge):
    app, b = bridge
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    c.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 55.5, "ts": 1797840000}', qos=1).wait_for_publish(10)
    deadline = time.time() + 10
    rows = []
    while time.time() < deadline and not rows:
        recs = app.backend.read_filter("point", None)
        rows = [r for r in recs if r.get("curVal") is not None]
        time.sleep(0.1)
    c.loop_stop()
    c.disconnect()
    assert rows and rows[0]["curVal"].val == 55.5
    assert b.stats["messages"] >= 1 and b.stats["errors"] == 0


def test_anonymous_only_on_loopback():
    assert sm._loopback("127.0.0.1") and sm._loopback("::1") and sm._loopback("localhost")
    assert not sm._loopback("0.0.0.0") and not sm._loopback("192.168.1.5") and not sm._loopback("")


def test_a_controller_alarm_joins_the_alarm_list_and_clears(bridge):
    """Windrow forwards a BACnet event on `<label>/alarm`: it opens an alarm
    in the same list as rule alarms, marked as the controller's, and a
    return to normal clears it."""
    from baler.single import alarms

    app, b = bridge
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    label = "fbf/site-a/ahu-1/Discharge_Air_Temp"
    c.publish(label, '{"value": 55.5, "ts": 1797840000}', qos=1).wait_for_publish(10)
    event = {"object": "analog-input,1", "to_state": "high-limit", "from_state": "normal",
             "event_type": "out-of-range", "message": "High DAT", "priority": 50, "ts": 1797840060}
    c.publish(label + "/alarm", json.dumps({"value": event, "ts": 1797840060}), qos=1).wait_for_publish(10)

    def wait_for(pred):
        deadline = time.time() + 10
        while time.time() < deadline:
            rows = alarms.list_alarms(app, "all")
            if pred(rows):
                return rows
            time.sleep(0.1)
        return alarms.list_alarms(app, "all")

    rows = wait_for(lambda rows: rows)
    assert len(rows) == 1
    a = rows[0]
    assert a["source"] == "controller" and a["rule_name"] == "Controller alarm"
    assert a["severity"] == "critical" and a["message"] == "high-limit (out-of-range): High DAT"
    assert a["opened_at"] == 1797840060 and a["cleared_at"] is None
    reading = [r for r in app.backend.read_filter("point", None) if r.get("curVal") is not None]
    assert a["point_ref"] == reading[0]["id"].id  # the reading's own point, not a new `/alarm` one
    normal = {**event, "to_state": "normal", "from_state": "high-limit", "ts": 1797840300}
    c.publish(label + "/alarm", json.dumps({"value": normal, "ts": 1797840300}), qos=1).wait_for_publish(10)
    rows = wait_for(lambda rows: rows and rows[0]["cleared_at"])
    c.loop_stop()
    c.disconnect()
    assert rows[0]["cleared_at"] == 1797840300
    assert b.stats["alarms"] == 2 and b.stats["errors"] == 0
    assert not [r for r in app.backend.read_filter("point", None) if str(r["id"].id).endswith("alarm")]


def test_a_device_cannot_publish_another_sites_readings(bridge):
    """Item 8a (the finding of the Dec 22 security review): one site's device account published readings, tags
    and equips under fbf/ for any site. Now a device publishes and subscribes only under its own site's prefix,
    as under cmd/. Its own site's reading is stored; another site's is dropped by the broker."""
    app, b = bridge
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    c.publish("fbf/site-b/ahu-9/Discharge_Air_Temp", '{"value": 99.0, "ts": 1797840000}', qos=1).wait_for_publish(10)
    c.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 55.5, "ts": 1797840000}', qos=1).wait_for_publish(10)
    deadline, rows = time.time() + 10, []
    while time.time() < deadline and not rows:
        rows = [r for r in app.backend.read_filter("point", None) if r.get("curVal") is not None]
        time.sleep(0.1)
    time.sleep(0.5)  # site-b's, had it been let through, was published first
    rows = [r for r in app.backend.read_filter("point", None) if r.get("curVal") is not None]
    c.loop_stop()
    c.disconnect()
    assert [r["curVal"].val for r in rows] == [55.5]  # site-a's own reading only
    acl = sm.TopicAcl.bound(b)
    dev = type("S", (), {"username": "windrow@site-a"})()
    for topic, ok in [("fbf/site-a/ahu-1/dat", True), ("fbf/site-a/#", True), ("fbf/site-b/ahu-9/dat", False),
                      ("fbf/#", False), ("fbf/+/ahu-9/dat", False), ("fbf/site-ab/x", False), ("fbf/site-a", False),
                      ("cmd/site-b/w/write", False), ("cmd/site-a/w/write", True)]:
        for action in ("publish", "subscribe"):
            assert asyncio.run(acl.topic_filtering(session=dev, topic=topic, action=action)) is ok, (topic, action)
    # a name whose site part is a wildcard or empty (only made outside the API) reaches nothing (review finding)
    for name, topic in (("x@+", "fbf/+/ahu-9/dat"), ("x@#", "fbf/#/x"), ("x@", "fbf//x"), ("x@+", "cmd/+/w/write")):
        odd = type("S", (), {"username": name})()
        assert not asyncio.run(acl.topic_filtering(session=odd, topic=topic, action="subscribe")), name


def _with_sites(app, n):
    from baler.single.access import SITE_CLASS

    for k in range(n):
        app.store.update(f"INSERT DATA {{ <urn:equip:haystack:site:s{k}> a <{SITE_CLASS}> }}")


@pytest.mark.parametrize(("sites", "ok"), [(0, True), (1, True), (2, False)])
def test_a_device_named_without_a_site_keeps_the_ingest_tree_only_on_a_one_site_install(bridge, sites, ok):
    """A device account named without "@" (the whole name taken as its site) published anywhere under fbf/.
    It still may where there is no other site to reach; with two or more it is refused there (the fix: a
    `name@site` account per site). Its command tree is its name's, as before; an anonymous loopback client is
    trusted like the host either way."""
    app, b = bridge
    _with_sites(app, sites)
    acl = sm.TopicAcl.bound(b)
    dev = type("S", (), {"username": "gateway"})()
    anon = type("S", (), {"username": None})()
    for action in ("publish", "subscribe"):
        assert asyncio.run(acl.topic_filtering(session=dev, topic="fbf/s0/ahu-1/dat", action=action)) is ok
        assert asyncio.run(acl.topic_filtering(session=dev, topic="cmd/gateway/x", action=action))
        assert not asyncio.run(acl.topic_filtering(session=dev, topic="cmd/s0/x", action=action))
        assert asyncio.run(acl.topic_filtering(session=anon, topic="fbf/s1/ahu-1/dat", action=action))


def test_a_device_named_without_a_site_is_refused_once_a_second_site_appears(bridge):
    app, b = bridge
    acl = sm.TopicAcl.bound(b)
    dev = type("S", (), {"username": "gateway"})()
    _with_sites(app, 1)
    assert asyncio.run(acl.topic_filtering(session=dev, topic="fbf/s0/ahu-1/dat", action="publish"))
    app.store.update("INSERT DATA { <urn:equip:haystack:site:s9> a <https://brickschema.org/schema/Brick#Site> }")
    assert not asyncio.run(acl.topic_filtering(session=dev, topic="fbf/s0/ahu-1/dat", action="publish"))


PW = "correct-horse-9"


def _client(port, cid, user, pw, clean=False, will=None):
    rc, done = [], threading.Event()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, clean_session=clean)
    if user:
        c.username_pw_set(user, pw)
    if will:
        c.will_set(*will, qos=1)
    c.on_connect = lambda cl, u, f, reason, p: (rc.append(reason), done.set())
    c.connect("127.0.0.1", port)
    c.loop_start()
    done.wait(10)
    return c, (rc[0] if rc else None)


def _readings(app):
    return [r["curVal"].val for r in app.backend.read_filter("point", None) if r.get("curVal") is not None]


def _wait(cond, t=6):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.05)
    time.sleep(0.5)



# ---- item 8a, part 6: ingest knows which account published, and holds a site's device to its own site's records

_B = "https://brickschema.org/schema/Brick#"
_H = "urn:baler:haystack#"


def _two_sites(app):
    """Site A holds ahu-a and a point of site-a's topics; site B holds ahu-b and a point imported from elsewhere
    (no device site's topic), so only the Site test can tell ahu-b is B's."""
    app.store.update(f"""INSERT DATA {{
        <urn:equip:haystack:site-a> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:ahu-a> .
        <urn:equip:haystack:ahu-a> <{_B}hasPoint> <urn:point:fbf/site-a/ahu-a/dat> .
        <urn:equip:haystack:site-b> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:ahu-b> .
        <urn:equip:haystack:ahu-b> <{_B}hasPoint> <urn:point:imported:b1> .
    }}""")


def _has(app, s, p, o=None) -> bool:
    obj = f"<{o}>" if o else "?o"
    return bool(app.store.select(f"SELECT * WHERE {{ <{s}> <{p}> {obj} }} LIMIT 1"))


def _send(c, b, msgs):
    """Publish (topic, tags) pairs as tag envelopes and wait until ingest has taken every one."""
    start = b.stats["messages"]
    for topic, tags in msgs:
        c.publish(topic, json.dumps({"value": json.dumps(tags)}), qos=1).wait_for_publish(10)
    deadline = time.time() + 10
    while time.time() < deadline and b.stats["messages"] < start + len(msgs):
        time.sleep(0.05)
    time.sleep(0.3)  # the last one is counted as it starts


def test_a_device_cannot_tag_another_sites_equipment_by_haystack_id(bridge):
    """The topic is the device's own site's (the ACL lets it through), but the Haystack id names site B's
    equipment, a URI shared by the install: refused, and counted against the device by name. Its own site's
    equipment takes the same message."""
    app, b = bridge
    _two_sites(app)
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/equip/ahu-b/tags", {"dis": "hijacked"}),
                 ("fbf/site-a/equip/ahu-a/tags", {"dis": "AHU A"})])
    c.loop_stop()
    c.disconnect()
    assert not _has(app, "urn:equip:haystack:ahu-b", _H + "dis")
    assert _has(app, "urn:equip:haystack:ahu-a", _H + "dis")
    assert b.stats["refused"] == 1 and b.refused == {"windrow@site-a": 1} and b.stats["errors"] == 0


def test_a_devices_point_cannot_join_another_sites_equipment_by_equipref(bridge):
    """A point's equipRef would link it under site B's equipment, making it a member of B: refused whole and
    counted. The same tags naming site A's own equipment are taken and linked."""
    app, b = bridge
    _two_sites(app)
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/ahu-1/dat/tags", {"point": True, "equipRef": "ahu-b"}),
                 ("fbf/site-a/ahu-1/oat/tags", {"point": True, "equipRef": "ahu-a"})])
    c.loop_stop()
    c.disconnect()
    assert not _has(app, "urn:point:fbf/site-a/ahu-1/dat", _H + "hasTag")
    assert not _has(app, "urn:point:fbf/site-a/ahu-1/dat", _B + "isPointOf", "urn:equip:haystack:ahu-b")
    assert _has(app, "urn:point:fbf/site-a/ahu-1/oat", _B + "isPointOf", "urn:equip:haystack:ahu-a")
    assert b.stats["refused"] == 1 and b.refused == {"windrow@site-a": 1}
    from baler.single import access

    assert "urn:point:fbf/site-a/ahu-1/dat" not in access._members(app, ("urn:equip:haystack:site-b",))


def test_a_devices_point_cannot_name_another_site_by_siteref(bridge):
    """A siteRef naming site B (as a Haystack id, or as its URI) is refused whole and counted; naming site A is
    taken."""
    app, b = bridge
    _two_sites(app)
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/ahu-1/rat/tags", {"point": True, "siteRef": "site-b"}),
                 ("fbf/site-a/ahu-1/mat/tags", {"point": True, "siteRef": "@urn:equip:haystack:site-b"}),
                 ("fbf/site-a/ahu-1/oat/tags", {"point": True, "siteRef": "site-a"})])
    c.loop_stop()
    c.disconnect()
    for label in ("rat", "mat"):
        assert not _has(app, f"urn:point:fbf/site-a/ahu-1/{label}", _H + "siteRef"), label
    assert _has(app, "urn:point:fbf/site-a/ahu-1/oat", _H + "siteRef")
    assert b.stats["refused"] == 2 and b.refused == {"windrow@site-a": 2}


def test_an_install_wide_publisher_still_links_anywhere_while_a_sites_device_is_refused(bridge):
    """An anonymous loopback client (install-wide, trusted like the host) links its point to site B's equipment
    as before; windrow@site-a's same message is refused."""
    app, b = bridge
    _two_sites(app)
    app.mqtt_anonymous = True
    g, rc = _connect(b.port)
    assert not rc.is_failure
    _send(g, b, [("fbf/site-c/ahu-1/dat/tags", {"point": True, "equipRef": "ahu-b"})])
    g.loop_stop()
    g.disconnect()
    c, rc = _connect(b.port, "windrow@site-a", "correct-horse-9")
    _send(c, b, [("fbf/site-a/ahu-1/rat/tags", {"point": True, "equipRef": "ahu-b"})])
    c.loop_stop()
    c.disconnect()
    assert _has(app, "urn:point:fbf/site-c/ahu-1/dat", _B + "isPointOf", "urn:equip:haystack:ahu-b")
    assert not _has(app, "urn:point:fbf/site-a/ahu-1/rat", _B + "isPointOf", "urn:equip:haystack:ahu-b")
    assert b.refused == {"windrow@site-a": 1}


def test_a_point_naming_equipment_before_it_exists_does_not_join_another_sites_equipment(bridge):
    """windrow@site-a names an equipRef no record has yet (taken: either order is normal). When site-b's device
    then publishes that equipment, it takes in its own site's points only."""
    app, b = bridge
    app.accounts.create_user("windrow@site-b", "correct-horse-9", "device")
    a, _ = _connect(b.port, "windrow@site-a", "correct-horse-9")
    _send(a, b, [("fbf/site-a/ahu-1/dat/tags", {"point": True, "equipRef": "ahu-x"})])
    a.loop_stop()
    a.disconnect()
    c, _ = _connect(b.port, "windrow@site-b", "correct-horse-9")
    _send(c, b, [("fbf/site-b/ahu-x/dat/tags", {"point": True, "equipRef": "ahu-x"}),
                 ("fbf/site-b/equip/ahu-x/tags", {"equip": True, "dis": "AHU X"})])
    c.loop_stop()
    c.disconnect()
    assert _has(app, "urn:point:fbf/site-b/ahu-x/dat", _B + "isPointOf", "urn:equip:haystack:ahu-x")
    assert not _has(app, "urn:point:fbf/site-a/ahu-1/dat", _B + "isPointOf", "urn:equip:haystack:ahu-x")


# ---- which Site a device's site is (the review of part 6). The broker's own regressions (CONNECT, wills,
# sessions, the ingest client, the envelope, windrowSite) are in test_single_mqtt_broker_regressions.py

def test_refusals_are_counted_under_a_bounded_number_of_names(bridge):
    _app, b = bridge
    for i in range(sm._REFUSED_NAMES + 50):
        b.refuse(f"d{i}@site-a", "fbf/site-a/x", "test")
    assert len(b.refused) == sm._REFUSED_NAMES + 1 and b.refused["(others)"] == 50


def _apply(app, topic, tags, site):
    from baler import tag_ingest

    return tag_ingest.apply(app.store, [(topic, json.dumps(tags), None)], site=site, log=lambda *_: None)


def test_a_sites_own_imported_records_are_its_own(bridge):
    """Sites imported (their equipment and points carry no fbf/ topic): site-a's device names its own Site
    (urn:equip:haystack:site-a, its Haystack id being the device's site) and its equipment: taken and linked.
    Site B's are refused."""
    app, _b = bridge
    app.store.update(f"""INSERT DATA {{
        <urn:equip:haystack:site-a> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:ahu-a> .
        <urn:equip:haystack:ahu-a> <{_B}hasPoint> <urn:point:imported:a1> .
        <urn:equip:haystack:site-b> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:ahu-b> .
        <urn:equip:haystack:ahu-b> <{_B}hasPoint> <urn:point:imported:b1> .
    }}""")
    A = "fbf/site-a/"
    assert _apply(app, "fbf/site-a/ahu-a/dat/tags", {"point": True, "equipRef": "ahu-a"}, A)["refused"] == 0
    assert _apply(app, "fbf/site-a/ahu-a/oat/tags", {"point": True, "siteRef": "site-a"}, A)["refused"] == 0
    assert _apply(app, "fbf/site-a/equip/ahu-a/tags", {"dis": "AHU A"}, A)["refused"] == 0
    assert _has(app, "urn:point:fbf/site-a/ahu-a/dat", _B + "isPointOf", "urn:equip:haystack:ahu-a")
    assert _apply(app, "fbf/site-a/ahu-a/rat/tags", {"point": True, "equipRef": "ahu-b"}, A)["refused"] == 1


def test_a_site_named_otherwise_is_a_devices_by_its_windrowsite_tag(bridge):
    """An imported Site whose id isn't the device's site name: tagged windrowSite=site-a, it is site-a's."""
    app, _b = bridge
    app.store.update(f"""INSERT DATA {{
        <urn:equip:haystack:src1:hq> a <{_B}Site> ; <{_H}windrowSite> "site-a" ; <{_B}hasPart> <urn:equip:haystack:src1:ahu1> .
        <urn:equip:haystack:src1:ahu1> <{_B}hasPoint> <urn:point:imported:x1> .
        <urn:equip:haystack:src1:plant> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:src1:ahu2> .
    }}""")
    A = "fbf/site-a/"
    assert _apply(app, "fbf/site-a/ahu1/dat/tags", {"point": True, "equipRef": "src1:ahu1"}, A)["refused"] == 0
    assert _apply(app, "fbf/site-a/ahu2/dat/tags", {"point": True, "equipRef": "src1:ahu2"}, A)["refused"] == 1


def test_a_device_cannot_squat_another_sites_equipment_id(bridge):
    """Haystack ids are one namespace for the install. Site-a names ahu-7 first and links a point to it; that
    doesn't make ahu-7 site-a's, so site-b's own tags for ahu-7 and its point's equipRef are still taken."""
    app, _b = bridge
    _two_sites(app)
    A, B = "fbf/site-a/", "fbf/site-b/"
    assert _apply(app, "fbf/site-a/equip/ahu-7/tags", {"equip": True, "dis": "squat"}, A)["refused"] == 0
    assert _apply(app, "fbf/site-a/x/y/tags", {"point": True, "equipRef": "ahu-7"}, A)["refused"] == 0
    assert _apply(app, "fbf/site-b/equip/ahu-7/tags", {"equip": True, "ahu": True, "dis": "AHU 7"}, B)["refused"] == 0
    assert _apply(app, "fbf/site-b/ahu-7/dat/tags", {"point": True, "equipRef": "ahu-7"}, B)["refused"] == 0
    assert _has(app, "urn:point:fbf/site-b/ahu-7/dat", _B + "isPointOf", "urn:equip:haystack:ahu-7")


def test_a_device_cannot_tag_another_sites_equipment_that_has_no_points_yet(bridge):
    """Equipment linked to site B is B's whether or not any point hangs off it yet."""
    app, _b = bridge
    _two_sites(app)
    app.store.update(f"INSERT DATA {{ <urn:equip:haystack:site-b> <{_B}hasPart> <urn:equip:haystack:ahu-9> }}")
    r = _apply(app, "fbf/site-a/equip/ahu-9/tags", {"dis": "renamed by site-a", "elec": True}, "fbf/site-a/")
    assert r["refused"] == 1 and not _has(app, "urn:equip:haystack:ahu-9", _H + "dis")
    assert _apply(app, "fbf/site-b/equip/ahu-9/tags", {"dis": "AHU 9"}, "fbf/site-b/")["refused"] == 0




