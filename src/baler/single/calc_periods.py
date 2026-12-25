"""
Periods calcs: rules on the calculations engine (todo/calculations-design.md, A).

A periods calc is a rule: its targets are the rule's points (`targets`, a point filter), its expression the
rule's code (frame or window form, as rules have them), judged every `step` seconds with `lookback_min` of
history before each moment. Its stored periods are rows of the alarms table, as rules' are: fault history,
cost and the alarm list read them unchanged.

The engine brings them up to date as it does a series:
- a watermark: the moment the last pass judged up to, and for each point the last reading it had seen;
- each pass judges from the earlier of the last judged moment and the earliest new reading, to now;
- a late write or delete (dirty_log) rejudges from its time to the point's next reading plus the lookback;
- each span is judged by the rules' own replay (alarms.replay, one call), and its periods replace the
  stored ones in the span. A period crossing the span's edge is joined to its other part, and stored rows
  are kept where a period still overlaps them (their acknowledgement and notifications stay theirs).

A period a pass finds at the live edge is a live alarm (notified, in the alarm list); one found while
catching up or rejudging the past is backfilled (fault history and cost only, never notified), unless it is
still open now. The result is what one replay over the whole period gives, to the second: the identical
check (check_identical, scripts/bench/calc_periods_bench.py) runs both and compares.
"""

from __future__ import annotations

import math
import time

from baler.single import calc_failed, calc_quality, fault_validity

OPEN = math.inf
PAD_S = 3600  # alarms._FRAME reads this much before a frame's lookback


def rule_of(cid: int, d: dict) -> dict:
    """The rule a periods calc is, as alarms.replay takes it."""
    return {"id": d.get("rule_id") or f"calc:{cid}", "name": d["name"], "filter": d["targets"], "code": d["expr"],
            "form": d.get("form") or "frame", "lookback_min": int(d.get("lookback_min") or 60),
            "severity": d.get("severity") or "warning", "cost_per_hour": d.get("cost_per_hour"),
            "pack_rule": d.get("pack_rule")}


def points(app, d: dict) -> list[str]:
    from baler import haystack_api as ha

    return [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(d["targets"], None)]


def _mark(conn, cid: int, rows: list[tuple[str, float, float]], version: int, hashes: dict | None = None) -> None:
    """Set calc_spans rows (target, start, end): '*' the moment judged up to, a point's its last reading seen
    (and the hash of the overrides it was judged with, calc_params.hash_of)."""
    for i in range(0, len(rows), 500):
        part = rows[i:i + 500]
        conn.execute(f"DELETE FROM calc_spans WHERE calc_id = ? AND target IN ({','.join('?' * len(part))})",
                     (cid, *[t for t, _a, _b in part]))
        conn.executemany("INSERT INTO calc_spans (calc_id, target, start_ts, end_ts, version, params_hash) "
                         "VALUES (?, ?, ?, ?, ?, ?)", [(cid, t, a, b, version, (hashes or {}).get(t, ""))
                                                       for t, a, b in part])


def step_of(d: dict) -> int:
    """The moments a periods calc is judged at: its step, at most 15 minutes (as alarms.replay judges)."""
    return min(int(d.get("step") or 900), 900)


def lag_of(d: dict) -> int:
    """How long after a moment it is judged (calcs.LAG_S unless set): a reading stamped just before a grid
    moment that arrives within it is judged once, not in a second pass; one arriving later is picked up as
    new data, and rejudged."""
    from baler.single.calcs import LAG_S

    return int(d.get("lag_s", LAG_S))


def _floor(t: float, step: int) -> float:
    return math.floor(t / step) * step


