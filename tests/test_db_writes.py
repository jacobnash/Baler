"""tests/_db_writes.py: it sees every write, including one whose statement was prepared before the watch began."""

from __future__ import annotations

import contextlib
import sqlite3

from _db_writes import record_writes


def _writer(conn):  # the same UPDATE text each time: a prepared statement Python's sqlite3 would cache
    conn.execute("UPDATE t SET state = 'x' WHERE id = 1")


def _allowed(conn):
    conn.execute("UPDATE t SET state = 'y' WHERE id = 1")


def _setup(conn):
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, state TEXT, other TEXT)")
    conn.execute("INSERT INTO t (id, state) VALUES (1, 'a')")


def _made(path):
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        _setup(conn)


def test_a_write_run_before_the_watch_and_again_inside_it_is_recorded(tmp_path):
    with record_writes({"t"}, allow={(__name__, "_allowed")}, roots=(__name__,)) as w:
        conn = sqlite3.connect(tmp_path / "x.db")
        _setup(conn)
        _writer(conn)  # before the watch: prepared (and cached, were the cache on), not recorded
        _allowed(conn)
        assert w.records == []
        with w.watching():
            _writer(conn)
            _writer(conn)
            _allowed(conn)
            conn.execute("UPDATE t SET other = 'z'")
            conn.execute("DELETE FROM t WHERE id = 2")
        _writer(conn)  # after it: not recorded
    assert w.is_watched(conn)
    who = (__name__, "test_a_write_run_before_the_watch_and_again_inside_it_is_recorded")
    assert w.records == [("t", "state", (__name__, "_writer")), ("t", "state", (__name__, "_writer")),
                         ("t", "state", (__name__, "_allowed")), ("t", "other", who), ("t", "DELETE", who)]
    assert w.outside(columns=("state",)) == [("t", "state", (__name__, "_writer"))] * 2 + [("t", "DELETE", who)]
    conn.close()


def test_a_connection_open_before_the_watch_is_watched_and_counted(tmp_path):
    conn = sqlite3.connect(tmp_path / "x.db")
    _setup(conn)
    _writer(conn)
    with record_writes({"t"}, roots=(__name__,)) as w:
        assert w.preexisting >= 1 and w.is_watched(conn)
        with w.watching():
            _writer(conn)  # its prepared statement expired when the authorizer went on: heard once more
    assert w.records == [("t", "state", (__name__, "_writer"))]
    conn.close()


def test_a_connection_it_cannot_watch_is_counted_and_fails_when_asked(tmp_path):
    import threading

    import pytest

    _made(tmp_path / "x.db")
    held, done = [], threading.Event()

    def other_thread():  # its connection is tied to its thread: no other thread may set its authorizer
        held.append(sqlite3.connect(tmp_path / "x.db"))
        done.wait(10)

    t = threading.Thread(target=other_thread)
    t.start()
    while not held:
        pass
    try:
        with record_writes({"t"}, roots=(__name__,)) as w:
            assert not w.is_watched(held[0])
        mine = [u for u in w.unwatched if repr(held[0]) in u]
        assert len(mine) == 1 and "thread" in mine[0], w.unwatched
        with pytest.raises(AssertionError, match="not watched"):
            w.check()
        with pytest.raises(AssertionError, match="not watched"), record_writes({"t"}, roots=(__name__,), strict=True):
            pass
    finally:
        done.set()
        t.join()


def test_a_connection_opened_past_the_watch_is_listed_and_one_built_from_the_class_is_heard(tmp_path):
    captured = sqlite3.connect  # taken before the watch: what it opens the watch never sees
    _made(tmp_path / "x.db")
    with record_writes({"t"}, roots=(__name__,)) as w:
        direct = sqlite3.Connection(tmp_path / "x.db", isolation_level=None)
        assert w.is_watched(direct)
        past = captured(tmp_path / "x.db", isolation_level=None)
        with w.watching():
            _writer(direct)
            _writer(past)  # not heard: its connection was never watched ...
    assert w.records == [("t", "state", (__name__, "_writer"))]
    assert any(repr(past) in u for u in w.unwatched), w.unwatched  # ... but listed
    direct.close()
    past.close()


def test_a_connection_opened_through_dbapi2_or_the_c_module_is_watched(tmp_path):
    import _sqlite3
    import sqlite3.dbapi2

    _made(tmp_path / "x.db")
    with record_writes({"t"}, roots=(__name__,)) as w:
        conns = [sqlite3.dbapi2.connect(tmp_path / "x.db", isolation_level=None),
                 _sqlite3.connect(tmp_path / "x.db", isolation_level=None),
                 sqlite3.dbapi2.Connection(tmp_path / "x.db", isolation_level=None)]
        assert all(w.is_watched(c) for c in conns)
        with w.watching():
            for c in conns:
                _writer(c)
    assert w.records == [("t", "state", (__name__, "_writer"))] * 3
    for c in conns:
        c.close()
