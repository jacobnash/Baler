"""The embedded MQTT broker's security regressions (item 8a, parts 5 and 6, and two reviews), all against the
real broker (baler.single.mqtt.Bridge on a loopback port).

baler.single.mqtt subclasses amqtt's Broker and overrides private methods of amqtt 0.12.2
(_initialize_client_session, _authenticate, _broadcast_message, _run_broadcast), which is why pyproject pins amqtt==0.12.2.
**An amqtt upgrade must pass this file.** Each test here failed against an earlier version of the code, or
checks that Windrow and install-wide publishers still work after those fixes:
  - a refused CONNECT changes no cached session (no planted will, no take-over);
  - last wills are held to the topic ACL (fbf/ and cmd/), and nobody reaches the ingest envelope topic;
  - another account can't take a live session over, or inherit an offline one;
  - the internal ingest client can't be reached by its client id;
  - the account is the one authenticated, as stored, never the session's username;
  - clients subscribing while a message is sent on don't cost anyone the message (_run_broadcast);
  - a site's device can't set windrowSite/windrowInstance by Haystack id;
  - Windrow reconnecting with its persistent session keeps its queued commands; the same account may take its
    own live session over; install-wide devices and anonymous loopback clients still ingest."""
import asyncio
import json
import threading
import time

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
import paho.mqtt.client as mqtt
from test_single_mqtt import (
    _B,
    _H,
    PW,
    _client,
    _connect,
    _has,
    _readings,
    _send,
    _wait,
    _with_sites,
    running_bridge,
)

from baler.single import mqtt as sm


@pytest.fixture()
def bridge(tmp_path):
    yield from running_bridge(tmp_path)


def test_a_last_will_on_another_sites_topic_is_not_ingested(bridge):
    """amqtt sends a client's last will without asking the ACL, so a site's device could leave a reading for
    another site that way. A CONNECT whose will its account may not publish is refused; a will that is allowed
    still goes out (and is checked again at ingest)."""
    app, b = bridge
    bad, rc = _client(b.port, "will-test", "windrow@site-a", PW,
                      will=("fbf/site-b/ahu-9/Discharge_Air_Temp", '{"value": 99.0, "ts": 1797840000}'))
    bad.loop_stop()
    assert rc is not None and rc.is_failure
    ok, rc = _client(b.port, "will-ok", "windrow@site-a", PW, clean=True,
                     will=("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 42.0, "ts": 1797840000}'))
    assert not rc.is_failure
    ok.loop_stop()
    ok.socket().close()  # dropped, not disconnected: the broker sends the will
    _wait(lambda: _readings(app))
    assert _readings(app) == [42.0] and b.stats["refused"] == 0


def test_a_client_cannot_reach_the_ingest_envelope_topic(bridge):
    """The envelope naming the publisher is the broker's own: a device can't publish it (directly or as a will)
    or read it."""
    app, b = bridge
    forged = sm._frame("", "fbf/site-b/ahu-9/Discharge_Air_Temp", json.dumps({"value": 99.0, "ts": 1797840000}).encode())
    willed, rc = _client(b.port, "forger-will", "windrow@site-a", PW, will=(sm.INGEST_TOPIC, forged))
    willed.loop_stop()
    assert rc is not None and rc.is_failure
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="forger")
    c.username_pw_set("windrow@site-a", PW)
    got, done = [], threading.Event()
    c.on_connect = lambda *a: done.set()
    c.on_message = lambda cl, u, m: got.append(m)
    c.connect("127.0.0.1", b.port)
    c.loop_start()
    assert done.wait(10)
    c.subscribe(sm.INGEST_TOPIC, qos=1)
    c.publish(sm.INGEST_TOPIC, forged, qos=0)
    time.sleep(0.8)
    c.loop_stop()
    assert not _readings(app) and not got and b.stats["refused"] == 0


def test_the_acl_reads_the_authenticated_account_not_the_sessions_username():
    """amqtt writes a later CONNECT's username onto a live session with the same client id before checking its
    password. The ACL (and the envelope) use the account AccountsAuth proved; a broker session it never proved
    reaches nothing."""
    from amqtt.session import Session

    b = type("B", (), {"prefix": "fbf/", "internal": ("baler-single-internal", "x"), "one_site": lambda self: True})()
    acl = sm.TopicAcl.bound(b)
    s = Session()
    s.username = "windrow@site-a"
    assert not asyncio.run(acl.topic_filtering(session=s, topic="fbf/site-a/x", action="publish"))  # unproved
    setattr(s, sm.ACCOUNT, "windrow@site-a")
    s.username = "evil@site-b"  # what a second CONNECT with this client id leaves, whatever its password
    assert asyncio.run(acl.topic_filtering(session=s, topic="fbf/site-a/x", action="publish"))
    assert not asyncio.run(acl.topic_filtering(session=s, topic="fbf/site-b/x", action="publish"))


def test_another_account_cannot_take_over_a_live_session(bridge):
    """A second connection with a live session's client id, as another device account: refused, so the live
    one's messages never go out under the other's name."""
    app, b = bridge
    app.accounts.create_user("windrow@site-b", "correct-horse-9", "device")

    def connect(user):
        rc, done = [], threading.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="shared-id", clean_session=False)
        c.username_pw_set(user, "correct-horse-9")
        c.on_connect = lambda cl, u, f, reason, p: (rc.append(reason), done.set())
        c.connect("127.0.0.1", b.port)
        c.loop_start()
        done.wait(10)
        return c, rc[0] if rc else None

    a, rc_a = connect("windrow@site-a")
    other, rc_b = connect("windrow@site-b")
    for c in (a, other):
        c.loop_stop()
        c.disconnect()
    assert not rc_a.is_failure
    assert rc_b is not None and rc_b.is_failure


