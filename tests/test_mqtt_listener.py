"""
Unit test for mqtt_listener.py's reconnect fix: on_connect must re-issue
the subscribe on every call, not just the first one - a fresh (non
clean_session) broker session drops the old subscription on every
reconnect, and there's no other code path that restores it.
"""

import json
import typing

import pytest
from oxi_store import make_store
from rdflib import RDF, URIRef

from baler.mqtt_listener import make_on_connect, make_on_message
from baler.store import BRICK, PROJ, TD


class FakeClient:
    def __init__(self):
        self.subscribe_calls = []

    def subscribe(self, topic, qos=0):
        self.subscribe_calls.append((topic, qos))


def test_on_connect_subscribes():
    client = FakeClient()
    on_connect = make_on_connect("fbf/#")

    on_connect(client, None, {}, 0, None)

    assert client.subscribe_calls == [("fbf/#", 1)]


def test_on_connect_resubscribes_on_every_call():
    client = FakeClient()
    on_connect = make_on_connect("fbf/#")

    on_connect(client, None, {}, 0, None)  # first connect
    on_connect(client, None, {}, 0, None)  # simulated reconnect

    assert client.subscribe_calls == [("fbf/#", 1), ("fbf/#", 1)]


class _Flags:
    def __init__(self, session_present):
        self.session_present = session_present


def test_a_resumed_session_is_not_resubscribed():
    """Re-subscribing replays every retained message (all the tags) after
    each restart, and readings queued behind that replay were dropped."""
    client = FakeClient()
    on_connect = make_on_connect("fbf/#")
    on_connect(client, None, _Flags(False), 0, None)  # fresh session
    on_connect(client, None, _Flags(True), 0, None)   # resumed after a restart
    assert client.subscribe_calls == [("fbf/#", 1)]


class _Msg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


@pytest.mark.parametrize("payload", [b"1", b"[1, 2]", b'"text"', b"null", b"not json", b"\xff\xfe"])
def test_a_malformed_message_is_skipped_not_fatal(payload):
    """A crash here crash-loops the listener: its persistent session
    redelivers the same message after every restart (CI, 2026-11-06)."""
    from baler.mqtt_listener import make_on_message

    on_message = make_on_message(store=None, ts_conn=None)
    on_message(None, None, _Msg("fbf/site/ahu/sat", payload))  # must not raise


def test_a_data_error_while_handling_is_skipped(monkeypatch):
    from baler import mqtt_listener

    def boom(*a, **k):
        raise ValueError("bad value")

    monkeypatch.setattr(mqtt_listener, "ingest_reading", boom, raising=False)
    on_message = mqtt_listener.make_on_message(store=None, ts_conn=None)
    on_message(None, None, _Msg("fbf/site/ahu/sat", b'{"value": 1, "ts": 1}'))  # logged, not raised


# --- what a Windrow edge node publishes (Baler#81, #82) ---------------------


def _envelope(value) -> bytes:
    return json.dumps({"value": value, "ts": 1_800_000_000}).encode()


def _types(store, uri) -> set[str]:
    return {str(o) for o in store.graph.objects(URIRef(uri), RDF.type)}


def test_bacnet_binary_states_are_stored_as_bools(monkeypatch):
    """A BACnet binary-value arrives as "active"/"inactive" (#81): stored as
    a Bool it charts, rolls up and counts like Modbus's 0/1 does."""
    from baler import mqtt_listener

    written = []
    monkeypatch.setattr(mqtt_listener, "ingest_reading", lambda store, conn, topic, value, ts, quality=None: written.append(value))
    on_message = mqtt_listener.make_on_message(store=None, ts_conn=None)
    for v in ("active", "inactive", "standby", 71.2, 1):
        on_message(None, None, _Msg("fbf/home/bacnet/fan_status", _envelope(v)))
    assert written == [True, False, "standby", 71.2, 1]


def _listener(store):
    from baler import mqtt_listener

    return mqtt_listener.make_on_message(store=store, ts_conn=None)


