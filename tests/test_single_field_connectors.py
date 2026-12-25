"""Polled field connectors (baler.single.fieldconn): SQL, OPC UA, SNMP and oBIX, each against a
local server or mock on 127.0.0.1 only. Mapping onto points, incremental polls (nothing twice,
nothing skipped, across a restart), a failure as health and not a crash, roles and audit, and each
kind's row in the sources panel in a browser (tests/e2e/single_ui_field_sources.js)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from baler.single import fieldconn

PW = "correct-horse-9"


def _serve(data):
    from baler import ingest
    from baler.single.app import App, make_server

    ingest._known_points.clear()  # process-wide: another test's points (same names) would skip identification
    app = App(data, graph_in_memory=True)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return app, srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture()
def node(tmp_path):
    from baler import ingest

    ingest._known_points.clear()
    app, srv, base = _serve(tmp_path / "baler")
    for role in ("admin", "operator", "viewer"):
        app.accounts.create_user(f"{role}@example.com", PW, role)
    tokens = {}

    def hdr(role="admin"):
        if role not in tokens:
            tokens[role] = requests.post(base + "/auth/login", json={"email": f"{role}@example.com", "password": PW}).json()["token"]
        return {"Authorization": f"Bearer {tokens[role]}"}
    yield app, base, hdr
    srv.shutdown()
    app.close()


def _his(app, uri):
    from baler.single import history as hist

    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, uri)
    return list(zip((int(t) for t in ts), list(vals)))


def _conn(base, hdr, body, role="admin"):
    r = requests.post(base + "/connectors/sources", headers=hdr(role), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _poll(base, hdr, cid, role="operator"):
    r = requests.post(base + f"/connectors/sources/{cid}/poll", headers=hdr(role))
    assert r.status_code == 200, r.text
    return r.json()


def _audit(base, hdr):
    return requests.get(base + "/connectors/audit?limit=200", headers=hdr()).json()["rows"]


# ------------------------------------------------------------------ the shared part

def test_items_are_lines_or_objects_and_names_are_point_safe():
    got = fieldconn.items("# a comment\n1.3.6.1.2.1.1.3.0 | uptime | s\nns=2;s=Zone Temp\n")
    # label: the name as written, kept for the point's identification (navName) before it is made id-safe
    assert got == [{"address": "1.3.6.1.2.1.1.3.0", "point": "uptime", "label": "uptime", "unit": "s"},
                   {"address": "ns=2;s=Zone Temp", "point": "ns_2_s_Zone_Temp", "label": "ns=2;s=Zone Temp",
                    "unit": None}]
    with pytest.raises(ValueError, match="same point name"):
        fieldconn.items("a | x\nb | x")
    with pytest.raises(ValueError, match="items are lines"):
        fieldconn.items([{"point": "x"}])


# ------------------------------------------------------------------ SQL

def _meter_db(path: Path, rows):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS readings (meter TEXT, ts TEXT, kwh REAL, unit TEXT)")
    db.executemany("INSERT INTO readings VALUES (?,?,?,?)", rows)
    db.commit()
    db.close()


def test_sql_maps_rows_onto_points_in_utc(node, tmp_path):
    app, base, hdr = node
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01 00:00:00", 10.0, "kWh"), ("M2", "2026-03-01 00:00:00", 5, "kWh"),
                                  ("M1", "2026-03-01 00:15:00", 11.5, "kWh"), ("M3", "2026-03-01 00:15:00", 1, None)])
    c = _conn(base, hdr, {"kind": "sql", "name": "Plant DB", "settings": {
        "url": f"sqlite:///{tmp_path}/m.db", "table": "readings", "id_column": "meter", "ts_column": "ts",
        "value_column": "kwh", "unit_column": "unit", "tz": "America/New_York",
        "items": "M1 | main-meter\nM2 | chiller | kW"}})
    assert c["key"] == "plant_db" and c["health"] == "not run yet"
    out = _poll(base, hdr, c["id"])
    assert out["ok"] and out["rows"] == 3  # M3 isn't mapped
    # 00:00 in New York in March (EST) is 05:00 UTC
    t0 = 1772341200000
    assert _his(app, "urn:point:sql/plant_db/main-meter") == [(t0, 10.0), (t0 + 900000, 11.5)]
    assert _his(app, "urn:point:sql/plant_db/chiller") == [(t0, 5.0)]
    assert _his(app, "urn:point:sql/plant_db/M3") == []
    with app.pool.connection() as conn:
        units = dict(conn.execute("SELECT uri, unit FROM points WHERE uri LIKE 'urn:point:sql/%'").fetchall())
    assert units == {"urn:point:sql/plant_db/main-meter": "kWh", "urn:point:sql/plant_db/chiller": "kWh"}


def _sql_settings(tmp_path, **kw):
    return {"url": f"sqlite:///{tmp_path}/m.db", "table": "readings", "id_column": "meter", "ts_column": "ts",
            "value_column": "kwh", **kw}


def test_sql_polls_from_its_watermark_across_a_restart(tmp_path):
    """Each row read once: a batch is never cut inside one timestamp, nothing is read twice, and a new
    process carries on from the saved watermark (nothing skipped, nothing repeated)."""
    from baler.single import conn_sql

    rows = [(f"M{i % 2}", f"2026-03-01T00:{m:02d}:00Z", float(m), None) for m in range(10) for i in range(2)]
    _meter_db(tmp_path / "m.db", rows)
    data = tmp_path / "baler"
    app, srv, _ = _serve(data)
    c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "meters", "settings": _sql_settings(tmp_path, batch=3)})
    fieldconn.save(app, c, "test")
    full = fieldconn.one(app, c["id"], with_secrets=True)
    real = conn_sql.MAX_BATCHES
    conn_sql.MAX_BATCHES = 1  # one batch a poll: the batch edges are what's tested
    try:
        seen = []
        orig = fieldconn.write

        def spy(app_, c_, readings, state):
            seen.extend((p, ts) for p, _, ts, _ in readings)
            return orig(app_, c_, readings, state)
        fieldconn.write = spy
        assert fieldconn.run(app, full)["rows"] == 2  # 3 rows asked for; the third shares minute 1: cut back
        assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 2
        srv.shutdown()
        app.close()
        app, srv, _ = _serve(data)  # a restart: state comes back from the database
        while fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"]:
            pass
        _meter_db(tmp_path / "m.db", [("M0", "2026-03-01T00:10:00Z", 10.0, None)])
        assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 1
        assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 0
    finally:
        fieldconn.write = orig
        conn_sql.MAX_BATCHES = real
    assert len(seen) == len(set(seen)) == 21  # every row exactly once
    assert len(_his(app, "urn:point:sql/meters/M0")) == 11 and len(_his(app, "urn:point:sql/meters/M1")) == 10
    srv.shutdown()
    app.close()


def test_sql_watermark_and_samples_are_saved_together(tmp_path):
    """A poll whose history write fails leaves the watermark where it was: the rows are read again."""
    from baler.single import history as hist

    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None), ("M1", "2026-03-01T00:01:00Z", 2.0, None)])
    app, srv, _ = _serve(tmp_path / "baler")
    c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "meters", "settings": _sql_settings(tmp_path)})
    fieldconn.save(app, c, "test")
    real = hist._write_point

    def boom(*a, **k):
        raise OSError("disk full")
    hist._write_point = boom
    try:
        out = fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))
    finally:
        hist._write_point = real
    assert not out["ok"] and "disk full" in out["error"]
    assert fieldconn.one(app, c["id"], with_secrets=True)["state"] == {}
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 2
    srv.shutdown()
    app.close()


def test_sql_query_mode_and_its_checks(node, tmp_path):
    app, base, hdr = node
    _meter_db(tmp_path / "m.db", [("M1", "1772323200", 3.0, None), ("M1", "1772323260", 4.0, None)])
    bad = requests.post(base + "/connectors/sources", headers=hdr(), json={"kind": "sql", "name": "q", "settings": {
        "url": f"sqlite:///{tmp_path}/m.db", "query": "DELETE FROM readings"}})
    assert bad.status_code == 400 and "one SELECT" in bad.json()["error"]
    bad = requests.post(base + "/connectors/sources", headers=hdr(), json={"kind": "sql", "name": "q", "settings": {
        "url": f"sqlite:///{tmp_path}/m.db", "query": "SELECT meter, ts, kwh FROM readings"}})
    assert bad.status_code == 400 and ":since" in bad.json()["error"]
    bad = requests.post(base + "/connectors/sources", headers=hdr(), json={"kind": "sql", "name": "q", "settings": {
        "url": f"sqlite:///{tmp_path}/m.db", "table": "readings; drop", "id_column": "meter", "ts_column": "ts",
        "value_column": "kwh"}})
    assert bad.status_code == 400 and "table is a column or table name" in bad.json()["error"]
    c = _conn(base, hdr, {"kind": "sql", "name": "q", "settings": {
        "url": f"sqlite:///{tmp_path}/m.db", "start": "0",
        "query": "SELECT 'meter-' || meter, CAST(ts AS INTEGER) AS t, kwh * 2 FROM readings WHERE CAST(ts AS INTEGER) > :since ORDER BY t"}})
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"]}).json()
    assert t["ok"] and t["sample"][0] == ["meter-M1", 1772323200, 6.0]
    assert _poll(base, hdr, c["id"])["rows"] == 2
    assert _his(app, "urn:point:sql/q/meter-M1") == [(1772323200000, 6.0), (1772323260000, 8.0)]
    assert _poll(base, hdr, c["id"])["rows"] == 0


def test_sql_reads_only(node, tmp_path):
    """The database is opened read-only: a write through the connector's own query path is refused by
    SQLite, and a query that would write fails its poll and changes nothing."""
    from baler.single import conn_sql

    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None)])
    d = conn_sql.DRIVER
    s = d.check(_sql_settings(tmp_path))
    conn, flavour = d._connect(s, {})
    with pytest.raises(sqlite3.OperationalError, match="readonly|read-only"):
        d._fetch(conn, flavour, "INSERT INTO readings VALUES ('x', 'y', 1, NULL) RETURNING meter", {})
    conn.close()
    q = d.check(_sql_settings(tmp_path, query="WITH w AS (SELECT 1) INSERT INTO readings SELECT 'x', :since, 1, NULL "
                                              "RETURNING meter, ts, kwh"))
    with pytest.raises(sqlite3.OperationalError):
        d.poll(q, {}, {})
    assert sqlite3.connect(tmp_path / "m.db").execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 1


def test_sql_refuses_balers_own_data_directory(node, tmp_path):
    """Review 3: the node's own database holds every secret and the token key. Refused by path, through
    .., by a symlink (also one swapped in after the save) and by a hard link."""
    import os

    app, base, hdr = node
    own = Path(app.data).resolve() / "baler.db"
    (tmp_path / "x").mkdir()
    os.symlink(own, tmp_path / "link.db")
    os.link(own, tmp_path / "hard.db")
    q = {"query": "SELECT name, 1, secrets FROM field_connections WHERE :since IS NOT NULL", "start": "0"}
    for url in (f"sqlite:///{own}", f"sqlite:///{tmp_path}/x/../{own.relative_to(tmp_path)}",
                f"sqlite:///{tmp_path}/link.db", f"sqlite:///{tmp_path}/hard.db", f"sqlite:///{own.parent}/graph/x.db"):
        for path in ("/connectors/sources/test", "/connectors/sources"):
            r = requests.post(base + path, headers=hdr(), json={"kind": "sql", "name": "self", "settings": {"url": url, **q}})
            assert r.status_code == 400 and "Baler's own" in r.json()["error"], (url, r.text)
    # saved pointing at an ordinary file, which then becomes a link to the node's database
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None)])
    c = _conn(base, hdr, {"kind": "sql", "name": "swap", "settings": {"url": f"sqlite:///{tmp_path}/swap.db", **q}})
    os.symlink(own, tmp_path / "swap.db")
    out = _poll(base, hdr, c["id"])
    assert out["ok"] is False and "Baler's own" in out["error"]
    assert "TOP" not in json.dumps(out)


def _dst_db(path, rows):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS r (m TEXT, ts TEXT, v REAL)")
    db.executemany("INSERT INTO r VALUES (?,?,?)", rows)
    db.commit()
    db.close()


def test_sql_naive_times_across_the_fall_back_hour(tmp_path):
    """Review 5: America/New_York, 1 November 2026, 02:00 EDT goes back to 01:00 EST. A meter logging
    naive local times writes 01:10 and 01:50 twice; each sample lands at its own UTC instant, none is
    skipped, none written twice, across polls."""
    from baler.single import conn_sql

    db = tmp_path / "dst.db"
    _dst_db(db, [("M", "2026-11-01 00:50:00", 1), ("M", "2026-11-01 01:50:00", 2)])
    d = conn_sql.DRIVER
    s = d.check({"url": f"sqlite:///{db}", "table": "r", "id_column": "m", "ts_column": "ts", "value_column": "v",
                 "tz": "America/New_York"})
    out1, st = d.poll(s, {}, {})
    # an hour later, in standard time, the meter logs 01:10 and 01:50 again, then 02:10
    _dst_db(db, [("M", "2026-11-01 01:10:00", 3), ("M", "2026-11-01 01:50:00", 4), ("M", "2026-11-01 02:10:00", 5)])
    out2, st = d.poll(s, {}, json.loads(json.dumps(st)))  # through JSON, as the database keeps it
    out3, st = d.poll(s, {}, json.loads(json.dumps(st)))
    utc = lambda hm: datetime(2026, 11, 1, *hm, tzinfo=timezone.utc).timestamp()
    got = [(v, e) for _, v, e, _ in out1 + out2]
    assert got == [(1, utc((4, 50))), (2, utc((5, 50))),  # EDT, UTC-4
                   (3, utc((6, 10))), (4, utc((6, 50))), (5, utc((7, 10)))]  # EST, UTC-5
    assert out3 == []
    assert st["epoch"] == utc((7, 10))  # the watermark in UTC


def test_sql_failure_is_health_not_a_crash(node, tmp_path):
    app, base, hdr = node
    c = _conn(base, hdr, {"kind": "sql", "name": "gone", "settings": _sql_settings(tmp_path)})
    assert fieldconn.tick(app) == [c["id"]]  # the scheduled poll: in a thread, the loop carries on
    for _ in range(50):
        got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()["connections"][0]
        if got["health"] != "not run yet":
            break
        threading.Event().wait(0.1)
    assert got["health"] == "failing" and "unable to open database" in got["last_error"]
    assert fieldconn.tick(app) == []  # not due again until its schedule says so
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None)])
    assert _poll(base, hdr, c["id"])["ok"]
    got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()["connections"][0]
    assert got["health"] == "ok" and got["lag_s"] > 0 and got["last_rows"] == 1


def test_roles_secrets_and_audit(node, tmp_path):
    app, base, hdr = node
    body = {"kind": "sql", "name": "pg", "settings": {"url": "postgresql://reader@127.0.0.1:1/x", "table": "t",
                                                      "id_column": "i", "ts_column": "t", "value_column": "v"},
            "secrets": {"password": "s3cret-pw"}}
    assert requests.get(base + "/connectors/sources", headers=hdr("viewer")).status_code == 403
    assert requests.post(base + "/connectors/sources", headers=hdr("operator"), json=body).status_code == 403
    assert requests.post(base + "/connectors/sources/test", headers=hdr("operator"), json=body).status_code == 403
    c = _conn(base, hdr, body)
    assert c["secrets"] == {"password": True}
    listed = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()
    assert "s3cret-pw" not in json.dumps(listed) and "state" not in listed["connections"][0]
    assert {k["kind"] for k in listed["kinds"]} >= {"sql"}
    # a change without the secret keeps it
    _conn(base, hdr, {"id": c["id"], "schedule": "every 5min"})
    assert fieldconn.one(app, c["id"], with_secrets=True)["secrets"] == {"password": "s3cret-pw"}
    # operators may poll (the retry), not browse or delete; a failed poll is health
    assert requests.post(base + f"/connectors/sources/{c['id']}/browse", headers=hdr("operator")).status_code == 403
    assert requests.delete(base + f"/connectors/sources/{c['id']}", headers=hdr("operator")).status_code == 403
    out = _poll(base, hdr, c["id"])
    assert out["ok"] is False and out["error"]
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"]}).json()
    assert t["ok"] is False and t["error"]
    assert requests.delete(base + f"/connectors/sources/{c['id']}", headers=hdr()).status_code == 200
    rows = _audit(base, hdr)
    assert "s3cret-pw" not in json.dumps(rows)
    acts = [(r["who"], r["action"], r["ok"]) for r in rows][::-1]
    assert acts == [("operator@example.com", "source save", False), ("operator@example.com", "source test", False),
                    ("admin@example.com", "source save", True), ("admin@example.com", "source save", True),
                    ("operator@example.com", "source browse", False), ("operator@example.com", "source delete", False),
                    ("operator@example.com", "source poll", False), ("admin@example.com", "source test", False),
                    ("admin@example.com", "source delete", True)]
    assert rows[-3]["detail"]["after"]["secrets"] == {"password": True}


def test_changing_what_is_read_resets_the_watermark(node, tmp_path):
    """Review 8: a change to the table, columns, query, url or items starts the watermark over (and
    says so); a change to the schedule keeps it."""
    app, base, hdr = node
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None), ("M1", "2026-03-01T00:01:00Z", 2.0, None)])
    c = _conn(base, hdr, {"kind": "sql", "name": "m", "settings": _sql_settings(tmp_path)})
    assert _poll(base, hdr, c["id"])["rows"] == 2
    kept = _conn(base, hdr, {"id": c["id"], "schedule": "every 5min"})
    assert "notes" not in kept and _poll(base, hdr, c["id"])["rows"] == 0
    changed = _conn(base, hdr, {"id": c["id"], "settings": _sql_settings(tmp_path, value_column="ts")})
    assert any("watermark was reset" in n for n in changed["notes"])
    assert fieldconn.one(app, c["id"], with_secrets=True)["state"] == {}
    assert _poll(base, hdr, c["id"])["rows"] == 2


def test_a_poll_uses_the_connection_as_it_is_now(tmp_path):
    """Review 10: a poll started from a copy taken earlier (tick's) reads the watermark again once it
    holds the connection, so a poll that finished in between isn't repeated."""
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, None)])
    app, srv, _ = _serve(tmp_path / "baler")
    c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "m", "settings": _sql_settings(tmp_path)})
    fieldconn.save(app, c, "test")
    stale = fieldconn.one(app, c["id"], with_secrets=True)
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 1
    assert fieldconn.run(app, stale)["rows"] == 0
    # and a poll that was under way when the connection was saved doesn't put back the old watermark
    old = fieldconn.one(app, c["id"], with_secrets=True)
    new, _ = fieldconn.prepare(app, {"id": c["id"], "settings": _sql_settings(tmp_path, value_column="ts")})
    fieldconn.save(app, new, "test")
    fieldconn.write(app, old, [], {"wm": "2099-01-01"})
    assert fieldconn.one(app, c["id"], with_secrets=True)["state"] == {}
    srv.shutdown()
    app.close()