def _rows(conn, cid: int, stage: int | None, col: str = "end_ts") -> dict:
    if stage is None:
        return dict(conn.execute(f"SELECT target, {col} FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())
    return dict(conn.execute(f"SELECT target, {col} FROM calc_stage_spans WHERE calc_id = ? AND version = ?",
                             (cid, stage)).fetchall())


def _spans(app, cid: int, d: dict, uris: list[str], now: float,
           stage: int | None = None) -> tuple[list[tuple[float, float]], bool, dict, int]:
    """[(a, b)] to judge (seconds), whether this is the first run (a catch-up), each point's last reading to
    record ({uri: s}), and the dirty_log id read up to. `stage`: a version judged beside the live one."""
    from baler.single import history
    from baler.single.calc_engine import _seen_of

    step, look = step_of(d), int(d.get("lookback_min") or 60) * 60
    with app.pool.connection() as conn:
        rows = _rows(conn, cid, stage)
        seen = _seen_of(conn, cid, stage)
        top = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]
        last = {}
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            last.update({u: (lt, ft) for u, lt, ft in conn.execute(
                f"SELECT uri, last_ts, first_ts FROM points WHERE uri IN ({','.join('?' * len(part))})", part)})
        marks = {u: min(lt / 1000, now) for u, (lt, _ft) in last.items() if lt is not None}
        if "*" not in rows:  # first run: the history it asks for, from its points' first reading
            firsts = [ft / 1000 for lt, ft in last.values() if ft is not None]
            if not firsts:
                return [], True, marks, top
            a = max(min(firsts), now - int(d.get("history_days", 30)) * 86400)
            live = _rows(conn, cid, None, "start_ts").get("*") if stage is not None else None
            if live is not None:  # a version judged beside the live one: over the range the live one holds
                # (QA A4) a moved rule's live range starts at its first fault, or at the move if it had none; the
                # rules loop judged it from its creation, so a new version is judged from there too
                made = conn.execute("SELECT created_at FROM rules WHERE id = ?",
                                    (str(d["rule_id"]),)).fetchone() if d.get("rule_id") else None
                a = min(live, max(a, made[0])) if made and made[0] is not None else live
            return [(_floor(a, step), now)], True, marks, top
        judged = rows["*"]
        ids = conn.point_ids(uris)
        dirty = conn.execute(f"SELECT 1 FROM dirty_log WHERE id > ? AND id <= ? AND mask = 0 "
                             f"AND p IN ({','.join('?' * len(ids))}) LIMIT 1", (seen, top, *ids.values())).fetchone() if ids else None
        # judged only at grid moments: with no new moment since the last pass, no reading it hasn't seen that
        # could fall at or before the latest one, and no late writes, there is nothing to judge (and the
        # watermarks stay where they are, so what came in meanwhile is read when there is)
        g = math.ceil(now / step) * step - step  # the newest moment a span to now judges (they are before its end)
        if (g < judged and not dirty
                and not any(u not in rows or (m > rows[u] and rows[u] < g) for u, m in marks.items())):
            return [], False, None, top
        new = [rows[u] for u, m in marks.items() if u in rows and m > rows[u]]
        new += [judged for u in marks if u not in rows]  # a point that joined the filter: from the last pass
        a = min([judged, *new])
        spans = [(_floor(a, step), now)]
        if dirty:
            uri_of = {v: k for k, v in ids.items()}
            q = ",".join("?" * len(ids))
            for p, f, t in conn.execute(f"SELECT p, from_ms, coalesce(to_ms, from_ms) FROM dirty_log WHERE id > ? "
                                        f"AND id <= ? AND mask = 0 AND p IN ({q})", (seen, top, *ids.values())).fetchall():
                # what it changes reaches the next reading, then the lookback and the frame's extra hour
                # (alarms PAD) after it; then up to the first reading past that, which judges afresh
                # (silent() carries a reading's usual gap to the next reading), on the grid
                nxt = history.next_after(conn, uri_of[p], int(t))
                far = history.next_after(conn, uri_of[p], int(nxt + (look + PAD_S) * 1000)) if nxt is not None else None
                until = math.ceil(far / 1000 / step) * step + step if far is not None else now
                spans.append((_floor(f / 1000, step), min(until, now)))
        if episodes(d):  # a span starting inside a stored episode judges the episode whole, as one replay does
            spans = [(_episode_start(conn, cid, a0, step, stage), b0) for a0, b0 in spans]
    spans.sort()
    out: list[list[float]] = []
    for x, y in spans:
        if out and x <= out[-1][1]:
            out[-1][1] = max(out[-1][1], y)
        else:
            out.append([x, y])
    return [(x, y) for x, y in out], False, marks, top


EPISODIC = ("hunting_frame(", "short_cycles(")


def episodes(d: dict) -> bool:
    """A rule whose periods are episodes, their edges found from the whole episode's readings (hunting,
    short cycling): a span cutting one would move its edges."""
    return any(x in d["expr"] for x in EPISODIC)


def _episode_start(conn, cid: int, a: float, step: int, stage: int | None = None) -> float:
    """`a`, moved back to the start of any stored period that runs into it (and of any that runs into that)."""
    for _ in range(20):
        if stage is None:
            got = conn.execute("SELECT min(opened_at) FROM alarms WHERE calc_id = ? AND opened_at < ? "
                               "AND coalesce(cleared_at, 1e18) >= ?", (cid, a, a)).fetchone()[0]
        else:
            got = conn.execute("SELECT min(opened_at) FROM calc_stage_periods WHERE calc_id = ? AND version = ? "
                               "AND opened_at < ? AND coalesce(cleared_at, 1e18) >= ?", (cid, stage, a, a)).fetchone()[0]
        if got is None:
            break
        a = _floor(got, step)
    return a


def _not_judged(new: list, old: list, unjudged: list, b: float, is_now: bool) -> list:
    """`new` pieces ([start, end, message]) with the ranges not judged (calc_failed) cut out, and the `old` ones
    ((start, end, message), as stored) kept over them: a step that failed neither opens nor clears anything."""
    if not unjudged:
        return new
    out = []
    for s0, e0, msg in new:
        segs = [(s0, e0)]
        for x, y in unjudged:
            segs = [z for p, q in segs for z in ([(p, q)] if q <= x or p >= y else [(p, x), (y, q)])]
        out += [[p, q, msg] for p, q in segs if q > p]
    for s0, e0, msg in old:
        for x, y in unjudged:
            lo, hi = max(s0, x), (e0 if (e0 == OPEN and y >= b and is_now) else min(e0, y))
            if lo < hi:
                out.append([lo, hi, msg])
    return out


def _replace(app, conn, cid: int, version: int, rule: dict, a: float, b: float, found: list, now: float,
             live: bool, protect: set | None = None, only: set | None = None, unjudged: list | None = None) -> int:
    """Store the periods `found` in [a, b) ([point uri, start, end, message]; end == b: still matching at b)
    in place of what is stored there. Returns the rows written or removed. `protect`: alarm ids left as they
    are (a fault a new version cleared, kept with its reason). `only`: just these points' periods (a group
    rejudged after its parameters changed); the others' are left as they are. `unjudged`: [(from, to)] that
    raised or had nothing to judge: what is stored there stays (_not_judged)."""
    is_now = b >= now
    # the moved rule's own periods stored beside the calc's (by the rules path, before Dec 23) are the calc's
    # here: kept, moved or removed like its own, where a second row at a moment breaks UNIQUE (rule_id,
    # point_uri, opened_at) whichever way it is written (inserted, or one of its own moved onto it)
    stray = "WHERE calc_id IS NULL AND rule_id = ? AND opened_at < ? AND coalesce(cleared_at, 1e18) > ? " \
             "AND rule_id IN (SELECT id FROM rules WHERE calc_id = ?)"
    args = [rule["id"], b, a, cid]
    if only is not None:  # a group judged alone: only its points' rows
        stray += f" AND point_uri IN ({','.join('?' * len(only))})"
        args += sorted(only)
    adopted = {i for (i,) in conn.execute(f"SELECT id FROM alarms {stray}", args)}
    if adopted:
        conn.execute(f"UPDATE alarms SET calc_id = ?, version = ? {stray}", (cid, version, *args))
    old: dict[str, list] = {}
    for row in conn.execute("SELECT id, point_uri, opened_at, cleared_at, message, backfilled FROM alarms "
                            "WHERE calc_id = ? AND opened_at < ? AND coalesce(cleared_at, 1e18) > ?", (cid, b, a)):
        if (protect and row[0] in protect) or (only is not None and row[1] not in only):
            continue
        old.setdefault(row[1], []).append({"id": row[0], "s": row[2], "e": OPEN if row[3] is None else row[3],
                                           "msg": row[4], "bf": row[5]})
    new: dict[str, list] = {}
    for uri, s, e, msg in found:
        if only is None or uri in only:
            new.setdefault(uri, []).append([s, OPEN if (e >= b and is_now) else e, msg])
    changed = 0
    health = rule.get("pack_rule") in calc_quality.HEALTH
    for uri in set(old) | set(new):
        before = changed
        pieces = _not_judged([list(x) for x in new.get(uri, [])], [(r["s"], r["e"], r["msg"]) for r in old.get(uri, [])],
                             unjudged or [], b, is_now)
        for r in old.get(uri, []):
            if r["s"] < a:
                pieces.append([r["s"], min(r["e"], a), r["msg"]])
            if r["e"] > b and not (r["e"] == OPEN and is_now):  # open: judged up to the last pass, not past now
                pieces.append([max(r["s"], b), r["e"], r["msg"]])
        pieces.sort(key=lambda x: x[0])
        merged: list[list] = []
        for p in pieces:
            if merged and p[0] <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], p[1])
            else:
                merged.append(p)
        rows = sorted(old.get(uri, []), key=lambda r: r["s"])
        used: set[int] = set()
        plan = []
        for m in merged:
            mine = [r for r in rows if r["id"] not in used and r["s"] < m[1] and r["e"] > m[0]]
            keep = mine[0] if mine else None
            if keep:
                used.add(keep["id"])
            plan.append((m, keep))
        for r in rows:
            if r["id"] not in used:
                conn.execute("DELETE FROM alarms WHERE id = ?", (r["id"],))
                changed += 1
        for m, keep in plan:
            cleared = None if m[1] == OPEN else m[1]
            if keep and keep["id"] in adopted:  # judged here as the calc's own: written as it would insert it
                bf = 0 if (live or cleared is None) else 1
                # judged again from another start: its inputs' validity is written again (fault_validity)
                conn.execute("UPDATE alarms SET inputs_valid = CASE WHEN opened_at = ? THEN inputs_valid END, "
                             "inputs_why = CASE WHEN opened_at = ? THEN inputs_why END, opened_at = ?, cleared_at = ?, "
                             "version = ?, message = ?, severity = ?, backfilled = ? WHERE id = ?",
                             (m[0], m[0], m[0], cleared, version, m[2] or rule["name"], rule["severity"], bf, keep["id"]))
                changed += 1
            elif keep:
                if (keep["s"], keep["e"]) != (m[0], m[1]):
                    conn.execute("UPDATE alarms SET inputs_valid = CASE WHEN opened_at = ? THEN inputs_valid END, "
                                 "inputs_why = CASE WHEN opened_at = ? THEN inputs_why END, opened_at = ?, "
                                 "cleared_at = ?, version = ? WHERE id = ?", (m[0], m[0], m[0], cleared, version, keep["id"]))
                    changed += 1
            else:
                bf = 0 if (live or cleared is None) else 1
                # the rule's own period at this moment, stored by the rules path after the move (before Dec 23):
                # taken over, where a second row would break UNIQUE (rule_id, point_uri, opened_at)
                theirs = conn.execute("SELECT id FROM alarms WHERE rule_id = ? AND point_uri = ? AND opened_at = ? "
                                      "AND calc_id IS NULL", (rule["id"], uri, m[0])).fetchone()
                if theirs:
                    conn.execute("UPDATE alarms SET message = ?, severity = ?, cleared_at = ?, backfilled = ?, calc_id = ?, "
                                 "version = ? WHERE id = ?", (m[2] or rule["name"], rule["severity"], cleared, bf, cid,
                                                              version, theirs[0]))
                else:
                    conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
                                 "backfilled, calc_id, version) VALUES (?,?,?,?,?,?,?,?,?)",
                                 (rule["id"], uri, m[2] or rule["name"], rule["severity"], m[0], cleared, bf, cid, version))
                changed += 1
        # each period stored (or moved to a new start, which cleared its flag) is judged now, in this transaction,
        # as the rules and controller paths judge theirs: whether its inputs were valid when it began, written once
        fault_validity.stamp(app, conn, "rule_id = ? AND point_uri = ? AND opened_at < ? AND coalesce(cleared_at, "
                             "1e18) > ?", (rule["id"], uri, b, a))
        if health and changed > before:  # a sensor-health period changed: the calcs that mask it recompute
            span = [x for r in rows for x in (r["s"], r["e"])] + [x for m, _k in plan for x in m[:2]]
            calc_quality.mark_mask(conn, uri, min(span), min(max(span), now))
    return changed


