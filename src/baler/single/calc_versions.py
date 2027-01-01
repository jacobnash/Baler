"""Calculations step 3: versions (todo/calculations-design.md, B).

Saving a change to a calc that has stored outputs makes a **pending** version. The engine computes it beside the
live one, into staging (calc_engine.stage_uri points for series and KPIs, calc_stage_periods for periods), over the
range the live outputs hold, and keeps it current while it waits. Until someone accepts it the live values stay as
they are.

- `progress`: how much of the range is computed, and how long the rest should take, from the calc's own runs.
- `diff`: what accepting would change: per target for a series (samples moved beyond the output's precision,
  median and largest change, old against new for the target that moved most), per site for a KPI (old and new per
  day, and the totals), and for periods the faults added, removed and changed, in hours and cost, per site.
- `accept`: the staged values replace the live ones target by target, each in one transaction (a reader never sees
  a series half switched), and the version becomes current. What it replaced is kept (`kept`, BALER_CALC_KEEP_DAYS,
  default 7), so a rollback within that is a swap. An open fault the new version no longer finds is cleared, with
  the reason.
- `reject`: the staging is dropped.
- `rollback`: an earlier version becomes current again: a swap while its values are kept, else it is computed again
  as a pending version that is accepted as soon as it is ready.
- A pending version left more than BALER_CALC_PENDING_DAYS (default 14) is dropped: "expired, not applied".
"""

from __future__ import annotations

import json
import math
import os
import statistics
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from baler.single import calc_quality, calcs

PENDING_DAYS = float(os.environ.get("BALER_CALC_PENDING_DAYS", "14"))
KEEP_DAYS = float(os.environ.get("BALER_CALC_KEEP_DAYS", "7"))
MAX_STAGE_FAILURES = 5


class VersionError(ValueError):
    pass


_LOCKS: dict[int, threading.RLock] = {}
_GUARD = threading.Lock()


@contextmanager
def lock(cid: int):
    """One calc at a time: its engine runs (live and staged) and its accept, reject and rollback."""
    with _GUARD:
        lk = _LOCKS.setdefault(cid, threading.RLock())
    with lk:
        yield


@contextmanager
def stage_lock(cid: int):
    """A calc's staging runs. Held by staging alone and, after the calc's own lock, by accept, reject and
    rollback: a live run never waits on a staged one, which may be a runaway on its way to its limit."""
    with _GUARD:
        lk = _LOCKS.setdefault(-cid - 1, threading.RLock())  # negative keys: never a calc id
    with lk:
        yield


def _locked(f):
    def g(app, cid, *a, **k):
        with lock(cid), stage_lock(cid):
            return f(app, cid, *a, **k)
    g.__name__, g.__doc__ = f.__name__, f.__doc__
    return g


# ------------------------------------------------------------------ opening and dropping staging

def open_pending(conn, cid: int, version: int, note: str | None = None, auto_accept: bool = False,
                 who: str | None = None) -> None:
    """A saved version that waits to be accepted: staged from the next pass. A newer one replaces an older one."""
    for (old,) in conn.execute("SELECT version FROM calc_stage WHERE calc_id = ? AND kind = 'pending' "
                               "AND state IN ('staging', 'ready')", (cid,)).fetchall():
        _drop(conn, cid, old)
        _end(conn, cid, old, "replaced", f"replaced by version {version} before it was accepted", who=who)
    top = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]
    conn.execute("INSERT OR REPLACE INTO calc_stage (calc_id, version, kind, state, created_at, auto_accept, dirty_seen, note) "
                 "VALUES (?, ?, 'pending', 'staging', ?, ?, ?, ?)", (cid, version, time.time(), int(auto_accept), top, note))