def test_a_stored_secret_never_goes_to_a_new_server(node, obix):
    """Review 4: test or save with a new url and no password sends no stored password to the new
    server; given again, it is used."""
    seen = []
    other = ObixMock(record=seen)
    try:
        _, base, hdr = node
        c = _conn(base, hdr, {"kind": "obix", "name": "j", "settings": {"url": obix.url, "username": "reader",
                                                                         "items": "config/AHU1/SAT/ | sat"},
                              "secrets": {"password": "obix-pw"}})
        moved = {"url": other.url, "username": "reader", "items": "config/AHU1/SAT/ | sat"}
        t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"], "settings": moved}).json()
        assert "obix-pw" not in json.dumps(seen) and t["sample"][0].get("error")
        saved = _conn(base, hdr, {"id": c["id"], "settings": moved})
        assert saved["secrets"] == {} and any("enter it again" in n for n in saved["notes"])
        assert "obix-pw" not in json.dumps(seen)
        _poll(base, hdr, c["id"])
        assert "obix-pw" not in json.dumps(seen)
        saved = _conn(base, hdr, {"id": c["id"], "secrets": {"password": "obix-pw"}})
        assert saved["secrets"] == {"password": True} and _poll(base, hdr, c["id"])["rows"] == 1
    finally:
        other.stop()


