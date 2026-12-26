"""A calc whose expression never finishes, eats memory or starts a process (QA step 3, severe 2).

On the demo, a pending version with an endless loop stalled every calc for 18 minutes: the worker call's
limit was 600 s, a limit hit counted as one failure in five, and the staged run held the calc's own lock,
so the calc's live run (and the fast lane behind it) waited on it. Here each runaway runs with the
background threads going, as a pending version of a working calc and as a live calc of its own, and:
- every worker that took a job is gone (its whole process group) within the limit plus a few seconds;
- the version, or the live calc, is marked failed with a reason that names the limit;
- another calc, fed a reading every 0.2 s, is judged on time throughout;
- accept and reject on that other calc return at once."""

from __future__ import annotations

import os
import threading
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calc_engine, calc_versions, calcs, script
from baler.single import history as hist

app = P.app

LIMIT = 4.0  # each worker call's limit, here (600 s live and 60 s staged in production)
GRACE = 4.0  # the kill, the process's end and a pass of the engine
RUNAWAYS = {
    "the demo's": "max(1 for _ in iter(int, 1))",
    "a loop": "while True:\n    pass\nresult = dat",
    "memory": "keep = [bytearray(10**7) for _ in range(10**5)]\nresult = dat",
    "a sleep": "__import__('time').sleep(10**6)\nresult = dat",
    "a fork": "__import__('os').fork()\nresult = dat",
}
REASON = {"the demo's": "BALER_CALC", "a loop": "BALER_CALC", "a sleep": "BALER_CALC",
          "memory": "BALER_SCRIPT_MEM_MB", "a fork": "starting a process isn't allowed"}
OTHER = {**P.OFFSET, "name": "Other"}
RUN = {**P.OFFSET, "name": "Runaway", "params": {}, "expr": "dat * 1"}


def _alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)  # the group: the worker and anything it started
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


_REAL_DRY_RUN = calc_engine.dry_run

@pytest.fixture
def rig(app, monkeypatch):
    monkeypatch.setattr(calc_engine, "LIVE_CALL_S", LIMIT, raising=False)
    monkeypatch.setattr(calc_engine, "STAGE_CALL_S", LIMIT, raising=False)
    monkeypatch.setattr(calc_engine, "FAST_CALL_S", LIMIT / 2, raising=False)  # a new runaway: fast lane, then suspect
    monkeypatch.setattr(calc_engine, "SUSPECT_CALL_S", LIMIT / 2, raising=False)
    monkeypatch.setattr(calc_engine, "refresh_s", lambda d: 0)  # every calc every pass: lateness shows at once
    # these runaways got past their save (a sample can't see every failure: one that needs data not yet there,
    # or a calc moved in): the engine's own limits are what is tested here, not the sample at save (A8)
    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: None)
    monkeypatch.setattr(script, "MEM_MB", 700)
    monkeypatch.setenv("BALER_SCRIPT_MEM_MB", "900")
    jobs = []  # (pid, when its job went in)
    send = script.Worker.send

    def sending(self, obj):
        if isinstance(obj, dict) and "code" in obj:
            jobs.append((self.proc.pid, time.time()))
        return send(self, obj)

    monkeypatch.setattr(script.Worker, "send", sending)
    for e in ("s1.ahu1", "s1.ahu2"):
        P.write(app, f"{e}.dat", [(P.T0 + k * P.M, 55.0 + k) for k in range(5)])
    other = calcs.save(app, OTHER, P.WHO)["id"]
    calc_engine.tick(app)
    return app, other, jobs


def _feed(app, stop, late):
    """A reading on the other calc's input every 0.2 s; how long each took to reach its output."""
    out = calcs.output_uri(1, "urn:equip:haystack:site:s1.ahu1")
    k = 5
    while not stop.is_set():
        t = P.T0 + k * P.M
        P.write(app, "s1.ahu1.dat", [(t, 55.0 + k)])
        put = time.time()
        while not stop.is_set():
            with app.pool.connection() as conn:
                ts, _v = hist.read_arrays(conn, out)
            if len(ts) and int(ts[-1]) >= int(t.timestamp() * 1000):
                late.append(time.time() - put)
                break
            time.sleep(0.02)
        k += 1
        stop.wait(0.2)


