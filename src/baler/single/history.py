"""
Single-node history: the functions haystack_api (and the rest of Baler that
goes through `_ts(conn)`) calls on Postgres's `timeseries`, with the same
names, arguments and answers, over SQLite (baler.single.db):

  - `chunks`: one row per point per week, samples compressed as arrays
    (baler.single.chunks). Bulk writes (a hisWrite of many samples, an
    import) merge straight into these.
  - `hot`: single samples as they arrive (live ingest), one row each;
    `compact()` folds them into chunks. On a (point, ts) held by both,
    hot is newer, so reads apply hot over chunks.
  - `points`: id per uri, plus the newest sample (curVal), first ts and
    unit/label, kept on write so curVal and hisStart are one lookup.

Choice and numbers: todo/single-node-log.md, "History store choice".
Timestamps are epoch milliseconds throughout; values are float, bool, str
or None (a null sample), as timeseries returns them.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

import numpy as np

from baler.single.chunks import pack, unpack

CHUNK_MS = 7 * 86400 * 1000
# a write of at least this many samples into one chunk goes straight to the
# chunk instead of the hot table
BULK_MIN = 16

K_NUM, K_BOOL, K_STR, K_NULL = 0, 1, 2, 3


def _ms(ts: datetime) -> int:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return round(ts.timestamp() * 1000)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def _kind(v) -> tuple[int, float | None, str | None]:
    if v is None:
        return K_NULL, None, None
    if isinstance(v, bool):
        return K_BOOL, 1.0 if v else 0.0, None
    if isinstance(v, (int, float)):
        return K_NUM, float(v), None
    return K_STR, None, str(v)


def _value(kind: int, v, s):
    if kind == K_NUM:
        return v
    if kind == K_BOOL:
        return bool(v)
    if kind == K_STR:
        return s
    return None


# --------------------------------------------------------------- chunk values

def _encode(ts: np.ndarray, values: list) -> bytes:
    """values: python values in ts order. Numbers/None -> float array (NaN
    = null), all bools -> bool array, anything else -> JSON list."""
    if values and all(isinstance(v, bool) for v in values):
        return pack(ts, np.array(values, dtype=bool))
    if all(v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)) for v in values):
        arr = np.array([np.nan if v is None else v for v in values], dtype=np.float64)
        if not any(isinstance(v, float) and math.isnan(v) for v in values):
            return pack(ts, arr)
    # mixed kinds, strings, or a real NaN value (which the float form would
    # read back as null): keep each value as itself
    return pack(ts, [("__nan__" if isinstance(v, float) and math.isnan(v) else v) for v in values])


def _decode(blob: bytes) -> tuple[np.ndarray, object]:
    """(ts ms, values): a float64 array (NaN = null), a bool array, or a
    list of python values."""
    ts, vals = unpack(blob)
    if isinstance(vals, list):
        vals = [float("nan") if v == "__nan__" else v for v in vals]
    return ts, vals


def _as_list(vals) -> list:
    if isinstance(vals, np.ndarray):
        if vals.dtype == np.bool_:
            return vals.tolist()
        return [None if math.isnan(x) else x for x in vals.tolist()]
    return list(vals)


# --------------------------------------------------------------- writes

LISTENERS: list = []  # called with the URIs a committed write changed (records.RecordIndex)


def _changed(uris) -> None:
    for fn in LISTENERS:
        fn(uris)


def write_point_values(conn, rows, then=None) -> int:
    """(point_uri, value, ts[, unit[, label[, quality]]]) rows; the last
    row for a (point, ts) wins; one transaction. Returns distinct rows."""
    latest: dict[tuple[str, int], tuple] = {}
    for row in rows:
        uri, value, ts = row[0], row[1], row[2]
        unit = row[3] if len(row) > 3 else None
        label = row[4] if len(row) > 4 else None
        latest[(uri, _ms(ts) if isinstance(ts, datetime) else int(ts))] = (value, unit, label)
    if not latest:
        return 0
    by_point: dict[str, dict[int, tuple]] = {}
    for (uri, ms), rec in latest.items():
        by_point.setdefault(uri, {})[ms] = rec
    with conn.transaction():
        ids = conn.point_ids(list(by_point), create=True)
        for uri, samples in by_point.items():
            _write_point(conn, ids[uri], samples)
        if then is not None:
            then(conn)
    _changed(list(by_point))
    return len(latest)


def _write_point(conn, pid: int, samples: dict[int, tuple], late: bool = True) -> None:
    by_chunk: dict[int, list[int]] = {}
    for ms in samples:
        by_chunk.setdefault(ms - ms % CHUNK_MS, []).append(ms)
    hot_rows = []
    for c0, keys in by_chunk.items():
        if len(keys) >= BULK_MIN:
            _merge_chunk(conn, pid, c0, {ms: samples[ms][0] for ms in keys})
        else:
            for ms in keys:
                hot_rows.append((pid, ms, *_kind(samples[ms][0])))
    if hot_rows:
        conn.executemany("INSERT OR REPLACE INTO hot (p, ts, kind, v, s) VALUES (?,?,?,?,?)", hot_rows)
    # newest sample / first ts / unit+label, for curVal and hisStart
    newest = max(samples)
    first = min(samples)
    if late:
        _late(conn, pid, first, newest)
    value, unit, label = samples[newest]
    k, v, s = _kind(value)
    conn.execute(
        """UPDATE points SET
             first_ts = CASE WHEN first_ts IS NULL OR ? < first_ts THEN ? ELSE first_ts END,
             last_kind = CASE WHEN last_ts IS NULL OR ? >= last_ts THEN ? ELSE last_kind END,
             last_v = CASE WHEN last_ts IS NULL OR ? >= last_ts THEN ? ELSE last_v END,
             last_s = CASE WHEN last_ts IS NULL OR ? >= last_ts THEN ? ELSE last_s END,
             last_ts = CASE WHEN last_ts IS NULL OR ? >= last_ts THEN ? ELSE last_ts END,
             unit = COALESCE(?, unit), label = COALESCE(?, label)
           WHERE id = ?""",
        (first, first, newest, k, newest, v, newest, s, newest, newest, unit, label, pid),
    )


def _merge_chunk(conn, pid: int, c0: int, new: dict[int, object]) -> None:
    """chunk, then the chunk's hot rows, then `new` on top; hot rows folded."""
    merged: dict[int, object] = {}
    row = conn.execute("SELECT b FROM chunks WHERE p = ? AND c0 = ?", (pid, c0)).fetchone()
    if row is not None:
        ts, vals = _decode(row[0])
        merged.update(zip(ts.tolist(), _as_list(vals)))
    hot = conn.execute("SELECT ts, kind, v, s FROM hot WHERE p = ? AND ts >= ? AND ts < ?",
                       (pid, c0, c0 + CHUNK_MS)).fetchall()
    for ms, k, v, s in hot:
        merged[ms] = _value(k, v, s)
    merged.update(new)
    keys = sorted(merged)
    ts = np.array(keys, dtype=np.int64)
    conn.execute("INSERT OR REPLACE INTO chunks (p, c0, n, t1, b) VALUES (?,?,?,?,?)",
                 (pid, c0, len(keys), keys[-1], _encode(ts, [merged[k] for k in keys])))
    if hot:
        conn.execute("DELETE FROM hot WHERE p = ? AND ts >= ? AND ts < ?", (pid, c0, c0 + CHUNK_MS))