def test_urls_with_a_password_are_refused_and_not_audited(node, tmp_path):
    """Review 9: settings are shown to operators and the audit; a password goes in its secret field."""
    _, base, hdr = node
    for kind, settings in (
            ("sql", {"url": "postgresql://reader:pw-in-url@127.0.0.1/x", "table": "t", "id_column": "i", "ts_column": "t",
                     "value_column": "v"}),
            ("sql", {"url": "postgresql://reader@127.0.0.1/x?sslmode=disable&password=pw-in-url", "table": "t",
                     "id_column": "i", "ts_column": "t", "value_column": "v"}),
            ("opcua", {"url": "opc.tcp://u:pw-in-url@127.0.0.1:4840", "items": "i=2258"}),
            ("obix", {"url": "http://u:pw-in-url@127.0.0.1:1/obix/", "items": "a/"})):
        r = requests.post(base + "/connectors/sources", headers=hdr(), json={"kind": kind, "name": "x", "settings": settings})
        assert r.status_code == 400 and "in its own field" in r.json()["error"], r.text
    assert "pw-in-url" not in json.dumps(_audit(base, hdr))


# ------------------------------------------------------------------ OPC UA

def _free_port() -> int:
    import socket

    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


class UAServer:
    """An asyncua server on 127.0.0.1 in its own thread: AHU1.SAT keeps history, AHU1.Fan doesn't."""

    def __init__(self, port=None):
        import asyncio

        self.port = port or _free_port()
        self.url = f"opc.tcp://127.0.0.1:{self.port}/baler-test/"
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.call(self._start())

    def call(self, coro, timeout=20):
        import asyncio

        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _start(self):
        from asyncua import Server

        self.server = Server()
        await self.server.init()
        self.server.set_endpoint(self.url)
        idx = await self.server.register_namespace("urn:baler:test")
        ahu = await self.server.nodes.objects.add_object(idx, "AHU1")
        self.sat = await ahu.add_variable(idx, "SAT", 55.0)
        self.fan = await ahu.add_variable(idx, "Fan", True)
        await self.server.start()
        await self.server.historize_node_data_change(self.sat, period=None, count=10000)

    def write(self, node, value):
        import asyncio

        async def go():
            await node.write_value(value)
            await asyncio.sleep(0.02)  # distinct source timestamps
        self.call(go())

    def stop(self):
        if not self.loop.is_running():
            return
        self.call(self.server.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture()
def ua_server():
    pytest.importorskip("asyncua")
    srv = UAServer()
    yield srv
    srv.stop()


def _ua_items(srv):
    return (f"{srv.sat.nodeid.to_string()} | ahu1-sat | °F\n"
            f"{srv.fan.nodeid.to_string()} | ahu1-fan")


def test_opcua_maps_nodes_and_fills_gaps_from_history_across_a_restart(tmp_path, ua_server):
    srv = ua_server
    data = tmp_path / "baler"
    app, http, _ = _serve(data)
    c, _ = fieldconn.prepare(app, {"kind": "opcua", "name": "Plant OPC", "settings": {"url": srv.url, "items": _ua_items(srv)}})
    fieldconn.save(app, c, "test")
    get = lambda: fieldconn.one(app, c["id"], with_secrets=True)
    out = fieldconn.run(app, get())
    assert out["ok"] and out["rows"] == 2, out  # the current values, first time
    assert fieldconn.run(app, get())["rows"] == 0  # unchanged: nothing twice
    for v in (56.0, 57.0, 58.0):
        srv.write(srv.sat, v)
    srv.write(srv.fan, False)
    out = fieldconn.run(app, get())
    assert out["rows"] == 4, out  # SAT: all three changes from the server's history; Fan: its current value
    http.shutdown()
    app.close()
    srv.write(srv.sat, 59.0)  # while Baler is down
    srv.write(srv.sat, 60.0)
    app, http, _ = _serve(data)
    assert fieldconn.run(app, get())["rows"] == 2
    assert fieldconn.run(app, get())["rows"] == 0
    sat = _his(app, "urn:point:opcua/plant_opc/ahu1-sat")
    assert [v for _, v in sat] == [55.0, 56.0, 57.0, 58.0, 59.0, 60.0]
    assert [v for _, v in _his(app, "urn:point:opcua/plant_opc/ahu1-fan")] == [True, False]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT unit FROM points WHERE uri = 'urn:point:opcua/plant_opc/ahu1-sat'").fetchone()[0] == "°F"
    # source timestamps, in UTC: within the last minute
    import time as _t

    assert all(abs(_t.time() * 1000 - t) < 60000 for t, _ in sat)
    http.shutdown()
    app.close()


def test_opcua_a_bad_node_is_a_warning_and_a_dead_server_is_health(node, ua_server):
    _, base, hdr = node
    srv = ua_server
    c = _conn(base, hdr, {"kind": "opcua", "name": "opc", "settings": {
        "url": srv.url, "items": _ua_items(srv) + "\nns=2;s=NoSuchNode | ghost"}})
    out = _poll(base, hdr, c["id"])
    assert out["ok"] and out["rows"] == 2 and "ghost" in out["warning"]
    got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()["connections"][0]
    assert got["health"] == "ok" and "BadNodeIdUnknown" in got["last_warning"]
    # browse: the server's objects, then AHU1's variables with their values
    top = requests.post(base + f"/connectors/sources/{c['id']}/browse", headers=hdr(), json={}).json()["items"]
    ahu = next(i for i in top if i["name"] == "AHU1")
    kids = requests.post(base + f"/connectors/sources/{c['id']}/browse", headers=hdr(), json={"at": ahu["address"]}).json()["items"]
    assert {(k["name"], k["class"], k.get("value")) for k in kids} == {("SAT", "Variable", 55.0), ("Fan", "Variable", True)}
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"]}).json()
    assert t["ok"] and t["detail"] == "connected; 2 of 3 node(s) read"
    srv.stop()
    out = _poll(base, hdr, c["id"])
    assert out["ok"] is False and out["error"]
    got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()["connections"][0]
    assert got["health"] == "failing"
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"]}).json()
    assert t["ok"] is False


def test_opcua_history_is_read_in_capped_polls(tmp_path, ua_server, monkeypatch):
    """Review 6: after a long outage, each poll reads at most HISTORY_CAP values a node, oldest first,
    and the next carries on from there: nothing skipped, nothing twice."""
    from baler.single import conn_opcua

    srv = ua_server
    app, http, _ = _serve(tmp_path / "baler")
    c, _ = fieldconn.prepare(app, {"kind": "opcua", "name": "opc", "settings": {"url": srv.url, "items": _ua_items(srv)}})
    fieldconn.save(app, c, "test")
    assert fieldconn.run(app, c)["rows"] == 2
    for i in range(12):
        srv.write(srv.sat, 100.0 + i)
    monkeypatch.setattr(conn_opcua, "HISTORY_CAP", 5, raising=False)
    counts = []
    for _ in range(10):
        n = fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"]
        counts.append(n)
        if not n:
            break
    assert max(counts) <= 5 and len(counts) > 3
    assert [v for _, v in _his(app, "urn:point:opcua/opc/ahu1-sat")] == [55.0] + [100.0 + i for i in range(12)]
    http.shutdown()
    app.close()


def test_opcua_a_transient_history_error_is_retried(tmp_path, ua_server, monkeypatch):
    """Review 7: only "no history here" marks a node as without history; a transient error is a warning,
    nothing is written for the node (a current value would step over the gap) and it is tried again.
    Saving the connection asks again of a node marked."""
    from asyncua.common.node import Node
    from asyncua.ua import uaerrors

    srv = ua_server
    app, http, _ = _serve(tmp_path / "baler")
    c, _ = fieldconn.prepare(app, {"kind": "opcua", "name": "opc", "settings": {"url": srv.url, "items": _ua_items(srv)}})
    fieldconn.save(app, c, "test")
    fieldconn.run(app, c)
    srv.write(srv.sat, 60.0)
    srv.write(srv.sat, 61.0)
    real = Node.read_raw_history
    fails = {"n": 1}

    async def flaky(self, *a, **k):
        if fails["n"] and self.nodeid == srv.sat.nodeid:
            fails["n"] -= 1
            raise uaerrors.BadTimeout()
        return await real(self, *a, **k)
    monkeypatch.setattr(Node, "read_raw_history", flaky)
    out = fieldconn.run(app, c)
    assert out["ok"] and "ahu1-sat" in out["warning"] and "BadTimeout" in out["warning"]
    state = fieldconn.one(app, c["id"], with_secrets=True)["state"]
    assert state["no_history"] == ["ahu1-fan"]  # the fan keeps none; the SAT is asked again
    assert fieldconn.run(app, c)["rows"] == 2
    assert [v for _, v in _his(app, "urn:point:opcua/opc/ahu1-sat")] == [55.0, 60.0, 61.0]
    again, _ = fieldconn.prepare(app, {"id": c["id"], "schedule": "every 5min"})
    fieldconn.save(app, again, "test")
    assert "no_history" not in fieldconn.one(app, c["id"], with_secrets=True)["state"]
    http.shutdown()
    app.close()


def test_opcua_settings_are_checked():
    from baler.single import conn_opcua

    with pytest.raises(ValueError, match="opc.tcp://"):
        conn_opcua.DRIVER.check({"url": "http://x", "items": "i=2258"})
    with pytest.raises(ValueError, match="list the nodes"):
        conn_opcua.DRIVER.check({"url": "opc.tcp://127.0.0.1:4840"})
    got = conn_opcua.DRIVER.check({"url": "opc.tcp://127.0.0.1:4840", "items": "i=2258 | server-time"})
    assert got["history"] is True and got["items"][0]["point"] == "server-time"


# ------------------------------------------------------------------ SNMP

class Agent:
    """An SNMP v2c agent on 127.0.0.1 (a UDP responder over pysnmp's message codec): GET and GETNEXT
    over a dict of OIDs that a test can change, answering only its community."""

    def __init__(self, community=b"s3cret-community"):
        import socket

        self.community = community
        self.mib = {(1, 3, 6, 1, 2, 1, 1, 1, 0): ("str", "Test UPS"),
                    (1, 3, 6, 1, 2, 1, 33, 1, 2, 3, 0): ("int", 42),
                    (1, 3, 6, 1, 2, 1, 33, 1, 2, 4, 0): ("gauge", 77),
                    (1, 3, 6, 1, 2, 1, 2, 2, 1, 10, 1): ("counter", 1000),
                    (1, 3, 6, 1, 2, 1, 2, 2, 1, 10, 2): ("counter", 2000)}
        self.requests = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        from pyasn1.codec.ber import decoder, encoder
        from pysnmp.proto import api

        p = api.PROTOCOL_MODULES[api.SNMP_VERSION_2C]
        kinds = {"str": p.OctetString, "int": p.Integer, "gauge": p.Gauge32, "counter": p.Counter32}
        while True:
            try:
                msg, addr = self.sock.recvfrom(65535)
            except OSError:
                return
            req, _ = decoder.decode(msg, asn1Spec=p.Message())
            if bytes(p.apiMessage.get_community(req)) != self.community:
                continue  # as an agent does: no answer
            self.requests += 1
            pdu, rsp = p.apiMessage.get_pdu(req), p.apiMessage.get_response(req)
            keys = sorted(self.mib)
            val = lambda k: kinds[self.mib[k][0]](self.mib[k][1])
            vbs = []
            for oid, _ in p.apiPDU.get_varbinds(pdu):
                k = tuple(oid)
                if pdu.isSameTypeWith(p.GetRequestPDU()):
                    vbs.append((oid, val(k) if k in self.mib else api.v2c.NoSuchObject()))
                else:
                    nxt = next((x for x in keys if x > k), None)
                    vbs.append((p.ObjectIdentifier(nxt), val(nxt)) if nxt else (oid, api.v2c.EndOfMibView()))
            p.apiPDU.set_varbinds(p.apiMessage.get_pdu(rsp), vbs)
            self.sock.sendto(encoder.encode(rsp), addr)

    def stop(self):
        self.sock.close()


@pytest.fixture()
def agent():
    pytest.importorskip("pysnmp")
    a = Agent()
    yield a
    a.stop()


SNMP_ITEMS = ("1.3.6.1.2.1.33.1.2.4.0 | ups-charge | %\n1.3.6.1.2.1.1.1.0 | descr\n"
              "1.3.6.1.2.1.2.2.1.10.* | if-in-octets")


def test_snmp_maps_oids_and_walks_tables(node, agent):
    import time as _t

    app, base, hdr = node
    c = _conn(base, hdr, {"kind": "snmp", "name": "UPS", "settings": {"host": "127.0.0.1", "port": agent.port,
                                                                       "items": SNMP_ITEMS, "timeout": 1, "retries": 0},
                          "secrets": {"community": "s3cret-community"}})
    before = _t.time() * 1000
    out = _poll(base, hdr, c["id"])
    assert out["ok"] and out["rows"] == 4 and "warning" not in out, out
    assert [v for _, v in _his(app, "urn:point:snmp/ups/ups-charge")] == [77]
    assert [v for _, v in _his(app, "urn:point:snmp/ups/descr")] == ["Test UPS"]
    assert [v for _, v in _his(app, "urn:point:snmp/ups/if-in-octets.1")] == [1000]
    assert [v for _, v in _his(app, "urn:point:snmp/ups/if-in-octets.2")] == [2000]
    (t, _), = _his(app, "urn:point:snmp/ups/ups-charge")
    assert before - 1000 <= t <= _t.time() * 1000  # read now, in UTC epoch ms
    agent.mib[(1, 3, 6, 1, 2, 1, 33, 1, 2, 4, 0)] = ("gauge", 78)
    agent.mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 10, 3)] = ("counter", 5)  # a new interface: a new point
    _t.sleep(0.01)
    assert _poll(base, hdr, c["id"])["rows"] == 5
    assert [v for _, v in _his(app, "urn:point:snmp/ups/ups-charge")] == [77, 78]  # one sample a poll, none twice
    assert [v for _, v in _his(app, "urn:point:snmp/ups/if-in-octets.3")] == [5]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT unit FROM points WHERE uri = 'urn:point:snmp/ups/ups-charge'").fetchone()[0] == "%"
    rows = requests.post(base + f"/connectors/sources/{c['id']}/browse", headers=hdr(), json={"at": "1.3.6.1.2.1.33"}).json()["items"]
    assert rows == [{"address": "1.3.6.1.2.1.33.1.2.3.0", "value": 42}, {"address": "1.3.6.1.2.1.33.1.2.4.0", "value": 78}]


