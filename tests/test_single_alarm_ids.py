"""An alarm id is never handed out twice (#418).

Alarm rows are deleted (calc_periods rewrites a point's periods, a back-fill replay drops its rows), while
notify_log, alarm_mutes and finding_occurrences keep the alarm id. With a plain INTEGER PRIMARY KEY, deleting the
newest row and inserting again reuses its id, so the new alarm inherits the old one's notifications (its open is
never sent), its mute and its finding link. Written so that what is missing fails on an assertion."""
from __future__ import annotations

import sqlite3

from test_single_findings import NOW, app  # noqa: F401 - fixtures

from baler.single import mutes, notify
from baler.single.db import Pool


def _alarm(conn, point, opened):
    return conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) "
                        "VALUES ('r-ids', ?, 'Heat and cool together', 'warning', ?, 1) RETURNING id",
                        (point, opened)).fetchone()[0]


def _target(app):  # noqa: F811
    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))
    return t


def test_a_new_alarm_after_the_newest_was_deleted_is_notified(app):  # noqa: F811
    t = _target(app)
    with app.pool.connection() as conn:
        old = _alarm(conn, "urn:point:a", NOW)
        conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?, ?, 'open', ?, 1)",
                     (old, t["id"], NOW + 60))
        conn.execute("DELETE FROM alarms WHERE id = ?", (old,))  # as a period rewrite or a replay does
        new = _alarm(conn, "urn:point:b", NOW + 600)
    assert new != old, "the deleted alarm's id was handed out again"
    owed = [(e, a["id"]) for _t, e, a in notify.owed(app, NOW + 700)]
    assert ("open", new) in owed, f"the new alarm's open was taken as already sent: {owed}"


def test_a_new_alarm_does_not_inherit_a_deleted_alarms_mute(app):  # noqa: F811
    _target(app)
    with app.pool.connection() as conn:
        old = _alarm(conn, "urn:point:a", NOW)
    mutes.mute(app, old, "operator@example.com", "known, parts on order", NOW + 86400, now=NOW + 60)
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM alarms WHERE id = ?", (old,))
        new = _alarm(conn, "urn:point:b", NOW + 600)
    assert new not in mutes.active(app, NOW + 700), "the new alarm came in muted by another alarm's mute"


def test_an_older_file_gets_alarms_that_never_reuse_an_id(tmp_path):
    """A file from before: a plain id. The rebuild keeps every row, column and index, and starts the sequence past
    every alarm id any table still holds (found by column name, not a list)."""
    f = tmp_path / "old.db"
    Pool(f).close()
    s = sqlite3.connect(f)
    sql = s.execute("SELECT sql FROM sqlite_master WHERE name = 'alarms'").fetchone()[0]
    plain = sql.replace("AUTOINCREMENT", "").replace("autoincrement", "")
    cols = [r[1] for r in s.execute("PRAGMA table_info(alarms)")]
    idx = [r[0] for r in s.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'alarms' "
                                   "AND sql IS NOT NULL")]
    s.executescript("DROP TABLE alarms;" + plain.replace("alarms", "alarms", 1) + ";" + ";".join(idx) + ";")
    s.execute("INSERT INTO alarms (id, rule_id, point_uri, message, severity, opened_at, inputs_valid) "
              "VALUES (5, 'r', 'urn:point:a', 'm', 'warning', 100, 1)")
    # ids 6..9 were handed out and deleted; other tables still name them
    s.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (7, 't', 'open', 1, 1)")
    s.execute("INSERT INTO alarm_mutes (alarm_id, who, reason, at, until) VALUES (8, 'w', 'r', 1, 2)")
    s.execute("INSERT INTO finding_occurrences (finding_id, alarm_id, point_uri, opened_at, seen_at) "
              "VALUES (1, 9, 'urn:point:a', 100, 100)")
    s.commit()
    s.close()
    p = Pool(f)
    with p.connection() as conn:
        assert "AUTOINCREMENT" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'alarms'").fetchone()[0].upper()
        assert [r[1] for r in conn.execute("PRAGMA table_info(alarms)")] == cols, "a column was lost"
        assert conn.execute("SELECT id, point_uri, inputs_valid FROM alarms").fetchall() == [(5, "urn:point:a", 1)]
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'alarms'")}
        want = {r.split()[5] if r.split()[2] == "IF" else r.split()[2] for r in idx}
        assert want <= have, f"indexes lost: {want - have}"
        new = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                           "VALUES ('r', 'urn:point:b', 'm', 'warning', 200) RETURNING id").fetchone()[0]
    p.close()
    assert new == 10, f"id {new}: not past every alarm id another table still holds (9)"


