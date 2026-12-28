"""The operator re-check on 501a5fb (results/accept/operator-501a5fb/report.md), in our own test apps.

OP-1: a fault judged while its inputs were valid is positive evidence, held by a finding on Today and in Since
last shift whatever its unit's state is now; whether the inputs were valid is STORED once per fault period
(alarms.inputs_valid, baler.single.fault_validity) and read, never re-derived from the unit's reporting state. A
fault judged on stale data is still not a building fault (A6).

Written so that what is missing fails on an assertion, not on an import or a KeyError."""

from __future__ import annotations

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    SITE,
    D,
    H,
    _everything,
    alarm,
    app,
    served,
    uri,
    write,
)
from test_single_findings_judgeable import ADMIN, AHU1

from baler.single import findings as fx
from baler.single import findings_morning as fm
from baler.single import history as hist


def _went_quiet(app, at):  # noqa: F811 - fixtures
    """AHU-1 stops reporting at `at` (every point)."""
    with app.pool.connection() as conn:
        for p in AHU1:
            hist.delete_point_range(conn, uri(p), int(at * 1000), int((NOW + D) * 1000))


def _ahu1(app):  # noqa: F811 - fixtures
    return [f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["subject"] == EQ["alpha.ahu1"]]


def _flags(app):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(alarms)")}
        if "inputs_valid" not in cols:
            return None
        return conn.execute("SELECT id, inputs_valid, inputs_why FROM alarms ORDER BY id").fetchall()


def _says_it(app, fid):  # noqa: F811 - fixtures
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    bad = []
    if fid not in [x["id"] for x in m["top"] + m["action_now"]]:
        bad.append(f"not on Today's findings: {m['top']}")
    if fid not in [x["id"] for x in m["marks"]["new"]]:
        bad.append(f"not in Since last shift: {m['marks']}")
    unit = next(u for u in m["units"] if u["equip"] == EQ["alpha.ahu1"])
    if unit["state"] != "not_reporting":  # and Today keeps its own not-reporting line beside the finding
        bad.append(f"the unit's own line: {unit}")
    p = fx.public(app, fx.load(app, fid), ADMIN, NOW)
    sw = p["state_word"].lower()  # #472: a fault not on now whose check can't run says "Cannot be checked now"
    if ("not judged" not in sw and not sw.startswith("cannot be checked now: ")) or "fault now" in sw:
        bad.append(f"state word {p['state_word']!r}")
    assert not bad, bad


def test_a_fault_judged_while_reporting_is_held_after_the_unit_stops(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 9 * H, NOW - 4 * H)  # yesterday's fault, cleared
    _went_quiet(app, NOW - 3 * H)  # then the unit stops reporting, before any sync reads it
    fx.sync(app, NOW)
    got = _ahu1(app)
    assert len(got) == 1, got
    _says_it(app, got[0]["id"])