def test_edge_point_and_equip_tags_are_classified_on_arrival():
    """#82: tags over MQTT used to wait for a manual autotag run."""
    store = make_store()
    on_message = _listener(store)
    on_message(None, None, _Msg("fbf/home/weather/equip/tags", _envelope(json.dumps(
        {"tags": {"weatherStation": True, "dis": "Pi weather"}, "points": ["temp"]}))))
    on_message(None, None, _Msg("fbf/home/bacnet/zone_temp/tags", _envelope(json.dumps(
        {"zone": True, "air": True, "temp": True, "sensor": True, "unit": "°F"}))))
    on_message(None, None, _Msg("fbf/home/bacnet/fan_status/tags", _envelope(json.dumps(
        {"fan": True, "run": True, "sensor": True}))))
    assert str(BRICK.Weather_Station) in _types(store, "urn:equip:fbf/home/weather")
    assert str(BRICK.Zone_Air_Temperature_Sensor) in _types(store, "urn:point:fbf/home/bacnet/zone_temp")
    assert str(BRICK.Fan_Status) in _types(store, "urn:point:fbf/home/bacnet/fan_status")


def test_no_markers_means_no_class_and_no_fallback_guess():
    store = make_store()
    on_message = _listener(store)
    on_message(None, None, _Msg("fbf/home/bacnet/equip/tags", _envelope(json.dumps({"tags": {}, "points": ["x"]}))))
    on_message(None, None, _Msg("fbf/home/bacnet/x/tags", _envelope(json.dumps({"zone": True}))))
    assert _types(store, "urn:equip:fbf/home/bacnet") == set()
    assert _types(store, "urn:point:fbf/home/bacnet/x") == set()


def test_a_class_set_by_hand_is_kept_but_an_autotag_fallback_is_replaced():
    store = make_store()
    hand, guessed = "urn:point:fbf/home/a/zone_temp", "urn:point:fbf/home/b/zone_temp"
    store.add_entity(URIRef(hand), BRICK.Temperature_Sensor)
    store.add_entity(URIRef(guessed), PROJ.Zone_Air_Temperature_Sensor_Variant)
    store.add_entity(URIRef(guessed), TD.UnmappedPoint)
    on_message = _listener(store)
    tags = _envelope(json.dumps({"zone": True, "air": True, "temp": True, "sensor": True}))
    on_message(None, None, _Msg("fbf/home/a/zone_temp/tags", tags))
    on_message(None, None, _Msg("fbf/home/b/zone_temp/tags", tags))
    assert _types(store, hand) == {str(BRICK.Temperature_Sensor)}
    assert _types(store, guessed) == {str(BRICK.Zone_Air_Temperature_Sensor)}


# --- ReadingBatcher (Baler#190): readings in batches, acked only once stored


class AckClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.acks = []

    def ack(self, mid, qos):
        self.acks.append((mid, qos))


class _QMsg(_Msg):
    def __init__(self, topic, payload, mid, qos=1):
        super().__init__(topic, payload)
        self.mid, self.qos = mid, qos


def _batcher(monkeypatch, written):
    from baler import mqtt_listener

    monkeypatch.setattr(mqtt_listener, "ingest_readings", lambda store, conn, rows: written.append(list(rows)))
    client = AckClient()
    return client, mqtt_listener.ReadingBatcher(client, store=None, ts_conn=None, max_rows=3, max_wait=0.01)


def test_readings_are_queued_and_acked_only_after_their_batch_is_stored(monkeypatch):
    from baler.mqtt_listener import make_on_message

    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = make_on_message(None, None, batcher)
    for mid, value in ((1, 70.5), (2, "active"), (3, 71.0)):
        on_message(client, None, _QMsg(f"fbf/s/ahu/p{mid}", json.dumps({"point": "p", "value": value, "ts": 10.0 + mid}).encode(), mid))
    assert client.acks == [] and written == []  # queued, nothing acknowledged yet
    batcher.flush([batcher.queue.get_nowait() for _ in range(3)])
    assert written == [[("fbf/s/ahu/p1", 70.5, 11.0, None), ("fbf/s/ahu/p2", True, 12.0, None), ("fbf/s/ahu/p3", 71.0, 13.0, None)]]
    assert client.acks == [(1, 1), (2, 1), (3, 1)]


