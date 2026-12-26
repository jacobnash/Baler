"""QA A2: failure is a state. A step of a rule that raises is recorded against the calc, target and time; what it
covers is not judged (an open fault stays open: never cleared by a step that failed); the calc shows degraded or
failed with the message and the count; a pending version with such steps says so in its diff and is accepted
only with override and a reason; and a step with nothing to judge is told apart from an error.

Before this, a window-form rule's replay counted a raising step and went on: a pass whose every step raised
found no faults, and the open fault was closed at that moment, with the calc's run recorded as a success."""

from __future__ import annotations

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_engine as E
import test_single_calcs_periods as P

from baler.single import calc_engine, calc_explain, calc_failed, calc_versions, calcs

app = P.app
eapp = E.app
WHO = P.WHO
# 75 or more is warm; a reading over 90 makes the rule raise (as a pack rule meeting a value it can't handle)
TOUCHY = {**P.WARM, "form": "window", "expr": "(1 / 0) if (latest > 90).any() else latest > 75"}


def health(app, c):
    return calcs.get(app, c)["health"]


def test_a_pass_whose_every_step_raises_clears_nothing_and_the_calc_shows_failed(app):
    P.write(app, (0, 76.0), (1, 76.0), (2, 76.0))
    c = calcs.save(app, TOUCHY, WHO)["id"]
    calc_engine.tick(app, P.ms(2))
    # a window-form step judges the hour before it: the reading at 0 is first judged at 1
    [(aid, opened, cleared, _bf)] = P.rows(app, c)
    assert (opened, cleared) == (P.at(1), None)
    P.write(app, (3, 95.0))
    calc_engine.tick(app, P.ms(3))
    calc_engine.tick(app, P.ms(4))  # judges 3 (76: warm) and 4, which reads the 95 and raises
    [r] = calc_engine.tick(app, P.ms(5))  # 4 again (the last moment judged) and 5: both read the 95
    assert "every step raised" in r["error"] and "ZeroDivisionError" in r["error"]
    assert P.rows(app, c) == [(aid, P.at(1), None, 0)]  # still open: the step that raised cleared nothing
    h = health(app, c)
    assert h["state"] == "failed" and "ZeroDivisionError" in h["message"] and h["failures_in_a_row"] == 1
    with app.pool.connection() as conn:
        [bad] = calc_failed.spans(conn, c, 1, False)
    assert (bad["target"], bad["kind"], bad["from"], bad["steps"]) == ("*", "error", P.at(4), 2)
    for k in range(6, 12):  # it raises on every step from here: failed, then switched off; the fault stays open
        P.write(app, (k - 1, 95.0))
        calc_engine.tick(app, P.ms(k))
    assert P.rows(app, c) == [(aid, P.at(1), None, 0)]
    h = health(app, c)
    assert h["state"] == "failed" and "switched off" in h["says"] and calcs.get(app, c)["enabled"] is False


def test_steps_that_raise_among_good_ones_keep_what_was_stored_and_the_calc_is_degraded(app):
    P.write(app, (0, 76.0), (1, 76.0), (2, 76.0))
    c = calcs.save(app, TOUCHY, WHO)["id"]
    calc_engine.tick(app, P.ms(2))
    [(aid, *_r)] = P.rows(app, c)
    P.write(app, (3, 95.0))
    calc_engine.tick(app, P.ms(3))
    calc_engine.tick(app, P.ms(4))  # 3: warm; 4 reads the 95 and raises
    P.write(app, (4, 72.0))
    # this pass judges 4 again (it raises) and 5 (72: not warm). The rows came out the same before; what was
    # missing was any sign of the step that raised: the run was recorded as a success
    [r] = calc_engine.tick(app, P.ms(5))
    assert r["error"] is None
    assert P.rows(app, c) == [(aid, P.at(1), P.at(5), 0)]  # 4 to 5 not judged: the fault as stored, open, to 5
    h = health(app, c)
    assert h["state"] == "degraded" and h["not_judged_steps"] == 1 and "ZeroDivisionError" in h["message"]
    q = calc_explain.quality(app, c, None, int(P.at(0) * 1000), int(P.at(9) * 1000))
    assert [(x["from"], x["to"], x["kind"]) for x in q["not_judged"]] == [(P.at(4), P.at(5), "error")]


