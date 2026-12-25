"""Calculations step 2: rules as periods calcs (calc_periods). Each case worked by hand: a zone too warm for 45
minutes, judged every 15 minutes, as it arrives, after a late correction, and as a rule moved with its alarms."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler import haystack_api as ha
from baler.single import alarms, calc_engine, calc_periods, calcs
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
Q = timedelta(minutes=15)
WHO = "admin@example.com"
ZAT = "urn:point:haystack/site/s1.vav1.zat"
WARM = {"name": "Zone too warm", "shape": "periods", "targets": "zone and air and temp and sensor", "expr": "his > 75",
        "lookback_min": 60, "step": 900, "severity": "warning", "cost_per_hour": 2.0}


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


RECS = [_rec("s1", site=True, tz="Toronto"), _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"),
        _rec("s1.vav1.zat", point=True, his=True, kind="Number", unit="°F", equipRef="@s1.vav1", siteRef="@s1",
             tz="Toronto", zone=True, air=True, temp=True, sensor=True)]


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def write(app, *samples):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(ZAT, v, T0 + k * Q, None) for k, v in samples])


def ms(k, extra=120):  # a pass two minutes after the moment: past the 60 s lag
    return int((T0 + k * Q).timestamp() * 1000) + extra * 1000


def rows(app, cid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT id, opened_at, cleared_at, backfilled FROM alarms WHERE calc_id = ? ORDER BY opened_at",
                            (cid,)).fetchall()


def at(k):
    return (T0 + k * Q).timestamp()


def test_a_fault_judged_as_it_arrives_is_one_live_alarm_from_its_first_moment_to_the_first_it_is_gone(app):
    write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(2))
    assert rows(app, c) == []
    write(app, (3, 76.0))
    calc_engine.tick(app, ms(3))
    [(aid, opened, cleared, bf)] = rows(app, c)
    assert (opened, cleared, bf) == (at(3), None, 0)  # open, live: notified as any alarm
    write(app, (4, 76.0), (5, 76.5))
    calc_engine.tick(app, ms(5))
    assert rows(app, c) == [(aid, at(3), None, 0)]  # the same row, still open
    write(app, (6, 72.0))
    calc_engine.tick(app, ms(6))
    assert rows(app, c) == [(aid, at(3), at(6), 0)]  # cleared at 12:90 = 13:30, the first moment it isn't warm
    got = calc_periods.check_identical(app, c, at(0), at(6) + 60)
    assert got["first_difference"] is None and got["same"] == 1 and got["cost_stored"] == got["cost_replay"] and got["cost_stored"]["cost"] == 1.5


def _count_runs(app):
    n = []
    real = app.console.run
    app.console.run = lambda *a, **k: (n.append(1), real(*a, **k))[1]
    return n


def judged(app, c):
    with app.pool.connection() as conn:
        return conn.execute("SELECT end_ts FROM calc_spans WHERE calc_id = ? AND target = '*'", (c,)).fetchone()[0]


def test_a_pass_with_no_new_grid_moment_and_nothing_unseen_before_it_judges_nothing_and_keeps_its_marks(app):
    write(app, (0, 72.0), (1, 72.0), (2, 72.0), (3, 76.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(3))
    n = _count_runs(app)
    calc_engine.tick(app, ms(3, 180))  # 12:48: the 12:45 moment is judged already
    assert n == [] and judged(app, c) == ms(3) / 1000 - calc_periods.lag_of(WARM)  # judged as of a lag ago
    with app.pool.connection() as conn:  # a reading at 12:46, after the moment: it counts from 13:00
        hist.write_point_values(conn, [(ZAT, 72.0, T0 + 3 * Q + timedelta(minutes=1), None)])
    calc_engine.tick(app, ms(3, 240))
    assert n == [] and [r[1:] for r in rows(app, c)] == [(at(3), None, 0)]
    calc_engine.tick(app, ms(4))  # 13:01: the 13:00 moment, judged with the 12:46 reading
    assert n == [1] and [r[1:] for r in rows(app, c)] == [(at(3), at(4), 0)]
    got = calc_periods.check_identical(app, c, at(0), at(4) + 60)
    assert got["first_difference"] is None


def _just_before(k, v):  # a reading stamped 5 s before moment k
    return (ZAT, v, T0 + k * Q - timedelta(seconds=5), None)


def test_a_reading_stamped_just_before_a_moment_that_arrives_within_the_lag_is_judged_once(app):
    write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(2))
    n = _count_runs(app)
    calc_engine.tick(app, ms(3, 20))  # 12:45:20: as of 12:44:20, the 12:45 moment isn't judged yet
    with app.pool.connection() as conn:  # 12:44:55's reading comes in at 12:45:40, inside the minute
        hist.write_point_values(conn, [_just_before(3, 76.0)])
    calc_engine.tick(app, ms(3, 80))  # 12:46:20: 12:45 judged once, with it
    calc_engine.tick(app, ms(3, 140))
    assert n == [1]  # with no lag: two (12:45 judged without it, then again with it)
    assert [r[1:] for r in rows(app, c)] == [(at(3), None, 0)]


def test_a_reading_stamped_before_a_moment_that_arrives_after_the_lag_is_still_judged(app):
    write(app, (0, 72.0), (1, 72.0), (2, 72.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(2))
    calc_engine.tick(app, ms(3, 80))  # 12:46:20: 12:45 judged, nothing there yet (72 held)
    assert rows(app, c) == []
    with app.pool.connection() as conn:  # 12:44:55's reading comes in at 12:46:50, past the minute
        hist.write_point_values(conn, [_just_before(3, 76.0)])
    calc_engine.tick(app, ms(3, 140))
    assert [r[1:] for r in rows(app, c)] == [(at(3), None, 0)]
    with app.pool.connection() as conn:  # and a correction behind the newest reading: a late write proper
        hist.write_point_values(conn, [(ZAT, 76.0, T0 + 4 * Q, None)])
        hist.write_point_values(conn, [_just_before(3, 72.0)])
    calc_engine.tick(app, ms(4))
    assert [r[1:] for r in rows(app, c)] == [(at(4), None, 0)]
    assert calc_periods.check_identical(app, c, at(0), at(4) + 60)["first_difference"] is None


def test_a_pass_that_ends_on_a_moment_leaves_it_to_the_next_pass_which_judges_it(app):
    write(app, (0, 72.0), (1, 72.0), (2, 76.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(2, 60))  # as of 12:30:00 exactly: a span judges the moments before its end
    assert rows(app, c) == []
    calc_engine.tick(app, ms(2, 120))  # nothing new came in, but 12:30 isn't judged yet
    assert [r[1:] for r in rows(app, c)] == [(at(2), None, 0)]


def test_a_reading_at_or_before_the_moment_judged_last_is_judged_the_next_pass(app):
    write(app, (0, 72.0), (1, 72.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(2, 10))  # 12:30:10, before 12:30's reading has come in
    write(app, (2, 76.0))  # it arrives at 12:30:50: no new moment since the last pass, but it falls on one
    calc_engine.tick(app, ms(2, 70))
    assert [r[1:] for r in rows(app, c)] == [(at(2), None, 0)]


def test_the_rules_of_a_pass_run_in_one_worker_with_the_answers_each_gets_alone(app):
    write(app, *[(k, 76.0 if 3 <= k <= 5 else 72.0) for k in range(4)])
    a = calcs.save(app, WARM, WHO)["id"]
    b = calcs.save(app, {**WARM, "name": "Zone too cold", "expr": "his < 73"}, WHO)["id"]
    calc_engine.tick(app, ms(3))
    write(app, (4, 76.0), (5, 72.0))
    n = _count_runs(app)
    calc_engine.tick(app, ms(5))
    assert n == [1]  # both rules' live pass: one worker
    assert [r[1:] for r in rows(app, a)] == [(at(3), at(5), 0)]
    assert [r[1:] for r in rows(app, b)] == [(at(0), at(3), 1), (at(5), None, 0)]
    for c in (a, b):
        assert calc_periods.check_identical(app, c, at(0), at(5) + 60)["first_difference"] is None


def test_a_late_correction_rejudges_what_it_reaches_and_keeps_the_row_it_still_overlaps(app):
    write(app, *[(k, 76.0 if 3 <= k <= 5 else 72.0) for k in range(10)])
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(9))
    [(aid, opened, cleared, bf)] = rows(app, c)
    assert (opened, cleared, bf) == (at(3), at(6), 1)  # found catching up: backfilled, never notified
    write(app, (4, 72.0))  # 13:00 was not warm after all
    calc_engine.tick(app, ms(9, 120))
    assert rows(app, c)[0] == (aid, at(3), at(4), 1)
    assert [r[1:] for r in rows(app, c)] == [(at(3), at(4), 1), (at(5), at(6), 1)]
    got = calc_periods.check_identical(app, c, at(0), at(9) + 120)
    assert got["first_difference"] is None and got["same"] == 2 and got["cost_stored"]["cost"] == 1.0


def test_a_rule_moved_to_a_calc_keeps_its_alarms_and_leaves_the_rules_loop(app):
    write(app, *[(k, 76.0 if k >= 3 else 72.0) for k in range(5)])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "cost_per_hour) VALUES ('r1', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60, 2.0)",
                     (WARM["targets"],))
    rid = "r1"
    [rule] = [r for r in alarms.rules(app) if r["id"] == rid]
    alarms.apply(app, rule, {ha.uri_to_ref(ZAT): True}, now=at(3) + 30)  # the rules loop opened it, at its own minute
    c = calc_periods.migrate_rule(app, rule, WHO, now=ms(4) / 1000)
    [(aid, opened, cleared, _bf)] = rows(app, c)
    assert (opened, cleared) == (at(3) + 30, None) and alarms.list_alarms(app)  # an open alarm still
    assert alarms.evaluate_all(app) == {}  # the rules loop no longer runs it
    write(app, (5, 72.0))
    calc_engine.tick(app, ms(5))
    assert rows(app, c) == [(aid, at(3) + 30, at(5), 0)]  # its own row, closed by the engine at 13:15


def test_a_moved_rule_that_never_fired_has_its_edit_judged_from_the_rules_creation_not_from_the_move(app):
    # QA A4: a moved rule's live range began at the move when it had no faults, so its next version was judged
    # over the minutes since the move (about 12 on the demo) and the diff showed almost nothing
    from baler.single import calc_versions

    write(app, *[(k, 76.0 if k in (1, 2) else 72.0) for k in range(6)])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "cost_per_hour) VALUES ('r1', 'Zone too warm', ?, 'his > 80', 'warning', 1, ?, 'frame', 60, 2.0)",
                     (WARM["targets"], at(0)))
    [rule] = [r for r in alarms.rules(app) if r["id"] == "r1"]
    c = calc_periods.migrate_rule(app, rule, WHO, now=at(4) + 60)  # it never fired: nothing to carry over
    assert rows(app, c) == []
    [rule] = [r for r in alarms.rules(app) if r["id"] == "r1"]
    calc_periods.save_from_rule(app, {**rule, "code": "his > 75"}, WHO)
    for k in (5, 6):
        calc_engine.tick(app, ms(k))
    d = calc_versions.diff(app, c, 2)
    assert d["start"] <= at(0) and d["start_utc"] == "2026-06-01T12:00:00Z"  # judged from the rule's creation
    assert [(p["start"], p["end"]) for p in d["added_periods"]] == [(at(1), at(3))]  # what it would have found



def test_rules_move_to_calcs_over_the_api_and_a_moved_rule_is_edited_and_run_as_its_calc(app):
    import threading

    import requests

    from baler.single.app import make_server

    app.accounts.create_user("a@example.com", "pw-long-enough-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "a@example.com", "password": "pw-long-enough-1"}).json()
        h = {"Authorization": f"Bearer {tok['token']}"}
        body = {"name": "Zone too warm", "filter": WARM["targets"], "code": "his > 75", "form": "frame",
                "lookback_min": 60, "severity": "warning"}
        rid = requests.post(base + "/rules", headers=h, json=body).json()["id"]
        bad = requests.post(base + "/rules/to-calcs", headers=h, json={"ids": 5})  # with a rule to try: was a 500
        assert bad.status_code == 400 and "ids" in bad.json()["error"]
        r = requests.post(base + "/rules", headers=h, json={**body, "filter": ["zone"]})  # was saved as "['zone']"
        assert r.status_code == 400 and "text" in r.json()["error"]
        with app.pool.connection() as conn:  # one saved that way before: refused by name when moved, not a 500
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                         "VALUES ('old', 'Old', '[''zone'']', 'his > 75', 'warning', 1, 0, 'frame', 60)")
        r = requests.post(base + "/rules/to-calcs", headers=h, json={"ids": ["old"]})
        assert r.status_code == 200 and "Old: filter" in r.json()["refused"]["old"]
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM rules WHERE id = 'old'")
        moved = requests.post(base + "/rules/to-calcs", headers=h, json={}).json()["moved"]
        cid = moved[rid]
        assert calcs.get(app, cid)["definition"]["rule_id"] == rid
        r = requests.post(base + "/rules", headers=h, json={**body, "id": rid, "code": "his > 76"}).json()
        # the calc has judged its points (moved with its watermark): the edit waits as version 2, pending,
        # and version 1 runs on until it is accepted (step 3: the diff, then accept)
        assert r["calc"]["version"] == 2 and r["calc"]["state"] == "pending"
        assert calcs.get(app, cid)["version"] == 1 and calcs.get(app, cid)["definition"]["expr"] == "his > 75"
        assert requests.post(base + f"/rules/{rid}/backfill", headers=h, json={}).status_code == 409
        requests.post(base + "/rules", headers=h, json={**body, "id": rid, "code": "his > 76", "enabled": False})
        assert calcs.get(app, cid)["enabled"] is False
        assert requests.delete(base + f"/rules/{rid}", headers=h).status_code == 200
        assert calcs.get(app, cid) is None
    finally:
        srv.shutdown()


HELD = {"id": "h", "name": "Warm an hour", "filter": WARM["targets"], "code": "held(his > 75, 60)", "form": "frame",
        "lookback_min": 60, "severity": "warning"}


def test_a_hold_as_long_as_the_lookback_is_seen_live_and_wherever_a_judged_span_starts(app):
    write(app, *[(k, 76.0) for k in range(13)])  # warm from 12:00, every 15 minutes, to 15:00
    # live, judged at 14:07: warm without a break since 12:00, so held an hour. The read went back exactly the
    # lookback (13:07), its first reading 13:15: 52 minutes, and it was never found while it lasted
    got = alarms.evaluate(app, HELD, now=T0 + 8 * Q + timedelta(minutes=7))
    assert got["ok"] and list(got["matches"]) == [ha.uri_to_ref(ZAT)]
    # replayed from 14:00 or from 12:00, the moments from 14:00 are judged the same: held since 13:00
    whole = alarms.replay(app, HELD, at(0), at(12), step_s=900)["intervals"]
    part = alarms.replay(app, HELD, at(8), at(12), step_s=900)["intervals"]
    assert [x[1:3] for x in whole] == [[at(4), at(12)]] and [x[1:3] for x in part] == [[at(8), at(12)]]


def test_a_hold_longer_than_the_lookback_is_refused(app):
    with pytest.raises(calcs.CalcError, match="lookback"):
        calcs.save(app, {**WARM, "expr": "held(his > 75, 120)", "lookback_min": 60}, WHO)


def test_every_pack_rule_holds_no_longer_than_its_lookback():
    from baler.single import rule_packs

    assert [k for k, r in rule_packs.RULES.items() if alarms.holds_past(r["code"], r["lookback_min"])] == []


def test_a_pack_rule_installed_with_an_older_lookback_moves_with_the_packs_lookback_but_an_edited_one_is_refused(app):
    from baler.single import rule_packs

    spec = rule_packs.RULES["hw_low_dt"]  # held(..., 120): installed while the pack still said 60 minutes
    with app.pool.connection() as conn:
        for rid, code in (("old", spec["code"]), ("edited", spec["code"] + " and True")):
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                         "pack_rule) VALUES (?, ?, ?, ?, 'warning', 1, 0, 'frame', 60, 'hw_low_dt')",
                         (rid, f"HW {rid}", spec["filter"], code))
    got = {r["id"]: r for r in alarms.rules(app)}
    cid = calc_periods.migrate_rule(app, got["old"], WHO, now=at(4))
    d = calcs.get(app, cid)
    assert d["definition"]["lookback_min"] == 120 and "lookback 60 -> 120" in d["versions"][-1]["note"]
    with pytest.raises(calcs.CalcError, match="lookback"):  # its code is the writer's now: theirs to fix
        calc_periods.migrate_rule(app, got["edited"], WHO, now=at(4))


def test_a_sibling_read_hours_ago_is_carried_into_a_frame_that_starts_after_it(app):
    sp = "urn:point:haystack/site/s1.vav1.sp"
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_rec("s1.vav1.sp", point=True, his=True, kind="Number", unit="°F",
                                                   equipRef="@s1.vav1", siteRef="@s1", tz="Toronto", zone=True,
                                                   air=True, temp=True, sp=True))], "site")
    write(app, *[(k, 76.0) for k in range(40)])
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(sp, 70.0, T0, None)])  # its one setpoint reading, ten hours back
    c = calcs.save(app, {**WARM, "expr": "held(his > sib('zone and air and temp and sp') + 3, 30)"}, WHO)["id"]
    rule = calc_periods.rule_of(c, calcs.get(app, c)["definition"])
    # judged from 17:00 the fault is there from its first moment, as judged from noon: 76 > 70 + 3 since 12:30
    got = {a: alarms.replay(app, rule, at(a), at(39), step_s=900)["intervals"] for a in (0, 20)}
    assert got[0][0][1] == at(2)  # held 30 minutes from 12:00
    assert got[0] and got[20] and got[20][0][1] == at(20) and got[20][0][2] == got[0][0][2]


def test_a_value_frozen_after_a_noisy_month_is_flatlined_in_a_years_replay_as_in_a_days(app):
    import numpy as np

    from baler.single import rule_packs

    spec = rule_packs.RULES["sensor_flat"]
    noise = np.random.default_rng(1).normal(0, 300, 96 * 27)  # June 1-27 noisy, frozen from the 28th (one month)
    write(app, *[(k, float(5000 + noise[k])) for k in range(96 * 27)], *[(k, 5123.4) for k in range(96 * 27, 96 * 29)])
    rule = {"id": "f", "name": "flat", "filter": WARM["targets"], "code": spec["code"], "form": "frame",
            "lookback_min": spec["lookback_min"], "severity": "info"}
    whole = alarms.replay(app, rule, at(0), at(96 * 29), step_s=900)["intervals"]
    late = alarms.replay(app, rule, at(96 * 28), at(96 * 29), step_s=900)["intervals"]
    # a 6-hour window ending at reading k holds k-23..k: first all frozen at 2,592 + 23
    assert [r[1:3] for r in whole] == [[at(96 * 27 + 23), at(96 * 29)]]
    assert [r[1:3] for r in late] == [[at(96 * 28), at(96 * 29)]]


def test_a_pack_rule_installed_with_code_the_pack_has_since_fixed_moves_with_the_fixed_code(app):
    from baler.single import rule_packs

    spec = rule_packs.RULES["sensor_flat"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "pack_rule) VALUES ('old', 'Flat', ?, ?, 'info', 1, 0, 'frame', 360, 'sensor_flat')",
                     (spec["filter"], spec["was"][0]))
    [rule] = alarms.rules(app)
    d = calcs.get(app, calc_periods.migrate_rule(app, rule, WHO, now=at(4)))
    assert d["definition"]["expr"] == spec["code"] and "code as the pack has it now" in d["versions"][-1]["note"]


def test_a_point_sparser_than_the_lookback_is_found_silent_from_wherever_a_span_starts(app):
    write(app, *[(k, 72.0) for k in range(0, 192, 8)])  # every 2 hours for 2 days, then nothing
    rule = {"id": "s", "name": "silent", "filter": WARM["targets"], "code": "silent(60)", "form": "frame",
            "lookback_min": 60, "severity": "warning"}
    whole = alarms.replay(app, rule, at(0), at(300), step_s=900)["intervals"]
    late = alarms.replay(app, rule, at(250), at(300), step_s=900)["intervals"]
    # last reading 47:00 (slot 184), usual gap 2 h, so silent past 3 x 2 h: from slot 208 + the step it's judged at
    assert [r[1:3] for r in whole] == [[at(209), at(300)]] and [r[1:3] for r in late] == [[at(250), at(300)]]
    c = calcs.save(app, {**WARM, "name": "silent", "expr": "silent(60)"}, WHO)["id"]
    for k in range(190, 260, 3):
        calc_engine.tick(app, ms(k))
    assert calc_periods.check_identical(app, c, at(0), at(259) + 60)["first_difference"] is None


def test_a_late_delete_is_rejudged_as_far_as_it_reaches(app):
    write(app, *[(k, 72.0) for k in range(192)])  # two days, then silence
    c = calcs.save(app, {**WARM, "name": "silent", "expr": "silent(60)"}, WHO)["id"]
    calc_engine.tick(app, ms(300))
    with app.pool.connection() as conn:
        assert hist.delete_point_range(conn, ZAT, ms(180, 0), ms(191, 0)) == 11
    calc_engine.tick(app, ms(301))
    # the gap left is silent, and the silence after the last reading is judged on the 2 h 45 gap before it now
    assert calc_periods.check_identical(app, c, at(0), at(301) + 60)["first_difference"] is None


def test_a_correction_that_lands_between_the_shared_read_and_a_calcs_pass_is_judged(app):
    write(app, *[(k, 72.0) for k in range(4)])
    a = calcs.save(app, WARM, WHO)["id"]
    b = calcs.save(app, {**WARM, "name": "cold", "expr": "his < 73"}, WHO)["id"]
    calc_engine.tick(app, ms(3))
    write(app, (4, 76.0))
    items = [(c, calcs.get(app, c)["definition"]) for c in (a, b)]
    pre = calc_periods.prepare(app, items, ms(4))
    write(app, (3, 76.0))  # corrected after the batch read it, before the calc's own pass
    for c, d in items:
        calc_periods.run(app, c, d, ms(4), None, pre)
    assert [r[1:3] for r in rows(app, a)] == [(at(3), None)]
    assert calc_periods.check_identical(app, a, at(0), ms(4) / 1000)["first_difference"] is None


def test_the_rules_loop_does_not_keep_a_dead_point_in_fault(app):
    write(app, *[(k, 76.0) for k in range(5)])  # warm, then dead for two days
    rule = {"id": "w", "name": "warm", "filter": WARM["targets"], "code": "his > 75", "form": "frame",
            "lookback_min": 60, "severity": "warning"}
    assert alarms.evaluate(app, rule, now=T0 + 4 * Q)["matches"]
    assert alarms.evaluate(app, rule, now=T0 + 192 * Q)["matches"] == {}  # its last value isn't judged forever


def test_a_batch_stays_good_when_other_calcs_write_their_outputs_in_the_same_pass(app):
    write(app, *[(k, 72.0) for k in range(4)])
    calcs.save(app, {"name": "Zone in C", "targets": "vav and equip", "expr": "(zat - 32) * 5 / 9", "unit": "°C",
                     "inputs": {"zat": {"filter": "zone and air and temp and sensor"}}}, WHO)  # older: runs first
    a = calcs.save(app, WARM, WHO)["id"]
    calcs.save(app, {**WARM, "name": "cold", "expr": "his < 73"}, WHO)
    calc_engine.tick(app, ms(3))
    write(app, (4, 76.0), (3, 72.5))  # a reading, and a correction the ordinary calc rewrites its output for
    n = _count_runs(app)
    calc_engine.tick(app, ms(4))
    assert len(n) == 2  # the ordinary calc, then both rules in one worker: its writes don't make the batch stale
    assert [r[1:3] for r in rows(app, a)] == [(at(4), None)]


def test_a_batch_that_fails_leaves_each_calc_to_run_alone(app, monkeypatch):
    write(app, *[(k, 76.0 if k >= 3 else 72.0) for k in range(4)])
    a = calcs.save(app, WARM, WHO)["id"]
    b = calcs.save(app, {**WARM, "name": "cold", "expr": "his < 73"}, WHO)["id"]
    calc_engine.tick(app, ms(2))
    monkeypatch.setattr(alarms, "replay_many", lambda app, jobs, **k: [{"ok": False, "error": "MemoryError"} for _ in jobs])
    got = calc_engine.tick(app, ms(3))
    assert [g["error"] for g in got] == [None, None] and [r[1:3] for r in rows(app, a)] == [(at(3), None)]
    monkeypatch.setattr(calc_periods, "prepare", lambda *x, **k: 1 / 0)
    write(app, (4, 72.0))
    got = calc_engine.tick(app, ms(4))
    assert [g["error"] for g in got] == [None, None] and [r[1:3] for r in rows(app, a)] == [(at(3), at(4))]
    assert [r[1:3] for r in rows(app, b)][-1] == (at(4), None)


def test_deleting_the_newest_reading_is_judged_again(app):
    write(app, *[(k, 72.0) for k in range(4)], (4, 76.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(4))
    assert [r[1:3] for r in rows(app, c)] == [(at(4), None)]
    with app.pool.connection() as conn:
        assert hist.delete_point_value(conn, ZAT, ms(4, 0))  # the 76 was a bad reading
    calc_engine.tick(app, ms(4, 120))
    assert rows(app, c) == []


def test_a_step_longer_than_15_minutes_is_judged_every_15_minutes_as_replay_judges(app):
    write(app, *[(k, 72.0) for k in range(5)])
    c = calcs.save(app, {**WARM, "step": 3600}, WHO)["id"]
    calc_engine.tick(app, ms(4))  # 13:01
    write(app, (5, 76.0))
    calc_engine.tick(app, ms(5))  # 13:16: no new hour, but 13:15 is a moment it is judged at
    assert [r[1:3] for r in rows(app, c)] == [(at(5), None)]


STALE = {"id": "st", "name": "Not reporting", "filter": WARM["targets"], "code": "silent(60)", "form": "frame",
         "lookback_min": 1440, "severity": "warning"}


def test_an_outage_longer_than_the_lookback_is_judged_the_same_from_wherever_a_span_starts(app):
    # every 15 minutes for two days, nothing for three days, then every 15 minutes again
    write(app, *[(k, 72.0) for k in range(192)], *[(k, 72.0) for k in range(480, 560)])
    whole = alarms.replay(app, STALE, at(0), at(560), step_s=900)["intervals"]
    late = alarms.replay(app, STALE, at(400), at(560), step_s=900)["intervals"]  # starts 2 days into the outage
    # by hand: last reading 191 (23:45 on day 2); more than an hour (4 x its 15-minute gaps) without one from
    # 192 + 4 = 196; until the reading at 480
    assert [x[1:3] for x in whole] == [[at(196), at(480)]]
    assert [x[1:3] for x in late] == [[at(400), at(480)]]


def test_hunting_windows_sit_on_the_clock_so_a_later_start_finds_the_same_episode():
    import numpy as np
    import pandas as pd

    from baler.single import cycling

    t = pd.date_range("2026-06-01", periods=12 * 60, freq="1min", tz="UTC")
    k = np.arange(len(t))
    swing = (k >= 120) & (k < 600)  # a 10-minute swing from 02:00 to 10:00, steady before and after
    s = pd.Series(70 + np.where(swing, 2 * np.sin(2 * np.pi * k / 10), 0.0), index=t)
    whole = cycling.hunting_series(s, 0.3)["episodes"]
    part = cycling.hunting_series(s.iloc[37:], 0.3)["episodes"]  # read from 00:37 instead of 00:00
    assert len(whole) == 1 and [(e["start"], e["end"]) for e in part] == [(e["start"], e["end"]) for e in whole]


def test_a_rule_cannot_be_read_as_an_input_yet(app):
    """calc:<a periods calc> bound to an output point that never exists, so the reading calc computed nothing,
    silently (found building the library pack's fault-hours KPI). Refused at save until the engine reads periods."""
    c = calcs.save(app, WARM, WHO)["id"]
    with pytest.raises(calcs.CalcError, match=rf"input calc:{c}: Zone too warm is a rule \(periods\)"):
        calcs.save(app, {"name": "Warm hours", "targets": "zone and air and temp and sensor",
                         "inputs": {"f": f"calc:{c}"}, "expr": "result = f * 1"}, WHO)



def _moved(app):
    write(app, *[(k, 76.0 if k == 1 else 72.0) for k in range(6)])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "pack_rule) VALUES ('r1', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60, 'zone_warm')",
                     (WARM["targets"],))
    [rule] = [r for r in alarms.rules(app) if r["id"] == "r1"]
    assert alarms.backfill(app, rule, at(0), at(6), step_s=900)["stored"] == 1  # the pack's backfill, by the rules path
    c = calc_periods.migrate_rule(app, rule, WHO, now=ms(5) / 1000)  # its periods become the calc's
    [r] = calc_engine.tick(app, ms(5), only=c)
    assert r["error"] is None and [x[1:3] for x in rows(app, c)] == [(at(1), at(2))]
    return c


