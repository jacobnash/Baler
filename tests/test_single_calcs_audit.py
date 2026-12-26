"""One audit trail per calc (QA A10/B8): every change to what a calc computes or keeps is a row with who,
when, the version, before, after and the reason. Version created, setting changed, accepted, rejected,
rolled back, deleted and restored, override set, cleared and posted again unchanged, switched off by the
engine."""

from __future__ import annotations

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_versions as V
from test_single_calcs_versions import SPREAD, T0, WARM, WHO, now_ms, spread

from baler.single import calc_engine, calc_params, calc_versions, calcs


@pytest.fixture
def app(tmp_path):
    yield from V.app.__wrapped__(tmp_path)


def trail(app, cid):
    return list(reversed(calcs.calc_audit(app, cid)))


def test_every_version_step_is_one_row_with_who_before_after_and_why(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2", "note": "double it"}, WHO)
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    calc_versions.accept(app, cid, 2, WHO, reason="checked against the meter")
    calcs.save(app, {**SPREAD, "id": cid, "expr": "dat - sp + 100"}, "op@example.com")
    calc_versions.reject(app, cid, 3, WHO, reason="wrong offset")
    calc_versions.rollback(app, cid, 1, WHO, reason="back to the original")
    rows = trail(app, cid)
    assert [r["action"] for r in rows] == ["version-created", "version-created", "accept", "version-created",
                                           "reject", "rollback"]
    assert all(r["who"] and r["ts"] for r in rows)
    made = rows[1]
    assert made["version"] == 2 and made["before"] == {"expr": "dat - sp"} and made["after"] == {"expr": "(dat - sp) * 2"}
    assert made["reason"] == "double it" and made["detail"]["state"] == "pending"
    acc = rows[2]
    assert (acc["version"], acc["before"], acc["after"], acc["reason"]) == (2, {"version": 1}, {"version": 2},
                                                                             "checked against the meter")
    assert rows[3]["who"] == "op@example.com"
    rej = rows[4]
    assert (rej["version"], rej["reason"], rej["after"]) == (3, "wrong offset", {"version": 2})
    rb = rows[5]
    assert (rb["before"], rb["after"], rb["reason"]) == ({"version": 2}, {"version": 1}, "back to the original")


def test_a_settings_only_change_says_so_and_delete_and_restore_are_rows(app):
    cid = calcs.save(app, WARM, WHO)["id"]
    calcs.save(app, {**WARM, "id": cid, "cost_per_hour": 5.0}, WHO)
    assert calcs.delete(app, cid, WHO, reason="replaced by the pack rule")
    calcs.restore(app, cid, WHO)
    rows = trail(app, cid)
    assert [r["action"] for r in rows] == ["version-created", "setting-changed", "delete", "restore"]
    assert rows[1]["before"] == {"cost_per_hour": 2.0} and rows[1]["after"] == {"cost_per_hour": 5.0}
    assert rows[2]["reason"] == "replaced by the pack rule" and rows[2]["before"] == {"name": "Zone too warm"}
    assert rows[3]["after"] == {"name": "Zone too warm"}


GAIN = {"name": "Gained", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"}},
        "expr": "dat * gain", "params": {"gain": {"type": "number", "default": 1, "min": 0, "max": 10}}}


def test_overrides_set_cleared_and_posted_again_are_rows_and_a_repeat_changes_nothing(app):
    cid = calcs.save(app, GAIN, WHO)["id"]
    calc_params.set_override(app, cid, "gain", "site", "s1", 2, WHO, "calibration")
    again = calc_params.set_override(app, cid, "gain", "site", "s1", 2, WHO, "calibration")
    assert again["unchanged"] and again["targets"] == 0
    calc_params.clear_override(app, cid, "gain", "site", "s1", WHO, "calibrated at the sensor")
    rows = [r for r in trail(app, cid) if r["action"].startswith("override")]
    assert [r["action"] for r in rows] == ["override-set", "override-unchanged", "override-cleared"]
    assert (rows[0]["before"], rows[0]["after"], rows[0]["reason"]) == (None, 2, "calibration")
    assert (rows[2]["before"], rows[2]["after"], rows[2]["reason"]) == (2, None, "calibrated at the sensor")
    assert rows[0]["detail"]["param"] == "gain" and rows[0]["version"] == 1
    # the repeat wrote one row to the tuning audit, not two
    assert len([a for a in calc_params.audit(app, cid) if a["after"] == 2]) == 1


def test_the_engine_switching_a_calc_off_is_a_row_with_its_reason(app, monkeypatch):
    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: None)  # failing live, past its save (A8)
    from test_single_calcs_versions import write

    write(app, "s1.ahu1.dat", (T0, 70.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    cid = calcs.save(app, {**SPREAD, "expr": "dat - sp * nowhere"}, WHO)["id"]
    for _ in range(calc_engine.MAX_FAILURES):
        calc_engine.tick(app)
    rows = [r for r in trail(app, cid) if r["action"] == "switched-off"]
    assert len(rows) == 1 and rows[0]["who"] == "the engine"
    assert rows[0]["before"] == {"enabled": True} and rows[0]["after"] == {"enabled": False} and rows[0]["reason"]


def test_the_audit_route_returns_the_trail(app):
    cid = calcs.save(app, WARM, WHO)["id"]
    got = calcs.calc_audit(app, cid)
    assert got[0]["action"] == "version-created" and set(got[0]) >= {"ts", "who", "version", "before", "after",
                                                                       "reason", "detail"}


@pytest.mark.parametrize("key,value", [("step", 0), ("step", None), ("lookback_min", 0), ("lookback_min", None),
                                       ("step", True), ("history_days", None)])
def test_a_zero_or_null_setting_is_refused_not_quietly_the_default(app, key, value):
    """QA B2: step 0, step null and lookback 0 were taken as the defaults (900 s, 60 min) without a word."""
    with pytest.raises(calcs.CalcError):
        calcs.parse({**WARM, key: value})
    left_out = {k: v for k, v in WARM.items() if k != key}
    assert calcs.parse(left_out)[key] == {"step": 900, "lookback_min": 60, "history_days": 30}[key]


def test_a_periods_calc_made_as_a_calc_names_and_costs_its_faults_in_fault_history(app):
    """QA B1: its faults were written under calc:<id>, which fault history didn't know, so they showed by
    that id with no cost. They are named and costed from the calc's current version."""
    from test_single_calcs_versions import at, ms, zat

    from baler.single import faults

    zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(7))
    got = faults.history(app, "2026-06-01")
    [row] = got["rows"]
    assert row["rule"] == "Zone too warm" and row["rule_id"] == f"calc:{cid}"
    assert row["hours"] == 0.5 and row["cost"] == 1.0 and row["cost_basis"] == "set on the rule"
    # a settings change through the calc is what costs it next
    calcs.save(app, {**WARM, "id": cid, "cost_per_hour": 4.0}, WHO)
    calc_engine.tick(app, ms(7, 180))
    calc_engine.tick(app, ms(7, 240))
    calc_versions.accept(app, cid, 2, WHO)
    [row] = faults.history(app, "2026-06-01")["rows"]
    assert row["cost"] == 2.0 and at(0)
