"""Niagara's open routes (baler.single.niagara, niagara_pull, niagara_check, conn_obix), against stand-in
stations built from public sources (tests/niagara_standins.py). None of this has met a real station.

oBIX: discovery of the config tree, identification fields, history backfill and catch-up, the watch and
its lease. nhaystack: sign-in for AX and N4 (Basic, SCRAM), JSON decoding, discovery by read and nav,
history by the point's own tz with checkpoints, renames, tag suggestions. The station owner's check:
no writes possible, request caps, rate, time limit, watches closed, redaction, the password prompt."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import niagara_standins as S

from baler.single import niagara as N

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def station():
    st = S.example_station("n4-scram")
    yield st
    st.stop()


@pytest.fixture()
def obix():
    ob = S.example_obix()
    yield ob
    ob.stop()


@pytest.fixture()
def both():
    st = S.Station(S.example_station("n4-basic"), S.example_obix(password="station-pw"))
    yield st
    st.stop()


def _app(tmp_path):
    pytest.importorskip("pyoxigraph")
    from baler import ingest
    from baler.single.app import App

    ingest._known_points.clear()
    return App(tmp_path / "baler", graph_in_memory=True)


def _his(app, uri):
    from baler.single import history as hist

    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, uri)
    return list(zip((int(t) for t in ts), list(vals)))


def _tags(app, uri: str) -> dict:
    """A point's stored tags: markers as True, values as Python values, by tag name."""
    out: dict = {}
    for row in app.store.query(f"SELECT ?p ?o WHERE {{ <{uri}> ?p ?o }}"):
        name, o = str(row.p).rsplit("#", 1)[-1].rsplit("/", 1)[-1], row.o
        if name == "hasTag":
            out[str(o)] = True
        else:
            out[name] = o.toPython() if hasattr(o, "toPython") else o
    return out


# ------------------------------------------------------------------ the client: sign-in, values, the guard

@pytest.mark.parametrize("mode,method", [("n4-scram", "SCRAM-SHA-256"), ("n4-basic", "HTTP Basic"), ("ax-basic", "HTTP Basic")])
def test_sign_in_for_each_generation(mode, method):
    st = S.example_station(mode)
    try:
        c = N.NHaystack(st.url, "reader", "station-pw")
        assert method in c.login()
        ab = c.about()
        assert ab["productName"] == ("Niagara AX" if mode == "ax-basic" else "Niagara 4") and ab["moduleName"] == "nhaystack"
        assert c.call("about")["meta"]["ver"] == "3.0"  # AX too: its haystack-java writes 3.0 (no source says 2.0)
        bad = N.NHaystack(st.url, "reader", "wrong")
        with pytest.raises(N.AuthFailed):
            bad.login()
    finally:
        st.stop()


def test_n4_basic_keeps_the_session_cookie_and_logs_no_secret():
    st = S.example_station("n4-basic")
    try:
        c = N.NHaystack(st.url, "reader", "station-pw")
        c.login()
        c.read("point")
        assert "niagara_session" in c.http.cookies
        text = json.dumps(c.http.tidy_log())
        assert "station-pw" not in text and c.http.cookies["niagara_session"] not in text
        assert "cmVhZGVyOnN0YXRpb24tcHc" not in text  # base64 of reader:station-pw
        assert "wrong 4-byte ending" in text and any(e.get("unexpected") for e in c.http.log)
    finally:
        st.stop()


def test_scram_checks_the_stations_proof(station):
    c = N.NHaystack(station.url, "reader", "station-pw")
    c.login()
    assert c.http.auth.startswith("BEARER authToken=")
    c = N.NHaystack(station.url, "reader", "station-pw")
    real = c.http.send

    def forged(*a, **kw):  # a station that doesn't know the password can't sign the exchange
        st, h, b = real(*a, **kw)
        info = h.get("Authentication-Info")
        if info and "data=" in info:
            h = {**dict(h), "Authentication-Info": info.split("data=")[0] + "data=" + N._b64url(b"v=AAAA")}
        return st, h, b
    c.http.send = forged
    with pytest.raises(N.AuthFailed, match="signature"):
        c.login()


def test_scram_escapes_the_user_name():
    """A user name with ',' or '=' goes as a SCRAM saslname, =2C and =3D (RFC 5802 §5.1)."""
    st = S.NHaystackStandIn("n4-scram", user="ops,east=2", comps=[])
    try:
        assert "SCRAM" in N.NHaystack(st.url, "ops,east=2", "station-pw").login()
    finally:
        st.stop()


def test_json_values_both_encodings():
    u: list = []
    assert N.decode("m:") is N.MARKER and N.decode(True) is True  # a Marker isn't a Bool
    assert N.decode("n:72.5 °F") == N.Num(72.5, "°F") and N.decode("n:INF").val == float("inf")
    assert N.decode("r:C.a.b SAT") == N.Ref("C.a.b", "SAT")
    t = N.decode("t:2026-01-01T00:00:00-05:00 New_York")
    assert t.epoch == datetime(2026, 1, 1, 5, tzinfo=timezone.utc).timestamp() and t.tz == "New_York"
    assert N.decode("s:a:b") == "a:b" and N.decode("plain") == "plain"
    assert N.decode({"_kind": "number", "val": 3, "unit": "kW"}) == N.Num(3.0, "kW")
    assert isinstance(N.decode("q:odd", u), N.Unknown) and u == ["q:odd"]


def test_no_write_can_be_sent(station, obix):
    c = N.NHaystack(station.url, "reader", "station-pw", N.Http(station.url, N.Guard(read_only=True)))
    for op, kw in [("pointWrite", {"params": {"id": "@x", "level": "8", "val": "1"}}),  # GET writes in haystack-java
                   ("pointWrite", {"zinc": 'ver:"3.0"\nid,level,val\n@x,8,1\n'}), ("invokeAction", {"params": {"id": "@x"}}),
                   ("hisWrite", {"zinc": "x"}), ("extended", {"params": {"function": "rebuildCache"}}), ("alarmAck", {})]:
        with pytest.raises(N.Refused):
            c.call(op, **kw)
    assert station.writes == [] and not any(op in ("pointWrite", "invokeAction", "hisWrite", "extended") for _, op in station.requests)
    o = N.Obix(obix.url, "reader", "obix-pw", N.Http(obix.url, N.Guard(read_only=True)))
    o.lobby()
    with pytest.raises(N.Refused):
        o.invoke(obix.url + "config/Drivers/BacnetNetwork/AHU$201/points/SupplyAirTemp/", "<real val='1'/>")
    _w, lease_href, _ = o.watch_make(obix.url + "watchService/")
    with pytest.raises(N.Refused):
        o.put_lease(lease_href, 10)  # even the watch's own lease: the read-only guard refuses every PUT
    with pytest.raises(N.Refused):
        o.http.same_origin("http://203.0.113.9/obix/")
    o.close_all()
    assert obix.writes == [] and obix.open_watches() == [] and not any(m in ("PUT", "DELETE") for m, _ in obix.requests)


def test_obix_query_is_posted_only_to_a_history_under_histories():
    """An op named `query` on anything but an obix:History under histories/ is refused before sending: the
    guard doesn't trust the name the station gives an op (review finding 7)."""
    ob = S.example_obix(raw={
        "/obix/config/Drivers/Fan/": f'<obj {S.NS} href="/obix/config/Drivers/Fan/"><op name="query" href="override/"/></obj>',
        "/obix/config/Drivers/Log/": f'<obj {S.NS} is="obix:History" href="/obix/config/Drivers/Log/"><op name="query" href="query/"/></obj>',
        "/obix/histories/demoStation/Odd/": f'<obj {S.NS} href="/obix/histories/demoStation/Odd/"><op name="query" href="query/"/></obj>'})
    try:
        o = N.Obix(ob.url, "reader", "obix-pw", N.Http(ob.url, N.Guard(read_only=True)))
        for href in ("config/Drivers/Fan/", "config/Drivers/Log/", "histories/demoStation/Odd/"):
            q = o.query_href(o.url(href))
            with pytest.raises(N.Refused):
                o.history(q, limit=1)
        q = o.query_href(o.url("histories/demoStation/SupplyAirTemp/"))
        assert len(o.history(q, limit=5)) == 5  # a real history's query is a read
        assert ob.writes == [] and not any(m == "POST" and "/config/" in p for m, p in ob.requests)
    finally:
        ob.stop()


