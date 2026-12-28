"""Findings, slice 1 (research file 15 §7): the record, its frozen evidence, the seven states and the automatic
rules A2 (reopen on recurrence), A3 (won't fix stays closed), A4 (verified proposed, one click to confirm), A5
(never closed on missing data) and A6 (dead data is one data item). Each test names what it holds."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from baler.single import findings as fx
from baler.single import frozen
from baler.single import history as hist

NOW = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc).timestamp()  # a Wednesday, noon in Toronto
H, D = 3600, 86400
PW = "correct horse battery staple"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i.upper())}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, site, unit, *markers, **tags):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@" + site,
                tz="Toronto", **dict.fromkeys(markers, True), **tags)


RECS = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus"), _rec("zulu", site=True, tz="Toronto", dis="Zulu Campus"),
        _rec("alpha.ahu1", equip=True, ahu=True, siteRef="@alpha", room="Mech 2.14", dis="AHU-1"),
        _rec("alpha.ahu2", equip=True, ahu=True, siteRef="@alpha", dis="AHU-2"),
        _rec("zulu.ahu1", equip=True, ahu=True, siteRef="@zulu", dis="Zulu AHU-1"),
        _point("alpha.ahu1.dat", "alpha.ahu1", "alpha", "°F", "discharge", "air", "temp", "sensor", dis="AHU-1 DAT"),
        _point("alpha.ahu1.datsp", "alpha.ahu1", "alpha", "°F", "discharge", "air", "temp", "sp", dis="AHU-1 DAT SP"),
        _point("alpha.ahu1.hv", "alpha.ahu1", "alpha", "%", "heat", "valve", "cmd", dis="AHU-1 heating valve"),
        _point("alpha.ahu1.cv", "alpha.ahu1", "alpha", "%", "cool", "valve", "cmd", dis="AHU-1 cooling valve"),
        _point("alpha.ahu2.dat", "alpha.ahu2", "alpha", "°F", "discharge", "air", "temp", "sensor", dis="AHU-2 DAT"),
        _point("zulu.ahu1.dat", "zulu.ahu1", "zulu", "°F", "discharge", "air", "temp", "sensor", dis="Zulu DAT")]


def uri(i):
    return f"urn:point:haystack/site/{i}"


EQ = {e: f"urn:equip:haystack:site:{e}" for e in ("alpha.ahu1", "alpha.ahu2", "zulu.ahu1")}
SITE = {s: f"urn:equip:haystack:site:{s}" for s in ("alpha", "zulu")}
RULE = {"id": "r-hc", "name": "AHU heating and cooling at once", "code": "held(his.gt(10), 30)",
        "filter": "heat and valve and cmd", "pack_rule": "ahu_heat_cool", "cost_per_hour": 2.0}


def write(app, point, start, end, step=300, value=lambda t: 55.0):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(point), value(t), int(t * 1000), None)
                                       for t in range(int(start), int(end), step)])


def alarm(app, rule, point, opened, cleared=None, backfilled=0):
    with app.pool.connection() as conn:
        return conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                            "VALUES (?,?,?,?,?,?,?) RETURNING id", (rule, uri(point), "m", "warning", opened, cleared,
                                                                    backfilled)).fetchone()[0]


def rules_ran(app, start=NOW - 60 * D, end=NOW + 30 * D):
    """The rules loop's run history (#403: a unit, a finding and a fix's clear days are judged only by a rule that
    ran, as of the time judged): each of its rules ran clean every minute from `start` to `end`, the span of these
    tests' own times, as the loop records it (one span of runs in rule_runs). A database without a run history (no
    rule_runs: before #403's second round) gets the last run at `end` instead."""
    with app.pool.connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rule_runs'").fetchone():
            conn.execute("UPDATE rules SET last_run_at = ?, last_error = NULL WHERE calc_id IS NULL", (end,))
            return
        ids = [rid for (rid,) in conn.execute("SELECT id FROM rules WHERE calc_id IS NULL")]
        conn.executemany("DELETE FROM rule_runs WHERE key = ? AND target = '*'", [(rid,) for rid in ids])
        conn.executemany("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, 900)",
                         [(rid, start, end) for rid in ids])


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, cost_per_hour) VALUES "
                     "(?,?,?,?,0,?,?)", (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"],
                                         RULE["cost_per_hour"]))
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                     "('r-stale', 'Sensor not reporting', 'point', 'stale(60)', 0, 'sensor_stale')")
    rules_ran(a)
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(a, p, NOW - 3 * D, NOW)
    yield a
    a.close()


def only(app, **where):
    rows = [f for f in fx.listing(app, _everything(), state="all", now=NOW)
            if all(f[k] == v for k, v in where.items())]
    assert len(rows) == 1, rows
    return rows[0]


def _everything():
    from baler.scope import EVERYTHING

    return EVERYTHING


OPERATOR = {"who": "Olive Operator", "email": "op@example.com", "kind": "user", "role": "operator", "sub": "u1"}
OTHER = {"who": "Oscar Other", "email": "o2@example.com", "kind": "user", "role": "operator", "sub": "u2"}


# ------------------------------------------------------------------ the record and G1

def test_a_fault_opens_one_finding_per_equipment_and_rule_and_repeats_are_occurrences(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    alarm(app, "r-hc", "alpha.ahu1.dat", NOW - 3 * H)  # another point of the same unit: the same finding
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    assert (f["ref"], f["state"], f["class"], f["occurrences"], f["occurring"]) == ("F-1", "new", "energy", 2, True)
    assert f["title"] == "AHU-1: AHU heating and cooling at once" and "r-hc" not in f["title"]
    assert f["location"] == "Alpha Campus, room Mech 2.14"
    assert f["action"] and "Investigate" not in f["action"]
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 1 * H)
    fx.sync(app, NOW + 60)
    f = only(app, subject=EQ["alpha.ahu1"])
    assert f["occurrences"] == 3 and f["ref"] == "F-1"
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - H)
    fx.sync(app, NOW + 120)
    assert only(app, subject=EQ["zulu.ahu1"])["ref"] == "F-1"  # numbered per site