def _still_ingests(app, b, c, value):
    c.publish("fbf/site-b/ahu-1/Discharge_Air_Temp", json.dumps({"value": value, "ts": 1797840100}),
              qos=1).wait_for_publish(10)
    _wait(lambda: value in _readings(app))
    return value in _readings(app)


@pytest.mark.parametrize(("victim_clean", "attacker"), [(False, ("nobody@nowhere", "wrong")), (True, (None, None))],
                         ids=["persistent-victim-wrong-password", "clean-victim-anonymous"])
def test_a_refused_connect_leaves_a_live_session_alone(bridge, victim_clean, attacker):
    """amqtt copied a CONNECT's will (and username) onto a cached session with the same client id, and dropped
    the live connection, before checking the password. The refused CONNECT's will then went out under the
    victim's account. Now a refused CONNECT changes nothing: no will, and the victim stays connected."""
    app, b = bridge
    app.accounts.create_user("windrow@site-b", PW, "device")
    victim, rc = _client(b.port, "victim-id", "windrow@site-b", PW, clean=victim_clean)
    assert not rc.is_failure
    bad, rc2 = _client(b.port, "victim-id", *attacker,
                       will=("fbf/site-b/ahu-9/Discharge_Air_Temp", '{"value": 66.6, "ts": 1797840000}'))
    bad.loop_stop()
    assert rc2 is not None and rc2.is_failure
    _wait(lambda: _readings(app), 2)
    assert 66.6 not in _readings(app)
    assert victim.is_connected() and _still_ingests(app, b, victim, 12.5)
    victim.loop_stop()
    victim.disconnect()


def test_the_ingest_client_cannot_be_reached_by_its_client_id(bridge):
    """The internal subscriber had a fixed client id: a clean CONNECT with it, unauthenticated, deleted its
    subscription before the password was checked, and ingest stopped until a restart; a persistent one planted a
    will sent as the internal account. Its id is random now, and a refused CONNECT changes nothing anyway."""
    app, b = bridge
    _with_sites(app, 2)  # a will from the internal account would be let through anywhere
    for cid in ("baler-single-ingest", b._client.client._client_id.decode()):
        for clean in (True, False):
            bad, rc = _client(b.port, cid, "nobody", "wrong", clean=clean,
                              will=("fbf/site-z/ahu-9/Discharge_Air_Temp", '{"value": 77.7, "ts": 1797840000}'))
            bad.loop_stop()
            assert rc is not None and rc.is_failure
    c, rc = _connect(b.port, "windrow@site-a", PW)
    c.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 55.5, "ts": 1797840000}', qos=1).wait_for_publish(10)
    _wait(lambda: _readings(app))
    c.loop_stop()
    c.disconnect()
    assert _readings(app) == [55.5]