def _watch(app, other, kind, jobs, start):
    late, stop = [], threading.Event()
    feeder = threading.Thread(target=_feed, args=(app, stop, late), daemon=True)
    app.start_background(compact_every=3600, rules_every=3600, jobs_every=3600, calcs_every=0.2)
    feeder.start()
    try:
        cid, version = start()
        t0, prompt = time.time(), []
        # meanwhile a new version of the other calc: staged, accepted, another rejected, each at once
        calcs.save(app, {**OTHER, "id": other, "expr": "dat * gain * 1"}, P.WHO)
        while calc_versions.stage_row(app, other, 2)["state"] != "ready" and time.time() - t0 < 4 * LIMIT + GRACE:
            time.sleep(0.05)
        for act, v in (("accept", 2), ("save", 3), ("reject", 3)):
            t = time.time()
            if act == "save":
                calcs.save(app, {**OTHER, "id": other, "expr": "dat * gain * 2"}, P.WHO)
            else:
                getattr(calc_versions, act)(app, other, v, P.WHO)
            prompt.append(time.time() - t)
        while time.time() - t0 < 60:
            if version is not None:
                st = calc_versions.stage_row(app, cid, version)
                failed, why = st["state"] == "failed", st["error"] or ""
            else:
                c = calcs.get(app, cid)
                with app.pool.connection() as conn:
                    why = conn.execute("SELECT last_error FROM calcs WHERE id = ?", (cid,)).fetchone()[0] or ""
                failed = not c["enabled"]
            if failed:
                break
            time.sleep(0.1)
        spent = time.time() - t0
        time.sleep(GRACE)
    finally:
        stop.set()
        feeder.join(5)
        app.close()
        time.sleep(0.5)
    assert failed, (kind, why)
    assert REASON[kind] in why, (kind, why)
    assert spent < 5 * LIMIT + 3 * GRACE, (kind, spent)  # failed in a pass or few, not after 5 x 600 s
    for pid, at in jobs:  # each worker (and its group) gone by its job's start + the limit + the kill
        while _alive(pid) and time.time() < at + LIMIT + GRACE:
            time.sleep(0.05)
        assert not _alive(pid), (kind, pid, f"a worker outlived its limit: started {time.time() - at:.1f} s ago")
    assert late and max(late) < LIMIT + GRACE, (kind, max(late or [0]))
    assert max(prompt) < LIMIT / 2, (kind, prompt)  # never waited on a runaway call (LIMIT)


@pytest.mark.parametrize("kind", list(RUNAWAYS))
def test_a_runaway_pending_version_fails_alone(rig, kind):
    app, other, jobs = rig
    run = calcs.save(app, RUN, P.WHO)["id"]
    calc_engine.tick(app)

    def start():
        v = calcs.save(app, {**RUN, "id": run, "expr": RUNAWAYS[kind]}, P.WHO)["version"]
        return run, v

    _watch(app, other, kind, jobs, start)
    assert calcs.get(app, run)["version"] == 1  # the live version carried on, untouched


@pytest.mark.parametrize("kind", list(RUNAWAYS))
def test_a_runaway_live_calc_fails_alone(rig, kind):
    app, other, jobs = rig

    def start():
        return calcs.save(app, {**RUN, "expr": RUNAWAYS[kind]}, P.WHO)["id"], None

    _watch(app, other, kind, jobs, start)