def _old_file(tmp_path, create=None, extra=""):
    """A file as from before #418: alarms with a plain id (or `create` as given), rows 1..7, then `extra` SQL."""
    f = tmp_path / "old.db"
    Pool(f).close()
    s = sqlite3.connect(f)
    sql = s.execute("SELECT sql FROM sqlite_master WHERE name = 'alarms'").fetchone()[0]
    idx = [r[0] for r in s.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'alarms' "
                                   "AND sql IS NOT NULL")]
    plain = create or sql.replace(" AUTOINCREMENT", "")
    s.executescript("DROP TABLE alarms;" + plain + ";" + ";".join(idx) + ";")
    for i in range(1, 8):
        s.execute("INSERT INTO alarms (id, rule_id, point_uri, message, severity, opened_at) "
                  "VALUES (?, 'r', 'urn:point:a', 'm', 'warning', ?)", (i, 100 + i))
    s.executescript(extra)
    s.commit()
    s.close()
    return f, sql


def _next_id(f):
    try:
        p = Pool(f)
    except Exception as e:  # noqa: BLE001 - the upgrade must open the file, whatever it holds
        raise AssertionError(f"the file did not open after the upgrade: {type(e).__name__}: {e}") from None
    with p.connection() as conn:
        new = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                           "VALUES ('r', 'urn:point:new', 'm', 'warning', 900) RETURNING id").fetchone()[0]
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'alarms'").fetchone()[0]
    p.close()
    return new, sql


def test_the_sequence_starts_past_what_findings_have_already_read(tmp_path):
    """Review of 842620f (HIGH): findings.sync reads alarms with id > findings_alarm_seen. Ids 8..10 were read and
    then deleted (a replay re-run): a new alarm numbered 8 would never become a finding."""
    f, _ = _old_file(tmp_path, extra="INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_alarm_seen', '10');"
                                     "INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_from_alarm', '9');")
    new, _ = _next_id(f)
    assert new == 11, f"id {new}: at or below findings_alarm_seen (10), so findings would never read it"


def test_every_meta_key_the_code_writes_is_classed_as_an_alarm_id_or_not():
    """A new watermark on alarm ids must join ALARM_ID_META, or the upgrade's sequence could start below it."""
    import pathlib
    import re

    from baler.single import db

    src = pathlib.Path(db.__file__).parent
    keys = set()
    bound = []
    for p in src.rglob("*.py"):
        text = p.read_text()
        keys |= set(re.findall(r"INTO meta \(k, ?v\) VALUES \('([A-Za-z0-9_]+)'", text))
        keys |= set(re.findall(r"UPDATE meta SET v ?= ?[^;\"]*?WHERE k ?= ?'([A-Za-z0-9_]+)'", text))
        bound += [f"{p.name}: {m}" for m in re.findall(r"INTO meta \(k, ?v\) VALUES \(\?[^\"]*|UPDATE meta [^\"]*k ?= ?\?", text)]
    assert keys, "the scan found no meta writes: it no longer matches the code"
    assert not bound, f"a meta key written from a variable can't be classed by this scan; write it literally: {bound}"
    unclassed = keys - set(getattr(db, "ALARM_ID_META", ())) - set(getattr(db, "META_NOT_ALARM_IDS", ()))
    assert not unclassed, f"meta keys neither in ALARM_ID_META nor in META_NOT_ALARM_IDS: {sorted(unclassed)}"