def test_a_sites_device_cannot_leave_a_will_on_another_sites_command_tree(bridge):
    """amqtt sends a last will without asking the ACL: windrow@site-a's will on cmd/site-b/... reached site-b's
    Windrow (which writes points on command). A CONNECT carrying a will its account may not publish is refused."""
    app, b = bridge
    app.accounts.create_user("windrow@site-b", PW, "device")
    got, sub_ok = [], threading.Event()
    sub, rc = _client(b.port, "site-b-windrow", "windrow@site-b", PW, clean=True)
    sub.on_message = lambda cl, u, m: got.append((m.topic, m.payload))
    sub.on_subscribe = lambda *a: sub_ok.set()
    sub.subscribe("cmd/site-b/#", qos=1)
    assert sub_ok.wait(5)
    a, rc = _client(b.port, "site-a-dev", "windrow@site-a", PW, clean=True,
                    will=("cmd/site-b/w/write", '{"point": "ahu-9/sp", "value": 99}'))
    a.loop_stop()
    if not rc.is_failure:
        a.socket().close()
    _wait(lambda: got, 2)
    sub.loop_stop()
    sub.disconnect()
    assert rc.is_failure and not got
    own, rc = _client(b.port, "site-a-own", "windrow@site-a", PW, clean=True, will=("cmd/site-a/w/status", "offline"))
    own.loop_stop()
    own.disconnect()
    assert not rc.is_failure  # a will on its own site's tree, as Windrow sets one


def test_another_account_does_not_inherit_an_offline_persistent_session(bridge):
    """windrow@site-a connecting with the client id of site-b's offline persistent session got its cmd/site-b/#
    subscription and the commands queued for it. Now the old session is discarded first."""
    app, b = bridge
    app.accounts.create_user("windrow@site-b", PW, "device")
    ok = threading.Event()
    v, _rc = _client(b.port, "windrow-site-b-w1", "windrow@site-b", PW)
    v.on_subscribe = lambda *a: ok.set()
    v.subscribe("cmd/site-b/#", qos=1)
    assert ok.wait(5)
    v.disconnect()
    v.loop_stop()
    time.sleep(0.5)
    op, _ = _client(b.port, "op-b", "windrow@site-b", PW, clean=True)
    op.publish("cmd/site-b/w1/write", '{"point": "sp", "value": 70}', qos=1).wait_for_publish(10)
    op.loop_stop()
    op.disconnect()
    time.sleep(0.5)
    got = []
    t = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="windrow-site-b-w1", clean_session=False)
    t.username_pw_set("windrow@site-a", PW)
    t.on_message = lambda cl, u, m: got.append((m.topic, m.payload))
    t.connect("127.0.0.1", b.port)
    t.loop_start()
    _wait(lambda: got, 3)
    t.loop_stop()
    t.disconnect()
    assert not got


def test_a_device_account_is_taken_as_stored(bridge):
    """The account is stamped as stored (lower case), not as the CONNECT spelled it: `Windrow@SITE-A` gets
    fbf/site-a/, not fbf/SITE-A/, and is counted under one name."""
    app, b = bridge
    c, rc = _connect(b.port, "Windrow@SITE-A", PW)
    assert not rc.is_failure
    c.publish("fbf/SITE-A/ahu-1/Discharge_Air_Temp", '{"value": 1.0, "ts": 1797840000}', qos=1).wait_for_publish(10)
    c.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 2.0, "ts": 1797840000}', qos=1).wait_for_publish(10)
    _wait(lambda: _readings(app))
    c.loop_stop()
    c.disconnect()
    assert _readings(app) == [2.0]


def _windrow_sites(app, uri):
    return sorted(r["w"]["value"] for r in app.store.select(f"SELECT ?w WHERE {{ <{uri}> <{_H}windrowSite> ?w }}"))


def test_a_device_cannot_plant_windrowsite_on_the_only_site_and_own_it_later(bridge):
    """One Site (site-b's hq): every target is in, so windrow@site-a could tag hq windrowSite=site-a, and once a
    second Site appeared hq was site-a's. windrowSite and windrowInstance are left out of a site device's
    Haystack-id tags (counted as refused against it); the rest of the message is taken."""
    app, b = bridge
    app.store.update(f"""INSERT DATA {{
        <urn:equip:haystack:hq> a <{_B}Site> ; <{_B}hasPart> <urn:equip:haystack:ahu-h> ; <{_H}windrowSite> "site-b" .
        <urn:equip:haystack:ahu-h> <{_B}hasPoint> <urn:point:fbf/site-b/ahu-h/dat> .
    }}""")
    c, rc = _connect(b.port, "windrow@site-a", PW)
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/equip/hq/tags", {"windrowSite": "site-a", "windrowInstance": "w", "dis": "HQ"})])
    assert b.refused == {"windrow@site-a": 1} and _windrow_sites(app, "urn:equip:haystack:hq") == ["site-b"]
    assert _has(app, "urn:equip:haystack:hq", _H + "dis")
    app.store.update(f"INSERT DATA {{ <urn:equip:haystack:other> a <{_B}Site> }}")
    _send(c, b, [("fbf/site-a/x/dat/tags", {"point": True, "equipRef": "ahu-h"})])
    c.loop_stop()
    c.disconnect()
    from baler.single import access

    assert b.refused == {"windrow@site-a": 2}
    assert "urn:point:fbf/site-a/x/dat" not in access._members(app, ("urn:equip:haystack:hq",))


