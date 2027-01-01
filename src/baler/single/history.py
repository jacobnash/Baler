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

Timestamps are epoch milliseconds throughout; values are float, bool, str
or None (a null sample), as timeseries returns them.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import math
import re
import time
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


# Who is writing (review of fbe78e4, M5): set per request by the single app (app.require), None for the engine's
# own writes (calc outputs, demo data, imports). {"kind": "human" | "machine", "admin", "actor", "ip", "reason",
# "tally": {...}}. A human session changes a stored reading's value only as an admin, with a reason, and each such
# correction is audited; machine ingest (an API key) may restate a reading, counted for one audit row per request.
WRITER: contextvars.ContextVar = contextvars.ContextVar("baler_history_writer", default=None)


class Refused(Exception):
    """A change to stored readings this writer may not make: `status` 403 (not theirs to change) or 400 (no reason).
    Through Haystack (hisWrite) it is an error grid naming why (`refused`), not an internal error."""

    refused = True

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _same_value(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b and isinstance(a, bool) == isinstance(b, bool) and isinstance(a, str) == isinstance(b, str)


def _apply(conn, uri: str, pid: int, samples: dict[int, tuple] | None = None, delete: tuple | None = None,
           drop: bool = False, replace: tuple | None = None, script: bool = False) -> int:
    """THE one writer of stored readings: every write, restatement and delete of a point's history comes here, inside
    the caller's transaction (the guard in test_single_history_writers checks that nothing else writes hot or
    chunks). It
    - leaves out a resend of the value already stored (a no-op, not a restatement);
    - enforces who may change a stored value (WRITER): a human session only as an admin with a reason; the engine and
      machine ingest may;
    - marks every restatement and delete for the late-correction recompute (dirty_log, read with the edge-paired
      reach by calc_engine), so the readings and everything worked out from them move together;
    - audits what changed, in the same transaction as the change (_audit_in): a committed restatement or delete is
      never without its audit row, even if the process dies right after the commit.
    `samples`: {ms: (value, unit, label)} to write; `delete`: (start_ms, end_ms) removed; `drop`: all of it;
    `replace`: (start_ms, end_ms, diff) where the engine's recomputed output differs (marked by the diff only);
    `script`: a script's own write, the only one a script's computed point (derived/...) takes (#447).
    Returns how many samples were written or removed."""
    w = WRITER.get()
    if uri.startswith(("urn:calcstage:", "urn:point:calc/")):
        w = None  # a calc's output or staged output: the engine's to write (calcs.written_by), never a caller's
    elif w is None:
        raise Unattributed(f"{uri}: a write of stored readings under no writer: run it under history.writer(kind, "
                           "actor) (a request sets its caller's; a loop, its own: 'rule <id>', 'calc <id>', ...)")
    elif samples and not script and w.get("kind") != "engine" and \
            uri.startswith(("urn:point:derived/", "urn:point:derived~2F")):
        raise Refused(403, f"{_point(uri)} is a computed point: only the script that computes it writes its history. "
                           "Change the script, or write to a point of your own; nothing was written")
    own = conn.execute("SELECT uri, last_ts FROM points WHERE id = ?", (pid,)).fetchone()
    if own is None or own[0] != uri:  # never another point's history, whatever the caller remembered (#425)
        raise Misdirected(f"{uri}: point id {pid} is " + ("no point's" if own is None else f"{own[0]}'s") +
                          ": nothing was written")
    restated: list[tuple[int, object, object]] = []
    new = 0
    if samples:
        last = own[1]
        older = [ms for ms in samples if last is not None and ms <= last]
        if older and replace is None:
            ts, vals = read_arrays(conn, uri, min(older), max(older) + 1)
            have = dict(zip((int(t) for t in ts), _as_list(vals)))
            for ms in older:
                if ms in have:
                    if _same_value(have[ms], samples[ms][0]):
                        del samples[ms]  # the same value again: nothing changes, nothing to recompute
                    else:
                        restated.append((ms, have[ms], samples[ms][0]))
        new = len(samples) - len(restated)
    removing = bool(delete or drop)
    if w is not None and (restated or removing):
        if w.get("kind") == "human" and not w.get("admin"):
            raise Refused(403, "changing a stored reading is for an admin: ask one (with the reason), or send it "
                               "from the device's API key")
        if w.get("kind") == "human" and not w.get("reason"):
            raise Refused(400, "say why the stored reading changes: ?reason= (it goes in the audit)")
    n = 0
    if replace is not None:  # the engine's own output: only where it differs is late
        start_ms, end_ms, diff = replace
        _late(conn, pid, min(diff), max(diff))
        gone = _delete_range(conn, pid, start_ms, end_ms)
        if samples:
            _write_point(conn, pid, samples, late=False)
        if gone:
            _refresh_ends(conn, pid)
        return len(diff)
    if drop:
        ends = conn.execute("SELECT first_ts, last_ts FROM points WHERE id = ?", (pid,)).fetchone()
        if ends and ends[0] is not None:  # what was computed from it recomputes (before Dec 23: stayed stale)
            conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                         (pid, int(ends[0]), int(ends[1] if ends[1] is not None else ends[0])))
        _delete_all(conn, pid)
        n = 1
    elif delete is not None:
        start_ms, end_ms = delete
        was = None
        if w is not None and end_ms - start_ms == 1:  # one reading: what it was, for the audit
            _t, vv = read_arrays(conn, uri, start_ms, end_ms)
            vv = _as_list(vv)
            was = vv[0] if vv and not (isinstance(vv[0], float) and math.isnan(vv[0])) else None
        n = _delete_range(conn, pid, start_ms, end_ms)
        if n:
            _late(conn, pid, start_ms, end_ms - 1)  # before the ends move: a deleted newest sample is late too
            _refresh_ends(conn, pid)
    if samples:
        _write_point(conn, pid, samples)  # marks what lands at or before the newest sample (_late)
        n += len(samples)
    if w is not None:
        t = w.setdefault("tally", {"new": 0, "restated": [], "deleted": 0})
        t["new"] += new
        t["deleted"] += n if removing else 0
        t["restated"] += [(uri, ms, old, val) for ms, old, val in restated]
        if w.get("kind") != "engine" and (restated or (removing and n) or (new and t.get("audit_id"))):
            _audit_in(conn, w, uri, restated, (delete, n, was) if delete is not None and n else
                      ((None, n, None) if drop and n else None))
    return n


