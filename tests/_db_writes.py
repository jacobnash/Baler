"""Every write the code under test makes to chosen SQLite tables, and which function made it (sqlite3's authorizer).

    with record_writes({"findings"}, allow={("baler.single.findings", "act")}) as w:
        app = App(...)                # connections opened from here on are watched
        ...                           # setup: not recorded
        with w.watching():
            ...                       # recorded: (table, column or INSERT/DELETE, (module, function))
        assert not w.outside(), w.outside()

How it sees every write:
- sqlite3 calls the authorizer when a statement is PREPARED, and Python's sqlite3 keeps prepared statements in a
  per-connection cache: a write prepared before the watch began (or once already under it) runs again without the
  authorizer hearing of it. So every connection opened while this is installed (sqlite3.connect, however it is
  reached) has the statement cache off (cached_statements=0) and the authorizer on from its first statement: each
  execution is prepared, and authorized, again. Install it before the code under test opens its connections.
- A connection that was already open is watched too (set_authorizer expires its prepared statements, so each one
  is heard once more), but its cache stays on: it is counted in `preexisting`, and a guard that needs every write
  should check that its own connections are in `watched` (is_watched).
- A connection that can't be watched is never skipped silently: one already open on another thread (sqlite3 won't
  let this thread set its authorizer), or one open when the watch ends that it never saw (opened through a
  sqlite3.connect captured before the watch began, say) is listed in `unwatched`, and check() (or strict=True, at
  the end of the watch) fails on it. sqlite3.Connection is replaced too while installed, so a connection built
  directly from the class is watched like one from connect(); and both are replaced in sqlite3.dbapi2 and in the C
  module _sqlite3 as well, each of which has its own. A connection opened and closed again through a
  function captured before the watch is out of this helper's reach: a guard that needs that checks the database
  itself as well.
- An UPDATE is recorded once per column it sets; an INSERT or DELETE as the operation, the table only (sqlite3
  doesn't say the columns). A write a trigger makes is recorded too, with the caller of the statement that fired it.
- The caller is the innermost frame in a module under `roots` (dotted prefixes) and not in `skip` (a module that only
  passes statements on: a connection wrapper, say). Nothing else about the code under test is assumed."""

from __future__ import annotations

import _sqlite3
import contextlib
import gc
import sqlite3
import sqlite3.dbapi2
import sys
import threading

_OPS = {sqlite3.SQLITE_INSERT: "INSERT", sqlite3.SQLITE_UPDATE: "UPDATE", sqlite3.SQLITE_DELETE: "DELETE"}


class Writes:
    def __init__(self, tables, allow=(), roots=("baler",), skip=()):
        self.tables = {t.lower() for t in tables}
        self.allow = set(allow)  # {(module, function)}: the callers allowed to write
        self.roots, self.skip = tuple(roots), set(skip)
        self.records: list[tuple[str, str, tuple[str, str]]] = []  # (table, column or INSERT/DELETE, caller)
        self.armed = False
        self.watched: list = []  # the connections watched (held until the watch ends: they can't be weak refs)
        self.preexisting = 0
        self.unwatched: list[str] = []  # the connections it could not watch, and why
        self._lock = threading.Lock()
        self._listed: set[int] = set()

    def _caller(self) -> tuple[str, str]:
        f = sys._getframe(2)
        while f is not None:
            mod = f.f_globals.get("__name__", "")
            if mod != __name__ and mod not in self.skip and mod.startswith(self.roots):
                return mod, f.f_code.co_name
            f = f.f_back
        return "?", "?"

    def _auth(self, action, arg1, arg2, _db, _source):
        if self.armed and action in _OPS and (arg1 or "").lower() in self.tables:
            what = arg2 if action == sqlite3.SQLITE_UPDATE else _OPS[action]
            with self._lock:
                self.records.append((arg1.lower(), what, self._caller()))
        return sqlite3.SQLITE_OK

    def watch(self, conn) -> None:
        try:
            conn.set_authorizer(self._auth)
        except sqlite3.ProgrammingError as exc:  # tied to another thread (a closed one is never passed here)
            self.unwatched.append(f"{conn!r}: {exc}")
            self._listed.add(id(conn))
            return
        self.watched.append(conn)

    def look_for_unwatched(self) -> None:
        """List each open connection this never watched (or already listed)."""
        seen = {id(c) for c in self.watched} | self._listed
        for c in _open_connections():
            if id(c) not in seen:
                self._listed.add(id(c))
                self.unwatched.append(f"{c!r}: opened without the watch seeing it")

    def check(self) -> None:
        """Fail if a connection could not be watched."""
        self.look_for_unwatched()
        assert not self.unwatched, f"connections not watched: {self.unwatched}"

    def is_watched(self, conn) -> bool:
        return any(c is conn for c in self.watched)

    @contextlib.contextmanager
    def watching(self):
        """Record the writes made inside this block (setup before it is not recorded)."""
        self.armed = True
        try:
            yield self
        finally:
            self.armed = False
            self.look_for_unwatched()

    def touching(self, columns=None, ops=("INSERT", "DELETE"), tables=None) -> list[tuple]:
        """The records that set one of `columns` (None: any) or are one of `ops`, in `tables` (None: any watched)."""
        cols = None if columns is None else {c.lower() for c in columns}
        tabs = None if tables is None else {t.lower() for t in tables}
        return [r for r in self.records if (tabs is None or r[0] in tabs) and
                (r[1] in ops or cols is None or r[1].lower() in cols)]

    def outside(self, columns=None, ops=("INSERT", "DELETE"), allow=None, tables=None) -> list[tuple]:
        """The records (as touching()) whose caller is not allowed."""
        ok = self.allow if allow is None else set(allow)
        return [r for r in self.touching(columns, ops, tables) if r[2] not in ok]


_REAL_CONNECTION = sqlite3.Connection
_MODULES = (sqlite3, sqlite3.dbapi2, _sqlite3)


def _open_connections() -> list:
    out = []
    for c in gc.get_objects():
        if isinstance(c, _REAL_CONNECTION):
            try:
                c.total_changes  # noqa: B018 - raises on a closed connection
            except sqlite3.ProgrammingError as exc:
                if "closed" in str(exc):
                    continue
            out.append(c)
    return out


@contextlib.contextmanager
def record_writes(tables, allow=(), roots=("baler",), skip=(), strict=False):
    """Install a Writes for `tables` (see the module's doc); removed on exit. strict: fail at the end if a
    connection could not be watched."""
    w = Writes(tables, allow, roots, skip)
    real = sqlite3.connect

    class Watched(_REAL_CONNECTION):  # sqlite3.Connection(path) while installed
        def __init__(self, *args, **kwargs):
            kwargs["cached_statements"] = 0
            super().__init__(*args, **kwargs)
            w.watch(self)

    def connect(*args, **kwargs):
        kwargs["cached_statements"] = 0  # every execution prepared, so authorized, again
        conn = real(*args, **kwargs)
        w.watch(conn)
        return conn

    for c in _open_connections():
        w.preexisting += 1
        w.watch(c)
    # sqlite3, sqlite3.dbapi2 and the C module _sqlite3 each have their own connect and Connection: all replaced
    saved = [(m, m.connect, m.Connection) for m in _MODULES]
    for m in _MODULES:
        m.connect, m.Connection = connect, Watched
    try:
        yield w
    finally:
        for m, c, k in saved:
            m.connect, m.Connection = c, k
        w.look_for_unwatched()
        for c in list(w.watched):
            with contextlib.suppress(sqlite3.ProgrammingError):
                c.set_authorizer(None)
    if strict:
        w.check()