def test_nhaystack_quirks_the_client_meets(station):
    c = N.NHaystack(station.url, "reader", "station-pw")
    c.login()
    # watchSub without a lease is an error grid on nhaystack (NHServer.java:238): the client always sends one
    with pytest.raises(N.ServerError, match="NullPointer"):
        c.call("watchSub", zinc='ver:"3.0" watchDis:"x"\nid\n@C.a\n')
    ids = [k for k in N.discover(c) if k.startswith("C.")][:2]
    wid, rows, lease = c.watch_open(ids, 1)
    assert lease == N.Num(1000.0, "ms") and len(rows) == 2
    time.sleep(1.2)
    with pytest.raises(N.ServerError, match="closed"):  # the lease ran out (NHWatch.java:342-357)
        c.watch_poll(wid)
    # a dateTime range in another tz than the point's is refused (HServer.java:327-328); dates are read in its tz
    sat = next(k for k in ids if "SupplyAir" in k)
    with pytest.raises(N.ServerError, match="range.tz"):
        c.his_read(sat, "2026-01-01T00:00:00Z UTC,2026-01-02T00:00:00Z UTC")
    assert c.his_read(sat, N.date_range(time.time() - 86400, time.time()))


# ------------------------------------------------------------------ oBIX connector

def _obix_conn(app, ob, **settings):
    from baler.single import fieldconn

    c, _ = fieldconn.prepare(app, {"kind": "obix", "name": "jace", "settings": {"url": ob.url, "username": "reader", **settings},
                                   "secrets": {"password": "obix-pw"}})
    fieldconn.save(app, c, "test")
    return lambda: fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True)), c


@pytest.fixture()
def served(tmp_path):
    pytest.importorskip("pyoxigraph")
    from baler import ingest
    from baler.single.app import App, make_server

    ingest._known_points.clear()
    app = App(tmp_path / "baler", graph_in_memory=True)
    srv = S.bind(lambda port: make_server(app, "127.0.0.1", port))
    yield app
    srv.server_close()
    app.close()


def test_obix_finds_the_config_tree_and_keeps_identification_fields(served, obix):
    app = served
    poll, _ = _obix_conn(app, obix, items="config/Drivers/** | jace")
    out = poll()
    assert out["ok"] and out["rows"] == 4 and "warning" not in out, out
    sat = _tags(app, "urn:point:obix/jace/jace.BacnetNetwork.AHU_1.points.SupplyAirTemp")
    assert sat["dis"] == "Supply Air Temp" and sat["niagaraDisplay"] == "55.2 °F {ok}" and sat["unit"] == "fahrenheit"
    assert sat["niagaraName"] == "SupplyAirTemp" and sat["niagaraNetwork"] == "BacnetNetwork" and sat["niagaraDevice"] == "AHU 1"
    assert sat["niagaraParent"] == "/Drivers/BacnetNetwork/AHU 1/points"
    assert (sat["minVal"], sat["maxVal"], sat["precision"]) == (-40.0, 250.0, 1.0)
    assert sat["obixHref"] == "config/Drivers/BacnetNetwork/AHU$201/points/SupplyAirTemp/"
    fan = _tags(app, "urn:point:obix/jace/jace.BacnetNetwork.AHU_1.points.FanStatus")
    assert fan["enum"] == "Off,On" and fan["dis"] == "Fan Status"
    mode = _tags(app, "urn:point:obix/jace/jace.BacnetNetwork.AHU_1.points.Mode")
    assert mode["enum"] == "Auto,Occupied,Unoccupied"
    meter = _tags(app, "urn:point:obix/jace/jace.LonNetwork.Meter_3.points.kWh")
    assert meter["niagaraDevice"] == "Meter 3" and meter["niagaraNetwork"] == "LonNetwork"
    n = len(obix.requests)
    assert poll()["rows"] == 4 and len(obix.requests) - n == 4  # found once: the next poll reads, it doesn't walk
    assert obix.writes == []


def test_obix_history_backfill_from_a_date_then_catch_up(served, obix):
    app = served
    pt = obix.points[0]
    first = pt.history[0][0]
    since = datetime.fromtimestamp(first + 86400, timezone.utc).date()
    poll, _ = _obix_conn(app, obix, items="histories/** | log", since=since.isoformat())
    out = poll()
    assert out["ok"], out
    got = _his(app, "urn:point:obix/jace/log.demoStation.SupplyAirTemp")
    lo = datetime(since.year, since.month, since.day, tzinfo=timezone.utc).timestamp()
    assert got and min(t for t, _ in got) >= lo * 1000 and len(got) == sum(1 for t, _ in pt.history if t >= lo)
    pt.history += [(pt.history[-1][0] + 900, 999.0)]
    assert poll()["rows"] == 1  # only the new record (start is inclusive, oBIX 1.1 §14.2.1: the one held is dropped)
    assert _his(app, "urn:point:obix/jace/log.demoStation.SupplyAirTemp")[-1][1] == 999.0
    assert _tags(app, "urn:point:obix/jace/log.demoStation.SupplyAirTemp")["obixIs"] == "obix:History"


def test_obix_values_through_a_watch_with_its_lease(served, obix):
    app = served
    poll, _c = _obix_conn(app, obix, items="config/Drivers/BacnetNetwork/** | ahu", watch=True, lease_s=120)
    assert poll()["rows"] == 3  # the first poll learns which items are values (GET each)
    assert poll()["rows"] == 3 and len(obix.watches) == 1  # a watch is made, its lease set, the values added
    w = obix.watches["w1"]
    assert w["lease"] == 120 and len(w["hrefs"]) == 3
    n = len(obix.requests)
    assert poll()["rows"] == 0 and len(obix.requests) - n == 1  # nothing changed: one pollChanges, no rows
    obix.points[0].val = 60.0
    assert poll()["rows"] == 1
    w["expires"] = 0  # the station dropped it (BadUriErr, oBIX 1.1 §12.4.5): made again
    out = poll()
    assert out["ok"] and len(obix.watches) == 2, out
    assert obix.writes == []  # the lease PUT is the only write, to the watch Baler made
    assert [m for m, p in obix.requests if m == "PUT"] == ["PUT", "PUT"]


def test_obix_watch_with_its_lease_put_refused_keeps_the_stations_lease(served):
    """A read-only account may be refused the lease PUT (403): the watch is still used, with the station's
    own lease, and the PUT isn't sent again; no watch is left behind (review finding 1)."""
    ob = S.example_obix(lease_put_status=403)
    try:
        poll, _ = _obix_conn(served, ob, items="config/Drivers/BacnetNetwork/** | ahu", watch=True, lease_s=120)
        assert poll()["rows"] == 3
        out = poll()
        assert out["ok"] and out["rows"] == 3 and "warning" not in out, out
        assert poll()["ok"] and len(ob.watches) == 1 and ob.open_watches() == ["w1"]
        assert ob.watches["w1"]["lease"] == ob.lease_s  # the station's own
        assert [m for m, _ in ob.requests if m == "PUT"] == ["PUT"]  # tried once, not on every watch
    finally:
        ob.stop()


def test_obix_watch_that_fails_after_it_is_made_is_deleted(served):
    """A watch Baler made but couldn't use (add refused) is deleted, not left open on every poll."""
    ob = S.example_obix(failing_ops={"add"})
    try:
        poll, _ = _obix_conn(served, ob, items="config/Drivers/BacnetNetwork/** | ahu", watch=True, lease_s=120)
        poll()
        for _ in range(3):
            poll()
        assert len(ob.watches) >= 3 and ob.open_watches() == []
    finally:
        ob.stop()


@pytest.mark.parametrize("display", ["Unknown object", ""])
def test_obix_dropped_watch_is_known_by_its_contract_not_its_wording(served, display):
    """The station's wording for a dropped watch is its own: the err's `is` (obix:BadUriErr) decides (finding 8)."""
    ob = S.example_obix(gone_display=display)
    try:
        poll, _ = _obix_conn(served, ob, items="config/Drivers/BacnetNetwork/** | ahu", watch=True, lease_s=120)
        poll()
        assert poll()["rows"] == 3 and len(ob.watches) == 1
        ob.watches["w1"]["expires"] = 0
        out = poll()
        assert out["ok"] and "warning" not in out and len(ob.watches) == 2, out
    finally:
        ob.stop()


# ------------------------------------------------------------------ nhaystack as a Haystack source