def _point(uri: str) -> str:
    return uri.removeprefix("urn:point:")


def actor_of(w: dict) -> str | None:
    """Who the writer is, for the audit: its actor, or the request's caller (worked out once: app.require)."""
    if not w.get("actor") and w.get("actor_fn"):
        w["actor"] = w["actor_fn"]()
    return w.get("actor")


def _audit_in(conn, w: dict, uri: str, restated: list, removed: tuple | None) -> None:
    """The administration audit (access_audit) of this change, inside `conn`'s transaction, so it commits with the
    change or not at all (review 4 of c20b640, M2: the audit table is in the same database as the readings):
    - a human (an admin with a reason): a row per reading corrected (point, time, old -> new, reason), and a row
      per delete ("reading deleted": point, from, to, reason; what it was, for one reading);
    - a machine (a connector, a source, a job, an API key...): one row per run, "stored readings changed" ("N new,
      M restatements of existing timestamps", the points, the time range), inserted with the run's first change
      and brought up to date in each later transaction."""
    from baler.single.accounts import _audit_json, trim_audit

    actor, now = actor_of(w), time.time()
    rows = []
    if w.get("kind") == "human":
        reason = (w.get("reason") or "")[:500]
        point = _point(uri)
        for ms, old, val in restated:
            rows.append(("reading corrected", point, {"value": old},
                         {"point": point, "ts": ms / 1000, "value": val, "reason": reason}))
        if removed is not None:
            rng, _n, was = removed
            a, b = rng if rng is not None else (None, None)
            rows.append(("reading deleted", point, {"value": was} if rng is not None and b - a == 1 else None,
                         {"point": point, "from": a / 1000 if a is not None else None,
                          "to": (b - 1) / 1000 if b is not None else None, "reason": reason}))
        for event, target, before, after in rows:
            conn.execute("INSERT INTO access_audit (ts, actor, ip, event, target, before, after) VALUES (?,?,?,?,?,?,?)",
                         (now, actor, w.get("ip"), event, target, _audit_json(before), _audit_json(after)))
    else:
        t = w["tally"]
        pts = sorted({_point(u) for u, *_ in t["restated"]})
        tss = [ms for _u, ms, *_ in t["restated"]]
        says = f"{t['new']} new, {len(t['restated'])} restatements of existing timestamps"
        if t["deleted"]:
            says += f", {t['deleted']} removed"
        after = _audit_json({"says": says, "new": t["new"], "restated": len(t["restated"]), "removed": t["deleted"],
                             "points": pts[:50], "from": min(tss) / 1000 if tss else None,
                             "to": max(tss) / 1000 if tss else None})
        got = 0
        if t.get("audit_id"):  # the run's row, brought up to date (gone if its first transaction rolled back)
            got = conn.execute("UPDATE access_audit SET ts = ?, after = ? WHERE id = ?",
                               (now, after, t["audit_id"])).rowcount
        if not got:
            cur = conn.execute("INSERT INTO access_audit (ts, actor, ip, event, target, before, after) "
                               "VALUES (?,?,?,?,?,?,?)", (now, actor, w.get("ip"), "stored readings changed", actor,
                                                          None, after))
            t["audit_id"] = cur.lastrowid
    trim_audit(conn)  # the other rows; a reading change's is kept without limit