def _replace_stage(conn, cid: int, version: int, a: float, b: float, found: list, now: float,
                   unjudged: list | None = None) -> int:
    """_replace for a version judged beside the live one: its periods in calc_stage_periods."""
    is_now = b >= now
    old: dict[str, list] = {}
    for uri, s0, e0, msg in conn.execute("SELECT point_uri, opened_at, cleared_at, message FROM calc_stage_periods "
                                         "WHERE calc_id = ? AND version = ? AND opened_at < ? AND coalesce(cleared_at, 1e18) > ?",
                                         (cid, version, b, a)):
        old.setdefault(uri, []).append((s0, OPEN if e0 is None else e0, msg))
    conn.execute("DELETE FROM calc_stage_periods WHERE calc_id = ? AND version = ? AND opened_at < ? "
                 "AND coalesce(cleared_at, 1e18) > ?", (cid, version, b, a))
    new: dict[str, list] = {}
    for uri, s0, e0, msg in found:
        new.setdefault(uri, []).append([s0, OPEN if (e0 >= b and is_now) else e0, msg])
    n = 0
    for uri in set(old) | set(new):
        pieces = _not_judged([list(x) for x in new.get(uri, [])], old.get(uri, []), unjudged or [], b, is_now)
        for s0, e0, msg in old.get(uri, []):
            if s0 < a:
                pieces.append([s0, min(e0, a), msg])
            if e0 > b and not (e0 == OPEN and is_now):
                pieces.append([max(s0, b), e0, msg])
        pieces.sort(key=lambda x: x[0])
        merged: list[list] = []
        for p in pieces:
            if merged and p[0] <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], p[1])
            else:
                merged.append(p)
        conn.executemany("INSERT INTO calc_stage_periods (calc_id, version, point_uri, opened_at, cleared_at, message) "
                         "VALUES (?, ?, ?, ?, ?, ?)", [(cid, version, uri, m[0], None if m[1] == OPEN else m[1], m[2])
                                                       for m in merged])
        n += len(merged)
    return n


