"""A deleted calc comes back with all its records, whatever other calcs did while it was deleted (#426).

Deleting a calc moves its run, check and failure records (calc_runs, calc_checks, calc_failed) to calc_trash, and
restoring puts them back under their old ids. The tables were INTEGER PRIMARY KEY without AUTOINCREMENT, so another
calc's next record took a deleted calc's newest id, and the restore failed on it. They are AUTOINCREMENT now, their
sequences started on upgrade past every id they or the trash hold; a calc deleted before the upgrade, whose ids
other records took, comes back with new ids for those tables' records, and never takes another calc's."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calc_engine, calc_failed, calcs, db

app = P.app
TABLES = ("calc_runs", "calc_checks", "calc_failed")
EQUIPS = ("s1.ahu1", "s1.ahu2", "s2.ahu1")
ENV = {**os.environ, "PYTHONPATH": str(Path(db.__file__).resolve().parents[2])}


def records(app, cid):
    """Every run, check and failure record of the calc, by id: {table: [row, ...]}."""
    with app.pool.connection() as conn:
        return {t: conn.execute(f"SELECT * FROM {t} WHERE calc_id = ? ORDER BY id", (cid,)).fetchall() for t in TABLES}


def ids(recs):
    return {t: {r[0] for r in rows} for t, rows in recs.items()}


def data(app, k):
    """Readings up to minute k on every discharge sensor: each calc has something new to compute."""
    for e in EQUIPS:
        P.write(app, f"{e}.dat", [(P.T0 + i * P.M, 55.0 + i) for i in range(k)])


def ran(app, cid, k):
    """The calc runs, its reach is checked, and a span of it is not judged: one new record in each table."""
    data(app, k)
    calc_engine.check_target(app, cid, now_ms=P.ms(k + 1))  # a run (calc_runs), then the check (calc_checks)
    with app.pool.connection() as conn, conn.transaction():
        calc_failed.record(conn, cid, calcs.get(app, cid)["version"], False, f"t{k}", calc_failed.ERROR, k, k + 1, 1,
                           "raised")


def two_calcs(app):
    """B, then A: A's records are the newest in every table."""
    b = calcs.save(app, {**P.OFFSET, "name": "B"}, P.WHO)["id"]
    a = calcs.save(app, {**P.OFFSET, "name": "A"}, P.WHO)["id"]
    ran(app, b, 3)
    ran(app, a, 3)
    return a, b


def test_a_deleted_calc_comes_back_with_its_records_after_another_calc_has_run(app):
    a, b = two_calcs(app)
    kept = records(app, a)
    assert all(kept.values())
    assert calcs.delete(app, a, P.WHO)
    ran(app, b, 5)  # before #426: B's new records took A's ids
    theirs = records(app, b)
    assert calcs.restore(app, a, P.WHO)["id"] == a  # before #426: sqlite3.IntegrityError, A stayed deleted
    assert records(app, a) == kept and records(app, b) == theirs  # every record back, under its own id
    assert all(not (ids(kept)[t] & ids(theirs)[t]) for t in TABLES)  # no id is two records'
    assert calcs.calc_audit(app, a)[0]["detail"] is None  # nothing renumbered


@pytest.mark.parametrize("order", ["the other deleted and restored first", "A restored first", "B restored first"])
def test_two_calcs_deleted_and_restored_in_any_order_keep_their_records(app, order):
    a, b = two_calcs(app)
    c = calcs.save(app, {**P.OFFSET, "name": "C"}, P.WHO)["id"]
    kept = {a: records(app, a), b: records(app, b)}
    calcs.delete(app, a, P.WHO)
    ran(app, b, 5)
    kept[b] = records(app, b)
    calcs.delete(app, b, P.WHO)
    ran(app, c, 6)  # takes no id either of them had
    if order == "the other deleted and restored first":
        calcs.restore(app, b, P.WHO)
        ran(app, b, 7)
        kept[b] = records(app, b)
        calcs.restore(app, a, P.WHO)
    else:
        first, then = (a, b) if order == "A restored first" else (b, a)
        calcs.restore(app, first, P.WHO)
        ran(app, c, 7)
        calcs.restore(app, then, P.WHO)
    ran(app, c, 8)
    assert records(app, a) == kept[a] and records(app, b) == kept[b]
    every = [ids(records(app, x)) for x in (a, b, c)]
    for t in TABLES:
        assert sum(len(x[t]) for x in every) == len(set().union(*(x[t] for x in every))), t