WRITER_KINDS = ("human", "machine", "engine")


@contextlib.contextmanager
def writer(kind: str, actor: str):
    """Writes made inside are `kind`'s, named `actor`, whatever request this thread is answering: "machine" for a
    connector's poll, a source's or the CLI's pull, a weather fetch, a job, a rule, a calc, a report (a restatement
    is allowed, and audited as the actor's in the same transaction: _audit_in); "engine" for data the engine makes
    up itself (the demo: no policy, no audit). Restatements and deletes are marked for the recompute either way
    (_apply). A write under no writer at all is refused (_apply)."""
    if kind not in WRITER_KINDS or not actor:
        raise ValueError(f"a writer is one of {', '.join(WRITER_KINDS)} and names who writes (an actor): "
                         f"{kind!r}, {actor!r}")
    token = WRITER.set({"kind": kind, "admin": False, "actor": actor, "ip": None})
    try:
        yield
    finally:
        WRITER.reset(token)


@contextlib.contextmanager
def own(actor: str):
    """The writer already set (a request's, or the run that called this), else a machine writer named `actor`:
    for work the engine starts on its own schedule or for a caller (a rule, a calc, a report, the Energy summary).
    A saved function's top-level code runs inside every console run: its writes are this writer's too."""
    if WRITER.get() is not None:
        yield
        return
    with writer("machine", actor):
        yield


class Misdirected(RuntimeError):
    """A change to stored readings addressed to a point id that is not (or no longer) the uri's: refused."""


class Unattributed(RuntimeError):
    """A write of stored readings under no writer at all (review 4 of c20b640, M1: default-deny): nobody would
    answer for a restatement. The engine's own outputs (a calc's, staged or live) are the only writes that need none."""


def write_point_values(conn, rows, then=None, script: bool = False) -> int:
    """(point_uri, value, ts[, unit[, label[, quality]]]) rows; the last
    row for a (point, ts) wins; one transaction. Returns distinct rows. Through _apply (the one writer): a resend
    of a stored value is left out; a restatement is the writer's to make (WRITER) and is recomputed from.
    `script`: these are a script's writes (script.py), which its computed points take."""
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
            _apply(conn, uri, ids[uri], samples=samples, script=script)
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
    if uri not in conn.point_ids([uri]):
        return
    with conn.transaction():
        pid = conn.point_ids([uri]).get(uri)  # again, inside: a point dropped meanwhile has nothing to delete
        if pid is None:
            return
        _apply(conn, uri, pid, drop=True)
    _changed([uri])


