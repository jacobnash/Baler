"""Calculations step 3, the reviewer's findings (each fails without its fix): an accept racing a live run, a
late write the live run read before staging did, an override changed while a version was pending, a window-form
rule with an override, dirty_log pruning after a version ends, a failed version's staging, a reject racing a
staging pass, the clear time of a fault a new version drops, and the routes' input checks."""

from __future__ import annotations

import json
import threading
import time

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P
import test_single_calcs_versions as V
from test_single_calcs_params import faults, zat
from test_single_calcs_versions import (
    SPREAD,
    WHO,
    now_ms,
    out_uri,
    spread,
    states,
    values,
    write,
)

from baler.single import calc_engine, calc_params, calc_versions, calcs
from baler.single.calcs import CalcError

app = V.app  # the fixtures of the two step-3 modules (each test picks the records it needs)
papp = P.app


def _ready(app, cid, expr="(dat - sp) * 2"):
    calcs.save(app, {**SPREAD, "id": cid, "expr": expr}, WHO)
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    assert calc_versions.progress(app, cid, 2)["state"] == "ready"


def test_an_accept_from_another_thread_waits_for_a_live_run_in_flight(app, monkeypatch):
    cid = spread(app)
    _ready(app, cid)
    write(app, "s1.ahu1.dat", (V.T0 + 4 * V.M, 60.0))
    real, started = calc_engine.compute_many, []

    def hook(app_, d, jobs, *a, **k):
        out = real(app_, d, jobs, *a, **k)
        if not started:  # the HTTP thread accepts while this run (version 1's logic) is in flight
            t = threading.Thread(target=calc_versions.accept, args=(app, cid, 2, WHO))
            t.start()
            started.append(t)
            time.sleep(0.3)
        return out
    monkeypatch.setattr(calc_engine, "compute_many", hook)
    calc_engine.run_calc(app, cid, calcs.get(app, cid)["definition"], now_ms(8))
    monkeypatch.setattr(calc_engine, "compute_many", real)
    started[0].join(10)
    for k in range(3):
        calc_engine.tick(app, now_ms(9 + k))
    # 60 - 55 = 5, times 2: the accepted version's value, not version 1's 5.0 labelled as version 2
    assert values(app, out_uri(cid)) == [0.0, 2.0, 4.0, 6.0, 10.0] and calcs.get(app, cid)["version"] == 2


def test_a_run_started_with_the_old_definition_after_an_accept_runs_the_new_one(app):
    cid = spread(app)
    _ready(app, cid)
    d1 = calcs.get(app, cid)["definition"]
    calc_versions.accept(app, cid, 2, WHO)
    write(app, "s1.ahu1.dat", (V.T0 + 4 * V.M, 60.0))
    calc_engine.run_calc(app, cid, d1, now_ms(8))  # read before the accept, run after it
    assert values(app, out_uri(cid)) == [0.0, 2.0, 4.0, 6.0, 10.0]


def test_a_late_write_the_live_run_read_before_staging_did_is_not_lost_on_accept(app):
    cid = spread(app)
    _ready(app, cid)
    write(app, "s1.ahu1.dat", (V.T0 + V.M, 100.0))  # a late correction
    calc_engine.run_calc(app, cid, calcs.get(app, cid)["definition"], now_ms(8))  # live reads it; staging not
    assert values(app, out_uri(cid))[1] == 45.0
    calc_versions.accept(app, cid, 2, WHO)
    for k in range(3):
        calc_engine.tick(app, now_ms(9 + k))
    assert values(app, out_uri(cid))[1] == 90.0


def test_dirty_log_is_pruned_after_a_version_ends(app):
    cid = spread(app)
    _ready(app, cid)
    calc_versions.accept(app, cid, 2, WHO)
    for k in range(5):
        write(app, "s1.ahu1.dat", (V.T0 + V.M, 100.0 + k))
        calc_engine.tick(app, now_ms(8 + k))
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM dirty_log").fetchone()[0] <= 1


def test_a_failed_version_drops_its_staging_and_says_failed(app, monkeypatch):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    assert calc_versions.storage(app, cid)["versions"]  # staged
    real = calc_engine.run_calc

    def boom(app_, c, d, *a, stage=None, **k):
        if stage is not None:
            raise RuntimeError("x")
        return real(app_, c, d, *a, stage=stage, **k)
    monkeypatch.setattr(calc_engine, "run_calc", boom)
    for k in range(calc_versions.MAX_STAGE_FAILURES):
        calc_versions.stage_tick(app, now_ms(7 + k))
    assert calc_versions.stage_row(app, cid, 2)["state"] == "failed"
    assert calc_versions.storage(app, cid)["versions"] == [] and states(app, cid)[2] == "failed"