def compact(conn, min_rows: int = 1) -> int:
    """Fold hot rows into their chunks (every (point, chunk) with at least
    `min_rows` hot rows). Returns rows folded. Safe to run any time."""
    groups = conn.execute(
        f"SELECT p, ts - ts % {CHUNK_MS} AS c0, count(*) FROM hot GROUP BY p, c0 HAVING count(*) >= ?",
        (min_rows,)).fetchall()
    n = 0
    for pid, c0, cnt in groups:
        with conn.transaction():
            _merge_chunk(conn, pid, c0, {})
        n += cnt
    return n


def delete_point_history(conn, uri: str) -> None:
    ids = conn.point_ids([uri])
    if uri in ids:
        with conn.transaction():
            ends = conn.execute("SELECT first_ts, last_ts FROM points WHERE id = ?", (ids[uri],)).fetchone()
            if ends and ends[0] is not None:  # what was computed from it recomputes (before Dec 23: stayed stale)
                conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                             (ids[uri], int(ends[0]), int(ends[1] if ends[1] is not None else ends[0])))
            for t in ("chunks", "hot"):
                conn.execute(f"DELETE FROM {t} WHERE p = ?", (ids[uri],))
            conn.execute("UPDATE points SET first_ts = NULL, last_ts = NULL, last_kind = NULL, last_v = NULL, "
                         "last_s = NULL WHERE id = ?", (ids[uri],))
        _changed([uri])


