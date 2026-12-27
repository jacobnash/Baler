"""A site calendar entry's id is never handed out twice, so a delete by an old id never removes a newer entry (#437).

site_calendar was INTEGER PRIMARY KEY without AUTOINCREMENT: once the newest entry was deleted, the next entry took
its id, and a delete sent from a page still showing the old entry (another browser tab) removed the new one. The
table is AUTOINCREMENT now; an existing file is rebuilt once on start (db._autoincrement)."""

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
import test_single_calendar as C

from baler.single import db, site_calendar

live = C.live
ENV = {**os.environ, "PYTHONPATH": str(Path(db.__file__).resolve().parents[2])}


def test_a_delete_by_the_id_of_an_entry_deleted_already_leaves_the_entry_made_since(live):
    import requests

    app, base, site = live
    a = C._login(base, "admin@example.com")
    e = {"site": site, "from": "2026-03-16", "to": "2026-03-20", "kind": "closed", "label": "March break"}
    requests.post(base + "/calendar", headers=a, json={**e, "from": "2026-02-16", "to": None, "kind": "holiday",
                                                       "label": "Family Day"}).raise_for_status()
    [newest] = requests.post(base + "/calendar", headers=a, json=e).json()["added"]
    assert requests.delete(base + f"/calendar/{newest['id']}", headers=a).json() == {"deleted": True}  # one tab
    [made] = requests.post(base + "/calendar", headers=a, json={**e, "label": "Spring break"}).json()["added"]
    r = requests.delete(base + f"/calendar/{newest['id']}", headers=a)  # the other tab, still showing the old entry
    assert r.status_code == 404 and r.json() == {"deleted": False, "error": "no such entry"}  # before #437: 200, removed
    assert made["id"] > newest["id"]  # before #437: the same id
    got = requests.get(base + "/calendar", params={"site": site}, headers=a).json()
    assert [(x["id"], x["label"]) for x in got] == [(newest["id"] - 1, "Family Day"), (made["id"], "Spring break")]
    assert site_calendar.delete(app, newest["id"]) is False  # nothing removed, and said
    assert len(site_calendar.entries(app, site)) == 2


# ------------------------------------------------------------------ a file from before #437

OLD = """CREATE TABLE site_calendar (
    id INTEGER PRIMARY KEY, site_ref TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    kind TEXT NOT NULL, label TEXT, created_by TEXT, created_at REAL)"""
N = 200  # entries made; every third since deleted, but not the newest
EXTRA = ("CREATE INDEX site_calendar_mine ON site_calendar (site_ref, start_date)",
         ("CREATE TRIGGER site_calendar_kind BEFORE INSERT ON site_calendar WHEN NEW.kind = '' "
          "BEGIN SELECT RAISE(ABORT, 'an entry has a kind'); END"))


def old_file(path, n=N):
    """A database as Baler made it before #437, with an index and a trigger of the user's own on the calendar."""
    db.Pool(path).close()
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("BEGIN")
    for q in (OLD, *EXTRA):
        c.execute(q)
    c.executemany("INSERT INTO site_calendar (id, site_ref, start_date, end_date, kind, label, created_by, created_at) "
                  "VALUES (?, 's1', ?, ?, 'closed', ?, 'admin@example.com', ?)",
                  [(i, f"2026-01-{i % 28 + 1:02d}", f"2026-01-{i % 28 + 1:02d}", f"entry {i}", i * 1.5)
                   for i in range(1, n + 1)])
    c.execute("DELETE FROM site_calendar WHERE id % 3 = 0 AND id < ?", (n - 1,))
    c.execute("COMMIT")
    c.close()