# ------------------------------------------------------------------ a file from before #426


def downgrade(path, tables=TABLES):
    """The tables as Baler made them before they had AUTOINCREMENT (#426; points #425, alarms #418, dirty_log): INTEGER
    PRIMARY KEY without it (every column, row, index and trigger kept), and no sequence."""
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("PRAGMA legacy_alter_table = ON")  # the rename leaves other tables' triggers naming it as they are
    c.execute("BEGIN IMMEDIATE")
    for t in tables:
        sql = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (t,)).fetchone()[0]
        if " AUTOINCREMENT" not in sql:  # the code before #426 made it so already
            continue
        extra = [r[0] for r in c.execute("SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type != 'table' "
                                          "AND sql IS NOT NULL", (t,))]
        c.execute(f"ALTER TABLE {t} RENAME TO {t}_was")
        c.execute(sql.replace(" AUTOINCREMENT", ""))
        c.execute(f"INSERT INTO {t} SELECT * FROM {t}_was")
        c.execute(f"DROP TABLE {t}_was")
        for q in extra:
            c.execute(q)
        c.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t,))
    c.execute("COMMIT")
    c.close()


def test_a_calc_deleted_before_the_upgrade_whose_ids_were_taken_comes_back_under_new_ids(app):
    path = app.pool.path
    downgrade(path)
    a, b = two_calcs(app)
    kept = records(app, a)
    calcs.delete(app, a, P.WHO)
    ran(app, b, 5)
    theirs = records(app, b)
    taken = {t: ids(kept)[t] & ids(theirs)[t] for t in TABLES}
    assert all(taken.values()), taken  # as on an install today: B's new records have A's newest ids
    db.Pool(path).close()  # the upgrade, while the app's connections are open
    ran(app, b, 6)
    with app.pool.connection() as conn:
        trash = json.loads(conn.execute("SELECT rows FROM calc_trash WHERE id = ?", (a,)).fetchone()[0])
    for t in TABLES:  # the new records are past every id the deleted calc still holds
        assert max(ids(records(app, b))[t]) > max(r[0] for r in trash[t][1]), t
    theirs = records(app, b)

    assert calcs.restore(app, a, P.WHO)["id"] == a  # before #426: sqlite3.IntegrityError
    back = records(app, a)
    assert records(app, b) == theirs  # nothing of the other calc's is overwritten or taken
    for t in TABLES:  # every record, in its order, under ids no other record has
        assert [r[1:] for r in back[t]] == [r[1:] for r in kept[t]], t
        assert not ids(back)[t] & ids(theirs)[t] and min(ids(back)[t]) > max(ids(theirs)[t]), t
    # the restored calc's old span id, asked of it (a page from before the delete): nothing, never the other calc's
    stale = max(ids(kept)["calc_failed"] & ids(theirs)["calc_failed"])
    with app.pool.connection() as conn, conn.transaction():
        assert calc_failed.retry(conn, a, {"*": [P.uri("s1.ahu1.dat")]}, "stale", stale)["retried"] == 0
    assert records(app, b) == theirs
    audit = calcs.calc_audit(app, a)[0]
    assert audit["action"] == "restore" and audit["detail"] == {"new_ids": {t: len(kept[t]) for t in TABLES}}


def test_a_calc_deleted_before_the_upgrade_whose_ids_are_free_keeps_them(app):
    path = app.pool.path
    downgrade(path)
    b = calcs.save(app, {**P.OFFSET, "name": "B"}, P.WHO)["id"]
    a = calcs.save(app, {**P.OFFSET, "name": "A"}, P.WHO)["id"]
    ran(app, a, 3)
    ran(app, b, 3)  # B's records are the newest: deleting A frees no id the next record would take
    kept = records(app, a)
    calcs.delete(app, a, P.WHO)
    db.Pool(path).close()
    ran(app, b, 5)
    assert calcs.restore(app, a, P.WHO)["id"] == a
    assert records(app, a) == kept and calcs.calc_audit(app, a)[0]["detail"] is None