def test_a_comment_naming_autoincrement_does_not_skip_the_rebuild(tmp_path):
    """Review of 842620f (MEDIUM): the guard looked for the word anywhere in the CREATE text, and the rewrite took
    the first `id INTEGER PRIMARY KEY` text, even one in a comment."""
    f0 = tmp_path / "schema.db"
    Pool(f0).close()
    s = sqlite3.connect(f0)
    plain = s.execute("SELECT sql FROM sqlite_master WHERE name = 'alarms'").fetchone()[0].replace(" AUTOINCREMENT", "")
    s.close()
    commented = plain.replace("(", "( -- not AUTOINCREMENT yet; a draft had id INTEGER PRIMARY KEY here\n", 1)
    (tmp_path / "c").mkdir()
    f, _ = _old_file(tmp_path / "c", create=commented, extra="DELETE FROM alarms WHERE id = 7;")
    s = sqlite3.connect(f)
    s.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_alarm_seen', '0')")
    s.commit()
    s.close()
    p = Pool(f)
    with p.connection() as conn:
        a = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                         "VALUES ('r', 'urn:point:c', 'm', 'warning', 900) RETURNING id").fetchone()[0]
        conn.execute("DELETE FROM alarms WHERE id = ?", (a,))
        b = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                         "VALUES ('r', 'urn:point:d', 'm', 'warning', 901) RETURNING id").fetchone()[0]
    p.close()
    assert b != a, f"id {a} handed out twice: the upgrade was skipped or rewrote the comment, not the column"


def test_a_trigger_and_a_view_on_alarms_are_kept(tmp_path):
    """Review of 842620f (MEDIUM): a trigger on alarms was dropped silently; a view naming alarms stopped the start."""
    f, _ = _old_file(tmp_path, extra=(
        "CREATE TABLE alarm_audit (n INTEGER);"
        "CREATE TRIGGER alarms_counted AFTER INSERT ON alarms BEGIN INSERT INTO alarm_audit VALUES (new.id); END;"
        "CREATE VIEW open_alarms AS SELECT id, point_uri FROM alarms WHERE cleared_at IS NULL;"))
    new, _ = _next_id(f)
    s = sqlite3.connect(f)
    assert s.execute("SELECT n FROM alarm_audit").fetchall() == [(new,)], "the trigger on alarms was lost"
    assert (new, "urn:point:new") in s.execute("SELECT id, point_uri FROM open_alarms").fetchall(), "the view was lost"
    s.close()


def test_text_in_an_alarm_id_column_does_not_stop_the_upgrade(tmp_path):
    f, _ = _old_file(tmp_path, extra="INSERT INTO notify_log (alarm_id, target_id, event, at, ok) "
                                     "VALUES ('junk', 't', 'open', 1, 1);")
    new, _ = _next_id(f)
    assert new == 8


REST = ("rule_id TEXT NOT NULL, point_uri TEXT NOT NULL, message TEXT NOT NULL, severity TEXT NOT NULL, "
        "opened_at REAL NOT NULL, cleared_at REAL, acked_at REAL, acked_by TEXT")
