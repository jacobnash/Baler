"""OP-1, a fault period opened on stale data that goes on once its inputs are valid (review of 26d6670, HIGH 1).

A frame rule with a long lookback carries a point's last value forward, so it can open a fault while the point
is stale: that period is stored judged on stale data (fault_validity), not a building fault. When the point
reports again and the same fault is still matching, the period is SPLIT at that evaluation: the stale part is
closed (cleared_why 'split', which is no clear) and a new period, judged on valid inputs, goes on from there. It is
a building fault from its first valid evaluation, never earlier. The split is not "cleared and came back": a
fixed finding whose fault was on throughout persists, it does not recur.

Written so that what is missing fails on an assertion, not on an import or a KeyError."""

from __future__ import annotations

from datetime import datetime, timezone

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    D,
    H,
    alarm,
    app,
    rules_ran,
    uri,
    write,
)
from test_single_findings_judgeable import ADMIN

from baler.single import alarms as al
from baler.single import findings as fx

LONG = {"id": "r-long", "name": "Valve open long", "filter": "heat and valve and cmd", "code": "held(his.gt(10), 30)",
        "form": "frame", "lookback_min": 300, "severity": "warning"}
OTHERS = ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv")


def _rule(app, rule):  # noqa: F811 - fixtures
    # Merge into sn-audit: the rules' validity (site setting `validity`, 120 min floor by default) withholds judgement
    # on a reading older than its allowance, so with the defaults no period opens on the carried values these tests
    # are about (none is a building fault, by not being judged). A 10 h floor lets the frame judge them as it did
    # here, so a period IS opened on stale data and fault_validity's flag and the split are what is tested.
    from baler.single import site_settings

    site_settings.put(app, {"validity": {"floor_minutes": 600, "factor": 3}}, "admin")
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, form, lookback_min) VALUES "
                     "(?,?,?,?,0,'frame',?)", (rule["id"], rule["name"], rule["filter"], rule["code"],
                                               rule["lookback_min"]))
    rules_ran(app)


def _run(app, rule, t):  # noqa: F811 - fixtures
    """One rules pass at t, then the findings sync a minute later."""
    r = al.evaluate(app, rule, now=datetime.fromtimestamp(t, timezone.utc))
    assert r.get("ok"), r
    al.apply(app, rule, r["matches"], now=t)
    fx.sync(app, t + 60)


def _rows(app, rule_id):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(alarms)")}
        why = "cleared_why" if "cleared_why" in cols else "NULL"
        cont = "continues" if "continues" in cols else "NULL"
        return [dict(zip(("id", "point", "opened", "cleared", "valid", "why", "cleared_why", "continues"), r))
                for r in conn.execute(f"SELECT id, point_uri, opened_at, cleared_at, inputs_valid, inputs_why, {why}, "
                                      f"{cont} FROM alarms WHERE rule_id = ? ORDER BY id", (rule_id,))]


def _findings(app, rule_id):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        return [fx.load(app, i) for (i,) in conn.execute("SELECT id FROM findings WHERE rule_id = ?", (rule_id,))]


def test_a_fault_opened_on_stale_data_that_goes_on_once_data_is_back_is_a_building_fault_from_then(app):  # noqa: F811
    """test_S2's shape: hv's last reading is at NOW; at NOW+3h the rule opens on its carried value (stale)."""
    _rule(app, LONG)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t0 = NOW + 3 * H
    _run(app, LONG, t0)
    assert _findings(app, "r-long") == [], "a fault judged on stale data is not a building fault"
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)  # data back, the fault still on
    for k in range(1, 4):
        _run(app, LONG, t0 + k * H)
    got = _findings(app, "r-long")
    rows = _rows(app, "r-long")
    assert len(got) == 1, f"a fault on valid data for 3 h is never a building fault: {rows}"
    assert got[0]["first_seen"] == t0 + H, "a building fault from its first valid evaluation, never earlier"
    stale, valid = rows
    assert (stale["valid"], stale["cleared"]) == (0, t0 + H) and stale["why"].startswith("judged on stale data")
    assert (stale["cleared_why"] or "").startswith("split"), "the split is marked as no clear"
    assert (valid["valid"], valid["opened"], valid["cleared"], valid["continues"]) == (1, t0 + H, None, stale["id"])