def drop_staged(conn, ids: dict[str, int]) -> None:
    """Staged calc output ({uri: point id}) goes, inside the caller's transaction (calc_versions._drop)."""
    for uri, pid in ids.items():
        _apply(conn, uri, pid, drop=True)


def _delete_all(conn, pid: int) -> None:
    for t in ("chunks", "hot"):
        conn.execute(f"DELETE FROM {t} WHERE p = ?", (pid,))
    conn.execute("UPDATE points SET first_ts = NULL, last_ts = NULL, last_kind = NULL, last_v = NULL, "
                 "last_s = NULL WHERE id = ?", (pid,))


def delete_point_value(conn, uri: str, ms: int) -> bool:
    """Remove the one sample at `ms`. Returns whether there was one. Through _apply (the one writer)."""
    if uri not in conn.point_ids([uri]):
        return False
    with conn.transaction():
        pid = conn.point_ids([uri]).get(uri)  # again, inside: a point dropped meanwhile has nothing to delete
        found = pid is not None and _apply(conn, uri, pid, delete=(ms, ms + 1)) > 0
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
    if uri not in conn.point_ids([uri]):
        return 0
    with conn.transaction():
        pid = conn.point_ids([uri]).get(uri)  # again, inside: a point dropped meanwhile has nothing to delete
        n = 0 if pid is None else _apply(conn, uri, pid, delete=(start_ms, end_ms))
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
        _apply(conn, uri, pid, samples={t: (v, unit, None) for t, v in new.items()}, replace=(start_ms, end_ms, diff))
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


def read_many(conn, spans: dict) -> dict:
    """read_arrays for many points at once, each over its own [start ms, end ms): {uri: (ts ms int64 array, values
    as a list: numbers, bools, text, None)}. Two queries whatever their number (#476 review M4: a page of fan faults
    read each unit's occupancy and cooling readings one point at a time)."""
    ids = conn.point_ids(list(spans))
    if not ids:
        return {}
    want = [[pid, int(spans[u][0]), int(spans[u][1])] for u, pid in ids.items()]
    arg = json.dumps([[p, a - a % CHUNK_MS, b] for p, a, b in want])
    parts: dict = {}
    for p, blob in conn.execute(
            "SELECT c.p, c.b FROM json_each(?) j JOIN chunks c ON c.p = json_extract(j.value, '$[0]') "
            "AND c.c0 >= json_extract(j.value, '$[1]') AND c.c0 < json_extract(j.value, '$[2]') ORDER BY c.p, c.c0",
            (arg,)):
        parts.setdefault(p, []).append(_decode(blob))
    hot: dict = {}
    for p, ms, k, v, s in conn.execute(
            "SELECT h.p, h.ts, h.kind, h.v, h.s FROM json_each(?) j JOIN hot h ON h.p = json_extract(j.value, '$[0]') "
            "AND h.ts >= json_extract(j.value, '$[1]') AND h.ts < json_extract(j.value, '$[2]') ORDER BY h.p, h.ts",
            (json.dumps(want),)):
        hot.setdefault(p, []).append((ms, _value(k, v, s)))
    out = {}
    for (u, pid), (_p, a, b) in zip(ids.items(), want):
        merged: dict[int, object] = {}
        for t, v in parts.get(pid, []):
            merged.update(zip(t.tolist(), _as_list(v)))
        merged.update(hot.get(pid, []))
        keys = [k for k in sorted(merged) if a <= k < b]
        out[u] = (np.array(keys, dtype=np.int64), [merged[k] for k in keys])
    return out


_ZINC_UNIT_OK = re.compile(r"^[A-Za-z%_/$\u0080-\uffff]+$")


OUTPUTS: dict = {}  # database path -> () -> calcs.outputs_state (retired, switched off), set by App