def delete_point_value(conn, uri: str, ms: int) -> bool:
    """Remove the one sample at `ms` (hot row and chunk entry). Returns whether there was one."""
    ids = conn.point_ids([uri])
    if uri not in ids:
        return False
    pid, c0 = ids[uri], ms - ms % CHUNK_MS
    found = False
    with conn.transaction():
        found = conn.execute("DELETE FROM hot WHERE p = ? AND ts = ?", (pid, ms)).rowcount > 0
        row = conn.execute("SELECT b FROM chunks WHERE p = ? AND c0 = ?", (pid, c0)).fetchone()
        if row is not None:
            ts, vals = _decode(row[0])
            keys, values = ts.tolist(), _as_list(vals)
            if ms in keys:
                found = True
                i = keys.index(ms)
                del keys[i], values[i]
                if keys:
                    conn.execute("UPDATE chunks SET n = ?, t1 = ?, b = ? WHERE p = ? AND c0 = ?",
                                 (len(keys), keys[-1], _encode(np.array(keys, dtype=np.int64), values), pid, c0))
                else:
                    conn.execute("DELETE FROM chunks WHERE p = ? AND c0 = ?", (pid, c0))
        if found:
            _late(conn, pid, ms, ms)  # before the ends move: a deleted newest sample is late too
            _refresh_ends(conn, pid)
    if found:
        _changed([uri])
    return found


def _late(conn, pid: int, first_ms: int, last_ms: int) -> None:
    """A write that lands at or before the point's newest sample, or a delete, changes history something may
    already have computed from: logged, for calculations to recompute from there (calcs.py reads dirty_log)."""
    row = conn.execute("SELECT last_ts FROM points WHERE id = ?", (pid,)).fetchone()
    if row and row[0] is None:  # a point's first readings: late for a calc already computed past them that
        # reads it among others (an all input's new member), which would otherwise never be told
        conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)", (pid, int(first_ms), int(last_ms)))
    elif row and first_ms <= row[0]:  # past the newest sample is new data, not late
        conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                     (pid, int(first_ms), int(min(last_ms, row[0]))))


def _delete_range(conn, pid: int, start_ms: int, end_ms: int) -> int:
    """The samples in [start_ms, end_ms) removed, inside the caller's transaction."""
    n = conn.execute("DELETE FROM hot WHERE p = ? AND ts >= ? AND ts < ?", (pid, start_ms, end_ms)).rowcount
    rows = conn.execute("SELECT c0, b FROM chunks WHERE p = ? AND c0 > ? AND c0 < ?",
                        (pid, start_ms - CHUNK_MS, end_ms)).fetchall()
    for c0, blob in rows:
        ts, vals = _decode(blob)
        keep = (ts < start_ms) | (ts >= end_ms)
        gone = int((~keep).sum())
        if not gone:
            continue
        n += gone
        if keep.any():
            kt = ts[keep]
            kv = [v for v, k in zip(_as_list(vals), keep.tolist()) if k]
            conn.execute("UPDATE chunks SET n = ?, t1 = ?, b = ? WHERE p = ? AND c0 = ?",
                         (len(kt), int(kt[-1]), _encode(kt, kv), pid, c0))
        else:
            conn.execute("DELETE FROM chunks WHERE p = ? AND c0 = ?", (pid, c0))
    return n


def delete_point_range(conn, uri: str, start_ms: int, end_ms: int) -> int:
    """Remove the samples in [start_ms, end_ms). Returns how many there were."""
    ids = conn.point_ids([uri])
    if uri not in ids:
        return 0
    pid = ids[uri]
    with conn.transaction():
        n = _delete_range(conn, pid, start_ms, end_ms)
        if n:
            _late(conn, pid, start_ms, end_ms - 1)
            _refresh_ends(conn, pid)
    if n:
        _changed([uri])
    return n


def replace_point_range(conn, uri: str, start_ms: int, end_ms: int, ts_ms, values, unit: str | None = None) -> int:
    """The point's samples in [start_ms, end_ms) become exactly `ts_ms`/`values`, in one transaction: a
    recomputed span leaves nothing of the old one behind (samples the new run doesn't produce), and a
    reader never sees the span half replaced. Only a span that differs is written, and only where it differs
    is logged as late (dirty_log), so a calc reading this one recomputes what actually changed. Returns how
    many samples changed (written, altered or removed)."""
    new = {int(t): v for t, v in zip(ts_ms, values) if start_ms <= int(t) < end_ms}
    with conn.transaction():
        pid = conn.point_ids([uri], create=True)[uri]
        ots, ovals = read_arrays(conn, uri, start_ms, end_ms)
        old = dict(zip((int(t) for t in ots), _as_list(ovals)))
        diff = [t for t in new.keys() | old.keys() if t not in old or t not in new or old[t] != new[t]]
        if not diff:
            return 0
        _late(conn, pid, min(diff), max(diff))
        gone = _delete_range(conn, pid, start_ms, end_ms)
        if new:
            _write_point(conn, pid, {t: (v, unit, None) for t, v in new.items()}, late=False)
        if gone:
            _refresh_ends(conn, pid)
    _changed([uri])
    return len(diff)


