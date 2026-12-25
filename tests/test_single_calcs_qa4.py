"""QA step 4 (fresh black-box tester on the demo): a calc the engine switched off is switched on again by a
person (POST /calcs/<id>/switch), with its old failure cleared; a new current version clears the old
definition's error and says when the calc is off; a staging that fails, expires or is replaced is a row in the
audit trail; an ended version's progress says what it is; DELETE takes its reason in the body too, refuses an id
spelled another way (054) and an id in the query beside the path's; a rollback to a version that doesn't exist
is a 404; restore and switch take reasons; a viewer sees no expression in any version; /calcs/audit?calc=
filters."""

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


def trail(app, cid):
    return list(reversed(calcs.calc_audit(app, cid)))


def switched_off(app, monkeypatch):
    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: None)  # failing live, past its save
    V.write(app, "s1.ahu1.dat", (V.T0, 70.0))
    V.write(app, "s1.ahu1.datsp", (V.T0, 55.0))
    cid = calcs.save(app, {**SPREAD, "expr": "dat - sp * nowhere"}, WHO)["id"]
    for _ in range(calc_engine.MAX_FAILURES):
        calc_engine.tick(app)
    assert calcs.get(app, cid)["enabled"] is False
    return cid


def test_a_calc_the_engine_switched_off_is_switched_on_by_a_person_with_its_failure_cleared(app, monkeypatch):
    cid = switched_off(app, monkeypatch)
    fixed = calcs.save(app, {**SPREAD, "id": cid, "expr": "dat - sp"}, WHO)  # nothing stored yet: current at once
    assert fixed["state"] == "current" and f"/calcs/{cid}/switch" in fixed["note"]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT failures, last_error FROM calcs WHERE id = ?", (cid,)).fetchone() == (0, None)
    got = calcs.switch(app, cid, True, WHO, "fixed the expression")
    assert got["enabled"] is True
    row = trail(app, cid)[-1]
    assert (row["action"], row["who"], row["before"], row["after"], row["reason"]) == (
        "switched-on", WHO, {"enabled": False}, {"enabled": True}, "fixed the expression")
    assert not calc_engine.tick(app)[0]["error"]
    assert calcs.switch(app, cid, True, WHO)["enabled"] is True and trail(app, cid)[-1]["action"] == "switched-on"
    calcs.switch(app, cid, False, WHO, "for now")
    assert calcs.get(app, cid)["enabled"] is False and trail(app, cid)[-1]["action"] == "switched-off"


def test_a_staging_replaced_failed_or_expired_is_a_row_in_the_trail(app, monkeypatch):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3", "replace": True}, "op@example.com")
    rep = [r for r in trail(app, cid) if r["action"] == "replaced"]
    assert [(r["version"], r["who"], r["after"]) for r in rep] == [(2, "op@example.com", {"state": "replaced"})]
    assert "replaced by version 3" in rep[0]["reason"]
    calc_engine.tick(app, now_ms(6))
    real = calc_engine.run_calc

    def boom(app_, c, d, *a, stage=None, **k):
        if stage is not None:
            raise RuntimeError("staging broke")
        return real(app_, c, d, *a, stage=stage, **k)
    monkeypatch.setattr(calc_engine, "run_calc", boom)
    for k in range(calc_versions.MAX_STAGE_FAILURES):
        calc_versions.stage_tick(app, now_ms(7 + k))
    assert states(app, cid)[3] == "failed"
    f = trail(app, cid)[-1]
    assert (f["action"], f["who"], f["version"]) == ("failed", "the engine", 3) and "staging broke" in f["reason"]
    p = calc_versions.progress(app, cid, 3)
    assert p["says"].startswith("failed: ") and "left" not in p["says"] and p["left_s"] is None


def test_an_expired_pending_version_is_a_row_in_the_trail(app, monkeypatch):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    import time as _t

    later = _t.time() + (calc_versions.PENDING_DAYS + 1) * 86400
    monkeypatch.setattr(calc_versions.time, "time", lambda: later)
    calc_versions.stage_tick(app, now_ms(6))
    assert states(app, cid)[2] == "expired"
    assert [r["action"] for r in trail(app, cid)][-1] == "expired"