def output_marks(conn, uris) -> dict[str, dict]:
    """The one place a calc output's stored figures are marked, applied where records and history are read
    (haystack_api.build_records, records.RecordIndex.get, hisRead), so every path that serves one carries it
    (review 6 of 3e44df3, HIGH-2): {uri: {"notTrusted": why}, {"retired": why}, {"switchedOff": why}}. notTrusted:
    its calc's current version fails today's never-sum check (calcs.untrusted); retired: no version of its calc
    computes it now; switchedOff: its calc is switched off, so its newest figure is the last it computed, and once
    that is past the freshness budget (calcs.stale) it reads "switched off (stale)", never current (review 7,
    HIGH-A). sharedBy: a computed point (a calc's, or a script's, which has none of the others) that more than one
    record wrote, so it is in no total (calcs.shared, Baler#414); mixedCaution: a script's point the server before
    Baler#414 wrote under two names that both spell it (calcs.caution), its figure shown with that caution until an
    admin says whether it was one series. Outputs none of these, and every other point, aren't in the answer."""
    from baler.single import calcs

    by: dict[int, list[str]] = {}
    for u in uris:
        cid = calcs.calc_of(u)
        if cid is not None:
            by.setdefault(cid, []).append(u)
    from baler import haystack_api as ha

    scripted = [u for u in uris if ha.is_computed(u) and calcs.calc_of(u) is None]
    if not by and not scripted:
        return {}
    st: dict = {}
    f = OUTPUTS.get(getattr(conn, "path", None))
    if f is not None and not calcs.computing_outputs():
        st = f() or {}
    retired, off, shared = st.get("retired") or {}, st.get("off") or {}, st.get("shared") or {}
    says = st.get("shared_says") or (lambda u: shared[u])  # in the words for who is asking (calcs.shared_says)
    sus = st.get("suspected") or {}  # a script's point written under two names: its figure stands, with a caution
    marked = {u: {"sharedBy": says(u)} if u in shared else {"mixedCaution": sus[u]}
              for u in scripted if u in shared or u in sus}
    if not by:
        return marked
    now_ms = int(time.time() * 1000)
    defs = dict(conn.execute("SELECT c.id, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                             f"AND v.version = c.version WHERE c.id IN ({','.join('?' * len(by))})",
                             tuple(by)).fetchall())
    out: dict[str, dict] = {}
    for cid, us in by.items():
        d = json.loads(defs[cid]) if cid in defs else {}
        why = calcs.untrusted(d) if d else None
        for u in us:
            m = {}
            if why:
                m["notTrusted"] = why
            if u in retired:
                m["retired"] = retired[u]
            if u in off:
                row = conn.execute("SELECT last_ts FROM points WHERE uri = ?", (u,)).fetchone()
                last = row[0] if row else None
                day = datetime.fromtimestamp(last / 1000, timezone.utc).date().isoformat() if last else "never"
                if calcs.stale(last, calcs.INTERVALS.get(d.get("interval") or "1day"), now_ms):
                    m["switchedOff"] = f"switched off (stale): {off[u]} last computed {day}; not a current figure"
                else:
                    m["switchedOff"] = f"switched off: {off[u]}; its newest figure ({day}) is still current"
            if u in shared:
                m["sharedBy"] = says(u)
            if m:
                out[u] = m
    out.update(marked)
    return out


def his_mark(conn, uri: str) -> str | None:
    """Why `uri`'s stored figures aren't trusted, or None (output_marks): hisRead says it in the grid's meta."""
    return output_marks(conn, [uri]).get(uri, {}).get("notTrusted")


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