def _fixed_long(app):  # noqa: F811 - fixtures
    """A finding from a valid fault (NOW-2d), cleared and marked fixed; hv in fault again (55) from NOW-1h until
    its last reading at NOW, never judged in that hour."""
    _rule(app, LONG)
    write(app, "alpha.ahu1.hv", NOW - 3 * D, NOW, value=lambda t: 55.0 if t < NOW - 2 * D + 2 * H or t >= NOW - H
          else 0.0)
    _run(app, LONG, NOW - 2 * D + H)
    (f,) = _findings(app, "r-long")
    _run(app, LONG, NOW - 2 * D + 4 * H)
    assert not fx.load(app, f["id"])["occurring"]
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW - 2 * D + 5 * H)
    return f["id"]


def test_a_recurrence_opened_during_a_gap_reopens_once_data_is_back_and_the_fault_goes_on(app):  # noqa: F811
    """test_D's shape: every point of AHU-1 stops at NOW; the rule opens on hv's carried value at NOW+3h."""
    fid = _fixed_long(app)
    _run(app, LONG, NOW + 3 * H)
    assert fx.load(app, fid)["state"] == "fixed", "a fault judged on stale data reopens nothing"
    for p in ("alpha.ahu1.hv",) + OTHERS:
        write(app, p, NOW + 3 * H + 600, NOW + 2 * D)
    _run(app, LONG, NOW + 4 * H)
    f = fx.load(app, fid)
    assert f["state"] == "recurred", f"a recurrence on valid data once it is back: {_rows(app, 'r-long')}"
    assert f["recurrences"] == 1


def test_a_recurrence_opened_while_only_the_flagged_point_is_quiet_reopens_once_it_is_back(app):  # noqa: F811
    """test_D3's shape: only hv stops; the other points of AHU-1 go on reporting."""
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    fid = _fixed_long(app)
    _run(app, LONG, NOW + 3 * H)
    assert fx.load(app, fid)["state"] == "fixed"
    write(app, "alpha.ahu1.hv", NOW + 3 * H + 600, NOW + 2 * D)
    _run(app, LONG, NOW + 4 * H)
    assert fx.load(app, fid)["state"] == "recurred", _rows(app, "r-long")


VALVES = {**LONG, "id": "r-valves", "name": "Valve open long (any valve)", "filter": "valve and cmd"}


def test_the_split_is_no_clear_a_fault_on_throughout_since_the_fix_persists(app):  # noqa: F811
    """hv in fault and reporting throughout; cv in fault, stopped at NOW-8h. At NOW-5h the rule opens on both (cv
    carried: stale). Fixed at NOW-4h with the fault still on. cv reports again from NOW-3h, still in fault: its
    period is split at NOW-2h. The fault was on continuously since before the fix: it persists, it never recurs."""
    _rule(app, VALVES)
    write(app, "alpha.ahu1.hv", NOW - 3 * D, NOW + D)
    with app.pool.connection() as conn:
        from baler.single import history as hist

        hist.delete_point_range(conn, uri("alpha.ahu1.cv"), int((NOW - 8 * H) * 1000), int((NOW + D) * 1000))
    _run(app, VALVES, NOW - 5 * H)
    (f,) = _findings(app, "r-valves")
    assert {r["point"]: r["valid"] for r in _rows(app, "r-valves")} == {uri("alpha.ahu1.hv"): 1, uri("alpha.ahu1.cv"): 0}
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW - 4 * H)
    write(app, "alpha.ahu1.cv", NOW - 3 * H, NOW + D)
    _run(app, VALVES, NOW - 2 * H)
    _run(app, VALVES, NOW - H)
    rows = _rows(app, "r-valves")
    cont = [r for r in rows if r["point"] == uri("alpha.ahu1.cv") and r["valid"] == 1]
    assert cont and cont[0]["opened"] == NOW - 2 * H, f"cv's fault goes on judged on valid inputs: {rows}"
    with app.pool.connection() as conn:
        held = {a for (a,) in conn.execute("SELECT alarm_id FROM finding_occurrences WHERE finding_id = ?", (f["id"],))}
    assert cont[0]["id"] in held, "the valid part is the finding's"
    got = fx.load(app, f["id"])
    assert (got["state"], got["recurrences"]) == ("fixed", 0), "the split is not cleared-then-returned"
    word = fx.public(app, got, ADMIN, NOW - H + 120)["state_word"]
    assert "fault still showing" in word and "cooling valve" in word, word


