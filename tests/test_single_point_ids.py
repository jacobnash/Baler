"""A point id is never handed out twice, and a connection's uri -> id cache never sends a write or a read to a point
that is gone (#425). `points` was INTEGER PRIMARY KEY without AUTOINCREMENT, so SQLite gave the newest row's id out
again once it was deleted; a staged calc version's points are deleted when it is accepted, rejected, replaced,
expired or failed, and each connection cached uri -> id for its life."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_engine, calc_versions, calcs, db
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@s1", tz="Toronto",
                **dict.fromkeys(markers, True))


RECS = [_rec("s1", site=True, tz="Toronto"), _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
        _point("s1.ahu1.dat", "s1.ahu1", "°F", "discharge", "air", "temp", "sensor"),
        _point("s1.ahu1.datsp", "s1.ahu1", "°F", "discharge", "air", "temp", "sp"),
        _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"),
        _point("s1.vav1.zat", "s1.vav1", "°F", "zone", "air", "temp", "sensor")]
SPREAD = {"name": "Spread", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"},
                                                                  "sp": {"filter": "discharge and air and temp and sp"}},
          "expr": "dat - sp", "precision": 2}
ZAT = "urn:point:haystack/site/s1.vav1.zat"


def uri(i):
    return f"urn:point:haystack/site/{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def write(app, i, *samples):
    with hist.writer("machine", "test"), app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(i), v, t, None) for t, v in samples])


def values(app, point_uri):
    with app.pool.connection() as conn:
        _ts, vals = hist.read_arrays(conn, point_uri)
    return [float(v) for v in vals]


def now_ms(k):
    return int((T0 + k * M).timestamp() * 1000)


def test_a_new_points_history_holds_only_its_own_readings_after_a_calc_version_is_accepted_and_rolled_back(app):
    """End to end, one thread, nothing but normal use: a calc is changed, the change accepted, then rolled back
    while the old values are kept; after that a meter that never had history gets its first reading."""
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 55.0 + k) for k in range(4)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    cid = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app, now_ms(5))
    out = calcs.output_uri(cid, "urn:equip:haystack:site:s1.ahu1")
    assert values(app, out) == [0.0, 1.0, 2.0, 3.0]
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)  # version 2, staged beside the live one
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    calc_versions.accept(app, cid, 2, WHO)  # version 2's staging points are dropped; version 1's values are kept
    assert calc_versions.rollback(app, cid, 1, WHO)["how"].startswith("swapped")  # version 2's values kept in turn
    assert values(app, out) == [0.0, 1.0, 2.0, 3.0]
    # what is kept for version 2 is its own values, under a point that exists
    kept = calc_engine.stage_uri(cid, 2, out)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM points WHERE uri = ?", (kept,)).fetchone()[0] == 1
        orphans = conn.execute("SELECT count(*) FROM (SELECT p FROM hot UNION ALL SELECT p FROM chunks) "
                               "WHERE p NOT IN (SELECT id FROM points)").fetchone()[0]
    assert orphans == 0  # no reading is stored under an id no point has
    assert values(app, kept) == [0.0, 2.0, 4.0, 6.0]
    # the zone sensor's first reading, ever
    assert values(app, ZAT) == []
    write(app, "s1.vav1.zat", (T0 + 10 * M, 71.5))
    assert values(app, ZAT) == [71.5]  # before #425: [0.0, 2.0, 4.0, 6.0, 71.5], the calc's kept values
    with app.pool.connection() as conn:
        assert hist.read_latest(conn, ZAT) == 71.5
        first = conn.execute("SELECT first_ts FROM points WHERE uri = ?", (ZAT,)).fetchone()[0]
    assert first == now_ms(10)


REJECT_ELSEWHERE = """
import sys, types
from baler.single import calc_versions, db, history as hist
pool = db.Pool(sys.argv[1])
calc_versions.reject(types.SimpleNamespace(pool=pool), int(sys.argv[2]), 2, "other@example.com")
with hist.writer("machine", "test"), pool.connection() as conn:  # the zone sensor's first reading, ever
    hist.write_point_values(conn, [(sys.argv[3], 71.5, int(sys.argv[4]), None)])
