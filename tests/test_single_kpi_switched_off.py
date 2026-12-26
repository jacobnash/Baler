"""A switched-off or deleted calc of a KPI (review 7 of 12b4e6d, HIGH-A, and its addendum).

a02a1ac left a switched-off calc's outputs out of the KPI's members: its sites fell out of the total with the page
reading "all 2 sites computed" (336 of 576), and a KPI fed by it alone vanished. The engine switches off a calc
that keeps failing, so this happens with nobody choosing it. Now:

- a switched-off calc's outputs stay members; what they stored counts for the days it covers;
- once its newest figure is past the freshness budget (calcs.stale) the site is "switched off (stale)": its
  figure shown, left out of the total, and every total says so (the KPI page, every(), the KPI tile, the
  report text and HTML);
- a KPI whose only calc is off still resolves;
- a deleted calc's site with figures in the range is in left_out, "calc deleted", never a silent drop;
- the output's records carry the mark from history.output_marks (switchedOff).
"""

from __future__ import annotations

from datetime import timedelta, timezone

import pytest
from test_single_kpis import NOW, RATES, RNG, WHO, U, app, kpi_calc, run  # noqa: F401

oh = pytest.importorskip("openhay")

from test_single_kpis import D0, DAYS

from baler import haystack_api as ha
from baler.single import calc_engine, calcs, dashboards, kpis
from baler.single import history as hist

LATER = NOW + timedelta(days=2)  # two more days have ended
RNG6 = "2026-06-01..2026-06-06"


def _two_more_days(app):  # noqa: F811
    rows = []
    for s in ("s1", "s2", "s3"):
        for day in (DAYS, DAYS + 1):
            for h in range(24):
                rows.append((U + f"{s}.kwh", 1.0, (D0 + timedelta(days=day, hours=h)).astimezone(timezone.utc), "kWh"))
        rows.append((U + f"{s}.kwh", 1.0, (D0 + timedelta(days=DAYS + 2)).astimezone(timezone.utc), "kWh"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    for _ in range(4):
        calc_engine.tick(app, int(LATER.timestamp() * 1000))


def _shared(app):  # noqa: F811
    a = calcs.save(app, kpi_calc("Shared", targets='site and (dis=="S1" or dis=="S2")'), WHO)["id"]
    b = calcs.save(app, kpi_calc("Shared", targets='site and dis=="S3"'), WHO)["id"]
    run(app)
    return a, b


def _get(name, app, rng=RNG, now=NOW):  # noqa: F811
    return kpis.kpi(app, name, rng, now=now.astimezone(timezone.utc))


def test_a_switched_off_calc_stays_a_member_and_counts_the_days_it_computed(app):  # noqa: F811
    _a, b = _shared(app)
    on = _get("Shared", app)["portfolio"]
    calcs.switch(app, b, False, WHO, reason="probe")
    k = _get("Shared", app)
    p = k["portfolio"]
    # the range is one it computed in full: its figures count, and the page says the calc is off
    assert p["value"] == on["value"] == 576.0 and len(k["sites"]) == 3, p
    [s3] = [s for s in k["sites"] if s["dis"] == "S3"]
    assert "calc switched off" in s3["data_says"] and not s3.get("switched_off_stale"), s3
    [e] = [x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == "Shared"]
    assert e["portfolio"]["value"] == 576.0, e


def test_past_its_freshness_budget_a_switched_off_figure_is_left_out_of_every_total_and_said(app):  # noqa: F811
    _a, b = _shared(app)
    calcs.switch(app, b, False, WHO, reason="probe")
    _two_more_days(app)
    k = _get("Shared", app, RNG6, LATER)
    p = k["portfolio"]
    assert "S3" in [s["dis"] for s in k["sites"]], ("the switched-off calc's site left out", p)
    [s3] = [s for s in k["sites"] if s["dis"] == "S3"]
    rest = sum(s["value"] for s in k["sites"] if s["dis"] != "S3")
    # S3 is shown with what its calc computed, never totalled as current
    assert s3["value"] == 240.0 and s3["switched_off_stale"].startswith("calc switched off (stale)"), s3
    assert s3["data_status"] == "failed" and "2 days not computed: calc switched off" in s3["data_says"], s3
    assert p["value"] == rest and p["sites"] == 2, p
    assert [x["dis"] for x in p["left_out"]] == ["S3"] and "switched off (stale)" in p["left_out"][0]["reason"], p
    assert p["says"].startswith("1 of 3 sites not computed (1 switched off (stale)); of the 2 computed"), p["says"]
    [e] = [x for x in kpis.every(app, RNG6)["kpis"] if x["kpi"] == "Shared"]
    assert e["portfolio"]["value"] == rest and "switched off (stale)" in e["portfolio"]["says"], e

    # the KPI tile and the reports: the same total, S3 named with why
    d = dashboards.save(app, {"name": "D", "tiles": [{"type": "kpi", "title": "k", "name": "Shared", "fold": "sum"}]},
                        WHO)
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG6)
    t = v["tiles"][0]["data"]
    tile_rest = sum(r["value"] for r in t["rows"] if r["dis"] != "S3")
    assert t["total"] == tile_rest and t["counted"] == 2, t
    assert any(x.startswith("S3 (calc switched off (stale)") for x in t["no_figure"]), t
    assert "switched off (stale)" in t["rollup_says"], t
    for page in (dashboards.render_text(v), dashboards.render_html(v)):
        assert "switched off (stale)" in page.lower(), page

    # its records and history, marked at the one source
    out = calcs.output_uri(b, "urn:equip:haystack:site:s3")
    [rec] = app.backend.read_filter(f"id==@{ha.uri_to_ref(out)}", None)
    assert rec.get("switchedOff", "").startswith("switched off (stale)") and rec.get("curVal") is not None, rec
    g = app.backend.his_read(oh.Ref(ha.uri_to_ref(out)), RNG6)
    assert "switched off (stale)" in str(g.meta.get("switchedOff")), g.meta


def test_a_kpi_whose_only_calc_is_off_still_resolves_and_says_why(app):  # noqa: F811
    c = calcs.save(app, kpi_calc("Solo", targets='site and dis=="S3"'), WHO)["id"]
    run(app)
    calcs.switch(app, c, False, WHO, reason="probe")
    _two_more_days(app)
    assert "Solo" in kpis.names(app), "a KPI whose only calc is off vanished"
    k = _get("Solo", app, RNG6, LATER)
    [s3] = k["sites"]
    assert s3["switched_off_stale"] and k["portfolio"]["value"] is None, k["portfolio"]
    assert "switched off (stale)" in k["portfolio"]["says"], k["portfolio"]


def test_a_deleted_calcs_site_is_left_out_with_why_never_silently(app):  # noqa: F811
    _a, b = _shared(app)
    calcs.delete(app, b, WHO, force=True, reason="probe")
    k = _get("Shared", app)
    p = k["portfolio"]
    assert p["value"] == 336.0 and [s["dis"] for s in k["sites"]] != [] and "S3" not in [s["dis"] for s in k["sites"]]
    assert [(x["dis"], x["reason"].split(":")[0]) for x in p["left_out"]] == [("S3", "calc deleted")], p
    assert "all" not in p["says"].split(";")[0] and "1 calc deleted" in p["says"], p["says"]
    out = calcs.output_uri(b, "urn:equip:haystack:site:s3")
    [rec] = app.backend.read_filter(f"id==@{ha.uri_to_ref(out)}", None)
    assert "deleted" in rec.get("retired", ""), rec

