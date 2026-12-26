"""Which calcs have anything to do this pass (calc_engine.tick): a calc whose inputs, settings and stored spans
are as they were after its last clean run computes nothing, so it isn't run.

A calc is due when:
- it has had no clean run in this process (a restart: everything is due once), or was left behind or failed;
- its version changed (saved, accepted or rolled back), or `calcs.wake` moved: a parameter or override changed,
  or a version was accepted or rolled back (bumped in the same transaction as the change);
- the graph changed and its binding with it: a target or input added, re-tagged or removed, a unit changed;
- a target has no stored span, or one of its inputs has a sample past the span's end (new data, or a sample
  from an upstream calc's output, or a first reading);
- dirty_log has a row past the calc's dirty_seen on one of its points: a late or out-of-order sample inside a
  computed span, a backfill or a delete, or "judge again" (calc_failed.retry);
- its output depends on the clock: a KPI that leaves the day in progress out (due when a quarter hour passes,
  so the day is owed when it ends), or an expression that reads the time (always due);
- it is a rule (periods): never skipped, so silence, stale and the rules' own clocks are judged every pass.

The marks it reads are written with the change that causes them: a sample and its points.last_ts and any
dirty_log row in one transaction (history.py), an override and calcs.wake in one (calc_params), an accept and
the version in one (calc_versions). What it remembers about a calc's last clean run is in memory only, so after
a crash or restart every calc is due once.

The safety net: each calc judged not due is still run in full once every VERIFY_S (spread by calc id), and if
that run finds anything to compute, the skip was wrong: recorded in calc_engine_errors and shown with the
node's capacity (calc_status.capacity) and on /health.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time

from baler.single import calcs

# off by default (Dec 23) until the on/off comparisons pass: the demo day, the rig day and the periods
# comparisons with it on; then the default flips in one commit that cites them
SKIP = os.environ.get("BALER_CALC_SKIP", "0") == "1"
VERIFY_S = float(os.environ.get("BALER_CALC_VERIFY_S", "3600"))
QUARTER_S = 900
_CLOCK = re.compile(r"\bnow\b|\btoday\b|utcnow|time\.time|datetime|Timestamp\.now|date\.today")

_lock = threading.Lock()


def _memo(app) -> dict:
    with _lock:
        m = getattr(app, "_calc_due", None)
        if m is None:
            m = app._calc_due = {"calcs": {}, "binds": {}, "stats": {}}
        return m


_LIVE = re.compile(r"\bcur(Val|Status|Err)\b")


def reads_clock(d: dict) -> bool:
    """An expression that reads the time, or filters that read a point's live value (curVal moves with every
    write, so the binding can't be kept): run every pass."""
    if _CLOCK.search(d.get("expr") or ""):
        return True
    return bool(_LIVE.search(json.dumps([d.get("targets"), d.get("inputs")])))


def _key(d: dict) -> str:
    return hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()


def partial_day(d: dict) -> bool:
    return d["shape"] == "kpi" and (d.get("quality") or {}).get("partial", "exclude") == "exclude"


def _bound(app, cid: int, d: dict, hsig) -> tuple[dict, dict]:
    """calcs.bind, kept while neither the graph nor what history gives records (which points have readings,
    their units: haystack_api's his and unit) has changed: ({target: (point uris)} of the targets it can compute,
    {target: hash of its effective parameters}: an override's scope is the target's tags and site)."""
    from baler.single import calc_engine, calc_params

    m = _memo(app)
    gen = (app.store.generation, hsig)
    key = (cid, _key(d))
    got = m["binds"].get(key)
    if got is None or got[0] != gen:
        b = calcs.bind(app, d, cid)
        rows = [r for r in b["bound"] if not r["problems"] and not calc_engine.output_unit(d, r)[1]]
        pv = calc_params.values(app, cid, d)
        got = (gen, {r["target"]: tuple(calcs.points_of(r)) for r in rows},
               {r["target"]: calc_params.hash_of(pv.get(r["target"])) for r in rows})
        m["binds"][key] = got
    return got[1], got[2]