def test_the_creation_snapshot_holds_rule_window_samples_assumptions_sufficiency_and_cost(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    (snap,) = fx.snapshots(app, f["id"])
    assert snap["kind"] == "creation"
    assert snap["rule"]["name"] == RULE["name"] and snap["rule"]["code"] == RULE["code"] and snap["rule"]["version"]
    assert snap["window"]["start_local"].endswith(("EST", "EDT")) and snap["tz"] == "America/Toronto"
    roles = {s["dis"]: s["role"] for s in snap["series"]}
    assert roles["AHU-1 heating valve"] == "flagged" and roles["AHU-1 DAT SP"] == "setpoint"
    hv = next(s for s in snap["series"] if s["role"] == "flagged")
    assert hv["unit"] == "%" and hv["interval_s"] == 300 and len(hv["t"]) == len(hv["v"]) > 10
    assert snap["faults"] == [[NOW - 5 * H, NOW - 4 * H]]
    assert snap["sufficiency"]["outcome"] == "judged"
    assert {a["what"] for a in snap["assumptions"]} >= {"time zone", "tariff", "cost per hour"}
    # #478: the whole fault's cost, over its own period (one hour at the rule's 2.00 an hour), said with that period
    c = snap["cost"]
    assert c["costed"] and c["tariff"] == "no tariff" and c["cost"] == 2.0 and c["hours"] == 1.0
    assert c["period"]["start"] == NOW - 5 * H and c["period"]["end"] == NOW - 4 * H
    assert c["formula"].startswith("1.000 h in fault from ") and c["formula"].endswith(": 1.000 h x 2.0000/h = 2.00")
    # the per-day figure is the past week's cost over 7 days (#476 review H4), never one hour times 24
    assert c["per_day"] == round(2.0 / 7, 2) and "a day over the past 7 days" in c["per_day_words"]
    with app.pool.connection() as conn:
        body, digest = conn.execute("SELECT evidence, checksum FROM finding_snapshots").fetchone()
    import hashlib

    assert hashlib.sha256(body.encode()).hexdigest() == digest


def test_frozen_evidence_is_never_recalculated_and_a_recompute_adds_a_dated_snapshot(app):
    """R3 and §4.5: late data, a rule change, a tariff and a recompute leave the creation snapshot as it was."""
    from baler.single import energy

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    before = fx.snapshots(app, f["id"])[0]
    write(app, "alpha.ahu1.hv", NOW - 6 * H, NOW, step=60, value=lambda t: 99.0)  # late, backfilled data
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET code = 'held(his.gt(50), 60)', cost_per_hour = 9 WHERE id = 'r-hc'")
        conn.execute("DELETE FROM alarms")  # the engine rejudged the period away
    t = energy.save_tariff(app, {"name": "Flat", "rate": 0.2, "is_default": True})
    energy.assign(app, "@" + "alpha", t["id"])
    fx.sync(app, NOW + D)
    fx.public(app, fx.load(app, f["id"]), None, full=True)
    assert fx.snapshots(app, f["id"])[0] == before
    fx.act(app, f["id"], "recompute", {}, OPERATOR, now=NOW + D)
    snaps = fx.snapshots(app, f["id"])
    assert [s["kind"] for s in snaps] == ["creation", "recompute"]
    assert snaps[0] == before and snaps[1]["rule"]["code"] == "held(his.gt(50), 60)" and snaps[1]["at"] == NOW + D
    assert snaps[1]["checksum"] != before["checksum"]


def test_the_database_refuses_to_change_or_remove_evidence_and_history_and_to_delete_a_finding(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    with app.pool.connection() as conn:
        for sql in ("UPDATE finding_snapshots SET evidence = '{}'", "DELETE FROM finding_snapshots",
                    "UPDATE finding_events SET note = 'x'", "DELETE FROM finding_events", "DELETE FROM findings"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM findings").fetchone()[0] == 1


def test_an_edit_cannot_reach_the_frozen_fields_and_each_change_is_in_the_history(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    for bad in ({"first_seen": 0}, {"cost": 1}, {"rule_id": "x"}, {"snapshots": []}, {"state": "verified"}):
        with pytest.raises(fx.FindingError):
            fx.edit(app, f["id"], bad, OPERATOR, now=NOW)
    fx.edit(app, f["id"], {"owner_name": "Acme Controls", "due": "2027-01-08",
                           "measure": {"description": "Repair valve", "annual_cost": 1200, "implementation_cost": 600}},
            OPERATOR, now=NOW)
    g = fx.public(app, fx.load(app, f["id"]), None, full=True)
    assert g["payback_years"] == 0.5 and g["due_local"].startswith("2027-01-08 23:59")
    change = g["history"][-1]
    assert change["action"] == "changed" and change["who"] == "Olive Operator"
    assert change["detail"]["owner_name"] == {"from": None, "to": "Acme Controls"}


# ------------------------------------------------------------------ the states and A2, A3

def test_a2_a_fixed_or_verified_finding_that_fires_again_is_the_same_finding_recurred(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW + H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(app, p, NOW, NOW + 3 * H)  # still reporting (a fault on data that has stopped is not a recurrence: A6)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 2 * H)
    fx.sync(app, NOW + 3 * H)
    g = fx.public(app, fx.load(app, f["id"]), None, full=True)
    assert (g["id"], g["ref"], g["state"], g["recurrences"]) == (f["id"], "F-1", "recurred", 1)
    rec = next(e for e in g["history"] if e["action"] == "recurred")
    assert rec["detail"]["reversal_at"] == NOW + 2 * H and rec["who_kind"] == "system"
    assert [s["kind"] for s in g["snapshots"]] == ["creation", "recurrence"]
    assert [e["action"] for e in g["history"]][:2] == ["created", "reported fixed"]  # earlier history kept


def test_a3_wont_fix_stays_closed_when_the_rule_fires_again_and_counts_it_silently(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    with pytest.raises(fx.FindingError):
        fx.act(app, f["id"], "wontfix", {"reason": "because"}, OPERATOR, now=NOW)  # from the list only
    fx.act(app, f["id"], "wontfix", {"reason": "required operation or by design"}, OPERATOR, now=NOW)
    n = len(fx.history(app, f["id"]))
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(app, p, NOW, NOW + 3 * H)
    for k in range(3):
        alarm(app, "r-hc", "alpha.ahu1.hv", NOW + k * H, NOW + k * H + 600)
        fx.sync(app, NOW + k * H + 900)
    g = fx.load(app, f["id"])
    assert (g["state"], g["silent"], g["occurrences"]) == ("wontfix", 3, 1)
    assert len(fx.history(app, f["id"])) == n
    assert [x for x in fx.listing(app, _everything(), state="open", now=NOW) if x["id"] == f["id"]] == []


def test_the_steps_a_state_does_not_allow_are_refused_with_the_reason(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "ack", {}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError) as e:
        fx.act(app, f["id"], "ack", {}, OPERATOR, now=NOW)
    assert e.value.status == 409
    with pytest.raises(fx.FindingError) as e:
        fx.act(app, f["id"], "verify", {}, OPERATOR, now=NOW)  # nothing confirms "verified" before the data does
    assert e.value.status == 409 and "proposes" in str(e.value)
    with pytest.raises(fx.FindingError):
        fx.act(app, f["id"], "assign", {"owner_name": "Acme"}, OPERATOR, now=NOW)  # no way to reach them
    g = fx.act(app, f["id"], "assign", {"owner_name": "Acme", "owner_email": "svc@acme.example", "due": "2027-01-04"},
               OPERATOR, now=NOW)
    assert g["state"] == "assigned" and g["owner_name"] == "Acme"


def test_safety_findings_are_never_snoozed_and_an_operator_cannot_close_one_as_wont_fix(app):
    from baler.single import site_settings

    site_settings.put(app, {"finding_rules": {"r-hc": {"class": "safety"}}}, "admin")
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    assert f["class"] == "safety"
    with pytest.raises(fx.FindingError, match="never snoozed"):
        fx.act(app, f["id"], "snooze", {"until": "2027-01-01"}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError) as e:
        fx.act(app, f["id"], "wontfix", {"reason": "accepted by owner"}, OPERATOR, now=NOW)
    assert e.value.status == 403


def test_a_snooze_hides_until_its_date_and_then_ends_on_its_own_in_the_history(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    g = fx.act(app, f["id"], "snooze", {"until": NOW + 2 * D}, OPERATOR, now=NOW)
    assert fx.public(app, g, None, now=NOW)["snoozed"]
    fx.sync(app, NOW + 3 * D)
    g = fx.load(app, f["id"])
    assert g["snooze_until"] is None and fx.history(app, f["id"])[-1]["action"] == "snooze ended"


# ------------------------------------------------------------------ A4, A5: verification from data

def _fixed(app, fault_at):
    alarm(app, "r-hc", "alpha.ahu1.hv", fault_at, fault_at + H)
    fx.sync(app, fault_at + 2 * H)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator", "found": "linkage slipped"}, OPERATOR,
           now=fault_at + 3 * H)
    return f["id"]


def test_a4_verified_is_proposed_after_the_clear_period_and_confirmed_by_name_in_one_step(app):
    fid = _fixed(app, NOW - 3 * D + H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp"):
        write(app, p, NOW, NOW + 9 * D)
    fx.sync(app, NOW + 4 * D)
    st = fx.load(app, fid)["check_state"]
    assert st["status"] == "waiting" and st["of"] == 7 and 0 < st["days_clear"] < 7
    fx.sync(app, NOW + 9 * D - 60)
    g = fx.load(app, fid)
    assert g["state"] == "fixed" and g["check_state"]["status"] == "ready"  # proposed, never closed by Baler
    snaps = fx.snapshots(app, fid)
    assert snaps[-1]["kind"] == "verification" and snaps[-1]["window"]["start"] == g["fixed_at"]
    v = fx.act(app, fid, "verify", {}, OPERATOR, now=NOW + 9 * D)
    assert (v["state"], v["verified_by"]) == ("verified", "Olive Operator")
    last = fx.history(app, fid)[-1]
    assert last["detail"]["snapshot"] == snaps[-1]["id"] and last["detail"]["days_clear"] >= 7


def test_a4_the_clear_period_must_include_the_day_types_the_fault_happened_on(app):
    sat = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc).timestamp()  # a Saturday
    write(app, "alpha.ahu1.hv", sat - H, sat + 2 * H)  # judged on readings (fault_validity)
    alarm(app, "r-hc", "alpha.ahu1.hv", sat, sat + H)
    fx.sync(app, sat + 2 * H)
    f = only(app, subject=EQ["alpha.ahu1"])
    fixed_at = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc).timestamp()  # Monday
    fx.act(app, f["id"], "fixed", {"done": "x"}, OPERATOR, now=fixed_at)
    for p in ("alpha.ahu1.hv",):
        write(app, p, fixed_at, fixed_at + 12 * D)
    st = fx.clear_check(app, fx.load(app, f["id"]), fx.reporting(app, fixed_at + 6 * D), fixed_at + 6 * D)
    assert st["status"] == "waiting" and st["day_types_needed"] == ["weekend"]
    from baler.single import site_settings

    site_settings.put(app, {"findings": {"clear_days": 4}}, "admin")
    st = fx.clear_check(app, fx.load(app, f["id"]), fx.reporting(app, fixed_at + 5 * D + H), fixed_at + 5 * D + H)
    assert st["status"] == "conditions_not_seen" and "weekend" in st["reason"] and st["days_clear"] == 4
    st = fx.clear_check(app, fx.load(app, f["id"]), fx.reporting(app, fixed_at + 7 * D), fixed_at + 7 * D)
    assert st["status"] == "ready" and "weekend" in st["day_types_seen"]


def test_a5_missing_data_stops_the_clock_and_never_closes_or_proposes(app):
    fid = _fixed(app, NOW - 3 * D + H)
    # no data after NOW: the points stop reporting
    fx.sync(app, NOW + 9 * D)
    g = fx.load(app, fid)
    assert g["state"] == "fixed" and g["check_state"]["status"] == "not_judged"
    assert "not reporting" in g["check_state"]["reason"]
    assert fx.state_word(g, NOW + 9 * D).startswith("Fixed, awaiting verification: not judged since")
    assert [s["kind"] for s in fx.snapshots(app, fid)] == ["creation"]
    with pytest.raises(fx.FindingError):
        fx.act(app, fid, "verify", {}, OPERATOR, now=NOW + 9 * D)


def test_confirmer_must_differ_is_a_site_setting_off_by_default(app):
    from baler.single import site_settings

    fid = _fixed(app, NOW - 3 * D + H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp"):
        write(app, p, NOW, NOW + 9 * D)
    fx.sync(app, NOW + 9 * D - 60)
    site_settings.put(app, {"findings": {"confirmer_must_differ": True}}, "admin")
    with pytest.raises(fx.FindingError, match="someone else"):
        fx.act(app, fid, "verify", {}, OPERATOR, now=NOW + 9 * D)
    assert fx.act(app, fid, "verify", {}, OTHER, now=NOW + 9 * D)["verified_by"] == "Oscar Other"


# ------------------------------------------------------------------ A6: dead data

def test_a6_a_connection_that_stops_is_one_data_item_and_raises_no_equipment_faults(app):
    # zulu's only point stops reporting three hours before NOW; its rules then fire on stale data
    with app.pool.connection() as conn:
        hist.delete_point_range(conn, uri("zulu.ahu1.dat"), int((NOW - 3 * H) * 1000), int((NOW + 1) * 1000))
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - H)
    alarm(app, "r-stale", "zulu.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    zulu = [f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["site"] == SITE["zulu"]]
    assert [(f["kind"], f["class"], f["rule_id"]) for f in zulu] == [("data", "data", fx.NOT_REPORTING)]
    assert zulu[0]["title"] == "Not reporting: Haystack source site" and zulu[0]["occurring"]
    assert not [f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["rule_id"] == "r-stale"]
    write(app, "zulu.ahu1.dat", NOW, NOW + H)
    fx.sync(app, NOW + H)
    assert not fx.load(app, zulu[0]["id"])["occurring"]


# ------------------------------------------------------------------ CX-2 and the routes

@pytest.fixture
def served(app):
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("operator@example.com", PW, "operator", sites=[SITE["alpha"]])
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW},
                            timeout=10).json()["token"] for r in ("admin", "operator", "viewer")}
    yield base, {r: {"Authorization": f"Bearer {t}"} for r, t in tok.items()}
    srv.shutdown()


def test_cx2_raise_a_finding_from_a_fault_in_one_call_and_again_gets_the_same_one(app, served):
    base, h = served
    write(app, "alpha.ahu2.dat", NOW - 30 * D - H, NOW - 29 * D)  # judged on readings (fault_validity)
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 30 * D, NOW - 29 * D, backfilled=1)  # history: no finding of its own
    r = requests.post(base + "/findings", headers=h["operator"], json={"rule_id": "r-hc", "equip": "@" + EQ["alpha.ahu2"]})
    assert r.status_code == 201, r.text
    f = r.json()
    assert f["created"] and f["equip_dis"] == "AHU-2" and f["ref"] == "F-1" and f["created_by"] == "operator@example.com"
    again = requests.post(base + "/findings", headers=h["operator"], json={"rule_id": "r-hc", "equip": "@" + EQ["alpha.ahu2"]})
    assert again.status_code == 200 and again.json()["id"] == f["id"] and not again.json()["created"]
    one = requests.get(f"{base}/findings/{f['id']}", headers=h["operator"]).json()
    assert one["snapshots"][0]["window"]["start_local"] and one["history"][0]["action"] == "created"


def test_roles_and_sites_on_the_routes(app, served):
    base, h = served
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 5 * H)
    fx.sync(app, NOW)
    alpha = only(app, subject=EQ["alpha.ahu1"])
    zulu = only(app, subject=EQ["zulu.ahu1"])
    # a viewer reads, and is told who can act
    assert requests.get(f"{base}/findings/{alpha['id']}", headers=h["viewer"]).status_code == 200
    r = requests.post(f"{base}/findings/{alpha['id']}/ack", headers=h["viewer"], json={})
    assert r.status_code == 403 and "operators and admins" in r.json()["error"]
    r = requests.patch(f"{base}/findings/{alpha['id']}", headers=h["viewer"], json={"owner_name": "x"})
    assert r.status_code == 403
    # the viewer sees what the rule looks for, not its code
    snap = requests.get(f"{base}/findings/{alpha['id']}", headers=h["viewer"]).json()["snapshots"][0]
    assert "code" not in snap["rule"] and snap["rule"]["name"]
    # an operator limited to alpha: zulu's finding doesn't exist for them
    listed = requests.get(f"{base}/findings?state=all", headers=h["operator"]).json()
    assert {f["id"] for f in listed} == {alpha["id"]} and "zulu" not in json.dumps(listed).lower()
    for m, p in (("GET", ""), ("PATCH", ""), ("POST", "/ack"), ("POST", "/recompute")):
        r = requests.request(m, f"{base}/findings/{zulu['id']}{p}", headers=h["operator"], json={})
        assert r.status_code == 404 and "zulu" not in r.text.lower(), (m, p)
    assert fx.load(app, zulu["id"])["state"] == "new"
    r = requests.post(base + "/findings", headers=h["operator"], json={"rule_id": "r-hc", "equip": "@" + EQ["zulu.ahu1"]})
    assert r.status_code == 404
    assert requests.post(f"{base}/findings/{alpha['id']}/ack", headers=h["operator"], json={}).status_code == 200


# ------------------------------------------------------------------ the slice-1 review

def test_times_are_stored_in_seconds_and_a_bad_time_is_refused_not_stored(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    g = fx.edit(app, f["id"], {"due": "2027-01-08T10:00:00Z"}, OPERATOR, now=NOW)
    assert g["due_at"] == datetime(2027, 1, 8, 10, tzinfo=timezone.utc).timestamp()
    for bad in (float("inf"), 1e15, "next tuesday", "2027-13-45", True, ["2027-01-01"], -5):
        with pytest.raises(fx.FindingError):
            fx.edit(app, f["id"], {"due": bad}, OPERATOR, now=NOW)
        with pytest.raises(fx.FindingError):
            fx.act(app, f["id"], "snooze", {"until": bad}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError):
        fx.act(app, f["id"], "snooze", {}, OPERATOR, now=NOW)
    assert fx.listing(app, _everything(), state="all", now=NOW)  # the list still reads


def test_verified_is_never_proposed_while_the_fault_is_on_or_over_a_day_it_came_back(app):
    fid = _fixed(app, NOW - 3 * D + H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(app, p, NOW, NOW + 12 * D)
    at = NOW + 4 * D
    before = fx.clear_check(app, fx.load(app, fid), fx.reporting(app, at), at)
    # a fault judged later over the clear period (backfilled): that day is not a clear day
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 2 * D, NOW + 2 * D + H, backfilled=1)
    st = fx.clear_check(app, fx.load(app, fid), fx.reporting(app, at), at)
    assert (st["fault_days"], st["days_clear"]) == (1, before["days_clear"] - 1) and st["status"] == "waiting"
    # the fault starts again (opened before the fix was reported, never cleared): never proposed
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * D + 2.5 * H)
    st = fx.clear_check(app, fx.load(app, fid), fx.reporting(app, NOW + 12 * D - 60), NOW + 12 * D - 60)
    assert st["status"] == "still_on"
    fx.sync(app, NOW + 12 * D - 60)
    g = fx.load(app, fid)
    assert g["state"] == "fixed" and g["check_state"]["status"] == "still_on"  # a fault from before the fix: no recurrence
    assert [s["kind"] for s in fx.snapshots(app, fid)] == ["creation"]


def test_a_fault_on_points_that_have_stopped_reporting_reopens_nothing(app):
    fid = _fixed(app, NOW - 3 * D + H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 5 * H)  # the data stopped at NOW
    fx.sync(app, NOW + 6 * H)
    assert fx.load(app, fid)["state"] == "fixed"


def test_a_snapshot_never_holds_another_sites_parameter_overrides(app):
    with app.pool.connection() as conn:
        cid = conn.execute("INSERT INTO calcs (name, shape, version, enabled, created_at) VALUES ('Cold supply', "
                           "'periods', 1, 1, 0) RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO calc_versions (calc_id, version, definition, state, saved_at) VALUES (?, 1, ?, "
                     "'live', 0)",
                     (cid, json.dumps({"expr": "dat < limit", "params": {"limit": {"default": 50}}})))
        for scope, ref, v in (("equip", EQ["zulu.ahu1"], 40), ("site", SITE["zulu"], 41), ("equip", EQ["alpha.ahu1"], 42),
                              ("portfolio", "*", 45)):
            conn.execute("INSERT INTO calc_params (calc_id, param, scope, scope_ref, value, who, at) VALUES "
                         "(?, 'limit', ?, ?, ?, 'zed@zulu.example', 0)", (cid, scope, ref, json.dumps(v)))
    rule = fx._rule_as_judged(app, {"calc_id": cid}, f"calc:{cid}", EQ["alpha.ahu1"], SITE["alpha"])
    assert sorted(o["value"] for o in rule["overrides"]) == [42, 45]
    assert "zulu" not in json.dumps(rule)


def test_a_finding_and_its_creation_snapshot_are_written_together(app, monkeypatch):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)

    def broken(*a, **k):
        raise RuntimeError("history unreadable")

    real = fx.evidence
    monkeypatch.setattr(fx, "evidence", broken)
    out = fx.sync(app, NOW)
    assert out["failed"] == 1
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM findings WHERE kind != 'data'").fetchone()[0] == 0
    monkeypatch.setattr(fx, "evidence", real)
    fx.sync(app, NOW + 60)  # its alarm is read again
    f = only(app, subject=EQ["alpha.ahu1"])
    assert [s["kind"] for s in fx.snapshots(app, f["id"])] == ["creation"]