def test_a_step_with_no_reading_to_judge_is_no_data_not_an_error(app):
    # the rule reads the first point by position: with no reading in the window there is nothing to read
    c = calcs.save(app, {**P.WARM, "form": "window", "expr": "latest.iloc[[0]] > 75"}, WHO)["id"]
    P.write(app, (0, 76.0), (1, 76.0))
    calc_engine.tick(app, P.ms(1))
    P.write(app, (9, 72.0))  # two hours without a reading: the hour before 6, 7, 8 and 9 is empty
    [r] = calc_engine.tick(app, P.ms(9))
    assert r["error"] is None
    h = health(app, c)
    assert h["state"] == "ok" and h["no_data_steps"] == 5 and "no data" in h["says"]
    with app.pool.connection() as conn:  # 0 (nothing before the first reading), and 6 to 9
        assert [(x["kind"], x["from"], x["steps"]) for x in calc_failed.spans(conn, c, 1, False)] == [
            ("absent", P.at(0), 1), ("absent", P.at(6), 4)]
    assert [r[2] for r in P.rows(app, c)] == [None]  # no data is not a clear: the fault stays open


def test_a_pending_version_whose_steps_raise_says_so_and_is_accepted_only_with_override_and_a_reason(app):
    P.write(app, *[(k, 95.0 if k == 3 else 76.0) for k in range(9)])
    c = calcs.save(app, {**P.WARM, "form": "window", "expr": "latest > 75"}, WHO)["id"]
    calc_engine.tick(app, P.ms(8))
    v = calcs.save(app, {**TOUCHY, "id": c}, WHO)["version"]
    for k in range(4):
        calc_versions.stage_tick(app, P.ms(8, 180 + 60 * k))
    assert calc_versions.stage_row(app, c, v)["state"] == "ready"
    d = calc_versions.diff(app, c, v)
    assert d["not_judged"]["errors"] == 1 and "override" in d["not_judged"]["says"]  # the step at 4
    with pytest.raises(calc_versions.VersionError, match="override"):
        calc_versions.accept(app, c, v, WHO)
    with pytest.raises(calc_versions.VersionError, match="override"):
        calc_versions.accept(app, c, v, WHO, override=True, reason="  ")
    got = calc_versions.accept(app, c, v, WHO, override=True, reason="the 95 is a known bad reading")
    assert got["state"] == "current"
    [row] = [a for a in calcs.calc_audit(app, c) if a["action"] == "accept-override"]
    assert row["reason"] == "the 95 is a known bad reading" and row["detail"]["not_judged_steps"] == 1
    assert health(app, c)["state"] == "degraded"  # its records came with it


def test_a_series_target_that_fails_keeps_its_late_writes_for_the_next_run(eapp, monkeypatch):
    app = eapp
    E.write(app, "s1.ahu1.dat", *[(E.T0 + k * E.M, 70.0 + k) for k in range(6)])
    E.write(app, "s1.ahu1.datsp", (E.T0, 55.0))
    c = calcs.save(app, E.SPREAD, WHO)["id"]
    calc_engine.tick(app)
    assert E.stored(app, E.out_uri(c))[E.T0 + E.M] == 16.0
    E.write(app, "s1.ahu1.dat", (E.T0 + E.M, 80.0))  # late: corrects 12:01
    real = calc_engine.compute_many
    monkeypatch.setattr(calc_engine, "compute_many", lambda app, d, jobs, *a, **k: [{"error": "OSError: disk"}] * len(jobs))
    [r] = calc_engine.tick(app)
    assert "OSError: disk" in r["error"] and E.stored(app, E.out_uri(c))[E.T0 + E.M] == 16.0  # old value kept
    with app.pool.connection() as conn:
        [bad] = calc_failed.spans(conn, c, 1, False)
    assert bad["target"].endswith("s1.ahu1") and bad["kind"] == "error"
    assert health(app, c)["state"] == "failed"
    monkeypatch.setattr(calc_engine, "compute_many", real)
    [r] = calc_engine.tick(app)
    assert r["error"] is None
    assert E.stored(app, E.out_uri(c))[E.T0 + E.M] == 25.0  # the late write was read after all
    assert health(app, c)["state"] == "ok"
    with app.pool.connection() as conn:
        assert calc_failed.spans(conn, c, 1, False) == []  # judged since: the record went


# raises on a reading over 90 while a flag file is there: a cause outside its readings, gone without a late write
FLAG_EXPR = "(1 / 0) if (latest > 90).any() and __import__('os').path.exists({flag!r}) else latest > 75"


