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
                                                   air=True, temp=True, sp=True, hisMode="cov"))], "site")
    # trended on change of value (hisMode "cov"): its last reading holds STATUS_MAX_AGE_H. Untagged, a reading ten
    # hours back is past a sibling's allowance (the lookback and an hour) and the zone is not judged: the live-judging
    # rule, round-3 review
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
    # by hand: last reading 191 (23:45 on day 2); silent(60) sets this rule's floor to an hour (over 3 x its
    # 15-minute gap): not valid from the step after 191 + 4 = 195, so 196; until the reading at 480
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


# ------------------------------------------------------------------ a late write's reach (round-5 review, MEDIUM 1)
# validity measures a point's usual gap over the 24 h before its last reading, so a sample written late at t moves
# the verdict of every moment whose last reading is in [t, t + 24 h], up to its allowance after it. The dirty span
# reaches validity.horizon(t) (+ the lookback and the frame's hour); before, it reached the next reading.
SIL = {"id": "s", "name": "silent", "filter": WARM["targets"], "code": "silent(60)", "form": "frame",
       "lookback_min": 60, "severity": "warning"}


def _silent_calc(app):
    return calcs.save(app, {**WARM, "name": "silent", "expr": "silent(60)"}, WHO)["id"]


def test_a_late_batch_that_moves_a_points_usual_gap_is_judged_where_it_reaches(app):
    """Case A (reviewer's test_probe_dirty48): hourly for 20 h, quiet 20 h, hourly again; a late batch of the
    15-minute readings in between (slots 16 to 56) makes the usual gap before slot 80 15 minutes, so the reading at
    80 goes stale an hour after it, not 3 hours: the stored periods equal one replay."""
    write(app, *[(k, 72.0) for k in range(0, 81, 4)], *[(k, 72.0) for k in range(160, 200, 4)])
    c = _silent_calc(app)
    calc_engine.tick(app, ms(199))
    write(app, *[(k, 72.0) for k in range(16, 57) if k % 4])
    calc_engine.tick(app, ms(199, 180))
    chk = calc_periods.check_identical(app, c, at(0), at(199) + 60)
    assert chk["ok"] and chk["first_difference"] is None, chk


def test_a_late_batch_reaches_past_a_day_on_a_six_hourly_point(app):
    """Case B: every 6 h for two days, then quiet two days; a late batch of 15-minute readings at slots 97 to 140
    (about 35 h) leaves the last sample at slot 192 (48 h) but changes its usual gap, so its verdict moves more than
    a day after the batch: the stored periods equal one replay."""
    write(app, *[(k, 72.0) for k in range(0, 193, 24)], *[(k, 72.0) for k in range(400, 420, 4)])
    c = _silent_calc(app)
    calc_engine.tick(app, ms(419))
    write(app, *[(k, 72.0) for k in range(97, 141) if k % 24])
    calc_engine.tick(app, ms(419, 180))
    chk = calc_periods.check_identical(app, c, at(0), at(419) + 60)
    assert chk["ok"] and chk["first_difference"] is None, chk


SEEDS = (1, 2, 3, 4, 5, 6)
ZATSP = "urn:point:haystack/site/s1.vav1.zatsp"
RECS_SP = RECS + [_rec("s1.vav1.zatsp", point=True, his=True, kind="Number", unit="°F", equipRef="@s1.vav1",
                       siteRef="@s1", tz="Toronto", zone=True, air=True, temp=True, sp=True)]
ABOVE_SP = {**WARM, "name": "above its setpoint", "expr": "his.gt(sib('zone and air and temp and sp'))"}


def _sp_app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS_SP], "site")
    return a


def _put(app, uri, samples):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri, v, datetime.fromtimestamp(k, timezone.utc), None) for k, v in samples])