def test_inputs_that_are_not_numbers_or_short_text_are_refused(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    for bad in (float("nan"), "lots", True):
        with pytest.raises(fx.FindingError):
            fx.act(app, f["id"], "fixed", {"done": "x", "actual_cost": bad}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError):
        fx.act(app, f["id"], "assign", {"owner_name": "A", "owner_email": "a@b.c", "how": {"x": 1}}, OPERATOR, now=NOW)


def test_confirmer_must_differ_goes_by_account_not_by_name(app):
    from baler.single import site_settings

    fid = _fixed(app, NOW - 3 * D + H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp"):
        write(app, p, NOW, NOW + 9 * D)
    fx.sync(app, NOW + 9 * D - 60)
    site_settings.put(app, {"findings": {"confirmer_must_differ": True}}, "admin")
    namesake = {**OTHER, "who": OPERATOR["who"]}  # another account with the same name
    assert fx.act(app, fid, "verify", {}, namesake, now=NOW + 9 * D)["state"] == "verified"


def test_a_point_that_never_reported_raises_no_data_finding(app):
    with app.pool.connection() as conn:
        conn.execute("UPDATE points SET last_ts = NULL WHERE uri = ?", (uri("zulu.ahu1.dat"),))
        hist.delete_point_range(conn, uri("zulu.ahu1.dat"), 0, int((NOW + 1) * 1000))
        conn.execute("UPDATE points SET last_ts = NULL WHERE uri = ?", (uri("zulu.ahu1.dat"),))
    fx.sync(app, NOW)
    assert not [f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["site"] == SITE["zulu"]]


def test_a_finding_made_safety_loses_its_snooze_and_recompute_is_limited(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "snooze", {"until": NOW + 2 * D}, OPERATOR, now=NOW)
    g = fx.edit(app, f["id"], {"class": "safety"}, OPERATOR, now=NOW)
    assert g["class"] == "safety" and g["snooze_until"] is None
    fx.act(app, f["id"], "recompute", {}, OPERATOR, now=NOW + H)
    with pytest.raises(fx.FindingError, match="once an hour"):
        fx.act(app, f["id"], "recompute", {}, OPERATOR, now=NOW + H + 60)


def test_what_a_finding_is_cannot_be_rewritten_in_the_database(app):
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    with app.pool.connection() as conn:
        for sql in ("UPDATE findings SET number = 9", "UPDATE findings SET subject = 'x'",
                    "UPDATE findings SET first_seen = 0", "UPDATE findings SET rule_id = 'y'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


def test_occurring_follows_the_alarms_and_the_list_pages(app):
    a1 = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    assert only(app, subject=EQ["alpha.ahu1"])["occurring"]
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW, a1))
    fx.sync(app, NOW + 60)
    assert not only(app, subject=EQ["alpha.ahu1"])["occurring"]
    one = fx.listing(app, _everything(), state="all", now=NOW, limit=1)
    two = fx.listing(app, _everything(), state="all", now=NOW, limit=1, offset=1)
    assert len(one) == len(two) == 1 and one[0]["id"] != two[0]["id"]


# ------------------------------------------------------------------ the frozen record module (reused by file 17)

def test_a_frozen_record_is_sealed_checked_listed_and_never_changed(app):
    text, digest = frozen.seal({"b": 1, "a": [1.5, "x"]})
    assert text == '{"a": [1.5, "x"], "b": 1}' and frozen.verify(text, digest) and not frozen.verify(text + " ", digest)
    with pytest.raises(ValueError):
        frozen.seal({"x": float("nan")})
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    with app.pool.connection() as conn:
        with pytest.raises(ValueError, match="does not match"):
            frozen.create(conn, "finding_snapshots", f["id"], "recompute", NOW, "x", text, "0" * 64)
        with pytest.raises(ValueError, match="not a frozen table"):
            frozen.create(conn, "findings; DROP TABLE x", f["id"], "k", NOW, "x", text, digest)
        sid = frozen.create(conn, "finding_snapshots", f["id"], "recompute", NOW, "tester", text, digest)
        rows = frozen.list_by_owner(conn, "finding_snapshots", f["id"])
        assert [r["kind"] for r in rows] == ["creation", "recompute"] and all(r["intact"] for r in rows)
        assert rows[-1] == {"id": sid, "kind": "recompute", "at": NOW, "who": "tester", "checksum": digest,
                            "body": {"a": [1.5, "x"], "b": 1}, "intact": True, "event_id": None}
        for sql in ("UPDATE finding_snapshots SET who = 'y'", "DELETE FROM finding_snapshots",
                    ("INSERT OR REPLACE INTO finding_snapshots (id, finding_id, kind, at, who, evidence, checksum) "
                     f"VALUES ({sid}, {f['id']}, 'forged', 0, 'x', '{{}}', 'x')")):
            with pytest.raises(sqlite3.Error, match="frozen evidence is never"):
                conn.execute(sql)
        # nor can a finding or its history be replaced over the top (REPLACE fires no DELETE trigger)
        ev = conn.execute("SELECT id FROM finding_events LIMIT 1").fetchone()[0]
        for sql in (("INSERT OR REPLACE INTO finding_events (id, finding_id, at, who, who_kind, action) "
                     f"VALUES ({ev}, {f['id']}, 0, 'x', 'user', 'forged')"),
                    "INSERT OR REPLACE INTO findings SELECT * FROM findings",
                    ("INSERT OR REPLACE INTO findings (site, number, kind, rule_id, subject, title, class, state, "
                     "first_seen, last_seen, created_at, updated_at) SELECT site, number, 'manual', NULL, 'x', 't', "
                     f"'energy', 'new', 0, 0, 0, 0 FROM findings WHERE id = {f['id']}")):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM findings").fetchone()[0] == 1
    assert [s["intact"] for s in fx.snapshots(app, f["id"])] == [True]  # the creation snapshot: its event made it
    # the one written here, straight through frozen.create, no event of the finding produced: not its evidence
    assert [(s["kind"], s["unlinked"]) for s in fx.snapshots(app, f["id"], unlinked=True)] == \
        [("recompute", "unlinked evidence, not used: no event produced it")]
    assert fx.history(app, f["id"])[0]["action"] == "created"
    assert "_not_replaced BEFORE INSERT ON finding_snapshots" in frozen.ddl("finding_snapshots", "finding_id")
    with pytest.raises(ValueError, match="not a frozen table"):
        frozen.ddl("baselines; DROP TABLE x", "id")


# ------------------------------------------------------------------ review 5: an open finding whose data stopped

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}