def test_a_proven_calc_that_turns_runaway_leaves_the_fast_lane_then_fails(rig, monkeypatch):
    """A calc that ran well (so in the fast lane) whose expression starts to hang on new data: the fast lane's
    own short limit makes it a suspect (not failed), run in its own worker with the short limit once more,
    which fails it; the fast lane's other calc is judged on time throughout."""
    app, other, jobs = rig
    expr = "if (dat > 1000).any():\n    __import__('time').sleep(10**6)\nresult = dat"
    cid = calcs.save(app, {**RUN, "expr": expr}, P.WHO)["id"]
    calc_engine.tick(app)
    with app.pool.connection() as conn:
        assert calc_engine._lane(conn, cid, None) == "fast"

    def start():
        P.write(app, "s1.ahu2.dat", [(P.T0 + 9 * P.M, 5000.0)])
        return cid, None

    _watch(app, other, "a sleep", jobs, start)
    with app.pool.connection() as conn:
        runs = conn.execute("SELECT ok, error FROM calc_runs WHERE calc_id = ? AND ok = 0 ORDER BY id", (cid,)).fetchall()
    # its one more try is at the live limit (what it hit was only the fast lane's), in the suspect worker
    assert "BALER_CALC_FAST_CALL_S" in runs[0][1] and "BALER_CALC_CALL_S" in runs[-1][1], runs
    assert len(runs) == 2, runs  # one try as a suspect, not five



def test_the_test_run_at_save_has_the_short_limit(rig, monkeypatch):
    """A whole-history calc is test-run while its save waits: with the staged limit, not the live one. And
    before it, the sample at save (A8) stops a runaway at its own short limit and refuses the save."""
    app, _other, _jobs = rig
    t = time.time()
    got = calcs.save(app, {**RUN, "expr": "dat - dat.mean() + max(1 for _ in iter(int, 1))"}, P.WHO)
    assert time.time() - t < LIMIT + GRACE
    assert "BALER_CALC_STAGE_CALL_S" in got["cost"]["error"], got
    monkeypatch.setattr(calc_engine, "dry_run", _REAL_DRY_RUN)
    monkeypatch.setattr(calc_engine, "DRY_CALL_S", LIMIT)
    t = time.time()
    with pytest.raises(calcs.CalcError, match="BALER_CALC_DRY_CALL_S"):
        calcs.save(app, {**RUN, "name": "again", "expr": "dat - dat.mean() + max(1 for _ in iter(int, 2))"}, P.WHO)
    assert time.time() - t < LIMIT + GRACE


def test_a_runaway_rule_in_the_fast_lane_delays_another_rules_judgement_by_one_pass_and_changes_nothing(
        app, monkeypatch):
    """The fast lane stalls once on a rule that hangs (its limit, BALER_CALC_FAST_CALL_S): a 60 s rule behind it
    is judged on the next pass, not lost, and its fault opens at the moment it began, as without the stall. The
    shared batch of the pass's rules is held to the same limit (it was 600 s)."""
    import test_single_calcs_periods as W

    for name in ("LIVE_CALL_S", "STAGE_CALL_S", "FAST_CALL_S", "SUSPECT_CALL_S"):
        monkeypatch.setattr(calc_engine, name, 2.0, raising=False)
    from baler.haystack_import import import_records

    # the periods fixture's zone point, beside this one's
    import_records(app.store, [oh.from_hayson(r) for r in W.RECS], "site")
    W.write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    hang = "__import__('time').sleep(10**6) if (his > 1000).any().any() else his > 75"
    stuck = calcs.save(app, {**W.WARM, "name": "Stuck", "expr": hang}, P.WHO)["id"]
    warm = calcs.save(app, W.WARM, P.WHO)["id"]
    assert stuck < warm  # the stuck one runs first
    calc_engine.tick(app, W.ms(2), lane="fast", budget_s=30)  # both judged: next pass, they share a batch
    W.write(app, (3, 2000.0))  # a bad reading: warm, and the stuck rule hangs on it
    t = time.time()
    got = {r["id"]: r for r in calc_engine.tick(app, W.ms(3), lane="fast", budget_s=1.0)}
    stall = time.time() - t
    assert stall < 3 * 2.0 + GRACE, stall  # the batch, then the stuck rule alone: each held to 2 s, not 600
    assert "BALER_CALC_FAST_CALL_S" in got[stuck]["errors"][0]["error"] and got[warm].get("deferred")
    assert W.rows(app, warm) == []  # one judgement late
    got = {r["id"]: r for r in calc_engine.tick(app, W.ms(3, 150), lane="fast", budget_s=1.0)}
    assert stuck not in got  # a suspect now: out of the fast lane
    [(_aid, opened, cleared, bf)] = W.rows(app, warm)
    assert (opened, cleared, bf) == (W.at(3), None, 0)  # from the moment it began: the stall changed nothing