def test_a_failed_write_acknowledges_nothing(monkeypatch):
    from baler import mqtt_listener

    client = AckClient()
    batcher = mqtt_listener.ReadingBatcher(client, store=None, ts_conn=None)

    def boom(*a):
        raise RuntimeError("postgres down")

    monkeypatch.setattr(mqtt_listener, "ingest_readings", boom)
    batcher.put(_QMsg("fbf/s/a/p", b"", 7), "fbf/s/a/p", 1.0, 1.0)
    with pytest.raises(RuntimeError):
        batcher.flush([batcher.queue.get_nowait()])
    assert client.acks == []  # the broker keeps it and redelivers after the restart


def test_ids_from_before_a_reconnect_are_not_acked(monkeypatch):
    """Message ids are per connection and get reused; the broker resends
    whatever was unacknowledged when the connection dropped."""
    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_connect = make_on_connect("fbf/#", batcher)
    on_connect(client, None, {}, 0, None)
    batcher.put(_QMsg("fbf/s/a/p", b"", 5), "fbf/s/a/p", 1.0, 1.0)
    on_connect(client, None, {}, 0, None)  # reconnect before the flush
    batcher.flush([batcher.queue.get_nowait()])
    assert written and client.acks == []


def test_tags_ride_the_batch_and_are_acked_only_after_it_commits(monkeypatch):
    """#233: a tags message costs on_message a queue put, never an Oxigraph
    round trip, so a tags storm can't hold the readings behind it; it is
    acknowledged with its batch, like a reading."""
    from baler import mqtt_listener

    log: list = []

    def ingest(store, conn, rows, then=None):
        log.append(("write", [r[0] for r in rows]))
        then("conn")

    monkeypatch.setattr(mqtt_listener, "ingest_readings", ingest)
    monkeypatch.setattr(mqtt_listener.reading_feed, "append_from_stage",
                        lambda conn, alarms, tags: log.append(("feed", alarms, tags)))
    monkeypatch.setattr(mqtt_listener.tag_ingest, "apply", lambda *a, **k: pytest.fail("tags applied inline"))
    client = AckClient()
    batcher = mqtt_listener.ReadingBatcher(client, store=None, ts_conn=None, feed=True)
    on_message = mqtt_listener.make_on_message(None, None, batcher)
    tags = json.dumps({"point": True})
    on_message(client, None, _QMsg("fbf/s/a/p/tags", json.dumps({"value": tags, "ts": 3.0}).encode(), 9))
    on_message(client, None, _QMsg("fbf/s/a/p", json.dumps({"value": 1.5, "ts": 3.0}).encode(), 10))
    on_message(client, None, _QMsg("fbf/s/a/q", b"not json", 11))  # skipped, but acked: never redelivered forever
    assert client.acks == [(11, 1)]
    batcher.flush([batcher.queue.get_nowait() for _ in range(2)])
    assert log == [("write", ["fbf/s/a/p"]), ("feed", [], [["fbf/s/a/p/tags", tags, 3.0]])]
    assert client.acks == [(11, 1), (9, 1), (10, 1)]
    assert batcher.stats()["tags"] == 1 and batcher.pending == 0


def test_without_the_feed_the_batcher_applies_tags_itself(monkeypatch):
    from baler import mqtt_listener

    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    applied = []
    monkeypatch.setattr(mqtt_listener.tag_ingest, "apply", lambda store, msgs: applied.append(msgs))
    on_message = mqtt_listener.make_on_message(None, None, batcher)
    on_message(client, None, _QMsg("fbf/s/a/p/tags", json.dumps({"value": "{}"}).encode(), 4))
    batcher.flush([batcher.queue.get_nowait()])
    assert applied == [[["fbf/s/a/p/tags", "{}", None]]] and written == [] and client.acks == [(4, 1)]


