"""A KPI's members are the outputs an enabled calc's CURRENT version binds (review 6 of 3e44df3, HIGH-1).

After the library upgrade of a 5eb0259 "Meter kWh a day" install (a siteMeter and a second main meter), the second
meter's output (calc/<id>/...m1.t) keeps its history and its kpi marker, but no version computes it any more. It
was still added on the KPI page and the KPI tile (143.8 a day against the Energy view's 96, the site "waiting").
kpis.membership is the one member set, from the binding (calcs.outputs_state); every KPI surface reads it, and the
orphan reads "retired: no longer computed by <calc> since v<N>" wherever it is shown.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from test_single_calc_library_upgrade import (  # noqa: F401
    D0,
    DAYS,
    NOW_MS,
    WHO,
    Z,
    _legacy,
    _settle,
    _upgraded,
    _view,
    app,
)

oh = pytest.importorskip("openhay")

from baler import haystack_api as ha
from baler.single import calc_library, calcs, dashboards, kpis

NAME = "Meter kWh a day"
RNG = f"{D0.date().isoformat()}..{(D0 + timedelta(days=DAYS - 1)).date().isoformat()}"
NOW = datetime.fromtimestamp(NOW_MS / 1000, Z)


def upgraded_install(app) -> tuple[int, str]:  # noqa: F811
    """A 5eb0259 install, run, upgraded and accepted: (its calc, the dropped meter's output)."""
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    orphan = calcs.output_uri(cid, "urn:equip:haystack:site:m1.t")
    assert orphan in {r["output"] for r in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]}
    got = calc_library.upgrade(app)
    assert got and got[0]["from"] == "5eb0259", got
    _upgraded(app, cid)
    assert calcs.get(app, cid)["version"] == 2
    _settle(app)
    return cid, orphan


def test_after_the_upgrade_every_kpi_surface_counts_the_site_meter_alone(app):  # noqa: F811
    cid, orphan = upgraded_install(app)
    view = _view(app)
    assert set(view.values()) == {96.0}, view
    energy = sum(view.values())

    # the KPI page, and every(): 96 a day, as the Energy view, and not waiting
    k = kpis.kpi(app, NAME, RNG, now=NOW)
    [s] = k["sites"]
    assert s["rate"] == 96.0 and s["value"] == energy, (s["value"], s["rate"], view)
    assert s["members"] == 1 and s["data_status"] != "waiting", s
    [e] = [x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == NAME]
    assert e["portfolio"]["value"] == energy and [m["data_status"] for m in e["site_marks"]] != ["waiting"], e

    # both KPI tiles (one saved to sum, one with no setting: both show the KPI's own figure, #412 review M1), and
    # the reports made from them
    d = dashboards.save(app, {"name": "D", "tiles": [
        {"type": "kpi", "title": "sum", "name": NAME, "fold": "sum", "rollup": "sum"},
        {"type": "kpi", "title": "last", "name": NAME}]}, WHO)
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    t_sum, t_last = v["tiles"][0]["data"], v["tiles"][1]["data"]
    assert t_sum["total"] == energy and [r["points"] for r in t_sum["rows"]] == [1], t_sum
    assert t_last["total"] == energy and [r["points"] for r in t_last["rows"]] == [1], t_last
    assert "288" in dashboards.render_html(v) and "432" not in dashboards.render_html(v)
    assert "288" in dashboards.render_text(v) and "432" not in dashboards.render_text(v)

    # the one membership: the dropped meter's output is no member, and is retired
    assert callable(getattr(kpis, "membership", None)), "no one KPI membership (kpis.membership)"
    assert [ha.ref_to_uri(r["id"].id) for r in kpis.membership(app)[NAME]] == [calcs.output_uri(
        cid, "urn:equip:haystack:site:m1.m")], kpis.membership(app)[NAME]
    why = calcs.outputs_state(app)["retired"].get(orphan)
    assert why == f"retired: no longer computed by {NAME} since v2", why

    # the names the builder offers; the orphan's own record, as Haystack read has it, says it is retired
    assert NAME in kpis.names(app)
    [rec] = app.backend.read_filter(f"id==@{ha.uri_to_ref(orphan)}", None)
    assert rec.get("retired") == why and rec.get("curVal") is not None, rec