@pytest.mark.parametrize("mode", ["n4-scram", "ax-basic"])
def test_nhaystack_pull_records_history_and_catch_up(tmp_path, mode):
    pytest.importorskip("openhay")
    from baler.single import pull

    app = _app(tmp_path)
    st = S.example_station(mode, show_linked_histories=True)  # axHistoryRef shown: renames can be found
    try:
        rep = tmp_path / "pull.md"
        since = datetime.now(timezone.utc) - timedelta(days=5)
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep) == 0
        o = json.loads(rep.with_suffix(".json").read_text())
        # each linked history is listed twice by the station (point and H. record): pulled once, through its point
        assert o["discovery"]["points"] == 8 and o["pulled"]["records"]["point"] == 8
        assert any("5 history records left out" in n for n in o["discovery"]["notes"])
        assert o["pulled"]["history_points"] == 6  # 7 histories, one without a tz
        assert ("SCRAM-SHA-256 (" in o["sign_in"]) == (mode == "n4-scram")
        sat_id = "C.Drivers.BacnetNetwork.AHU-1.points.SupplyAirTemp"
        sat_uri = f"urn:point:haystack/jace/{sat_id}"
        held = _his(app, sat_uri)
        assert len(held) == 288 and held[0][1] == 50.0
        # the no-tz point: listed, not fatal (HServer.java:302-306)
        assert "tz" in o["history_problems"]["C.Drivers.BacnetNetwork.Boiler.points.HWS"]
        # identification fields on the record
        r = _tags(app, sat_uri)
        assert r["niagaraDevice"] == "AHU 1" and r["niagaraNetwork"] == "BacnetNetwork" and r["niagaraName"] == "SupplyAirTemp"
        assert r["axSlotPath"] == "slot:/Drivers/BacnetNetwork/AHU$201/points/SupplyAirTemp" and r["navName"] == "SupplyAirTemp"
        assert (r["minVal"], r["maxVal"], r["unit"]) == (-40.0, 250.0, "°F")
        assert ("n4SlotPath" in r) == (mode != "ax-basic")
        fan_uri = sat_uri.replace('SupplyAirTemp', 'FanStatus')
        fan = _tags(app, fan_uri)
        assert fan["enum"] == "off,on" and fan["hisInterpolate"] == "cov"
        assert [v for _, v in _his(app, fan_uri)][:2] == [True, False]
        # suggestions for untagged points only, labelled
        s = o["suggestions"]
        assert sat_id in s and "Supply_Air_Temperature_Sensor" in s[sat_id]["suggested_brick_classes"]
        assert "not applied" in s[sat_id]["note"] and "C.Drivers.BacnetNetwork.VAV~2d3.points.ZoneTemp" not in s
        assert "suggestions only" in rep.read_text()
        # catch-up: a new sample arrives, and only what's new is read (plus the overlap)
        comp = next(c for c in st.comps if c.slot.endswith("SupplyAirTemp"))
        new_t = comp.his[-1][0] + 1  # the stand-in's last record is the current quarter hour: just after it, not in the future
        while time.time() < new_t + 0.5:
            time.sleep(0.1)
        comp.his.append((new_t, 999.0))
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep, overlap_s=0) == 0
        o2 = json.loads(rep.with_suffix(".json").read_text())
        held2 = _his(app, sat_uri)
        assert len(held2) == 289 and held2[-1][1] == 999.0
        assert o2["pulled"]["samples"] < 10
        # a renamed slot: a new id, reported as a likely rename (ids are the slot path, readme §6)
        st.rename(comp.slot, comp.slot.replace("SupplyAirTemp", "SAT"))
        pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
        o3 = json.loads(rep.with_suffix(".json").read_text())
        assert o3["renamed"] == [{"was": sat_id, "now": sat_id.replace("SupplyAirTemp", "SAT"), "history": "H.demoStation.SupplyAirTemp",
                                  "note": o3["renamed"][0]["note"]}]
        assert st.writes == []
    finally:
        st.stop()
        app.close()


def test_nhaystack_default_station_shows_no_linked_histories_so_renames_are_not_found(tmp_path):
    """showLinkedHistories is off by default (BNHaystackService.java:50): no axHistoryRef, no H. record for a
    point's history. A rename then can't be tied to the old id, and the report says so (review finding 5)."""
    pytest.importorskip("openhay")
    from baler.single import pull

    app = _app(tmp_path)
    st = S.example_station("n4-scram")
    try:
        c = N.NHaystack(st.url, "reader", "station-pw")
        recs = N.discover(c)
        assert not any("axHistoryRef" in r for r in recs.values())
        assert {k for k in recs if k.startswith("H.")} == {"H.demoStation.OAT_Log", "H.demoStation.AuditHistory"}
        rep = tmp_path / "pull.md"
        since = datetime.now(timezone.utc) - timedelta(days=5)
        pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
        comp = next(c for c in st.comps if c.slot.endswith("SupplyAirTemp"))
        st.rename(comp.slot, comp.slot.replace("SupplyAirTemp", "SAT"))
        pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
        o = json.loads(rep.with_suffix(".json").read_text())
        assert o["renamed"] == [] and "can't be detected" in o["rename_detection"]
        assert "showLinkedHistories is off" in rep.read_text()
    finally:
        st.stop()
        app.close()


@pytest.mark.parametrize("exc", [RuntimeError("odd"), TypeError("odd"), AttributeError("odd"), N.Limit("odd")])
def test_the_niagara_probe_never_stops_an_ordinary_pull(station, monkeypatch, exc):
    """The probe runs before every Haystack pull: anything it doesn't expect means "not Niagara"."""
    from baler.single import niagara_pull

    def boom(self):
        raise exc
    monkeypatch.setattr(N.NHaystack, "login", boom)
    assert niagara_pull.probe(station.url, "reader", "station-pw") is None


def test_nhaystack_history_windows_take_a_boundary_sample_once(monkeypatch):
    """Windows meet at their ends; a sample exactly there is written once, not by both windows."""
    from baler import ingest
    from baler.single import niagara_pull

    start = 1_700_000_000.0
    edge = start + niagara_pull.HIS_WINDOW_DAYS * 86400
    samples = [(start, 1.0), (edge - 900, 2.0), (edge, 3.0), (edge + 900, 4.0)]

    class Client:
        def his_read(self, rid, rng):  # dates padded a day each side: every sample, every time
            return samples
    written = []
    monkeypatch.setattr(ingest, "ingest_readings", lambda store, conn, got: written.extend(got) or len(got))
    n, last = niagara_pull._history(Client(), None, None, "t", "x", start, edge + 3600)
    assert [ts for _, _, ts in written] == [start, edge - 900, edge, edge + 900] and n == 4 and last == edge + 900


def test_a_haystack_tz_name_never_maps_to_a_posix_or_right_zone(monkeypatch):
    from baler.single import niagara_pull

    monkeypatch.setattr(niagara_pull, "_ZONES", {})
    monkeypatch.setattr(niagara_pull, "available_timezones",
                        lambda: ["right/America/New_York", "posix/America/New_York", "America/New_York", "Etc/GMT+5"])
    assert niagara_pull.zone("New_York").key == "America/New_York" and niagara_pull.zone("GMT+5").key == "Etc/GMT+5"


def test_nhaystack_discovery_through_nav_when_read_fails(tmp_path):
    st = S.example_station("n4-scram", read_broken=True)
    try:
        c = N.NHaystack(st.url, "reader", "station-pw")
        notes: list = []
        recs = N.discover(c, notes=notes)
        assert "read point failed" in notes[0]
        # his:/ gives the history-only logs; sep:/ the one point in a site-equip tree; the component tree the
        # driver points, the one with no history (Mode) included (review finding 6). The S. point isn't listed
        # again under the C. id the component tree gives it.
        assert set(recs) == {"H.demoStation.OAT_Log", "H.demoStation.AuditHistory", "S.Building-1.AHU-2.SAT",
                             "C.Drivers.BacnetNetwork.AHU-1.points.SupplyAirTemp", "C.Drivers.BacnetNetwork.AHU-1.points.FanStatus",
                             "C.Drivers.BacnetNetwork.AHU-1.points.Mode", "C.Drivers.BacnetNetwork.VAV~2d3.points.ZoneTemp",
                             "C.Drivers.BacnetNetwork.Boiler.points.HWS"}
        assert recs["C.Drivers.BacnetNetwork.AHU-1.points.Mode"]["kind"] == "Str"  # the whole record, from the nav row
        # within its budget: points' own navIds aren't followed, and a small budget says where it stopped
        n = sum(1 for _, op in st.requests if op == "nav")
        assert n == 18, n  # root, 3 in sep:/, 2 in his:/, 12 folders in slot:/; none of the 6 points' own navIds
        notes = []
        assert len(N.discover(c, max_nav=3, notes=notes)) < 9 and "nav walk stopped after 3 requests" in notes[-1]
        # with read working, the component tree isn't walked: read already lists every point
        ok = S.example_station("n4-scram")
        try:
            c2 = N.NHaystack(ok.url, "reader", "station-pw")
            N.discover(c2)
            assert sum(1 for _, op in ok.requests if op == "nav") == 6  # root, 3 in sep:/, 2 in his:/; no slot:/
        finally:
            ok.stop()
    finally:
        st.stop()