def _theirs(app):
    with app.pool.connection() as conn:
        return conn.execute("SELECT count(*) FROM alarms WHERE calc_id IS NULL").fetchone()[0]


def test_a_backfill_of_a_rule_moved_to_a_calc_is_judged_by_the_calc(app):
    # before: the packs' catch-up backfilled a moved rule by the rules path: periods beside the calc's
    # (calc_id NULL), its own backfill removed, and its next judgement there broke
    # UNIQUE (rule_id, point_uri, opened_at): failed every pass, switched off after five (the demo's calc 40)
    c = _moved(app)
    [rule] = [r for r in alarms.rules(app) if r["id"] == "r1"]
    got = alarms.backfill(app, rule, at(0), at(6), step_s=900)
    assert got["ok"] and got["stored"] == 0 and got["calc"] == c and _theirs(app) == 0
    write(app, (1, 77.0))  # late, inside the period: judged again
    for k in (6, 7):
        [r] = calc_engine.tick(app, ms(k), only=c)
        assert r["error"] is None, r["error"]
    assert [x[1:3] for x in rows(app, c)] == [(at(1), at(2))] and _theirs(app) == 0


def test_a_moved_rules_period_stored_beside_the_calcs_is_taken_over(app):
    # what the live demo holds from before the fix: the rule's row at the same moment as the calc's period
    c = _moved(app)
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM alarms WHERE calc_id = ?", (c,))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                     "VALUES ('r1', ?, 'Zone too warm', 'warning', ?, ?, 1)", (ZAT, at(1), at(2)))
    write(app, (1, 77.0))
    for k in (6, 7):
        [r] = calc_engine.tick(app, ms(k), only=c)
        assert r["error"] is None, r["error"]
    assert [x[1:3] for x in rows(app, c)] == [(at(1), at(2))] and _theirs(app) == 0