def test_a_device_cannot_preplant_windrowsite_on_an_id_that_later_becomes_a_site(bridge):
    app, b = bridge
    app.store.update(f"INSERT DATA {{ <urn:equip:haystack:s1> a <{_B}Site> . <urn:equip:haystack:s2> a <{_B}Site> }}")
    c, rc = _connect(b.port, "windrow@site-a", PW)
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/equip/src:S9/tags", {"windrowSite": "site-a"})])
    assert b.refused == {"windrow@site-a": 1} and _windrow_sites(app, "urn:equip:haystack:src:S9") == []
    app.store.update(f"""INSERT DATA {{ <urn:equip:haystack:src:S9> a <{_B}Site> ;
        <{_B}hasPart> <urn:equip:haystack:src:ahu-9> . }}""")  # later an import makes it a Site
    _send(c, b, [("fbf/site-a/x/dat/tags", {"point": True, "equipRef": "src:ahu-9"})])
    c.loop_stop()
    c.disconnect()
    assert b.refused == {"windrow@site-a": 2}
    assert not _has(app, "urn:point:fbf/site-a/x/dat", _B + "isPointOf", "urn:equip:haystack:src:ahu-9")


def test_route_tags_from_a_device_are_counted_by_name_and_its_connection_still_sets_them(bridge):
    """Over the broker: a point's windrowInstance (which writes._route would follow) is left out and counted
    against the device; Windrow's own connection equip/tags still sets windrowSite/windrowInstance."""
    app, b = bridge
    c, rc = _connect(b.port, "windrow@site-a", PW)
    assert not rc.is_failure
    _send(c, b, [("fbf/site-a/ahu-1/dat/tags", {"point": True, "windrowInstance": "elsewhere"}),
                 ("fbf/site-a/ahu-1/equip/tags", {"tags": {"windrowSite": "site-a", "windrowInstance": "w1"},
                                                  "points": ["dat"]})])
    c.loop_stop()
    c.disconnect()
    assert _has(app, "urn:point:fbf/site-a/ahu-1/dat", _H + "hasTag")
    assert not _has(app, "urn:point:fbf/site-a/ahu-1/dat", _H + "windrowInstance")
    assert _windrow_sites(app, "urn:equip:fbf/site-a/ahu-1") == ["site-a"]
    assert b.refused == {"windrow@site-a": 1}


def test_windrow_reconnecting_keeps_its_session_and_queued_commands(bridge):
    """The same account reconnecting with its persistent client id (spelled in another case) keeps its
    subscription and gets the commands queued while it was away; its readings are ingested."""
    app, b = bridge
    ok = threading.Event()
    v, _rc = _client(b.port, "windrow-site-a-w1", "windrow@site-a", PW)
    v.on_subscribe = lambda *a: ok.set()
    v.subscribe("cmd/site-a/w1/#", qos=1)
    assert ok.wait(5)
    v.disconnect()
    v.loop_stop()
    time.sleep(0.3)
    op, _ = _client(b.port, "op-a", "windrow@site-a", PW, clean=True)
    op.publish("cmd/site-a/w1/write", '{"x": 1}', qos=1).wait_for_publish(10)
    op.loop_stop()
    op.disconnect()
    time.sleep(0.3)
    got = []
    t = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="windrow-site-a-w1", clean_session=False)
    t.username_pw_set("Windrow@Site-A", PW)
    t.on_message = lambda cl, u, m: got.append(m.topic)
    t.connect("127.0.0.1", b.port)
    t.loop_start()
    _wait(lambda: got, 4)
    t.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 12.5, "ts": 1797840000}', qos=1).wait_for_publish(10)
    _wait(lambda: _readings(app))
    t.loop_stop()
    t.disconnect()
    assert got == ["cmd/site-a/w1/write"] and 12.5 in _readings(app)