BATCH_SPAN_S = 6 * 3600  # a pass's span up to this (plus the lookback) runs with the others in one worker


def prepare(app, items: list[tuple[int, dict]], now_ms: int | None = None) -> dict:
    """Replay together, in one worker, the frame calcs among `items` whose pass is one short span (a live
    minute's work): {(calc id, start, end): result}, for run() to use. Catch-ups and late spans run alone."""
    from baler.single import alarms, calc_params

    wall = (now_ms or int(time.time() * 1000)) / 1000
    jobs, keys = [], []
    for cid, d in items:
        if d.get("shape") != "periods" or (d.get("form") or "frame") != "frame":
            continue
        now = wall - lag_of(d)
        try:
            spans, first, marks, top = _spans(app, cid, d, points(app, d), now)
        except Exception:  # noqa: BLE001,S112 - run() meets it again, alone, and records it for this calc
            continue
        if marks is None or first or len(spans) != 1 or spans[0][1] - spans[0][0] > BATCH_SPAN_S + int(d.get("lookback_min") or 60) * 60:
            continue
        if calc_params.values(app, cid, d):  # judged in groups by its overrides: alone
            continue
        jobs.append((rule_of(cid, d), spans[0][0], spans[0][1], step_of(d), defaults(d)))
        keys.append((_key(cid, spans[0], marks, d), top))
    if len(jobs) < 2:
        return {}
    from baler.single.calc_engine import call_limit

    # the lane's own limit (the fast lane's, in its pass): a runaway rule in the batch holds the others that long
    return {k: (res, top) for (k, top), res in zip(keys, alarms.replay_many(app, jobs, wall_s=call_limit()[0]))}