def _surfaces(app, fid, at):
    from baler.single import findings_export as fe
    from baler.single import findings_handoff as fh

    f = fx.public(app, fx.load(app, fid), None, at)
    m = fe.model(app, ADMIN, None, "all", at)
    row = next(r for r in m["rows"] if r["full"]["id"] == fid)
    return {"word": f["state_word"], "sentence": f["sentence"],
            "email": fh.text(app, fx.load(app, fid), None, "x", None, at),
            "page": fh.page(app, {"name": "Pat", "expires_at": at + D}, fx.load(app, fid), "t"),
            "export": row["cells"][fe._COL["Status"]], "provisional": " ".join(m["provisional"])}


def test_an_open_finding_whose_data_stopped_never_reads_not_happening_now(app):
    aid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    with app.pool.connection() as conn:  # the engine clears the alarm once the data is past its look-back
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW + 1 * H, aid))
    later = NOW + 6 * H
    fx.sync(app, later)
    s = _surfaces(app, fid, later)
    # #472: "cannot be checked now", with judgeable()'s reason, on every surface: never "not happening now"
    said = "cannot be checked now: 1 of 1 of its points not reporting since"
    assert s["word"].startswith(said[:1].upper() + said[1:]), s["word"]
    assert said in s["sentence"] and "not happening now" not in s["sentence"], s["sentence"]
    # someone outside is told since when, never why (#579)
    assert "; not judged since " in s["email"] and "1 of 1" not in s["email"], s["email"]
    assert "Not judged since " in s["page"] and "1 of 1" not in s["page"] and "Not happening right now" not in s["page"]
    assert s["export"] == s["word"], s["export"]
    assert "not judged now" in s["provisional"], s["provisional"]
    # the same finding with its data still coming in: the fault is judged off, and says when it stopped
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv"):
        write(app, p, NOW, later + 60)
    s = _surfaces(app, fid, later)
    assert s["word"] == f"Stopped {fx.local(NOW + 1 * H, fx.site_tz(app, fx.load(app, fid)['site']))}", s["word"]
    assert "stopped " in s["email"] and "not judged now" not in s["provisional"]