def test_the_stand_ins_yesterday_is_whole_just_after_local_midnight(monkeypatch):
    """At 00:05 New York time yesterday's last record (00:00, the range's inclusive end) is already
    there: the station owner's check counts 96 for it (Dec 23: it read 95 in a suite run at 05:08 UTC)."""
    from datetime import datetime as real_dt
    from zoneinfo import ZoneInfo

    at = real_dt(2026, 12, 23, 0, 5, tzinfo=ZoneInfo("America/New_York")).timestamp()
    monkeypatch.setattr(S.time, "time", lambda: at)

    class Pinned(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt.fromtimestamp(at, tz)
    monkeypatch.setattr(S, "datetime", Pinned)
    st = S.example_station("n4-basic")
    try:
        comp = next(c for c in st.comps if c.slot.endswith("SupplyAirTemp"))
        start, end = st.range("yesterday", comp.tz)
        assert sum(1 for t, _ in comp.his if start < t <= end) == 96
    finally:
        st.stop()


# ------------------------------------------------------------------ the station owner's check

def test_check_reads_both_routes_and_writes_nothing(both, tmp_path):
    from baler.single import niagara_check as C

    text = C.Check(both.url, "reader", "station-pw", time_limit=60).run()
    assert "Sign-in: worked, HTTP Basic" in text  # oBIX
    assert "Sign-in: worked, HTTP Basic (the station did not offer" in text  # nhaystack on an N4 taking Basic only
    assert "productName=Niagara 4" in text and "moduleName=nhaystack" in text
    assert "Points seen under config: 4" in text and "Points seen: 8" in text
    assert "One day of history" in text and "96 records" in text, text
    assert text.count("deleted") >= 1 and "closed" in text
    assert both.writes == [] and both.open_watches() == []
    assert "Writes: none" in text
    # the unexpected answers are kept whole: the HELLO that N4 answered with a 500, and the no-tz hisRead
    assert "wrong 4-byte ending" in text and "Rec missing or invalid 'tz' tag" in text


def test_check_report_hides_the_building_unless_asked(both):
    from baler.single import niagara_check as C

    text = C.Check(both.url, "reader", "station-pw", time_limit=60).run()
    port = both.url.rsplit(":", 1)[1]
    for secret in ("127.0.0.1", port, "reader", "station-pw", "demoStation", "SupplyAirTemp", "AHU$201", "AHU-1", "AHU 1",
                   "Supply Air Temp", "55.2", "OAT_Log", "niagara_session=", "cmVhZGVy"):
        assert secret not in text.replace("niagara_session=<stripped>", ""), secret
    assert "<station-address-1>" in text and "<user-1>" in text and "BacnetNetwork" in text  # protocol words stay
    kept = C.Check(both.url, "reader", "station-pw", keep=True, time_limit=60).run()
    assert "SupplyAirTemp" in kept and "127.0.0.1" in kept and "station-pw" not in kept and "demoStation" in kept


@pytest.mark.parametrize("bend", ["obix-timestamp", "ops-as-a-list", "hayson-without-val", "scram-without-salt"])
def test_check_writes_a_report_whatever_the_station_answers(bend, monkeypatch):
    """Well-formed answers the client didn't expect are reported as not understood, with the exchange kept;
    the run goes on, closes its watches and writes its report (review finding 2)."""
    import re

    from baler.single import niagara_check as C

    st = S.Station(S.example_station("n4-scram" if bend == "scram-without-salt" else "n4-basic"),
                   S.example_obix(password="station-pw"))
    real = N.Http.send

    def send(self, method, url, *a, **kw):
        status, h, b = real(self, method, url, *a, **kw)
        if bend == "obix-timestamp" and url.endswith("/query/"):
            b = re.sub(rb'name="timestamp" val="[^"]+"', b'name="timestamp" val="2026-12-21 10:00 EST"', b)
        if bend == "ops-as-a-list" and url.split("?")[0].endswith("/ops"):
            b = b"[]"
        if bend == "hayson-without-val" and "/read?" in url:
            b = b.replace(b'"axType":', b'"odd": {"_kind": "ref"}, "axType":', 1)
        if bend == "scram-without-salt" and "data=" in h.get("WWW-Authenticate", ""):
            h = {**h, "WWW-Authenticate": "SCRAM handshakeToken=x, hash=SHA-256, data=" + N._b64url(b"r=abc,i=10")}
        return status, h, b
    monkeypatch.setattr(N.Http, "send", send)
    try:
        text = C.Check(st.url, "reader", "station-pw", time_limit=60, rate=50).run()
        assert "Baler Niagara check: report" in text and "== nhaystack at" in text
        assert st.open_watches() == []
        if bend == "obix-timestamp":
            assert "2026-12-21 10:00 EST" in text and "0 records" in text
            assert "Sign-in: worked, HTTP Basic (the station did not offer" in text  # nhaystack still checked
        if bend == "ops-as-a-list":
            assert "not a Haystack grid" in text
        if bend == "hayson-without-val":
            assert "Points seen: 8" in text and '{"_kind": "ref"}' in text
        if bend == "scram-without-salt":
            assert "SCRAM answer wasn't understood" in text
    finally:
        st.stop()


def test_check_report_hides_names_the_walk_did_not_finish(monkeypatch):
    """A capped walk, nav folders, history folders, custom tag names and unexpected answers: no name in the
    default report, wherever it came from (review finding 3)."""
    from baler.single import niagara_check as C

    pts = [S.ObixPoint(f"Drivers/BacnetNetwork/SmithHall_AHU{i:02d}/points/SAT", "real", 1.0, "fahrenheit",
                       history=S.series(S.now_floor() - 86400, 900, 96) if i < 5 else None) for i in range(60)]
    hay = S.example_station("n4-basic")
    hay.comps[0].tags = {"smithHallWing": "East"}
    st = S.Station(hay, S.ObixStandIn(points=pts, password="station-pw", station="SmithHallJace"))
    try:
        text = C.Check(st.url, "reader", "station-pw", time_limit=100, rate=50).run()
        assert "walk of" in text and "stopped after" in text  # the walk was capped
        for name in ("SmithHall", "smithHallWing", "East", "Building", "Floor1", "SupplyAirTemp"):
            assert name not in text, name
        assert "other tag names, the station's own" in text
    finally:
        st.stop()
    r = C.Redactor(keep=False)
    j = '{"meta": {"ver": "3.0"}, "rows": [{"id": "r:C.Labs.SmithLab.T1 Smith Lab T1", "dis": "Smith Lab T1", "room": "Lab 204B"}]}'
    x = '<err href="/obix/config/SmithLab/T1/" display="SmithLab T1 is gone"><str name="where" val="Lab 204B"/></err>'
    for body in (j, x):
        r.learn_body(body)
        assert "Smith" not in r.body(body) and "204B" not in r.body(body), r.body(body)


def test_check_over_scram_keeps_no_token_or_proof(tmp_path):
    """The SCRAM session token (Authentication-Info, which has no scheme) and the client proof appear neither
    in the report nor in the log it is made from (review finding 4)."""
    from baler.single import niagara_check as C

    st = S.Station(S.example_station("n4-scram"), S.example_obix(password="station-pw"))
    try:
        chk = C.Check(st.url, "reader", "station-pw", time_limit=60, rate=50)
        text = chk.run()
        assert "SCRAM-SHA-256" in text and "Watch: opened" in text
        log = json.dumps([e for h in chk.https for e in h.tidy_log()], default=str)
        secrets = list(st.hay.tokens) + st.hay.proofs
        assert len(secrets) == 2 and all(secrets)
        for x in [*secrets, "station-pw"]:
            assert x not in text and x not in log, x
        assert "authToken=<stripped>" in log
    finally:
        st.stop()
    assert N.strip_auth("Authentication-Info", "authToken=abc123, hash=SHA-256, data=djEyMw") == \
        "authToken=<stripped>, hash=SHA-256, data=<stripped>"


def test_check_reports_a_redirect_as_a_redirect_not_a_failed_sign_in():
    """An http:// station that sends everything to https:// is a wrong address, not a wrong password."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from baler.single import niagara_check as C

    class Moved(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"https://127.0.0.1{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Moved)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        text = C.Check(f"http://127.0.0.1:{srv.server_address[1]}", "reader", "station-pw", time_limit=20, rate=50).run()
        assert "did not work" not in text and text.count("was redirected (302)") >= 2, text
        assert "--url https://" in text
    finally:
        srv.shutdown()
        srv.server_close()


def test_check_stops_at_the_request_cap_and_still_closes_its_watch(both):
    from baler.single import niagara_check as C

    chk = C.Check(both.url, "reader", "station-pw", time_limit=60, max_requests=24)
    text = chk.run()
    assert "request cap reached" in text and chk.guard.sent <= 24  # the cap is the cap: closing comes out of it
    assert both.open_watches() == [] and both.writes == []


@pytest.mark.parametrize("cap,route", [(23, "obix"), (24, "obix"), (41, "nhaystack")])
def test_check_closes_a_watch_the_cap_cut_short(cap, route):
    """Caps that stop the run after a watch is made and before the check would close it itself: only the
    cleanup (close_all, from the reserve) closes it. With close_all stubbed out these fail."""
    from baler.single import niagara_check as C

    st = S.Station(S.example_station("n4-basic"), S.example_obix(password="station-pw"))
    try:
        chk = C.Check(st.url, "reader", "station-pw", time_limit=60, max_requests=cap, rate=50)
        text = chk.run()
        made = st.obix.watches if route == "obix" else st.hay.watches
        assert made and chk.stopped and "request cap reached" in text, "the cap no longer falls inside the watch: retune"
        assert st.open_watches() == [] and chk.guard.sent <= cap and "Watch NOT closed" not in text
    finally:
        st.stop()


def test_check_closes_its_watch_when_the_time_limit_falls_inside_it():
    """The deadline passes while the station sits on pollRefresh: the watch is still deleted (cleanup may
    pass the deadline, by its own timeout at most)."""
    from baler.single import niagara_check as C

    st = S.Station(S.example_station("n4-basic"), S.example_obix(password="station-pw", op_delay={"pollRefresh": 4}))
    try:
        t = time.monotonic()
        text = C.Check(st.url, "reader", "station-pw", time_limit=2, rate=50).run()
        assert time.monotonic() - t < 10 and "time limit reached" in text
        assert st.obix.watches and st.open_watches() == []
    finally:
        st.stop()


def test_the_request_cap_includes_the_reserve():
    g = N.Guard(max_requests=10, reserve=2)
    for _ in range(8):
        g.admit()
    with pytest.raises(N.Limit, match="request cap reached"):
        g.admit()
    g.admit(cleanup=True)
    g.admit(cleanup=True)
    with pytest.raises(N.Limit):
        g.admit(cleanup=True)
    assert g.sent == 10


def test_check_keeps_to_its_time_limit_on_a_slow_station():
    from baler.single import niagara_check as C

    hay, ob = S.example_station("n4-basic", delay=0.4), S.example_obix(password="station-pw", delay=0.4)
    st = S.Station(hay, ob)
    try:
        t = time.monotonic()
        text = C.Check(st.url, "reader", "station-pw", time_limit=4).run()
        assert time.monotonic() - t < 10 and "time limit reached" in text
        assert st.open_watches() == []
    finally:
        st.stop()


def test_the_rate_cap_spaces_requests(station):
    g = N.Guard(read_only=True, min_gap=0.2)
    c = N.NHaystack(station.url, "reader", "station-pw", N.Http(station.url, g))
    t = time.monotonic()
    c.login()
    for _ in range(4):
        c.about()
    assert g.sent >= 7 and time.monotonic() - t >= 0.2 * (g.sent - 1) - 0.05


def test_check_command_asks_for_the_password_and_takes_it_from_nowhere_else(both, tmp_path, monkeypatch, capsys):
    from baler.single import __main__ as cli

    asked = []
    monkeypatch.setattr("getpass.getpass", lambda prompt="": asked.append(prompt) or "station-pw")
    monkeypatch.setenv("NIAGARA_PASSWORD", "from-env")
    monkeypatch.setenv("BALER_NIAGARA_PASSWORD", "from-env")
    out = tmp_path / "report.txt"
    assert cli.main(["niagara-check", "--url", both.url, "--user", "reader", "--out", str(out)]) == 0
    assert asked and "Sign-in: worked" in out.read_text() and "from-env" not in out.read_text()
    for bad in (["--password", "x"], ["--password-file", "f"]):
        with pytest.raises(SystemExit):
            cli.main(["niagara-check", "--url", both.url, "--user", "reader", *bad])


def test_the_niagara_card_names_the_one_write():
    """oBIX's watch option sets its own watch's lease: the card doesn't claim that nothing writes."""
    html = (ROOT / "src" / "baler" / "single" / "static" / "index.html").read_text()
    card = html.split('id="niagara-card"', 1)[1].split("</section>", 1)[0]
    assert "lease of the watch Baler itself made" in card and "a read-only account may be refused" in card


def test_check_needs_only_the_package():
    code = ("import sys; from baler.single import niagara_check, niagara; "
            "print(sorted(m for m in ('rdflib','openhay','requests','pyoxigraph','numpy') if m in sys.modules))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                       check=True)
    assert r.stdout.strip() == "[]"
    r = subprocess.run([sys.executable, "-m", "baler.single", "niagara-check", "--help"], capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd="/", check=False)
    assert r.returncode == 0 and "--password" not in r.stdout and "asked for" in r.stdout


# ------------------------------------------------------------------ the Connectors panel

def _playwright() -> bool:
    import shutil

    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_niagara_card_in_a_browser(tmp_path):
    """tests/e2e/single_ui_niagara.js: the card suggests a route from two answers, opens that route's notes,
    says what each needs and gives, shows MQTT's topic and payload, and carries the honesty line."""
    pytest.importorskip("pyoxigraph")
    from baler import ingest
    from baler.single.app import App, make_server

    ingest._known_points.clear()
    app = App(tmp_path / "baler", graph_in_memory=True)
    srv = S.bind(lambda port: make_server(app, "127.0.0.1", port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for role in ("admin", "operator"):
            app.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
        r = subprocess.run(["node", str(ROOT / "tests" / "e2e" / "single_ui_niagara.js")], capture_output=True, text=True, timeout=180,
                           env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": "correct-horse-9"}, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.count("ok ") >= 25
    finally:
        srv.shutdown()
        app.close()


# ------------------------------------------------------------------ HTTPS: verified, or pinned by an admin

PW = "correct-horse-9"


@pytest.fixture()
def certs(tmp_path):
    """Two self-signed certificates for 127.0.0.1, made now, and a server context serving the first; loading
    the second into it changes what the next connection is shown (a station whose certificate changed)."""
    import ssl

    from baler.single import tls

    a, b = (tls.self_signed(tmp_path / n, ["127.0.0.1", "jace.test"]) for n in ("a", "b"))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*a)
    return ctx, a, b, tls.fingerprint(a[0]), tls.fingerprint(b[0])


@pytest.fixture()
def web(tmp_path):
    """The app served on loopback, with an admin and an operator signed in."""
    pytest.importorskip("pyoxigraph")
    requests = pytest.importorskip("requests")
    from baler import ingest
    from baler.single.app import App, make_server

    ingest._known_points.clear()
    app = App(tmp_path / "baler", graph_in_memory=True)
    srv = S.bind(lambda port: make_server(app, "127.0.0.1", port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    hdr = {}
    for role in ("admin", "operator"):
        app.accounts.create_user(f"{role}@example.com", PW, role)
        tok = requests.post(base + "/auth/login", json={"email": f"{role}@example.com", "password": PW}, timeout=30).json()["token"]
        hdr[role] = {"Authorization": f"Bearer {tok}"}
    yield app, base, hdr
    srv.shutdown()
    srv.server_close()
    app.close()


def _audit(app, action, n=1):
    """The audit rows of `action`, once there are `n` (a refusal is audited just after its 403 is sent)."""
    for _ in range(50):
        with app.pool.connection() as conn:
            rows = conn.execute("SELECT who, target, detail, ok, error FROM connector_audit WHERE action = ? ORDER BY id",
                                (action,)).fetchall()
        if len(rows) >= n:
            break
        time.sleep(0.05)
    return rows


def test_obix_https_refused_by_default_then_pinned_by_an_admin_then_refused_when_it_changes(web, certs):
    import requests

    from baler.single import fieldconn

    app, base, hdr = web
    ctx, _a, b, fp_a, fp_b = certs
    ob = S.example_obix(tls=ctx)
    try:
        assert ob.url.startswith("https://")
        poll, c = _obix_conn(app, ob, items="histories/** | log")
        # verified by default: a self-signed certificate is refused before anything is sent, its fingerprint shown
        out = poll()
        assert not out["ok"] and "CertRefused" in out["error"] and fp_a in out["error"] and "Nothing was sent" in out["error"]
        assert "self-signed" in out["error"] and "expires" in out["error"]
        assert ob.requests == []
        # an operator may not accept it: refused, audited, nothing stored
        r = requests.post(f"{base}/connectors/sources/{c['id']}/pin", json={"fingerprint": fp_a}, headers=hdr["operator"], timeout=30)
        assert r.status_code == 403
        assert _audit(app, "source pin")[-1][3] == 0 and "tls_pin" not in fieldconn.one(app, c["id"])["settings"]
        # nor a malformed fingerprint, from an admin
        r = requests.post(f"{base}/connectors/sources/{c['id']}/pin", json={"fingerprint": "AB:CD"}, headers=hdr["admin"], timeout=30)
        assert r.status_code == 400 and "64 hex" in r.json()["error"]
        # an admin accepts it (any case, colons or none): stored with the connection, audited
        r = requests.post(f"{base}/connectors/sources/{c['id']}/pin", json={"fingerprint": fp_a.replace(":", "").lower()},
                          headers=hdr["admin"], timeout=30)
        assert r.status_code == 200 and r.json()["settings"]["tls_pin"] == fp_a
        who, target, detail, ok, _ = _audit(app, "source pin")[-1]
        assert (who, target, ok) == ("admin@example.com", "obix:jace", 1) and json.loads(detail) == {"before": None, "after": fp_a}
        out = poll()
        assert out["ok"] and out["rows"] > 0, out
        # a save keeps the accepted certificate (the server is the same), and can't set one itself
        c2, _ = fieldconn.prepare(app, {"id": c["id"], "settings": {"url": ob.url, "username": "reader", "items": "histories/** | log",
                                                                   "tls_pin": fp_b}})
        assert c2["settings"]["tls_pin"] == fp_a
        # the station now presents another certificate: refused, both fingerprints named, nothing sent
        ctx.load_cert_chain(*b)
        n = len(ob.requests)
        out = poll()
        assert not out["ok"] and "WARNING" in out["error"] and fp_a in out["error"] and fp_b in out["error"], out
        assert len(ob.requests) == n
        listed = requests.get(f"{base}/connectors/sources", headers=hdr["admin"], timeout=30).json()["connections"][0]
        assert listed["health"] == "failing" and fp_b in listed["last_error"]
    finally:
        ob.stop()


def test_obix_connection_saved_with_verify_tls_off_is_refused_until_a_fingerprint_is_accepted(served, certs):
    from baler.single import fieldconn

    app = served
    ctx, _a, _b, fp_a, _ = certs
    ob = S.example_obix(tls=ctx)
    try:
        poll, c = _obix_conn(app, ob, items="histories/** | log")
        # as a connection saved before pinning existed has it
        with app.pool.connection() as conn:
            conn.execute("UPDATE field_connections SET settings = ? WHERE id = ?",
                         (json.dumps({**c["settings"], "verify_tls": False}), c["id"]))
        out = poll()
        assert not out["ok"] and "verify_tls" in out["error"] and "no longer honoured" in out["error"] and fp_a in out["error"]
        assert ob.requests == []
        # saving it again says so, and keeps no verify_tls
        c2, _ = fieldconn.prepare(app, {"id": c["id"], "settings": {**c["settings"], "verify_tls": False}})
        assert "verify_tls" not in c2["settings"] and any("no longer a setting" in n for n in c2["notes"])
        assert not any(f["name"] == "verify_tls" for f in fieldconn.DRIVERS["obix"].fields)
    finally:
        ob.stop()


def test_nhaystack_source_https_refused_with_its_fingerprint_until_pinned(web, certs):
    import requests

    pytest.importorskip("openhay")
    app, base, hdr = web
    ctx, _a, _b, fp_a, _ = certs
    st = S.example_station("n4-basic", tls=ctx)
    try:
        r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30,
                          json={"name": "jace", "url": st.url, "username": "reader", "password": "station-pw",
                                "since": (datetime.now(timezone.utc) - timedelta(days=5)).date().isoformat(),
                                "overlap_s": 7200, "recheck_days": 3})
        assert r.status_code == 200, r.text
        sid = r.json()["id"]
        assert (r.json()["overlap_s"], r.json()["recheck_days"], r.json()["tls_pin"]) == (7200, 3, None)
        assert _audit(app, "source save")[-1][1] == "haystack:jace" and "password" not in _audit(app, "source save")[-1][2]
        out = requests.post(f"{base}/sources/{sid}/run", headers=hdr["admin"], timeout=60).json()
        assert not out["ok"] and "CertRefused" in out["error"] and fp_a in out["error"] and "/sources/<id>/pin" in out["error"]
        assert st.requests == []
        assert requests.post(f"{base}/sources/{sid}/pin", json={"fingerprint": fp_a}, headers=hdr["operator"],
                             timeout=30).status_code == 403
        assert _audit(app, "source pin")[-1][3] == 0
        r = requests.post(f"{base}/sources/{sid}/pin", json={"fingerprint": fp_a}, headers=hdr["admin"], timeout=30)
        assert r.status_code == 200 and r.json()["tls_pin"] == fp_a
        assert json.loads(_audit(app, "source pin")[-1][2]) == {"before": None, "after": fp_a}
        out = requests.post(f"{base}/sources/{sid}/run", headers=hdr["admin"], timeout=60).json()
        assert out["ok"], out
        # a new url drops the accepted certificate, and the stored password isn't sent there: it is asked for again
        moved = {"id": sid, "name": "jace", "url": st.url.replace("127.0.0.1", "localhost"), "username": "reader"}
        r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30, json=moved)
        assert r.status_code == 400 and "enter the password again" in r.json()["error"]
        assert _audit(app, "source save")[-1][3] == 0
        r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30, json={**moved, "password": "station-pw"})
        assert r.status_code == 200 and r.json()["tls_pin"] is None
        moved.pop("url")
        r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30,  # the same url again: the stored one is kept
                          json={**moved, "url": st.url.replace("127.0.0.1", "localhost"), "schedule": "every 1h"})
        assert r.status_code == 200
        # settings are validated
        for bad in ({"overlap_s": -1}, {"overlap_s": "an hour"}, {"recheck_days": 99}, {"overlap_s": 1.5}):
            r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30,
                              json={"id": sid, "name": "jace", "url": st.url, "username": "reader", "password": "station-pw", **bad})
            assert r.status_code == 400, bad
    finally:
        st.stop()


def test_check_refuses_a_self_signed_station_and_shows_the_fingerprint_for_pin(certs, tmp_path, monkeypatch, capsys):
    from baler.single import __main__ as cli
    from baler.single import niagara_check as C

    ctx, _a, _b, fp_a, _ = certs
    st = S.Station(S.example_station("n4-basic"), S.example_obix(password="station-pw"), tls=ctx)
    try:
        text = C.Check(st.url, "reader", "station-pw", time_limit=60).run()
        assert "Certificate refused" in text and fp_a in text and "--pin" in text and "Nothing was sent" in text
        assert st.hay.requests == [] and st.obix.requests == []
        text = C.Check(st.url, "reader", "station-pw", time_limit=60, tls_pin=fp_a).run()
        assert "Sign-in: worked, HTTP Basic" in text and "Certificate refused" not in text
        monkeypatch.setattr("getpass.getpass", lambda prompt="": "station-pw")
        out = tmp_path / "r.txt"
        assert cli.main(["niagara-check", "--url", st.url, "--user", "reader", "--out", str(out), "--pin", fp_a]) == 0
        assert "Sign-in: worked" in out.read_text()
        with pytest.raises(SystemExit):  # no way to turn checking off
            cli.main(["niagara-check", "--url", st.url, "--user", "reader", "--insecure"])
    finally:
        st.stop()


# ------------------------------------------------------------------ late history uploads: the daily re-check

def _late(history: list, hours: float = 26) -> tuple[float, float]:
    """A record put into a history `hours` behind now, between two others (a JACE's late upload)."""
    t = S.now_floor() - hours * 3600 + 450
    history.append((t, 777.0))
    history.sort()
    return t, 777.0


def test_nhaystack_late_upload_is_read_by_the_daily_recheck(tmp_path):
    pytest.importorskip("openhay")
    from baler.single import niagara_pull, pull, sources

    app = _app(tmp_path)
    st = S.example_station("n4-basic")
    rep = tmp_path / "pull.md"
    state = rep.with_suffix(".recheck.json")
    sat_id = "C.Drivers.BacnetNetwork.AHU-1.points.SupplyAirTemp"
    sat_uri = f"urn:point:haystack/jace/{sat_id}"
    since = datetime.now(timezone.utc) - timedelta(days=5)

    def again(due=False):
        if due:
            s = json.loads(state.read_text())
            state.write_text(json.dumps({**s, "at": s["at"] - niagara_pull.RECHECK_EVERY_S}))
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep) == 0
        return json.loads(rep.with_suffix(".json").read_text())["recheck"]

    try:
        rc = again()
        assert not rc["ran"] and "a day after the first pull" in rc["summary"]
        comp = next(c for c in st.comps if c.slot.endswith("SupplyAirTemp"))
        t, _ = _late(comp.his)  # behind the checkpoint by more than the overlap (3600 s)
        assert not again()["ran"]
        assert round(t * 1000) not in dict(_his(app, sat_uri))  # missed by the ordinary pull
        rc = again(due=True)
        day = datetime.fromtimestamp(t, S.ZoneInfo("America/New_York")).date().isoformat()
        assert rc["ran"] and [(r["point"], r["day"], r["station"] - r["held"]) for r in rc["reread"]] == [(sat_id, day, 1)]
        assert rc["summary"].startswith(f"re-read 1 day after late upload ({sat_id} {day})")
        assert dict(_his(app, sat_uri))[round(t * 1000)] == 777.0
        assert "re-read 1 day after late upload" in rep.read_text()
        assert "re-read 1 day after late upload" in sources._summary(rep)  # the source's status (the Jobs tab)
        # nothing grew since: no day is read again; one hisRead a point with a history and a tz
        n = len(st.requests)
        rc = again(due=True)
        assert rc["ran"] and rc["reread"] == [] and "no day had grown" in rc["summary"]
        assert rc["requests"] == rc["histories"] == rc["checked"] == 6
        assert "re-read" not in sources._summary(rep)
        assert st.writes == [] and len(st.requests) > n
    finally:
        st.stop()
        app.close()


