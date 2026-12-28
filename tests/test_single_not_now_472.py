"""#472: a fault not on now is one of four things, each in its own words, decided once (fault_dates.not_now) and
read by every surface: stopped (with the time it ended), the unit is off and the fault was on the last time it ran,
the check cannot be judged now, or the rule changed. Precedence: rule changed, then cannot be checked, then unit
off, then stopped. Each test names what it holds."""

from __future__ import annotations

import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    SITE,
    D,
    H,
    _everything,
    _rec,
    alarm,
    app,
    only,
    uri,
    write,
)

from baler import haystack_api as ha
from baler.single import fault_dates
from baler.single import findings as fx

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
END = NOW - 4 * H  # every fault here ended then


def _fault(app):  # noqa: F811 - fixtures
    """One fault on AHU-1 (the heating valve), on NOW - 5 h to END, found by the sync just after it ended."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, END)
    fx.sync(app, END + 600)
    return only(app, subject=EQ["alpha.ahu1"])["id"]


def _fan(app, on_until: float):  # noqa: F811 - fixtures
    """AHU-1's supply fan status: on until `on_until`, off after it, reporting to NOW."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_rec("alpha.ahu1.sf", point=True, his=True, kind="Bool",
                                                   equipRef="@alpha.ahu1", siteRef="@alpha", tz="Toronto",
                                                   supply=True, fan=True, run=True, sensor=True,
                                                   dis="AHU-1 supply fan status"))], "site")
    write(app, "alpha.ahu1.sf", NOW - 3 * D, NOW, value=lambda t: 1.0 if t < on_until else 0.0)


def _state(app, fid, at=NOW):  # noqa: F811 - fixtures
    f = fx.public(app, fx.load(app, fid), None, at)
    return f["not_now"]["state"], f["state_word"], f


def _local(t):
    return fx.local(t, "America/Toronto")