def state(path):
    """Every row (hashed), index and trigger of the calendar; and, apart, its definition and its sequence."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = c.execute("SELECT * FROM site_calendar ORDER BY id").fetchall()
        hung = sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'site_calendar' "
                                "AND type != 'table'").fetchall(), key=repr)
        tables = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'site_calendar'").fetchone()[0]
        seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name = 'site_calendar'").fetchone()
        return {"rows": (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()), "hung": hung,
                "tables": tables}, sql, seq
    finally:
        c.close()


def start(path):
    """What Baler does with the table when it starts (site_calendar.register)."""
    conn = db.Db(path)
    try:
        site_calendar.create(conn)
    finally:
        conn.sql.close()


ADD = ("INSERT INTO site_calendar (site_ref, start_date, end_date, kind) VALUES ('s1', '2026-05-01', '2026-05-01', "
       "'holiday')")


def test_an_old_file_is_rebuilt_once_with_every_row_index_and_trigger(tmp_path):
    path = str(tmp_path / "baler.db")
    old_file(path)
    before, sql, seq = state(path)
    assert sql == OLD and seq is None
    start(path)
    after, new_sql, seq = state(path)
    assert after == before  # every row, the index, the trigger, no table left over
    assert new_sql == OLD.replace("CREATE TABLE site_calendar", 'CREATE TABLE "site_calendar"').replace(
        "PRIMARY KEY,", "PRIMARY KEY AUTOINCREMENT,")
    assert seq == (N,)
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("DELETE FROM site_calendar WHERE id = ?", (N,))  # the newest goes
    assert c.execute(ADD).lastrowid == N + 1  # before #437: N
    with pytest.raises(sqlite3.IntegrityError, match="an entry has a kind"):  # the trigger still fires
        c.execute(ADD.replace("'holiday'", "''"))
    version = c.execute("PRAGMA schema_version").fetchone()[0]
    c.close()
    was = state(path)
    start(path)  # started again: nothing to do
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA schema_version").fetchone()[0] == version and state(path) == was
    c.close()


def test_a_new_file_never_reuses_an_id(tmp_path):
    path = str(tmp_path / "baler.db")
    db.Pool(path).close()
    start(path)
    c = sqlite3.connect(path, isolation_level=None)
    first = c.execute(ADD).lastrowid
    c.execute("DELETE FROM site_calendar WHERE id = ?", (first,))
    assert c.execute(ADD).lastrowid == first + 1  # before #437: first
    c.close()


@pytest.mark.parametrize("others", [False, True])
def test_an_old_file_whose_calendar_is_empty_starts_and_its_first_entry_is_id_1(tmp_path, others):
    path = str(tmp_path / "baler.db")
    old_file(path, n=0)  # no entry ever made, as on most installs
    if others:  # another table's sequence row beside it
        c = sqlite3.connect(path)
        c.execute("INSERT INTO dirty_log (p, from_ms) VALUES (1, 0)")
        c.commit()
        c.close()
    start(path)  # before: RuntimeError "the rebuilt table is not what was asked for", and Baler did not start
    _rows, sql, seq = state(path)
    assert "AUTOINCREMENT" in sql and seq in (None, (0,))
    c = sqlite3.connect(path)
    version = c.execute("PRAGMA schema_version").fetchone()[0]
    c.close()
    start(path)  # started again: nothing to do
    c = sqlite3.connect(path, isolation_level=None)
    assert c.execute("PRAGMA schema_version").fetchone()[0] == version
    assert c.execute(ADD).lastrowid == 1
    c.close()


def test_the_rebuild_is_one_transaction_that_holds_every_write(tmp_path):
    path = str(tmp_path / "baler.db")
    old_file(path)
    conn = db.Db(path)
    said = []
    conn.sql.set_trace_callback(said.append)
    site_calendar.create(conn)
    conn.sql.set_trace_callback(None)
    conn.sql.close()
    words = [s.split()[0].upper() for s in said]
    assert words.count("BEGIN") == 1 and words.count("COMMIT") == 1
    b, e = words.index("BEGIN"), words.index("COMMIT")
    for i, (w, s) in enumerate(zip(words, said)):
        if w in ("INSERT", "DELETE", "DROP", "ALTER", "UPDATE") or (w == "CREATE" and "IF NOT EXISTS" not in s):
            assert b < i < e, s  # no write outside it (the schema's own CREATE ... IF NOT EXISTS: a no-op here)
    assert any(s.startswith('DROP TABLE "site_calendar"') for s in said[b:e])


def test_several_processes_starting_on_an_old_file_at_once_rebuild_it_once(tmp_path):
    path = str(tmp_path / "baler.db")
    n = 30000
    old_file(path, n=n)
    before = state(path)[0]
    code = ("import sys; from baler.single import db, site_calendar; c = db.Db(sys.argv[1]); "
            "site_calendar.create(c); c.sql.close()")
    procs = [subprocess.Popen([sys.executable, "-c", code, path], env=ENV, stderr=subprocess.PIPE) for _ in range(4)]
    for p in procs:
        err = p.communicate(timeout=300)[1]
        assert p.returncode == 0, err.decode()[-2000:]
    after, sql, seq = state(path)
    assert after == before and "AUTOINCREMENT" in sql and seq == (n,)


# ------------------------------------------------------------------ an install made by the code before #437

BASE = "0b8aca908080e8deba29429d8327ee6c9be6c303"  # main just before #437
REPO = Path(__file__).resolve().parents[1]
SITE = {"id": {"_kind": "ref", "val": "s1"}, "dis": "S1", "site": {"_kind": "marker"}, "tz": "Toronto"}
BEFORE = """
import json, sys
import openhay as oh
from baler.single import write_guard
write_guard.MACHINES.setdefault("test", "the test's own setup")
write_guard.CTX.set(write_guard.Writer("test"))
from baler.haystack_import import import_records
from baler.single.app import App
from baler.single import site_calendar
app = App(sys.argv[1], graph_in_memory=True)
import_records(app.store, [oh.from_hayson(json.loads(sys.argv[2]))], "site")
site = app.backend.read_filter("site", 1)[0]["id"].id
made = site_calendar.add(app, [{"site": site, "from": f"2026-0{m}-01", "kind": "holiday", "label": f"m{m}"}
                               for m in range(1, 6)], "admin@example.com")
