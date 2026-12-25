"""QA A9: a second edit while a version waits to be accepted no longer replaces it silently. It is refused
(409 over HTTP) naming the version that waits, unless the request says "replace": true. Saving the waiting
definition again is not a new version; a rollback and a moved rule's edit follow the same rule; a moved rule
only switched off (its definition unchanged) is not refused."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_versions as V
from test_single_calcs_versions import SPREAD, WHO, now_ms, spread, states

from baler.single import calc_engine, calc_versions, calcs


@pytest.fixture
def app(tmp_path):
    yield from V.app.__wrapped__(tmp_path)


def pending2(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    assert states(app, cid) == {1: "current", 2: "pending"}
    return cid


def test_a_second_edit_while_one_waits_is_refused_naming_it_and_replace_true_replaces_it(app):
    cid = pending2(app)
    with pytest.raises(calcs.PendingConflict, match=r"version 2 is waiting to be accepted .*replace") as got:
        calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3"}, "op@example.com")
    assert got.value.pending == 2
    assert states(app, cid) == {1: "current", 2: "pending"}  # nothing written
    assert [r["action"] for r in calcs.calc_audit(app, cid)].count("version-created") == 2
    out = calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3", "replace": True}, WHO)
    assert out == {**out, "version": 3, "state": "pending"}
    assert states(app, cid) == {1: "current", 2: "replaced", 3: "pending"}


def test_saving_the_waiting_definition_again_is_not_a_new_version(app):
    cid = pending2(app)
    out = calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    assert (out["version"], out["state"], out.get("unchanged")) == (2, "pending", True)
    assert states(app, cid) == {1: "current", 2: "pending"}


def test_once_the_waiting_version_is_accepted_or_rejected_the_next_edit_goes_through(app):
    cid = pending2(app)
    calc_engine.tick(app, now_ms(6))
    calc_versions.reject(app, cid, 2, WHO, reason="no")
    assert calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3"}, WHO)["version"] == 3


def test_a_rollback_while_a_version_waits_is_refused_too_unless_it_replaces(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    calc_versions.accept(app, cid, 2, WHO, reason="ok")
    with app.pool.connection() as conn:  # the old values no longer kept: a rollback recomputes
        conn.execute("DELETE FROM calc_stage WHERE calc_id = ? AND kind = 'kept'", (cid,))
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3"}, WHO)  # version 3 waits
    with pytest.raises(calcs.PendingConflict, match="version 3"):
        calc_versions.rollback(app, cid, 1, WHO, reason="back")
    assert states(app, cid)[3] == "pending"
    out = calc_versions.rollback(app, cid, 1, WHO, reason="back", replace=True)
    assert out["version"] == 4 and states(app, cid)[3] == "replaced"


def test_over_http_the_second_edit_is_a_409_naming_the_version_and_a_moved_rule_too(app):
    import requests
    from test_single_calcs_periods import WARM

    from baler.single.app import make_server

    app.accounts.create_user("a@example.com", "pw-long-enough-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "a@example.com", "password": "pw-long-enough-1"}).json()
        h = {"Authorization": f"Bearer {tok['token']}"}
        cid = pending2(app)
        r = requests.post(base + "/calcs", headers=h, json={**SPREAD, "id": cid, "expr": "(dat - sp) * 3"})
        assert r.status_code == 409 and r.json()["pending"] == 2 and "version 2" in r.json()["error"]
        r = requests.post(base + "/calcs", headers=h, json={**SPREAD, "id": cid, "expr": "(dat - sp) * 3", "replace": True})
        assert r.status_code == 200 and r.json()["version"] == 3

        body = {"name": "Zone too warm", "filter": WARM["targets"], "code": "his > 75", "form": "frame",
                "lookback_min": 60, "severity": "warning"}
        rid = requests.post(base + "/rules", headers=h, json=body).json()["id"]
        rc = requests.post(base + "/rules/to-calcs", headers=h, json={}).json()["moved"][rid]
        calcs.save(app, {**calcs.get(app, rc)["definition"], "id": rc, "expr": "his > 76"}, WHO)
        if states(app, rc).get(2) != "pending":
            pytest.skip("the moved rule took its edit at once (nothing judged yet)")
        r = requests.post(base + "/rules", headers=h, json={**body, "id": rid, "code": "his > 77"})
        assert r.status_code == 409 and r.json()["pending"] == 2
        assert next(x for x in requests.get(base + "/rules", headers=h).json() if x["id"] == rid)["code"] == "his > 75"
        r = requests.post(base + "/rules", headers=h, json={**body, "id": rid, "enabled": False})  # only off
        assert r.status_code == 200 and calcs.get(app, rc)["enabled"] is False and states(app, rc)[2] == "pending"
        r = requests.post(base + "/rules", headers=h, json={**body, "id": rid, "code": "his > 77", "replace": True})
        assert r.status_code == 200 and r.json()["calc"]["version"] == 3
    finally:
        srv.shutdown()


@pytest.mark.parametrize("extra", [{"override": True, "reason": "x" * 600}, {"override": "yes"},
                                   {"override": 1, "reason": "r"}, {"replace": "yes"}])
def test_a_moved_rules_edit_with_a_bad_override_or_reason_changes_neither_the_rule_nor_its_calc(app, extra):
    # review of the A5 checks: override and reason were checked only by the calc's save, after the rule row was
    # written, so the 400 left /rules showing the edit and the calc running the old code
    import requests
    from test_single_calcs_periods import WARM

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
        rc = requests.post(base + "/rules/to-calcs", headers=h, json={}).json()["moved"][rid]
        r = requests.post(base + "/rules", headers=h, json={**body, "id": rid, "code": "his > 80", **extra})
        assert r.status_code == 400, r.text
        rule = next(x for x in requests.get(base + "/rules", headers=h).json() if x["id"] == rid)
        d = calcs.get(app, rc)
        assert rule["code"] == "his > 75" and d["definition"]["expr"] == "his > 75"
        assert [v["version"] for v in d["versions"]] == [1]
    finally:
        srv.shutdown()


def test_the_rule_form_names_the_waiting_version_and_offers_to_replace_it_in_a_browser(app):
    """tests/e2e/single_ui_pending_conflict.js"""
    import os
    import subprocess
    from pathlib import Path

    from test_single_calcs_periods import WARM

    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    from baler.single import alarms, calc_periods

    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                     "VALUES ('w', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60)", (WARM["targets"],))
    rc = calc_periods.migrate_rule(app, next(r for r in alarms.rules(app) if r["id"] == "w"), WHO)
    calcs.save(app, {**calcs.get(app, rc)["definition"], "id": rc, "expr": "his > 76"}, WHO)
    if states(app, rc).get(2) != "pending":
        pytest.skip("the moved rule took its edit at once (nothing judged yet)")
    app.accounts.create_user("admin@example.com", "pending-pass-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_pending_conflict.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "pending-pass-1", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 5, r.stdout
    finally:
        srv.shutdown()