def test_snmp_missing_oid_is_a_warning_and_a_silent_agent_is_health(node, agent):
    _, base, hdr = node
    body = {"kind": "snmp", "name": "ups", "settings": {"host": "127.0.0.1", "port": agent.port, "timeout": 0.5, "retries": 0,
                                                        "items": SNMP_ITEMS + "\n1.3.6.1.4.1.99.1.0 | vendor-thing"},
            "secrets": {"community": "s3cret-community"}}
    c = _conn(base, hdr, body)
    out = _poll(base, hdr, c["id"])
    assert out["ok"] and out["rows"] == 4 and "vendor-thing" in out["warning"] and "no such object" in out["warning"]
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"]}).json()
    assert t["ok"] and "1 missing" in t["detail"]
    # the wrong community: an agent stays silent, so the poll times out: health, not a crash
    _conn(base, hdr, {"id": c["id"], "secrets": {"community": "wrong"}})
    out = _poll(base, hdr, c["id"])
    assert out["ok"] is False and "timeout" in out["error"].lower()
    got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()
    assert got["connections"][0]["health"] == "failing" and got["connections"][0]["secrets"] == {"community": True}
    assert "s3cret-community" not in json.dumps(got) and "s3cret-community" not in json.dumps(_audit(base, hdr))
    with pytest.raises(ValueError, match="numeric OID"):
        from baler.single import conn_snmp

        conn_snmp.DRIVER.check({"host": "127.0.0.1", "items": "sysUpTime.0"})


