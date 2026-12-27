"""Where a person looks (calculations step 6): a calc's state in plain words, a KPI's data status and goal result per site, and whether
the node is over its capacity.

- ``state(conn, cid)``: off, failing, suspect, waiting, behind, degraded, slow or ok, with ``says`` in words
  ("not computed since 14:02 UTC: ZeroDivisionError: division by zero"). Cheap: a few queries, no binding, so a
  list of calcs, a points page and a KPI read can all carry it.
- ``kpi_status(row, states)``: one site of a KPI on two axes, its data status (failed, uncertain, good,
  waiting) and its goal result (within, near, outside; only for a figure worth judging), each in words
  (todo/calcui-step6.md has the mapping); ``rollup_says`` counts both over the sites, in a sentence.
- ``record_pass`` / ``capacity``: each budgeted pass of the engine, whether it ran out of time and how many calcs
  it left for the next; while the last few did, the node is full and the page says so.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

FULL_PASSES = 3   # this many budgeted passes in a row ran out: the node is full
KEEP_PASSES = 200


def when(t: float | None) -> str:
    """14:02 UTC today; Dec 22 14:02 UTC before."""
    if not t:
        return "never"
    d = datetime.fromtimestamp(t, timezone.utc)
    return d.strftime("%H:%M UTC") if time.time() - t < 20 * 3600 else d.strftime("%b %d %H:%M UTC")


def state(conn, cid: int, targets: list[str] | None = None) -> dict:
    """{"state", "says", "last_ok", "error"} for calc `cid` (module docstring). `targets`: the ones that matter
    (a KPI's site): waiting when one of them has nothing computed yet."""
    from baler.single import calc_engine, calc_failed

    row = conn.execute("SELECT enabled, failures, last_error, behind, cost, shape FROM calcs WHERE id = ?",
                       (cid,)).fetchone()
    if row is None:
        return {"state": "gone", "says": "the calc was deleted", "last_ok": None, "error": None}
    enabled, failures, last_error, behind, cost, shape = row
    last_ok = conn.execute("SELECT max(started_at) FROM calc_runs WHERE calc_id = ? AND ok = 1", (cid,)).fetchone()[0]
    spans = dict(conn.execute("SELECT target, end_ts FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())
    since = f"not computed since {when(last_ok)}" if last_ok else "never computed"
    out = {"last_ok": last_ok, "error": last_error}
    if not enabled:
        return {**out, "state": "off", "says": "switched off" + (f" after failing; {since}: {last_error}" if last_error
                                                                 else " by a person")}
    version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
    # the targets whose time raised (calc_failed, kind error): a failing run is theirs, not every target's
    errs: dict[str, tuple[int, str]] = {}
    for t, n, msg in conn.execute("SELECT target, sum(steps), max(error) FROM calc_failed WHERE calc_id = ? AND version = ? "
                                  "AND stage = 0 AND kind = ? GROUP BY target", (cid, version, calc_failed.ERROR)).fetchall():
        errs[t] = (int(n or 0), msg)
    mine = [t for t in (targets or []) if t in errs]
    if failures and last_error and (targets is None or not errs or mine):
        # every target's when asked for the calc, or when the run failed as a whole (no target's time recorded)
        why = f"{mine[0]}: {errs[mine[0]][1]}" if mine else last_error
        return {**out, "state": "failing", "says": f"{since}: {why}"
                + (f" ({failures} failures in a row; switched off at {calc_engine.MAX_FAILURES})" if failures > 1 else "")}
    lane = calc_engine._lane(conn, cid, cost)
    if lane == "suspect":
        return {**out, "state": "suspect", "says": "suspect: its last run went over its time limit; it is tried once "
                                                   f"more after the other calcs ({since})"}
    if shape == "periods":
        missing = "*" not in spans
    else:
        missing = not spans or any(t not in spans for t in (targets or []))
    from baler.single import calc_versions, calcs

    if calcs.waiting(getattr(conn, "path", ""), cid):
        return {**out, "state": "waiting", "says": calcs.WAITING_DB}
    part = calc_versions.accepting(conn, cid)
    if part:
        return {**out, "state": "waiting", "says": f"the accept of version {part[0]} stopped part way (its staged "
                                                   "values changed meanwhile): not computed until it is accepted "
                                                   "again, when it is ready"}
    if missing:
        return {**out, "state": "waiting", "says": "not computed yet" + (": it runs on the next pass" if not last_ok else "")}
    if behind:
        upto = min(spans.values())
        return {**out, "state": "behind", "says": f"catching up: computed to {when(upto)}, more on the next pass"}
    if targets is None:
        s = calc_failed.summary(conn, cid, version, False)
        n_err, msg = s["errors"], s["message"]
    else:  # only these targets' time not computed
        n_err = sum(errs[t][0] for t in mine)
        msg = errs[mine[0]][1] if mine else None
    if n_err:
        return {**out, "state": "degraded", "says": f"{n_err} step(s) not computed: {msg}"}
    if lane == "slow":
        return {**out, "state": "slow", "says": f"slow: a refresh takes over {calc_engine.SHARE_S:g} s, so it runs "
                                                f"apart from the others; last computed {when(last_ok)}"}
    return {**out, "state": "ok", "says": f"ok; last computed {when(last_ok)}" if last_ok else "ok"}


def states(app, cids) -> dict[int, dict]:
    with app.pool.connection() as conn:
        return {c: state(conn, c) for c in set(cids) if c is not None}


PROBLEM = ("off", "failing", "suspect", "waiting", "behind", "degraded")


DATA_STATES = ("failed", "uncertain", "good", "waiting")
GOAL_RESULTS = ("within", "near", "outside")


def kpi_status(row: dict, calc_states: list[tuple[str, dict]]) -> dict:
    """One site of a KPI on two axes, each with its words (todo/calcui-step6.md has the mapping):

    - ``data_status``: is there a trustworthy number? failed (not computed, or its calc errors or is off),
      uncertain (partial days, a member refused, part not computed, catching up), good, or waiting (not run
      yet, or nothing in the range yet).
    - ``goal_result``: within, near or outside the goal, only when there is a number to judge (good or
      uncertain); None when failed or waiting, or when no goal is set.

    `calc_states`: (calc name, state) of each calc that feeds the site."""
    gone = [n for n, s in calc_states if s["state"] == "gone"]
    failed_calc = [f"{n}: {s['says']}" for n, s in calc_states if s["state"] == "failing"]
    # switched off (by a person, or the engine after failing): its stored figures count for the days they cover;
    # past the freshness budget the row carries switched_off_stale (kpis._marks) and is never totalled (HIGH-A)
    off = [f"{n}: {s['says']}" for n, s in calc_states if s["state"] == "off"]
    never = [f"{n}: {s['says']}" for n, s in calc_states if s["state"] == "waiting"]
    stale = [f"{n}: {s['says']}" for n, s in calc_states if s["state"] in ("behind", "suspect")]
    degraded = [f"{n}: {s['says']}" for n, s in calc_states if s["state"] == "degraded"]
    excluded = row.get("excluded") or {}
    left_out = sum(len(v) for k, v in excluded.items() if k != "in progress")
    uncertain = []
    if left_out:
        uncertain.append(f"{left_out} partial day{'s' if left_out != 1 else ''} left out")
    # days with no figure for want of a weight (kpis: weighted, ratio), each under its own reason (#412)
    unweighed = row.get("unweighed") or {}
    uncertain += [f"{len(x)} day{'s' if len(x) != 1 else ''} left out: {w}" for w, x in unweighed.items()]
    if row.get("partial_days_included"):
        uncertain.append(f"{row['partial_days_included']} partial day(s) counted as they are")
    if row.get("prorated_days"):
        uncertain.append(f"{row['prorated_days']} day(s) prorated")
    if row.get("refused"):
        uncertain.append(f"{len(row['refused'])} member(s) refused: {row['refused'][0]['reason']}")
    if row.get("doubtful"):  # the site's metered energy is flagged doubtful over the range (kpis._doubtful_energy)
        uncertain.append(f"energy data doubtful: {row['doubtful']}")
    uncertain += [f"not computed in part ({d})" for d in degraded]
    uncertain += [f"stale, {d}" for d in stale]
    uncertain += [f"calc switched off ({d}); its stored figures cover this range" for d in off]
    refused = row.get("refused") or []
    if row.get("switched_off_stale"):
        days = row.get("switched_off_days") or []
        data, why = "failed", [row["switched_off_stale"]] + (
            [f"{len(days)} day{'s' if len(days) != 1 else ''} not computed: calc switched off"] if days else [])
    elif gone or failed_calc:
        data, why = "failed", [f"the calc was deleted: {n}" for n in gone] + [f"the calc is failing: {x}" for x in failed_calc]
    elif refused and row.get("value") is None:  # every member refused: it never computes until that is fixed
        who = "its member was" if len(refused) == 1 else f"all {len(refused)} members were"
        data, why = "failed", [f"not computed: {who} refused: {refused[0]['reason']}"]
    elif never:
        data, why = "waiting", [f"not run yet: {x}" for x in never]
    elif not row.get("days_counted"):
        if stale:
            data, why = "waiting", [f"catching up for the first time: {x}" for x in stale]
        elif left_out or unweighed:
            data, why = "failed", [f"not computed: every day in range was left out ({uncertain[0]})"]
        else:
            data, why = "waiting", ["no whole day in this range yet"]
    elif uncertain:  # the day in progress is said here too (review of 65a6f5f): it is left out either way
        today = excluded.get("in progress") or []
        data, why = "uncertain", uncertain + ([f"{today[0]}, in progress, left out (the Energy view counts it so far)"]
                                              if today else [])
    else:
        today = excluded.get("in progress") or []
        data, why = "good", ["computed on full data: every whole day in range counted"
                             + (f"; {today[0]}, in progress, left out (the Energy view counts it so far)" if today else "")]
    goal = row.get("goal") or {}
    result = row.get("status") if data in ("good", "uncertain") else None
    if result:
        g = f"{goal.get('judged')} against a goal of {goal.get('value')}" + (f" ± {goal['band']}" if goal.get("band") else "")
        goal_says = f"{result} its goal: {g}"
    elif data in ("failed", "waiting"):
        goal_says = "not judged: there is no trustworthy figure"
    else:
        goal_says = row.get("status_reason") or "no goal set"
    return {"data_status": data, "data_says": "; ".join(why), "goal_result": result, "goal_says": goal_says}


def rollup_says(rows: list[dict], left_out: list[dict] | None = None) -> dict:
    """The two axes over a KPI's sites: counts of each, and a sentence: "3 of 20 sites not computed (2 failed,
    1 waiting); of the 17 computed (1 of them uncertain), 2 outside goal, 1 near, 13 within, 1 with no goal result".
    Every computed site is counted on the goal axis, so nothing is implied: no goal result is named apart.
    `left_out` (the portfolio's): a site in it is never counted computed, and one with no row (its calc deleted)
    counts among the sites, so the sentence never reads "all N sites computed" over a site left out (review 7).
    One naming a `point` (a shared point, kpis._shared_left_out) at a site that has a row leaves that point out,
    not the site: the site is counted as its row says, and the point is said after, in its own words."""
    have = {r.get("site") for r in rows}
    beside = [e for e in left_out or [] if e.get("point") and e["site"] in have]
    out_sites = {e["site"]: e for e in left_out or [] if e not in beside}
    extra = [e for s, e in out_sites.items() if s not in have]
    n = len(rows) + len(extra)
    shown = [r for r in rows if r.get("site") not in out_sites]  # computed, and in the total
    data = {s: sum(1 for r in rows if r.get("data_status") == s) for s in DATA_STATES}
    goal = {g: sum(1 for r in shown if r.get("goal_result") == g) for g in GOAL_RESULTS}
    computed = sum(1 for r in shown if r.get("data_status") in ("good", "uncertain"))
    # computed, but no goal result: no goal, no value to judge, or members that disagree
    goal["none"] = sum(1 for r in shown if r.get("data_status") in ("good", "uncertain") and not r.get("goal_result"))
    site = "site" if n == 1 else "sites"
    if not n:
        return {"by_data_status": data, "by_goal_result": goal, "says": "no sites"}
    not_c = n - computed
    parts = []
    if not_c:
        # why each site isn't computed: its data status, or why it was left out (switched off (stale), calc deleted)
        reasons: dict[str, int] = {}
        for r in rows:
            if r.get("switched_off_stale"):
                key = "switched off (stale)"
            elif r.get("data_status") in ("failed", "waiting"):
                key = r["data_status"]
            elif r.get("site") in out_sites:
                key = "left out"
            else:
                continue
            reasons[key] = reasons.get(key, 0) + 1
        for e in extra:
            key = "with a shared point left out" if e.get("point") else e.get("reason", "left out").split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
        why = ", ".join(f"{c} {k}" for k, c in reasons.items())
        parts.append(f"{not_c} of {n} {site} not computed ({why})")
        head = f"of the {computed} computed" if computed else ""
        bare = head  # nothing to say of them yet: "1 computed", never a dangling "of the 1 computed"
    else:
        head = f"all {n} {site} computed"
    if computed:
        unc = sum(1 for r in shown if r.get("data_status") == "uncertain")
        if unc:
            head += f" ({unc} of them uncertain)"
        if goal["within"] == computed:
            head += ", all within goal"
        elif goal["none"] < computed:  # some have a goal result: every computed site is counted, none implied
            head += ", " + ", ".join(f"{goal[g]} {g} goal" if g == "outside" else f"{goal[g]} {g}"
                                     for g in ("outside", "near", "within") if goal[g])
            if goal["none"]:
                head += f", {goal['none']} with no goal result"
        parts.append(f"{computed} computed" if not_c and head == bare else head)
    parts += sorted({f"{e['dis']}: {e['reason']}" for e in beside})
    return {"by_data_status": data, "by_goal_result": goal, "says": "; ".join(parts)}


# ------------------------------------------------------------------ capacity

def record_pass(app, lane: str, budget_s: float, seconds: float, ran: int, deferred: int) -> None:
    """A pass that deferred calcs is recorded; one that fit only when the lane's last recorded pass didn't (the end of
    a backlog). A node that keeps up writes nothing each pass."""
    with app.pool.connection() as conn:
        last = conn.execute("SELECT deferred FROM calc_passes WHERE lane = ? ORDER BY id DESC LIMIT 1", (lane,)).fetchone()
        if not deferred and (last is None or not last[0]):
            return
        conn.execute("INSERT INTO calc_passes (at, lane, budget_s, seconds, ran, deferred) VALUES (?, ?, ?, ?, ?, ?)",
                     (time.time(), lane, budget_s, seconds, ran, deferred))
        conn.execute("DELETE FROM calc_passes WHERE id <= (SELECT max(id) FROM calc_passes) - ?", (KEEP_PASSES,))


def capacity(app) -> dict:
    """{"full": bool, "deferred": calcs the last pass left, "says", "passes": the last few}. Full while each of the
    last FULL_PASSES budgeted passes ran out of time; a pass that fits ends it."""
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT at, lane, budget_s, seconds, ran, deferred FROM calc_passes WHERE lane = "
                            "(SELECT lane FROM calc_passes ORDER BY id DESC LIMIT 1) ORDER BY id DESC LIMIT ?",
                            (FULL_PASSES,)).fetchall()
    passes = [dict(zip(("at", "lane", "budget_s", "seconds", "ran", "deferred"), r)) for r in rows]
    full = len(passes) == FULL_PASSES and all(p["deferred"] for p in passes)
    n = passes[0]["deferred"] if passes else 0
    lane = passes[0]["lane"] if passes else None
    which = {"fast": "the fast lane's (the calcs that fit their share of a pass; the slow lane and calcs under "
                     "suspicion run apart and are not judged here)", "all": "every calc's"}.get(lane, f"the {lane} lane's")
    says = (f"Calculations are {n} behind because this node is full: each pass runs out of time "
            f"({passes[0]['budget_s']:g} s) before every calc has had its turn. The last {FULL_PASSES} of {which} "
            "passes each left calcs for the next. Fewer or cheaper calcs, or a bigger node, would let them catch up."
            if full else "")
    from baler.single import calc_due

    eng = calc_due.errors(app, 5)
    if eng["count"]:  # the engine skipped a calc that had work: its own error, not the calc's
        says = (says + " " if says else "") + (
            f"Engine error: {eng['count']} time(s) a calc the engine had judged to have nothing new did have work when "
            f"it was run in full (the hourly check). Its values were then brought up to date; the latest was calc "
            f"{eng['recent'][0]['calc_id']}. Please report this.")
    return {"full": full, "deferred": n if full else 0, "lane": lane, "says": says, "passes": passes,
            "engine_errors": eng["count"], "engine_recent": eng["recent"],
            "skipping": getattr(app, "_calc_due", {}).get("stats", {})}