ODD = {  # review of 5094ad6 (MEDIUM): legal forms, made by hand or by SQLite itself after a RENAME
    "quoted name": (f'CREATE TABLE "alarms" (id INTEGER PRIMARY KEY, {REST})', ""),
    "bracket ident like a decl": (f"CREATE TABLE alarms ([x id integer primary key autoincrement] TEXT, "
                                  f"id INTEGER PRIMARY KEY, {REST})", ""),
    "backtick then a string": (f"CREATE TABLE alarms (`it's` TEXT DEFAULT 'id integer primary key autoincrement', "
                               f"id INTEGER PRIMARY KEY, {REST})", ""),
    "ASC and ON CONFLICT": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY ASC ON CONFLICT ABORT, {REST})", ""),
    "already, quoted id": (f'CREATE TABLE alarms ("id" INTEGER PRIMARY KEY AUTOINCREMENT, {REST})', ""),
    "already, ASC": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY ASC AUTOINCREMENT, {REST})", ""),
    "view on a view": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY, {REST})",
                       "CREATE VIEW v1 AS SELECT id, point_uri FROM alarms; CREATE VIEW v2 AS SELECT id FROM v1;"),
    "instead-of trigger, body silent": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY, {REST})",
                                        "CREATE VIEW oa AS SELECT id FROM alarms; CREATE TRIGGER oa_del INSTEAD OF "
                                        "DELETE ON oa BEGIN INSERT INTO meta (k, v) VALUES ('x', OLD.id); END;"),
    "a quoted name that reads like the id column": (
        f'CREATE TABLE alarms ("note, id INTEGER PRIMARY KEY AUTOINCREMENT" TEXT, id INTEGER PRIMARY KEY, {REST})', ""),
    "a parenthesis inside quoted names": (f'CREATE TABLE alarms ([e (f] TEXT, "a), b" TEXT, id INTEGER PRIMARY KEY, {REST})',
                                          ""),
    "a view chain whose names need quotes": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY, {REST})",
                                             'CREATE VIEW "c 1" AS SELECT id FROM alarms; CREATE VIEW "c 2" AS SELECT '
                                             'id FROM "c 1"; CREATE TRIGGER t2 INSTEAD OF DELETE ON "c 2" BEGIN '
                                             "INSERT INTO meta (k, v) VALUES ('x', OLD.id); END;"),
    "a constraint named autoincrement": (f'CREATE TABLE alarms (id INTEGER CONSTRAINT "autoincrement" PRIMARY KEY, {REST})',
                                         ""),
    "a check naming autoincrement": (f'CREATE TABLE alarms (id INTEGER PRIMARY KEY CHECK (id IS NOT "autoincrement"), '
                                     f"{REST})", ""),
    "view quoting alarms": (f"CREATE TABLE alarms (id INTEGER PRIMARY KEY, {REST})",
                            'CREATE VIEW "q ""v""" AS SELECT id FROM "alarms";'),
}


import pytest  # noqa: E402


@pytest.mark.parametrize("name", list(ODD))
def test_an_odd_but_legal_alarms_table_is_upgraded_and_keeps_its_objects(tmp_path, name):
    ddl, extra = ODD[name]
    f = tmp_path / "odd.db"
    Pool(f).close()
    s = sqlite3.connect(f)
    s.executescript("DROP TABLE alarms; DELETE FROM sqlite_sequence WHERE name = 'alarms';" + ddl + ";")
    for i in range(1, 6):
        s.execute("INSERT INTO alarms (id, rule_id, point_uri, message, severity, opened_at) "
                  "VALUES (?, 'r', ?, 'm', 'warning', ?)", (i, f"u{i}", i))
    s.executescript(extra)
    s.commit()
    objs = sorted(s.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('view', 'trigger')").fetchall())
    s.close()
    try:
        Pool(f).close()
    except Exception as e:  # noqa: BLE001
        raise AssertionError(f"{name}: the file did not open after the upgrade: {type(e).__name__}: {e}") from None
    s = sqlite3.connect(f)
    assert sorted(s.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('view', 'trigger')").fetchall()) \
        == objs, f"{name}: a view or trigger was lost or changed"
    s.execute("DELETE FROM alarms WHERE id = 5")
    new = s.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                    "VALUES ('r', 'new', 'm', 'warning', 99) RETURNING id").fetchone()[0]
    s.close()
    assert new == 6, f"{name}: id {new} handed out again"
