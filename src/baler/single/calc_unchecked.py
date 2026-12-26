"""The targets a calc could not check (#404): one row a target, in one table, and one reader.

    calc_unchecked (calc_id, version, target, at, reason), one row for a (calc_id, target)

- `target` is a point or equipment URI the calc applies to, or ``*``: the run failed as a whole, which covers
  every target the calc applies to (one row, not one a target: the reader spreads it over the calc's targets as
  they are when it is read, so a point tagged in while the calc is failing is not checked either).
- `version` is the calc's version that could not check it, `at` when it first could not (epoch seconds; kept
  while it stays unchecked), `reason` the latest error.
- Written by the engine after every run (calc_engine.tick: a run that failed as a whole, a series calc's targets
  that failed) and by a rule judged a point at a time for the points it could not judge (calc_periods.run). A
  target's row goes when a later run checks it; the ``*`` row goes when a run succeeds (last_error is kept as it
  was, beside it). Rows of a calc switched off or gone (it checks nothing: nothing of it is "unchecked") and of a
  version no longer live go at the next pass (sweep).

`unchecked_targets` is the only reader (#403's unit_health reads its rows by position). It lists a target while the
calc's last run could not check it (this table) **or any of the target's time is still not judged** (calc_failed: a
span of the live version that raised, recorded against the target or against every target), with that time, and
says which (its 5th field: the last run could not check it); a target it doesn't list is judged over everything the
calc has reached. It never raises.
"""

from __future__ import annotations

import time

ALL = "*"


def settle(conn, cid: int, version: int, failed: dict[str, str], checked=(), now: float | None = None) -> None:
    """After a run: `failed` ({target or "*": reason}) could not be checked; `checked` (targets; None: every target
    with a row that is not in `failed`, the "*" row apart) were, so their rows go."""
    now = now or time.time()
    if checked is None:
        checked = [t for (t,) in conn.execute("SELECT target FROM calc_unchecked WHERE calc_id = ? AND target != ?",
                                              (cid, ALL)) if t not in failed]
    conn.executemany("DELETE FROM calc_unchecked WHERE calc_id = ? AND target = ?", [(cid, t) for t in checked])
    conn.executemany("INSERT INTO calc_unchecked (calc_id, version, target, at, reason) VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT (calc_id, target) DO UPDATE SET version = excluded.version, reason = excluded.reason",
                     [(cid, version, t, now, str(why)[:1000]) for t, why in failed.items()])


def sweep(conn) -> None:
    """Rows that say nothing any more: of a calc switched off or gone, or of a version that is not the live one."""
    conn.execute("DELETE FROM calc_unchecked WHERE NOT EXISTS (SELECT 1 FROM calcs c WHERE c.id = calc_unchecked.calc_id "
                 "AND c.enabled = 1 AND c.version = calc_unchecked.version)")


def unchecked_targets(app, calc_id: int) -> list[tuple[str, float, str, tuple[tuple[float, float], ...], bool]]:
    """(target URI, at, reason, spans, now) for every target calc `calc_id` has not checked, by target: `at` when it
    first could not (epoch seconds), `reason` the latest error, `spans` the target's time still not judged
    ((from, to) epoch seconds, in order; empty when only the last run failed and no time is recorded for it), `now`
    whether the calc's latest run itself could not check it (its row in this table, or the "*" row: the table
    records exactly that), False when only time of it from earlier runs is still not judged (calc_failed).
    Read by position: target, at, reason, spans, then now (#403 integrate, review HIGH-1).

    Each of the calc's targets when a run failed as a whole or a span of every target is not judged, only the
    targets concerned otherwise; a target no longer among the calc's is left out. [] when all are checked, and
    for a calc that is switched off or gone. Never raises: when the calc's targets can't be read (its filter no
    longer parses) and there is anything to say, the answer is the single entry ("*", at, reason, spans), which
    means every target, the reason saying why they can't be named."""
    from baler.single import calc_failed

    try:
        with app.pool.connection() as conn:
            live = conn.execute("SELECT version, enabled FROM calcs WHERE id = ?", (calc_id,)).fetchone()
            if live is None or not live[1]:
                return []
            rows = {t: [at, why, [], True] for t, at, why in conn.execute(
                "SELECT target, at, reason FROM calc_unchecked WHERE calc_id = ? AND version = ?", (calc_id, live[0]))}
            for t, x, y, why, first in conn.execute(
                    "SELECT target, from_ts, to_ts, error, first_at FROM calc_failed WHERE calc_id = ? AND version = ? "
                    "AND stage = 0 AND kind = ? ORDER BY from_ts", (calc_id, live[0], calc_failed.ERROR)):
                r = rows.setdefault(t, [first, why, [], False])
                r[0] = min(r[0], first)
                r[2].append((x, y))
    except Exception as exc:  # noqa: BLE001 - a reader for pages: what it can't read is said, not raised
        return [(ALL, time.time(), (f"every target: what this calc has not checked can't be read "
                                   f"({type(exc).__name__}: {exc})"), (), True)]
    if not rows:
        return []
    whole = rows.pop(ALL, None)
    try:
        from baler.single import calc_engine, calcs

        d = calcs.get(app, calc_id)["definition"]
        names = set(calc_engine.inputs_of(app, calc_id, d).get(ALL) or ()) if d["shape"] == "periods" else \
            set(calc_engine.inputs_of(app, calc_id, d))
    except Exception as exc:  # noqa: BLE001 - the filter no longer parses, or the calc can't be bound
        at, why, spans, _cur = whole or min(rows.values(), key=lambda r: r[0])
        return [(ALL, float(at), f"every target: the calc's targets can't be read ({type(exc).__name__}: {exc}); {why}",
                 tuple(spans), True)]
    out = {t: r for t, r in rows.items() if t in names}
    if whole is not None:
        for t in names:
            r = out.setdefault(t, [whole[0], whole[1], [], whole[3]])
            r[0] = min(r[0], whole[0])
            r[2] = sorted({*r[2], *whole[2]})
            r[3] = r[3] or whole[3]
    return sorted((t, float(at), str(why), tuple(spans), bool(cur)) for t, (at, why, spans, cur) in out.items())