pool.close()
"""


def test_a_staged_runs_late_write_after_its_version_is_rejected_elsewhere_lands_nowhere(app, monkeypatch):
    """End to end through the calc engine: a version is staged; while its next staged run computes, another process
    rejects the version (its staging point is dropped) and a meter gets its first reading (before #425, under the
    dropped point's id). The staged run's write, late, on a connection that remembers the old id: dropped."""
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 55.0 + k) for k in range(4)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    cid = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app, now_ms(5))
    out = calcs.output_uri(cid, "urn:equip:haystack:site:s1.ahu1")
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)  # version 2, staged
    calc_engine.tick(app, now_ms(6))
    staged = calc_engine.stage_uri(cid, 2, out)
    assert values(app, staged) == [0.0, 2.0, 4.0, 6.0]
    write(app, "s1.ahu1.dat", (T0 + 4 * M, 60.0))  # new data: the next staged run has work
    real, calls = calc_engine.compute_many, []

    def compute_many(app_, d, jobs, params=None):
        got = real(app_, d, jobs, params)
        if not calls:  # the staged run has computed; before it writes, the version is rejected elsewhere
            rc = subprocess.run([sys.executable, "-c", REJECT_ELSEWHERE, str(app.pool.path), str(cid), ZAT,
                                 str(now_ms(10))], env=ENV, capture_output=True, timeout=120, check=False)
            assert rc.returncode == 0, rc.stderr.decode()[-2000:]
        calls.append(d["expr"])
        return got

    monkeypatch.setattr(calc_engine, "compute_many", compute_many)
    calc_versions.stage_tick(app, now_ms(8), only=cid)
    assert calls == ["(dat - sp) * 2"]  # the staged run did compute, and went on to write
    assert values(app, ZAT) == [71.5]  # before #425: the staged run's values were stored under the meter
    with app.pool.connection() as conn:
        assert hist.read_latest(conn, ZAT) == 71.5
        assert conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = 2", (cid,)).fetchone()[0] \
            == "rejected"
        # the late write is dropped: no point is made again for the rejected version, nothing stored under no point
        assert conn.execute("SELECT uri FROM points WHERE uri LIKE 'urn:calcstage:%'").fetchall() == []
        orphans = conn.execute("SELECT count(*) FROM (SELECT p FROM hot UNION ALL SELECT p FROM chunks) "
                               "WHERE p NOT IN (SELECT id FROM points)").fetchone()[0]
    assert orphans == 0
    assert values(app, out) == [0.0, 1.0, 2.0, 3.0]  # the live output: version 1's, as it was


# ------------------------------------------------------------------ the store alone: ids and what a connection remembers

STAGED = "urn:calcstage:7/2/urn:point:calc/7/x"
METER = "urn:point:haystack/site/meter"
ENV = {**os.environ, "PYTHONPATH": str(Path(db.__file__).resolve().parents[2])}


def put(conn, point_uri, k, v):
    with hist.writer("machine", "test"):
        hist.write_point_values(conn, [(point_uri, v, T0 + k * M, None)])


def read(conn, point_uri):
    return [float(v) for v in hist.read_arrays(conn, point_uri)[1]]


def drop_staged(conn):
    with conn.transaction():
        calc_versions._drop(conn, 7, 2)


def test_the_id_of_the_newest_point_is_not_given_out_again_after_it_is_deleted(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as conn:
        put(conn, METER, 0, 1.0)
        put(conn, STAGED, 0, 2.0)
        gone = conn.point_ids([STAGED])[STAGED]
        drop_staged(conn)
        assert conn.point_ids([STAGED]) == {} and read(conn, STAGED) == []
        put(conn, "urn:point:haystack/site/new", 0, 3.0)
        assert conn.point_ids(["urn:point:haystack/site/new"])["urn:point:haystack/site/new"] > gone
        put(conn, STAGED, 1, 4.0)  # staged again (a rollback's recompute): a point of its own, under a new id
        assert conn.point_ids([STAGED])[STAGED] > gone + 1
        assert (read(conn, STAGED), read(conn, "urn:point:haystack/site/new")) == ([4.0], [3.0])
    pool.close()


def test_the_id_of_a_dropped_point_is_not_given_out_again_after_a_restart(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as conn:
        put(conn, METER, 0, 1.0)
        put(conn, STAGED, 0, 2.0)
        gone = conn.point_ids([STAGED])[STAGED]
        drop_staged(conn)
    pool.close()
    pool = db.Pool(tmp_path / "baler.db")  # restarted: nothing remembered but the file
    with pool.connection() as conn:
        put(conn, "urn:point:haystack/site/new", 0, 3.0)
        assert conn.point_ids(["urn:point:haystack/site/new"])["urn:point:haystack/site/new"] > gone  # before #425: ==
        assert read(conn, "urn:point:haystack/site/new") == [3.0]
    pool.close()


def test_a_connection_opened_before_a_point_was_dropped_does_not_write_or_read_under_its_old_id(tmp_path):
    db.Pool(tmp_path / "baler.db").close()
    early, other = db.Db(str(tmp_path / "baler.db")), db.Db(str(tmp_path / "baler.db"))
    put(early, STAGED, 0, 2.0)  # `early` remembers the staged point's id
    drop_staged(other)
    put(other, METER, 0, 70.0)  # before #425: the meter took the dropped point's id
    assert read(early, STAGED) == []  # not the meter's readings
    put(early, STAGED, 1, 9.0)
    assert read(other, METER) == [70.0] and read(early, METER) == [70.0]  # before #425: [70.0, 9.0]
    assert hist.read_latest(other, METER) == 70.0
    assert read(other, STAGED) == [9.0] and read(early, STAGED) == [9.0]
    ids = dict(other.execute("SELECT uri, id FROM points").fetchall())
    assert ids[STAGED] != ids[METER] and early.point_ids([STAGED, METER]) == ids
    early.sql.close(), other.sql.close()


def test_a_thread_holding_a_connection_from_before_the_drop_does_not_write_into_the_new_point(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    wrote, go, failed = threading.Event(), threading.Event(), []

    def worker():
        try:
            with pool.connection() as conn:
                put(conn, STAGED, 0, 2.0)
                wrote.set()
                assert go.wait(30)
                put(conn, STAGED, 1, 9.0)
        except BaseException as exc:  # noqa: BLE001
            failed.append(exc)
            wrote.set()

    t = threading.Thread(target=worker)
    t.start()
    assert wrote.wait(30)
    with pool.connection() as conn:  # another connection: the worker still holds its own
        drop_staged(conn)
        put(conn, METER, 0, 70.0)
    go.set()
    t.join(30)
    assert not failed, failed
    with pool.connection() as conn:
        assert read(conn, METER) == [70.0] and hist.read_latest(conn, METER) == 70.0
        assert read(conn, STAGED) == [9.0]
    pool.close()


def test_a_point_made_in_a_transaction_that_rolled_back_is_not_remembered(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as conn:
        with pytest.raises(ZeroDivisionError), conn.transaction():
            conn.point_ids([STAGED], create=True)
            raise ZeroDivisionError
        put(conn, METER, 0, 70.0)  # takes the id the rolled-back insert had: it was never given out
        put(conn, STAGED, 1, 9.0)
        assert (read(conn, METER), read(conn, STAGED)) == ([70.0], [9.0])
    pool.close()


def test_the_one_writer_refuses_an_id_that_is_not_the_uris(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as conn:
        put(conn, METER, 0, 70.0)
        pid = conn.point_ids([METER])[METER]
        for wrong in (pid, pid + 50):  # another point's id; no point's
            with pytest.raises(RuntimeError, match="nothing was written"), conn.transaction():  # history.Misdirected
                hist._apply(conn, STAGED, wrong, samples={1000: (1.0, None, None)})
        assert read(conn, METER) == [70.0]
        assert conn.execute("SELECT count(*) FROM hot").fetchone()[0] + conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 1
    pool.close()


X, Y = "urn:point:haystack/site/x", "urn:point:haystack/site/y"


def nearly_full(conn):
    """The file may grow by 3 pages more: a large write fails with SQLITE_FULL, which SQLite answers by rolling
    the whole transaction back itself."""
    conn.execute(f"PRAGMA max_page_count={conn.execute('PRAGMA page_count').fetchone()[0] + 3}")


def overflow(conn):
    conn.execute("INSERT INTO meta (k, v) VALUES ('filler', ?)", (os.urandom(400000),))


def test_a_transaction_sqlite_rolls_back_itself_raises_its_own_error_and_forgets_the_point_made_inside(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as a:
        nearly_full(a)
        with pytest.raises(sqlite3.OperationalError) as got, a.transaction():
            a.point_ids([X], create=True)
            overflow(a)
        assert not a.sql.in_transaction  # rolled back by SQLite, not by us
        remembered = dict(a._point_ids)
        a.execute("PRAGMA max_page_count=1073741823")
        early = a
    b = db.Db(pool.path)  # another connection makes Y: it gets the id X was given, which was never committed
    put(b, Y, 0, 42.0)
    b.sql.close()
    with pool.connection() as a:
        assert a is early
        assert read(a, X) == []  # before: [42.0], Y's readings
        put(a, X, 1, 1.0)
        assert (read(a, X), read(a, Y)) == ([1.0], [42.0])
    pool.close()
    assert X not in remembered  # before: X -> the id that was never committed
    assert "full" in str(got.value), got.value  # the error that rolled it back; before: "cannot rollback ..."


def test_a_savepoint_sqlite_rolls_back_itself_raises_its_own_error_and_forgets_the_point_made_inside(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as a:
        nearly_full(a)
        with pytest.raises(sqlite3.OperationalError, match="full"), a.transaction(), a.transaction():
            a.point_ids([X], create=True)
            overflow(a)
        assert not a.sql.in_transaction and X not in a._point_ids
    pool.close()


def test_a_lent_connection_whose_block_failed_forgets_what_it_made_though_no_transaction_is_left_open(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pytest.raises(sqlite3.OperationalError, match="full"), pool.connection() as a:
        nearly_full(a)
        a.execute("BEGIN IMMEDIATE")  # a transaction of its own, not through Db.transaction
        a.point_ids([X], create=True)
        overflow(a)
    assert not a.sql.in_transaction and X not in a._point_ids  # before: X remembered on the pooled connection
    pool.close()


def test_a_commit_that_fails_forgets_the_point_made_inside(tmp_path):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as a:
        # a deferred foreign key is checked at COMMIT: it fails there, and the transaction stays open
        a.execute("PRAGMA foreign_keys = ON")
        a.execute("CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY)")
        a.execute("CREATE TEMP TABLE child (p INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), a.transaction():
            a.point_ids([X], create=True)
            a.execute("INSERT INTO child VALUES (5)")
        assert X not in a._point_ids  # before: X remembered, though its row is rolled back with the transaction
    with pool.connection() as a:
        assert conn_points(a) == []
    pool.close()


def conn_points(conn):
    return conn.execute("SELECT uri FROM points").fetchall()


@pytest.mark.parametrize("how, nothing", [
    ("delete_point_range", 0), ("delete_point_value", False), ("delete_point_history", None)])
def test_a_delete_of_a_point_dropped_after_it_was_looked_up_deletes_nothing(tmp_path, how, nothing):
    pool = db.Pool(tmp_path / "baler.db")
    with pool.connection() as conn:
        put(conn, STAGED, 0, 2.0)
        other = db.Db(pool.path)
        begin = conn.transaction

        def transaction():  # between the lookup and the delete's transaction, the point is dropped elsewhere
            if not other.sql.in_transaction and conn_points(other):
                drop_staged(other)
            return begin()

        conn.transaction = transaction
        args = {"delete_point_range": (0, 2**62), "delete_point_value": (now_ms(0),), "delete_point_history": ()}[how]
        with hist.writer("machine", "test"):
            assert getattr(hist, how)(conn, STAGED, *args) == nothing  # before: history.Misdirected
        del conn.transaction
        assert conn_points(conn) == [] and read(conn, STAGED) == []
        other.sql.close()
    pool.close()


# ------------------------------------------------------------------ a file from before #425

OLD = """CREATE TABLE points (
    id INTEGER PRIMARY KEY,
    uri TEXT NOT NULL UNIQUE,
    first_ts INTEGER, last_ts INTEGER,
    last_kind INTEGER, last_v REAL, last_s TEXT,
    unit TEXT, label TEXT
)"""
# definitions a search of the text for a word gets wrong: each is still a plain INTEGER PRIMARY KEY on `id`
TRICKY = {
    "a comment says AUTOINCREMENT": OLD.replace("id INTEGER PRIMARY KEY,", "id INTEGER PRIMARY KEY, -- not AUTOINCREMENT yet"),
    "a block comment says AUTOINCREMENT": OLD.replace("CREATE TABLE points (", "CREATE TABLE points ( /* PRIMARY KEY AUTOINCREMENT */"),
    "a comment holds the column before the column": OLD.replace(
        "    id INTEGER", "    -- was: id INTEGER PRIMARY KEY, uri TEXT\n    /* id INTEGER PRIMARY KEY */ id INTEGER"),
    "a default holds both": OLD.replace("label TEXT", "label TEXT DEFAULT 'id INTEGER PRIMARY KEY AUTOINCREMENT, '"),
    "a column named like the key first": OLD.replace(
        "    id INTEGER PRIMARY KEY,", '    "id INTEGER PRIMARY KEY" TEXT, "autoincrement" INTEGER,\n    "id" INTEGER PRIMARY KEY ON CONFLICT ABORT,'),
    "the name quoted, lower case": OLD.replace("CREATE TABLE points", 'create table "points"').replace(
        "INTEGER PRIMARY KEY", "integer primary key asc"),
}
N = 40  # points in the old file; history of ids past them is left by points since deleted
EXTRA = ("CREATE INDEX points_unit ON points (unit, last_ts) WHERE unit IS NOT NULL",
         ("CREATE TRIGGER points_named BEFORE INSERT ON points WHEN NEW.uri = '' "
          "BEGIN SELECT RAISE(ABORT, 'a point has a uri'); END"))


def old_file(path, create=OLD, n=N, extra=EXTRA):
    """A database as Baler made it before #425, with history: n points, and readings and late-write marks under
    ids of points since deleted (the largest: n + 5)."""
    db.Pool(path).close()
    c = sqlite3.connect(path, isolation_level=None)
    c.executescript("BEGIN; DROP TABLE points; DELETE FROM sqlite_sequence WHERE name = 'points'; DELETE FROM meta "
                    f"WHERE k = 'points_gen'; {create}; {'; '.join(extra)}; COMMIT")
    c.execute("BEGIN")
    c.executemany("INSERT INTO points (id, uri, first_ts, last_ts, last_kind, last_v, unit) VALUES (?,?,?,?,0,?,?)",
                  [(i, f"urn:point:t/{i:07d}", 1000, 2000 + i, i / 2, "kW" if i % 3 else None) for i in range(1, n + 1)])
    c.executemany("INSERT INTO chunks (p, c0, n, t1, b) VALUES (?, 0, 1, 2000, ?)",
                  [(i, b"chunk%d" % i) for i in [*range(1, n + 1), n + 2]])
    c.executemany("INSERT INTO hot (p, ts, kind, v) VALUES (?, ?, 0, ?)", [(i, 2000 + i, i / 2) for i in (1, n, n + 3)])
    c.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, 1, 2)", (n + 5,))
    c.execute("COMMIT")
    c.close()


def state(path):
    """What must survive the upgrade unchanged: every row of points and of history (hashed), and what hangs off
    points; plus how points is declared now."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        h = {}
        for t, order in (("points", "id"), ("chunks", "p, c0"), ("hot", "p, ts"), ("dirty_log", "id")):
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
            rows = c.execute("SELECT " + ", ".join(f'"{x}"' for x in cols) + f" FROM {t} ORDER BY {order}").fetchall()
            h[t] = (len(rows), hashlib.sha256(repr((cols, rows)).encode()).hexdigest())
        hung = sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'points' AND type != 'table' "
                                "AND name NOT IN ('points_gone', 'points_moved')").fetchall(), key=repr)
        sql = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'points'").fetchone()[0]
        seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name = 'points'").fetchone()
        tables = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
        return {"rows": h, "hung": hung, "tables": tables}, sql, seq
    finally:
        c.close()