def test_a_full_queue_blocks_and_is_counted(monkeypatch):
    """Overload is explicit: the time on_message waited on a full queue
    (paho stops reading the socket; the backlog waits at the broker)."""
    import threading

    from baler import mqtt_listener

    client = AckClient()
    batcher = mqtt_listener.ReadingBatcher(client, store=None, ts_conn=None, max_queued=1)
    batcher.put(_QMsg("fbf/s/a/p", b"", 1), "fbf/s/a/p", 1.0, 1.0)
    threading.Timer(0.2, batcher.queue.get_nowait).start()
    batcher.put(_QMsg("fbf/s/a/p", b"", 2), "fbf/s/a/p", 2.0, 2.0)  # waits for the timer
    st = batcher.stats()
    assert st["blocked_events"] == 1 and st["blocked_s"] >= 0.15 and batcher.pending == 2


def test_a_retained_snapshot_skips_live_messages(monkeypatch):
    from baler import mqtt_listener

    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = mqtt_listener.make_on_message(None, None, batcher, retained_only=True)
    live, kept = _QMsg("fbf/s/a/p", _envelope(1.0), 1), _QMsg("fbf/s/a/q", _envelope(2.0), 2)
    live.retain, kept.retain = False, True
    on_message(client, None, live)
    on_message(client, None, kept)
    assert client.acks == [(1, 1)] and batcher.queue.qsize() == 1


def test_workers_share_one_subscription_with_stable_ids():
    from baler import mqtt_listener

    assert mqtt_listener.shared("fbf/#") == "$share/baler/fbf/#"
    assert mqtt_listener.worker_client_id(0) == "baler-mqtt-listener-0"
    # Every id no current worker resumes gets retired, the pre-#233
    # listener's included (its plain fbf/# subscription gets everything).
    ids = mqtt_listener.retire_ids(3, max_workers=6)
    assert ids == ["baler-mqtt-listener", "baler-mqtt-listener-3", "baler-mqtt-listener-4", "baler-mqtt-listener-5"]


def test_a_fresh_session_takes_the_retained_snapshot_once():
    from baler.mqtt_listener import make_on_connect

    client = FakeClient()
    fresh = []
    on_connect = make_on_connect("$share/baler/fbf/#", on_fresh=fresh.append)
    on_connect(client, None, _Flags(False), 0, None)
    on_connect(client, None, _Flags(True), 0, None)
    # A shared subscription replays nothing, so it's renewed on every
    # connect (a resumed session keeps the filter it was made with).
    assert client.subscribe_calls == [("$share/baler/fbf/#", 1)] * 2 and fresh == [client]


def test_a_flagged_readings_quality_survives_the_batch(monkeypatch):
    """#183's per-sample flag travels with the reading into its batch."""
    from baler.mqtt_listener import make_on_message

    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = make_on_message(None, None, batcher)
    payload = {"point": "p", "value": 70.0, "ts": 5.0, "quality": {"status_flags": {"fault": True}}}
    on_message(client, None, _QMsg("fbf/s/ahu/p", json.dumps(payload).encode(), 1))
    batcher.flush([batcher.queue.get_nowait()])
    assert written == [[("fbf/s/ahu/p", 70.0, 5.0, "fault")]]