def test_the_same_account_may_take_its_own_live_session_over(bridge):
    _app, b = bridge
    a1, rc1 = _client(b.port, "dup", "windrow@site-a", PW)
    a2, rc2 = _client(b.port, "dup", "windrow@site-a", PW)
    time.sleep(0.5)
    assert not rc1.is_failure and not rc2.is_failure and a2.is_connected()
    for c in (a1, a2):
        c.loop_stop()
        c.disconnect()


def test_a_client_subscribing_while_a_message_is_sent_on_costs_nobody_the_message(bridge, monkeypatch, capfd):
    """#602: "dictionary changed size during iteration" in amqtt's broadcast. Two clients hold the message's topic;
    a third subscribes, and leaves, while it goes to the first."""
    _app, b = bridge
    got, subbed = {"one": [], "two": []}, threading.Semaphore(0)
    clients = []
    for name, topic in (("one", "cmd/site-a/#"), ("two", "cmd/site-a/ahu-1/#")):
        c, rc = _client(b.port, name, "windrow@site-a", PW)
        assert not rc.is_failure
        c.on_message = lambda _c, _u, m, name=name: got[name].append(m.payload)
        c.on_subscribe = lambda *_a: subbed.release()
        c.subscribe(topic, qos=1)
        assert subbed.acquire(timeout=10)
        clients.append(c)
    broker, may = b._broker, b._broker._topic_filtering

    async def churn(session, topic, action):
        if topic.startswith("cmd/") and "RECEIVE" in str(action).upper():
            broker._subscriptions[f"cmd/site-a/new-{len(broker._subscriptions)}"] = []
        return await may(session, topic=topic, action=action)

    monkeypatch.setattr(broker, "_topic_filtering", churn)
    asyncio.run_coroutine_threadsafe(broker.internal_message_broadcast("cmd/site-a/ahu-1/sp", b"72", 1), b._loop).result(10)
    _wait(lambda: got["one"] and got["two"])
    assert got == {"one": [b"72"], "two": [b"72"]} and b.stats["errors"] == 0

    # one that can't be sent on is counted and said, and the next goes out
    async def broken(*_a, **_k):
        raise RuntimeError("no table")

    monkeypatch.setattr(broker, "_topic_filtering", broken)
    asyncio.run_coroutine_threadsafe(broker.internal_message_broadcast("cmd/site-a/ahu-1/sp", b"73", 1), b._loop).result(10)
    _wait(lambda: b.stats["errors"])
    assert b.stats["errors"] == 1 and "not sent on to every subscriber" in capfd.readouterr().out
    monkeypatch.setattr(broker, "_topic_filtering", may)
    asyncio.run_coroutine_threadsafe(broker.internal_message_broadcast("cmd/site-a/ahu-1/sp", b"74", 1), b._loop).result(10)
    _wait(lambda: b"74" in got["two"])
    assert got["two"] == [b"72", b"74"]
    for c in clients:
        c.loop_stop()
        c.disconnect()


def test_an_install_wide_device_and_anonymous_loopback_still_ingest(bridge):
    """A device account named without "@" (from before part 5, on an install with at most one Site) and an
    anonymous loopback client publish anywhere under fbf/, readings and tags, as before."""
    app, b = bridge
    app.accounts.create_user("gw@x", PW, "device")
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET email = 'gateway' WHERE email = 'gw@x'")  # create_user wants an @ now
    app.mqtt_anonymous = True
    for user, value in (("gateway", 3.25), (None, 4.5)):
        g, rc = _connect(b.port, user, PW if user else None)
        assert not rc.is_failure
        g.publish(f"fbf/any-{value}/ahu-1/dat", json.dumps({"value": value, "ts": 1797840000}),
                  qos=1).wait_for_publish(10)
        _send(g, b, [(f"fbf/any-{value}/ahu-1/dat/tags", {"point": True, "equipRef": "e1"})])
        g.loop_stop()
        g.disconnect()
    _wait(lambda: len(_readings(app)) == 2)
    assert sorted(_readings(app)) == [3.25, 4.5] and b.stats["refused"] == 0
    assert _has(app, "urn:point:fbf/any-4.5/ahu-1/dat", _H + "equipRef")