def test_nhaystack_recheck_keeps_to_its_request_bound(tmp_path, monkeypatch):
    pytest.importorskip("openhay")
    from baler.single import niagara_pull, pull

    app = _app(tmp_path)
    st = S.example_station("n4-basic")
    rep = tmp_path / "pull.md"
    state = rep.with_suffix(".recheck.json")
    since = datetime.now(timezone.utc) - timedelta(days=5)

    def run(due):
        if due:
            s = json.loads(state.read_text())
            state.write_text(json.dumps({**s, "at": s["at"] - niagara_pull.RECHECK_EVERY_S}))
        n = sum(1 for _, op in st.requests if op == "hisRead")
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep) == 0
        return json.loads(rep.with_suffix(".json").read_text())["recheck"], sum(1 for _, op in st.requests if op == "hisRead") - n

    try:
        monkeypatch.setattr(niagara_pull, "RECHECK_REQUESTS", 2)
        run(False)
        _, plain = run(False)  # hisReads of a run with no re-check
        _late(next(c for c in st.comps if c.slot.endswith("SupplyAirTemp")).his)
        found, cursors = [], []
        for _ in range(3):  # six points, two a day: each is checked once in three days
            rc, used = run(True)
            assert rc["requests"] == 2 and rc["checked"] == 2 and used - plain == 2, rc
            assert any("points left for the next re-check (at most 2 hisReads a day)" in n for n in rc["notes"])
            cursors.append(json.loads(state.read_text())["cursor"])
            found += [r["point"] for r in rc["reread"]]
        assert cursors == [2, 4, 0] and found == ["C.Drivers.BacnetNetwork.AHU-1.points.SupplyAirTemp"]
    finally:
        st.stop()
        app.close()