def test_rules_periods_stored_beside_their_calcs_are_counted_then_taken_over_and_judged_again(app):
    # the live demo's leftovers from before the fix: 195 rows of 24 moved rules, all backfilled; one at a
    # moment the calc never stores stays in fault history unless the calc takes it and judges it again
    c = _moved(app)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                     "VALUES ('r1', ?, 'Zone too warm', 'warning', ?, ?, 1)", (ZAT, at(3), at(4)))
        conn.execute("UPDATE calcs SET enabled = 0, failures = 5, last_error = ? WHERE id = ?",
                     (f"IntegrityError: {calc_periods.STRAY_ERROR}, alarms.point_uri, alarms.opened_at", c))
    dry = calc_periods.strays(app)
    assert (dry["rows"], dry["applied"], _theirs(app)) == (1, False, 1)
    assert [(r["rule"], r["calc"], r["rows"], r["backfilled"]) for r in dry["rules"]] == [("r1", c, 1, 1)]
    assert dry["switched_off"] == [{"calc": c, "name": dry["switched_off"][0]["name"]}]
    got = calc_periods.strays(app, apply=True)
    assert got["applied"] and _theirs(app) == 0 and calcs.get(app, c)["enabled"]
    [r] = calc_engine.tick(app, ms(7), only=c)
    assert r["error"] is None, r["error"]
    assert [x[1:3] for x in rows(app, c)] == [(at(1), at(2))]  # the calc's judgement: at(3) was never a period
    assert calc_periods.strays(app, apply=True) == {"rows": 0, "applied": False, "rules": [], "switched_off": []}


