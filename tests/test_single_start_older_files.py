"""Baler starts on a data file an older Baler made, and ends with the schema a new install gets (#460).

Each older file is made by RUNNING that older code (tests/legacy_start_install.py on `git archive <commit> src`),
empty or with points, alarms and findings in it. Start-up rebuilds tables with AUTOINCREMENT (points #425, alarms
#418, dirty_log): a rebuild's rename has SQLite check every trigger and view again, so it must run once every table
has every column. It ran points' rebuild before the columns were added, and the trigger findings_rule (#457) reads
findings.pack_rule, a column an older file gets only then: no file from before #425 started."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from baler.single import db

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tests" / "legacy_start_install.py"
# the last commit before each step that changed what start-up rebuilds; the one before #418 is in no public history
# (main starts after it): its file is built only in a clone that holds it
OLDER = {"before #418": "631e9b99fc8860b4bf7fe71baa0c511be3eefdf3",
         "before #425": "9fc9ab5f0a3b0e39086009f38a100d566b582307",
         "before #457": "01ba1c90764de372f0483fa9020c7ccdc11e1fb4"}
PRIVATE = {"before #418"}


@pytest.fixture(scope="session")
def older_src(tmp_path_factory):
    """{name: the older code's src/ directory}, each taken with git archive (fetched first in a shallow clone)."""
    got: dict[str, str | None] = {}
    with open(tmp_path_factory.getbasetemp().parent / "baler-460-legacy-fetch.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one fetch at a time: xdist workers share git's shallow.lock
        for name, sha in OLDER.items():
            archive = ["git", "-C", str(ROOT), "archive", sha, "src", "rules", "ontology"]  # what an import reads too
            ar = subprocess.run(archive, capture_output=True, check=False)
            if ar.returncode and name not in PRIVATE:
                subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "--depth=1", "origin", sha],
                               capture_output=True, timeout=300, check=False)
                ar = subprocess.run(archive, capture_output=True, check=False)
            if ar.returncode:
                got[name] = None
                continue
            tree = tmp_path_factory.mktemp("baler-" + sha[:9])
            subprocess.run(["tar", "-x", "-C", str(tree)], input=ar.stdout, check=True)
            got[name] = str(tree / "src")
    return got


def older_file(older_src, name, path, data):
    src = older_src[name]
    if src is None:
        why = f"{OLDER[name]} ({name}) is not in this checkout and could not be fetched"
        if name in PRIVATE:
            pytest.skip(why + ": it is in no public history")
        if os.environ.get("CI"):
            pytest.fail(why)
        pytest.skip(why)
    run = subprocess.run([sys.executable, str(BUILD), str(path), *([data if isinstance(data, str) else "data"] if data else [])],
                         env={**os.environ, "PYTHONPATH": src}, capture_output=True, text=True, timeout=300,
                         check=False)
    assert run.returncode == 0, run.stderr[-3000:]