def test_a_heavy_call_over_the_fast_lanes_limit_is_slow_not_wrong_and_is_not_switched_off(app, monkeypatch):
    """On the rig, a pack rule's catch-up took one call longer than the fast lane's 30 s. Such a calc becomes a
    suspect, and its one more try is at the live limit: it finishes, stays on, and its fault is stored."""
    import test_single_calcs_periods as W

    from baler.haystack_import import import_records

    monkeypatch.setattr(calc_engine, "LIVE_CALL_S", 8.0, raising=False)
    monkeypatch.setattr(calc_engine, "SUSPECT_CALL_S", 1.0, raising=False)
    # a loaded box (the full suite) can make the first run, a worker's start included, pass SHARE_S and move the
    # calc to the slow lane; which lane by speed is not what this tests
    monkeypatch.setattr(calc_engine, "SHARE_S", 60.0, raising=False)
    import_records(app.store, [oh.from_hayson(r) for r in W.RECS], "site")
    W.write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    heavy = "__import__('time').sleep(2 if (his > 75).any().any() else 0)\nhis > 75"  # 2 s once there is work
    c = calcs.save(app, {**W.WARM, "name": "Heavy", "expr": heavy}, P.WHO)["id"]
    calc_engine.tick(app, W.ms(2), lane="fast", budget_s=30)
    with app.pool.connection() as conn:  # the first run (no work) finished in the fast lane
        assert calc_engine._lane(conn, c, None) == "fast"
    # only the heavy call is held to 1 s: with the limit set before the first run, a loaded box's worker start
    # could pass it there and make the calc a suspect a pass early (shuffled run 6, seed 1006, reproduced)
    monkeypatch.setattr(calc_engine, "FAST_CALL_S", 1.0, raising=False)
    W.write(app, (3, 76.0))
    [r] = calc_engine.tick(app, W.ms(3), lane="fast", budget_s=30)
    assert "BALER_CALC_FAST_CALL_S" in r["errors"][0]["error"]
    with app.pool.connection() as conn:
        assert calc_engine._lane(conn, c, None) == "suspect"
    [r] = calc_engine.tick(app, W.ms(3, 150), lane="suspect")
    assert r["error"] is None and calcs.get(app, c)["enabled"], r
    assert [x[1:3] for x in W.rows(app, c)] == [(W.at(3), None)]