# ------------------------------------------------------------------ oBIX

class ObixMock:
    """A tiny oBIX server on 127.0.0.1: two value objects, a history with a query op, and an object
    that answers <err>; HTTP Basic auth (reader / its password)."""

    NS = 'xmlns="http://obix.org/ns/schema/1.0"'

    def __init__(self, host="127.0.0.1", record=None, link=None, redirect=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.sat, self.fan = 55.5, True
        self.record = record  # every request: (method, path, Authorization)
        self.link, self.redirect = link, redirect  # the history's query op href; where /obix/moved/ redirects
        self.records: list[tuple[str, float]] = [("2026-03-01T00:00:00-05:00", 50.0), ("2026-03-01T00:15:00-05:00", 51.0)]
        self.queries: list[str] = []
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, xml):
                data = xml.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authed(self):
                import base64

                if self.headers.get("Authorization") != "Basic " + base64.b64encode(b"reader:obix-pw").decode():
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="obix"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return False
                return True

            def do_GET(self):
                if mock.record is not None:
                    mock.record.append(("GET", self.path, self.headers.get("Authorization")))
                if not self._authed():
                    return
                ns, p = mock.NS, self.path
                if p == "/obix/moved/" and mock.redirect:
                    self.send_response(302)
                    self.send_header("Location", mock.redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if p == "/obix/config/AHU1/":
                    return self._send(200, f'<obj {ns} href="/obix/config/AHU1/"><real name="SAT" href="SAT/" val="{mock.sat}" '
                                           f'unit="obix:units/fahrenheit"/><bool name="Fan" href="Fan/" val="true"/>'
                                           f'<obj name="Sub" href="Sub/"/></obj>')
                if p == "/obix/config/AHU1/SAT/":
                    return self._send(200, f'<real {ns} href="{p}" name="SAT" displayName="Supply Air Temp" '
                                           f'val="{mock.sat}" unit="obix:units/fahrenheit"/>')
                if p == "/obix/config/AHU1/Fan/":
                    return self._send(200, f'<bool {ns} href="{p}" name="Fan" range="/obix/config/ranges/onoff/" '
                                           f'val="{"true" if mock.fan else "false"}"/>')
                if p == "/obix/config/ranges/onoff/":
                    return self._send(200, f'<list {ns} href="{p}" of="obix:obj"><obj name="false" displayName="Off"/>'
                                           f'<obj name="true" displayName="On"/></list>')
                if p == "/obix/histories/AHU1/SAT/":
                    return self._send(200, f'<obj {ns} is="obix:History" href="{p}"><int name="count" val="{len(mock.records)}"/>'
                                           f'<op name="query" href="{mock.link or "query/"}" in="obix:HistoryFilter" out="obix:HistoryQueryOut"/></obj>')
                if p == "/obix/config/Broken/":
                    return self._send(200, f'<err {ns} is="obix:PermissionErr" display="not allowed"/>')
                self._send(404, "")

            def do_POST(self):
                import xml.etree.ElementTree as ET
                from datetime import datetime

                if mock.record is not None:
                    mock.record.append(("POST", self.path, self.headers.get("Authorization")))
                if not self._authed():
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if self.path != "/obix/histories/AHU1/SAT/query/":
                    return self._send(404, "")
                mock.queries.append(body)
                flt = {e.get("name"): e.get("val") for e in ET.fromstring(body)}
                start = datetime.fromisoformat(flt["start"].replace("Z", "+00:00")) if flt.get("start") else None
                limit = int(flt.get("limit") or 1000)
                recs = [r for r in mock.records if start is None or datetime.fromisoformat(r[0]) >= start][:limit]
                rows = "".join(f'<obj><abstime name="timestamp" val="{t}"/><real name="value" val="{v}"/></obj>' for t, v in recs)
                self._send(200, f'<obj {mock.NS} is="obix:HistoryQueryOut"><int name="count" val="{len(recs)}"/>'
                                f'<list name="data" of="obix:HistoryRecord">{rows}</list></obj>')

        self.http = ThreadingHTTPServer((host, 0), H)
        self.url = f"http://{host}:{self.http.server_address[1]}/obix/"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def stop(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture()
def obix():
    m = ObixMock()
    yield m
    m.stop()


OBIX_ITEMS = "config/AHU1/SAT/ | ahu1-sat\nconfig/AHU1/Fan/ | ahu1-fan\nhistories/AHU1/SAT/ | ahu1-sat-log | °F"


def test_obix_reads_values_and_histories_from_the_newest_record_held(tmp_path, obix):
    from baler.single import conn_obix

    data = tmp_path / "baler"
    app, http, _ = _serve(data)
    c, _ = fieldconn.prepare(app, {"kind": "obix", "name": "JACE", "settings": {"url": obix.url, "username": "reader",
                                                                               "items": OBIX_ITEMS},
                                   "secrets": {"password": "obix-pw"}})
    fieldconn.save(app, c, "test")
    get = lambda: fieldconn.one(app, c["id"], with_secrets=True)
    out = fieldconn.run(app, get())
    assert out["ok"] and out["rows"] == 4 and "warning" not in out, out
    log = _his(app, "urn:point:obix/jace/ahu1-sat-log")
    assert log == [(1772341200000, 50.0), (1772342100000, 51.0)]  # 00:00 -05:00 is 05:00 UTC
    with app.pool.connection() as conn:
        units = dict(conn.execute("SELECT uri, unit FROM points WHERE uri LIKE 'urn:point:obix/%'").fetchall())
    assert units["urn:point:obix/jace/ahu1-sat"] == "fahrenheit" and units["urn:point:obix/jace/ahu1-sat-log"] == "°F"
    assert "<abstime" not in obix.queries[0]  # the first query asks for all
    # restart, while the server logs more records; the batch edge (LIMIT) is crossed too
    http.shutdown()
    app.close()
    obix.records += [(f"2026-03-01T{h:02d}:{m:02d}:00-05:00", float(h * 60 + m)) for h in (1, 2) for m in (0, 15, 30, 45)]
    real = conn_obix.LIMIT
    conn_obix.LIMIT = 3
    try:
        app, http, _ = _serve(data)
        out = fieldconn.run(app, get())
    finally:
        conn_obix.LIMIT = real
    assert out["rows"] == 8 + 2, out  # 8 new records, and the two values read now
    assert 'val="2026-03-01T05:15:00.000Z"' in obix.queries[1]  # from the newest record held
    log = _his(app, "urn:point:obix/jace/ahu1-sat-log")
    assert len(log) == len({t for t, _ in log}) == 10 and [v for _, v in log][-1] == 165.0
    assert fieldconn.run(app, get())["rows"] == 2  # no new records: only the values
    assert len(_his(app, "urn:point:obix/jace/ahu1-sat-log")) == 10
    http.shutdown()
    app.close()


def test_obix_an_err_object_is_a_warning_and_a_refused_login_is_health(node, obix):
    _, base, hdr = node
    c = _conn(base, hdr, {"kind": "obix", "name": "jace", "settings": {"url": obix.url, "username": "reader",
                                                                        "items": OBIX_ITEMS + "\nconfig/Broken/ | broken"},
                          "secrets": {"password": "obix-pw"}})
    out = _poll(base, hdr, c["id"])
    assert out["ok"] and out["rows"] == 4 and "not allowed" in out["warning"]
    kids = requests.post(base + f"/connectors/sources/{c['id']}/browse", headers=hdr(), json={"at": "config/AHU1/"}).json()["items"]
    assert kids == [{"address": "config/AHU1/SAT/", "name": "SAT", "kind": "real", "is": None, "value": 55.5},
                    {"address": "config/AHU1/Fan/", "name": "Fan", "kind": "bool", "is": None, "value": True},
                    {"address": "config/AHU1/Sub/", "name": "Sub", "kind": "obj", "is": None}]
    bad = requests.post(base + "/connectors/sources", headers=hdr(), json={"id": c["id"], "settings": {
        "url": obix.url, "items": "http://203.0.113.9/obix/x | elsewhere"}})
    assert bad.status_code == 400 and "another server" in bad.json()["error"]  # the password goes nowhere else
    _conn(base, hdr, {"id": c["id"], "settings": {"url": obix.url, "username": "reader", "items": OBIX_ITEMS},
                      "secrets": {"password": "wrong"}})
    out = _poll(base, hdr, c["id"])
    assert out["ok"] is False and "HTTP 401" in out["error"]
    got = requests.get(base + "/connectors/sources", headers=hdr("operator")).json()["connections"][0]
    assert got["health"] == "failing" and "obix-pw" not in json.dumps(got)
    t = requests.post(base + "/connectors/sources/test", headers=hdr(), json={"id": c["id"], "secrets": {"password": "obix-pw"}}).json()
    assert t["ok"] and t["detail"] == "connected; 3 of 3 object(s) read"


def test_obix_sends_the_password_only_to_its_own_server(node):
    """Reviews 1 and 2: a link in the server's answer (the history's query op) to another host, and a
    redirect to another host, are refused: that host gets no request and so no password, and nothing it
    would answer is stored. Each is a warning on its item."""
    seen = []
    other = ObixMock(host="127.0.0.2", record=seen)
    jace = ObixMock(link=f"{other.url}histories/AHU1/SAT/query/", redirect=f"{other.url}config/AHU1/SAT/")
    try:
        app, base, hdr = node
        c = _conn(base, hdr, {"kind": "obix", "name": "j", "settings": {
            "url": jace.url, "username": "reader", "items": "histories/AHU1/SAT/ | log\nmoved/ | moved\nconfig/AHU1/Fan/ | fan"},
            "secrets": {"password": "obix-pw"}})
        out = _poll(base, hdr, c["id"])
        assert seen == []  # not a single request reached the other host
        assert out["ok"] and out["rows"] == 1, out  # the fan
        assert "another server" in out["warning"] and "redirected (302)" in out["warning"]
        assert _his(app, "urn:point:obix/j/moved") == [] and _his(app, "urn:point:obix/j/log") == []
    finally:
        jace.stop()
        other.stop()


# ------------------------------------------------------------------ the sources panel in a browser

def _playwright() -> bool:
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_sources_panel_in_a_browser(node, tmp_path):
    """tests/e2e/single_ui_field_sources.js: an admin adds a connection of each kind (SQL, OPC UA, SNMP,
    oBIX; each against its local server) from the form, tests it and polls it; the row shows health and rows read; an operator sees the rows and
    may poll but has no form; a viewer has no panel."""
    import os

    app, base, _ = node
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 1.0, "kWh"), ("M2", "2026-03-01T00:00:00Z", 2.0, "kWh")])
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_field_sources.js"
    env = {**os.environ, "BASE": base, "PASS": PW, "SQL_URL": f"sqlite:///{tmp_path}/m.db"}
    servers = []
    try:
        import asyncua  # noqa: F401

        ua = UAServer()
        servers.append(ua)
        env.update(OPCUA_URL=ua.url, OPCUA_ITEMS=_ua_items(ua))
    except ImportError:
        pass
    try:
        import pysnmp  # noqa: F401

        ag = Agent()
        servers.append(ag)
        env.update(SNMP_ADDR="127.0.0.1", SNMP_PORT=str(ag.port), SNMP_ITEMS=SNMP_ITEMS, SNMP_COMMUNITY="s3cret-community")
    except ImportError:
        pass
    ob = ObixMock()
    servers.append(ob)
    env.update(OBIX_URL=ob.url, OBIX_ITEMS=OBIX_ITEMS, OBIX_PASSWORD="obix-pw")
    try:
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=180, check=False)
    finally:
        for srv in servers:
            srv.stop()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok sql" in r.stdout, r.stdout
    assert _his(app, "urn:point:sql/meters/M1") == [(1772323200000, 1.0)]
    if "OPCUA_URL" in env:
        assert "ok opcua" in r.stdout
        assert [v for _, v in _his(app, "urn:point:opcua/plant-opc/ahu1-sat")] == [55.0]
        # the form's checkbox starts as the field's default: history on
        assert next(c for c in fieldconn.connections(app) if c["kind"] == "opcua")["settings"]["history"] is True
    assert "ok obix" in r.stdout
    assert [v for _, v in _his(app, "urn:point:obix/jace/ahu1-sat-log")] == [50.0, 51.0]
    if "SNMP_ADDR" in env:
        assert "ok snmp" in r.stdout and "editing shows a secret as kept" in r.stdout
        assert [v for _, v in _his(app, "urn:point:snmp/ups/if-in-octets.2")] == [2000]