def test_a_findings_id_cannot_be_changed_or_used_to_replace_another(app, tmp_path):
    from baler.single.app import App

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 5 * H)
    fx.sync(app, NOW)
    with app.pool.connection() as conn:
        a, b = [i for (i,) in conn.execute("SELECT id FROM findings ORDER BY id")]
        for sql in (f"UPDATE OR REPLACE findings SET id = {a} WHERE id = {b}", f"UPDATE findings SET id = 99 WHERE id = {a}"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
        assert [i for (i,) in conn.execute("SELECT id FROM findings ORDER BY id")] == [a, b]
    # a database made before this guard gets it on opening
    other = App(tmp_path / "old", graph_in_memory=True)
    with other.pool.connection() as conn:
        conn.execute("DROP TRIGGER findings_identity_v4")
        conn.execute("DROP TRIGGER findings_rule")
        conn.execute("DROP TRIGGER findings_first_seen")
        conn.execute("CREATE TRIGGER findings_identity BEFORE UPDATE OF site ON findings "
                     "BEGIN SELECT RAISE(ABORT, 'old'); END")
    other.close()
    other = App(tmp_path / "old", graph_in_memory=True)
    with other.pool.connection() as conn:
        names = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    other.close()
    assert {"findings_identity_v4", "findings_rule", "findings_first_seen"} <= names
    assert not names & {"findings_identity", "findings_identity_v3"}
    # its rule changes only to follow its pack rule switched on again (#396): never for a rule of its own
    with app.pool.connection() as conn:
        for sql in ("UPDATE findings SET rule_id = 'r-other' WHERE id = ?", "UPDATE findings SET rule_id = NULL WHERE id = ?"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, (a,))
    # a first seen only ever moves earlier (#396: a period found in stored history), never later, never away
    with app.pool.connection() as conn:
        conn.execute("UPDATE findings SET first_seen = first_seen - 60 WHERE id = ?", (a,))
        for sql in ("UPDATE findings SET first_seen = first_seen + 120 WHERE id = ?",
                    "UPDATE findings SET first_seen = NULL WHERE id = ?"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, (a,))


def test_a_findings_log_keeps_samples_only_where_a_format_uses_them(app, monkeypatch):
    from baler.single import findings_export as fe
    from baler.single import findings_pdf as fp

    for p in ("alpha.ahu1.hv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        alarm(app, "r-hc", p, NOW - 5 * H)
    fx.sync(app, NOW)
    monkeypatch.setattr(fe, "MAX_CHARTS", 1)
    monkeypatch.setattr(fe, "MAX_EVIDENCE_ROWS", 1)
    m = fe.model(app, ADMIN, None, "all", NOW)
    assert len(m["rows"]) == 3

    def samples(snap):
        return sum(len(s.get("t") or []) for s in (snap or {}).get("series") or [])

    assert samples(m["rows"][0]["first"]) > 0
    assert [samples(r["first"]) for r in m["rows"][1:]] == [0, 0]
    assert all(samples(s) == 0 for r in m["rows"] for s in r["full"]["snapshots"])
    assert [r.get("charted") for r in m["rows"]] == [True, False, False]
    assert all(s["checksum"] and "intact" in s for r in m["rows"] for s in r["full"]["snapshots"])
    book = fe.xlsx(m)
    assert book[:2] == b"PK"
    pdf = fp.render(app, m)
    assert pdf.startswith(b"%PDF")
    import io
    import zipfile

    sheets = " ".join(zipfile.ZipFile(io.BytesIO(book)).read(n).decode() for n in zipfile.ZipFile(io.BytesIO(book)).namelist()
                      if n.endswith(".xml"))
    assert "chart left out: more than 1 charts" in sheets
    # the findings past the cap: the note says where their samples are, and only where they are
    assert "past the Evidence data sheet" in sheets and "the Evidence data sheet holds its samples" not in sheets
    # one cut off partway says so: never "holds its samples" for part of them
    monkeypatch.setattr(fe, "MAX_EVIDENCE_ROWS", samples(m["rows"][0]["first"]) + 1)
    m = fe.model(app, ADMIN, None, "all", NOW)
    assert [r.get("in_evidence") for r in m["rows"]] == ["all", "part", None], [r.get("in_evidence") for r in m["rows"]]


def test_the_hand_off_says_when_the_evidence_a_finding_was_raised_on_is_doubtful(app, monkeypatch):
    from baler.single import findings_handoff as fh

    real = fx.settings
    monkeypatch.setattr(fx, "settings", lambda a: {**real(a), "clear_coverage": 2.0})  # never enough data
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    monkeypatch.setattr(fx, "settings", real)
    f = only(app, subject=EQ["alpha.ahu1"])
    assert f["judged"].startswith("not judged"), f["judged"]
    email = fh.text(app, fx.load(app, f["id"]), None, "x", None, NOW)
    page = fh.page(app, {"name": "Pat", "expires_at": NOW + D}, fx.load(app, f["id"]), "t")
    assert f"Data: {f['judged']}" in email, email
    assert "Data: not judged" in page


def test_one_findings_log_is_made_at_a_time(app, monkeypatch):
    from baler.single import findings_export as fe
    from baler.single import findings_pdf as fp

    assert getattr(fe, "one_at_a_time", None) is not None, "no limit on findings logs made at once"
    monkeypatch.setattr(fe, "WAIT_S", 0.2)
    with fe.one_at_a_time():  # another log being made
        for build in (fe.build, fp.build):
            with pytest.raises(fe.Busy, match="another findings log"):
                build(app, ADMIN, None, "all", NOW)
    assert fe.build(app, ADMIN, None, "all", NOW)[0][:2] == b"PK"


# ------------------------------------------------------------------ re-review: one dead sensor on a reporting unit

def _one_point_stopped(app):
    """hv flagged; hv stops at NOW, the unit's other points keep reporting; the engine clears the alarm."""
    aid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    later = NOW + 6 * H
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, NOW, later)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW + 1 * H, aid))
    fx.sync(app, later)
    return fid, later