site_calendar.delete(app, made[1]["id"])
site_calendar.delete(app, made[-1]["id"])  # the newest
print(json.dumps({"site": site, "made": [m["id"] for m in made], "entries": site_calendar.entries(app)}))
app.close()
"""


@pytest.mark.integration  # the job with the git history: the old install is built by the code before #437
def test_an_install_made_before_437_keeps_its_entries_and_from_then_on_never_reuses_an_id(tmp_path):
    oh = pytest.importorskip("openhay")
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{BASE}^{{commit}}"], capture_output=True,
                      check=False).returncode:
        pytest.fail(f"{BASE} isn't in this checkout's git history (CI: fetch-depth 0; locally: git fetch origin)")
    old = tmp_path / "old"
    src = subprocess.run(["git", "-C", str(REPO), "archive", BASE, "src", "rules"], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(src)) as tar:
        tar.extractall(old, filter="data")
    data_dir = tmp_path / "data"
    rc = subprocess.run([sys.executable, "-c", BEFORE, str(data_dir), json.dumps(SITE)], capture_output=True,
                        timeout=300, check=False, env={**os.environ, "PYTHONPATH": f"{old / 'src'}"},
                        cwd=str(tmp_path))
    assert rc.returncode == 0, rc.stderr.decode()[-3000:]
    was = json.loads(rc.stdout.decode().strip().splitlines()[-1])
    assert "AUTOINCREMENT" not in state(str(data_dir / "baler.db"))[1]

    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(data_dir, graph_in_memory=True)  # this code: the upgrade on start
    try:
        import_records(app.store, [oh.from_hayson(SITE)], "site")
        assert site_calendar.entries(app) == was["entries"]  # every entry, under its id
        _rows, sql, seq = state(str(data_dir / "baler.db"))
        assert "AUTOINCREMENT" in sql and seq == (max(e["id"] for e in was["entries"]),)
        # the newest deleted before the upgrade is not known any more: its id may be given out once (said in
        # site_calendar.create). From here on, none is given out twice
        [x] = site_calendar.add(app, [{"site": was["site"], "from": "2026-07-01", "kind": "closed"}], None)
        assert site_calendar.delete(app, x["id"])
        [y] = site_calendar.add(app, [{"site": was["site"], "from": "2026-08-01", "kind": "closed"}], None)
        assert y["id"] == x["id"] + 1
        assert site_calendar.delete(app, x["id"]) is False  # the stale delete removes nothing
        assert [e["id"] for e in site_calendar.entries(app)] == [*(e["id"] for e in was["entries"]), y["id"]]
    finally:
        app.close()