def _refresh_ends(conn, pid: int) -> None:
    """first_ts and the newest sample (curVal), recomputed after a delete."""
    ends = []
    for order in ("ASC", "DESC"):
        c = conn.execute(f"SELECT b FROM chunks WHERE p = ? ORDER BY c0 {order} LIMIT 1", (pid,)).fetchone()
        h = conn.execute(f"SELECT ts, kind, v, s FROM hot WHERE p = ? ORDER BY ts {order} LIMIT 1", (pid,)).fetchone()
        cand = []
        if c is not None:
            ts, vals = _decode(c[0])
            j = 0 if order == "ASC" else -1
            cand.append((int(ts[j]), _as_list(vals)[j]))
        if h is not None:
            cand.append((h[0], _value(h[1], h[2], h[3])))
        ends.append((min if order == "ASC" else max)(cand, key=lambda x: x[0]) if cand else None)
    first, last = ends
    if last is None:
        conn.execute("UPDATE points SET first_ts = NULL, last_ts = NULL, last_kind = NULL, last_v = NULL, "
                     "last_s = NULL WHERE id = ?", (pid,))
        return
    k, v, s = _kind(last[1])
    conn.execute("UPDATE points SET first_ts = ?, last_ts = ?, last_kind = ?, last_v = ?, last_s = ? WHERE id = ?",
                 (first[0], last[0], k, v, s, pid))


# --------------------------------------------------------------- reads

def read_arrays(conn, uri: str, start_ms: int | None = None, end_ms: int | None = None):
    """(ts ms int64 array, values) over [start, end): values a float64
    array (NaN = null) when every sample is a number or null, a bool array
    when all are bools, else a list. The scripting API's fast path."""
    ids = conn.point_ids([uri])
    if uri not in ids:
        return np.empty(0, np.int64), np.empty(0)
    pid = ids[uri]
    a = -(2 ** 62) if start_ms is None else start_ms
    b = 2 ** 62 if end_ms is None else end_ms
    lo = a - a % CHUNK_MS if start_ms is not None else a
    parts = [_decode(blob) for (blob,) in conn.execute(
        "SELECT b FROM chunks WHERE p = ? AND c0 >= ? AND c0 < ? ORDER BY c0", (pid, lo, b))]
    hot = conn.execute("SELECT ts, kind, v, s FROM hot WHERE p = ? AND ts >= ? AND ts < ? ORDER BY ts",
                       (pid, a, b)).fetchall()
    if not hot and parts and all(isinstance(v, np.ndarray) and v.dtype == parts[0][1].dtype for _, v in parts):
        ts = np.concatenate([t for t, _ in parts])
        vals = np.concatenate([v for _, v in parts])
        m = (ts >= a) & (ts < b)
        return ts[m], vals[m]
    merged: dict[int, object] = {}
    for t, v in parts:
        merged.update(zip(t.tolist(), _as_list(v)))
    for ms, k, v, s in hot:
        merged[ms] = _value(k, v, s)
    keys = [k for k in sorted(merged) if a <= k < b]
    vals = [merged[k] for k in keys]
    ts = np.array(keys, dtype=np.int64)
    if vals and all(isinstance(v, bool) for v in vals):
        return ts, np.array(vals, dtype=bool)
    if all(v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and not math.isnan(v))
           for v in vals):
        return ts, np.array([np.nan if v is None else v for v in vals], dtype=np.float64)
    return ts, vals  # strings, mixed kinds, or a real NaN (which the float form would read as null)


_ZINC_UNIT_OK = re.compile(r"^[A-Za-z%_/$\u0080-\uffff]+$")