def _drop(conn, cid: int, version: int) -> None:
    """A version's staged values go: its staging points (and their samples), periods and watermarks."""
    pre = f"urn:calcstage:{cid}/{version}/"
    got = dict(conn.execute("SELECT uri, id FROM points WHERE uri >= ? AND uri < ?", (pre, pre + "￿")).fetchall())
    from baler.single import history

    history.drop_staged(conn, got)  # their samples, through the one writer of stored readings
    ids = list(got.values())
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        q = ",".join("?" * len(part))
        conn.execute(f"DELETE FROM dirty_log WHERE p IN ({q})", part)
        conn.execute(f"DELETE FROM points WHERE id IN ({q})", part)
    calc_quality.drop_prefix(conn, pre)
    conn.execute("DELETE FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, version))
    conn.execute("DELETE FROM calc_stage_periods WHERE calc_id = ? AND version = ?", (cid, version))
    conn.execute("DELETE FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = 1", (cid, version))


def _end(conn, cid: int, version: int, state: str, why: str | None = None, who: str | None = None) -> None:
    """A staging ends. Replaced, failed or expired: a row in the calc's audit trail (QA4: these had none;
    a reject is audited by its route, with its reason)."""
    if state in ("replaced", "failed", "expired"):
        from baler.single.calcs import audit_calc

        audit_calc(conn, cid, state, who or "the engine", None, version=version, before={"state": "pending"},
                   after={"state": state}, reason=(why or "")[:500] or None)
    conn.execute("UPDATE calc_stage SET state = ?, ended_at = ?, error = coalesce(?, error) WHERE calc_id = ? "
                 "AND version = ?", (state, time.time(), why, cid, version))
    if state in ("rejected", "expired", "replaced", "failed"):
        conn.execute("UPDATE calc_versions SET state = ? WHERE calc_id = ? AND version = ? AND state = 'pending'",
                     (state, cid, version))


def stage_again(conn, cid: int, why: str, targets: list[str], point: str, only: tuple = ()) -> None:
    """What every version staged beside the live one holds for `targets` was staged into `point`, which no longer
    stands (found to hold a mixed history, or computed from one, calcs.mixed: each of those targets now writes a
    point of its own). For those targets alone (the calc's others keep what they staged, which is sound): a pending
    version stages them again from the start, and is not ready (so never accepted) until it has, so it is never
    accepted from a stage that holds part of their days; the values kept for a rollback go for them (a rollback
    then recomputes them, as for any version whose values were not kept). `only`: those versions alone (the staged
    ones that read the point). Audited. In the caller's transaction."""
    from baler.single.calcs import audit_calc

    ts = sorted(set(targets))
    for v, kind, state in conn.execute("SELECT version, kind, state FROM calc_stage WHERE calc_id = ? "
                                       "AND state IN ('staging', 'ready', 'kept')", (cid,)).fetchall():
        if only and v not in only:
            continue
        _drop_point(conn, cid, v, point)
        conn.execute("DELETE FROM calc_stage_spans WHERE calc_id = ? AND version = ? AND target IN "
                     f"({','.join('?' * len(ts))})", (cid, v, *ts))
        conn.execute("DELETE FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = 1 AND target IN "
                     f"({','.join('?' * len(ts))})", (cid, v, *ts))
        if kind == "kept":
            left = conn.execute("SELECT 1 FROM calc_stage_spans WHERE calc_id = ? AND version = ? LIMIT 1",
                                (cid, v)).fetchone()
            if not left:
                _drop(conn, cid, v)
                _end(conn, cid, v, "dropped", why)
        else:
            conn.execute("UPDATE calc_stage SET state = 'staging', ready_at = NULL, error = NULL, seconds = 0 "
                         "WHERE calc_id = ? AND version = ?", (cid, v))
        audit_calc(conn, cid, "staged again" if kind != "kept" else "kept values dropped", "the engine",
                   {"targets": ts}, version=v, before={"state": state},
                   after={"state": "staging" if kind != "kept" else state}, reason=why[:500])


def _drop_point(conn, cid: int, version: int, out: str) -> None:
    """One output's staged values for a version (its staging point and its samples, watermarks and coverage)."""
    from baler.single import history
    from baler.single.calc_engine import stage_uri

    u = stage_uri(cid, version, out)
    got = dict(conn.execute("SELECT uri, id FROM points WHERE uri = ?", (u,)).fetchall())
    history.drop_staged(conn, got)
    for pid in got.values():
        conn.execute("DELETE FROM dirty_log WHERE p = ?", (pid,))
        conn.execute("DELETE FROM points WHERE id = ?", (pid,))
    conn.execute("DELETE FROM calc_quality WHERE uri = ?", (u,))


def drop_all(conn, cid: int) -> None:
    """Everything staged for a calc (it is being deleted)."""
    for (v,) in conn.execute("SELECT version FROM calc_stage WHERE calc_id = ?", (cid,)).fetchall():
        _drop(conn, cid, v)
    conn.execute("DELETE FROM calc_stage WHERE calc_id = ?", (cid,))
    conn.execute("DELETE FROM calc_accepting WHERE calc_id = ?", (cid,))


def _definition(conn, cid: int, version: int) -> dict:
    row = conn.execute("SELECT definition FROM calc_versions WHERE calc_id = ? AND version = ?", (cid, version)).fetchone()
    if not row:
        raise VersionError(f"calc {cid} has no version {version}")
    return json.loads(row[0])


def stage_row(app, cid: int, version: int) -> dict | None:
    cols = ("kind", "state", "created_at", "ready_at", "ended_at", "error", "auto_accept", "seconds", "note")
    with app.pool.connection() as conn:
        r = conn.execute(f"SELECT {', '.join(cols)} FROM calc_stage WHERE calc_id = ? AND version = ?",
                         (cid, version)).fetchone()
    return dict(zip(cols, r)) if r else None


# ------------------------------------------------------------------ the pass

_RUNNING: dict[tuple, list] = {}  # (id(app), calc, version) -> wall times its staging runs in flight started

def stage_tick(app, now_ms: int | None = None, deadline: float | None = None, only: int | None = None) -> list[dict]:
    """Bring each pending version's staging up to date (a pass of the slow lane); expire what waited too long and
    drop kept values past their days. A version staged to the live edge is ready; one asked to (a rollback that
    had to recompute) is accepted then."""
    from baler.single.calc_engine import run_calc

    wall = time.time()  # created_at is wall time; now_ms is the engine's clock (a test or bench may set it)
    out = []
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT calc_id, version, kind, state, created_at, auto_accept, error FROM calc_stage "
                            "WHERE state IN ('staging', 'ready', 'kept') ORDER BY created_at").fetchall()
    for cid, v, kind, state, created, auto, err in rows:
        if only is not None and cid != only:
            continue
        if kind == "kept":
            if wall - created > KEEP_DAYS * 86400:
                with app.pool.connection() as conn, conn.transaction():
                    _drop(conn, cid, v)
                    _end(conn, cid, v, "dropped", f"kept {KEEP_DAYS:g} days")
            continue
        if wall - created > PENDING_DAYS * 86400:
            with app.pool.connection() as conn:
                held = (accepting(conn, cid) or (None,))[0] == v
            if held:  # a stopped accept that waited too long: undone, never left holding the calc
                try:
                    with lock(cid), stage_lock(cid):
                        undo(app, cid, "the engine", f"expired: version {v} pending more than {PENDING_DAYS:g} days")
                except Exception as exc:  # noqa: BLE001 - still held: tried again next pass; the other calcs go on
                    out.append({"id": cid, "version": v, "state": "held", "error": f"{type(exc).__name__}: {exc}"})
                    continue
            with app.pool.connection() as conn, conn.transaction():
                _drop(conn, cid, v)
                _end(conn, cid, v, "expired", f"expired, not applied: pending more than {PENDING_DAYS:g} days")
            out.append({"id": cid, "version": v, "state": "expired"})
            continue
        if deadline is not None and time.time() > deadline:
            break
        with app.pool.connection() as conn:
            d = _definition(conn, cid, v)
        t0 = time.time()
        key = (id(app), cid, v)  # QA A3: a run writes its share only when it ends; progress says it runs
        _RUNNING.setdefault(key, []).append(t0)  # two runs of one version can overlap (the thread and a tick)
        try:
            r = run_calc(app, cid, d, now_ms, deadline, stage=v)
            errs = "; ".join(f"{e['target']}: {e['error']}" if isinstance(e, dict) else str(e) for e in r["errors"])
        except Exception as exc:  # noqa: BLE001 - recorded on the version, the live calc carries on
            r, errs = {"behind": False, "catchup": False, "errors": [str(exc)]}, f"{type(exc).__name__}: {exc}"
        finally:
            runs = _RUNNING.get(key, [])
            if t0 in runs:
                runs.remove(t0)
            if not runs:
                _RUNNING.pop(key, None)
        secs = time.time() - t0
        from baler.single.calc_engine import OVER_LIMIT

        with stage_lock(cid), app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE calc_stage SET seconds = seconds + ? WHERE calc_id = ? AND version = ?", (secs, cid, v))
            if errs and conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = ?",
                                     (cid, v)).fetchone()[0] not in ("staging", "ready"):
                pass  # accepted, rejected or replaced while it ran: what it ran into no longer matters
            elif errs:
                head = (err or "").split(" ", 1)[0]
                n = 1 + (int(head) if head.isdigit() else 0)  # "3 failures: ..." as the last one recorded
                if n >= MAX_STAGE_FAILURES or OVER_LIMIT in errs:  # its staging goes; the version stays, failed, with why
                    # (a limit hit at once: it would only hit it again)
                    _drop(conn, cid, v)
                    _end(conn, cid, v, "failed", f"{n} failures: {errs}")
                    state = "failed"
                else:
                    conn.execute("UPDATE calc_stage SET error = ? WHERE calc_id = ? AND version = ?",
                                 (f"{n} failures: {errs}", cid, v))
            elif not r["behind"] and (not r["catchup"] or _at_live_edge(conn, cid, v, secs)) and state == "staging":
                conn.execute("UPDATE calc_stage SET state = 'ready', ready_at = ?, error = NULL WHERE calc_id = ? "
                             "AND version = ? AND state = 'staging'", (wall, cid, v))
                state = "ready"
            elif err:  # a pass without errors: the count of failures in a row starts again
                conn.execute("UPDATE calc_stage SET error = NULL WHERE calc_id = ? AND version = ?", (cid, v))
        if state == "ready" and _upgrade(app, cid, v):
            # a library upgrade (calc_library.upgrade: an install of an earlier template, never edited): its history
            # computed again, it is accepted as the upgrade, audited. One with steps not judged waits for a person
            try:
                accept(app, cid, v, calcs.LIBRARY_UPGRADER, reason="the library's template changed",
                       _via="library upgrade accepted")
                state = "accepted"
            except VersionError as exc:
                errs = str(exc)
        out.append({"id": cid, "version": v, "state": state, "seconds": round(secs, 3), "error": errs or None})
        del auto  # never accepted here otherwise: a version stored to accept itself (before QA step 3) waits for a
    return out    # person


