"""Steps a calc could not judge (QA A2): failure is a state, not a count in a log.

- A step that raised an exception is recorded against the calc, its version, the target and the time it covers
  (kind ``error``), with the message and how many steps. A step that had nothing to judge (no reading of any of
  its points in its window, or a point read by name that has no reading yet) is recorded the same way as kind
  ``absent``: expected while a point is new or its data is masked, so it is shown, but it never makes the calc
  degraded or failed.
- What such a step covers is **not judged**: a periods calc keeps what it had stored there (an open fault stays
  open, a closed one stays as it was), and a series calc keeps its old values. Never "clear".
- A later pass that judges the same time without trouble removes the record; a record of an older version stops
  counting when another is accepted.
- A span not judged is tried again (retry) when its cause is likely gone: a parameter of the calc changed, one of
  its points got its first reading or its points changed (a re-tag), or a person asked (judge again). Each span is
  tried at most MAX_TRIES times that way; past that it stays as recorded until the calc changes.
  A new version judges everything anew anyway.
- The calc's ``health``: ``failed`` (its last run failed, or it was switched off for failing), ``degraded`` (it runs,
  but some of its time is not judged because a step raised) or ``ok``, with the message and the count.
- A version computed beside the live one (stage 1) carries its own records: its diff lists them, and it can't be
  accepted while it has any unless the accept says ``override: true`` with a reason.
"""

from __future__ import annotations

import time

ERROR, ABSENT = "error", "absent"
MAX_TRIES = 3