def test_a_late_correction_of_a_sib_input_is_judged_again(tmp_path):
    """Round-6 follow-up: a late write to a point a calc reads but doesn't target (here its sib() setpoint) makes
    the calc dirty over that point's reach, from the points the engine read (calc_read_points), not a parse of its code.
    The zone at 72 °F every 15 minutes, its setpoint 74 °F: never above it. The setpoint for hours 2 to 4 is
    corrected late to 70 °F: the zone was above its setpoint there, and the stored periods equal one replay (before,
    only a write to the zone itself was looked at: nothing was judged again)."""
    a = _sp_app(tmp_path)
    try:
        t0 = T0.timestamp()
        _put(a, ZAT, [(t0 + k * 900, 72.0) for k in range(48)])
        _put(a, ZATSP, [(t0 + k * 900, 74.0) for k in range(48)])
        c = calcs.save(a, ABOVE_SP, WHO)["id"]
        calc_engine.tick(a, ms(48))
        assert rows(a, c) == []
        _put(a, ZATSP, [(t0 + k * 900, 70.0) for k in range(8, 16)])
        calc_engine.tick(a, ms(48, 300))
        chk = calc_periods.check_identical(a, c, t0, at(48))
        assert chk["ok"] and chk["replay"] == 1 and chk["first_difference"] is None, chk
    finally:
        a.close()


@pytest.mark.parametrize("seed", SEEDS)
def test_late_batches_judged_incrementally_equal_one_replay(tmp_path, seed, monkeypatch):
    """Property: a zone temperature and its setpoint, each at random cadences (5 minutes to 6 hours, with
    outages), judged as they come; then random late batches (inserts at a cadence of their own, corrections,
    deletes) anywhere in the past, on the target or on the setpoint the calc reads through sib() (every other
    batch), a pass after each. The periods stored incrementally equal one replay over the whole range
    (check_identical, no first_difference) for silent(60), the pack's silent(), a threshold on the target
    (his > 75) and the zone above its setpoint."""
    import random

    import read_trace

    traced = read_trace.trace(monkeypatch)  # and every read through the one read path (round 7, L4)
    rng = random.Random(seed)
    a = _sp_app(tmp_path)
    try:
        t0, days = T0.timestamp(), 4
        end = t0 + days * 86400
        cads = (300, 900, 1800, 3600, 3 * 3600, 6 * 3600)
        vals = {ZAT: (72.0, 76.0), ZATSP: (70.0, 74.0, 78.0)}

        def series():
            t, out = t0, {}
            while t < end:
                cad = rng.choice(cads)
                for _ in range(rng.randint(2, 24)):
                    out[t] = rng.choice(vals[u])
                    t += cad
                if rng.random() < 0.3:
                    t += rng.choice((3, 8, 20, 30)) * 3600  # an outage
            return {k: v for k, v in out.items() if k < end}

        last = {}
        for u in (ZAT, ZATSP):
            base = series()
            _put(a, u, sorted(base.items()))
            last[u] = max(base)
        cs = [calcs.save(a, {**WARM, "name": "silent 60", "expr": "silent(60)"}, WHO)["id"],
              calcs.save(a, {**WARM, "name": "silent", "expr": "silent()"}, WHO)["id"],
              calcs.save(a, {**WARM, "name": "warm"}, WHO)["id"],
              calcs.save(a, ABOVE_SP, WHO)["id"]]
        now = end + 120
        calc_engine.tick(a, int(now * 1000))
        for i in range(6):
            u = ZATSP if i % 2 else ZAT
            lo = rng.uniform(t0, last[u] - 3600)
            hi = min(last[u] - 1, lo + rng.uniform(1, 30) * 3600)
            op = rng.choice(("insert", "correct", "delete"))
            if op == "insert":  # a stretch the source sends late, at a cadence of its own
                cad = rng.choice(cads[:4])
                _put(a, u, [(k, rng.choice(vals[u])) for k in range(int(lo), int(hi), cad)])
            else:
                with a.pool.connection() as conn:
                    ts, _v = hist.read_arrays(conn, u, int(lo * 1000))
                got = [int(x) for x in ts if lo * 1000 <= x <= hi * 1000]
                pick = rng.sample(got, min(len(got), rng.randint(1, 12)))
                if op == "correct":
                    _put(a, u, [(x / 1000, rng.choice(vals[u])) for x in pick])
                else:
                    with a.pool.connection() as conn:
                        for x in pick:
                            hist.delete_point_value(conn, u, x)
            now += 900
            calc_engine.tick(a, int(now * 1000))
        for c in cs:
            chk = calc_periods.check_identical(a, c, t0, now - 60)
            assert chk["ok"] and chk["first_difference"] is None, (seed, c, chk)
        read_trace.check(traced)
    finally:
        a.close()