N = 300  # rows per table in the old file


def old_file(path, n=N):
    """A database as Baler made it before #426, with records, an index and a trigger of the user's own on each table,
    and the trash: a deleted calc's records under ids past every id still in the tables, and a purged one."""
    db.Pool(path).close()
    downgrade(path)
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("BEGIN")
    c.executemany("INSERT INTO calc_runs (id, calc_id, version, started_at, seconds, ok) VALUES (?, ?, 1, ?, 0.5, 1)",
                  [(i, i % 7, i * 60.0) for i in range(1, n + 1)])
    c.executemany("INSERT INTO calc_checks (id, calc_id, target, at, auto, compared, differences) "
                  "VALUES (?, ?, 't', ?, 0, 10, 0)", [(i, i % 7, i * 60.0) for i in range(1, n + 1)])
    c.executemany("INSERT INTO calc_failed (id, calc_id, version, target, kind, from_ts, to_ts, steps, error, first_at, "
                  "last_at) VALUES (?, ?, 1, 't', 'error', ?, ?, 1, 'x', 0, 0)",
                  [(i, i % 7, i, i + 1.0) for i in range(1, n + 1)])
    for t in TABLES:
        c.execute(f"CREATE INDEX {t}_mine ON {t} (calc_id, id DESC)")
        c.execute(f"CREATE TRIGGER {t}_guard BEFORE INSERT ON {t} WHEN NEW.calc_id < 0 "
                  "BEGIN SELECT RAISE(ABORT, 'a record has a calc'); END")
    kept = {"calcs": [["id", "name"], [[50, "gone"]]],
            "calc_runs": [["calc_id", "id", "ok"], [[50, n + 7, 1], [50, n + 2, 1]]],
            "calc_checks": [["id", "calc_id"], [[n + 3, 50]]], "calc_failed": [["id", "calc_id"], []]}
    c.execute("INSERT INTO calc_trash (id, name, deleted_at, rows) VALUES (50, 'gone', 0, ?)", (json.dumps(kept),))
    c.execute("INSERT INTO calc_trash (id, name, deleted_at, purged_at) VALUES (51, 'purged', 0, 1)")
    c.execute("COMMIT")
    c.close()


SEQ = {"calc_runs": N + 7, "calc_checks": N + 3, "calc_failed": N}
INSERT = {"calc_runs": "INSERT INTO calc_runs (calc_id, version, started_at) VALUES (1, 1, 0)",
          "calc_checks": "INSERT INTO calc_checks (calc_id, target, at, auto, compared, differences) "
                         "VALUES (1, 't', 0, 0, 0, 0)",
          "calc_failed": "INSERT INTO calc_failed (calc_id, version, target, kind, from_ts, to_ts, steps, error, "
                         "first_at, last_at) VALUES (1, 1, 't', 'x', 0, 0, 0, 'x', 0, 0)"}