def _due(app, cid):
    from baler.single import fieldconn

    with app.pool.connection() as conn:
        (raw,) = conn.execute("SELECT state FROM field_connections WHERE id = ?", (cid,)).fetchone()
        s = json.loads(raw)
        s["recheck"]["at"] -= fieldconn.RECHECK_EVERY_S
        conn.execute("UPDATE field_connections SET state = ? WHERE id = ?", (json.dumps(s), cid))


def test_obix_late_upload_is_read_by_the_daily_recheck(served, obix, monkeypatch):
    from baler.single import conn_obix, fieldconn

    app = served
    poll, c = _obix_conn(app, obix, items="histories/** | log")
    uri = "urn:point:obix/jace/log.demoStation.SupplyAirTemp"
    assert poll()["ok"] and "recheck" not in poll()  # the first re-check is a day after the first poll
    t, _ = _late(obix.points[0].history)
    out = poll()
    assert out["ok"] and out["rows"] == 0 and round(t * 1000) not in dict(_his(app, uri))  # behind the newest held
    _due(app, c["id"])
    out = poll()
    day = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
    assert out["ok"] and out["recheck"].startswith(f"re-read 1 day after late upload (log.demoStation.SupplyAirTemp {day})"), out
    assert dict(_his(app, uri))[round(t * 1000)] == 777.0
    assert fieldconn.one(app, c["id"])["recheck"]["summary"] == out["recheck"]  # with the connection's status
    _due(app, c["id"])
    out = poll()
    assert "no day had grown" in out["recheck"] and "2 of 2 histories checked, 2 requests" in out["recheck"]
    # the bound: one query a day, the other history the next day
    monkeypatch.setattr(conn_obix, "RECHECK_REQUESTS", 1)
    n = len(obix.requests)
    _due(app, c["id"])
    out = poll()
    queries = [p for m, p in obix.requests[n:] if m == "POST" and p.endswith("/query/")]
    assert "1 of 2 histories checked, 1 requests" in out["recheck"] and len(queries) == 2 + 1  # 2 for the poll, 1 re-check
    assert obix.writes == []