def his_arrays(conn, uri: str, start_ts: datetime, end_ts: datetime, limit: int):
    """A numeric point's hisRead over [start, end) as arrays: (ts ms, float64
    values with NaN for null, truncated), or None when the text fast path
    doesn't apply (non-numeric values, sub-second times, infinities)."""
    ts, vals = read_arrays(conn, uri, _ms(start_ts), _ms(end_ts))
    if not isinstance(vals, np.ndarray) or vals.dtype != np.float64:
        return None
    truncated = len(ts) > limit
    ts, vals = ts[:limit], vals[:limit]
    if (ts % 1000).any() or np.isinf(vals).any():
        return None
    return ts, vals, truncated


def his_rows_text(ts, vals, tz_name: str, iana: str, unit: str | None, fmt: str) -> str | None:
    """his_arrays' rows as Hayson (fmt json: rows joined by commas) or zinc
    (one line per row), without a datetime or Number per row. None for any
    other format (the caller converts the Hayson)."""
    if fmt not in ("json", "zinc"):
        return None
    if fmt == "zinc" and unit and not _ZINC_UNIT_OK.match(unit):
        return None
    if not len(ts):
        return ""
    import json

    import pandas as pd

    utc = pd.to_datetime(ts, unit="ms", utc=True)
    wall = utc.tz_convert(iana).tz_localize(None).values.astype("datetime64[s]")
    off = (wall - ts.astype("datetime64[ms]").astype("datetime64[s]")).astype(np.int64)
    uniq, inv = np.unique(off, return_inverse=True)

    def _off(sec: int) -> str:
        if not sec:  # QA C8: zero offset is Z (`...Z UTC`), as Haxall and the rest of this API write it
            return "Z"
        sign = "-" if sec < 0 else "+"
        sec = abs(int(sec))
        return f"{sign}{sec // 3600:02d}:{sec % 3600 // 60:02d}"

    walls = np.datetime_as_string(wall).tolist()
    if fmt == "zinc":
        offs = [_off(o) + " " + tz_name + "," for o in uniq.tolist()]
        u = unit or ""
        return "\n".join(w + offs[i] + ("" if math.isnan(v) else repr(v) + u)
                         for w, i, v in zip(walls, inv.tolist(), vals.tolist()))
    offs = [_off(o) for o in uniq.tolist()]
    head = '{"ts":{"_kind":"dateTime","tz":' + json.dumps(tz_name) + ',"val":"'
    if unit:
        pre, post = '"},"val":{"_kind":"number","unit":' + json.dumps(unit, ensure_ascii=False) + ',"val":', "}}"
    else:
        pre, post = '"},"val":', "}"
    return ",".join(head + w + offs[i] + ('"}}' if math.isnan(v) else pre + repr(v) + post)
                    for w, i, v in zip(walls, inv.tolist(), vals.tolist()))


def read_range_many(conn, point_uris: list[str], start_ts: datetime, end_ts: datetime, limit: int,
                    with_quality: bool = False, good_only: bool = False) -> dict[str, tuple[list, bool]]:
    """timeseries.read_range_many: [start, end) per point, at most `limit`
    rows each, flag = more rows existed. Quality is not kept on single-node
    (every sample reads as ok)."""
    a, b = _ms(start_ts), _ms(end_ts)
    out: dict[str, tuple[list, bool]] = {}
    for uri in point_uris:
        ts, vals = read_arrays(conn, uri, a, b)
        truncated = len(ts) > limit
        ts, vals = ts[:limit], vals[:limit]
        stamps = [_dt(ms) for ms in ts.tolist()]
        values = _as_list(vals)
        rows = [(t, v, None) for t, v in zip(stamps, values)] if with_quality else list(zip(stamps, values))
        out[uri] = (rows, truncated)
    return out


def read_range(conn, point_uri: str, start_ts: datetime, end_ts: datetime, with_quality: bool = False,
               good_only: bool = False):
    """timeseries.read_range: inclusive bounds."""
    ts, vals = read_arrays(conn, point_uri, _ms(start_ts), _ms(end_ts) + 1)
    rows = list(zip([_dt(ms) for ms in ts.tolist()], _as_list(vals)))
    return [(t, v, None) for t, v in rows] if with_quality else rows