def state(path):
    """What must survive the upgrade unchanged: every row of the three tables and of the trash (hashed), every index
    and trigger on them; and, apart, how each table is declared and its sequence."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        h = {}
        for t in (*TABLES, "calc_trash"):
            rows = c.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()
            h[t] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        hung = sorted(c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type != 'table' "
                                "AND tbl_name IN (?, ?, ?)", TABLES).fetchall(), key=repr)
        tables = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
        decl = {t: c.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)).fetchone()[0] for t in TABLES}
        seq = dict(c.execute("SELECT name, seq FROM sqlite_sequence WHERE name IN (?, ?, ?)", TABLES).fetchall())
        return {"rows": h, "hung": hung, "tables": tables}, decl, seq
    finally:
        c.close()


def test_an_old_file_is_rebuilt_once_with_every_row_index_and_trigger(tmp_path):
    path = str(tmp_path / "baler.db")
    old_file(path)
    before, decl, seq = state(path)
    assert seq == {} and not any("AUTOINCREMENT" in s for s in decl.values())
    db.Pool(path).close()
    after, new_decl, seq = state(path)
    assert after == before  # every row, the trash as it was, every index and trigger, no table left over
    assert new_decl == {t: decl[t].replace("PRIMARY KEY,", "PRIMARY KEY AUTOINCREMENT,", 1).replace(
        f"CREATE TABLE {t} (", f'CREATE TABLE "{t}" (', 1) for t in TABLES}  # the name quoted by the rename
    assert seq == SEQ  # past the table's ids and the trash's
    c = sqlite3.connect(path)
    for t in TABLES:
        c.execute(f"DELETE FROM {t} WHERE id = (SELECT max(id) FROM {t})")  # the newest goes
        c.execute(INSERT[t])
        assert c.execute(f"SELECT max(id) FROM {t}").fetchone()[0] == SEQ[t] + 1, t  # before #426: N
        with pytest.raises(sqlite3.IntegrityError, match="a record has a calc"):  # the trigger still fires
            c.execute(INSERT[t].replace("VALUES (1,", "VALUES (-1,"))
    c.commit()
    version = c.execute("PRAGMA schema_version").fetchone()[0]
    c.close()
    was = state(path)
    db.Pool(path).close()  # opened again: nothing to do
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA schema_version").fetchone()[0] == version and state(path) == was
    c.close()


def test_each_table_is_rebuilt_in_one_transaction_that_holds_every_write(tmp_path):
    path = str(tmp_path / "baler.db")
    old_file(path)
    conn = db.Db(path)
    said = []
    conn.sql.set_trace_callback(said.append)
    db._calc_records_autoincrement(conn)
    conn.sql.set_trace_callback(None)
    conn.sql.close()
    txns, inside = [], None
    for s in said:
        word = s.split()[0].upper()
        if word == "BEGIN":
            assert inside is None
            inside = []
        elif word == "COMMIT":
            txns.append(inside)
            inside = None
        elif word in ("CREATE", "INSERT", "DELETE", "DROP", "ALTER", "UPDATE"):
            assert inside is not None, s  # no write outside a transaction
            inside.append(s)
    assert inside is None and len(txns) == 3
    for t, txn in zip(TABLES, txns):
        assert any(s.startswith(f'DROP TABLE "{t}"') for s in txn) and \
            any(s.startswith(f'ALTER TABLE "{t}__autoincrement" RENAME') for s in txn), txn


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
    after, decl, seq = state(path)
    assert after == before and all("AUTOINCREMENT" in s for s in decl.values())
    assert seq == {"calc_runs": n + 7, "calc_checks": n + 3, "calc_failed": n}


# ------------------------------------------------------------------ an install made by the code before #426

BASE = "0b8aca908080e8deba29429d8327ee6c9be6c303"  # main just before #426
REPO = Path(__file__).resolve().parents[1]
BEFORE = """
import json, sys
from baler.single import write_guard
write_guard.MACHINES.setdefault("test", "the test's own setup")
write_guard.CTX.set(write_guard.Writer("test"))
from baler.single import history
history.WRITER.set({"kind": "engine", "admin": False, "actor": "test setup", "ip": None})
sys.path.insert(0, sys.argv[2])
import test_single_calc_record_ids as T
from baler.haystack_import import import_records
from baler.single.app import App
from baler.single import calcs
app = App(sys.argv[1], graph_in_memory=True)
import_records(app.store, [T.oh.from_hayson(r) for r in T.P.RECS], "site")
a, b = T.two_calcs(app)
kept = T.records(app, a)
calcs.delete(app, a, T.P.WHO)
T.ran(app, b, 5)
print(json.dumps({"a": a, "b": b, "kept": kept, "theirs": T.records(app, b)}))
app.close()
"""


@pytest.mark.integration  # the job with the git history: the old install is built by the code before #426
def test_a_calc_deleted_on_an_install_made_before_426_is_restored_there(tmp_path):
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{BASE}^{{commit}}"], capture_output=True,
                      check=False).returncode:
        pytest.fail(f"{BASE} isn't in this checkout's git history (CI: fetch-depth 0; locally: git fetch origin)")
    old = tmp_path / "old"
    src = subprocess.run(["git", "-C", str(REPO), "archive", BASE, "src", "rules"], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(src)) as tar:
        tar.extractall(old, filter="data")
    data_dir = tmp_path / "data"
    rc = subprocess.run([sys.executable, "-c", BEFORE, str(data_dir), str(REPO / "tests")], capture_output=True,
                        timeout=300, check=False, env={**os.environ, "PYTHONPATH": f"{old / 'src'}"},
                        cwd=str(tmp_path))
    assert rc.returncode == 0, rc.stderr.decode()[-3000:]
    made = json.loads(rc.stdout.decode().strip().splitlines()[-1])
    a, b = made["a"], made["b"]
    assert all({r[0] for r in made["kept"][t]} & {r[0] for r in made["theirs"][t]} for t in TABLES)

    from baler.haystack_import import import_records
    from baler.single.app import App

    new = App(data_dir, graph_in_memory=True)  # this code: the upgrade, then the restore
    try:
        import_records(new.store, [oh.from_hayson(r) for r in P.RECS], "site")
        theirs = records(new, b)
        assert {t: [list(r) for r in rows] for t, rows in theirs.items()} == made["theirs"]
        assert calcs.restore(new, a, P.WHO)["id"] == a
        back = records(new, a)
        assert records(new, b) == theirs
        for t in TABLES:
            assert [list(r[1:]) for r in back[t]] == [r[1:] for r in made["kept"][t]], t
            assert not ids(back)[t] & ids(theirs)[t], t
        ran(new, b, 7)
        ran(new, a, 7)
        every = [ids(records(new, x)) for x in (a, b)]
        assert all(not (every[0][t] & every[1][t]) for t in TABLES)
    finally:
        new.close()


# ------------------------------------------------------------------ an older file whose table is empty

# every table start-up rebuilds with AUTOINCREMENT, and a row of it to add
REBUILT = {"points": "INSERT INTO points (uri) VALUES ('urn:point:t/new')",
           "alarms": "INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES ('r', 'p', 'm', 'w', 1)",
           "dirty_log": "INSERT INTO dirty_log (p, from_ms) VALUES (1, 0)",
           **{t: INSERT[t] for t in TABLES}}


def declared(path, t):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return (c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (t,)).fetchone()[0],
                c.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (t,)).fetchone(),
                c.execute("PRAGMA schema_version").fetchone()[0])
    finally:
        c.close()


def add(path, t):
    c = sqlite3.connect(path, isolation_level=None)
    try:
        return c.execute(REBUILT[t]).lastrowid
    finally:
        c.close()


@pytest.mark.parametrize("table", sorted(REBUILT))
def test_an_older_file_whose_table_is_empty_starts_and_its_first_row_is_id_1(tmp_path, table):
    path = str(tmp_path / "baler.db")
    db.Pool(path).close()
    downgrade(path, [table])
    assert "AUTOINCREMENT" not in declared(path, table)[0]
    db.Pool(path).close()  # before: RuntimeError "the rebuilt table is not what was asked for" (points, the calc tables)
    sql, seq, version = declared(path, table)
    assert "AUTOINCREMENT" in sql and seq in (None, (0,))
    db.Pool(path).close()  # started again: nothing to do
    assert declared(path, table) == (sql, seq, version)
    assert add(path, table) == 1


def test_an_empty_calc_table_starts_past_the_ids_the_trash_holds(tmp_path):
    path = str(tmp_path / "baler.db")
    db.Pool(path).close()
    downgrade(path)
    c = sqlite3.connect(path)
    kept = {"calcs": [["id", "name"], [[9, "gone"]]], "calc_runs": [["id", "calc_id"], [[40, 9]]],
            "calc_checks": [["id", "calc_id"], [[7, 9]]], "calc_failed": [["id", "calc_id"], []]}
    c.execute("INSERT INTO calc_trash (id, name, deleted_at, rows) VALUES (9, 'gone', 0, ?)", (json.dumps(kept),))
    c.commit()
    c.close()
    db.Pool(path).close()
    assert [add(path, t) for t in TABLES] == [41, 8, 1]


def test_some_tables_empty_some_not_and_a_start_that_stopped_after_one_table(tmp_path, monkeypatch):
    path = str(tmp_path / "baler.db")
    old_file(path)  # every calc record table full
    downgrade(path, ["points", "alarms", "dirty_log"])
    c = sqlite3.connect(path)
    c.execute("DELETE FROM calc_failed")  # empty, as on most installs
    c.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES ('r', 'p', 'm', 'w', 0)")
    c.commit()
    c.close()
    conn = db.Db(path)  # a start that rebuilt calc_runs and calc_checks, then stopped (the failing start before)
    with monkeypatch.context() as m:
        m.setattr(db, "CALC_RECORDS", ("calc_runs", "calc_checks"))
        db._calc_records_autoincrement(conn)
    conn.sql.close()
    before = {t: declared(path, t)[:2] for t in ("calc_runs", "calc_checks")}
    db.Pool(path).close()
    for t in REBUILT:
        assert "AUTOINCREMENT" in declared(path, t)[0], t
    assert {t: declared(path, t)[:2] for t in ("calc_runs", "calc_checks")} == before  # not rebuilt again
    version = declared(path, "points")[2]
    db.Pool(path).close()
    assert declared(path, "points")[2] == version
    assert {t: add(path, t) for t in REBUILT} == {"points": 1, "alarms": 2, "dirty_log": 1, "calc_runs": SEQ["calc_runs"] + 1,
                                                  "calc_checks": SEQ["calc_checks"] + 1, "calc_failed": 1}


def test_a_trash_or_audit_blob_that_cannot_be_read_does_not_stop_the_start(tmp_path, caplog):
    path = str(tmp_path / "baler.db")
    db.Pool(path).close()
    downgrade(path)
    c = sqlite3.connect(path)
    c.executemany("INSERT INTO calc_trash (id, name, deleted_at, rows) VALUES (?, 'x', 0, ?)", [
        (1, "{not json"), (2, json.dumps({"calc_runs": "neither"})),
        (3, json.dumps({"calc_runs": [["id"], [[500]]], "calc_failed": [["id"], [[70]]], "v": float("nan")})),
        (4, json.dumps({"calc_checks": [["id"], [[float("inf")]]]}))])  # NaN, Infinity: what json.dumps writes
    c.executemany("INSERT INTO calc_audit (ts, calc_id, action, detail) VALUES (0, 1, ?, ?)", [
        ("judge-again", json.dumps({"span": 90, "retried": 1})), ("judge-again", "{bad"),
        ("judge-again", json.dumps({"span": None})), ("restore", json.dumps({"span": 999}))])
    c.commit()
    c.close()
    db.Pool(path).close()
    assert [add(path, t) for t in TABLES] == [501, 1, 91]  # past the trash's 500 and the judged-again span 90
    assert "could not be read" in caplog.text


def test_a_check_that_ends_after_its_calc_was_deleted_is_not_kept(app, monkeypatch):
    a, b = two_calcs(app)
    real, kept = calc_engine.compute_many, {}

    def compute_many(app_, d, jobs, params=None):
        got = real(app_, d, jobs, params)
        if d["name"] == "A":  # while A's check computes, it is deleted
            kept.update(records(app_, a))
            calcs.delete(app_, a, P.WHO)
        return got

    monkeypatch.setattr(calc_engine, "compute_many", compute_many)
    calc_engine.check_target(app, a, now_ms=P.ms(4))
    monkeypatch.undo()
    assert records(app, a) == {t: [] for t in TABLES}  # before: the check was kept, for a calc that does not exist
    ran(app, b, 5)
    calcs.restore(app, a, P.WHO)
    assert records(app, a) == kept and calcs.calc_audit(app, a)[0]["detail"] is None