def test_obix_overlap_is_a_validated_setting_and_reads_late_records_inside_it(served, obix):
    from baler.single import fieldconn

    app = served
    for bad in (-1, "an hour", 8 * 86400, 2.5):
        with pytest.raises(ValueError, match="overlap_s"):
            fieldconn.prepare(app, {"kind": "obix", "name": "x", "settings": {"url": obix.url, "items": "histories/** | log",
                                                                              "overlap_s": bad}})
    with pytest.raises(ValueError, match="recheck_days"):
        fieldconn.prepare(app, {"kind": "obix", "name": "x", "settings": {"url": obix.url, "items": "histories/** | log",
                                                                          "recheck_days": 40}})
    poll, c = _obix_conn(app, obix, items="histories/** | log", overlap_s=7200)
    assert c["settings"]["overlap_s"] == 7200 and c["settings"]["recheck_days"] == 7
    poll()
    t, _ = _late(obix.points[0].history, hours=1)  # an hour behind the newest: inside the overlap
    assert poll()["ok"] and dict(_his(app, "urn:point:obix/jace/log.demoStation.SupplyAirTemp"))[round(t * 1000)] == 777.0


def test_a_pin_on_a_haystack_server_that_isnt_niagara_is_refused_not_ignored(tmp_path, monkeypatch):
    """The pin is honoured by the Niagara client only: a source whose server isn't nhaystack says so, rather than
    going on to a client that would ignore it."""
    from baler.single import niagara_pull, pull

    monkeypatch.setattr(niagara_pull, "probe", lambda *a: None)
    with pytest.raises(RuntimeError, match="Niagara"):
        pull.run(None, "https://127.0.0.1:18999/api", "u", "p", "s", datetime.now(timezone.utc), "point", "site", tmp_path / "r.md",
                 tls_pin="AB" * 32)



# ------------------------------------------------------------------ review of f5c243e

def _min_history(days=8):
    """A 1-minute history covering the last `days` days."""
    t0 = S.now_floor(60) - days * 86400
    return S.series(t0, 60, days * 1440)


def _recheck(ob, names, held_all=True):
    """conn_obix's re-check run directly over the histories `names`, with Baler holding every record."""
    from baler.single import conn_obix

    d = conn_obix.OBIX()
    s = d.check({"url": ob.url, "username": "reader", "items": "histories/** | log"})
    state = {"query": {n: {"href": f"{ob.url}histories/demoStation/{n}/query/", "unit": None} for n in names}}
    hist = {n: next(p.history for p in ob.points if p.path.endswith("/" + n)) for n in names}

    def held(p, a, b):
        return [round(t * 1000) for t, _ in hist[p] if a <= t * 1000 < b] if held_all else []
    return d.recheck(s, {"password": "obix-pw"}, state, held)