def forget(app, cid: int | None = None) -> None:
    """Everything (or one calc) due again: its next pass runs it."""
    m = _memo(app)
    if cid is None:
        m["calcs"].clear()
        m["binds"].clear()
    else:
        m["calcs"].pop(cid, None)


def ran(app, cid: int, d: dict, r: dict, now_s: float, before: dict | None) -> None:
    """After a run: a clean one (nothing left behind, no errors) is remembered with what it saw before it started
    (`before`: version, wake and binding), so the next pass can tell nothing changed since."""
    m = _memo(app)
    if before is None or r.get("behind") or r.get("errors") or r.get("error"):
        m["calcs"].pop(cid, None)
        return
    m["calcs"][cid] = {**before, "at": now_s, "quarter": int(now_s // QUARTER_S)}


def snapshot(app, cid: int, d: dict, version: int, wake: int, hsig=None) -> dict | None:
    """What a run is about to see, for `ran` to remember. None for a calc that is always due."""
    if d["shape"] == "periods" or reads_clock(d):
        return None
    try:
        b, params = _bound(app, cid, d, hsig)
    except calcs.CalcError:
        return None
    return {"version": version, "wake": wake, "def": _key(d), "bound": b, "params": params}


def check(app, order: list[tuple[int, dict]], now_s: float) -> tuple[list, list, dict]:
    """(due, not_due, before) for a pass's calcs. One query each on calcs, calc_spans, points and dirty_log for
    the whole pass, whatever the number of calcs; a binding only when the graph has changed. `before`:
    {cid: snapshot} for the due calcs `ran` may remember."""
    t0 = time.perf_counter()
    m = _memo(app)
    ids = [cid for cid, _d in order]
    if not ids:
        return [], [], {}
    with app.pool.connection() as conn:
        top = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]  # first: rows past it wait
        rows = {cid: (v, w, behind, fails, seen) for cid, v, w, behind, fails, seen in conn.execute(
            "SELECT id, version, wake, behind, failures, dirty_seen FROM calcs")}
        spans: dict[int, dict] = {}
        for cid, target, end_ts in conn.execute("SELECT calc_id, target, end_ts FROM calc_spans"):
            spans.setdefault(cid, {})[target] = end_ts
        low = min((rows[c][4] for c in ids if c in rows), default=0)
        dirty: dict[str, int] = {}  # point uri: the newest dirty_log id on it past the lowest dirty_seen
        last: dict[str, tuple] = {}
        h = hashlib.sha1()
        for uri, first_ts, last_ts, unit in conn.execute("SELECT uri, first_ts, last_ts, unit FROM points ORDER BY id"):
            last[uri] = (first_ts, last_ts)
            if first_ts is not None:
                h.update(f"{uri}\x00{unit}\x01".encode())
        hsig = h.hexdigest()
        for uri, mx in conn.execute("SELECT p.uri, max(d.id) FROM dirty_log d JOIN points p ON p.id = d.p "
                                    "WHERE d.id > ? AND d.id <= ? GROUP BY d.p", (low, top)):
            dirty[uri] = mx
    due, skip, before = [], [], {}
    due_ids: set[int] = set()
    now_q = int(now_s // QUARTER_S)
    now_ms = int(now_s * 1000)
    for cid, d in order:
        row = rows.get(cid)
        snap = snapshot(app, cid, d, row[0], row[1], hsig) if row else None
        day = partial_day(d)
        if snap is not None:
            # which of its points have readings: a first reading backfilled behind the span is no new data and
            # no late write, but what wasn't judged may be judged now (calc_failed.inputs_changed)
            snap["having"] = frozenset(u for pts in snap["bound"].values() for u in pts
                                       if u in last and last[u][0] is not None)
            if day:  # its span stops at the day in progress: new data is a newer last sample than the last run saw
                snap["ends"] = {t: max((last[u][1] for u in pts if u in last and last[u][1] is not None), default=None)
                                for t, pts in snap["bound"].items()}
            before[cid] = snap
        prev = m["calcs"].get(cid)
        if (row is None or snap is None or prev is None or row[2] or row[3]
                or (prev["version"], prev["wake"], prev["def"]) != (row[0], row[1], snap["def"])
                or prev["bound"] != snap["bound"] or prev["params"] != snap["params"] or prev["having"] != snap["having"]
                or (day and (prev["quarter"] != now_q or prev["ends"] != snap["ends"]
                             or any(t not in spans.get(cid, {}) for t, e in snap["ends"].items() if e is not None)))
                or (not day and _new_data(snap["bound"], spans.get(cid, {}), last, now_ms))
                or any(dirty.get(u, 0) > row[4] for pts in snap["bound"].values() for u in pts)
                or calcs._deps(d) & due_ids):  # it reads a calc that runs this pass (the order puts it first)
            due.append((cid, d))
            due_ids.add(cid)
        else:
            skip.append((cid, d))
    if skip and top:  # nothing on their points up to `top`: read, so the log is pruned while they are skipped
        with app.pool.connection() as conn:
            # only if nothing moved it since it was read: an accept landing meanwhile rewinds dirty_seen (and
            # bumps wake) for the new version to re-read late writes, and must not be undone here
            conn.executemany("UPDATE calcs SET dirty_seen = ? WHERE id = ? AND dirty_seen < ? AND dirty_seen = ? "
                             "AND version = ? AND wake = ?",
                             [(top, cid, top, rows[cid][4], rows[cid][0], rows[cid][1]) for cid, _d in skip])
    m["stats"]["check_s"] = round(time.perf_counter() - t0, 4)
    return due, skip, before


def _new_data(bound: dict, spans: dict, last: dict, now_ms: int) -> bool:
    """A target never computed, or with a sample past its span's end (as calc_engine._spans would compute)."""
    for target, pts in bound.items():
        ends = [last[u] for u in pts if u in last and last[u][1] is not None]
        if not ends:
            continue  # no history in its inputs yet: nothing to compute until a first reading
        end = min(now_ms, max(e[1] for e in ends) + 1)
        span = spans.get(target)
        if span is None or end > int(span * 1000):
            return True
    return False


def verify_due(cid: int, now_s: float, last: float | None) -> bool:
    """A calc judged not due is run in full once every VERIFY_S, at its own offset (spread by id)."""
    if VERIFY_S <= 0:
        return False
    off = int(VERIFY_S * ((cid * 0.6180339887498949) % 1))  # the golden ratio: spread evenly, whatever the ids
    slot = (now_s - off) // VERIFY_S
    return last is not None and (last - off) // VERIFY_S != slot


def record_error(app, cid: int, version: int, detail: str) -> None:
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO calc_engine_errors (at, calc_id, version, kind, detail) VALUES (?, ?, ?, ?, ?)",
                     (time.time(), cid, version, "skip", detail[:2000]))


def errors(app, limit: int = 20) -> dict:
    with app.pool.connection() as conn:
        n = conn.execute("SELECT count(*) FROM calc_engine_errors").fetchone()[0]
        rows = conn.execute("SELECT at, calc_id, version, kind, detail FROM calc_engine_errors ORDER BY id DESC "
                            "LIMIT ?", (limit,)).fetchall()
    return {"count": n, "recent": [dict(zip(("at", "calc_id", "version", "kind", "detail"), r)) for r in rows]}


def bump(conn, cid: int) -> None:
    """A change that makes the calc due (a parameter, an override, an accepted or rolled-back version): written
    in the change's own transaction."""
    conn.execute("UPDATE calcs SET wake = wake + 1 WHERE id = ?", (cid,))