def test_a_fault_opened_on_stale_data_that_clears_before_data_is_back_never_becomes_a_finding(app):  # noqa: F811
    """AHU-2's DAT and Zulu's DAT stop at NOW; the rule opens on both carried values at NOW+3h. AHU-2's clears
    (its carried value runs out) before its data is back, in no fault: never a finding, and never split. Zulu's
    goes on once its data is back: a finding from then."""
    dat = {**LONG, "id": "r-dat", "name": "DAT high long", "filter": "discharge and air and temp and sensor"}
    _rule(app, dat)
    write(app, "alpha.ahu1.dat", NOW, NOW + 2 * D, value=lambda t: 0.0)  # reporting, in no fault
    _run(app, dat, NOW + 3 * H)
    write(app, "zulu.ahu1.dat", NOW + 3 * H + 600, NOW + 2 * D)
    _run(app, dat, NOW + 7 * H)  # past the lookback and an hour: nothing carried, AHU-2's period clears
    write(app, "alpha.ahu2.dat", NOW + 7 * H + 600, NOW + 2 * D, value=lambda t: 0.0)
    for k in range(8, 11):
        _run(app, dat, NOW + k * H)
    rows = _rows(app, "r-dat")
    ahu2 = [r for r in rows if r["point"] == uri("alpha.ahu2.dat")]
    assert [(r["valid"], r["continues"], r["cleared_why"]) for r in ahu2] == [(0, None, None)], rows
    subjects = {f["subject"] for f in _findings(app, "r-dat")}
    assert EQ["alpha.ahu2"] not in subjects, "a fault judged on stale data throughout is never a building fault"
    assert subjects == {EQ["zulu.ahu1"]}, f"the one that went on on valid data is: {rows}"


def test_a_backfill_splits_a_fault_that_began_on_stale_data_where_its_point_reported_again(app):  # noqa: F811
    """The replay carries a value forward too: a backfilled period that began on stale data and went on once the
    point reported again is stored in two parts, as the live pass does."""
    rule = {**LONG, "pack_rule": None, "cost_per_hour": None}
    _rule(app, rule)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    write(app, "alpha.ahu1.hv", NOW + 3 * H + 600, NOW + 10 * H)  # its last reading before: NOW
    res = al.backfill(app, rule, NOW + 2.5 * H, NOW + 9 * H)
    assert res["ok"], res
    rows = [r for r in _rows(app, "r-long") if r["opened"] >= NOW]
    assert [r["valid"] for r in rows] == [0, 1], rows
    assert (rows[0]["cleared_why"] or "").startswith("split") and rows[1]["continues"] == rows[0]["id"]
    assert rows[0]["cleared"] == rows[1]["opened"] == NOW + 3 * H + 900, "at the replay's first step from the reading"


def test_a_fault_judged_on_stale_data_is_never_notified_and_its_valid_part_is_a_new_open(app):  # noqa: F811
    """Decided in the review of f805ce5 (LOW 2b): a period judged on stale data is not a building fault (the asymmetry
    rule), so it is never notified; after the split the valid part notifies as a new open, once, and the split
    itself is no clear."""
    from baler.single import notify

    _rule(app, LONG)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))
    _run(app, LONG, NOW + 3 * H)
    assert notify.owed(app, NOW + 3 * H + 60) == [], "a fault judged on stale data is not a building fault"
    write(app, "alpha.ahu1.hv", NOW + 3 * H + 600, NOW + 2 * D)
    _run(app, LONG, NOW + 4 * H)
    _stale, valid = _rows(app, "r-long")
    owed = notify.owed(app, NOW + 4 * H + 60)
    assert [(e, a["id"], a["opened_at"]) for _t, e, a in owed] == [("open", valid["id"], NOW + 4 * H)], owed
    with app.pool.connection() as conn:  # sent (nothing is delivered here)
        conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?, ?, 'open', ?, 1)",
                     (valid["id"], t["id"], NOW + 4 * H + 60))
    assert notify.owed(app, NOW + 4 * H + 120) == [], "once"