def next_id(path):
    """The id a new point gets, asked of SQLite: what `points` does, not what its definition says."""
    pool = db.Pool(path)
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute("DELETE FROM points WHERE id = (SELECT max(id) FROM points)")  # the newest goes
        pid = conn.point_ids(["urn:point:t/new"], create=True)["urn:point:t/new"]
        with conn.transaction():
            conn.execute("DELETE FROM points WHERE id = ?", (pid,))
        again = conn.point_ids(["urn:point:t/newer"], create=True)["urn:point:t/newer"]
    pool.close()
    return pid, again


def test_an_old_file_is_rebuilt_once_with_every_row_index_and_trigger_and_no_history_touched(tmp_path, monkeypatch):
    path = str(tmp_path / "baler.db")
    old_file(path)
    before, sql, seq = state(path)
    assert sql == OLD and seq is None
    writes, real = [], getattr(db, "_points_autoincrement", None)

    def watched(conn):  # every table the upgrade writes to (and the rows it reads from history)
        def auth(action, a, b, _db, _src):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                writes.append(a)
            return sqlite3.SQLITE_OK
        conn.sql.set_authorizer(auth)
        try:
            real(conn)
        finally:
            conn.sql.set_authorizer(None)

    if real is not None:
        monkeypatch.setattr(db, "_points_autoincrement", watched)
    db.Pool(path).close()
    monkeypatch.undo()
    after, _sql, seq = state(path)
    assert after == before  # rows and their hashes, the index, the trigger; no table left over
    # past every id stored anywhere: points (N), chunks (N + 2), hot (N + 3), dirty_log (N + 5)
    assert next_id(path) == (N + 6, N + 7)  # before #425: (N, N)
    assert seq == (N + 5,)
    assert not {"chunks", "hot", "dirty_log"} & set(writes), writes
    # the trigger that was on points still fires
    c = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError, match="a point has a uri"):
        c.execute("INSERT INTO points (uri) VALUES ('')")
    version = c.execute("PRAGMA schema_version").fetchone()[0]
    c.close()
    # opened again: nothing to do
    was = state(path)
    db.Pool(path).close()
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA schema_version").fetchone()[0] == version and state(path) == was
    c.close()