def test_obix_recheck_of_a_7_day_1_minute_history_completes_within_the_bound():
    ob = S.ObixStandIn(points=[S.ObixPoint("Drivers/N/points/Fast", history=_min_history())])
    try:
        got, out = _recheck(ob, ["Fast"])
        assert out["checked"] == 1 and out["notes"] == [] and got == [] and out["reread"] == [], out
        assert out["requests"] <= 13  # 10,080 records at 1000 a page, the start record repeated on each
    finally:
        ob.stop()


def test_obix_recheck_cut_by_the_bound_comes_back_to_that_history_first(monkeypatch):
    from baler.single import conn_obix

    pts = [S.ObixPoint("Drivers/N/points/A", history=S.series(S.now_floor() - 2 * 86400, 900, 192)),
           S.ObixPoint("Drivers/N/points/B", history=_min_history())]
    ob = S.ObixStandIn(points=pts)
    try:
        monkeypatch.setattr(conn_obix, "RECHECK_REQUESTS", 5)
        _, out = _recheck(ob, ["A", "B"])
        assert out["checked"] == 1 and out["requests"] == 5 and out["cursor"] == 1, out
        assert out["notes"] == ["1 histories left for the next re-check (at most 5 queries a re-check)"]
    finally:
        ob.stop()


def test_recheck_keeps_to_a_time_budget_and_goes_on_from_its_cursor(tmp_path, monkeypatch):
    pytest.importorskip("openhay")
    from baler.single import conn_obix, niagara_pull, pull

    pts = [S.ObixPoint(f"Drivers/N/points/{n}", history=S.series(S.now_floor() - 2 * 86400, 900, 192)) for n in "ABC"]
    ob = S.ObixStandIn(points=pts)
    try:
        monkeypatch.setattr(conn_obix, "RECHECK_SECONDS", 0)  # past the budget after the first history
        _, out = _recheck(ob, ["A", "B", "C"])
        assert out["checked"] == 1 and out["cursor"] == 1 and "at most 0 s" in out["notes"][0], out
    finally:
        ob.stop()
    monkeypatch.setattr(niagara_pull, "RECHECK_SECONDS", 0)
    app = _app(tmp_path)
    st = S.example_station("n4-basic")
    rep = tmp_path / "pull.md"
    state = rep.with_suffix(".recheck.json")
    try:
        since = datetime.now(timezone.utc) - timedelta(days=5)
        pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
        for cursor in (1, 2):
            s = json.loads(state.read_text())
            state.write_text(json.dumps({**s, "at": s["at"] - niagara_pull.RECHECK_EVERY_S}))
            pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
            rc = json.loads(rep.with_suffix(".json").read_text())["recheck"]
            assert rc["checked"] == 1 and json.loads(state.read_text())["cursor"] == cursor, rc
    finally:
        st.stop()
        app.close()


def test_a_setting_of_infinity_is_refused_and_audited_not_a_server_error(web):
    import requests

    from baler.single import fieldconn

    app, base, hdr = web
    for v in ("1e999", "inf", float("inf"), "nan"):
        with pytest.raises(ValueError, match="whole number"):
            fieldconn.whole(v, "overlap_s", 0, 10, 0)
    r = requests.post(f"{base}/sources", headers=hdr["admin"], timeout=30,
                      json={"name": "s", "url": "http://127.0.0.1:18999/api", "username": "u", "password": "p", "overlap_s": "1e999"})
    assert r.status_code == 400 and "overlap_s" in r.json()["error"]
    assert _audit(app, "source save")[-1][3] == 0
    body = json.dumps({"kind": "obix", "name": "j", "settings": {"url": "http://127.0.0.1:18999/obix/", "items": "histories/** | log",
                                                                  "recheck_days": float("inf")}})  # JSON's Infinity, as Python writes it
    r = requests.post(f"{base}/connectors/sources", headers={**hdr["admin"], "Content-Type": "application/json"}, timeout=30, data=body)
    assert r.status_code == 400 and "recheck_days" in r.json()["error"]
    assert _audit(app, "source save")[-1][3] == 0 and _audit(app, "source save")[-1][1] == "obix:j"


def test_a_failing_recheck_is_said_and_does_not_fail_a_good_pull(tmp_path, monkeypatch):
    pytest.importorskip("openhay")
    from baler.single import niagara_pull, pull, sources

    app = _app(tmp_path)
    st = S.example_station("n4-basic")
    rep = tmp_path / "pull.md"
    state = rep.with_suffix(".recheck.json")
    since = datetime.now(timezone.utc) - timedelta(days=5)
    try:
        pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep)
        state.write_text('{"at": 1')  # half-written
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep) == 0
        assert isinstance(json.loads(state.read_text())["at"], float)  # started afresh, written whole
        assert not list(tmp_path.glob("*.tmp"))

        def boom(*a, **kw):
            raise RuntimeError("disk full")
        monkeypatch.setattr(niagara_pull, "recheck", boom)
        assert pull.run(app, st.url, "reader", "station-pw", "jace", since, "point", "site or equip", rep) == 0
        assert json.loads(rep.with_suffix(".json").read_text())["recheck"]["summary"] == "re-check failed: RuntimeError: disk full"
        assert "re-check failed: RuntimeError: disk full" in sources._summary(rep) and "re-check failed" in rep.read_text()
    finally:
        st.stop()
        app.close()


def test_the_probe_leaves_a_certificate_it_cannot_verify_to_the_ordinary_client(certs, tmp_path, monkeypatch):
    """No pin: a certificate the system store refuses may be one requests trusts (certifi, REQUESTS_CA_BUNDLE),
    so the probe says "not Niagara" and the ordinary client decides; with a pin, a refusal is raised."""
    pytest.importorskip("openhay")
    from baler import haystack_client
    from baler.single import niagara_pull, pull

    ctx, (cert_a, _), _b, fp_a, fp_b = certs
    st = S.example_station("n4-basic", tls=ctx)
    try:
        refused = []
        assert niagara_pull.probe(st.url, "reader", "station-pw", refused=refused) is None
        assert len(refused) == 1 and refused[0].presented == fp_a
        with pytest.raises(N.tlspin.CertRefused, match="WARNING"):
            niagara_pull.probe(st.url, "reader", "station-pw", tls_pin=fp_b)

        class Reached(Exception):
            pass

        def client(*a, **kw):
            raise Reached
        monkeypatch.setattr(haystack_client, "HaystackClient", client)
        since = datetime.now(timezone.utc)
        with pytest.raises(N.tlspin.CertRefused, match=fp_a):  # neither client trusts it: the fingerprint is shown
            pull.run(None, st.url, "reader", "station-pw", "s", since, "point", "site", tmp_path / "r.md")
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert_a))  # the ordinary client trusts it: it goes on
        with pytest.raises(Reached):
            pull.run(None, st.url, "reader", "station-pw", "s", since, "point", "site", tmp_path / "r.md")
    finally:
        st.stop()


def test_a_refused_certificate_behind_a_proxy_is_the_stations_not_the_proxys(certs, monkeypatch):
    import select
    import socket
    import socketserver
    import urllib.error
    import urllib.request

    ctx, _a, _b, fp_a, _ = certs
    ob = S.example_obix(tls=ctx)

    class Tunnel(socketserver.BaseRequestHandler):  # an HTTP CONNECT proxy, as many sites have
        def handle(self):
            head = b""
            while b"\r\n\r\n" not in head:
                head += self.request.recv(4096)
            host, port = head.split(b" ")[1].decode().rsplit(":", 1)
            with socket.create_connection((host, int(port))) as up:
                self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                socks = [self.request, up]
                while True:
                    ready, _, _ = select.select(socks, [], [], 5)
                    if not ready:
                        return
                    for r in ready:
                        data = r.recv(65536)
                        if not data:
                            return
                        (up if r is self.request else self.request).sendall(data)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address, daemon_threads = True, True
    proxy = S.bind(lambda port: Server(("127.0.0.1", port), Tunnel))
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": f"http://127.0.0.1:{proxy.server_address[1]}"}),
                                             N.tlspin.Handler(None))
        with pytest.raises(urllib.error.URLError) as e:
            opener.open(ob.url, timeout=15)
        refused = N.tlspin.unwrap(e.value)
        assert refused is not None and refused.presented == fp_a and "through the proxy" in str(refused), e.value
        assert ob.requests == []
    finally:
        proxy.shutdown()
        proxy.server_close()
        ob.stop()