def defaults(d: dict) -> dict:
    return {k: p["default"] for k, p in (d.get("params") or {}).items()}


def _groups(d: dict, uris: list[str], pv: dict) -> list[tuple[list[str] | None, dict]]:
    """The calc's points by the parameters they are judged with: [(uris, params)], or [(None, defaults)] when
    none has an override (all judged together, as before overrides existed). A window-form calc judges each
    point on its own and takes the defaults."""
    base = defaults(d)
    if not pv or (d.get("form") or "frame") != "frame":
        return [(None, base)]
    by: dict[str, tuple[list[str], dict]] = {}
    for u in uris:
        p = pv.get(u) or {}
        by.setdefault(calc_params_hash(p), ([], {**base, **p}))[0].append(u)
    return list(by.values())


def calc_params_hash(p: dict) -> str:
    from baler.single.calc_params import hash_of

    return hash_of(p)


def _judge(app, rule: dict, a: float, b: float, step: int, groups: list) -> dict:
    """The rule over [a, b) for each group of its points, joined: replay()'s answer."""
    from baler.single import alarms

    out = {"ok": True, "intervals": [], "not_judged": [], "steps": 0, "errors": 0, "first_error": None}
    for only, params in groups:
        from baler.single.calc_engine import call_limit, over_limit

        res = alarms.replay(app, rule, a, b, step_s=step, only=only, params=params, wall_s=call_limit()[0])
        if not res.get("ok"):
            return {**res, "error": over_limit(res) or res.get("error")}
        out["intervals"] += res["intervals"]
        out["not_judged"] += res.get("not_judged") or []
        out["steps"] += res.get("steps") or 0
        out["errors"] += res.get("errors") or 0
        out["first_error"] = out["first_error"] or res.get("first_error")
    return out


def _key(cid: int, span: tuple, marks: dict, d: dict) -> tuple:
    # what a batch result was judged from: used only if run() finds the same readings, the same logic (not a
    # version accepted in between) and no late write to the calc's own points since (one that came in between
    # makes it stale, and the calc is judged alone)
    return (cid, span[0], span[1], tuple(sorted(marks.items())), d["expr"], d.get("lookback_min"), step_of(d))


def _batched(app, pre: dict | None, cid: int, span: tuple, marks: dict, uris: list[str], d: dict) -> dict | None:
    got = (pre or {}).get(_key(cid, span, marks, d))
    if not got or not got[0].get("ok"):
        return None
    res, top = got
    with app.pool.connection() as conn:
        ids = list(conn.point_ids(uris).values())
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            if conn.execute(f"SELECT 1 FROM dirty_log WHERE id > ? AND mask = 0 AND p IN ({','.join('?' * len(part))}) "
                            "LIMIT 1",
                            (top, *part)).fetchone():
                return None
    return res


