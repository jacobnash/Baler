"""SQL connector (baler.single.fieldconn): rows of another database read as history, from a watermark.

Two ways to say what to read:

  - table: `table`, `ts_column`, `value_column`, `id_column` (which point a row is for), `unit_column`
    optional. Baler writes the query: newer than the watermark, oldest first.
  - query: your own SELECT returning (id, ts, value[, unit]) in that order, with `:since` where the
    watermark goes, ordered by ts. The first poll passes `start`.

The watermark is kept twice, saved with the samples it covers: the newest timestamp read as the
database gave it (what the next query compares against, `:since`), and as UTC epoch seconds, per point
(what decides whether a row is new). A batch never ends part way through one timestamp (it is cut back
to the one before), so a row is read once. Rows that arrive later with a timestamp older than the
watermark aren't read: a source that commits out of order needs a query with its own sequence column
as `ts`.

Naive local times (no offset) in a zone with daylight saving: when clocks go back, an hour of local
times happens twice, and the database's order (by the text) isn't time order. So each poll looks back
LOOKBACK_H hours behind the watermark and keeps only rows newer, per point, in UTC. A time in the
repeated hour can't say which of the two it is; Baler takes the first, unless that point already has a
sample at or after it (then it is the second), and a point's second row at the same local time is the
second. Where both occurrences arrive in one poll and a time appears only once, it is taken as the
first. Sources that can, should store UTC or an offset.

Databases: SQLite (`sqlite:///abs/path.db`, opened read-only; never a file in Baler's own data
directory) and PostgreSQL (`postgresql://user@host/db`, psycopg; the password is a secret, never in the
url). For PostgreSQL the account itself must be read-only and unprivileged (SELECT on what it reads,
nothing else): Baler runs the query in a read-only transaction, but that is a second line, not the
guarantee, since functions with side effects (dblink, pg_terminate_backend, ...) still run inside one.
PostgreSQL is tested against a real server (tests/test_single_field_connectors_pg.py, BALER_TEST_PG); SQLite always. Timestamps may be timestamps, ISO text, or
epoch seconds (milliseconds when larger than 1e11); naive ones are in `tz` (default UTC). Optional
`items` (`id | point | unit`) keeps only those ids, under those names."""

from __future__ import annotations

import os
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import ClassVar
from zoneinfo import ZoneInfo

from baler.single import fieldconn

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
MAX_BATCHES = 10
LOOKBACK_H = 2  # more than any daylight-saving shift
# Baler's own data directories (fieldconn.register adds each app's): no SQLite connection may read them
PROTECTED: set[Path] = set()


def sqlite_path(url: str) -> Path:
    """The file a sqlite:/// url names, refused when it is (or resolves into, by symlink or ..) Baler's
    own data directory, or is a hard link to a file there: that holds every secret and the token key."""
    raw = "/" + url[len("sqlite://"):].lstrip("/")  # sqlite:///abs/path and sqlite:////abs/path alike
    path = Path(os.path.abspath(raw))
    real = path.resolve()
    for d in PROTECTED:
        if real == d or d in real.parents or path == d or d in path.parents:
            raise ValueError("that file is in Baler's own data directory: a connection can't read it")
        try:
            st = os.stat(real)
            if any(os.path.samestat(st, os.stat(f)) for f in d.iterdir() if f.is_file()):
                raise ValueError("that file is a link to Baler's own database: a connection can't read it")
        except OSError:
            pass  # missing: the poll says so
    return real


def _ident(name: str, what: str) -> str:
    name = str(name or "").strip()
    if not _IDENT.match(name):
        raise ValueError(f"{what} is a column or table name (letters, digits, _; schema.table for a table)")
    return ".".join(f'"{p}"' for p in name.split("."))


def _when(v) -> tuple[datetime | None, float | None]:
    """(the naive local time, None) or (None, UTC epoch seconds) for a timestamp from the database."""
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        n = float(v)
        return None, (n / 1000 if n > 1e11 else n)
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"timestamp {v!r} isn't ISO 8601 text or epoch seconds") from None
    else:
        raise TypeError(f"timestamp {v!r} isn't a timestamp")
    if dt.tzinfo is None:
        return dt, None
    return None, dt.timestamp()


def _local(naive: datetime, tz, fold: int = 0) -> float:
    return naive.replace(tzinfo=tz, fold=fold).timestamp()


def _ambiguous(naive: datetime, tz) -> bool:
    """A local time that happens twice (the hour repeated when clocks go back)."""
    a, b = naive.replace(tzinfo=tz, fold=0), naive.replace(tzinfo=tz, fold=1)
    if a.utcoffset() == b.utcoffset():
        return False
    return all(x.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == naive for x in (a, b))


def _has_dst(tz) -> bool:
    y = datetime.now(timezone.utc).year
    return datetime(y, 1, 1, tzinfo=tz).utcoffset() != datetime(y, 7, 1, tzinfo=tz).utcoffset()