@pytest.mark.parametrize("why", sorted(TRICKY))
def test_a_definition_whose_text_misleads_a_word_search_still_ends_with_ids_never_reused(tmp_path, why):
    path = str(tmp_path / "baler.db")
    old_file(path, TRICKY[why])
    before, sql, _seq = state(path)
    db.Pool(path).close()
    after, new_sql, seq = state(path)
    assert after == before
    assert next_id(path) == (N + 6, N + 7)
    assert seq == (N + 5,)
    # everything but the one word is as it was written: comments, defaults, the other columns
    body, word = new_sql.split("(", 1)[1], " AUTOINCREMENT"
    cuts = [body[:i] + body[i + len(word):] for i in range(len(body)) if body.startswith(word, i)]
    assert sql.split("(", 1)[1] in cuts, new_sql
    was = state(path)
    db.Pool(path).close()
    assert state(path) == was


@pytest.mark.parametrize("what, create, extra, says", [
    ("a view reads points", OLD, (*EXTRA, "CREATE VIEW named AS SELECT id, uri FROM points WHERE label IS NOT NULL"), "view"),
    ("another table's trigger reads points", OLD,
     (*EXTRA, "CREATE TRIGGER hot_known BEFORE INSERT ON hot WHEN NEW.p < 0 BEGIN SELECT id FROM points; END"), "trigger hot_known"),
    ("the key is a table constraint", OLD.replace("id INTEGER PRIMARY KEY,", "id INTEGER,").replace(
        "unit TEXT, label TEXT", "unit TEXT, label TEXT, PRIMARY KEY (id)"), EXTRA, "INTEGER PRIMARY KEY"),
])
def test_what_cannot_be_carried_over_stops_the_upgrade_with_the_file_unchanged(tmp_path, what, create, extra, says):
    path = str(tmp_path / "baler.db")
    old_file(path, create, extra=extra)
    c = sqlite3.connect(path)
    objects = c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name").fetchall()
    c.close()
    before = state(path)
    with pytest.raises(RuntimeError) as got:  # before #425: opened, and went on reusing ids
        db.Pool(path).close()
    assert "points" in str(got.value) and "Nothing was changed" in str(got.value) and says in str(got.value), got.value
    c = sqlite3.connect(path)
    now = c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT IN ('points_gone', 'points_moved') "
                    "ORDER BY name").fetchall()
    c.close()
    assert now == objects and state(path) == before, what  # as it was: the old table, its rows, the view or trigger