def test_the_routes_delete_rollback_restore_audit_and_what_a_viewer_sees(app):
    import requests

    from baler.single.app import make_server

    cid = spread(app)
    other = calcs.save(app, {**SPREAD, "name": "Other"}, WHO)["id"]
    app.accounts.create_user("a@example.com", "pw-long-enough-1", "admin")
    app.accounts.create_user("v@example.com", "pw-long-enough-2", "viewer")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def login(e, p):
        return {"Authorization": "Bearer " + requests.post(base + "/auth/login", json={"email": e, "password": p}).json()["token"]}
    try:
        a, v = login("a@example.com", "pw-long-enough-1"), login("v@example.com", "pw-long-enough-2")
        assert requests.delete(f"{base}/calcs/0{other}?reason=x", headers=a).status_code == 404
        r = requests.delete(f"{base}/calcs/{other}?id={cid}&reason=x", headers=a)
        assert r.status_code == 400 and calcs.get(app, other) and calcs.get(app, cid)
        r = requests.delete(f"{base}/calcs/{other}", headers=a, json={"reason": "a test calc"})
        assert r.status_code == 200 and calcs.get(app, other) is None
        r = requests.post(f"{base}/calcs/deleted/{other}/restore", headers=a, json={"reason": "wanted after all"})
        assert r.status_code == 200 and trail(app, other)[-1]["reason"] == "wanted after all"
        r = requests.post(f"{base}/calcs/{cid}/versions/999/rollback", headers=a, json={"reason": "x"})
        assert r.status_code == 404 and "no version 999" in r.json()["error"]
        r = requests.post(f"{base}/calcs/{cid}/switch", headers=a, json={"on": "yes"})
        assert r.status_code == 400
        assert requests.post(f"{base}/calcs/{cid}/switch", headers=v, json={"on": False}).status_code == 403
        r = requests.post(f"{base}/calcs/{cid}/switch", headers=a, json={"on": False, "reason": "quiet"})
        assert r.status_code == 200 and r.json()["enabled"] is False
        got = requests.get(f"{base}/calcs/audit?calc={cid}", headers=a).json()
        assert got and {x["calc"] for x in got} == {cid}
        assert requests.get(f"{base}/calcs/audit?calc=x", headers=a).status_code == 400
        calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
        for path in (f"/calcs/{cid}", f"/calcs/{cid}/versions", "/calcs"):
            body = requests.get(base + path, headers=v).text
            assert "dat - sp" not in body, path
        assert "dat - sp" in requests.get(f"{base}/calcs/{cid}", headers=a).text
    finally:
        srv.shutdown()


def test_a_moved_rule_switched_on_again_through_its_rule_starts_its_failures_again(tmp_path):
    import test_single_calcs_periods as P

    from baler.single import alarms, calc_periods

    app = next(P.app.__wrapped__(tmp_path))
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min) "
                     "VALUES ('w', 'Zone too warm', ?, 'his > 75', 'warning', 1, 0, 'frame', 60)", (P.WARM["targets"],))
    rc = calc_periods.migrate_rule(app, next(r for r in alarms.rules(app) if r["id"] == "w"), WHO)
    with app.pool.connection() as conn:  # as the engine leaves a calc it switched off
        conn.execute("UPDATE calcs SET enabled = 0, failures = 5, last_error = 'old' WHERE id = ?", (rc,))
    calc_periods.save_from_rule(app, {**next(r for r in alarms.rules(app) if r["id"] == "w"), "enabled": 1}, WHO)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT enabled, failures, last_error FROM calcs WHERE id = ?", (rc,)).fetchone() == (1, 0, None)


def test_a_reading_that_arrived_since_a_pass_on_time_is_not_called_behind(app):
    """Calc 53 on the demo read "15 minutes behind its inputs" for the seconds between a new 15-minute reading
    and the next pass (runs 74 s apart, none skipped): the lag is data time. Said as what it is."""
    import time as _t

    cid = spread(app)  # computed to T0 + 3 minutes
    with app.pool.connection() as conn:  # its pass ran on a test clock: as live, just now
        conn.execute("UPDATE calcs SET last_run_at = ? WHERE id = ?", (_t.time() - 20, cid))
    V.write(app, "s1.ahu1.dat", (V.T0 + 18 * V.M, 70.0))  # a reading 15 minutes of data on, before the next pass
    lag = calcs.get(app, cid)["lag"]
    assert lag["says"].startswith("its newest 15 minutes of readings arrived since the last pass: computed on the next")
    calc_engine.tick(app)
    assert calcs.get(app, cid)["lag"]["says"].startswith("up to date")