# ------------------------------------------------------------------ the cadence grid, through the engine (round 7)
# test_validity.py walks every cell of cadence x jitter x count x age in validity alone; here a seeded sample of the
# same cells runs through the engine: judged as the point ages, a late batch, and the stored periods against one
# replay. Every corner each run, and 8 random cells, the seed in the test id (VALIDITY_GRID_SEED repeats a run).
import os as _os
import random as _random
import time as _time

from test_validity import CADENCES, COUNTS, JITTERS, AGES_ABS, AGES_X, expected_allowance, stream

# Every xdist worker of one run must pick the same seed (it is in the test ids): they share
# PYTEST_XDIST_TESTRUNUID; the clock is only the fallback for a run without workers.
_RUN = _os.environ.get("PYTEST_XDIST_TESTRUNUID")
GRID_SEED = int(_os.environ.get("VALIDITY_GRID_SEED") or (int(_RUN, 16) if _RUN else int(_time.time())) % 100000)
_CORNERS = [(c, j, n) for c in (CADENCES[0], CADENCES[-1]) for j in JITTERS for n in (COUNTS[0], COUNTS[-1])]
_ALL = [(c, j, n) for c in CADENCES for j in JITTERS for n in COUNTS]
_SAMPLE = _CORNERS + _random.Random(GRID_SEED).sample([x for x in _ALL if x not in _CORNERS], 8)


@pytest.mark.parametrize("cell", _SAMPLE, ids=[f"seed{GRID_SEED}-{c}s-j{j:g}-n{n}" for c, j, n in _SAMPLE])
def test_the_cadence_grid_judged_incrementally_equals_one_replay(app, cell, monkeypatch):
    """A point at a cadence (30 s to 30 days, with or without 10% jitter) with 1 to 25 readings, judged at each age
    of the grid (0.5 to 3 times its allowance, 3 days, 2 weeks, 60 days), with a late write (an insert, a correction
    or a delete) among its readings part way: silent() and a threshold judged incrementally equal one replay."""
    _grid_cell(app, cell, GRID_SEED, monkeypatch)


def test_a_late_reading_before_the_first_judged_moment_is_inside_the_calcs_range(app, monkeypatch):
    """Round 11b (grid seed 7966, cell 3600 s, no jitter, 1 reading): one reading at 12:00 (76, a fault), then a
    late one at 11:15:57 (76), before the calc's first judged moment (12:00, its first reading). The late span judged
    from 11:00 and stored the fault from 11:30, but the calc's range ('*' start) stayed at 12:00, so one replay of
    its range (from 12:00) gave a period from 12:00: the stored and the replayed differed. A fresh calc over both
    readings starts at 11:15 and finds the fault from 11:30, so the range is what was wrong: it now starts where a
    span was judged, and the stored periods equal one replay. Fixed here, outside the random grid."""
    _grid_cell(app, (3600, 0.0, 1), 7966, monkeypatch)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, s.start_ts FROM calcs c JOIN calc_spans s ON s.calc_id = c.id "
                            "AND s.target = '*'").fetchall()
    for cid, start in rows:
        assert all(s >= start for _u, s, _e in calc_periods.stored(app, cid)), (cid, start, calc_periods.stored(app, cid))