def test_a_target_made_between_the_stale_open_and_the_split_hears_the_valid_part(app):  # noqa: F811
    """The review of f805ce5 (LOW 2a): the target's start is compared with the valid part's opened time, not with
    where the stale part began."""
    from baler.single import notify

    _rule(app, LONG)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t0 = NOW + 3 * H
    _run(app, LONG, t0)
    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = ? WHERE id = ?", (t0 + 1800, t["id"]))
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)
    _run(app, LONG, t0 + H)
    owed = notify.owed(app, t0 + H + 60)
    assert [e for _t, e, _a in owed] == ["open"], "a fault on valid data, open now, after the target was made"



def test_an_ack_on_the_stale_part_does_not_carry_and_the_valid_part_escalates_but_a_mute_does(app):  # noqa: F811
    """The review of b8db0af (LOW 3): an ack on the stale-judged part acknowledged a non-fault, so the valid part is
    unacknowledged and escalates normally."""
    from baler.single import notify

    _rule(app, LONG)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True, "delay_min": 30})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))
    t0 = NOW + 3 * H
    _run(app, LONG, t0)
    (a,) = _rows(app, "r-long")
    with app.pool.connection() as conn:  # someone acks the stale-judged period (the data had stopped)
        conn.execute("UPDATE alarms SET acked_at = ?, acked_by = 'op' WHERE id = ?", (t0 + 60, a["id"]))
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)
    _run(app, LONG, t0 + H)
    _stale, valid = _rows(app, "r-long")
    assert [(e, x["id"], x["acked_at"]) for _t, e, x in notify.owed(app, t0 + 2 * H)] == \
        [("escalate", valid["id"], None)]


def test_a_mute_set_on_the_stale_part_carries_to_the_valid_part(app):  # noqa: F811 - fixtures
    """A mute does carry: a person's explicit silencing of the source; nothing is owed while it is in force."""
    from baler.single import mutes, notify

    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))

    _rule(app, LONG)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t0 = NOW + 3 * H
    _run(app, LONG, t0)
    (a,) = _rows(app, "r-long")
    mutes.mute(app, a["id"], "op", "silenced", t0 + 10 * H, now=t0 + 60)
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)
    _run(app, LONG, t0 + H)
    _stale, valid = _rows(app, "r-long")
    assert valid["id"] in mutes.active(app, t0 + H + 120)
    assert notify.owed(app, t0 + H + 120) == []


def _every_surface(app, fid, at):  # noqa: F811 - fixtures
    """Each surface's text for the finding: the list, its page, Today, the hand-off (email and link page), the
    export rows and sheets, the xlsx, the PDF; and its history and snapshots as stored."""
    import json

    from test_single_findings_judgeable import _surface_texts

    texts = _surface_texts(app, fid, at)
    texts["history"] = json.dumps(fx.history(app, fid), default=str)
    texts["page, full"] = json.dumps(fx.public(app, fx.load(app, fid), ADMIN, at, full=True), default=str)
    texts["snapshots"] = json.dumps(fx.snapshots(app, fid, with_series=False), default=str)
    return texts


def _numbers(v):
    import json

    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    if isinstance(v, dict):
        return [x for y in v.values() for x in _numbers(y)]
    if isinstance(v, list):
        return [x for y in v for x in _numbers(y)]
    return [v] if isinstance(v, (int, float)) and not isinstance(v, bool) else []


