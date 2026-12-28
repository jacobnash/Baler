"""QA A8: a calc's expression is tried on a small sample when it is saved (one target's last day; a rule, one
point's last 6 hours), with a short limit. One that fails there, a rule that fails on every step there, or one
that does not finish, is refused at save, naming what was tried and what it said; nothing is written. A good one
says what it was tried on. A calc with no data yet saves (nothing to try it on)."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_periods as P
import test_single_calcs_versions as V
from test_single_calcs_versions import SPREAD, WHO, spread, states

from baler.single import calc_engine, calcs


@pytest.fixture
def app(tmp_path):
    yield from V.app.__wrapped__(tmp_path)


@pytest.fixture
def papp(tmp_path):
    yield from P.app.__wrapped__(tmp_path)


def n_versions(app):
    with app.pool.connection() as conn:
        return conn.execute("SELECT count(*) FROM calc_versions").fetchone()[0]


def test_a_new_calc_whose_expression_fails_on_its_data_is_refused_at_save(app):
    V.write(app, "s1.ahu1.dat", *[(V.T0 + k * V.M, 55.0 + k) for k in range(4)])
    V.write(app, "s1.ahu1.datsp", (V.T0, 55.0))
    # #503: the target by name, and a name error says the names the calc has
    with pytest.raises(calcs.CalcError, match=r"tried on (?!urn:)[^,]+, \d{4}-\d\d-\d\d \d\d:\d\d UTC to .*: .*NameError.*nope"
                                              r".*its inputs \(dat, sp\).*press Save anyway"):
        calcs.save(app, {**SPREAD, "expr": "dat - nope"}, WHO)
    assert n_versions(app) == 0


def test_a_new_version_that_fails_is_refused_and_the_calc_is_as_it_was(app):
    cid = spread(app)
    with pytest.raises(calcs.CalcError, match="ZeroDivisionError"):
        calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) // 0 + 1 // 0"}, WHO)
    assert states(app, cid) == {1: "current"}


def test_an_expression_that_never_ends_is_stopped_at_the_short_limit_and_refused(app, monkeypatch):
    cid = spread(app)
    monkeypatch.setattr(calc_engine, "DRY_CALL_S", 2.0)
    t0 = time.time()
    with pytest.raises(calcs.CalcError, match=r"went over its limit of 2 s \(BALER_CALC_DRY_CALL_S\)"):
        calcs.save(app, {**SPREAD, "id": cid, "expr": "dat - sp + max(1 for _ in iter(int, 1))"}, WHO)
    assert time.time() - t0 < 15 and states(app, cid) == {1: "current"}


def test_a_good_version_says_what_it_was_tried_on(app):
    cid = spread(app)
    out = calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    assert out["state"] == "pending" and out["sample"]["values"] == 4 and out["sample"]["end"].endswith("UTC")
    assert out["sample"]["target"] == "urn:equip:haystack:site:s1.ahu1" or "ahu1" in out["sample"]["target"]


def test_a_calc_with_no_data_yet_saves(app):
    out = calcs.save(app, {**SPREAD, "expr": "dat - nope"}, WHO)  # nothing to try it on: found when it runs
    assert out["state"] == "current" and "sample" not in out


def test_a_rule_failing_on_every_step_is_refused_but_one_failing_on_some_is_saved(papp):
    P.write(papp, *[(k, 95.0 if k == 4 else 76.0) for k in range(9)])  # one reading over 90, mid-sample
    with pytest.raises(calcs.CalcError, match=r"every one of its \d+ steps with data failed: .*ZeroDivisionError"):
        calcs.save(papp, {**P.WARM, "form": "window", "expr": "(1 / 0) > 1"}, WHO)
    some = {**P.WARM, "form": "window", "expr": "(1 / 0) if (latest > 90).any() else latest > 75"}
    out = calcs.save(papp, some, WHO)  # data-dependent: fails on the steps with a reading over 90 only
    assert out["sample"]["errors"] and out["sample"]["errors"] < out["sample"]["steps"]


def test_saving_the_current_definition_again_or_a_rollback_does_not_try_it_again(app, monkeypatch):
    cid = spread(app)
    tried = []
    real = calc_engine.dry_run
    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: tried.append(1) or real(*a, **k))
    assert calcs.save(app, {**SPREAD, "id": cid}, WHO)["state"] == "unchanged" and tried == []
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    assert tried == [1]
    calc_engine.tick(app, V.now_ms(6))
    calc_engine.tick(app, V.now_ms(7))
    from baler.single import calc_versions

    calc_versions.accept(app, cid, 2, WHO, reason="ok")
    with app.pool.connection() as conn:  # the old values no longer kept: the rollback recomputes as version 3
        conn.execute("DELETE FROM calc_stage WHERE calc_id = ? AND kind = 'kept'", (cid,))
    assert calc_versions.rollback(app, cid, 1, WHO, reason="back")["version"] == 3 and tried == [1]


def test_a_moved_rules_edit_that_fails_its_sample_is_a_400_and_the_rule_is_unchanged(papp):
    import threading

    import requests

    from baler.single import alarms, calc_periods
    from baler.single.app import make_server

    P.write(papp, *[(k, 76.0) for k in range(8)])
    with papp.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                     "VALUES ('w', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60)", (P.WARM["targets"],))
    calc_periods.migrate_rule(papp, next(r for r in alarms.rules(papp) if r["id"] == "w"), WHO)
    papp.accounts.create_user("a@example.com", "pw-long-enough-1", "admin")
    srv = make_server(papp, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "a@example.com", "password": "pw-long-enough-1"}).json()
        h = {"Authorization": f"Bearer {tok['token']}"}
        body = {"id": "w", "name": "Zone too warm", "filter": P.WARM["targets"], "code": "(his / 0) > 1 / 0",
                "form": "frame", "lookback_min": 60, "severity": "warning"}
        r = requests.post(base + "/rules", headers=h, json=body)
        assert r.status_code == 400 and r.json()["tried"]["target"] == P.ZAT, r.text
        assert "ZeroDivisionError" in r.json()["tried"]["error"] and "/explain?target=" in r.json()["tried"]["explain"]
        assert next(x for x in alarms.rules(papp) if x["id"] == "w")["code"] == "his > 75"
    finally:
        srv.shutdown()


def test_the_sample_is_a_target_with_data_for_every_input_not_the_first(app):
    import openhay as oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in [
        V._rec("s1.ahu0", equip=True, ahu=True, siteRef="@s1"),
        V._point("s1.ahu0.dat", "s1.ahu0", "°F", "discharge", "air", "temp", "sensor"),
        V._point("s1.ahu0.datsp", "s1.ahu0", "°F", "discharge", "air", "temp", "sp")]], "site")
    V.write(app, "s1.ahu0.dat", *[(V.T0 + k * V.M, 60.0) for k in range(9)])  # newer, but its setpoint never read
    V.write(app, "s1.ahu1.dat", *[(V.T0 + k * V.M, 55.0 + k) for k in range(4)])
    V.write(app, "s1.ahu1.datsp", (V.T0, 55.0))
    out = calcs.save(app, SPREAD, WHO)
    assert out["sample"]["target"].endswith("s1.ahu1") and out["sample"]["values"] == 4


def test_an_admin_saves_over_a_failed_sample_with_a_reason_and_it_waits_to_be_accepted(app):
    cid = spread(app)
    bad = {**SPREAD, "id": cid, "expr": "(dat - sp) * nope"}
    with pytest.raises(calcs.SampleFailed):
        calcs.save(app, {**bad, "override": True}, WHO)  # no reason
    with pytest.raises(calcs.SampleFailed) as got:
        calcs.save(app, {**bad, "reason": "x"}, WHO)  # no override
    assert got.value.tried["explain"].startswith(f"/calcs/{cid}/explain?target=")
    out = calcs.save(app, {**bad, "override": True, "reason": "nope arrives with the next import"}, WHO)
    assert out["state"] == "pending" and "NameError" in out["sample_failed"]["error"]
    assert states(app, cid) == {1: "current", 2: "pending"}
    row = calcs.calc_audit(app, cid)[0]
    assert (row["action"], row["who"], row["version"], row["reason"]) == (
        "saved-over-sample", WHO, 2, "nope arrives with the next import")
    assert "NameError" in row["detail"]["sample"]["error"]


def test_a_new_calc_saved_over_its_failed_sample_is_switched_off_until_a_person_switches_it_on(app):
    V.write(app, "s1.ahu1.dat", *[(V.T0 + k * V.M, 55.0 + k) for k in range(4)])
    V.write(app, "s1.ahu1.datsp", (V.T0, 55.0))
    out = calcs.save(app, {**SPREAD, "expr": "dat - nope", "override": True, "reason": "testing"}, WHO)
    c = calcs.get(app, out["id"])
    assert c["enabled"] is False and "switch" in out["note"] and out["sample_failed"]
    assert calc_engine.tick(app) == [] or all(r["id"] != out["id"] for r in calc_engine.tick(app))


def test_the_rule_form_says_what_was_tried_and_saves_anyway_with_a_reason_in_a_browser(papp):
    """tests/e2e/single_ui_sample_override.js"""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from baler.single import alarms, calc_periods
    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    P.write(papp, *[(k, 76.0) for k in range(8)])
    with papp.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                     "VALUES ('w', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60)", (P.WARM["targets"],))
    rc = calc_periods.migrate_rule(papp, next(r for r in alarms.rules(papp) if r["id"] == "w"), WHO)
    papp.accounts.create_user("admin@example.com", "sample-pass-1", "admin")
    srv = make_server(papp, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_sample_override.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "sample-pass-1", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 5, r.stdout
        assert calcs.calc_audit(papp, rc)[0]["action"] == "saved-over-sample"
    finally:
        srv.shutdown()