def _range_holds_what_is_stored(app, c, now_k):
    with app.pool.connection() as conn:
        start = conn.execute("SELECT start_ts FROM calc_spans WHERE calc_id = ? AND target = '*'", (c,)).fetchone()[0]
    assert all(s >= start for _u, s, _e in calc_periods.stored(app, c)), (start, calc_periods.stored(app, c))  # (b)
    chk = calc_periods.check_identical(app, c, start, at(now_k))  # (a) one replay of the range is what is stored
    assert chk["ok"] and chk["first_difference"] is None, chk
    return start


def test_a_late_correction_long_before_a_capped_range_judges_nothing_outside_it(app):
    """Round 11c review, HIGH-2 (reviewer's probe on 4bfe532): history_days 5, so the range starts on day 15; a
    late correction on day 2 judged a span from day 2, and the range start was moved back over the unjudged days
    between (day 2.04): one replay of the range gave 37 periods against 12 stored. A late span before the range
    that doesn't reach it, and lies before the history the calc asks for, is not judged: the range stays, and
    nothing is stored before it."""
    n = 20 * 96  # 20 days of 15-minute readings, a fault every other 6 hours
    write(app, *[(k, 76.0 if (k // 24) % 2 else 72.0) for k in range(n)])
    c = calcs.save(app, {**WARM, "history_days": 5}, WHO)["id"]
    calc_engine.tick(app, ms(n))
    s0 = _range_holds_what_is_stored(app, c, n)
    before = calc_periods.stored(app, c)
    write(app, (96 * 2 + 5, 76.0))  # a correction on day 2, long before the range (day 15)
    calc_engine.tick(app, ms(n + 1))
    assert _range_holds_what_is_stored(app, c, n + 1) == s0
    assert calc_periods.stored(app, c) == before


def test_a_backfill_before_a_calcs_first_reading_inside_its_history_grows_the_range_without_a_gap(app):
    """Round 11c: a calc's range starts at its points' first reading (day 10, inside its 30 days); a backfill on
    day 3 is inside the history it asks for but its span ends before the range. It is judged from there up to the
    range, so the range grows to it with no unjudged gap, and one replay of the range is what is stored."""
    n = 12 * 96
    write(app, *[(k, 76.0 if (k // 24) % 2 else 72.0) for k in range(10 * 96, n)])
    c = calcs.save(app, {**WARM, "history_days": 30}, WHO)["id"]
    calc_engine.tick(app, ms(n))
    s0 = _range_holds_what_is_stored(app, c, n)
    write(app, *[(k, 76.0) for k in range(3 * 96, 3 * 96 + 8)])  # two hours of fault on day 3
    calc_engine.tick(app, ms(n + 1))
    s1 = _range_holds_what_is_stored(app, c, n + 1)
    assert s1 < s0 and s1 <= at(3 * 96)
    assert any(s < s0 for _u, s, _e in calc_periods.stored(app, c))  # the backfill's fault is judged and stored

def _grid_cell(app, cell, seed, monkeypatch):
    import read_trace

    GRID_SEED = seed  # noqa: N806 - the grid's seed for this cell
    traced = read_trace.trace(monkeypatch)  # and every read through the one read path (round 7, L4)
    cad, jit, n = cell
    rng = _random.Random(GRID_SEED * 1000 + int(cad) + n)
    t_last = at(0) + 400 * 86400  # room before it for 25 readings 30 days apart
    times = stream(cad, jit, n, seed=GRID_SEED, end=t_last)
    vals = [rng.choice((72.0, 76.0)) for _ in times]
    _put(app, ZAT, list(zip(times, vals)))
    cs = [calcs.save(app, {**WARM, "name": "silent", "expr": "silent()", "history_days": 800}, WHO)["id"],
          calcs.save(app, {**WARM, "name": "warm", "history_days": 800}, WHO)["id"]]
    allow = expected_allowance(times)
    ages = sorted({x * allow for x in AGES_X} | set(AGES_ABS))
    late_at = rng.randrange(1, len(ages))
    for i, age in enumerate(ages):
        if i == late_at:
            x = rng.uniform(times[0] - cad, t_last)
            op = rng.choice(("insert", "correct", "delete")) if n > 1 else "insert"
            if op == "insert":
                _put(app, ZAT, [(x, rng.choice((72.0, 76.0)))])
            else:
                near = min(times, key=lambda y: abs(y - x))
                if op == "correct":
                    _put(app, ZAT, [(near, 148.0 - vals[times.index(near)])])
                else:
                    with app.pool.connection() as conn:
                        hist.delete_point_value(conn, ZAT, int(round(near * 1000)))
        calc_engine.tick(app, int((t_last + age + 120) * 1000))
    end = int(t_last + ages[-1]) + 60  # whole seconds: a replay's end is read back to the microsecond
    for c in cs:
        with app.pool.connection() as conn:
            start = conn.execute("SELECT start_ts FROM calc_spans WHERE calc_id = ? AND target = '*'", (c,)).fetchone()
        chk = calc_periods.check_identical(app, c, start[0] if start else times[0], end)
        assert chk["ok"] and chk["first_difference"] is None, (cell, GRID_SEED, c, chk)
    read_trace.check(traced)


def test_a_long_dead_polled_point_stays_not_reporting(app):
    """Round 7 (H1; the reviewer's probe): every 15 minutes for 2 days, then dead, judged live every 2 hours for 6
    days. Its fault stays open (it closed once its last reading was more than 60 h back: LEARNING, read from a fixed
    window back), and the stored periods equal one replay."""
    write(app, *[(k, 72.0) for k in range(192)])
    c = calcs.save(app, {**WARM, "name": "silent", "expr": "silent()"}, WHO)["id"]
    for k in range(192, 192 + 96 * 6, 8):
        calc_engine.tick(app, ms(k))
    r = rows(app, c)
    assert r and r[-1][2] is None, r
    chk = calc_periods.check_identical(app, c, at(0), at(192 + 96 * 6 - 8) + 60)
    assert chk["ok"] and chk["first_difference"] is None, chk


def test_a_daily_meter_with_jitter_is_held_36_hours_then_not_reporting(app):
    """Round 7 (H2; the reviewer's probe): a reading every 24 h 5 min for 9 days, then none: held 1.5 x its day
    (36.1 h), then one fault (it was LEARNING for ever: no two readings in 24 h)."""
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(ZAT, 72.0, datetime.fromtimestamp(at(0) + i * (86400 + 300), timezone.utc), None)
                                       for i in range(10)])
    last = at(0) + 9 * (86400 + 300)
    rule = {"id": "s", "name": "silent", "filter": WARM["targets"], "code": "silent()", "form": "frame",
            "lookback_min": 1440, "severity": "warning"}
    res = alarms.replay(app, rule, at(0), last + 10 * 86400, step_s=900)
    iv = [(x[1] - last) / 3600 for x in res["intervals"]]
    assert len(iv) == 1 and 36.0 < iv[0] <= 36.5, (iv, res.get("not_judged_points"))


# ------------------------------------------------------------------ read sets fail toward recompute (round 7, M1, M2)
def _forget_all_read_sets(a):
    with a.pool.connection() as conn:  # an install upgraded from 7c1c584 (its calc_reads dropped), or a table made fresh
        for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                                 "('calc_reads', 'calc_read_sets', 'calc_read_points')").fetchall():
            conn.execute(f"DELETE FROM {t}")


def _read_set(a, c):
    """The live read set recorded for what calc `c` is judged as now (None: unknown)."""
    d = calcs.get(a, c)["definition"]
    with a.pool.connection() as conn:
        return calc_periods.reads_of(conn, c, calc_periods.judgment_id(a, c, d))


def test_with_no_read_set_recorded_a_late_write_to_any_point_rejudges(tmp_path):
    """M1 (the reviewer's probe): a calc with no read set recorded for what it is judged as (an upgrade, a table made
    fresh) counts as reading every point: a late correction of its sib() setpoint is judged again, and the stored
    periods equal one replay (with an empty set it was missed: replay 1, stored 0)."""
    a = _sp_app(tmp_path)
    try:
        t0 = T0.timestamp()
        _put(a, ZAT, [(t0 + k * 900, 72.0) for k in range(48)])
        _put(a, ZATSP, [(t0 + k * 900, 74.0) for k in range(48)])
        c = calcs.save(a, ABOVE_SP, WHO)["id"]
        calc_engine.tick(a, ms(48))
        _forget_all_read_sets(a)
        _put(a, ZATSP, [(t0 + k * 900, 70.0) for k in range(8, 16)])
        calc_engine.tick(a, ms(48, 300))
        chk = calc_periods.check_identical(a, c, t0, at(48))
        assert chk["ok"] and chk["replay"] == 1 and chk["first_difference"] is None, chk
        assert ZATSP in (_read_set(a, c) or [])  # and judged once, its set is known again
    finally:
        a.close()


def test_a_staged_version_that_reads_a_new_input_judges_its_late_write(tmp_path):
    """M2 (the reviewer's probe): version 1 reads the zone only; version 2, staged beside it, reads its sib()
    setpoint. A late correction of the setpoint while it is staged is judged by the staged version (its own read
    set), so once accepted the stored periods equal one replay (they missed it: the live set was version 1's)."""
    from baler.single import calc_versions

    a = _sp_app(tmp_path)
    try:
        t0 = T0.timestamp()
        _put(a, ZAT, [(t0 + k * 900, 72.0) for k in range(48)])
        _put(a, ZATSP, [(t0 + k * 900, 74.0) for k in range(48)])
        c = calcs.save(a, WARM, WHO)["id"]
        calc_engine.tick(a, ms(48))
        v = calcs.save(a, {**ABOVE_SP, "id": c}, WHO)["version"]
        for k in range(4):
            calc_versions.stage_tick(a, ms(48, 180 + 60 * k))
        _put(a, ZATSP, [(t0 + k * 900, 70.0) for k in range(8, 16)])
        for k in range(4):
            calc_versions.stage_tick(a, ms(48, 600 + 60 * k))
        calc_versions.accept(a, c, v, WHO)
        calc_engine.tick(a, ms(48, 900))
        calc_engine.tick(a, ms(49, 900))
        chk = calc_periods.check_identical(a, c, t0, at(48))
        assert chk["ok"] and chk["replay"] == 1 and chk["first_difference"] is None, chk
    finally:
        a.close()


def test_a_late_write_after_an_accept_is_judged_before_the_new_live_set_is_recorded(tmp_path):
    """M2: an accept makes the live read set unknown (what the staged version read says nothing of it live); a late
    correction of the setpoint right after it, before any live pass, is judged, and the stored periods equal one
    replay; the next pass records the live set."""
    from baler.single import calc_versions

    a = _sp_app(tmp_path)
    try:
        t0 = T0.timestamp()
        _put(a, ZAT, [(t0 + k * 900, 72.0) for k in range(48)])
        _put(a, ZATSP, [(t0 + k * 900, 74.0) for k in range(48)])
        c = calcs.save(a, WARM, WHO)["id"]
        calc_engine.tick(a, ms(48))
        v = calcs.save(a, {**ABOVE_SP, "id": c}, WHO)["version"]
        for k in range(4):
            calc_versions.stage_tick(a, ms(48, 180 + 60 * k))
        calc_versions.accept(a, c, v, WHO)
        before = _read_set(a, c) if hasattr(calc_periods, "judgment_id") else "no read sets by what it is judged as"
        _put(a, ZATSP, [(t0 + k * 900, 70.0) for k in range(20, 28)])
        calc_engine.tick(a, ms(48, 900))
        chk = calc_periods.check_identical(a, c, t0, at(48))
        assert chk["ok"] and chk["replay"] == 1 and chk["first_difference"] is None, chk
        assert before is None  # unknown after the accept
        assert ZATSP in (_read_set(a, c) or [])
    finally:
        a.close()


def test_a_change_of_value_targets_equipment_mate_deleted_late_is_judged_again(tmp_path):
    """The reviewer's probe: a change-of-value zone temperature (one reading, holding steady) and its equipment-mate
    reporting every 15 minutes for 3 days; the mate's readings for 20 hours on day 2 deleted late: the zone was
    not reporting there (24 h, then its equipment quiet), and the stored periods equal one replay. The mate is in
    the read set whether or not a pass needed it (alarms._mates)."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [dict(r) for r in RECS_SP]
    for r in recs:
        if r["id"]["val"] == "s1.vav1.zat":
            r["hisMode"] = "cov"
    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    try:
        t0 = T0.timestamp()
        _put(a, ZAT, [(t0, 72.0)])
        _put(a, ZATSP, [(t0 + k * 900, 74.0) for k in range(288)])
        c = calcs.save(a, {**WARM, "name": "silent", "expr": "silent()"}, WHO)["id"]
        calc_engine.tick(a, ms(288))
        with a.pool.connection() as conn:
            hist.delete_point_range(conn, ZATSP, ms(120, 0), ms(200, 0))
        calc_engine.tick(a, ms(288, 300))
        chk = calc_periods.check_identical(a, c, t0, at(288))
        assert chk["ok"] and chk["replay"] >= 1 and chk["first_difference"] is None, chk
    finally:
        a.close()


def test_a_site_validity_change_rejudges_what_is_stored(app):
    """L1 (the reviewer's probe): a 15-minute point for a day, then quiet; judged by silent() with the site's default
    2 h floor (a fault from the first step more than 2 h after its last reading). The site's validity floor set to 10 h: what is stored is
    judged again, as a parameter change is (the effective validity settings are part of each target's judgement:
    calc_periods.ident_hash), and equals one replay (the fault from 2 h was kept)."""
    from baler.single import site_settings

    write(app, *[(k, 72.0) for k in range(96)])
    c = calcs.save(app, {**WARM, "name": "silent", "expr": "silent()"}, WHO)["id"]
    calc_engine.tick(app, ms(120))
    assert [x[1] for x in rows(app, c)] == [at(104)]  # the first step more than 2 h after its last reading
    site_settings.put(app, {"validity": {"floor_minutes": 600}}, WHO)
    calc_engine.tick(app, ms(121))
    chk = calc_periods.check_identical(app, c, at(0), at(121) + 60)
    assert chk["ok"] and chk["first_difference"] is None, chk
    assert rows(app, c) == []  # 10 h after its last reading is past the end judged


def test_an_episodic_calcs_extra_reach_is_its_own_validity_settings_allowance(app):
    """L7: an episodic calc's late span reaches one allowance past the horizon, the allowance its point's reading
    there has with the validity settings its judgements used (recorded with its reads), not a floor parsed from its
    code: silent(minutes=6000) (100 h) as a keyword, which the regex missed (it reached 36 h past a day on)."""
    write(app, *[(k, 72.0) for k in range(96 * 10)])
    c = calcs.save(app, {**WARM, "name": "cycling or silent",
                         "expr": "short_cycles(min_on=600, min_off=300) | silent(minutes=6000)"}, WHO)["id"]
    calc_engine.tick(app, ms(96 * 10))
    write(app, (192, 73.0))  # a late correction on day 2
    d = calcs.get(app, c)["definition"]
    now = at(96 * 10) + 300
    spans = calc_periods._spans(app, c, d, calc_periods.points(app, d), now)[0]
    upto = at(192 + 21)  # its horizon: the 21st reading after the write (validity.N_GAPS + 1)
    want = upto + 3600 + calc_periods.PAD_S + 100 * 3600
    assert max(b for a, b in spans if a <= at(192)) >= want, (spans, want)  # the span the late write starts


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