def _norm(sql: str) -> str:
    sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.DOTALL)
    sql = re.sub(r"\bIF NOT EXISTS\b", " ", re.sub(r'"(\w+)"', r"\1", sql), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", sql).strip()


def shape(path):
    """The schema, as what it does: each table's columns (in any order: an older file has its added columns last),
    whether it is AUTOINCREMENT or WITHOUT ROWID; each index, trigger and view's SQL, normalised."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = {}
        for typ, name, tbl, sql in c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                                             "WHERE name NOT LIKE 'sqlite_%'").fetchall():
            if typ == "table":
                cols = sorted((r[1], r[2].upper(), r[3], r[4], r[5]) for r in c.execute(f'PRAGMA table_info("{name}")'))
                out[typ, name] = (" AUTOINCREMENT" in _norm(sql).upper(), "WITHOUT ROWID" in _norm(sql).upper(), cols)
            else:
                out[typ, name] = (tbl, _norm(sql or ""))
        return out
    finally:
        c.close()


def rows(path, only=None):
    """Every row of every table, as text (of the columns `only` names for a table: an older file's own)."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = {}
        for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
            if only is not None and t not in only:
                continue
            cols = (only or {}).get(t) or [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]
            out[t] = Counter(map(repr, c.execute("SELECT " + ", ".join(f'"{x}"' for x in cols) + f' FROM "{t}"')))
        return out
    finally:
        c.close()


def columns(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {t: [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')] for (t,) in
                c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()}
    finally:
        c.close()


def checked(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute("PRAGMA integrity_check").fetchone()[0], c.execute("PRAGMA schema_version").fetchone()[0]
    finally:
        c.close()


def schema_is_whole(conn):
    """What a rebuild's rename has SQLite do: check every trigger and view in the file against the tables as they
    are. Done on a rename of meta, rolled back."""
    conn.sql.execute("SAVEPOINT whole")
    try:
        conn.sql.execute('ALTER TABLE meta RENAME TO "meta__whole"')
    finally:
        conn.sql.execute("ROLLBACK TO whole")
        conn.sql.execute("RELEASE whole")


@pytest.fixture(scope="session")
def fresh(tmp_path_factory):
    path = tmp_path_factory.mktemp("fresh") / "baler.db"
    db.Pool(str(path)).close()
    return shape(path)


@pytest.fixture(scope="session")
def fresh_app(tmp_path_factory):
    """The schema a new install has once Baler itself has started on it (its other stores' tables too)."""
    from baler.single.app import App

    d = tmp_path_factory.mktemp("fresh-app")
    App(d, graph_in_memory=True).close()
    return shape(d / "baler.db")


CASES = [pytest.param(name, data, id=f"{name}, {'with points, alarms and findings' if data else 'empty'}")
         for name in OLDER for data in (False, True)]  # an empty file too: its empty tables are rebuilt as well (#426)


@pytest.mark.parametrize("name, data", CASES)
def test_baler_starts_on_an_older_file_and_ends_with_a_new_installs_schema(older_src, fresh, fresh_app, tmp_path,
                                                                            monkeypatch, name, data):
    path = tmp_path / "baler.db"
    older_file(older_src, name, path, data)
    own = columns(path)
    before = rows(path)
    # every rebuild at start-up finds every trigger and view whole, as its rename needs (#460: findings_rule)
    for fn in [n for n in dir(db) if n.endswith("_autoincrement") and n != "_autoincrement"]:
        real = getattr(db, fn)

        def first_whole(conn, real=real):
            schema_is_whole(conn)
            return real(conn)
        monkeypatch.setattr(db, fn, first_whole)
    db.Pool(str(path)).close()  # before #460, on a file from before #425: "error in trigger findings_rule"
    monkeypatch.undo()
    assert checked(path)[0] == "ok"
    assert shape(path) == fresh  # every table, column, index and trigger as a new install has it
    after = rows(path, own)
    assert {t: before[t] - after[t] for t in before if before[t] - after[t]} == {}  # every row kept, as it was
    assert [sum(before[t].values()) for t in ("points", "alarms", "findings")] == ([4, 3, 2] if data else [0, 0, 0])
    was = (rows(path), checked(path))
    db.Pool(str(path)).close()  # started again: nothing changes
    assert (rows(path), checked(path)) == was
    # #475: Baler's start decides, once, whether each period stored before began where it is stored (fault_dates
    # .fill, after every column exists); its older columns, and every frozen snapshot, are left as they were
    from baler.single.app import App

    App(tmp_path, graph_in_memory=True).close()
    assert shape(path) == fresh_app and checked(path)[0] == "ok"
    after = rows(path, own)
    assert {t: before[t] - after[t] for t in before if before[t] - after[t]} == {}
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert c.execute("SELECT count(*) FROM alarms WHERE start_known IS NULL OR opened_why IS NULL").fetchone() == (0,)
    finally:
        c.close()
    was = (rows(path), checked(path))
    App(tmp_path, graph_in_memory=True).close()  # started again: nothing decided again
    assert (rows(path), checked(path)) == was


def test_daily_energy_an_older_baler_stored_is_computed_again_on_the_sites_days(older_src, fresh_app, tmp_path):
    """#614: older code stored a New York site's daily energy on its UTC-tagged meter's days. The start clears what says
    it was computed, once, and nothing stored; the engine's next pass leaves what a new install computes."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from baler.single import calc_engine
    from baler.single import history as hist
    from baler.single.app import App

    old, new = tmp_path / "old" / "baler.db", tmp_path / "new" / "baler.db"
    older_file(older_src, "before #425", old, "energy")
    older_file({"before #425": str(ROOT / "src")}, "before #425", new, "energy")

    def stored(app):
        with app.pool.connection() as conn:
            [out] = [u for (u,) in conn.execute("SELECT uri FROM points WHERE uri NOT LIKE '%m1.kwh'")]
            t, v = hist.read_arrays(conn, out)
            return {datetime.fromtimestamp(a / 1000, ZoneInfo("America/New_York")).isoformat(): float(b) for a, b in zip(t, v)}

    before = rows(old, {"calc_versions": None, "chunks": None, "hot": None})
    app = App(old.parent)
    try:
        assert all("T20:00" in t for t in stored(app)) and stored(app)
        assert rows(old, {"calc_spans": None})["calc_spans"].total() == 0
        assert rows(old, {t: None for t in before}) == before  # no reading, stored value or definition went
        calc_engine.tick(app, int(datetime(2026, 6, 6, 23, 1, tzinfo=ZoneInfo("UTC")).timestamp() * 1000))
        got = stored(app)
    finally:
        app.close()
    assert shape(old) == fresh_app
    spans = rows(old, {"calc_spans": None})
    app = App(new.parent)
    try:
        assert got == stored(app) and len(got) >= 4 and all("T00:00" in t for t in got), got
    finally:
        app.close()
    shutil.copytree(old.parent, tmp_path / "again")  # this process still holds the first graph's lock
    App(tmp_path / "again").close()  # started again: not cleared again
    assert spans["calc_spans"].total() == 1 and rows(tmp_path / "again" / "baler.db", {"calc_spans": None}) == spans