def record(conn, cid: int, version: int, stage: bool, target: str, kind: str, a: float, b: float, steps: int,
           error: str, now: float | None = None, tries: int = 0) -> None:
    """[a, b) (seconds) of `target` was not judged. Joined to a record of the same kind it touches. `tries`: the
    retries already spent on this time (judged() returns them), so a span that keeps failing stops being retried."""
    now = now or time.time()
    st = 1 if stage else 0
    row = conn.execute("SELECT id, from_ts, to_ts FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = ? "
                       "AND target = ? AND kind = ? AND from_ts <= ? AND to_ts >= ? ORDER BY from_ts LIMIT 1",
                       (cid, version, st, target, kind, b, a)).fetchone()
    if row:
        conn.execute("UPDATE calc_failed SET from_ts = min(from_ts, ?), to_ts = max(to_ts, ?), steps = steps + ?, "
                     "error = ?, last_at = ?, tries = max(tries, ?) WHERE id = ?",
                     (a, b, steps, str(error)[:1000], now, tries, row[0]))
    else:
        conn.execute("INSERT INTO calc_failed (calc_id, version, stage, target, kind, from_ts, to_ts, steps, error, "
                     "first_at, last_at, tries) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (cid, version, st, target, kind, a, b, steps, str(error)[:1000], now, now, tries))


def judged(conn, cid: int, version: int, stage: bool, target: str | None, a: float, b: float,
           kind: str | None = None, targets: set | None = None) -> int:
    """[a, b) of `target` (None: every target, or with `targets`, each of those) was judged without trouble: the
    records inside it go (of `kind` only, if given), and the ones that reach past it are cut to what is left.
    Returns the most retries spent on any of them (for record())."""
    st = 1 if stage else 0
    q = "SELECT id, from_ts, to_ts, tries, target FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = ? " \
        "AND from_ts < ? AND to_ts > ?"
    args: list = [cid, version, st, b, a]
    if target is not None:
        q += " AND target = ?"
        args.append(target)
    if kind is not None:
        q += " AND kind = ?"
        args.append(kind)
    spent = 0
    for rid, x, y, tries, t in conn.execute(q, args).fetchall():
        if targets is not None and t not in targets:
            continue
        spent = max(spent, tries)
        if x >= a and y <= b:
            conn.execute("DELETE FROM calc_failed WHERE id = ?", (rid,))
        elif x < a and y > b:  # judged in its middle: the part after becomes its own record
            conn.execute("INSERT INTO calc_failed (calc_id, version, stage, target, kind, from_ts, to_ts, steps, error, "
                         "first_at, last_at) SELECT calc_id, version, stage, target, kind, ?, to_ts, steps, error, "
                         "first_at, last_at FROM calc_failed WHERE id = ?", (b, rid))
            conn.execute("UPDATE calc_failed SET to_ts = ? WHERE id = ?", (a, rid))
        elif x < a:
            conn.execute("UPDATE calc_failed SET to_ts = ? WHERE id = ?", (a, rid))
        else:
            conn.execute("UPDATE calc_failed SET from_ts = ? WHERE id = ?", (b, rid))
    return spent


def spans(conn, cid: int, version: int, stage: bool, a: float | None = None, b: float | None = None,
          kind: str | None = None) -> list[dict]:
    q = ("SELECT id, target, kind, from_ts, to_ts, steps, error, first_at, last_at, tries FROM calc_failed "
         "WHERE calc_id = ? AND version = ? AND stage = ?")
    args: list = [cid, version, 1 if stage else 0]
    if a is not None:
        q += " AND to_ts > ?"
        args.append(a)
    if b is not None:
        q += " AND from_ts < ?"
        args.append(b)
    if kind:
        q += " AND kind = ?"
        args.append(kind)
    return [{"id": i, "target": t, "kind": k, "from": x, "to": y, "steps": n, "error": e, "first_at": f, "last_at": la,
             "tries": tr, "retries_left": max(0, MAX_TRIES - tr)}
            for i, t, k, x, y, n, e, f, la, tr in conn.execute(q + " ORDER BY from_ts", args).fetchall()]


def summary(conn, cid: int, version: int, stage: bool) -> dict:
    """{"errors": steps that raised, "absent": steps with nothing to judge, "spans", "message": the latest error}"""
    rows = conn.execute("SELECT kind, sum(steps), count(*) FROM calc_failed WHERE calc_id = ? AND version = ? "
                        "AND stage = ? GROUP BY kind", (cid, version, 1 if stage else 0)).fetchall()
    n = {k: (s, c) for k, s, c in rows}
    msg = conn.execute("SELECT error FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = ? AND kind = ? "
                       "ORDER BY last_at DESC LIMIT 1", (cid, version, 1 if stage else 0, ERROR)).fetchone()
    return {"errors": int(n.get(ERROR, (0, 0))[0] or 0), "error_spans": n.get(ERROR, (0, 0))[1],
            "absent": int(n.get(ABSENT, (0, 0))[0] or 0), "absent_spans": n.get(ABSENT, (0, 0))[1],
            "message": msg[0] if msg else None}


def health(conn, cid: int) -> dict:
    """failed, degraded or ok, with the message and the count (module docstring)."""
    row = conn.execute("SELECT version, enabled, failures, last_error FROM calcs WHERE id = ?", (cid,)).fetchone()
    if row is None:
        return {"state": "ok"}
    version, enabled, failures, last_error = row
    last = conn.execute("SELECT ok, error, started_at FROM calc_runs WHERE calc_id = ? ORDER BY id DESC LIMIT 1",
                        (cid,)).fetchone()
    s = summary(conn, cid, version, False)
    out = {"failures_in_a_row": failures, "not_judged_steps": s["errors"], "not_judged_spans": s["error_spans"],
           "no_data_steps": s["absent"], "spans": spans(conn, cid, version, False, kind=ERROR)[:20]}
    if (not enabled and last_error) or (last and not last[0] and failures):
        return {"state": "failed", "message": last_error or (last[1] if last else None),
                "says": ("switched off after failing: " if not enabled else f"failed {failures} time(s) in a row: ")
                + str(last_error or (last[1] if last else "")), **out}
    if s["errors"]:
        return {"state": "degraded", "message": s["message"],
                "says": f"{s['errors']} step(s) not judged ({s['error_spans']} span(s)): {s['message']}", **out}
    return {"state": "ok", "message": None,
            "says": "ok" + (f"; {s['absent']} step(s) had no data to judge" if s["absent"] else ""), **out}


def retry(conn, cid: int, inputs: dict[str, list[str]], why: str, span_id: int | None = None) -> dict:
    """Judge again the live version's spans not judged (one, with `span_id`): each is marked as written over on
    the calc's points (`inputs`: {target: point uris}, "*" for every target), so the next pass judges it as it
    would a late write. A span already tried MAX_TRIES times this way is left. {"retried", "left", "why"}."""
    version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
    if version is None:
        return {"retried": 0, "left": 0, "why": why}
    q = "SELECT id, target, from_ts, to_ts, tries FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = 0"
    args: list = [cid, version[0]]
    if span_id is not None:
        q += " AND id = ?"
        args.append(span_id)
    retried = left = 0
    for rid, target, x, y, tries in conn.execute(q, args).fetchall():
        uris = inputs.get(target) or ([target] if target in (inputs.get("*") or ()) else inputs.get("*")) or []
        if tries >= MAX_TRIES or not uris:
            left += 1
            continue
        ids = conn.point_ids(uris)
        conn.executemany("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                         [(p, int(x * 1000), int(y * 1000)) for p in ids.values()])
        conn.execute("UPDATE calc_failed SET tries = tries + 1 WHERE id = ?", (rid,))
        retried += 1
    return {"retried": retried, "left": left, "why": why}


def inputs_changed(conn, cid: int, uris: list[str]) -> bool:
    """True once when the calc's points, or which of them have readings, differ from the last pass's (a point
    got its first reading, or was tagged in or out) while the calc has spans not judged."""
    import hashlib

    if conn.execute("SELECT 1 FROM calc_failed WHERE calc_id = ? AND stage = 0 LIMIT 1", (cid,)).fetchone() is None:
        conn.execute("UPDATE calcs SET inputs_sig = NULL WHERE id = ? AND inputs_sig IS NOT NULL", (cid,))
        return False
    have = set()
    for i in range(0, len(uris), 500):
        part = uris[i:i + 500]
        have |= {u for (u,) in conn.execute(f"SELECT uri FROM points WHERE first_ts IS NOT NULL AND uri IN "
                                            f"({','.join('?' * len(part))})", part)}
    sig = hashlib.sha1("\n".join(f"{u} {int(u in have)}" for u in sorted(set(uris))).encode()).hexdigest()
    old = conn.execute("SELECT inputs_sig FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
    if old == sig:
        return False
    conn.execute("UPDATE calcs SET inputs_sig = ? WHERE id = ?", (sig, cid))
    return old is not None


def open_counts(conn, cids: list[int] | None = None) -> dict[int, dict]:
    """{calc id: {"spans", "steps", "message"}}: the live version's spans not judged (kind error), for lists."""
    q = ("SELECT f.calc_id, count(*), sum(f.steps), max(f.error) FROM calc_failed f JOIN calcs c ON c.id = f.calc_id "
         "AND c.version = f.version WHERE f.stage = 0 AND f.kind = 'error' GROUP BY f.calc_id")
    out = {c: {"spans": n, "steps": int(st or 0), "message": m} for c, n, st, m in conn.execute(q).fetchall()}
    return out if cids is None else {c: v for c, v in out.items() if c in set(cids)}
