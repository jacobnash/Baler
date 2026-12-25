"""Deleting a calc (QA step 3, severe 1): refused while a dashboard or another calc reads it, unless
forced (never past another calc); recoverable for 7 days with its versions and parameters; audited;
and its id never given to a new calc, since its output points are still named by it."""

from __future__ import annotations

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calc_params, calcs, dashboards

app = P.app
KPI = {"name": "Mean discharge", "shape": "kpi", "targets": "site", "unit": "°F",
       "inputs": {"dat": {"all": "discharge and air and temp and sensor"}},
       "expr": "result = dat.mean(axis=1).resample('1D').mean().dropna()"}


def test_a_dashboard_kpi_tile_holds_the_calc_until_forced(app):
    cid = calcs.save(app, KPI, P.WHO)["id"]
    dashboards.save(app, {"name": "Ops", "tiles": [{"type": "kpi", "title": "DAT", "name": "Mean discharge"}]}, P.WHO)
    with pytest.raises(calcs.CalcError, match='dashboard "Ops" tile "DAT"'):
        calcs.delete(app, cid, P.WHO)
    assert calcs.get(app, cid) is not None
    assert calcs.delete(app, cid, P.WHO, force=True, reason="replaced")
    assert calcs.get(app, cid) is None
    [d] = calcs.deleted(app)
    assert d["id"] == cid and d["forced_past"] == ['dashboard "Ops" tile "DAT" shows it'] and d["reason"] == "replaced"


def test_a_chart_tile_whose_filter_finds_an_output_holds_it(app):
    cid = P.offset(app)
    dashboards.save(app, {"name": "Trends", "tiles": [{"type": "chart", "title": "Out", "filter": "computed"}]}, P.WHO)
    with pytest.raises(calcs.CalcError, match='dashboard "Trends" tile "Out"'):
        calcs.delete(app, cid, P.WHO)


def test_another_calc_reading_it_refuses_even_forced(app):
    cid = calcs.save(app, P.OFFSET, P.WHO)["id"]
    other = calcs.save(app, {**P.OFFSET, "name": "Twice", "params": {}, "inputs": {"o": {"calc": cid}},
                             "expr": "o * 2"}, P.WHO)["id"]
    with pytest.raises(calcs.CalcError, match=f"calc {other} \\(Twice\\) reads it"):
        calcs.delete(app, cid, P.WHO, force=True)


def test_restore_brings_back_versions_params_and_outputs(app):
    cid = P.offset(app)
    calc_params.set_override(app, cid, "gain", "equip", "s1.ahu2", 2, P.WHO, "bigger")
    def ovs():
        with app.pool.connection() as conn:
            return calc_params.overrides(conn, cid)

    before = (calcs.get(app, cid), ovs())
    assert len(before[1]) == 1
    assert calcs.delete(app, cid, P.WHO)
    assert ovs() == [] and calcs.get(app, cid) is None
    assert P.values(app, cid, "s1.ahu1") == [55.0, 56.0, 57.0]  # outputs are never touched
    assert calcs.restore(app, cid, P.WHO) == before[0]
    assert ovs() == before[1]
    assert calcs.deleted(app) == []
    assert [a["action"] for a in calcs.calc_audit(app, cid)][:2] == ["restore", "delete"]


def test_a_deleted_id_is_never_reused(app):
    a = calcs.save(app, P.OFFSET, P.WHO)["id"]
    b = calcs.save(app, {**P.OFFSET, "name": "B"}, P.WHO)["id"]
    calcs.delete(app, b, P.WHO)
    assert calcs.save(app, {**P.OFFSET, "name": "C"}, P.WHO)["id"] == b + 1 > a
    calcs.purge(app, now=10**12)  # long after: purged, the tombstone keeps the id
    with pytest.raises(calcs.CalcError, match="no deleted calc"):
        calcs.restore(app, b, P.WHO)
    assert calcs.save(app, {**P.OFFSET, "name": "D"}, P.WHO)["id"] == b + 2


def test_restorable_for_seven_days_then_purged(app):
    import time

    cid = calcs.save(app, P.OFFSET, P.WHO)["id"]
    calcs.delete(app, cid, P.WHO)
    assert calcs.purge(app, now=time.time() + 6.9 * 86400) == []
    assert calcs.purge(app, now=time.time() + 7.1 * 86400) == [cid]
    assert calcs.deleted(app) == []
    assert [a["action"] for a in calcs.calc_audit(app, cid)][:2] == ["purge", "delete"]