def test_the_supervisor_restarts_a_dead_child_with_backoff_and_counts_it(monkeypatch):
    """A worker that exits is restarted (1 s, then 2 s, ...) and counted -
    the count is in the 'mqtt_listener' heartbeat, which fails a ladder
    step like a container restart. The retire sweep exiting 0 is just done."""
    from baler import mqtt_listener

    class Proc:
        made: typing.ClassVar[list] = []

        def __init__(self, cmd):
            self.cmd, self.returncode, self.pid = cmd, None, len(Proc.made) + 100
            Proc.made.append(self)

        def poll(self):
            return self.returncode

        def die(self, code):
            self.returncode = code

    clock = [1000.0]
    monkeypatch.setattr(mqtt_listener.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mqtt_listener.subprocess, "Popen", Proc)
    sup = mqtt_listener.Supervisor(mqtt_listener.parse_args(["--workers", "2"]), ["--workers", "2"])
    sup.spawn("retire", "retire", retire_ids=["baler-mqtt-listener"])
    sup.spawn("worker-0", "worker", 0)
    sup.spawn("worker-1", "worker", 1)
    # each child is this module again, its role on its command line (the
    # scale ladder's per-process CPU labels processes by cmdline)
    assert Proc.made[2].cmd[1:] == ["-m", "baler.mqtt_listener", "--workers", "2", "--child", "worker", "--index", "1"]
    assert Proc.made[0].cmd[-2:] == ["--retire-ids", "baler-mqtt-listener"]
    Proc.made[0].die(0)
    Proc.made[2].die(1)
    sup.tick()
    assert "retire" not in sup.children and sup.restarts == {"worker-1": 1}
    clock[0] += 0.5
    sup.tick()
    assert len(Proc.made) == 3  # still backing off
    clock[0] += 0.6
    sup.tick()
    assert len(Proc.made) == 4 and Proc.made[3].cmd[-1] == "1"
    Proc.made[3].die(1)
    sup.tick()
    assert sup.restarts == {"worker-1": 2} and sup.children["worker-1"]["due"] == clock[0] + 2.0
    assert sup.pids() == {"worker-0": 101}


# --- Windrow's batched envelope (Baler#234) ---------------------------------


def test_a_batch_expands_to_the_per_point_topics():
    from baler.mqtt_listener import expand_batch, is_batch

    assert is_batch("fbf/s/ahu/batch", {"ts": 1.0, "points": {"a": 1}})
    assert not is_batch("fbf/s/ahu/batch", {"point": "batch", "value": 3, "ts": 1.0})  # a point labelled "batch"
    assert not is_batch("fbf/s/ahu/zone", {"points": {"a": 1}})
    assert expand_batch("fbf/s/ahu/batch", {"ts": 5.0, "points": {"zone-temp": 70.5, "analogValue,1": 3}}) == [
        ("fbf/s/ahu/zone-temp", 70.5, 5.0, None), ("fbf/s/ahu/analogValue,1", 3, 5.0, None)]
    assert expand_batch("fbf/s/ahu/batch", {"points": [{"point": "a", "value": 1, "ts": 2.0},
                                                        {"point": "b", "value": 2, "ts": 3.0, "quality": "bad"}]}) == [
        ("fbf/s/ahu/a", 1, 2.0, None), ("fbf/s/ahu/b", 2, 3.0, "bad")]
    for bad in ({"points": 3}, {"points": [1]}, {"points": {"": 1}}, {"points": {"a/+": 1}},
                {"points": {"a/tags": "{}"}}, {"points": [{"value": 1}]}):
        with pytest.raises((TypeError, ValueError)):
            expand_batch("fbf/s/ahu/batch", bad)


def test_a_batch_is_acked_once_after_its_last_reading_commits(monkeypatch):
    """Its readings may span two flushes (max_rows 3 here, 4 readings): the
    message is acknowledged once, with the flush holding its last reading."""
    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = make_on_message(None, None, batcher)
    body = json.dumps({"ts": 7.0, "points": {"a": 1.0, "b": "active", "c": 3.0, "d": 4.0}}).encode()
    on_message(client, None, _QMsg("fbf/s/ahu/batch", body, 21))
    assert batcher.queue.qsize() == 4 and client.acks == []
    batcher.flush([batcher.queue.get_nowait() for _ in range(3)])
    assert client.acks == []  # three of four stored: not yet
    batcher.flush([batcher.queue.get_nowait()])
    assert client.acks == [(21, 1)]
    assert written == [[("fbf/s/ahu/a", 1.0, 7.0, None), ("fbf/s/ahu/b", True, 7.0, None), ("fbf/s/ahu/c", 3.0, 7.0, None)],
                       [("fbf/s/ahu/d", 4.0, 7.0, None)]]
    st = batcher.stats()
    assert st["messages"] == 1 and st["received"] == 4 and st["rows"] == 4