def read_latest_many(conn, point_uris: list[str], before: datetime | None = None, since: datetime | None = None,
                     with_value: bool = False, good_only: bool = False) -> dict[str, tuple[datetime, object]]:
    """Newest (ts, value) per point with samples. The plain case is the
    cached newest sample; `before`/`since`/`with_value` read history."""
    if not point_uris:
        return {}
    out: dict[str, tuple[datetime, object]] = {}
    if before is None and since is None and not with_value:
        for i in range(0, len(point_uris), 500):
            part = point_uris[i:i + 500]
            q = (f"SELECT uri, last_ts, last_kind, last_v, last_s FROM points "
                 f"WHERE last_ts IS NOT NULL AND uri IN ({','.join('?' * len(part))})")
            for uri, ms, k, v, s in conn.execute(q, part):
                out[uri] = (_dt(ms), _value(k, v, s))
        return out
    a = _ms(since) if since else None
    b = _ms(before) + 1 if before else None
    for uri in point_uris:
        ts, vals = read_arrays(conn, uri, a, b)
        values = _as_list(vals)
        for j in range(len(values) - 1, -1, -1):
            if not with_value or values[j] is not None:
                out[uri] = (_dt(int(ts[j])), values[j])
                break
    return out


def value_before(conn, point_uri: str, ms: int) -> tuple[int, object] | None:
    """The point's last sample before `ms` (ts in ms, value), or None: what a calc holds forward into a span
    whose input last changed before it. Reads one or two chunks, not the history before."""
    ids = conn.point_ids([point_uri])
    if point_uri not in ids:
        return None
    pid = ids[point_uri]
    best = None
    h = conn.execute("SELECT ts, kind, v, s FROM hot WHERE p = ? AND ts < ? ORDER BY ts DESC LIMIT 1", (pid, ms)).fetchone()
    if h is not None:
        best = (int(h[0]), _value(h[1], h[2], h[3]))
    for (blob,) in conn.execute("SELECT b FROM chunks WHERE p = ? AND c0 < ? ORDER BY c0 DESC LIMIT 2", (pid, ms)):
        ts, vals = _decode(blob)
        j = int(np.searchsorted(ts, ms, side="left")) - 1
        if j >= 0:
            if best is None or int(ts[j]) > best[0]:
                best = (int(ts[j]), _as_list(vals)[j])
            break
    return best


def next_after(conn, point_uri: str, ms: int) -> int | None:
    """The time (ms) of the point's first sample after `ms`, or None: where a value held forward from before
    it stops counting."""
    ids = conn.point_ids([point_uri])
    if point_uri not in ids:
        return None
    pid = ids[point_uri]
    best = conn.execute("SELECT min(ts) FROM hot WHERE p = ? AND ts > ?", (pid, ms)).fetchone()[0]
    for (blob,) in conn.execute("SELECT b FROM chunks WHERE p = ? AND t1 > ? ORDER BY c0 LIMIT 2", (pid, ms)):
        ts, _vals = _decode(blob)
        j = int(np.searchsorted(ts, ms, side="right"))
        if j < len(ts):
            best = int(ts[j]) if best is None else min(best, int(ts[j]))
            break
    return best


def read_latest(conn, point_uri: str):
    got = read_latest_many(conn, [point_uri])
    return got[point_uri][1] if point_uri in got else None


def probe_points(conn, point_uris: list[str], cols: str, conds: list[str], params: list,
                 newest: bool) -> dict[str, tuple]:
    """The one probe haystack_api makes: cols "ts", no conditions."""
    if cols.replace(" ", "") != "ts" or conds:
        raise NotImplementedError("single-node probe_points supports only ('ts', no conditions)")
    col = "last_ts" if newest else "first_ts"
    out = {}
    for i in range(0, len(point_uris), 500):
        part = point_uris[i:i + 500]
        q = f"SELECT uri, {col} FROM points WHERE {col} IS NOT NULL AND uri IN ({','.join('?' * len(part))})"
        for uri, ms in conn.execute(q, part):
            out[uri] = (_dt(ms),)
    return out


def read_point_labels(conn, point_uris: list[str]) -> dict[str, tuple[str | None, str | None]]:
    out = {}
    for i in range(0, len(point_uris), 500):
        part = point_uris[i:i + 500]
        q = (f"SELECT uri, unit, label FROM points WHERE (unit IS NOT NULL OR label IS NOT NULL) "
             f"AND uri IN ({','.join('?' * len(part))})")
        for uri, unit, label in conn.execute(q, part):
            out[uri] = (unit, label)
    return out


def stats(conn) -> dict:
    row = conn.execute("SELECT count(*), coalesce(sum(n), 0) FROM chunks").fetchone()
    hot = conn.execute("SELECT count(*) FROM hot").fetchone()[0]
    pts = conn.execute("SELECT count(*) FROM points WHERE last_ts IS NOT NULL").fetchone()[0]
    return {"chunks": row[0], "chunkSamples": row[1], "hotSamples": hot, "pointsWithHistory": pts}