def run(app, cid: int, d: dict, now_ms: int | None = None, deadline: float | None = None,
        pre: dict | None = None, stage: int | None = None) -> dict:
    """Bring a periods calc's stored periods up to date (calc_engine.run_calc's shape of answer). `pre`:
    prepare()'s results, used for a span it ran. `stage`: a version judged beside the live one, into
    calc_stage_periods and calc_stage_spans (the alarms are untouched)."""
    from baler import haystack_api as ha
    from baler.single import calc_params

    now = (now_ms or int(time.time() * 1000)) / 1000 - lag_of(d)  # judged as of a lag ago
    rule = rule_of(cid, d)
    step = step_of(d)
    uris = points(app, d)
    pv = calc_params.values(app, cid, d)
    groups = _groups(d, uris, pv)
    hashes = {u: calc_params.hash_of(pv.get(u)) for u in uris}
    if stage is None:  # a point got its first reading or was tagged in or out: what wasn't judged, again
        with app.pool.connection() as conn, conn.transaction():
            if calc_failed.inputs_changed(conn, cid, uris):
                calc_failed.retry(conn, cid, {"*": uris}, "its points changed")
    redone = 0 if stage is not None else _rejudge(app, cid, d, rule, uris, pv, now)
    spans, first, marks, top = _spans(app, cid, d, uris, now, stage)
    if marks is None:  # nothing to judge this pass
        return {"targets": len(uris), "rows": redone, "skipped": [], "errors": [], "behind": False, "catchup": False,
                "idle": not redone}
    with app.pool.connection() as conn:
        version = stage if stage is not None else conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
        judged = _rows(conn, cid, stage)
        st = _rows(conn, cid, stage, "start_ts").get("*")
        if st is not None:
            judged["*start"] = st
    rows, errors, behind = redone, [], False
    edge = judged.get("*", now)
    for i, (a, b) in enumerate(spans):
        if deadline is not None and time.time() > deadline and i:
            behind = True
            break
        res = _batched(app, pre, cid, (a, b), marks, uris, d) if len(spans) == 1 and stage is None else None
        if res is None:  # not batched, stale, or failed in the batch: alone (a group at a time)
            res = _judge(app, rule, a, b, step, groups)
        every = bool(res.get("ok") and res.get("steps") and res.get("errors", 0) >= res["steps"])
        if not res.get("ok") or every:  # nothing judged: nothing stored changes, the span is tried again next pass
            err = (f"every step raised: {res.get('first_error')}" if every else res.get("error")) or "failed"
            errors.append({"target": "*", "error": err})
            with app.pool.connection() as conn, conn.transaction():
                spent = calc_failed.judged(conn, cid, version, stage is not None, "*", a, b)  # this pass's count
                calc_failed.record(conn, cid, version, stage is not None, "*", calc_failed.ERROR, a, b,
                                   res.get("steps") or max(1, math.ceil((b - a) / step)), err, tries=spent)
            break
        found = [[ha.ref_to_uri(p), s, e, msg] for p, s, e, msg in res["intervals"]]
        live = not first and b >= now and a >= _floor(edge, step) - step
        bad = res.get("not_judged") or []
        with app.pool.connection() as conn, conn.transaction():
            spent = calc_failed.judged(conn, cid, version, stage is not None, "*", a, b)
            for kind, x, y, msg, n in bad:
                calc_failed.record(conn, cid, version, stage is not None, "*", kind, x, y, n, msg, tries=spent)
            unjudged = [(x, y) for _k, x, y, _m, _n in bad]
            if stage is None:
                rows += _replace(app, conn, cid, version, rule, a, b, found, now, live, unjudged=unjudged)
            else:
                rows += _replace_stage(conn, cid, stage, a, b, found, now, unjudged=unjudged)
    if not errors and not behind:
        with app.pool.connection() as conn, conn.transaction():
            start = (spans[0][0] if spans else now) if first else judged.get("*start", now)
            marked = [("*", start, now), *[(u, m, m) for u, m in marks.items()]]
            if stage is None:
                _mark(conn, cid, marked, version, hashes)
                conn.execute("UPDATE calcs SET dirty_seen = ? WHERE id = ?", (top, cid))
            else:
                conn.executemany("INSERT OR REPLACE INTO calc_stage_spans (calc_id, version, target, start_ts, end_ts, "
                                 "params_hash) VALUES (?, ?, ?, ?, ?, ?)",
                                 [(cid, stage, t, x, y, hashes.get(t, "")) for t, x, y in marked])
                conn.execute("UPDATE calc_stage SET dirty_seen = ? WHERE calc_id = ? AND version = ?", (top, cid, stage))
    return {"targets": len(uris), "rows": rows, "skipped": [], "errors": errors, "behind": behind,
            "catchup": first or any(b - a > 86400 for a, b in spans)}


def _rejudge(app, cid: int, d: dict, rule: dict, uris: list[str], pv: dict, now: float) -> int:
    """The points whose overrides changed since they were judged: rejudged over everything stored, alone (a
    group at a time), and their periods replaced; the other points' periods are untouched. Rows changed."""
    from baler import haystack_api as ha
    from baler.single import calc_params

    with app.pool.connection() as conn:
        rows = {t: (a, b, h) for t, a, b, h in conn.execute(
            "SELECT target, start_ts, end_ts, params_hash FROM calc_spans WHERE calc_id = ?", (cid,))}
        version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
    if "*" not in rows:
        return 0
    moved = [u for u in uris if u in rows and not calc_params.same(rows[u][2], pv.get(u))]
    if not moved:
        return 0
    step = step_of(d)
    a, b = _floor(rows["*"][0], step), rows["*"][1]
    groups = _groups(d, moved, {u: pv.get(u) or {} for u in moved})
    if groups[0][0] is None:  # a window-form calc: judged with the defaults, its moved points' periods replaced
        groups = [(moved, groups[0][1])]
    n = 0
    for only, params in groups:
        res = _judge(app, rule, a, b, step, [(only, params)])
        if not res.get("ok"):
            return n  # tried again next pass: the hashes are left as they were
        found = [[ha.ref_to_uri(p), s, e, msg] for p, s, e, msg in res["intervals"]]
        with app.pool.connection() as conn, conn.transaction():
            # judged to the live edge b (QA B9): an open fault it no longer finds there is gone, not kept open
            # from b until the next new reading is judged
            n += _replace(app, conn, cid, version, rule, a, b, found, b, False, only=set(only))
            conn.executemany("UPDATE calc_spans SET params_hash = ? WHERE calc_id = ? AND target = ?",
                             [(calc_params.hash_of(pv.get(u)), cid, u) for u in only])
    return n