def test_today_never_calls_a_finding_whose_sensor_stopped_cleared_or_not_now(app):
    from baler.single import findings_morning as fm

    _fid, later = _one_point_stopped(app)
    m = fm.morning(app, ADMIN, SITE["alpha"], later, record=False)
    unit = next(u for u in m["units"] if u["dis"] == "AHU-1")
    assert unit["words"].startswith("Open finding, not judged since"), unit
    assert [x["ref"] for x in m["marks"]["cleared"]] == [], m["marks"]["cleared"]


def test_a_fault_on_now_reads_fault_now_even_with_another_point_stopped(app):
    from baler.single import findings_handoff as fh

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    alarm(app, "r-hc", "alpha.ahu1.dat", NOW - 3 * H)
    fx.sync(app, NOW)
    later = NOW + 6 * H
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(app, p, NOW, later)
    fx.sync(app, later)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    f = fx.public(app, fx.load(app, fid), None, later)
    # the positive verdict, partial: the stopped point doesn't negate it, and every surface says which it lacks
    assert f["occurring"] and f["state_word"] == ("Fault now (1 of 2 points; AHU-1 heating valve not reporting since "
                                                  "2026-12-23 11:55 EST)"), f["state_word"]
    assert "happening now (1 of 2 points; " in fh.text(app, fx.load(app, fid), None, "x", None, later)