def _at_live_edge(conn, cid: int, v: int, secs: float) -> bool:
    """Staged as far as the live outputs reach, each target both have, on a pass after its first: a calc whose
    every pass recomputes more than a day (a daily KPI that pairs a register's rise with the reading before it:
    yesterday and today) is "catching up" each pass, yet ready once its staging ends where the live values do.
    Its first pass is never the one (as before, a catch-up is confirmed by the pass after it)."""
    done = conn.execute("SELECT seconds FROM calc_stage WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()
    if not done or (done[0] or 0) - secs <= 0:
        return False
    live, staged = _live_spans(conn, cid), _stage_spans(conn, cid, v)
    both = set(live) & set(staged)
    return bool(both) and all(staged[t][1] >= live[t][1] for t in both)


def _upgrade(app, cid: int, v: int) -> bool:
    with app.pool.connection() as conn:
        row = conn.execute("SELECT saved_by FROM calc_versions WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()
    return bool(row) and row[0] == calcs.LIBRARY_UPGRADER


# ------------------------------------------------------------------ progress

def _live_spans(conn, cid: int) -> dict:
    return {t: (a, b) for t, a, b in conn.execute("SELECT target, start_ts, end_ts FROM calc_spans WHERE calc_id = ?", (cid,))}


def _live_hashes(conn, cid: int) -> dict:
    return dict(conn.execute("SELECT target, params_hash FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())


def _stage_hashes(conn, cid: int, v: int) -> dict:
    return dict(conn.execute("SELECT target, params_hash FROM calc_stage_spans WHERE calc_id = ? AND version = ?",
                             (cid, v)).fetchall())


def _stage_spans(conn, cid: int, v: int) -> dict:
    return {t: (a, b) for t, a, b in conn.execute(
        "SELECT target, start_ts, end_ts FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, v))}


def progress(app, cid: int, v: int) -> dict:
    """How much of the live range version `v` has computed, and the time left, estimated from what it has taken so
    far (or, before it has done anything, from the calc's last catch-up)."""
    st = stage_row(app, cid, v)
    if not st:
        raise VersionError(f"version {v} has nothing staged")
    with app.pool.connection() as conn:
        live, staged = _live_spans(conn, cid), _stage_spans(conn, cid, v)
        shape = conn.execute("SELECT shape FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
        last_catchup = conn.execute("SELECT seconds FROM calc_runs WHERE calc_id = ? AND catchup = 1 ORDER BY id DESC "
                                    "LIMIT 1", (cid,)).fetchone()
    keys = ["*"] if shape == "periods" else [t for t in live if t != "*"]
    total = sum(max(0.0, live[t][1] - live[t][0]) for t in keys if t in live)
    done = 0.0
    for t in keys:
        if t in live and t in staged:
            a, b = live[t]
            done += max(0.0, min(staged[t][1], b) - max(staged[t][0], a))
    frac = 1.0 if st["state"] in ("ready", "kept") else (min(1.0, done / total) if total else 0.0)
    starts = list(_RUNNING.get((id(app), cid, v)) or [])
    running = max(0.0, time.time() - min(starts)) if starts and st["state"] == "staging" else None
    ran = st["seconds"] or 0.0  # the runs that ended: what `frac` reflects
    spent = ran + (running or 0.0)
    guess = False  # from the last catch-up, not from this version's own runs
    if frac >= 1.0:
        left = 0.0
    elif frac > 0 and ran:  # the rate from the runs that ended; the one in flight has used some of what is left
        left = ran / frac * (1 - frac) - (running or 0.0)
    elif last_catchup:
        left, guess = last_catchup[0] - (running or 0.0), True
    else:
        left = None
    past, over = False, None
    if left is not None and left <= 0 and frac < 1.0:  # already longer than the estimate: no number, not a wrong one
        left, past, over = None, True, (_dur(last_catchup[0]) if guess else None)
    whole = sum(1 for t in keys if t in staged and t in live and staged[t][1] >= live[t][1] - 3600)
    says = f"{round(frac * 100)} % computed"
    if shape != "periods":
        says += f" ({whole} of {len([t for t in keys if t in live])} targets to the live edge)"
    if st["state"] == "ready":
        says = "ready: computed over the whole range, kept current until it is accepted or rejected"
    elif st["state"] not in ("staging", "kept"):  # ended: failed, replaced, rejected, expired, dropped
        says, left = st["state"] + (f": {st['error']}" if st["error"] else ""), None
    else:
        if running is not None:  # QA A3: a run writes what it computed when it ends; until then 0 % is not stuck
            says += f", running for {_dur(running)} (its share shows when the run ends)"
        if left is not None:
            says += f", about {_dur(left)} left" + (" (from its last catch-up)" if guess else "")
        elif past:
            says += f", longer than its last catch-up ({over})" if over else ", longer than estimated"
    return {"state": st["state"], "fraction": round(frac, 4), "done_s": done, "total_s": total,
            "seconds": round(spent, 2), "left_s": None if left is None else round(left, 1), "says": says,
            "running_s": None if running is None else round(running, 1), "error": st["error"]}


def _dur(s: float) -> str:
    if s < 90:
        return f"{max(1, round(s))} s"
    if s < 5400:
        return f"{round(s / 60)} minutes"
    return f"{s / 3600:.1f} hours"


# ------------------------------------------------------------------ the diff

def diff(app, cid: int, v: int, chart_points: int = 500) -> dict:
    """What accepting version `v` would change against the live values (the values kept for an old version, for
    a rollback)."""
    with app.pool.connection() as conn:
        cur = conn.execute("SELECT version, shape FROM calcs WHERE id = ?", (cid,)).fetchone()
        if not cur:
            raise VersionError(f"no calc {cid}")
        d_new, d_old = _definition(conn, cid, v), _definition(conn, cid, cur[0])
        staged = _stage_spans(conn, cid, v)
    if not staged:
        raise VersionError(f"version {v} has nothing computed yet")
    bad = not_judged(app, cid, v)
    if d_new["shape"] == "periods":
        return {"shape": "periods", "version": v, "from_version": cur[0], "not_judged": bad,
                **_diff_periods(app, cid, v, d_new, d_old, staged)}
    return {"shape": d_new["shape"], "version": v, "from_version": cur[0], "not_judged": bad,
            **_diff_series(app, cid, v, d_new, d_old, staged, chart_points)}


def code_text(d: dict) -> str:
    """A version's definition as lines of text, one a setting (a name's inputs and parameters one a line each), its
    code last: two versions are compared line by line."""
    out = []
    for k in sorted(d):
        if k == "expr":
            continue
        v = d[k]
        if isinstance(v, dict) and v:
            out += [f"{k}.{n}: {json.dumps(v[n], sort_keys=True, default=str, ensure_ascii=False)}" for n in sorted(v)]
        else:
            out.append(f"{k}: {json.dumps(v, sort_keys=True, default=str, ensure_ascii=False)}")
    return "\n".join(out + ["expr:"] + str(d.get("expr") or "").splitlines()) + "\n"


def version_code(app, cid: int, v: int, against: int | None = None) -> dict:
    """What version `v` says, as text, and (with `against`) the lines that differ from that version's: "-" a line
    only in `against`, "+" a line only in `v`. Any version that was ever saved, live or not."""
    import difflib

    with app.pool.connection() as conn:
        d = _definition(conn, cid, v)
        other = _definition(conn, cid, against) if against is not None else None
        st = conn.execute("SELECT state, saved_by, saved_at, note FROM calc_versions WHERE calc_id = ? AND version = ?",
                          (cid, v)).fetchone()
    out = {"version": v, "state": st[0], "saved_by": st[1], "saved_at": st[2], "note": st[3], "text": code_text(d),
           "against": against}
    if other is not None:
        a, b = code_text(other).splitlines(), out["text"].splitlines()
        out["diff"] = [x for x in difflib.unified_diff(a, b, lineterm="", n=2) if not x.startswith(("---", "+++"))]
        out["same"] = a == b
    return out


def not_judged(app, cid: int, v: int) -> dict:
    """What version `v`'s staging could not judge (calc_failed): steps that raised and steps with no data, with
    the spans, and what an accept needs because of them."""
    from baler.single import calc_failed

    with app.pool.connection() as conn:
        s = calc_failed.summary(conn, cid, v, True)
        spans = calc_failed.spans(conn, cid, v, True)
    says = "every step judged"
    if s["errors"]:
        says = (f"{s['errors']} step(s) raised and were not judged ({s['error_spans']} span(s)): {s['message']}. "
                "Accepting it keeps what is stored over those spans; it needs override: true and a reason")
    elif s["absent"]:
        says = f"{s['absent']} step(s) had no data to judge (expected while a point is new or masked)"
    return {**s, "spans": spans[:200], "says": says}


def _iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t is not None else None


def _tol(d: dict) -> float:
    p = d.get("precision")
    return 0.5 * 10.0 ** -int(p) if p is not None else 1e-9


def _diff_series(app, cid: int, v: int, d: dict, d_old: dict, staged: dict, chart_points: int) -> dict:
    from baler.single import history
    from baler.single.calc_engine import _site_tz, stage_uri

    tol = _tol(d)
    with app.pool.connection() as conn:
        live = _live_spans(conn, cid)
    outs = {r["target"]: r for r in calcs.bind(app, d_old, cid)["bound"]}
    outs.update({r["target"]: r for r in calcs.bind(app, d, cid)["bound"]})
    rows, worst, kpi_days = [], None, []
    for t, (a, b) in sorted(staged.items()):
        out = outs.get(t, {}).get("output")
        if out is None:
            continue
        with app.pool.connection() as conn:
            ot, ov = history.read_arrays(conn, out, int(a * 1000), int(b * 1000))
            nt, nv = history.read_arrays(conn, stage_uri(cid, v, out), int(a * 1000), int(b * 1000))
        old = dict(zip((int(x) for x in ot), (float(x) for x in ov)))
        new = dict(zip((int(x) for x in nt), (float(x) for x in nv)))
        moved = [abs(new[k] - old[k]) for k in new.keys() & old.keys() if abs(new[k] - old[k]) > tol]
        only_old, only_new = len(old.keys() - new.keys()), len(new.keys() - old.keys())
        changed = len(moved) + only_old + only_new
        row = {"target": t, "dis": outs.get(t, {}).get("dis", t), "old": len(old), "new": len(new), "changed": changed,
               "moved": len(moved), "only_old": only_old, "only_new": only_new,
               "median_change": statistics.median(moved) if moved else 0.0, "largest_change": max(moved) if moved else 0.0,
               "not_live": t not in live}
        rows.append(row)
        if changed and (worst is None or changed > worst[0]["changed"]):
            worst = (row, old, new)
        if d["shape"] == "kpi":
            for k in sorted(old.keys() | new.keys()):
                if k not in old or k not in new or abs(new[k] - old[k]) > tol:
                    kpi_days.append({"target": t, "dis": row["dis"], "day_ms": k, "day_utc": _iso(k / 1000),
                                     "old": old.get(k), "new": new.get(k)})
    gone = [t for t in live if t != "*" and t not in staged]
    shown = calcs._dis_of(app, sorted(set(gone) | {r["target"] for r in rows if r["not_live"]}))
    res = {"targets_added": [{"target": r["target"], "dis": r["dis"]} for r in rows if r["not_live"]],
           "targets_dropped_dis": [{"target": t, "dis": shown.get(t) or t} for t in gone],
           "targets": len(rows), "targets_changed": sum(1 for r in rows if r["changed"]),
           "samples_changed": sum(r["changed"] for r in rows), "tolerance": tol, "rows": rows,
           "targets_dropped": gone}
    if worst:
        r, old, new = worst
        keys = sorted(old.keys() | new.keys())
        k = max(1, math.ceil(len(keys) / chart_points))
        pick = keys[::k]
        res["chart"] = {"target": r["target"], "dis": r["dis"], "tz": _site_tz(app, r["target"]), "t": pick, "first_utc": _iso(pick[0] / 1000),
                        "last_utc": _iso(pick[-1] / 1000), "old": [old.get(x) for x in pick],
                        "new": [new.get(x) for x in pick]}
    if d["shape"] == "kpi":
        res["days"] = kpi_days[:500]
        res["days_changed"] = len(kpi_days)
        res["totals"] = {"old": sum(x["old"] or 0 for x in kpi_days), "new": sum(x["new"] or 0 for x in kpi_days)}
    return res


def _live_periods(conn, cid: int, a: float, b: float) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT point_uri, opened_at, cleared_at FROM alarms WHERE calc_id = ? AND opened_at < ? "
        "AND coalesce(cleared_at, 1e18) > ? ORDER BY point_uri, opened_at", (cid, b, a))]


def _staged_periods(conn, cid: int, v: int) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT point_uri, opened_at, cleared_at FROM calc_stage_periods WHERE calc_id = ? AND version = ? "
        "ORDER BY point_uri, opened_at", (cid, v))]


def _diff_periods(app, cid: int, v: int, d_new: dict, d_old: dict, staged: dict) -> dict:
    from baler.single import faults
    from baler.single.calc_periods import rule_of

    a, b = staged["*"]
    with app.pool.connection() as conn:
        old, new = _live_periods(conn, cid, a, b), _staged_periods(conn, cid, v)
    so, sn = set(old), set(new)
    by_old: dict[str, list] = {}
    for p in old:
        by_old.setdefault(p[0], []).append(p)
    by_new: dict[str, list] = {}
    for p in new:
        by_new.setdefault(p[0], []).append(p)

    def hits(p, others):
        return [q for q in others.get(p[0], []) if q[1] < (q[2] or 1e18) and p[1] < (q[2] or 1e18) and q[1] < (p[2] or 1e18)]
    added = [p for p in new if p not in so and not hits(p, by_old)]
    removed = [p for p in old if p not in sn and not hits(p, by_new)]
    changed = [p for p in new if p not in so and hits(p, by_old)]
    rule_new, rule_old = rule_of(cid, d_new), rule_of(cid, d_old)
    end = b

    def money(rule, periods):
        s = faults.summarize(app, [(rule["id"], u, s0, e0, 1) for u, s0, e0 in periods], a, end, {rule["id"]: rule})
        return {x["site"]: x for x in s["by_site"]}, s["totals"]
    o_site, o_tot = money(rule_old, old)
    n_site, n_tot = money(rule_new, new)
    sites = []
    for site in sorted(set(o_site) | set(n_site), key=str):
        o, n = o_site.get(site, {}), n_site.get(site, {})
        sites.append({"site": site, "site_dis": (n or o).get("site_dis"),
                      "hours_old": o.get("hours", 0.0), "hours_new": n.get("hours", 0.0),
                      "cost_old": o.get("cost"), "cost_new": n.get("cost"),
                      "currency": (n or o).get("currency")})

    from baler import haystack_api as ha  # point_id: the point as /faults names it
    from baler.single import fault_cost

    pricer = fault_cost.Pricer(app)  # one for the whole diff: its equips, points and tariffs read once
    names = calcs._dis_of(app, sorted({p[0] for p in old + new}))  # the units' names: a list of ids says nothing

    def one(rule, u, s0, e0):
        """A period with its own hours and cost (QA A7): as the fault page costs it, alone."""
        e1 = e0 if e0 is not None else end
        r = (faults.summarize(app, [(rule["id"], u, s0, e1, 1)], s0, e1, {rule["id"]: rule},
                              pricer=pricer)["rows"] or [{}])[0]
        return {"point": u, "dis": names.get(u) or u, "point_id": ha.uri_to_ref(u), "start": s0, "end": e0, "start_utc": _iso(s0), "end_utc": _iso(e0) if e0 else None,
                "open": e0 is None, "hours": r.get("hours", round((e1 - s0) / 3600, 3)), "cost": r.get("cost"),
                "currency": r.get("currency"), "cost_basis": r.get("cost_basis")}

    def show(ps, rule, was=None):
        out = []
        for u, s0, e0 in ps[:200]:
            row = one(rule, u, s0, e0)
            if was is not None:  # a changed period: the old one(s) it takes the place of, beside it (the first 20)
                olds = hits((u, s0, e0), was)
                row["old"] = [one(rule_old, *q) for q in olds[:20]]
                row["old_count"] = len(olds)
            out.append(row)
        return out
    replaced = [p for p in old if p not in sn and hits(p, by_new)]
    return {"start": a, "end": b, "start_utc": _iso(a), "end_utc": _iso(b),
            "same": len(so & sn), "added": len(added), "removed": len(removed),
            "changed": len(changed), "replaced": len(replaced),
            # the counts add up (QA A7): every old period is the same, removed or replaced by a changed one,
            # every new one the same, added or changed
            "count_old": len(old), "count_new": len(new),
            "adds_up": (f"old {len(old)} = {len(so & sn)} same + {len(removed)} removed + {len(replaced)} replaced; "
                        f"new {len(new)} = {len(so & sn)} same + {len(added)} added + {len(changed)} changed"),
            "added_periods": show(added, rule_new), "removed_periods": show(removed, rule_old),
            "changed_periods": show(changed, rule_new, by_old), "sites": sites,
            "totals": {"hours_old": o_tot["hours"], "hours_new": n_tot["hours"], "cost_old": o_tot["cost"],
                       "cost_new": n_tot["cost"], "currency": n_tot["currency"] or o_tot["currency"]}}


# ------------------------------------------------------------------ accept, reject, rollback

def noted_first(app) -> None:
    """Every mixed point noted and committed (calcs.mixed) before staged or kept values are looked at: noting one
    throws away what was staged into it (stage_again), so a swap that read the stage first would apply what was
    just thrown away. If another writer holds the database past the usual wait: refused, try again; never read on
    without it."""
    try:
        calcs.mixed(app, wait="long")
    except calcs.Busy as exc:
        raise VersionError(str(exc)) from None


def _same_stage(conn, cid: int, v: int, state: str, staged: dict, t: str | None = None) -> None:
    """Inside a swap's own transaction: the stage (and, for one target `t`, that target's span) is as it was read.
    A noting since (calcs.mixed) may have thrown some of it away and staged it again: if so, this is refused."""
    now = conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()
    spans = _stage_spans(conn, cid, v)
    same = (spans.get(t) == staged.get(t)) if t is not None else spans == staged
    if not now or now[0] != state or not same:
        raise VersionError(f"version {v}'s staged values changed while it was being applied (a point it was staged "
                           "into was found to hold a mixed history, and its days are staged again)")


def accepting(conn, cid: int) -> tuple[int, int] | None:
    """(version, the version it replaces) of an accept that stopped part way (calc_accepting): its targets are
    partly swapped. The live calc is not run until it is accepted again, which finishes it."""
    got = conn.execute("SELECT version, replaced FROM calc_accepting WHERE calc_id = ?", (cid,)).fetchone()
    return (got[0], got[1]) if got else None


def held_says(v: int) -> str:
    """What a stopped accept of version `v` leaves a person to do: its two ways out."""
    return (f"version {v}'s accept stopped part way (some of its targets are swapped): accept version {v} again to "
            "finish it, or reject it to undo the part that was swapped")


def undo(app, cid: int, who: str, why: str) -> int:
    """A stopped accept (calc_accepting) undone: each target it swapped is put back from the values the accept
    kept for a rollback, its span the old version's again, one transaction a target like the swap (a target put
    back says so in its span, so an undo that stops is resumed by undoing again, and the hold stays until every
    target is back). Then the hold goes, the engine computes the old version again, and it is audited. The
    caller holds the calc's lock. Returns how many targets were put back."""
    from baler.single import history
    from baler.single.calc_engine import output_unit, stage_uri

    with app.pool.connection() as conn:
        part = accepting(conn, cid)
        if not part:
            return 0
        v, cur = part
        swapped = {t: (a, b) for t, a, b, ver in conn.execute(
            "SELECT target, start_ts, end_ts, version FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall() if ver == v}
        kept = {t: (a, b, h) for t, a, b, h in conn.execute(
            "SELECT target, start_ts, end_ts, params_hash FROM calc_stage_spans WHERE calc_id = ? AND version = ?",
            (cid, cur)).fetchall()}
        d_cur, d_new = _definition(conn, cid, cur), _definition(conn, cid, v)
    from baler import record_edit

    rows, old_ts = {}, set()
    for d in (d_new, d_cur):  # the old version's unit where it binds the target
        try:
            got = calcs.bind(app, d, cid)["bound"]
        except calcs.CalcError:
            continue
        rows.update({r["target"]: (r, d) for r in got})
        if d is d_cur:
            old_ts = {r["target"] for r in got}
    n, gone = 0, []
    for t, (a, b) in sorted(swapped.items()):
        out = calcs.output_of(app, cid, t)
        row, d = rows.get(t, (None, d_cur))
        unit = output_unit(d, row)[0] if row is not None else None
        k = kept.get(t)
        lo, hi = int(min(a, k[0] if k else a) * 1000), int(max(b, k[1] if k else b) * 1000)
        with app.pool.connection() as conn, conn.transaction():
            now = conn.execute("SELECT version FROM calc_spans WHERE calc_id = ? AND target = ?", (cid, t)).fetchone()
            if not now or now[0] != v:  # put back already (an undo resumed)
                continue
            ot, ov = history.read_arrays(conn, stage_uri(cid, cur, out), lo, hi)
            with history.writer("machine", f"calc {cid}"):  # the calc's own output, put back as the calc's
                history.replace_point_range(conn, out, lo, hi, ot, ov, unit)
            calc_quality.copy(conn, stage_uri(cid, cur, out), out, lo, hi)
            conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (cid, t))
            if not k and t not in old_ts and not len(history.read_arrays(conn, out)[0]):
                gone.append(out)  # only the new version had it: its record goes too, as for a refused swap
            if k:  # the old version's span again; a target it never had has none (computed from the start)
                conn.execute("INSERT INTO calc_spans (calc_id, target, start_ts, end_ts, version, params_hash) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (cid, t, k[0], k[1], cur, k[2] or ""))
            n += 1
    for out in gone:  # the graph: outside the database's transactions, as the swap makes it
        if record_edit.exists(app.store, out):
            record_edit.delete_record(app.store, out)
        app.__dict__.get("_calc_outputs", {}).pop(out, None)
    with app.pool.connection() as conn, conn.transaction():
        left = [t for t, ver in conn.execute("SELECT target, version FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall()
                if ver == v]
        if left:
            raise VersionError(f"the accept of version {v} could not be undone for {len(left)} target(s): undo it again")
        _drop(conn, cid, cur)  # what the accept kept for a rollback: back in place, so not kept twice
        conn.execute("DELETE FROM calc_accepting WHERE calc_id = ?", (cid,))
        conn.execute("UPDATE calcs SET wake = wake + 1 WHERE id = ?", (cid,))
        calcs.audit_calc(conn, cid, "accept-undone", who, {"targets": sorted(swapped), "put_back": n}, version=v,
                         before={"version": cur, "swapped": sorted(swapped)}, after={"version": cur},
                         reason=(why or "")[:500] or None)
    return n


@_locked
def accept(app, cid: int, v: int, who: str, override: bool = False, reason: str | None = None,
           _via: str | None = None) -> dict:
    """Version `v`'s staged values become the live ones, target by target, one transaction each (as long as one
    target's swap, so writers wait no longer than that); it becomes current and the version it replaced is kept
    for a rollback. A pending version with steps that raised is accepted only with `override` and a `reason`
    (audited).

    Each target's transaction first reads the stage again, and that target's span: one changed since it was read
    (a mixed point noted meanwhile, calcs.mixed, staged it again) is refused there, and the accept stops. The
    targets already swapped stay swapped and their spans say so (calc_spans: the new version's); the rest keep
    the live values and spans. Until it is accepted again (when the stage is ready again) the calc is not run live
    (calc_accepting): its targets are of two versions. Accepting it again swaps what is left, never a target twice,
    and never replaces the kept values of one swapped already."""
    noted_first(app)
    st = stage_row(app, cid, v)
    if not st or st["state"] not in ("ready", "kept"):
        raise VersionError(f"version {v} isn't ready to accept" + (f" ({st['state']})" if st else ""))
    bad = not_judged(app, cid, v) if st["state"] == "ready" else {"errors": 0}
    if bad["errors"] and not (override and str(reason or "").strip()):
        raise VersionError(f"version {v} has {bad['errors']} step(s) that raised and were not judged "
                           f"({bad['message']}): accept it with override: true and a reason, or fix it")
    with app.pool.connection() as conn:
        cur = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
        d_new = _definition(conn, cid, v)
        staged = _stage_spans(conn, cid, v)
        part = accepting(conn, cid)
    if v == cur:
        raise VersionError(f"version {v} is already current")
    if part and part[0] != v:
        raise VersionError(held_says(part[0]))
    t0 = time.time()
    if d_new["shape"] == "periods":
        from baler.single import calc_periods

        rule = calc_periods.rule_of(cid, d_new)
        with app.pool.connection() as conn, conn.transaction():
            _same_stage(conn, cid, v, st["state"], staged)
            n = _swap_periods(app, conn, cid, cur, v, d_new, rule, staged)
            _accepted(conn, cid, v, cur, d_new, who, n, bad, reason, _via)
    else:
        n = _swap_series(app, cid, cur, v, d_new, st["state"], staged)
        try:
            with app.pool.connection() as conn, conn.transaction():
                _same_stage(conn, cid, v, st["state"], staged)
                _accepted(conn, cid, v, cur, d_new, who, n, bad, reason, _via)
        except VersionError as exc:
            raise VersionError(f"{exc}: its targets are swapped and stay so; the calc is not run until version {v} is "
                               "accepted again (when it is ready) or rejected (which undoes the part that was swapped)"
                               ) from None
    return {"id": cid, "version": v, "state": "current", "replaced": cur, "changed": n, "seconds": round(time.time() - t0, 3)}


def _accepted(conn, cid: int, v: int, cur: int, d_new: dict, who: str, n: int, bad: dict, reason, via) -> None:
    """The bookkeeping of an accept, every target swapped: in its last transaction."""
    seen = conn.execute("SELECT dirty_seen FROM calc_stage WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()[0]
    conn.execute("UPDATE calc_versions SET state = 'superseded' WHERE calc_id = ? AND state = 'current'", (cid,))
    conn.execute("UPDATE calc_versions SET state = 'current' WHERE calc_id = ? AND version = ?", (cid, v))
    # its records of steps not judged become the live calc's (stage 0), as its values did
    conn.execute("DELETE FROM calc_failed WHERE calc_id = ? AND version = ? AND stage = 0", (cid, v))
    conn.execute("UPDATE calc_failed SET stage = 0 WHERE calc_id = ? AND version = ? AND stage = 1", (cid, v))
    # the earlier of the two: late writes the live run read but staging hadn't are read again, by this version
    conn.execute("UPDATE calcs SET version = ?, name = ?, shape = ?, dirty_seen = min(dirty_seen, ?), "
                 "wake = wake + 1 WHERE id = ?", (v, d_new["name"], d_new["shape"], seen, cid))
    # the values just replaced are kept (the most recent superseded version's only); the accepted ones are live
    for (old,) in conn.execute("SELECT version FROM calc_stage WHERE calc_id = ? AND kind = 'kept' AND version != ?",
                               (cid, cur)).fetchall():
        _drop(conn, cid, old)
        _end(conn, cid, old, "dropped", "a newer version's values are kept instead")
    conn.execute("INSERT OR REPLACE INTO calc_stage (calc_id, version, kind, state, created_at, note) "
                 "VALUES (?, ?, 'kept', 'kept', ?, ?)", (cid, cur, time.time(), f"replaced by version {v}"))
    _drop(conn, cid, v)
    conn.execute("DELETE FROM calc_accepting WHERE calc_id = ?", (cid,))
    if d_new["shape"] == "periods":  # what it read is unknown until it is judged live (M2: fails toward recompute)
        from baler.single import calc_periods

        calc_periods.forget_reads(conn, cid)
        calc_periods.forget_reads(conn, cid, v)
    conn.execute("UPDATE calc_stage SET state = 'accepted', ended_at = ?, note = trim(coalesce(note, '') || ?) "
                 "WHERE calc_id = ? AND version = ?", (time.time(), f" accepted by {who}", cid, v))
    detail = {"changed": n}
    if bad["errors"]:
        detail.update(not_judged_steps=bad["errors"], error=bad["message"])
    calcs.audit_calc(conn, cid, via or ("accept-override" if bad["errors"] else "accept"), who, detail,
                     version=v, before={"version": cur}, after={"version": v}, reason=reason)


def _swap_series(app, cid: int, cur: int, v: int, d_new: dict, state: str, staged: dict) -> int:
    """Each staged target the new version binds, swapped in its own transaction (as on main): that target's
    stage checked first (_same_stage), its output record made only then (a refused swap leaves none new), its
    live values kept for a rollback (unless an earlier, stopped accept kept them already), the staged ones made
    live, its span the new version's. A target an earlier stopped accept swapped is not swapped again.
    The samples changed."""
    from baler import record_edit
    from baler.single import history
    from baler.single.calc_engine import _site_tz, ensure_output, output_unit, stage_uri

    with app.pool.connection() as conn:
        live, live_h, hashes = _live_spans(conn, cid), _live_hashes(conn, cid), _stage_hashes(conn, cid, v)
        swapped = {t for t, ver in conn.execute("SELECT target, version FROM calc_spans WHERE calc_id = ?", (cid,))
                   if ver == v}
    bound = {r["target"]: r for r in calcs.bind(app, d_new, cid)["bound"] if not r["problems"]}
    changed, total = 0, sum(1 for t in staged if t in bound)
    done = sum(1 for t in staged if t in bound and t in swapped and live.get(t) == staged[t])
    for t, (a, b) in sorted(staged.items()):
        row = bound.get(t)
        if row is None or (t in swapped and live.get(t) == (a, b)):
            continue
        unit, _problem = output_unit(d_new, row)
        lo = int(min(a, live.get(t, (a, b))[0]) * 1000)
        hi = int(max(b, live.get(t, (a, b))[1]) * 1000)
        new = None
        try:
            with app.pool.connection() as conn:  # read first: a refused target's record is never made
                _same_stage(conn, cid, v, state, staged, t)
            new = None if record_edit.exists(app.store, row["output"]) else row["output"]
            out = ensure_output(app, cid, d_new, row, unit, _site_tz(app, t, row))  # the graph: outside the lock
            with app.pool.connection() as conn, conn.transaction():
                _same_stage(conn, cid, v, state, staged, t)  # and again, in the target's own transaction
                conn.execute("INSERT OR IGNORE INTO calc_accepting (calc_id, version, replaced, started_at) "
                             "VALUES (?, ?, ?, ?)", (cid, v, cur, time.time()))
                kept = conn.execute("SELECT 1 FROM calc_stage_spans WHERE calc_id = ? AND version = ? AND target = ?",
                                    (cid, cur, t)).fetchone()
                if not kept:  # what is live now is kept for a rollback (once: a retry's live is already this one's)
                    ot, ov = history.read_arrays(conn, out, lo, hi)
                    history.replace_point_range(conn, stage_uri(cid, cur, out), lo, hi, ot, ov, unit)
                    calc_quality.copy(conn, out, stage_uri(cid, cur, out), lo, hi)  # its coverage goes with them
                    if t in live:
                        conn.execute("INSERT INTO calc_stage_spans (calc_id, version, target, start_ts, end_ts, "
                                     "params_hash) VALUES (?, ?, ?, ?, ?, ?)", (cid, cur, t, *live[t], live_h.get(t) or ""))
                nt, nv = history.read_arrays(conn, stage_uri(cid, v, out), lo, hi)
                changed += history.replace_point_range(conn, out, lo, hi, nt, nv, unit)
                calc_quality.copy(conn, stage_uri(cid, v, out), out, lo, hi)
                conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (cid, t))
                # the overrides staging computed with: if they changed since, the target is recomputed
                conn.execute("INSERT INTO calc_spans (calc_id, target, start_ts, end_ts, version, params_hash) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (cid, t, a, b, v, hashes.get(t, "")))
            done += 1
        except VersionError as exc:
            if new and record_edit.exists(app.store, new):  # made for a refused swap: not left behind
                record_edit.delete_record(app.store, new)
                app.__dict__.get("_calc_outputs", {}).pop(new, None)
            raise VersionError(f"{exc}: {done} of {total} targets are swapped and stay so; the calc is not run "
                               f"until version {v} is accepted again, when it is ready (the rest are swapped then, "
                               "none twice), or rejected (which undoes the part that was swapped)" if done
                               else f"{exc}: nothing was changed; try again when it is ready") from None
    with app.pool.connection() as conn, conn.transaction():
        for t in live:  # a target the new version doesn't have: its output keeps its history, and stops
            if t not in staged:
                conn.execute("INSERT OR REPLACE INTO calc_stage_spans (calc_id, version, target, start_ts, end_ts) "
                             "VALUES (?, ?, ?, ?, ?)", (cid, cur, t, *live[t]))
                conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (cid, t))
    return changed


def _swap_periods(app, conn, cid: int, cur: int, v: int, d_new: dict, rule, staged: dict) -> int:
    from baler.single import calc_periods

    live, live_h, hashes = _live_spans(conn, cid), _live_hashes(conn, cid), _stage_hashes(conn, cid, v)
    a, b = staged["*"]
    la, lb = live.get("*", (a, b))
    lo, hi = min(a, la), max(b, lb)
    # in the accept's transaction
    new = _staged_periods(conn, cid, v)
    old = conn.execute("SELECT point_uri, opened_at, cleared_at, message FROM alarms WHERE calc_id = ? "
                       "AND opened_at < ? AND coalesce(cleared_at, 1e18) > ?", (cid, hi, lo)).fetchall()
    # kept for a rollback: the periods as they are now, and where they were judged to
    conn.execute("DELETE FROM calc_stage_periods WHERE calc_id = ? AND version = ?", (cid, cur))
    conn.executemany("INSERT INTO calc_stage_periods (calc_id, version, point_uri, opened_at, cleared_at, message) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [(cid, cur, *r) for r in old])
    conn.execute("DELETE FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, cur))
    conn.executemany("INSERT INTO calc_stage_spans (calc_id, version, target, start_ts, end_ts, params_hash) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [(cid, cur, t, x, y, live_h.get(t) or "") for t, (x, y) in live.items()])
    # an open fault the new version no longer finds: cleared where it was judged to, with the reason
    open_new = {u for u, _s, e in new if e is None}
    protect = set()
    for aid, u in conn.execute("SELECT id, point_uri FROM alarms WHERE calc_id = ? AND cleared_at IS NULL",
                               (cid,)).fetchall():
        if u not in open_new:
            conn.execute("UPDATE alarms SET cleared_at = ?, message = coalesce(message, '') || ? WHERE id = ?",
                         (hi, f" (cleared: rule changed, version {v})", aid))
            protect.add(aid)
    found = [[u, s0, e0 if e0 is not None else hi, None] for u, s0, e0 in new]
    n = calc_periods._replace(app, conn, cid, v, rule, lo, hi, found, hi, False, protect=protect)
    conn.execute("DELETE FROM calc_spans WHERE calc_id = ?", (cid,))
    conn.executemany("INSERT INTO calc_spans (calc_id, target, start_ts, end_ts, version, params_hash) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [(cid, t, x, y, v, hashes.get(t, ""))
                                                  for t, (x, y) in staged.items()])
    return n + len(protect)


@_locked
def reject(app, cid: int, v: int, who: str, reason: str | None = None) -> dict:
    """A pending version dropped. One whose accept stopped part way (calc_accepting) is undone first: its swapped
    targets put back (undo), the old version computing again."""
    st = stage_row(app, cid, v)
    with app.pool.connection() as conn:
        held = (accepting(conn, cid) or (None,))[0] == v
    if held:
        undo(app, cid, who, f"rejected: {reason}" if reason else "rejected")
    if not st or st["kind"] != "pending" or st["state"] not in ("staging", "ready", "failed"):
        if held:  # its stage already ended some other way: the undo was the whole of it
            return {"id": cid, "version": v, "state": st["state"] if st else "rejected", "undone": True}
        raise VersionError(f"version {v} isn't pending")
    with app.pool.connection() as conn, conn.transaction():
        _drop(conn, cid, v)
        _end(conn, cid, v, "rejected", f"rejected by {who}")
        cur = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
        calcs.audit_calc(conn, cid, "reject", who, None, version=v, before={"version": cur, "pending": v},
                         after={"version": cur}, reason=reason)
        _declined(conn, cid, v, who, "rejected", reason)
    return {"id": cid, "version": v, "state": "rejected", **({"undone": True} if held else {})}


def _declined(conn, cid: int, v: int, who: str, how: str, reason: str | None) -> None:
    """A person rejected a library upgrade (version `v`), or rolled back from it: "library upgrade declined",
    with who, for that template version (its "to"). calc_library.upgrade never offers that version again; a later
    template version may be (review 6 of 3e44df3)."""
    row = conn.execute("SELECT saved_by FROM calc_versions WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()
    if not row or row[0] != calcs.LIBRARY_UPGRADER:
        return
    up = conn.execute("SELECT detail FROM calc_audit WHERE calc_id = ? AND version = ? AND action = ? "
                      "ORDER BY id DESC LIMIT 1", (cid, v, calcs.LIBRARY_UPGRADER)).fetchone()
    detail = json.loads(up[0]) if up and up[0] else {}
    calcs.audit_calc(conn, cid, "library upgrade declined", who,
                     {"key": detail.get("key"), "from": detail.get("from"), "to": detail.get("to"), "how": how},
                     version=v, reason=reason)


@_locked
def rollback(app, cid: int, v: int, who: str, reason: str | None = None, replace: bool = False) -> dict:
    """Version `v`, one that was current before, current again: a swap while its values are kept (a person
    accepted those values once, and asks for them back), else computed again as a new pending version with its
    definition, which a person accepts like any other. Only a version that was once accepted can be rolled
    back to: a rejected, failed, expired or replaced one never was (QA step 3: rolling back to a rejected
    version made it live with nobody accepting it). Whether its values are kept is read only once every mixed
    point is noted (noted_first): noting one drops the kept values staged into it."""
    noted_first(app)
    with app.pool.connection() as conn:
        part = accepting(conn, cid)
    if part:  # its targets are of two versions: finished or undone first, never rolled back from the middle
        raise VersionError(held_says(part[0]))
    with app.pool.connection() as conn:
        cur = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
        if not cur:
            raise VersionError(f"no calc {cid}")
        if v == cur[0]:
            raise VersionError(f"version {v} is current")
        d = _definition(conn, cid, v)
        was = conn.execute("SELECT state FROM calc_versions WHERE calc_id = ? AND version = ?", (cid, v)).fetchone()[0]
    if was != "superseded":
        raise VersionError(f"version {v} was never accepted (it is {was}): only a version that was current can be "
                           "rolled back to. To try its definition, save it again and review it as a new version")
    with app.pool.connection() as conn, conn.transaction():  # back from a library upgrade: declined, by who
        _declined(conn, cid, cur[0], who, f"rolled back to version {v}", reason)
    st = stage_row(app, cid, v)
    if st and st["kind"] == "kept" and st["state"] == "kept":
        out = accept(app, cid, v, who, reason=reason, _via="rollback")
        return {**out, "how": "swapped: its values were kept"}
    from baler.single.calcs import save

    req = {**d, "id": cid, "note": f"rollback to version {v} by {who}", "replace": replace}
    if d.get("shape") == "periods":
        for k in ("targets", "expr"):
            req[k] = d[k]
    saved = save(app, req, who, _rollback_of=v)
    calcs.audit_calc_now(app, cid, "rollback", who, {"how": "recomputed as a new pending version"},
                         version=saved["version"], before={"version": cur[0]}, after={"version": v, "as": saved["version"]},
                         reason=reason)
    return {"id": cid, "version": saved["version"], "state": saved["state"],
            "how": f"recomputing version {v} as version {saved['version']}: accept it when it is ready"}


# ------------------------------------------------------------------ what staging holds

def storage(app, cid: int | None = None) -> dict:
    """Bytes and samples staging holds (per calc and version): pending versions and kept ones."""
    out: dict = {}
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT p.uri, coalesce(sum(length(c.b)), 0), coalesce(sum(c.n), 0) FROM points p "
                            "LEFT JOIN chunks c ON c.p = p.id WHERE p.uri >= 'urn:calcstage:' AND p.uri < 'urn:calcstage;' "
                            "GROUP BY p.uri").fetchall()
        hot = dict(conn.execute("SELECT p.uri, count(*) FROM points p JOIN hot h ON h.p = p.id WHERE p.uri >= "
                                "'urn:calcstage:' AND p.uri < 'urn:calcstage;' GROUP BY p.uri").fetchall())
        per = conn.execute("SELECT calc_id, version, count(*) FROM calc_stage_periods GROUP BY calc_id, version").fetchall()
    for uri, nbytes, n in rows:
        c, ver = uri[len("urn:calcstage:"):].split("/", 2)[:2]
        if cid is not None and int(c) != cid:
            continue
        k = out.setdefault((int(c), int(ver)), {"calc": int(c), "version": int(ver), "points": 0, "bytes": 0, "samples": 0,
                                                "hot_samples": 0, "periods": 0})
        k["points"] += 1
        k["bytes"] += nbytes
        k["samples"] += n
        k["hot_samples"] += hot.get(uri, 0)
    for c, ver, n in per:
        if cid is not None and c != cid:
            continue
        out.setdefault((c, ver), {"calc": c, "version": ver, "points": 0, "bytes": 0, "samples": 0, "hot_samples": 0,
                                  "periods": 0})["periods"] = n
    return {"versions": sorted(out.values(), key=lambda x: (x["calc"], x["version"]))}