def _minus(native, hours: float):
    """A naive timestamp as the database gave it, `hours` earlier, in the same form; None if it isn't one."""
    if isinstance(native, datetime):
        return native - timedelta(hours=hours) if native.tzinfo is None else None
    if not isinstance(native, str):
        return None
    try:
        dt = datetime.fromisoformat(native.strip())
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return None
    t = native.strip()
    sep = t[10] if len(t) > 10 else " "
    spec = "microseconds" if "." in t[10:] else "seconds" if t.count(":") >= 2 else "minutes"
    return (dt - timedelta(hours=hours)).isoformat(sep=sep, timespec=spec)


def _plain(v):
    """A watermark as JSON can keep it (and give back to the database)."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def _value(v):
    if isinstance(v, Decimal):
        return float(v)
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


class SQL:
    kind, title = "sql", "SQL database"
    secrets = ("password",)
    target = ("url",)
    scope = ("url", "table", "id_column", "ts_column", "value_column", "unit_column", "query", "start", "tz", "items")
    fields: ClassVar[list[dict]] = [
        {"name": "url", "label": "Database", "type": "text", "placeholder": "sqlite:///srv/data/meters.db",
         "help": "PostgreSQL: postgresql://user@host/db, with an account that can only SELECT what it reads (the "
                 "read-only transaction is a second line, not the guarantee); the password in its own field"},
        {"name": "table", "label": "Table", "type": "text", "placeholder": "readings"},
        {"name": "id_column", "label": "Point column", "type": "text", "placeholder": "meter"},
        {"name": "ts_column", "label": "Time column", "type": "text", "placeholder": "ts"},
        {"name": "value_column", "label": "Value column", "type": "text", "placeholder": "kwh"},
        {"name": "unit_column", "label": "Unit column (optional)", "type": "text"},
        {"name": "query", "label": "Or a query (id, ts, value[, unit] … WHERE ts > :since ORDER BY ts)", "type": "lines"},
        {"name": "start", "label": "Start (for a query's first poll)", "type": "text", "placeholder": "2026-01-01"},
        {"name": "tz", "label": "Time zone of naive times", "type": "text", "placeholder": "UTC"},
        {"name": "items", "label": "Only these ids (id | point | unit)", "type": "lines"},
        {"name": "password", "label": "Password", "type": "secret"},
    ]

    @staticmethod
    def available():
        return None

    def check(self, s: dict) -> dict:
        url = str(s.get("url") or "").strip()
        if not url.startswith(("sqlite:///", "postgresql://", "postgres://")):
            raise ValueError("url is sqlite:///absolute/path.db or postgresql://user@host:port/db")
        fieldconn.no_password_in(url)
        if url.startswith("sqlite:///"):
            sqlite_path(url)
        out = {"url": url, "batch": int(s.get("batch") or 5000), "tz": str(s.get("tz") or "UTC").strip()}
        if not 1 <= out["batch"] <= 100000:
            raise ValueError("batch is 1 to 100000 rows")
        try:
            ZoneInfo(out["tz"])
        except Exception:  # noqa: BLE001 - unknown zone name
            raise ValueError(f"tz {out['tz']!r} isn't a time zone name (e.g. America/New_York)") from None
        query = str(s.get("query") or "").strip().rstrip(";").strip()
        if query:
            if not re.match(r"(?is)^(select|with)\b", query) or ";" in query:
                raise ValueError("query is one SELECT (or WITH … SELECT) statement")
            if ":since" not in query:
                raise ValueError("query needs :since where the watermark goes (… WHERE ts > :since ORDER BY ts)")
            out["query"] = query
            out["start"] = str(s.get("start") or "1970-01-01T00:00:00")
        else:
            for k in ("table", "id_column", "ts_column", "value_column"):
                _ident(s.get(k), k)
                out[k] = str(s[k]).strip()
            if str(s.get("unit_column") or "").strip():
                _ident(s["unit_column"], "unit_column")
                out["unit_column"] = str(s["unit_column"]).strip()
        if s.get("items"):
            out["items"] = fieldconn.items(s["items"])
        return out

    # --- the database
    def _connect(self, s, secrets):
        url = s["url"]
        if url.startswith("sqlite:///"):
            path = str(sqlite_path(url))  # checked again: a symlink may have changed since the save
            conn = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=10)
            conn.execute("PRAGMA query_only = 1")
            return conn, "sqlite"
        import psycopg  # the PostgreSQL driver Baler's compose edition already uses

        conn = psycopg.connect(url, password=secrets.get("password") or None, connect_timeout=10)
        conn.read_only = True
        return conn, "pg"

    def _sql(self, s, since, limit) -> tuple[str, dict]:
        if "query" in s:
            q = s["query"]
            return f"SELECT * FROM ({q}) AS baler_q ORDER BY 2 LIMIT {int(limit)}", {"since": since}
        cols = [_ident(s[k], k) for k in ("id_column", "ts_column", "value_column")]
        if "unit_column" in s:
            cols.append(_ident(s["unit_column"], "unit_column"))
        ts = _ident(s["ts_column"], "ts_column")
        where = f"WHERE {ts} > :since" if since is not None else f"WHERE {ts} IS NOT NULL"
        return (f"SELECT {', '.join(cols)} FROM {_ident(s['table'], 'table')} {where} ORDER BY {ts} LIMIT {int(limit)}",
                {"since": since} if since is not None else {})

    def _fetch(self, conn, flavour, sql, params):
        if flavour == "pg":
            sql = sql.replace("%", "%%").replace(":since", "%(since)s")
        cur = conn.execute(sql, params)
        return cur.fetchall(), [d[0] for d in cur.description]

    def _same_ts(self, conn, flavour, s, ts) -> list:
        """Every row at one timestamp (a batch that held nothing else)."""
        cols = [_ident(s[k], k) for k in ("id_column", "ts_column", "value_column")]
        if "unit_column" in s:
            cols.append(_ident(s["unit_column"], "unit_column"))
        sql = f"SELECT {', '.join(cols)} FROM {_ident(s['table'], 'table')} WHERE {cols[1]} = :since"
        return self._fetch(conn, flavour, sql, {"since": ts})[0]

    def test(self, s, secrets) -> dict:
        conn, flavour = self._connect(s, secrets)
        try:
            since = s.get("start") if "query" in s else None
            rows, cols = self._fetch(conn, flavour, *self._sql(s, since, 5))
        finally:
            conn.close()
        return {"detail": f"connected; {len(rows)} sample row(s)", "columns": cols,
                "sample": [[_plain(v) for v in r] for r in rows]}

    def poll(self, s, secrets, state) -> tuple[list, dict]:
        tz = ZoneInfo(s["tz"])
        keep = {i["address"]: i for i in s.get("items") or []}
        since = state.get("wm", s.get("start") if "query" in s else None)
        before: dict = dict(state.get("points") or {})  # per point: UTC epoch of the newest row held
        points = dict(before)
        prev_fold: dict = state.get("fold") or {}  # local time in the repeated hour -> {id: rows read}
        fold: dict = {k: dict(v) for k, v in prev_fold.items()}
        here: dict = {}
        dst = _has_dst(tz)
        back = _minus(since, LOOKBACK_H) if dst and since is not None and "wm" in state else None
        query_since = back if back is not None else since
        out = []
        conn, flavour = self._connect(s, secrets)
        try:
            for _ in range(MAX_BATCHES):
                since_was, since = since, query_since
                rows, _cols = self._fetch(conn, flavour, *self._sql(s, since, s["batch"]))
                full = len(rows) >= s["batch"]
                if full:
                    last = rows[-1][1]
                    cut = [r for r in rows if r[1] != last]
                    if cut:
                        rows = cut
                    elif "query" in s:
                        raise ValueError(f"more than {s['batch']} rows share one timestamp: raise batch")
                    else:
                        rows = self._same_ts(conn, flavour, s, last)
                for r in rows:
                    rid = str(r[0])
                    if keep and rid not in keep:
                        continue
                    naive, e = _when(r[1])
                    held = before.get(rid, float("-inf"))
                    if naive is not None and dst and _ambiguous(naive, tz):
                        key = naive.isoformat()
                        n = here[(key, rid)] = here.get((key, rid), 0) + 1
                        if n <= prev_fold.get(key, {}).get(rid, 0):
                            continue  # read by an earlier poll (the look back)
                        k = n - 1  # which occurrence of this local time, counting earlier polls'
                        first = _local(naive, tz, 0)
                        e = _local(naive, tz, 1 if k >= 1 or first <= held else 0)
                        fold.setdefault(key, {})[rid] = n
                    else:
                        if naive is not None:
                            e = _local(naive, tz)
                        if e <= held:
                            continue  # held already (the look back reads some rows again)
                    points[rid] = max(points.get(rid, e), e)
                    item = keep.get(rid) or {}
                    unit = (r[3] if len(r) > 3 and r[3] is not None else None) or item.get("unit")
                    out.append((item.get("point") or rid, _value(r[2]), e, unit))
                since = _plain(rows[-1][1]) if rows else since_was
                if since_was is not None and rows and back is not None and _when(since)[0] is not None \
                        and _when(since)[0] < _when(since_was)[0]:
                    since = since_was  # a look back that found nothing newer keeps the watermark
                query_since = since
                if not full:
                    break
        finally:
            conn.close()
        if since is None:
            return out, state
        floor = _when(back)[0] if back is not None else None
        if floor is not None:  # forget repeated-hour counts older than the next look back can reach
            fold = {k: v for k, v in fold.items() if datetime.fromisoformat(k) >= floor - timedelta(hours=LOOKBACK_H)}
        new = {**state, "wm": since, "points": points}
        if points:
            new["epoch"] = max(points.values())
        if fold:
            new["fold"] = fold
        else:
            new.pop("fold", None)
        return out, new


DRIVER = SQL()