def test_a_fault_open_as_its_unit_went_quiet_is_held(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    _went_quiet(app, NOW - 3 * H)
    fx.sync(app, NOW)
    got = _ahu1(app)
    assert len(got) == 1, got
    _says_it(app, got[0]["id"])


def test_a_fault_judged_on_stale_data_is_still_not_a_building_fault(app):  # noqa: F811 - fixtures
    _went_quiet(app, NOW - 5 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - H)  # began four hours after the data stopped
    fx.sync(app, NOW)
    assert _ahu1(app) == []
    flags = _flags(app)
    assert flags and flags[0][1] == 0 and flags[0][2].startswith("judged on stale data"), flags


def test_a_fault_an_earlier_sync_dropped_for_its_units_state_is_held_once(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 9 * H, NOW - 4 * H)
    _went_quiet(app, NOW - 3 * H)
    with app.pool.connection() as conn:  # a sync before the fix read it and dropped it
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_alarm_seen', (SELECT max(id) FROM alarms))")
    fx.sync(app, NOW)
    assert len(_ahu1(app)) == 1, _ahu1(app)
    fx.sync(app, NOW + 60)
    assert len(_ahu1(app)) == 1


# ------------------------------------------------------------------ the stored flag


def test_the_flag_is_stored_once_when_a_rule_opens_a_fault_and_never_rewritten(app):  # noqa: F811 - fixtures
    from baler.single import alarms

    rule = {"id": "r-hc", "name": "AHU heating and cooling at once", "severity": "warning"}
    alarms.apply(app, rule, {uri("alpha.ahu1.hv"): "on"}, now=NOW - 60)
    flags = _flags(app)
    assert flags is not None and [(f[1], f[2]) for f in flags] == [(1, "its point was reporting when it began")], flags
    _went_quiet(app, NOW - 3 * H)  # the unit's state now never changes what was stored
    fx.sync(app, NOW + 6 * H)
    assert [(f[1], f[2]) for f in _flags(app)] == [(1, "its point was reporting when it began")]


def test_an_alarm_stored_before_the_flag_is_given_one_from_the_readings_around_it(app):  # noqa: F811 - fixtures
    valid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 9 * H, NOW - 8 * H)
    stale = alarm(app, "r-hc", "alpha.ahu2.dat", NOW + 5 * H, NOW + 6 * H)  # after its data ends at NOW
    with app.pool.connection() as conn:  # the oldest reading of zulu's point is NOW - 3 days
        none = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) VALUES "
                            "('r-hc', ?, 'm', 'warning', ?, ?) RETURNING id",
                            (uri("zulu.ahu1.dat"), NOW - 5 * D, NOW - 5 * D + H)).fetchone()[0]
    fx.sync(app, NOW + 7 * H)
    got = {i: (v, w) for i, v, w in _flags(app) or []}
    assert got.get(valid, (None,))[0] == 1 and got.get(stale, (None,))[0] == 0, got
    assert got.get(none) == (0, "undecided: no reading of its point is stored from before it began"), got
    from baler.single import fault_validity

    assert fault_validity.counts(app) == {"valid": 1, "stale": 1, "undecided": 1, "unstamped": 0}


def test_a_controller_alarm_is_judged_by_the_controller(app):  # noqa: F811 - fixtures
    from baler.single import alarms

    alarms.controller_alarm(app, "demo/alarm", {"to_state": "offnormal", "message": "High discharge temp"},
                            ts=NOW - 60)
    flags = _flags(app)
    assert flags is not None and [(f[1], f[2]) for f in flags] == [(1, "the controller's own alarm")], flags


def test_raising_a_finding_from_a_fault_judged_on_stale_data_is_refused(app):  # noqa: F811 - fixtures
    _went_quiet(app, NOW - 5 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - H)
    try:
        got = fx.raise_finding(app, {"rule_id": "r-hc", "equip": "@" + EQ["alpha.ahu1"]}, OPERATOR, _everything(),
                               now=NOW)
    except fx.FindingError as e:
        got = str(e)
    assert isinstance(got, str) and "stale data" in got, got


def test_fault_history_says_a_fault_judged_on_stale_data_is_not_a_building_fault(app, served):  # noqa: F811
    import requests

    base, h = served
    _went_quiet(app, NOW - 5 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - H, NOW - 0.5 * H)
    fx.sync(app, NOW)
    rows = requests.get(base + "/faults?range=2026-12-20..2026-12-24", headers=h["admin"], timeout=30).json()["rows"]
    mine = [r for r in rows if r["rule_id"] == "r-hc"]
    assert mine and (mine[0].get("inputs") or {}).get("building_fault") is False, mine


def test_since_last_shift_says_a_new_findings_state_in_todays_words(app):  # noqa: F811 - fixtures
    """The review of 26d6670's test_T1 (LOW 5): AHU-1 faults while reporting, then stops. Since last shift's "new"
    line named the finding by number and title only; it says its state as the Today list does."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - H)
    t = NOW + 4 * H
    for p in ("alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, NOW, t)
    fx.sync(app, t)
    (f,) = [x for x in fx.listing(app, _everything(), state="all", now=t) if x["subject"] == EQ["alpha.ahu1"]]
    m = fm.morning(app, ADMIN, SITE["alpha"], t, record=False)
    listed = [x["state_word"] for x in m["top"] + m["action_now"] if x["id"] == f["id"]]
    assert listed and listed[0].startswith("Not judged since"), listed
    new = [x for x in m["marks"]["new"] if x["id"] == f["id"]]
    assert new and new[0].get("state_word") == listed[0], f"Since last shift says what Today says: {new}"