def test_a_malformed_or_empty_batch_is_skipped_and_acked(monkeypatch):
    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = make_on_message(None, None, batcher)
    on_message(client, None, _QMsg("fbf/s/ahu/batch", json.dumps({"points": {"a/#": 1}}).encode(), 1))
    on_message(client, None, _QMsg("fbf/s/ahu/batch", json.dumps({"ts": 1.0, "points": {}}).encode(), 2))
    assert client.acks == [(1, 1), (2, 1)] and batcher.queue.qsize() == 0


# --- overload signals (#235): oldest uncommitted reading, last write, DUPs


def test_the_oldest_uncommitted_reading_is_aged_until_its_batch_commits(monkeypatch):
    from baler import mqtt_listener

    written: list = []
    _client, batcher = _batcher(monkeypatch, written)
    assert batcher.oldest_age() == 0.0
    clock = [100.0]
    monkeypatch.setattr(mqtt_listener.time, "monotonic", lambda: clock[0])
    batcher.put(_QMsg("fbf/s/a/p", b"", 1), "fbf/s/a/p", 1.0, 1.0)
    clock[0] = 102.5
    batcher.put(_QMsg("fbf/s/a/q", b"", 2), "fbf/s/a/q", 1.0, 1.0)
    clock[0] = 104.0
    assert batcher.oldest_age() == 4.0  # the queue's head, not the newest
    first = batcher.queue.get_nowait()
    batcher._batch_t0 = first[-1]  # what _run does as it starts a batch
    assert batcher.oldest_age() == 4.0  # being written still counts
    batcher.flush([first])
    assert batcher.oldest_age() == 1.5  # now the second, still queued
    batcher.flush([batcher.queue.get_nowait()])
    st = batcher.stats()
    assert st["oldest_age_s"] == 0.0 and "last_flush_s" in st and written


def test_redelivered_messages_are_counted(monkeypatch):
    from baler.mqtt_listener import make_on_message

    written: list = []
    client, batcher = _batcher(monkeypatch, written)
    on_message = make_on_message(None, None, batcher)
    for mid, dup in ((1, False), (2, True), (3, True)):
        msg = _QMsg(f"fbf/s/a/p{mid}", _envelope(1.0), mid)
        msg.dup = dup
        on_message(client, None, msg)
    on_message(client, None, _QMsg("fbf/s/a/p4", _envelope(1.0), 4))  # no dup attribute at all
    assert batcher.stats()["redelivered"] == 2


def test_worker_totals_fold_the_overload_signals():
    from baler import mqtt_listener

    class Conn:
        closed = broken = False

        def execute(self, sql):
            return [({"rows": 10, "queue": 5, "queue_max": 50, "oldest_age_s": 2.0, "last_flush_s": 0.1,
                      "redelivered": 1, "received": 12, "readings_per_s": 100.0, "batches_per_s": 2.0},),
                    ({"rows": 20, "queue": 9, "queue_max": 50, "oldest_age_s": 7.5, "last_flush_s": 0.3,
                      "redelivered": 2, "received": 25, "readings_per_s": 150.5, "batches_per_s": 1.0},)]

    t = mqtt_listener._worker_totals(Conn())
    assert t["writers"] == 2 and t["rows"] == 30 and t["queue"] == 9
    assert t["oldest_age_s"] == 7.5 and t["last_flush_s"] == 0.3 and t["redelivered"] == 3
    assert t["received"] == 37 and t["readings_per_s"] == 250.5 and t["batches_per_s"] == 3.0