def values_before(conn, asks: list[tuple[str, int]]) -> dict[str, tuple[int, object]]:
    """value_before for many points at once: {uri: (ts ms, value)} of each (uri, ms) in `asks` that has a sample
    before its `ms` (a uri asked twice: its last ask). Two queries a batch of points, not two a point (#616: the
    held values of every open "Sensor flatlined" alarm)."""
    out: dict[str, tuple[int, object]] = {}
    want = dict(asks)
    ids = conn.point_ids(list(want))
    pairs = [(ids[u], ms) for u, ms in want.items() if u in ids]
    uri_of = {pid: u for u, pid in ids.items()}
    best: dict[int, tuple[int, object]] = {}
    for i in range(0, len(pairs), 400):
        part = pairs[i:i + 400]
        q = "WITH q(p, ms) AS (VALUES " + ",".join("(?, ?)" for _ in part) + ") "
        args = [x for pm in part for x in pm]
        for p, ts, kind, v, s in conn.execute(
                q + "SELECT h.p, h.ts, h.kind, h.v, h.s FROM q JOIN hot h ON h.p = q.p AND h.ts = (SELECT max(ts) FROM "
                "hot WHERE p = q.p AND ts < q.ms)", args):
            best[p] = (int(ts), _value(kind, v, s))
        lim = dict(part)
        for p, c0, blob in conn.execute(
                q + "SELECT c.p, c.c0, c.b FROM q JOIN chunks c ON c.p = q.p AND c.c0 IN (SELECT c0 FROM chunks WHERE "
                "p = q.p AND c0 < q.ms ORDER BY c0 DESC LIMIT 2) ORDER BY c.p, c.c0 DESC", args):
            if p in lim and lim[p] is None:
                continue  # its newer chunk already held a sample before ms (value_before reads no further)
            ts, vals = _decode(blob)
            j = int(np.searchsorted(ts, lim[p], side="left")) - 1
            if j >= 0:
                if p not in best or int(ts[j]) > best[p][0]:
                    best[p] = (int(ts[j]), _as_list(vals)[j])
                lim[p] = None
    for p, got in best.items():
        out[uri_of[p]] = got
    return out


def _null(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def _weeks(conn, pid: int, ms: int, before: bool):
    """The point's samples week by week from `ms` (exclusive), newest first (before) or oldest first: lists of
    (ts, value) sorted that way, hot over chunks. An index seek a week at a time, however old the history."""
    edge = ms
    while True:
        if before:
            c = conn.execute("SELECT max(c0) FROM chunks WHERE p = ? AND c0 < ?", (pid, edge)).fetchone()[0]
            h = conn.execute("SELECT max(ts) FROM hot WHERE p = ? AND ts < ?", (pid, edge)).fetchone()[0]
            w = max([x for x in (c, None if h is None else h - h % CHUNK_MS) if x is not None], default=None)
        else:
            c = conn.execute("SELECT min(c0) FROM chunks WHERE p = ? AND t1 > ?", (pid, edge)).fetchone()[0]
            h = conn.execute("SELECT min(ts) FROM hot WHERE p = ? AND ts > ?", (pid, edge)).fetchone()[0]
            w = min([x for x in (c, None if h is None else h - h % CHUNK_MS) if x is not None], default=None)
        if w is None:
            return
        merged: dict[int, object] = {}
        for (blob,) in conn.execute("SELECT b FROM chunks WHERE p = ? AND c0 = ?", (pid, w)):
            t, v = _decode(blob)
            merged.update(zip(t.tolist(), _as_list(v)))
        for t, k, v, s in conn.execute("SELECT ts, kind, v, s FROM hot WHERE p = ? AND ts >= ? AND ts < ?",
                                       (pid, w, w + CHUNK_MS)):
            merged[t] = _value(k, v, s)
        keys = sorted((k for k in merged if (k < edge if before else k > edge)), reverse=before)
        yield [(k, merged[k]) for k in keys]
        edge = w if before else w + CHUNK_MS - 1


def samples_before(conn, point_uri: str, ms: int, n: int) -> list[tuple[int, object]]:
    """The point's last `n` readings (not null) before `ms`, oldest first: [(ts ms, value)]. How validity measures a
    point's usual gap and knows whether it has ever had two readings, however long ago (rule-engine audit round 7)."""
    ids = conn.point_ids([point_uri])
    if point_uri not in ids or n <= 0:
        return []
    out: list[tuple[int, object]] = []
    for week in _weeks(conn, ids[point_uri], ms, True):
        out += [x for x in week if not _null(x[1])][: n - len(out)]
        if len(out) >= n:
            break
    return out[::-1]


def times_after(conn, point_uri: str, ms: int, n: int) -> list[int]:
    """The times (ms) of the point's first `n` readings (not null) after `ms`, in order (fewer: all there are)."""
    ids = conn.point_ids([point_uri])
    if point_uri not in ids or n <= 0:
        return []
    out: list[int] = []
    for week in _weeks(conn, ids[point_uri], ms, False):
        out += [t for t, v in week if not _null(v)][: n - len(out)]
        if len(out) >= n:
            break
    return out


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