def says(d: dict) -> str:
    look = int(d.get("lookback_min") or 60)
    return (f"A late reading rejudges the moments from it to its point's next reading and {look} minutes after "
            f"(the rule's lookback), every {int(d.get('step') or 900) // 60} minutes")


def migrate_rule(app, rule: dict, who: str, now: float | None = None) -> int:
    """Move a rule to a periods calc with the same code: its stored alarms become the calc's periods (version
    1), the engine carries on from now, and the rules loop leaves it alone. Returns the calc's id."""
    from baler.single import calcs

    if rule.get("calc_id"):
        return int(rule["calc_id"])
    d, note = _from_rule(rule), f"moved from rule {rule['id']}"
    spec = _pack_spec(rule)
    if spec and spec["lookback_min"] > d["lookback_min"]:  # installed before the pack's lookback was raised
        note += f"; lookback {d['lookback_min']} -> {spec['lookback_min']} min, as the pack has it now"
        d["lookback_min"] = spec["lookback_min"]
    if spec and spec["code"].strip() != d["expr"].strip():  # installed before the pack's code was fixed
        note += "; code as the pack has it now"
        d["expr"] = spec["code"]
    saved = calcs.save(app, {**d, "note": note}, who)
    cid = saved["id"]
    now = now or time.time()
    uris = points(app, calcs.get(app, cid)["definition"])
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE alarms SET calc_id = ?, version = 1 WHERE rule_id = ?", (cid, rule["id"]))
        first = conn.execute("SELECT min(opened_at) FROM alarms WHERE calc_id = ?", (cid,)).fetchone()[0]
        marks = [("*", first if first is not None else now, now)]
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            marks += [(u, min(lt / 1000, now), min(lt / 1000, now)) for u, lt in conn.execute(
                f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(part))}) AND last_ts IS NOT NULL",
                part).fetchall()]
        _mark(conn, cid, marks, 1)
        conn.execute("UPDATE calcs SET dirty_seen = (SELECT coalesce(max(id), 0) FROM dirty_log) WHERE id = ?", (cid,))
        conn.execute("UPDATE rules SET calc_id = ? WHERE id = ?", (cid, rule["id"]))
        conn.execute("UPDATE calcs SET enabled = ? WHERE id = ?", (int(bool(rule.get("enabled", True))), cid))
    return cid


def _pack_spec(rule: dict) -> dict | None:
    """The pack's current spec for a pack rule whose code is still the pack's own, now or before a fix (not
    edited)."""
    from baler.single import rule_packs

    spec = rule_packs.RULES.get(rule.get("pack_rule") or "")
    code = (rule.get("code") or "").strip()
    return spec if spec and code in [spec["code"].strip(), *[w.strip() for w in spec.get("was", [])]] else None


def _from_rule(rule: dict) -> dict:
    # a pack rule keeps the pack's step (shorter where a quick alarm is the point); any other, 15 minutes
    step = int((_pack_spec(rule) or {}).get("step") or 900)
    return {"name": rule["name"], "shape": "periods", "targets": rule["filter"], "expr": rule["code"],
            "form": rule.get("form") or "window", "lookback_min": int(rule.get("lookback_min") or 60), "step": step,
            "severity": rule["severity"], "cost_per_hour": rule.get("cost_per_hour"),
            "description": rule.get("description") or "", "rule_id": rule["id"], "pack_rule": rule.get("pack_rule")}


def save_from_rule(app, rule: dict, who: str, replace: bool = False, override: dict | None = None) -> dict:
    """A moved rule edited through /rules: a new version of its calc (unchanged: none), and on or off with it."""
    from baler.single import calcs

    cid = int(rule["calc_id"])
    out = calcs.save(app, {**_from_rule(rule), "id": cid, "note": "edited as a rule", "replace": replace,
                           **(override or {})}, who)
    on = bool(rule.get("enabled"))
    with app.pool.connection() as conn:
        was = conn.execute("SELECT enabled FROM calcs WHERE id = ?", (cid,)).fetchone()
        conn.execute("UPDATE calcs SET enabled = ? WHERE id = ?", (int(on), cid))
        if was is not None and on and not was[0]:  # switched on again: its old failures don't count (as /switch)
            conn.execute("UPDATE calcs SET failures = 0, last_error = NULL WHERE id = ?", (cid,))
        if was is not None and bool(was[0]) != on:
            calcs.audit_calc(conn, cid, "enabled" if on else "disabled", who, {"through": "its rule"},
                             before={"enabled": bool(was[0])}, after={"enabled": on})
    return out


def stored(app, cid: int) -> list[tuple]:
    """(point uri, start, end or None) of a periods calc, in order."""
    with app.pool.connection() as conn:
        return [tuple(r) for r in conn.execute("SELECT point_uri, opened_at, cleared_at FROM alarms WHERE calc_id = ? "
                                               "ORDER BY point_uri, opened_at", (cid,)).fetchall()]


