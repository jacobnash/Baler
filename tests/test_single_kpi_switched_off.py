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



# ------------------------------------------------------------------ a KPI tile over a stale switched-off site (#412)

TILE_FOLDS = (None, "last", "sum", "mean", "min", "max")
TILE_HOWS = (None, "sum", "mean", "min", "max")


def _tiles(app, name):  # noqa: F811
    """Every fold and roll-up a KPI tile can carry, on one dashboard: (setting, tile data), and the view."""
    sets = [{x: v for x, v in (("fold", f), ("rollup", h)) if v} for f in TILE_FOLDS for h in TILE_HOWS]
    out, vs = [], []
    for part in (sets[:15], sets[15:]):  # a dashboard holds at most 24 tiles
        d = dashboards.save(app, {"name": f"All {name} {len(out)}", "tiles": [{"type": "kpi", "name": name, **s} for s in part]}, WHO)
        vs.append(dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG6))
        out += [(s, t["data"]) for s, t in zip(part, vs[-1]["tiles"])]
    return out, vs[0]


def test_a_kpi_tile_whose_only_site_is_stale_has_no_figure_under_any_setting_and_never_crashes(app):  # noqa: F811
    """Delta review of d1150f6, HIGH: fold "last" with no counted site chose no day and raised, failing the whole
    dashboard (page, report, email); fold "mean" showed the stale site at 60, its stored days re-folded, where the
    page shows its figure (240) marked stale and left out of every total."""
    from baler.single import kpi_rollup

    c = calcs.save(app, kpi_calc("Solo", targets='site and dis=="S3"'), WHO)["id"]
    run(app)
    calcs.switch(app, c, False, WHO, reason="test")
    _two_more_days(app)
    page = _get("Solo", app, RNG6, LATER)["sites"][0]
    assert page["value"] == 240.0 and page["switched_off_stale"], page
    tiles, v = _tiles(app, "Solo")
    for s, t in tiles:
        assert t["kind"] == "kpi" and t["total"] is None and t["rollup_text"] == kpi_rollup.NO_SITE, (s, t)
        [row] = t["rows"]
        if s.get("fold") == "last":  # no day: blank, and the real reason
            assert row["value"] is None and row["not_shown"] == f"no figure for any day in this range: {page['switched_off_stale']}", (s, row)
        else:  # the page's own figure, with its mark: never re-folded
            assert row["value"] == 240.0 and row["switched_off_stale"] == page["switched_off_stale"], (s, row)
    assert "calc switched off (stale)" in dashboards.render_text(v) and "calc switched off (stale)" in dashboards.render_html(v)


def test_a_stale_site_beside_live_ones_is_never_folded_into_a_tile_figure(app):  # noqa: F811
    from baler.single import kpi_rollup

    _a, b = _shared(app)
    calcs.switch(app, b, False, WHO, reason="test")
    _two_more_days(app)
    k = _get("Shared", app, RNG6, LATER)
    page = {x["dis"]: x for x in k["sites"]}
    assert page["S3"]["switched_off_stale"] and page["S3"]["value"] == 240.0
    tiles, _v = _tiles(app, "Shared")
    kd = {"kpi": {x: k[x] for x in ("rollup", "better", "weight")}}
    for s, t in tiles:
        rows = {r["dis"]: r for r in t["rows"]}
        st = kpi_rollup.tile_setting(s, kd, k["unit"])
        if s.get("fold") == "last":
            assert rows["S3"]["value"] is None and rows["S3"]["not_shown"] == \
                f"no figure for 6 Jun 2026: {page['S3']['switched_off_stale']}", (s, rows["S3"])
            assert t["rollup_text"].startswith("Figures for 6 Jun 2026, ") and ("2 of 3 sites" in t["rollup_text"]
                                                                              or "2 sites with a figure (of 3)" in t["rollup_text"])
        else:
            assert rows["S3"]["value"] == 240.0, (s, rows["S3"])
        live = [rows[x]["value"] for x in ("S1", "S2")]
        want = kpis._r(kpi_rollup.fold_sites(live, st["rollup"])) if st["use"] else k["portfolio"]["value"]
        assert t["total"] == want and t["counted"] == 2, (s, t["total"], want)


def test_one_kpi_tile_that_fails_leaves_the_dashboard_its_report_and_email_whole(app, monkeypatch, caplog):  # noqa: F811
    """Containment: an unexpected error in a KPI tile is that tile's, as every other tile's is."""
    _shared(app)
    d = dashboards.save(app, {"name": "Whole", "tiles": [
        {"type": "kpi", "title": "Broken", "name": "Shared"}, {"type": "kpi", "title": "Fine", "name": "Shared"},
        {"type": "table", "title": "Sites", "filter": "site", "columns": ["dis"]}]}, WHO)
    real = dashboards._kpi_marks

    def boom(app_, t, *a):
        if t.get("title") == "Broken":
            raise RuntimeError("forced")
        return real(app_, t, *a)

    monkeypatch.setattr(dashboards, "_kpi_marks", boom)
    with caplog.at_level("ERROR", logger="baler.single.dashboards"):
        v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    broken, fine, table = (t["data"] for t in v["tiles"])
    assert broken == {"kind": "error", "error": "This tile could not be computed."}
    assert fine["kind"] == "kpi" and fine["total"] == 576.0 and table["kind"] == "table" and table["rows"]
    assert any("could not be computed" in r.getMessage() and r.exc_info for r in caplog.records)
    text, page = dashboards.render_text(v), dashboards.render_html(v)
    for rep in (text, page):
        assert "This tile could not be computed." in rep and "576" in rep and "S1" in rep


def test_a_site_whose_chosen_day_has_not_ended_there_says_it_is_still_in_progress():
    from datetime import datetime

    from baler.single import kpi_rollup

    # the last place on earth to end a day (UTC-12): the UTC date has never ended there, at any time this test runs
    today = datetime.now(timezone.utc).date().isoformat()
    assert kpi_rollup.why_no_day({"tz": "Etc/GMT+12"}, today) == "the day is still in progress there, so it has no figure yet"
    # the first place to end it (UTC+14): yesterday's UTC date is always over there
    done = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    assert kpi_rollup.why_no_day({"tz": "Pacific/Kiritimati"}, done) == "no figure was stored for it"
    assert kpi_rollup.why_no_day({"tz": "America/New_York"}, "2026-06-03") == "no figure was stored for it"