CRASH = """
import os, sys
from baler.single import db
at, n, real = int(sys.argv[2]), [0], db.Db.execute
def execute(self, sql, params=()):
    if n[0] == at:
        os._exit(9)  # the process dies before this statement, whatever it had begun
    n[0] += 1
    return real(self, sql, params)
db.Db.execute = execute
db.Pool(sys.argv[1]).close()
"""


def test_a_crash_at_any_statement_of_the_rebuild_leaves_the_file_as_it_was_or_done(tmp_path):
    path = str(tmp_path / "baler.db")
    old_file(path)
    before, old_sql, _ = state(path)
    crashes = 0
    for at in range(200):
        rc = subprocess.run([sys.executable, "-c", CRASH, path, str(at)], env=ENV, capture_output=True, timeout=120, check=False)
        assert rc.returncode in (0, 9), rc.stderr.decode()[-2000:]
        now, sql, seq = state(path)
        assert now == before  # every row, the index and trigger, no table left over
        assert (sql, seq) == (old_sql, None) or ("AUTOINCREMENT" in sql and seq == (N + 5,)), (at, sql, seq)
        if rc.returncode == 0:
            break
        crashes += 1
    assert rc.returncode == 0
    assert next_id(path) == (N + 6, N + 7)  # before #425: (N, N), and nothing to crash in
    assert crashes >= 10  # it did die at each statement of the rebuild


def test_several_processes_opening_an_old_file_at_once_rebuild_it_once(tmp_path):
    path = str(tmp_path / "baler.db")
    n = 30000
    old_file(path, n=n)
    before = state(path)[0]
    code = "import sys; from baler.single import db; db.Pool(sys.argv[1]).close()"
    procs = [subprocess.Popen([sys.executable, "-c", code, path], env=ENV, stderr=subprocess.PIPE) for _ in range(4)]
    for p in procs:
        err = p.communicate(timeout=300)[1]
        assert p.returncode == 0, err.decode()[-2000:]
    after, _sql, seq = state(path)
    assert after == before
    assert next_id(path) == (n + 6, n + 7)
    assert seq == (n + 5,)