def test_a_calcs_own_period_moved_onto_a_moved_rules_row_takes_it_over(app):
    # the demo's calc 40 again after the first fix: its own period, judged to start earlier, moved onto the
    # moment where the rule's row sat (the update, not the insert): UNIQUE (rule_id, point_uri, opened_at)
    c = _moved(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET opened_at = ? WHERE calc_id = ?", (at(1) + 300, c))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                     "VALUES ('r1', ?, 'Zone too warm', 'warning', ?, ?, 1)", (ZAT, at(1), at(2)))
    write(app, (1, 77.0))  # late, inside the period: judged again
    for k in (6, 7):
        [r] = calc_engine.tick(app, ms(k), only=c)
        assert r["error"] is None, r["error"]
    assert [x[1:3] for x in rows(app, c)] == [(at(1), at(2))] and _theirs(app) == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_a_taken_over_rule_row_is_written_as_the_calcs_own_so_an_open_fault_is_listed(app, legacy):
    # a rules-path row is mostly backfilled=1: reused for the calc's open period it kept that flag, and the
    # alarm list (backfilled = 0) never showed the open fault
    c = _moved(app)
    if legacy:
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                         "VALUES ('r1', ?, 'Zone too warm', 'warning', ?, ?, 1)", (ZAT, at(3), at(4)))
    write(app, *[(k, 76.0) for k in range(3, 8)])
    [r] = calc_engine.tick(app, ms(7), only=c)
    assert r["error"] is None
    assert (at(3), None, 0) in [x[1:] for x in rows(app, c)]


def test_a_calc_period_is_stamped_valid_or_not_when_it_is_stored(app, monkeypatch):
    """The review of b8db0af (LOW 4): calc_periods stamps inputs_valid at insert, as the rules and controller paths
    do (fault_validity), not later from findings.sync; and a period moved to a new start is stamped again."""
    from baler.single import fault_validity

    def late(*_a, **_k):
        raise AssertionError("stamped later, not at insert")

    monkeypatch.setattr(fault_validity, "stamp_pending", late)
    write(app, (0, 72.0), (1, 72.0), (2, 72.0), (3, 76.0))
    c = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(3))
    with app.pool.connection() as conn:
        got = conn.execute("SELECT opened_at, inputs_valid, inputs_why FROM alarms WHERE calc_id = ?", (c,)).fetchall()
    assert got == [(at(3), 1, "its point was reporting when it began")], got
    write(app, (2, 76.0))  # a late correction: the period now starts a moment earlier
    calc_engine.tick(app, ms(4))
    with app.pool.connection() as conn:
        got = conn.execute("SELECT opened_at, inputs_valid FROM alarms WHERE calc_id = ?", (c,)).fetchall()
    assert got == [(at(2), 1)], got