def _degraded(app, tmp_path):
    """Degraded over the step at 4 (its pass judged 3 fine and 4 raised; the next, 4 raised again and 5 fine),
    then the cause goes: nothing judges 4 again on its own."""
    flag = tmp_path / "broken"
    P.write(app, (0, 76.0), (1, 76.0), (2, 76.0))
    c = calcs.save(app, {**P.WARM, "form": "window", "expr": FLAG_EXPR.format(flag=str(flag))}, WHO)["id"]
    calc_engine.tick(app, P.ms(2))
    flag.touch()
    P.write(app, (3, 95.0), (4, 76.0))
    calc_engine.tick(app, P.ms(4))
    calc_engine.tick(app, P.ms(5))
    flag.unlink()
    calc_engine.tick(app, P.ms(5, 180))
    h = health(app, c)
    assert h["state"] == "degraded" and h["not_judged_spans"] == 1 and h["spans"][0]["from"] == P.at(4), h
    return c, flag


def test_judge_again_retries_a_span_whose_cause_is_gone_and_stops_after_three_tries(app, tmp_path):
    c, _flag = _degraded(app, tmp_path)
    [sp] = health(app, c)["spans"]
    assert sp["retries_left"] == 3
    assert calc_engine.judge_again(app, c, "asked", sp["id"]) == {"retried": 1, "left": 0, "why": "asked"}
    calc_engine.tick(app, P.ms(5, 240))
    h = health(app, c)
    assert h["state"] == "ok" and h["not_judged_spans"] == 0, h  # judged again, fine: the record went
    assert [r[1:3] for r in P.rows(app, c)] == [(P.at(1), None)]  # warm throughout: one fault, open


def test_a_span_that_keeps_failing_is_retried_three_times_then_left(app, tmp_path):
    c, flag = _degraded(app, tmp_path)
    flag.touch()  # the cause is back for good
    for n in range(3):
        assert calc_engine.judge_again(app, c, "asked")["retried"] == 1, n
        calc_engine.tick(app, P.ms(5, 240 + 60 * n))
        assert health(app, c)["not_judged_spans"] == 1
    assert calc_engine.judge_again(app, c, "asked") == {"retried": 0, "left": 1, "why": "asked"}
    assert health(app, c)["spans"][0]["retries_left"] == 0


def test_a_point_tagged_in_retries_what_was_not_judged(app, tmp_path):
    from baler.haystack_import import import_records

    c, _flag = _degraded(app, tmp_path)
    calc_engine.tick(app, P.ms(5, 240))  # its points as they were: nothing retried
    assert health(app, c)["spans"][0]["tries"] == 0
    import_records(app.store, [oh.from_hayson(P._rec("s1.vav1.zat2", point=True, his=True, kind="Number", unit="°F",
                                                     equipRef="@s1.vav1", siteRef="@s1", tz="Toronto", zone=True,
                                                     air=True, temp=True, sensor=True))], "site")
    calc_engine.tick(app, P.ms(5, 300))  # a point tagged in: retried, and judged fine now
    assert health(app, c)["not_judged_spans"] == 0


def test_spans_not_judged_are_counted_where_an_operator_looks(app):
    from baler.single import alarms, faults

    P.write(app, (0, 76.0), (1, 76.0), (2, 76.0), (3, 95.0))
    c = calcs.save(app, TOUCHY, WHO)["id"]
    calc_engine.tick(app, P.ms(3))
    calc_engine.tick(app, P.ms(4))  # 4 raises; 3 was fine
    with app.pool.connection() as conn:
        assert calc_failed.open_counts(conn)[c]["spans"] == 1
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "calc_id) VALUES ('r', 'Touchy', 'zone', 'x', 'warning', 1, 0, 'window', 60, ?)", (c,))
    [n] = faults.not_judged(app, P.at(0), P.at(9))
    assert (n["calc"], n["spans"], n["steps"]) == (c, 1, 1) and "ZeroDivisionError" in n["message"]
    assert faults.not_judged(app, P.at(6), P.at(9)) == []  # outside the range: not said
    assert [r for r in alarms.rules(app) if r["id"] == "r"]  # and GET /rules adds it (test_single_ui_not_judged)


def test_the_fault_page_and_the_rule_line_say_what_was_not_judged_in_a_browser(app):
    """tests/e2e/single_ui_not_judged.js"""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    P.write(app, (0, 76.0), (1, 76.0), (2, 76.0), (3, 95.0))
    c = calcs.save(app, {**TOUCHY, "name": "Touchy"}, WHO)["id"]
    calc_engine.tick(app, P.ms(3))
    calc_engine.tick(app, P.ms(4))
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "calc_id) VALUES ('r', 'Touchy', 'zone', 'x', 'warning', 1, 0, 'window', 60, ?)", (c,))
    app.accounts.create_user("admin@example.com", "not-judged-pass-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_not_judged.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "not-judged-pass-1",
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 5, r.stdout
    finally:
        srv.shutdown()