def check_identical(app, cid: int, start: float, end: float) -> dict:
    """The stored periods in [start, end) against one replay of the rule over the same span: the same (point,
    start, end) to the second, and the same cost. Nothing is changed."""
    from baler import haystack_api as ha
    from baler.single import alarms, calcs

    d = calcs.get(app, cid)["definition"]
    rule = rule_of(cid, d)
    res = alarms.replay(app, rule, start, end, step_s=step_of(d))
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    want = sorted((ha.ref_to_uri(p), float(s), None if e >= end else float(e)) for p, s, e, _m in res["intervals"])
    got = sorted((u, float(s), None if e is None or e >= end else float(e)) for u, s, e in stored(app, cid)
                 if s < end and (e is None or e > start))
    sw, sg = set(want), set(got)  # once: built per element, 91,886 periods took 25 minutes
    diff = [x for x in want if x not in sg] + [x for x in got if x not in sw]
    return {"ok": True, "replay": len(want), "stored": len(got), "same": len(sw & sg),
            "first_difference": min(diff, key=lambda x: (x[1], x[0])) if diff else None,
            "cost_replay": _cost(app, rule, want, start, end), "cost_stored": _cost(app, rule, got, start, end),
            "replay_seconds": res.get("seconds")}


def _cost(app, rule: dict, periods: list, start: float, end: float) -> dict:
    """Hours and cost of periods [(uri, start, end or None)] as fault history prices them (faults.summarize:
    the rule's cost per hour, or its pack's cost model over the period's own energy and tariff)."""
    from baler.single import alarms, faults

    rules = {r["id"]: r for r in alarms.rules(app)}
    rules[rule["id"]] = {**rules.get(rule["id"], {}), **rule}  # the calc's own name and cost, not a stale rule's
    tot = faults.summarize(app, [(rule["id"], u, s, e, 1) for u, s, e in periods], start, end, rules)["totals"]
    return {"hours": tot["hours"], "cost": tot["cost"], "not_costed_hours": tot["hours_not_costed"]}


STRAY_ERROR = "UNIQUE constraint failed: alarms.rule_id"


def strays(app, apply: bool = False) -> dict:
    """Periods a rule's own path stored after the rule moved to a calc (calc_id NULL): before Dec 23 a pack's
    backfill or catch-up did that, replacing the calc's backfill there, and the calc's next judgement of the
    span broke UNIQUE (rule_id, point_uri, opened_at) every pass until it was switched off.

    Counted by rule; with `apply`, in one transaction: each row becomes its calc's (it is the same rule's
    judgement of the same moment), the calc's points over the rows' span are marked written over so its next
    pass judges them again and keeps, moves or removes each as its own, and a calc this switched off (five
    failures, the last this error) is switched back on. Run at start, so a rebuild applies it; nothing to do
    is a no-op. `python -m baler.single repair-periods [--apply]` counts (or applies) by hand."""
    with app.pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            "SELECT r.id, r.name, r.calc_id, count(*), sum(a.backfilled), min(a.opened_at), "
            "max(coalesce(a.cleared_at, a.opened_at)), sum(a.cleared_at IS NULL) FROM alarms a "
            "JOIN rules r ON r.id = a.rule_id WHERE a.calc_id IS NULL AND r.calc_id IS NOT NULL "
            "GROUP BY r.id ORDER BY r.id").fetchall()
        off = conn.execute("SELECT id, name FROM calcs WHERE enabled = 0 AND failures >= 5 AND last_error LIKE ?",
                           (f"%{STRAY_ERROR}%",)).fetchall()
        out = {"rows": sum(r[3] for r in rows), "applied": bool(apply and (rows or off)),
               "rules": [{"rule": r[0], "name": r[1], "calc": r[2], "rows": r[3], "backfilled": r[4] or 0,
                          "open": r[7] or 0, "from": r[5], "to": r[6]} for r in rows],
               "switched_off": [{"calc": c, "name": n} for c, n in off]}
        if not apply:
            return out
        for r in rows:
            rid, cid, lo, hi = r[0], int(r[2]), r[5], r[6]
            version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
            if version is None:  # its calc is gone: the rows stay the rule's, as they were
                continue
            uris = [u for (u,) in conn.execute("SELECT DISTINCT point_uri FROM alarms WHERE rule_id = ? AND "
                                                "calc_id IS NULL", (rid,))]
            conn.execute("UPDATE alarms SET calc_id = ?, version = ? WHERE rule_id = ? AND calc_id IS NULL",
                         (cid, version[0], rid))
            ids = conn.point_ids(uris)
            conn.executemany("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                             [(p, int(lo * 1000), int(hi * 1000) + 1) for p in ids.values()])
        for c, _n in off:
            conn.execute("UPDATE calcs SET enabled = 1, failures = 0, last_error = NULL WHERE id = ?", (c,))
        return out