def test_a_fixed_finding_whose_data_stopped_never_says_not_happening_now(app):
    from baler.single import findings_handoff as fh

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced valve"}, OPERATOR, now=NOW + 60)
    later = NOW + 6 * H
    fx.sync(app, later)
    f = fx.public(app, fx.load(app, fid), None, later)
    # #472: its sentence says the fault cannot be checked now, with judgeable()'s reason
    assert "not happening now" not in f["sentence"] and "cannot be checked now: 1 of 1 of its points not reporting " \
        "since" in f["sentence"], f["sentence"]
    page = fh.page(app, {"name": "Pat", "expires_at": later + D}, fx.load(app, fid), "t")
    assert "Not happening right now" not in page and "Not judged since " in page and "1 of 1" not in page
    assert "Not judged: not judged" not in page


def test_a_fixed_finding_ready_to_confirm_whose_data_stops_is_not_judged_and_cant_be_verified(app):
    from baler.single import findings_morning as fm

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * D + H, NOW - 3 * D + 2 * H)
    fx.sync(app, NOW - 3 * D + 3 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator", "found": "x"}, OPERATOR, now=NOW - 3 * D + 4 * H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(app, p, NOW, NOW + 9 * D)
    fx.sync(app, NOW + 9 * D + 1.5 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "ready"
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, NOW + 9 * D, NOW + 9 * D + 3 * H)  # only hv stops
    t2 = NOW + 9 * D + 2.2 * H  # within the hour the stored check isn't looked at again
    fx.sync(app, t2)
    g = fx.public(app, fx.load(app, fid), None, t2)
    assert g["state_word"] != "Ready to confirm" and "not judged since" in g["state_word"], g["state_word"]
    m = fm.morning(app, ADMIN, SITE["alpha"], t2, record=False)
    unit = next(u for u in m["units"] if u["dis"] == "AHU-1")
    assert unit["words"].startswith("Fixed finding, not judged since"), unit
    assert not any("Ready to confirm" in str(x) for x in m["came_back"]), m["came_back"]
    with pytest.raises(fx.FindingError, match="not judged since"):
        fx.act(app, fid, "verify", {}, OTHER, now=t2)