def test_a_recurrence_after_a_split_is_dated_from_its_first_valid_evaluation_on_every_surface(app):  # noqa: F811
    """The review of f805ce5 (MEDIUM 1, its test_b): "began" decides that it recurred, never the date shown or
    stored. Neither the stale start's time nor its number appears anywhere; the first valid evaluation's does."""
    fid = _fixed_long(app)
    _run(app, LONG, NOW + 3 * H)
    for p in ("alpha.ahu1.hv",) + OTHERS:
        write(app, p, NOW + 3 * H + 600, NOW + 2 * D)
    _run(app, LONG, NOW + 4 * H)
    rows = _rows(app, "r-long")
    stale = next(r for r in rows if r["valid"] == 0 and r["opened"] >= NOW)
    valid = next(r for r in rows if r["continues"] == stale["id"])
    f = fx.load(app, fid)
    assert f["state"] == "recurred"
    tz = fx.site_tz(app, f["site"] or None)
    texts = _every_surface(app, fid, NOW + 4 * H + 120)
    bad = [name for name, text in texts.items() if fx.local(stale["opened"], tz) in str(text)]
    events = fx.history(app, fid)
    bad += [f"{e.get('action')} stores {stale['opened']}" for e in events
            if any(abs(x - stale["opened"]) < 1 for x in _numbers(e.get("detail")))]
    bad += [f"a {s['kind']} snapshot stores {stale['opened']}" for s in fx.snapshots(app, fid, with_series=False)
            if any(abs(x - stale["opened"]) < 1 for x in _numbers(s))]
    assert not bad, f"the stale start ({fx.local(stale['opened'], tz)}) is shown or stored: {bad}"
    rec = [e for e in events if e.get("action") == "recurred"]
    assert rec and fx.local(valid["opened"], tz) in (rec[-1].get("note") or ""), rec


def test_fault_history_shows_each_span_once_when_a_backfill_overlaps_a_live_split(app):  # noqa: F811
    """The review of f805ce5: a backfill replayed over a span the live pass stored (and split) added its own two
    parts; fault history counted four occurrences of one fault."""
    from baler.single import faults

    rule = {**LONG, "pack_rule": None, "cost_per_hour": None}
    _rule(app, rule)
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t0 = NOW + 3 * H
    _run(app, rule, t0)
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)
    for k in (1, 2):
        _run(app, rule, t0 + k * H)
    assert al.backfill(app, rule, NOW + 2.5 * H, t0 + 2 * H)["ok"]
    _run(app, rule, t0 + 3 * H)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms WHERE "
                            "rule_id = 'r-long'").fetchall()
    assert len(rows) == 4, rows  # the live pass's two parts and the backfill's two
    (row,) = faults.summarize(app, rows, NOW, t0 + 4 * H, faults.rules_and_calcs(app))["rows"]
    # one span; backfilled, as the replay found its first half hour, before the live pass saw it
    assert (row["occurrences"], row["backfilled"], len(row["intervals"])) == (1, 1, 1), row
    assert row["hours"] == round((t0 + 4 * H - (NOW + 2.5 * H)) / 3600, 3)
    (f,) = _findings(app, "r-long")
    assert f["first_seen"] == t0 + H  # and still one finding, from the first valid evaluation
    # a replay entirely over what the live pass stored adds nothing: one span, not backfilled
    a, b = t0, t0 + 2 * H
    same = [("r-long", uri("alpha.ahu1.hv"), a, b, 0, 1), ("r-long", uri("alpha.ahu1.hv"), a + H, b, 1, 2)]
    (row,) = faults.summarize(app, same, NOW, t0 + 4 * H, faults.rules_and_calcs(app))["rows"]
    assert (row["occurrences"], row["backfilled"], row["hours"]) == (1, 0, 2.0), row


# ------------------------------------------------------------------ review of b8db0af (MEDIUM 1): only a split merges
HV = "alpha.ahu1.hv"


def _history(app, rule_id, a, b):  # noqa: F811 - fixtures
    from baler.single import faults

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms WHERE "
                            "rule_id = ?", (rule_id,)).fetchall()
    return faults.summarize(app, rows, a, b, faults.rules_and_calcs(app))["rows"]


def test_two_real_periods_that_share_a_boundary_instant_stay_two(app):  # noqa: F811 - fixtures
    from baler.single import faults

    write(app, HV, NOW - 5 * H, NOW + H)
    for gap in (0, 1):
        rows = [("r-hc", uri(HV), NOW - 3 * H, NOW - 2 * H, 0, 1), ("r-hc", uri(HV), NOW - 2 * H + gap, None, 0, 2)]
        (row,) = faults.summarize(app, rows, NOW - 4 * H, NOW, faults.rules_and_calcs(app))["rows"]
        assert row["occurrences"] == 2, (gap, row)  # a clear and a new open, at the same instant or a second later