def test_errors_now_and_then_on_a_ready_version_do_not_add_up_to_failed(app, monkeypatch):
    cid = spread(app)
    _ready(app, cid)
    real, n = calc_engine.run_calc, [0]

    def flaky(app_, c, d, *a, stage=None, **k):
        if stage is not None:
            n[0] += 1
            if n[0] % 2:
                raise RuntimeError("now and then")
        return real(app_, c, d, *a, stage=stage, **k)
    monkeypatch.setattr(calc_engine, "run_calc", flaky)
    for k in range(3 * calc_versions.MAX_STAGE_FAILURES):
        calc_versions.stage_tick(app, now_ms(8 + k))
    assert calc_versions.stage_row(app, cid, 2)["state"] == "ready"


def test_a_reject_during_a_staging_pass_leaves_nothing_staged(app, monkeypatch):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    real, done = calc_versions._definition, []

    def hook(conn, c, v):
        out = real(conn, c, v)
        if not done:  # the HTTP thread rejects as the engine is about to stage it
            done.append(1)
            calc_versions.reject(app, c, v, WHO)
        return out
    monkeypatch.setattr(calc_versions, "_definition", hook)
    calc_engine.tick(app, now_ms(6))
    monkeypatch.setattr(calc_versions, "_definition", real)
    for k in range(3):
        calc_engine.tick(app, now_ms(7 + k))
    assert calc_versions.storage(app, cid)["versions"] == []
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calc_stage_spans").fetchone()[0] == 0


def test_an_override_set_while_a_version_is_pending_holds_after_accept(papp):
    app = papp
    cid = P.offset(app)
    calcs.save(app, {**P.OFFSET, "id": cid, "expr": "dat * gain + 1"}, WHO)
    calc_engine.tick(app, P.ms(5))
    calc_engine.tick(app, P.ms(6))
    calc_params.set_override(app, cid, "gain", "equip", "s1.ahu2", 2, WHO)
    calc_engine.tick(app, P.ms(7))
    calc_engine.tick(app, P.ms(8))
    calc_versions.accept(app, cid, 2, WHO)
    for k in range(3):
        calc_engine.tick(app, P.ms(9 + k))
    assert P.values(app, cid, "s1.ahu2") == [111.0, 113.0, 115.0]
    assert calc_params.table(app, cid)["counts"] == {"ok": 3}


def test_a_window_form_rule_refuses_an_override_and_judges_with_its_defaults(papp):
    app = papp
    for e in ("s1.vav1", "s1.vav2", "s1.fcu1"):
        zat(app, e, [72.0, 78.0, 78.0, 72.0, 72.0])
    cid = calcs.save(app, {**P.WARM, "form": "window", "expr": "latest > limit"}, WHO)["id"]
    calc_engine.tick(app, P.ms(4, P.Q, 120))
    with pytest.raises(CalcError, match="window-form rule"):
        calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 80, WHO)
    with app.pool.connection() as conn:  # one stored anyway (from a frame version before): ignored, no crash
        conn.execute("INSERT INTO calc_params (calc_id, param, scope, scope_ref, value, who, at) VALUES "
                     "(?, 'limit', 'portfolio', '*', '80', 'x', 0)", (cid,))
    before = faults(app, cid)
    for k in range(3):
        assert not any(x.get("errors") for x in calc_engine.tick(app, P.ms(4, P.Q, 180 + 60 * k)))
    assert faults(app, cid) == before and len(before) == 3


def test_routes_refuse_what_they_cannot_take_with_a_4xx(papp):
    import requests

    from baler.single.app import make_server

    app = papp
    cid = P.offset(app)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        t = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"})
        a = {"Authorization": "Bearer " + t.json()["token"], "Content-Type": "application/json"}
        body = {"param": "gain", "scope": "equip", "ref": "s1.ahu2", "value": 2}
        for extra in ({"reason": {"x": 1}}, {"reason": ["a"]}, {"value": float("nan")}, {"value": float("inf")}):
            r = requests.post(f"{base}/calcs/{cid}/params", headers=a, data=json.dumps({**body, **extra}))
            assert r.status_code == 400, (extra, r.status_code)
        for q in ("99999999999999999999", "%C2%B2"):
            r = requests.get(f"{base}/calcs/{cid}/diff?version={q}", headers=a)
            assert r.status_code == 400 and "invalid literal" not in r.text, q
        assert requests.get(f"{base}/calcs/{cid}/versions/99999999999999999999", headers=a).status_code == 404
        r = requests.post(f"{base}/calcs/{cid}/versions/99999999999999999999/accept", headers=a, json={})
        assert r.status_code == 404
        assert calc_params.audit(app, cid) == []
    finally:
        srv.shutdown()