def test_stopped_says_the_time_the_fault_ended_in_the_sites_clock(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    st, word, f = _state(app, fid)
    assert (st, word) == ("stopped", f"Stopped {_local(END)}"), word
    assert f["not_now"]["end"] == END and f["not_now"]["end_local"] == _local(END)
    assert f["sentence"].endswith(f"; stopped {_local(END)}."), f["sentence"]
    assert "not happening now" not in f["sentence"] and "Fault, not now" not in word


def test_unit_off_only_when_its_run_status_says_so_and_it_has_not_run_since(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    _fan(app, END + 60)  # stopped with the fault, off since
    st, word, _f = _state(app, fid)
    assert (st, word) == ("unit_off", f"Unit is off; fault was on the last time it ran ({_local(END)})"), word


def test_a_unit_that_ran_after_the_fault_ended_is_stopped_not_off(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    _fan(app, NOW - H)  # it ran three hours without the fault, then went off
    assert _state(app, fid)[:2] == ("stopped", f"Stopped {_local(END)}")


def test_with_nothing_to_tell_the_unit_is_off_it_is_never_guessed(app):  # noqa: F811 - fixtures
    fid = _fault(app)  # AHU-1 has no run status point: nothing says it is off
    assert fault_dates.run_status(app).get(EQ["alpha.ahu1"]) is None
    assert _state(app, fid)[0] == "stopped"


def test_a_status_that_stopped_reporting_does_not_say_the_unit_is_off(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    _fan(app, END + 60)
    with app.pool.connection() as conn:  # its last reading is from long ago: not known to be off now
        conn.execute("UPDATE points SET last_ts = ? WHERE uri = ?", (int((NOW - 2 * D) * 1000), uri("alpha.ahu1.sf")))
    assert _state(app, fid)[0] == "stopped"


def test_cannot_be_checked_now_reads_the_rules_last_word_as_alarms_does(app):  # noqa: F811 - fixtures
    from baler.single import faults

    fid = _fault(app)
    with app.pool.connection() as conn:  # the rule's last word on the valve: the trend is too coarse to judge
        conn.execute("INSERT OR REPLACE INTO rule_judgement (rule_id, point_uri, judged, reason, detail, at) VALUES "
                     "('r-hc', ?, 0, 'data too coarse', 'samples every 15 min', ?)", (uri("alpha.ahu1.hv"), NOW))
    st, word, f = _state(app, fid)
    assert (st, word) == ("cannot_check", "Cannot be checked now: data too coarse"), word
    assert "cannot be checked now: data too coarse" in f["sentence"], f["sentence"]
    # the technician's case: Alarms (fault history's equipment not judged) says the same reason for the same check
    jd = faults.judgement(app, [])
    ahu1 = next(e for e in jd["equips"] if e["equip_dis"] == "AHU-1")
    assert any(x["reason"] == "data too coarse" and "AHU heating and cooling at once" in x["rules"]
               for x in ahu1["not_judged"]), ahu1


def test_cannot_be_checked_now_uses_judgeables_reason_when_its_data_stopped(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    later = NOW + 6 * H  # nothing written after NOW: its points stopped reporting
    st, word, _f = _state(app, fid, later)
    assert st == "cannot_check" and word.startswith("Cannot be checked now: 1 of 1 of its points not reporting since")


def test_rule_changed_after_the_fault_was_last_seen_says_when_and_whether_it_checked_since(app):  # noqa: F811
    fid = _fault(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET code = 'held(his.gt(20), 30)' WHERE id = 'r-hc'")
        conn.execute("UPDATE rules SET verdict_at = ?, code_edited_at = ?, last_run_at = ? WHERE id = 'r-hc'",
                     (NOW - H, NOW - H, NOW - 2 * H))
    assert _state(app, fid)[:2] == ("rule_changed", f"Rule changed {_local(NOW - H)}; not re-checked since")
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET last_run_at = ? WHERE id = 'r-hc'", (NOW - H / 2,))
    assert _state(app, fid)[1] == f"Rule changed {_local(NOW - H)}; checked since, fault not seen"


def test_a_rule_changed_before_the_fault_was_seen_is_not_a_change(app):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:  # edited (or switched on, or created) before it found this fault
        conn.execute("UPDATE rules SET verdict_at = ? WHERE id = 'r-hc'", (NOW - 6 * H,))
    fid = _fault(app)
    assert _state(app, fid)[0] == "stopped"


def test_rule_switched_off_and_rule_deleted(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 0, last_run_at = ? WHERE id = 'r-hc'", (NOW - 2 * H,))
    assert _state(app, fid)[:2] == ("rule_changed", f"Rule switched off; not checked since {_local(NOW - 2 * H)}")
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rules WHERE id = 'r-hc'")
    st, word, f = _state(app, fid)
    assert (st, word) == ("rule_changed", "Rule deleted; no longer checked"), word
    assert f["not_now"]["end_local"] == _local(END)  # when it ended is still on the page


def test_every_kind_of_baler_rule_switched_off_or_deleted_is_a_rule_change_and_a_controllers_alarm_never_is(app):  # noqa: F811
    """A pack rule, a calc (switched off, deleted) all reach state 4; a controller's own alarm (and a connection's,
    and commissioning's mirror) has no Baler rule to change: a missing rules row never makes it "Rule deleted"."""
    from baler.bacnet_alarms import RULE_ID as CONTROLLER
    from baler.commissioning.mirror import RULE_PREFIX as MIRROR
    from baler.single.connector_alarms import RULE_PREFIX as CONNECTOR

    assert CONTROLLER in fault_dates.NOT_OUR_RULES and {CONNECTOR, MIRROR} <= set(fault_dates.NOT_OUR_PREFIXES)
    fid = _fault(app)
    with app.pool.connection() as conn:  # a pack rule, switched off by a person
        conn.execute("UPDATE rules SET pack_rule = 'ahu_heat_cool', enabled = 0, last_run_at = ? WHERE id = 'r-hc'",
                     (NOW - 2 * H,))
    assert _state(app, fid)[:2] == ("rule_changed", f"Rule switched off; not checked since {_local(NOW - 2 * H)}")
    with app.pool.connection() as conn:  # the rule moved to a calc, and the calc switched off, then deleted
        conn.execute("INSERT INTO calcs (id, name, shape, version, enabled, created_at, last_run_at) VALUES "
                     "(8, 'hc', 'periods', 1, 0, 0, ?)", (NOW - 3 * H,))
        conn.execute("UPDATE rules SET calc_id = 8, enabled = 1 WHERE id = 'r-hc'")
    assert _state(app, fid)[:2] == ("rule_changed", f"Rule switched off; not checked since {_local(NOW - 3 * H)}")
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM calcs WHERE id = 8")
    assert _state(app, fid)[:2] == ("rule_changed", "Rule deleted; no longer checked")

    alarm(app, CONTROLLER, "alpha.ahu1.cv", NOW - 5 * H, END)  # the controller's own alarm, no rules row
    fx.sync(app, END + 900)
    ctl = next(f for f in fx.listing(app, _everything(), None, "all", NOW) if f["rule_id"] == CONTROLLER)
    assert ctl["not_now"] and ctl["not_now"]["state"] != "rule_changed", ctl["state_word"]
    assert "Rule deleted" not in ctl["state_word"] and "Rule changed" not in ctl["state_word"]


def test_a_rule_moved_to_a_calc_that_was_rolled_back_says_so(app):  # noqa: F811 - fixtures
    fid = _fault(app)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO calcs (id, name, shape, version, enabled, created_at) VALUES (7, 'hc', 'periods', 2, "
                     "1, 0)")
        conn.execute("UPDATE rules SET calc_id = 7 WHERE id = 'r-hc'")
        conn.execute("UPDATE rules SET verdict_at = 0 WHERE id = 'r-hc'")
        conn.execute("INSERT INTO calc_audit (ts, calc_id, action, who) VALUES (?, 7, 'rollback', 'pat')", (NOW - H,))
    assert _state(app, fid)[:2] == ("rule_changed", f"Rule rolled back {_local(NOW - H)}; not re-checked since")


def test_precedence_is_rule_changed_then_cannot_check_then_unit_off_then_stopped():
    """The decision alone, on stored facts as not_now_facts() gives them: each state over the ones below it."""
    f = {"id": 1, "kind": "rule", "rule_id": "r", "occurring": 0, "last_seen": END}
    tl = {"end": END}
    ok = {"ok": True, "on": False}
    rule = {"exists": True, "on": True, "changed": NOW - H, "how": "changed", "ran": None}
    every = {"rules": {"r": rule}, "seen": {1: ({"p"}, END + 600)}, "unjudged": {("r", "p"): "data too coarse"},
             "off": {1: {"point": "s", "last_on": None}}}

    def state(**drop):
        facts = {k: ({} if drop.get(k) else v) for k, v in every.items()}
        return fault_dates.not_now(f, ok, tl, facts, "UTC")["state"]
    assert state() == "rule_changed"
    assert state(rules=1) == "cannot_check"
    assert state(rules=1, unjudged=1) == "unit_off"
    assert state(rules=1, unjudged=1, off=1) == "stopped"
    # a not-judged answer from judgeable() is "cannot be checked" too, below a rule change
    assert fault_dates.not_now(f, {"ok": False, "words": "not judged: x"}, tl, every, "UTC")["state"] == "rule_changed"
    assert fault_dates.not_now(f, {"ok": False, "words": "not judged: x"}, tl, {**every, "rules": {}},
                               "UTC")["words"] == "Cannot be checked now: x"
    # never for a fault on now, one raised by hand or a data item
    assert fault_dates.not_now({**f, "occurring": 1}, ok, tl, every, "UTC") is None
    assert fault_dates.not_now({**f, "kind": "manual"}, ok, tl, every, "UTC") is None
    assert fault_dates.not_now({**f, "kind": "data"}, ok, tl, every, "UTC") is None
    assert fault_dates.not_now(f, {"ok": True, "on": True}, tl, every, "UTC") is None


@pytest.mark.parametrize("case", ["stopped", "unit_off", "cannot_check", "rule_changed"])
def test_the_same_finding_reads_the_same_on_the_list_detail_today_alarms_and_the_export(app, case):  # noqa: F811
    from baler.single import faults
    from baler.single import findings_export as fe
    from baler.single import findings_handoff as fh
    from baler.single import findings_morning as fm

    fid = _fault(app)
    if case == "unit_off":
        _fan(app, END + 60)
    elif case == "cannot_check":
        with app.pool.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO rule_judgement (rule_id, point_uri, judged, reason, at) VALUES "
                         "('r-hc', ?, 0, 'data too coarse', ?)", (uri("alpha.ahu1.hv"), NOW))
    elif case == "rule_changed":
        with app.pool.connection() as conn:
            conn.execute("UPDATE rules SET verdict_at = ? WHERE id = 'r-hc'", (NOW - H,))
    detail = fx.public(app, fx.load(app, fid), ADMIN, NOW, full=True)
    assert detail["not_now"]["state"] == case, detail["not_now"]
    word = detail["state_word"]
    listed = next(f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["id"] == fid)
    today = next(x for x in fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)["top"] if x["id"] == fid)
    rows = faults.public(faults.history(app, f"{time.strftime('%Y-%m-%d', time.gmtime(NOW - 3 * D))}.."
                                             f"{time.strftime('%Y-%m-%d', time.gmtime(NOW + D))}"))["rows"]
    fx.mark_held(app, rows, None, NOW)
    alarms_row = next(r for r in rows if (r.get("finding") or {}).get("id") == fid)
    m = fe.model(app, ADMIN, None, "all", NOW)
    exported = next(r for r in m["rows"] if r["full"]["id"] == fid)["cells"][fe._COL["Status"]]
    email = fh.text(app, fx.load(app, fid), None, "x", None, NOW)
    from baler.single import alarms

    al = next(a for a in alarms.list_alarms(app, "all", now=NOW) if a["cleared_at"] == END)
    said = {"list": listed["state_word"], "today": today["state_word"], "history": alarms_row["finding"]["state_word"],
            "export": exported, "alarms": al["finding"]["state_word"]}
    assert all(v == word for v in said.values()), (word, said)
    # the Alarms row's own words: the finding's ("Stopped <time>" is its "stopped <time>")
    assert al["ended_words"] == (f"stopped {_local(END)}" if case == "stopped" else word), al["ended_words"]
    assert alarms_row["finding"]["not_now"]["state"] == case
    # someone outside is told that it can't be judged, never why (#579)
    told = "not judged right now" if case == "cannot_check" else word[:1].lower() + word[1:]
    assert told in email and "not happening now" not in email, email
    # when it ended, on the detail and on Alarms (fault history's row)
    assert detail["not_now"]["end_local"] == _local(END) and alarms_row["ended_words"] == f"stopped {_local(END)}"


def test_the_alarm_list_says_when_a_cleared_fault_stopped_in_the_sites_clock(app):  # noqa: F811 - fixtures
    from baler.single import alarms

    _fault(app)
    row = next(a for a in alarms.list_alarms(app, "all", now=NOW) if a["cleared_at"] == END)
    assert row["ended_words"] == f"stopped {_local(END)}"


def test_the_alarm_list_reads_the_findings_state_again_when_its_rule_changes(app):  # noqa: F811 - fixtures
    """held_states reuses a page's answer for HELD_TTL only while nothing it reads changed: a rule switched off
    shows on the next read."""
    from baler.single import alarms

    _fault(app)
    first = next(a for a in alarms.list_alarms(app, "all") if a["cleared_at"] == END)
    assert first["finding"]["not_now"]["state"] != "rule_changed", first["ended_words"]
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 0 WHERE id = 'r-hc'")
    again = next(a for a in alarms.list_alarms(app, "all") if a["cleared_at"] == END)
    assert again["finding"]["not_now"]["state"] == "rule_changed" and again["ended_words"].startswith(
        "Rule switched off"), again["ended_words"]


# ---------------------------------------------------------------- review round 1 (H4, M1, M3)

def _many(app, n, flat=False):  # noqa: F811 - fixtures
    """n findings. Else n more rules about AHU-1 (copies of r-hc), each with a fault on it that ended at END (n
    rule findings, not on now). `flat`: n more units at Alpha, each with a zone temperature sensor held at one
    value, and the rule pack's "Sensor flatlined" as shipped with an alarm still open on each (n data findings)."""
    from test_single_findings import rules_ran

    from baler.haystack_import import import_records
    from baler.single import rule_packs

    if flat:
        recs = []
        for k in range(n):
            recs += [_rec(f"alpha.vav{k}", equip=True, vav=True, siteRef="@alpha", dis=f"VAV-{k}"),
                     _rec(f"alpha.vav{k}.zt", point=True, his=True, kind="Number", unit="°C", equipRef=f"@alpha.vav{k}",
                          siteRef="@alpha", tz="Toronto", zone=True, air=True, temp=True, sensor=True,
                          dis=f"VAV-{k} zone temp")]
        import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
        for k in range(n):
            write(app, f"alpha.vav{k}.zt", NOW - 12 * H, NOW, value=lambda t: 21.4)
        spec = rule_packs.RULES["sensor_flat"]
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, form) VALUES "
                         "('r-f', 'Sensor flatlined', ?, ?, 0, 'sensor_flat', 'frame')", (spec["filter"], spec["code"]))
        rules_ran(app)
        for k in range(n):
            alarm(app, "r-f", f"alpha.vav{k}.zt", NOW - 6 * H)
        fx.sync(app, NOW)
    else:
        with app.pool.connection() as conn:
            for k in range(n):
                conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES (?, ?, ?, ?, 0)",
                             (f"r-m{k}", f"Check {k}", "heat and valve and cmd", "held(his.gt(10), 30)"))
        rules_ran(app)
        for k in range(n):
            alarm(app, f"r-m{k}", "alpha.ahu1.hv", NOW - 5 * H, END)
        fx.sync(app, END + 600)
    with app.pool.connection() as conn:
        return [i for (i,) in conn.execute("SELECT id FROM findings WHERE rule_id LIKE ? ORDER BY id",
                                           ("r-f" if flat else "r-m%",))]


def _queries(monkeypatch, fn, only=None):
    """How many queries fn() makes (every Db.execute and executemany); `only`: those made inside that function
    of findings, wherever it is called from."""
    from baler.single import db

    n, inside = [0], [0]
    ex, exm = db.Db.execute, db.Db.executemany

    def count(f):
        def run(self, *a, **k):
            if only is None or inside[0]:
                n[0] += 1
            return f(self, *a, **k)
        return run

    monkeypatch.setattr(db.Db, "execute", count(ex))
    monkeypatch.setattr(db.Db, "executemany", count(exm))
    if only is not None:
        real = getattr(fx, only)

        def wrapped(*a, **k):
            inside[0] += 1
            try:
                return real(*a, **k)
            finally:
                inside[0] -= 1
        monkeypatch.setattr(fx, only, wrapped)
    try:
        fn()
    finally:
        monkeypatch.setattr(db.Db, "execute", ex)
        monkeypatch.setattr(db.Db, "executemany", exm)
        if only is not None:
            monkeypatch.setattr(fx, only, real)
    return n[0]


def test_states_read_a_fixed_number_of_queries_however_many_findings(app, monkeypatch):  # noqa: F811
    """H4: findings.states (the Alarms list's finding words) makes as many queries for 200 findings as for 10:
    what judgeable() and the state words read is read once for all of them (_prefetch), not per finding."""
    ids = _many(app, 200)
    fx.states(app, ids[:5], NOW)  # warm: the graph's point map and the rules, as any page finds them
    few = _queries(monkeypatch, lambda: fx.states(app, ids[:10], NOW))
    many = _queries(monkeypatch, lambda: fx.states(app, ids, NOW))
    assert many - few <= 2, (few, many)
    got = fx.states(app, ids, NOW)
    assert {g["not_now"]["state"] for g in got.values()} == {"stopped"}, {g["state_word"] for g in got.values()}
    one = fx.public(app, fx.load(app, ids[7]), None, NOW)
    assert got[ids[7]]["state_word"] == one["state_word"] and got[ids[7]]["end"] == one["not_now"]["end"]


def test_fault_history_reads_a_fixed_number_of_queries_however_many_rows(app, monkeypatch):  # noqa: F811
    """H4: fault history's rows held by findings (mark_held) take the findings' words from states(), not a full
    public() each: 200 rows cost what 10 do."""
    ids = _many(app, 200)
    with app.pool.connection() as conn:
        pairs = conn.execute(f"SELECT rule_id, subject FROM findings WHERE id IN ({','.join('?' * len(ids))}) "
                             "ORDER BY id", ids).fetchall()

    def rows(n):  # a row's equip is its record id, as fault history gives it
        return [{"rule_id": rid, "equip": ha.uri_to_ref(subj), "site": ha.uri_to_ref(SITE["alpha"]), "open": False,
                 "intervals_ts": [[NOW - 5 * H, END]]} for rid, subj in pairs[:n]]

    fx.mark_held(app, rows(5), None, NOW)
    few = _queries(monkeypatch, lambda: fx.mark_held(app, rows(10), None, NOW))
    many = _queries(monkeypatch, lambda: fx.mark_held(app, rows(200), None, NOW))
    assert many - few <= 2, (few, many)
    got = rows(200)
    fx.mark_held(app, got, None, NOW)
    assert all(r["finding"]["state_word"] == f"Stopped {_local(END)}" for r in got), got[0]


def test_the_lists_stuck_words_read_nothing_per_finding(app, monkeypatch):  # noqa: F811 - fixtures
    """H4: a "Sensor flatlined" finding's words (stuck, not confirmed, not reporting: findings._data_of) cost the
    Findings list a fixed number of queries for 200 such findings as for 10, and states() likewise."""
    ids = _many(app, 200, flat=True)
    assert len(ids) == 200
    words = {f["state_word"] for f in fx.listing(app, _everything(), state="open", now=NOW, kind="data")
             if f["rule_id"] == "r-f"}  # (as of the fixture's fixed NOW, its readings are not current now)
    assert len(words) == 1 and next(iter(words)).startswith("Stuck"), words
    few = _queries(monkeypatch, lambda: fx.listing(app, _everything(), state="open", now=NOW, kind="data", limit=10),
                   only="_data_of")
    many = _queries(monkeypatch, lambda: fx.listing(app, _everything(), state="open", now=NOW, kind="data"),
                    only="_data_of")
    assert many - few <= 2, (few, many)
    few = _queries(monkeypatch, lambda: fx.states(app, ids[:10], NOW))
    many = _queries(monkeypatch, lambda: fx.states(app, ids, NOW))
    assert many - few <= 2, (few, many)


def test_todays_not_shown_line_counts_each_finding_by_the_state_it_says(app):  # noqa: F811 - fixtures
    """M1: eight faults not on now whose rules were then switched off: each item says "Rule switched off; ...",
    and what the cap holds back is counted as that (rule changed), never as "not judged"."""
    from baler.single import findings_morning as fm

    _many(app, 8)
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 0 WHERE id LIKE 'r-m%'")
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    t = m["top_of"]
    shown = [x["state_word"] for x in m["top"]]
    assert shown and all(w.startswith("Rule switched off; not checked since") for w in shown), shown
    held_back = t["of"] - t["shown"]
    assert held_back >= 3 and t["left_out"]["not_judged"] == 0, t
    assert t["left_out_not_now"] == {"rule_changed": held_back} and t["left_out"]["not_now"] == held_back, t


def test_fault_historys_end_is_fault_dates_end_not_the_rows_own(app):  # noqa: F811 - fixtures
    """M3: a fault history row says when its fault ended from fault_dates (the finding's end; for a fault no
    finding holds, fault_dates.alarm_ends), never worked out again from the row's own intervals."""
    _fault(app)  # held by a finding, ended at END
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 7 * H, NOW - 6 * H)  # no finding holds it (no sync since)
    site = ha.uri_to_ref(SITE["alpha"])
    rows = [{"rule_id": "r-hc", "equip": ha.uri_to_ref(EQ["alpha.ahu1"]), "site": site, "open": False,
             "intervals_ts": [[NOW - 5 * H, END - 1800]]},  # a row's own intervals, made to disagree
            {"rule_id": "r-hc", "equip": ha.uri_to_ref(EQ["alpha.ahu2"]), "site": site, "open": False,
             "intervals_ts": [[NOW - 7 * H, NOW - 6.5 * H]]}]
    fx.mark_held(app, rows, None, NOW)
    assert (rows[0]["ended"], rows[0]["ended_words"]) == (END, f"stopped {_local(END)}"), rows[0]
    assert rows[0]["finding"]["state_word"] == f"Stopped {_local(END)}"
    assert (rows[1]["ended"], rows[1].get("finding")) == (NOW - 6 * H, None), rows[1]
    assert fault_dates.alarm_ends(app, {("r-hc", EQ["alpha.ahu2"])}) == {("r-hc", EQ["alpha.ahu2"]): NOW - 6 * H}


def _playwright() -> bool:
    import shutil
    import subprocess

    return bool(shutil.which("node")) and subprocess.run(["node", "-e", "require('playwright')"], capture_output=True,
                                                         check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_findings_list_at_phone_width_wraps_the_longer_state_words(app, tmp_path):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_not_now_phone.js: the Findings list at 390 px, with a fault not on now whose rule changed
    since (the longest of the four states' words), as the page reads it now: its words are all there, wrapped
    inside the screen (the tab bar above the list ran past a phone's width before #472 too)."""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from test_single_ui_users import _serve

    pw = "phone-e2e-" + os.urandom(6).hex()
    app.accounts.create_user("admin@example.com", pw, "admin")
    _fault(app)
    with app.pool.connection() as conn:  # its rule: edited since its fault ended (the longest words)
        conn.execute("UPDATE rules SET verdict_at = ? WHERE id = 'r-hc'", (NOW - H,))
    words = [f["state_word"] for f in fx.listing(app, _everything(), state="open", now=time.time())]
    assert words and all(len(w) > 20 for w in words), words
    srv = _serve(app)  # the e2e tests' shared helper: the first free port of BALER_E2E_PORTS (8150-8159)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw,
               "WORDS": "|".join(words), "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_not_now_phone.js"
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        srv.shutdown()
        srv.server_close()