def test_a_finding_s_recurrences_agree_with_fault_history_at_a_shared_boundary(app):  # noqa: F811 - fixtures
    write(app, HV, NOW - 5 * H, NOW + H)
    a1 = alarm(app, "r-hc", HV, NOW - 3 * H)
    fx.sync(app, NOW - 3 * H + 60)
    (f,) = _findings(app, "r-hc")
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW - 2.5 * H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - 2 * H, a1))
    alarm(app, "r-hc", HV, NOW - 2 * H)  # a new open at the instant the first cleared
    fx.sync(app, NOW - 2 * H + 60)
    g = fx.load(app, f["id"])
    (row,) = _history(app, "r-hc", NOW - 4 * H, NOW)
    assert g["state"] == "recurred" and g["recurrences"] == 1, g
    assert row["occurrences"] == g["occurrences"] == 2, (row["occurrences"], g["occurrences"])


def test_a_controller_alarm_cleared_and_reopened_in_one_instant_is_two_occurrences(app):  # noqa: F811 - fixtures
    from baler.single import faults

    t = NOW - H
    al.controller_alarm(app, "demo/alarm", {"to_state": "offnormal", "message": "High"}, ts=t - 3600)
    al.controller_alarm(app, "demo/alarm", {"to_state": "normal", "message": "ok"}, ts=t)
    al.controller_alarm(app, "demo/alarm", {"to_state": "offnormal", "message": "High"}, ts=t)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms").fetchall()
    assert len(rows) == 2 and rows[0][3] == rows[1][2], rows  # two periods that meet
    out = faults.summarize(app, rows, t - 2 * H, NOW, faults.rules_and_calcs(app))["rows"]
    assert sum(r["occurrences"] for r in out) == 2, out


def test_a_period_not_yet_stamped_is_not_notified_until_it_is(app):  # noqa: F811 - fixtures
    """The review of b8db0af (LOW 4): a period stored without its flag is not notifiable until it is stamped; then a
    stale-judged one never is."""
    from baler.single import notify

    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "min_severity": "info", "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))
    at = NOW + 10 * D  # hv's data stopped at NOW: judged on stale data, once it is judged
    alarm(app, "r-hc", HV, at)
    assert notify.owed(app, at + 60) == [], "notified before its flag is written"
    fx.sync(app, at + 120)  # stamp_pending
    with app.pool.connection() as conn:
        assert conn.execute("SELECT inputs_valid FROM alarms").fetchall() == [(0,)]
    assert notify.owed(app, at + 180) == []
    # one on valid data: owed once stamped
    write(app, HV, at, at + H)
    alarm(app, "r-hc", HV, at + H - 60)
    assert notify.owed(app, at + H) == []
    fx.sync(app, at + H + 60)
    assert [e for _t, e, _a in notify.owed(app, at + H + 120)] == ["open"]


def test_with_the_default_validity_a_stale_carried_value_is_not_judged_at_all(app):  # noqa: F811 - fixtures
    """Merge into sn-audit: with the validity defaults (120 min floor), the carried value at NOW+3h is past its
    allowance, so no period is opened on it (not judged), and none is stored stale; once data is back the fault is
    one period on valid data, a building fault from its first valid evaluation, as above."""
    from baler.single import site_settings

    _rule(app, LONG)
    site_settings.put(app, {"validity": {"floor_minutes": 120, "factor": 3}}, "admin")
    for p in OTHERS:
        write(app, p, NOW, NOW + 2 * D)
    t0 = NOW + 3 * H
    _run(app, LONG, t0)
    assert _rows(app, "r-long") == [] and _findings(app, "r-long") == []
    write(app, "alpha.ahu1.hv", t0 + 600, NOW + 2 * D)
    for k in range(1, 4):
        _run(app, LONG, t0 + k * H)
    rows, got = _rows(app, "r-long"), _findings(app, "r-long")
    assert len(rows) == 1 and rows[0]["valid"] == 1 and rows[0]["opened"] >= t0 + 600, rows
    assert len(got) == 1 and got[0]["first_seen"] == t0 + H, got