# ------------------------------------------------------------------ identification fields (tagging)

def _tags(app, uri):
    import openhay as oh

    from baler import haystack_api as ha

    got = [r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) if r]
    return {k: (v.val if hasattr(v, "val") and not isinstance(v, str) else v) for k, v in got[0].items()} if got else {}


def test_a_new_point_carries_its_source_identification_once(tmp_path):
    """First sight: navName (the mapped name as written), srcPath (the source's id), srcDevice (the
    connection), srcUnit and srcKind as the source gave them. A restart forgets which points the process
    has seen (ingest._known_points), not what the graph holds: a later unit doesn't add a second srcUnit."""
    from baler import ingest
    from baler.store import HAYSTACK

    ingest._known_points.clear()
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:00:00Z", 10.0, "kWh"), ("M2", "2026-03-01T00:00:00Z", 5.0, None)])
    app, srv, _ = _serve(tmp_path / "baler")
    c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "Plant DB", "settings": _sql_settings(
        tmp_path, unit_column="unit", items="M1 | main meter\nM2 | chiller")})
    fieldconn.save(app, c, "test")
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 2
    t = _tags(app, "urn:point:sql/plant_db/main_meter")
    assert (t["navName"], t["srcPath"], t["srcDevice"], t["srcUnit"], t["srcKind"]) == \
        ("main meter", "M1", "Plant DB", "kWh", "Number")
    assert "srcUnit" not in _tags(app, "urn:point:sql/plant_db/chiller")  # the source gave none
    ingest._known_points.clear()  # what a restart forgets
    _meter_db(tmp_path / "m.db", [("M1", "2026-03-01T00:15:00Z", 11.0, "Wh")])  # the source now says Wh
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["rows"] == 1
    units = [str(r.v) for r in app.store.query(
        f"SELECT ?v WHERE {{ <urn:point:sql/plant_db/main_meter> <{HAYSTACK}srcUnit> ?v }}")]
    assert units == ["kWh"]  # the first word stands
    srv.shutdown()
    app.close()