def test_a_fast_lane_call_ended_by_the_cpu_limit_makes_a_suspect_and_is_not_switched_off(app, monkeypatch):
    """A worker call can end by its CPU limit (the kernel ends the process) before the wall clock one. The console
    says so in words that end "memory or CPU limit?", and the engine took any limit message with "memory" in it for
    the memory limit: the calc was switched off at its first hit in the fast lane, with no try as a suspect."""
    import test_single_calcs_periods as W

    from baler.haystack_import import import_records

    monkeypatch.setattr(calc_engine, "SHARE_S", 60.0, raising=False)
    import_records(app.store, [oh.from_hayson(r) for r in W.RECS], "site")
    W.write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    c = calcs.save(app, {**W.WARM, "name": "Heavy"}, P.WHO)["id"]
    calc_engine.tick(app, W.ms(2), lane="fast", budget_s=30)
    monkeypatch.setattr(calc_engine, "FAST_CALL_S", 1.0, raising=False)
    real = app.console.run
    ended = {"ok": False, "error": "the script's process ended (CPU time limit); memory or CPU limit?"}
    # the fast lane's call (its 1 s) ends by the CPU limit: exactly what script.Console answers then
    monkeypatch.setattr(app.console, "run", lambda *a, **k: dict(ended) if k.get("wall_s") == 1.0 else real(*a, **k))
    W.write(app, (3, 76.0))
    [r] = calc_engine.tick(app, W.ms(3), lane="fast", budget_s=30)
    assert "BALER_CALC_FAST_CALL_S" in r["errors"][0]["error"] and "CPU time limit" in r["errors"][0]["error"]
    assert calcs.get(app, c)["enabled"], r  # a suspect, not failed
    [r] = calc_engine.tick(app, W.ms(3, 150), lane="suspect")  # its one more try, at the live limit
    assert r["error"] is None and calcs.get(app, c)["enabled"], r
    assert [x[1:3] for x in W.rows(app, c)] == [(W.at(3), None)]


def test_several_suspects_a_proven_one_goes_first_one_a_pass_and_never_finished_ones_get_the_short_limit(
        app, monkeypatch):
    """Five runaways saved together held the suspect worker for 120 s each, so a healthy heavy rule that hit the
    fast limit behind them waited up to ten minutes. The worker takes one suspect a pass, a calc with finished runs
    first; a calc that has never finished gets the short limit, not the live one."""
    import test_single_calcs_periods as W

    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: None)  # runaways past their save (A8)

    from baler.haystack_import import import_records

    monkeypatch.setattr(calc_engine, "FAST_CALL_S", 1.0, raising=False)
    monkeypatch.setattr(calc_engine, "LIVE_CALL_S", 8.0, raising=False)
    monkeypatch.setattr(calc_engine, "SUSPECT_CALL_S", 1.0, raising=False)
    monkeypatch.setattr(calc_engine, "SHARE_S", 60.0, raising=False)
    import_records(app.store, [oh.from_hayson(r) for r in W.RECS], "site")
    W.write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    loop = "max(1 for _ in iter(int, 1))\nhis > 75"
    runaways = [calcs.save(app, {**W.WARM, "name": f"Runaway {i}", "expr": loop}, P.WHO)["id"] for i in range(3)]
    heavy = calcs.save(app, {**W.WARM, "name": "Heavy", "expr": "his > 75"}, P.WHO)["id"]
    calc_engine.tick(app, W.ms(2), only=heavy)  # it has finished a run
    hit = "x: stopped: one worker call went over its limit of 1 s (BALER_CALC_FAST_CALL_S)"
    with app.pool.connection() as conn:
        for c in (*runaways, heavy):  # all hit the fast limit; the heavy one last
            conn.execute("INSERT INTO calc_runs (calc_id, version, started_at, seconds, targets, rows, ok, error, "
                         "catchup) VALUES (?, 1, ?, 1.0, 0, 0, 0, ?, 0)", (c, time.time(), hit))
        assert all(calc_engine._lane(conn, c, None) == "suspect" for c in (*runaways, heavy))
    first = calc_engine.tick(app, W.ms(3), lane="suspect")
    assert [r["id"] for r in first] == [heavy] and first[0]["error"] is None  # first, alone, and fine
    assert calcs.get(app, heavy)["enabled"]
    t = time.time()
    second = calc_engine.tick(app, W.ms(3, 120), lane="suspect")
    assert len(second) == 1 and second[0]["id"] in runaways
    assert "BALER_CALC_SUSPECT_CALL_S" in second[0]["error"] and time.time() - t < 8.0  # 1 s, not the live 8 s
    assert not calcs.get(app, second[0]["id"])["enabled"]