def test_opcua_points_carry_the_nodes_own_name_description_unit_and_states(tmp_path, ua_server):
    from asyncua import ua

    srv = ua_server

    LT = ua.VariantType.LocalizedText

    async def more():
        idx = 2
        ahu = await srv.sat.get_parent()
        await srv.sat.write_attribute(ua.AttributeIds.Description,
                                      ua.DataValue(ua.Variant(ua.LocalizedText("Supply air temperature"), LT)))
        await srv.sat.write_attribute(ua.AttributeIds.DisplayName,
                                      ua.DataValue(ua.Variant(ua.LocalizedText("AHU1 SAT"), LT)))
        eu = ua.EUInformation()
        eu.DisplayName = ua.LocalizedText("°F")
        await srv.sat.add_property(idx, "EngineeringUnits", eu, varianttype=ua.VariantType.ExtensionObject)
        mode = await ahu.add_variable(idx, "Mode", 1)
        await mode.add_property(idx, "EnumStrings", [ua.LocalizedText("Off"), ua.LocalizedText("Occupied"),
                                                     ua.LocalizedText("Unoccupied")], varianttype=LT)
        await srv.fan.add_property(idx, "FalseState", ua.LocalizedText("Stopped"), varianttype=LT)
        await srv.fan.add_property(idx, "TrueState", ua.LocalizedText("Running"), varianttype=LT)
        return mode

    mode = srv.call(more())
    app, http, _ = _serve(tmp_path / "baler")
    items = _ua_items(srv) + f"\n{mode.nodeid.to_string()} | ahu1-mode"
    c, _ = fieldconn.prepare(app, {"kind": "opcua", "name": "Plant OPC", "settings": {"url": srv.url, "items": items}})
    fieldconn.save(app, c, "test")
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["ok"]
    sat = _tags(app, "urn:point:opcua/plant_opc/ahu1-sat")
    assert sat["navName"] == "AHU1 SAT" and sat["srcDescription"] == "Supply air temperature"
    assert sat["srcUnit"] == "°F" and sat["srcObject"] == "2:SAT" and sat["srcPath"] == srv.sat.nodeid.to_string()
    assert sat["srcDevice"] == "Plant OPC" and sat["srcKind"] == "Number"
    fan = _tags(app, "urn:point:opcua/plant_opc/ahu1-fan")
    assert fan["enum"] == "Stopped,Running" and fan["srcKind"] == "Bool"
    assert _tags(app, "urn:point:opcua/plant_opc/ahu1-mode")["enum"] == "Off,Occupied,Unoccupied"
    http.shutdown()
    app.close()


def test_obix_points_carry_the_objects_name_display_name_unit_and_range(tmp_path, obix):
    data = tmp_path / "baler"
    app, http, _ = _serve(data)
    c, _ = fieldconn.prepare(app, {"kind": "obix", "name": "JACE", "settings": {"url": obix.url, "username": "reader",
                                                                               "items": OBIX_ITEMS},
                                   "secrets": {"password": "obix-pw"}})
    fieldconn.save(app, c, "test")
    assert fieldconn.run(app, fieldconn.one(app, c["id"], with_secrets=True))["ok"]
    sat = _tags(app, "urn:point:obix/jace/ahu1-sat")
    assert (sat["navName"], sat["srcDescription"], sat["srcUnit"], sat["srcPath"], sat["srcObject"]) == \
        ("SAT", "Supply Air Temp", "fahrenheit", "config/AHU1/SAT/", "real")
    fan = _tags(app, "urn:point:obix/jace/ahu1-fan")
    assert fan["enum"] == "Off,On" and fan["srcKind"] == "Bool"
    log = _tags(app, "urn:point:obix/jace/ahu1-sat-log")
    assert log["srcObject"] == "obix:History" and log["srcUnit"] == "°F"  # the item's unit, the history has none
    http.shutdown()
    app.close()


def test_a_failed_identification_loses_no_samples_and_is_tried_again(tmp_path, monkeypatch):
    """Review: identify() ran before the history write, so its failure lost the poll's samples and the
    points were never identified again (until a restart). Now the samples go in first; the points stay
    unknown, and the next poll identifies them."""
    from baler import ingest

    app, srv, _ = _serve(tmp_path / "baler")
    try:
        c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "m", "settings": _sql_settings(tmp_path)})
        fieldconn.save(app, c, "test")
        c = fieldconn.one(app, c["id"], with_secrets=True)
        real, calls = fieldconn.identify, []

        def flaky(*a):
            calls.append(a[2])
            if len(calls) == 1:
                raise RuntimeError("describe timed out")
            return real(*a)
        monkeypatch.setattr(fieldconn, "identify", flaky)
        t0 = datetime(2026, 3, 1, tzinfo=timezone.utc).timestamp()
        n, _ = fieldconn.write(app, c, [("M1", 1.0, t0, "kWh")], {})
        uri = fieldconn.point_uri(c["kind"], c["key"], fieldconn.point_name("M1"))
        assert n == 1 and _his(app, uri) == [(round(t0 * 1000), 1.0)]
        assert all(str(u) != uri for u in ingest._known_points)
        fieldconn.write(app, c, [("M1", 2.0, t0 + 60, "kWh")], {})
        assert calls == [{uri}, {uri}]
        from baler.store import HAYSTACK
        assert [str(r.n) for r in app.store.query(f"SELECT ?n WHERE {{ <{uri}> <{HAYSTACK}navName> ?n }}")] == ["M1"]
    finally:
        srv.shutdown()
        app.close()


def test_a_failed_history_write_leaves_the_points_unknown(tmp_path, monkeypatch):
    """Second review: the points were marked known before the history write, so a failed write left them
    never identified. Now they are known only once written and identified."""
    from baler import ingest
    from baler.single import history as hist

    app, srv, _ = _serve(tmp_path / "baler")
    try:
        c, _ = fieldconn.prepare(app, {"kind": "sql", "name": "m", "settings": _sql_settings(tmp_path)})
        fieldconn.save(app, c, "test")
        c = fieldconn.one(app, c["id"], with_secrets=True)
        real, calls = hist.write_point_values, []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("disk full")
            return real(*a, **k)
        monkeypatch.setattr(hist, "write_point_values", flaky)
        t0 = datetime(2026, 3, 1, tzinfo=timezone.utc).timestamp()
        uri = fieldconn.point_uri(c["kind"], c["key"], fieldconn.point_name("M1"))
        with pytest.raises(RuntimeError):
            fieldconn.write(app, c, [("M1", 1.0, t0, "kWh")], {})
        assert all(str(u) != uri for u in ingest._known_points)
        fieldconn.write(app, c, [("M1", 2.0, t0 + 60, "kWh")], {})
        from baler.store import HAYSTACK
        assert [str(r.n) for r in app.store.query(f"SELECT ?n WHERE {{ <{uri}> <{HAYSTACK}navName> ?n }}")] == ["M1"]
    finally:
        srv.shutdown()
        app.close()
