"""#412, the review of 3193964: for one KPI and one range every surface shows the SAME figure made the SAME way, or
no figure with its reason in words. One rule (kpi_rollup.rule) answers "may this be summed" and "is this bounded"
from the KPI's one effective unit; a KPI tile folds the page's daily figures its own way where that is true; chart, table
and function tiles read KPI points under the same bound; a percentage saved before the bound keeps its figures,
marked to confirm; weights of zero count for nothing and never drop a day.

The fixture is test_single_kpi_rollup's: five zones over two sites, a figure every hour for four days. s1: z1 90,
z2 80, z3 silent in the range. s2: z4 100, z5 60."""

from __future__ import annotations

import json
import re
from datetime import timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_kpis as K
from test_single_kpi_rollup import (
    COMFORT,
    ZONES,
    as_saved_before,
    comfort,
    script_points,
    stored,
    tile_of,
    undeclared,
    zones,
)
from test_single_kpis import D0, RNG, WHO, U, _point, by_site, get, kpi_calc, run

from baler.single import calc_versions, calcs, dashboards, kpi_rollup, kpis
from baler.single import history as hist

app = K.app
BEFORE = "not trusted, though it was shown as a figure before this update: "


def figures(app, name, **tile):
    """The KPI's figures on each surface that makes them, checked equal: the KPI page (kpis.kpi), GET /kpis
    (kpis.every), the dashboard KPI tile with the given stored settings, and through it the reports. Returns them."""
    k = get(app, name)
    page = ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"], k["value_unit"])
    e = next(x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == name)
    assert ({K.short(m["site"]): m["value"] for m in e["site_marks"]}, e["portfolio"]["value"], e["value_unit"]) == page
    t, v = tile_of(app, name, **tile)
    assert ({K.short(r["site"]): r["value"] for r in t["rows"]}, t["total"], t["unit"]) == page, (tile, t)
    text = dashboards.render_text(v)
    assert text.splitlines()[text.splitlines().index(f"== {name}") + 1] == f"{dashboards._fmt(page[1] if page[1] is None else float(page[1]))} {page[2] or ''}".rstrip()
    return k, e, t, v


# ------------------------------------------------------------------ H1: one effective unit

def test_a_percentage_kpi_whose_calc_declares_no_unit_is_a_percentage_on_every_surface(app):
    """Before: the calc's unit (none) decided the bound and the view, the points' unit (%) the never-sum. The KPI page
    read "not computed" (% doesn't convert to no unit) while the tile showed 2,095 % and a total of 1,087.5 %."""
    zones(app, {"z1": 2095.0})
    cid = calcs.save(app, {x: v for x, v in COMFORT.items() if x != "unit"}, WHO)["id"]
    as_saved_before(app, cid)
    run(app)
    k, _e, t, v = figures(app, "Zone comfort", fold="sum", rollup="sum")
    assert (k["unit"], k["rollup"], k["bound"]) == ("%", "mean", "refuse")  # a % that says nothing is bounded
    s1 = by_site(k)["s1"]
    assert s1["value"] is None and s1["not_trusted"].startswith(BEFORE + "Z1 on 2026-06-01 is above 100 %")
    assert s1["data_status"] == "failed"
    assert next(r for r in t["rows"] if r["dis"] == "S1")["data_says"] == s1["data_says"]
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert "Z1 on 2026-06-01 is above 100 %" in rep and "1,087" not in rep and "2,095" not in rep
    # once someone says it is bounded, it is refused alike, without the "shown before" words
    stored(app, cid, lambda kk: {**kk, "bounded": True})
    k, _e, t, v = figures(app, "Zone comfort", fold="sum", rollup="sum")
    s1 = by_site(k)["s1"]
    assert s1["value"] is None and s1["not_trusted"].startswith("not trusted: Z1 on 2026-06-01 is above 100 %")
    assert next(r for r in t["rows"] if r["dis"] == "S1")["not_trusted"] == s1["not_trusted"]


def test_members_whose_units_disagree_under_a_calc_with_no_unit_give_no_figure_and_the_reason():
    ms = [{"calc": 7, "unit": u, "def": {"name": "X", "kpi": {"rollup": "mean", "declared": True}}} for u in ("%", "kWh")]
    for m in kpi_rollup.resolve_members(ms):
        assert m["def"]["unit"] is None and "carry different ones: %, kWh." in m["def"]["kpi"]["refused"]
    one = kpi_rollup.resolve_members([{"calc": 7, "unit": "%", "def": {"name": "X", "kpi": {"rollup": "sum"}}}])[0]["def"]
    assert (one["unit"], one["kpi"]["rollup"], one["kpi"]["bound"]) == ("%", "mean", "refuse")
    said = kpi_rollup.resolve_members([{"calc": 7, "unit": "kWh", "def": {"name": "X", "unit": "%", "kpi": {"rollup": "mean"}}}])[0]
    assert said["def"]["unit"] == "%"  # what the calc declares is the KPI's unit; a member in another is converted or refused


# ------------------------------------------------------------------ M1: a tile's own fold and roll-up, where true

TILES = ({}, {"fold": "sum", "rollup": "sum"}, {"fold": "last", "rollup": "mean"}, {"fold": "max", "rollup": "max"})
# each zone reads the same every day, so every fold of a site's daily figures but sum is its page figure; what
# changes is the roll-up across sites. Per TILES: the total, and the tile's line (None: the KPI's own line)
LAST_MEAN = "Figures for 4 Jun 2026, averaged across 2 sites."  # the latest day: one day for the whole tile
MAX_MAX = "Each site's highest day over the 4 days shown, then the highest of 2 sites."
DECLARED = [({"rollup": "mean"}, {"s1": 85, "s2": 80}, 82.5, [(82.5, None), (82.5, None), (82.5, LAST_MEAN), (85, MAX_MAX)]),
            ({"rollup": "worst", "better": "higher"}, {"s1": 80, "s2": 60}, 60,
             [(60, None), (60, None), (70, LAST_MEAN), (80, MAX_MAX)]),
            ({"rollup": "max"}, {"s1": 90, "s2": 100}, 100, [(100, None), (100, None), (95, LAST_MEAN), (100, None)]),
            ({"rollup": "min"}, {"s1": 80, "s2": 60}, 60, [(60, None), (60, None), (70, LAST_MEAN), (80, MAX_MAX)]),
            ({"rollup": "latest"}, {"s1": 85, "s2": 80}, 82.5, [(82.5, None), (82.5, None), (82.5, LAST_MEAN), (85, MAX_MAX)]),
            ({"rollup": "none"}, {"s1": None, "s2": None}, None, [(None, None)] * 4)]


@pytest.mark.parametrize(("kpi", "sites", "port", "want"), DECLARED, ids=[d[0]["rollup"] for d in DECLARED])
def test_a_kpi_tile_honours_its_fold_and_roll_up_where_the_figure_is_true(app, kpi, sites, port, want):
    """The first review's ruling (the tile shows only the KPI's own figure) is reversed for what is a true statistic:
    a tile's fold over the page's daily figures and its roll-up across sites are honoured (a % tile's sum is not,
    and says why). Before: every tile showed the KPI's own figure and said its setting was no longer used."""
    comfort(app, kpi=kpi)
    k = get(app, "Zone comfort")
    assert ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"]) == (sites, port)
    for tile, (total, line) in zip(TILES, want):
        t, v = tile_of(app, "Zone comfort", **tile)
        assert ({K.short(r["site"]): r["value"] for r in t["rows"]}, t["total"]) == (sites, total), (tile, t)
        assert t["rollup"] == kpi["rollup"]
        if kpi["rollup"] != "none":
            assert t["rollup_text"] == (line or kpi_rollup.tile_text({"kpi": kpi}, 2, 4, 2)), (tile, t["rollup_text"])
        said = kpi_rollup.tile_setting(tile, {"kpi": kpi}, "%")["note"]
        text = dashboards.render_text(v)
        assert bool(said) == (tile.get("fold") == "sum" or (kpi["rollup"] == "none" and bool(tile))), (tile, said)
        assert text.count("That setting is ") == (1 if said else 0), (tile, text)
        if said:
            assert said in t["rollup_note"] and said in dashboards.render_html(v).replace("&#x27;", "'")
    assert kpi_rollup.tile_setting({}, {"kpi": kpi}, "%")["note"] is None  # a tile with no setting of its own says nothing
    if kpi["rollup"] == "none":  # per-site rows, no total, and why: never marked good (#412 review, M3)
        assert t["total"] is None and t["rollup_text"] == kpi_rollup.NOT_ROLLED.format(what="zone")
        assert all(r["not_shown"] == kpi_rollup.NOT_ROLLED.format(what="zone") for r in t["rows"])
        assert all(r["data_status"] == "failed" for r in t["rows"])


def test_a_new_kpi_tile_has_no_fold_or_roll_up_of_its_own(app):
    d = dashboards.save(app, {"name": "New", "range": RNG, "tiles": [{"type": "kpi", "name": "Zone comfort"}]}, WHO)
    assert d["tiles"] == [{"type": "kpi", "title": "", "name": "Zone comfort"}]  # before: fold last, rollup sum
    kept = dashboards.save(app, {"name": "Old", "range": RNG, "tiles": [{"type": "kpi", "name": "Z", "fold": "sum", "rollup": "max"}]}, WHO)
    assert (kept["tiles"][0]["fold"], kept["tiles"][0]["rollup"]) == ("sum", "max")  # chosen: honoured where it is true


# the kWh fixture's page figures: s1's third day (partial) left out, so its days are 48, 72, 96; s2 24, 24, 24, 48;
# s3 72, 72, 72, 24. The KPI's own: 216, 120, 240, 576 in all


def test_a_kwh_tile_of_each_sites_average_day_added_up_is_the_demo_dashboards_tile(app):
    """The demo's "Energy, kWh a day" tile (fold mean, roll-up sum) read the KPI's 366-day total, 5,372,748 kWh,
    after the first review's ruling; it is each site's average day on the KPI page, added up: 72 + 30 + 60. The
    page's days: s1's partial day is left out here as on the page (its raw points would make s1's average 60)."""
    calcs.save(app, kpi_calc("A kWh"), WHO)
    run(app)
    _k, _e, t, v = figures(app, "A kWh")  # no setting of its own: the KPI's figure
    assert t["total"] == 576 and t["rollup_text"] == "Total for the 4 days shown, added up across 3 sites."
    t, v = tile_of(app, "A kWh", fold="mean", rollup="sum")
    assert ({K.short(r["site"]): r["value"] for r in t["rows"]}, t["total"]) == ({"s1": 72, "s2": 30, "s3": 60}, 162), t
    assert t["rollup_text"] == "Each site's average day over the 4 days shown, added up across 3 sites."
    assert t["rollup_words"] == "added up across 3 sites" and not t["rollup_note"]
    text = dashboards.render_text(v)
    assert "\n162.00 kWh" in text and "Each site's average day over the 4 days shown, added up across 3 sites." in text


def test_a_kwh_tile_set_to_the_latest_day_shows_the_latest_days_figure_and_says_so(app):
    """Replaces "a kWh tile set to the latest day shows the KPI's total and says the setting is not used"."""
    calcs.save(app, kpi_calc("A kWh"), WHO)
    run(app)
    t, _v = tile_of(app, "A kWh", fold="last", rollup="sum")
    assert ({K.short(r["site"]): r["value"] for r in t["rows"]}, t["total"]) == ({"s1": 96, "s2": 48, "s3": 24}, 168), t
    assert t["rollup_text"] == "Figures for 4 Jun 2026, added up across 3 sites." and not t["rollup_note"]
    t, _v = tile_of(app, "A kWh", fold="last", rollup="mean")
    assert t["total"] == 56 and t["rollup_text"] == "Figures for 4 Jun 2026, averaged across 3 sites."


RAGGED = "2026-06-01..2026-06-03"  # s1's 3 June is partial (12 hours): the page leaves it out


def _tile_in(app, name, rng, **t):
    d = dashboards.save(app, {"name": f"R {name} {sorted(t.items())}", "range": rng, "tiles": [{"type": "kpi", "name": name, **t}]}, WHO)
    v = dashboards.view(app, d)
    return v["tiles"][0]["data"], v


@pytest.mark.parametrize(("how", "total", "said"), [
    ("sum", 96, "added up across 2 of 3 sites"), ("mean", 48, "averaged across 2 of 3 sites"),
    ("max", 72, "then the highest of the 2 sites with a figure (of 3)")])
def test_a_latest_day_tile_shows_one_day_for_every_site_and_names_it(app, how, total, said):
    """Delta review of 516f5d4, HIGH: fold "last" took each site's own latest counted day, so S1 showed 2 June (72)
    beside S2 and S3's 3 June, total 168, which is no day's total, and nothing named the dates. The latest day is
    one day for the whole tile; S1 has no counted figure for it, says why, and is left out of the total."""
    calcs.save(app, kpi_calc("A kWh"), WHO)
    run(app)
    t, v = _tile_in(app, "A kWh", RAGGED, fold="last", rollup=how)
    rows = {K.short(r["site"]): r for r in t["rows"]}
    assert {s: r["value"] for s, r in rows.items()} == {"s1": None, "s2": 24, "s3": 72}, t
    assert (t["total"], t["counted"]) == (total, 2), t
    assert t["rollup_text"] == f"Figures for 3 Jun 2026, {said}."
    assert rows["s1"]["not_shown"] == "no figure for 3 Jun 2026: a partial day, left out", rows["s1"]
    assert t["days_text"] == "S1 has no figure for 3 Jun 2026: a partial day, left out."
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert "Figures for 3 Jun 2026" in rep and "S1 has no figure for 3 Jun 2026: a partial day, left out." in rep


def test_a_tile_says_where_sites_count_fewer_days_than_the_range_next_to_its_line(app):
    calcs.save(app, kpi_calc("A kWh"), WHO)
    run(app)
    for tile in ({}, {"fold": "mean", "rollup": "sum"}):
        t, v = tile_of(app, "A kWh", **tile)
        assert t["days_text"] == "S1 counts 3 of the 4 days: 1 partial day left out.", (tile, t["days_text"])
        text = dashboards.render_text(v).splitlines()
        assert text[text.index(f"  {t['rollup_text']}") + 1] == f"  {t['days_text']}"


def test_a_tile_showing_another_figure_than_the_kpis_own_carries_no_goal_mark(app):
    """Delta review of 516f5d4: the page's goal mark, judged on the KPI's own figure, sat beside a figure the tile
    folded its own way."""
    comfort(app, kpi={"rollup": "mean", "better": "higher", "goal": {"value": 70, "band": 5}})
    t, _v = tile_of(app, "Zone comfort")
    assert {r["goal_result"] for r in t["rows"]} == {"within"} and t["by_goal_result"]
    for tile in ({"fold": "max", "rollup": "mean"}, {"fold": "last", "rollup": "max"}, {"rollup": "min"}):
        t, v = tile_of(app, "Zone comfort", **tile)
        assert all(r.get("goal_result") is None and r.get("status") is None for r in t["rows"]), (tile, t["rows"])
        assert (t["status"], t["by_goal_result"], t["marks"]) == (None, None, {}), tile
        assert "(within)" not in dashboards.render_text(v) and ">within<" not in dashboards.render_html(v)


def test_the_wording_of_a_tile_is_whole_sentences():
    k = {"kpi": {"rollup": "mean"}}
    assert kpi_rollup.tile_setting({"rollup": "sum"}, k, "%")["note"] == (
        "This tile was set to show its sites added up. That setting is not used: % figures can't be added up, so the "
        "tile shows the KPI's own figure.")
    assert kpi_rollup.tile_setting({"fold": "sum", "rollup": "max"}, k, "%")["note"].startswith(
        "This tile was set to show each site's total over the days, then the highest site. That setting is not used")
    assert kpi_rollup.tile_words({"rollup": "max"}, 1, 2) == "then the highest of the 1 site with a figure (of 2)"
    assert kpi_rollup.tile_words({"rollup": "min"}, 3) == "then the lowest of 3 sites"
    own = {"worst": "the worst (lowest) of the 1 site with a figure (of 2)",
           "weighted": "averaged across 2 sites, weighted by Hours", "latest": "averaged across 2 sites",
           "max": "the highest of 2 sites"}
    for r, said in own.items():
        n = 1 if r == "worst" else 2
        assert kpi_rollup.own_words({"rollup": r, "better": "higher", "weight": "kpi:Hours"}, n, 2) == said
    assert kpi_rollup.tile_text({"kpi": {"rollup": "max"}}, 1, 4, 2) == (
        "Highest daily figure in the 4 days shown, then the highest of the 1 site with a figure (of 2).")


FOLDS = (None, "last", "sum", "mean", "min", "max")
HOWS = (None, "sum", "mean", "min", "max")


def test_every_fold_and_roll_up_a_tile_can_carry_gives_a_true_figure_in_whole_sentences(app):
    """The reviewer's walk, kept: all 30 settings over an addable KPI (kWh), a percentage with one site refused,
    and a "worst" percentage. The total is the tile's roll-up of its rows; the lines are sentences with no
    fragment ("of 1 of", "show added up", "taken across")."""
    calcs.save(app, kpi_calc("A kWh"), WHO)
    comfort(app, {"z1": 150.0, "z2": 50.0}, kpi={"rollup": "mean"})
    bad = ("of 1 of", "of 2 of", "show added", "show averaged", "show then", "taken across", "  ", "..", " ,")
    for name in ("A kWh", "Zone comfort"):
        k = get(app, name)
        kd = {"kpi": {x: k[x] for x in ("rollup", "better", "weight")}}
        for fold in FOLDS:
            for how in HOWS:
                tile = {x: v for x, v in (("fold", fold), ("rollup", how)) if v}
                t, _v = tile_of(app, name, **tile)
                st = kpi_rollup.tile_setting(tile, kd, k["unit"])
                vals = [r["value"] for r in t["rows"] if r["value"] is not None]
                if st["use"]:
                    assert t["total"] == kpis._r(kpi_rollup.fold_sites(vals, st["rollup"])), (name, tile, t)
                else:
                    assert t["total"] == k["portfolio"]["value"], (name, tile, t)
                for x in ("rollup_text", "rollup_note", "days_text"):
                    for line in filter(None, [t.get(x)]):
                        assert line[0].isupper() and line.endswith(".") and not any(b in line for b in bad), (name, tile, x, line)
                assert not any(b in t["rollup_words"] for b in bad), (name, tile, t["rollup_words"])


def test_a_kwh_tile_folded_by_sum_is_each_sites_total_rolled_up_the_tiles_way(app):
    calcs.save(app, kpi_calc("A kWh"), WHO)
    run(app)
    t, _v = tile_of(app, "A kWh", fold="sum", rollup="sum")  # the KPI's own: no other line
    assert t["total"] == 576 and t["rollup_text"] == "Total for the 4 days shown, added up across 3 sites."
    t, _v = tile_of(app, "A kWh", fold="sum", rollup="max")
    assert t["total"] == 240 and t["rollup_text"] == "Total for the 4 days shown, then the highest of 3 sites."
    t, _v = tile_of(app, "A kWh", fold="sum", rollup="mean")
    assert t["total"] == 192 and t["rollup_text"] == "Total for the 4 days shown, averaged across 3 sites."


def test_a_percentage_tile_of_the_daily_mean_averaged_is_the_kpi_pages_figure(app):
    """The demo's "Occupied zone-hours within 2°F" tile (fold mean, roll-up mean) read 95.18 % for Demo Office
    before #412, the mean of every value stored, partial days too, where the KPI page reads 95.64 % over the days
    it counts. Here z1's 2 June has 6 hours, all 0 %: the calc's day is partial and the page leaves it out (a mean
    of every stored day would read s1 lower)."""
    zones(app)
    with app.pool.connection() as conn:
        a, b = (int((D0 + timedelta(days=1, hours=h)).timestamp() * 1000) for h in (0, 24))
        hist.delete_point_range(conn, U + "z1.c", a, b)
        hist.write_point_values(conn, [(U + "z1.c", 0.0, (D0 + timedelta(days=1, hours=h)).astimezone(timezone.utc), "%")
                                       for h in range(6)])
    calcs.save(app, {**COMFORT, "kpi": {"rollup": "mean"}}, WHO)
    run(app)
    k = get(app, "Zone comfort")
    page = ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"])
    t, _v = tile_of(app, "Zone comfort", fold="mean", rollup="mean")
    assert page == ({"s1": 85, "s2": 80}, 82.5) and by_site(k)["s1"]["days_counted"] == 3
    assert ({K.short(r["site"]): r["value"] for r in t["rows"]}, t["total"]) == page, (page, t)
    assert t["rollup_text"] == "Average of the daily figures over the 4 days shown, averaged across 2 sites."


def test_a_percentage_tile_set_to_sum_shows_the_kpis_figure_and_says_why(app):
    comfort(app, kpi={"rollup": "mean"})
    for tile in ({"fold": "sum", "rollup": "mean"}, {"fold": "mean", "rollup": "sum"}, {"fold": "sum", "rollup": "sum"}):
        _k, _e, t, v = figures(app, "Zone comfort", **tile)  # the page's figure on every surface
        assert t["total"] == 82.5
        assert "That setting is not used: % figures can't be added up, so the tile shows the KPI's own figure." in t["rollup_note"]
        assert t["rollup_text"] == "Average of the daily figures over the 4 days shown, averaged across 2 sites."
        assert "That setting is not used" in dashboards.render_html(v)


def test_a_weighted_kpi_tile_is_combined_across_sites_only_its_own_way_or_as_the_highest_or_lowest_site():
    kpi = {"kpi": {"rollup": "weighted", "weight": "kpi:Occupied hours"}}
    assert kpi_rollup.tile_setting({}, kpi, "%")["use"] is False
    s = kpi_rollup.tile_setting({"rollup": "max"}, kpi, "%")
    assert (s["use"], s["fold"], s["rollup"]) == (True, None, "max")
    assert kpi_rollup.tile_line(s, 2, 4) == "Each site's figure for the 4 days shown, then the highest of 2 sites."
    for t in ({"rollup": "mean"}, {"fold": "mean"}, {"fold": "last", "rollup": "mean"}):
        s = kpi_rollup.tile_setting(t, kpi, "%")
        assert s["use"] is False and "only ever averaged, weighted by Occupied hours" in s["note"], (t, s)
    assert kpi_rollup.tile_setting({"fold": "last", "rollup": "min"}, kpi, "%")["use"] is True


# ------------------------------------------------------------------ M6: chart, table and function tiles of KPI points

FLT = 'kpi and point and dis=="Zone comfort"'


def _tiles(app, name="M6"):
    d = dashboards.save(app, {"name": name, "range": RNG, "tiles": [
        {"type": "chart", "filter": FLT, "interval": "1day", "by": "point"},
        {"type": "chart", "filter": FLT, "interval": "1day"},
        {"type": "table", "filter": FLT, "columns": ["dis", "curVal"]}]}, WHO)
    v = dashboards.view(app, d)
    return [t["data"] for t in v["tiles"]], v


def test_chart_and_table_tiles_of_a_bounded_percentage_never_plot_or_print_a_figure_outside_0_to_100(app):
    """Before: only the KPI tile was checked. A chart of the same points plotted 2,095 and a table printed it."""
    comfort(app, {"z1": 2095.0}, kpi={"rollup": "mean"})  # saved new: a percentage KPI is bounded
    (by_point, by_site_, table), v = _tiles(app)
    for chart in (by_point, by_site_):
        vals = [x for s in chart["series"] for x in s["values"] if x is not None]
        assert vals and max(vals) <= 100, chart["series"]
        assert any(w.startswith("not trusted: a figure of Zone comfort is above 100 %") for w in chart["not_trusted"])
    cells = [x for row in table["rows"] for x in row if isinstance(x, (int, float)) and not isinstance(x, bool)]
    assert cells and max(cells) <= 100, table["rows"]
    assert any(w.startswith("not trusted: a figure of Zone comfort is above 100 %") for w in table["not_trusted"])
    assert sum(1 for row in table["rows"] if row[-1] and "not trusted" in row[-1]) == 1  # z1's row says it
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert not re.search(r"2,?095", rep)  # the figure is shown nowhere, not even in its reason


def test_a_chart_tile_by_site_has_no_value_where_a_member_is_refused_as_the_kpi_page_has_no_figure(app):
    """#412 review of 4e0eeb9, H-A: a chart tile grouped by site averaged what was left once Z1's refused values
    were taken out, so S1's line plotted 80 (Z2 alone) while the page, the KPI tile and GET /kpis gave S1 no
    figure. Now S1 has no value in any interval where a member is refused, and keeps the mark; S2 is unchanged."""
    comfort(app, {"z1": 4140.2})  # saved before the bound: bounded all the same
    k = get(app, "Zone comfort")
    assert by_site(k)["s1"]["value"] is None and by_site(k)["s2"]["value"] == 80
    (_by_point, by_site_, _table), _v = _tiles(app)
    series = {x["name"]: x for x in by_site_["series"]}
    assert set(series) == {"S1", "S2"}, series
    assert by_site_["ts"] and all(x is None for x in series["S1"]["values"]), series["S1"]
    assert series["S1"]["not_trusted"].startswith("not trusted: a figure of Zone comfort is above 100 %")
    assert all(x == 80 for x in series["S2"]["values"]) and "not_trusted" not in series["S2"], series["S2"]


def test_a_chart_tile_by_point_marks_only_the_refused_points_series(app):
    """#412 review of 4e0eeb9: every KPI point is named after the KPI, so every series was labelled "Zone comfort"
    and the one refused point's mark landed on all of them. Each series is now its own point's (its zone's name
    beside the KPI's), and only Z1's is marked; Z1's refused values are gaps."""
    comfort(app, {"z1": 4140.2}, kpi={"rollup": "mean"})
    (by_point, _by_site, _table), _v = _tiles(app)
    series = {x["name"]: x for x in by_point["series"]}
    assert len(series) == len(by_point["series"]) == 5, list(series)  # one series a point, each its own name
    marked = sorted(n for n, x in series.items() if x.get("not_trusted"))
    assert marked == ["Zone comfort · Z1"], marked
    assert all(x is None for x in series["Zone comfort · Z1"]["values"])
    assert all(x == 80 for x in series["Zone comfort · Z2"]["values"])


def test_chart_and_table_tiles_of_a_percentage_saved_before_the_bound_are_bounded_too(app):
    """Before (review of fc6ca17, H2): a % KPI that never said was "to confirm", and its 140 % was plotted."""
    comfort(app, {"z1": 140.0})  # as saved before the bound: it never said, so it is bounded
    (by_point, _by_site, table), v = _tiles(app)
    assert max(x for s in by_point["series"] for x in s["values"] if x is not None) <= 100
    for d in (by_point, table):
        assert any(w.startswith("not trusted: a figure of Zone comfort is above 100 %") for w in d["not_trusted"]), d
    assert "TO CONFIRM" not in dashboards.render_text(v) and "140" not in dashboards.render_text(v)


# ------------------------------------------------------------------ M3: the bound applies where it is known to be right

def test_a_percentage_kpi_saved_before_the_bound_shows_the_issues_figure_on_no_surface(app, monkeypatch):
    """#412 review of fc6ca17, H2: a % KPI saved before the bound has no Bounded, so it was "to confirm" and the
    issue's own case still showed 2,110 % on the page, GET /kpis, the tile and the report. Absent means bounded: Z1's
    4,140.2 % and every roll-up with it in are on no surface, not even inside the reason; the reason says what to do."""
    from baler import mailer

    z1 = 4140.2
    comfort(app, {"z1": z1})  # as saved before the bound: no "bounded" stored
    wrong = {z1, (z1 + 80) / 2, ((z1 + 80) / 2 + 80) / 2}
    nums = {f(x) for x in wrong for f in (lambda x: f"{x:,.1f}", lambda x: f"{x:.1f}", lambda x: f"{x:,.0f}",
                                           lambda x: f"{x:.0f}", lambda x: f"{x:,.2f}", lambda x: f"{x:g}")}
    mails = []
    monkeypatch.setattr(mailer, "send", lambda *a, **k: mails.append(a))
    k, e, _t, v = figures(app, "Zone comfort", fold="last", rollup="sum")
    d = dashboards.save(app, {"name": "Mail", "report_to": "fm@example.invalid", "range": RNG,
                              "tiles": [{"type": "kpi", "name": "Zone comfort"}]}, WHO)
    dashboards.send_report(app, dashboards.get(app, d["id"]))
    s1 = by_site(k)["s1"]
    assert s1["value"] is None and s1["data_status"] == "failed" and k["portfolio"]["value"] == 80
    assert s1["not_trusted"] == (BEFORE + "Z1 on 2026-06-01 is above 100 %, which this percentage cannot be, so no "
                                 "figure is shown. Check the calc on the Calculations page; if this percentage can "
                                 "truly pass 100 (a percent of a baseline, say), set its Bounded to no")
    surfaces = {"page": json.dumps(k, default=str), "GET /kpis": json.dumps(e, default=str),
                "tile": json.dumps(v["tiles"][0]["data"], default=str), "text": dashboards.render_text(v),
                "html": dashboards.render_html(v), "email": json.dumps(mails, default=str)}
    assert mails
    for where, text in surfaces.items():
        hit = [n for n in nums if re.search(r"(?<![\d.,])" + re.escape(n) + r"(?![\d]|[.,]\d)", text)]
        assert not hit, (where, hit)
        assert "above 100 %" in text, where


def test_a_new_percentage_kpi_is_bounded_unless_it_says_and_an_older_one_is_bounded_too(app):
    zones(app)
    cid = calcs.save(app, COMFORT, WHO)["id"]
    said = lambda: calcs.get(app, cid)["definition"]["kpi"].get("bounded")
    assert said() is True  # before: nothing stored, and every % KPI bounded by its unit alone
    as_saved_before(app, cid)
    calcs.save(app, {**COMFORT, "id": cid, "description": "edited, nobody chose"}, WHO)
    assert said() is None and kpi_rollup.bound(calcs.get(app, cid)["definition"]) == "refuse"  # absent is bounded
    calcs.save(app, {**COMFORT, "id": cid, "kpi": {"rollup": "mean", "bounded": False}}, WHO)
    assert said() is False
    calcs.save(app, {**COMFORT, "id": cid, "description": "edited again"}, WHO)
    assert said() is False  # a save that doesn't say keeps what was chosen


def test_relative_humidity_blanked_on_upgrade_says_what_it_read_before_once(app):
    """%RH cannot leave 0 to 100, so its bound is known to be right even on a calc that never said. That the last
    version showed a figure is said, never just a dash, without the number; each reason is on a tile and a report
    once."""
    zones(app, {"z1": 150.0, "z2": 130.0}, unit="%RH")
    cid = calcs.save(app, {**COMFORT, "unit": "%RH"}, WHO)["id"]
    as_saved_before(app, cid)
    run(app)
    k, _e, t, v = figures(app, "Zone comfort")
    s1 = by_site(k)["s1"]
    assert (k["unit"], k["bound"], s1["value"], s1["was_shown"]) == ("%RH", "refuse", None, True)
    assert s1["not_trusted"].startswith(BEFORE + "Z1 on 2026-06-01 is above 100 %")
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert rep.count("though it was shown as a figure before this update") == 1, rep
        assert "140" not in rep and "150" not in rep
    t, v = tile_of(app, "Zone comfort", fold="max", rollup="max")
    row = next(r for r in t["rows"] if r["dis"] == "S1")
    assert row["value"] is None and row["not_trusted"] == s1["not_trusted"]
    assert dashboards.render_text(v).count("though it was shown as a figure") == 1


def test_an_edited_library_kpi_is_hand_made_for_the_upgrade_rule_whatever_its_name(monkeypatch):
    """Decided by whether the definition differs from a shipped one (calc_library.matches), never by the name."""
    from baler.single import calc_library, calc_library_past

    shipped = {**COMFORT, "name": "Library comfort", "description": "", "kpi": {"rollup": "mean", "better": "higher"}}
    monkeypatch.setitem(calc_library.TEMPLATES, "comfort_kpi", {**shipped, "kpi": {**shipped["kpi"], "bounded": True}})
    monkeypatch.setitem(calc_library_past.PAST, "comfort_kpi", [{"rev": "abc1234", "definition": shipped}])
    kpi_rollup._shipped.cache_clear()
    try:
        installed = calcs.parse(shipped)
        installed["kpi"].pop("declared")  # as an install from before roll-ups were declared holds it
        edited = {**installed, "expr": "c * 2"}
        mine = kpi_rollup.resolve(edited, "%", saved=edited)["kpi"]
        assert "No roll-up was chosen" in mine["rollup_note"]  # before: its name made it the library's
        assert (mine["bound"], mine["bound_from"]) == ("refuse", "unit")
        theirs = kpi_rollup.resolve(installed, "%", saved=installed)["kpi"]
        assert "rollup_note" not in theirs and (theirs["bound"], theirs["bound_from"]) == ("refuse", "library")
    finally:
        kpi_rollup._shipped.cache_clear()


# ------------------------------------------------------------------ M4: weights

def weighted(app, hours):
    from baler.haystack_import import import_records

    zones(app)
    import_records(app.store, [oh.from_hayson(_point(f"{z}.h", z, ZONES[z][0], "h", "occupied", "sensor")) for z in hours], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + f"{z}.h", v, (D0 + timedelta(hours=h)).astimezone(timezone.utc), "h")
                                       for z, v in hours.items() for h in range(96)])
    calcs.save(app, {**COMFORT, "name": "Occupied hours", "inputs": {"c": "occupied and sensor"}, "unit": "h",
                     "kpi": {"rollup": "mean"}}, WHO)
    calcs.save(app, {**COMFORT, "kpi": {"rollup": "ratio", "weight": "kpi:Occupied hours"}}, WHO)
    run(app)
    return get(app, "Zone comfort")


def test_a_zero_weight_contributes_nothing_and_a_day_with_none_says_its_real_reason(app):
    """z1 unoccupied (0 h), z2 6 h: s1 is z2's 80 %, on all four days. Before: z1's zero dropped every site-day as
    "partial: a member partial or missing". s2 has no occupied hour at all: no figure, for that reason."""
    k = weighted(app, {"z1": 0.0, "z2": 6.0, "z4": 0.0, "z5": 0.0})
    s1, s2 = by_site(k)["s1"], by_site(k)["s2"]
    assert (s1["value"], s1["days_counted"], s1["excluded_days"]) == (80, 4, 0)
    why = "no Occupied hours figure that day to weigh it by"
    assert s2["value"] is None and s2["not_shown"] == f"4 days left out: {why}"
    assert s2["data_status"] == "failed" and why in s2["data_says"] and "partial" not in s2["data_says"]
    assert k["portfolio"]["value"] == 80 and why in k["portfolio"]["left_out"][0]["reason"]
    _t, v = tile_of(app, "Zone comfort")
    assert f"S2: failed: not computed: every day in range was left out (4 days left out: {why})" in dashboards.render_text(v)


def test_a_missing_weight_counts_for_nothing_and_a_negative_one_refuses_the_day(app):
    k = weighted(app, {"z2": 6.0, "z4": -1.0, "z5": 9.0})  # z1 has no hours at all
    s1, s2 = by_site(k)["s1"], by_site(k)["s2"]
    assert (s1["value"], s1["days_counted"]) == (80, 4)
    assert s2["value"] is None and "a negative Occupied hours figure that day (-1): a weight can't be below 0" in s2["not_shown"]


def test_a_weight_naming_a_kpi_there_isnt_is_refused_at_save(app):
    zones(app)
    with pytest.raises(calcs.CalcError, match="there is no KPI of that name"):
        calcs.save(app, {**COMFORT, "kpi": {"rollup": "ratio", "weight": "kpi:Occupied hours"}}, WHO)


# ------------------------------------------------------------------ M5: the routine note, once

def test_the_routine_note_is_said_once_a_page_with_a_count_and_a_real_one_stays_on_its_kpi(app):
    comfort(app)  # a % saved as a sum: averaged, which is not what was saved
    for n in ("A kWh", "B kWh"):
        undeclared(app, calcs.save(app, kpi_calc(n), WHO)["id"])
    run(app)
    e = {x["kpi"]: x for x in kpis.every(app, RNG)["kpis"]}
    assert [e[n]["rollup_routine"] for n in ("A kWh", "B kWh", "Zone comfort")] == [True, True, False]
    assert "not added up as the calc says" in e["Zone comfort"]["rollup_note"]
    d = dashboards.save(app, {"name": "M5", "range": RNG, "tiles": [{"type": "kpi", "name": n} for n in e]}, WHO)
    v = dashboards.view(app, d)
    notes = {t["name"]: t["data"]["rollup_note"] for t in v["tiles"]}
    assert notes["A kWh"] is None and notes["B kWh"] is None and "not added up as the calc says" in notes["Zone comfort"]
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert rep.count("No roll-up was chosen") == 1, rep
        assert "No roll-up was chosen for 2 KPIs: A kWh, B kWh." in rep


# ------------------------------------------------------------------ L1 to L4

def test_the_note_names_the_worst_by_better_and_the_noun_fits_the_member():
    note = kpi_rollup.resolve({"unit": "%", "kpi": {"rollup": "worst", "better": "higher"}}, "%")["kpi"]["rollup_note"]
    assert "the worst (lowest) taken" in note  # before: "worst (highest)" beside the portfolio's "Worst (lowest)"
    row = {"members": 1, "members_counted": 1, "days_counted": 4, "days_in_range": 4}
    k = {"kpi": {"rollup": "sum"}}
    assert kpi_rollup.site_text({**k, "targets": "elec and meter and equip"}, row) == "The figure of its one meter each day, added up over 4 days."
    assert kpi_rollup.site_text({**k, "targets": "site"}, row) == "The one site's figure each day, added up over 4 days."
    assert kpi_rollup.site_text({**k, "targets": "ahu and equip"}, row).startswith("The figure of its one equip each day")


def test_every_spelling_of_a_percentage_is_one_unit_everywhere(app):
    assert [kpi_rollup.unit_name(u) for u in ("%", "pct", "Percent", "% ", " percent", "%RH", "%rh", "kWh", "", None)] == \
        ["%", "%", "%", "%", "%", "%RH", "%RH", "kWh", None, None]
    assert kpi_rollup.rule({}, "%RH")["bound"] == "refuse" and kpi_rollup.rule({}, "Percent") == kpi_rollup.rule({}, "%")
    script_points(app, "Scripted", "pct", {"s1": 85.0, "s2": 80.0})
    k, _e, _t, _v = figures(app, "Scripted")
    assert (k["unit"], k["rollup"], k["bound"], k["portfolio"]["value"]) == ("%", "mean", "refuse", 82.5)  # before: unit "pct", not a %


@pytest.mark.parametrize("kpi", [{"rollup": "bogus"}, {"rollup": "weighted"}, {"rollup": "ratio", "weight": "area"}])
def test_a_stored_roll_up_that_cant_be_made_gives_no_figure_and_the_reason_never_an_exception(app, kpi):
    zones(app)
    cid = calcs.save(app, {**COMFORT, "kpi": {"rollup": "mean"}}, WHO)["id"]
    run(app)
    stored(app, cid, lambda _k: {"better": "lower", "declared": True, **kpi})  # as a definition written past the checks holds it
    assert kpi_rollup.decide(kpi["rollup"], "%")[0] in ("none", kpi["rollup"])
    k, _e, _t, v = figures(app, "Zone comfort", fold="sum", rollup="sum")  # before: KeyError
    s1 = by_site(k)["s1"]
    assert s1["value"] is None and k["portfolio"]["value"] is None and s1["data_status"] == "failed"
    assert s1["not_shown"] == s1["data_says"] and ("doesn't exist" in s1["not_shown"] or "names nothing to weigh by" in s1["not_shown"])
    assert s1["not_shown"] in dashboards.render_text(v)


def test_calcs_of_one_name_that_disagree_on_the_bound_give_no_figure_and_the_reason(app):
    """Two calcs make "Zone comfort": one says bounded, one says it can pass 100. Nothing says which is right for the
    KPI, so no surface shows a figure, and each says why; never an exception."""
    zones(app)
    for flt, b in (('zone and equip and dis=="Z1"', True), ('zone and equip and dis=="Z4"', False)):
        cid = calcs.save(app, {**COMFORT, "targets": flt, "kpi": {"rollup": "mean", "bounded": b}}, WHO)["id"]
    run(app)
    k, _e, t, v = figures(app, "Zone comfort")
    why = kpi_rollup.BOUND_CLASH
    assert [r["value"] for r in k["sites"]] == [None, None] and k["portfolio"]["value"] is None
    assert all(r["no_figure"].startswith(why) and r["data_status"] == "failed" for r in k["sites"])
    assert all(r["data_says"].startswith(why) for r in t["rows"]) and why in dashboards.render_text(v)
    assert k["portfolio"]["rollup_text"] == kpi_rollup.NO_SITE  # before: "Average across 0 of 2 sites"
    # agreed (the new version staged and accepted, as a person does on the Calculations page), the figures are back
    v = calcs.save(app, {**COMFORT, "id": cid, "targets": 'zone and equip and dis=="Z4"', "kpi": {"rollup": "mean", "bounded": True}}, WHO)["version"]
    for i in range(12):
        if calc_versions.stage_row(app, cid, v)["state"] == "ready":
            break
        calc_versions.stage_tick(app, int(K.NOW.timestamp() * 1000) + i * 900_000)
    calc_versions.accept(app, cid, v, WHO)
    run(app)
    k, _e, t, v = figures(app, "Zone comfort")
    assert {s: r["value"] for s, r in by_site(k).items()} == {"s1": 90, "s2": 100}


def test_a_scripts_value_that_is_no_days_figure_is_said_never_read_as_nothing_stored(app):
    """A KPI is one value a site's day, stamped at the day's start. A script that stamps elsewhere (an hour in, UTC
    midnight) writes no day's figure: the page and the tile show none, and say so. Before: "no whole day in this
    range yet" over stored values, while the tile showed its own fold of them."""
    from baler.haystack_import import import_records

    r = K._rec("s1.offday", point=True, his=True, kpi=True, kind="Number", unit="kWh", siteRef="@s1", tz="New_York")
    import_records(app.store, [oh.from_hayson({**r, "dis": "Off day"})], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s1.offday", 7.0, (D0 + timedelta(days=d, hours=3)).astimezone(timezone.utc), "kWh")
                                       for d in range(3)])
    k, _e, t, v = figures(app, "Off day", fold="last", rollup="sum")  # before: the tile showed 7
    [row] = k["sites"]
    says = kpi_rollup.off_day(3)
    assert says.startswith("This KPI's script stores 3 values that are not daily totals")
    assert row["value"] is None and row["data_status"] == "failed" and row["data_says"] == says
    assert t["rows"][0]["data_says"] == row["data_says"] and says in dashboards.render_text(v)


def test_a_scripts_hourly_values_give_no_figure_even_with_one_at_the_start_of_each_day(app):
    """#412 review of fc6ca17, H1: a script stores kWh every hour, one of them at each site's midnight. Before: the
    page and the tile counted the midnight values only (4.00 kWh a site, the truth 96), shown as a number marked
    "uncertain". Now no surface shows a figure, and the reason says what to change; with no site counted, the tile
    says so in words, never "added up across 0 sites"."""
    from baler.haystack_import import import_records

    recs = [{**K._rec(f"{s}.scr", point=True, his=True, kpi=True, kind="Number", unit="kWh", siteRef="@" + s,
                      tz="New_York"), "dis": "Script kWh"} for s in ("s1", "s2")]
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + f"{s}.scr", 1.0, (D0 + timedelta(hours=h)).astimezone(timezone.utc), "kWh")
                                       for s in ("s1", "s2") for h in range(96)])
    says = kpi_rollup.off_day(92)
    for tile in ({"fold": "sum", "rollup": "sum"}, {"fold": "last", "rollup": "sum"}):
        k, e, t, v = figures(app, "Script kWh", **tile)
        assert [r["value"] for r in k["sites"]] == [None, None] and k["portfolio"]["value"] is None
        assert all(r["data_status"] == "failed" and r["data_says"] == says for r in k["sites"])
        assert all(m["data_status"] == "failed" and m["data_says"] == says for m in e["site_marks"])
        assert all(r["data_says"] == says for r in t["rows"]) and t["total"] is None
        assert t["rollup_text"] == t["rollup_words"] == kpi_rollup.NO_SITE == k["portfolio"]["rollup_text"]
        text = dashboards.render_text(v)
        assert says in text and "4.00" not in text and "across 0" not in text
    assert says == ("This KPI's script stores 92 values that are not daily totals (a KPI is one value per site per day, "
                    "stamped at the start of the site's day). Change the script to store one value a day.")


def test_a_percentage_kpi_saved_before_the_bound_and_a_new_calc_of_it_keep_their_figures(app):
    """#412 review of fc6ca17, M2: a calc saved before the bound (no Bounded) and a new calc of the same % KPI (saved
    Bounded yes) agree: absent means bounded. Before: "don't agree on whether ... bounded", and no figure anywhere."""
    zones(app)
    as_saved_before(app, calcs.save(app, {**COMFORT, "targets": 'zone and equip and (dis=="Z1" or dis=="Z2" or dis=="Z3")'}, WHO)["id"])
    new = calcs.save(app, {**COMFORT, "targets": 'zone and equip and (dis=="Z4" or dis=="Z5")', "kpi": {"rollup": "mean"}}, WHO)["id"]
    assert calcs.get(app, new)["definition"]["kpi"]["bounded"] is True
    run(app)
    k, _e, _t, _v = figures(app, "Zone comfort")
    assert ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"]) == ({"s1": 85, "s2": 80}, 82.5)
    assert not any(r.get("no_figure") for r in k["sites"])


# ------------------------------------------------------------------ in a real browser (M2, M3, M5 on the page)

def test_the_energy_page_the_dashboard_and_the_calculations_form_in_a_browser(tmp_path):
    """tests/e2e/single_ui_kpi_rollup.js: a blanked figure's reason is text under its row (in print too), the routine
    note is one collapsed line, a KPI tile shows the KPI's own figure and its reason once, chart and table tiles
    don't show a refused percentage, and the form has Bounded and Weight."""
    import os
    import subprocess
    import threading
    from datetime import datetime
    from pathlib import Path

    from baler.haystack_import import import_records
    from baler.single import calc_engine
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    a = App(tmp_path / "d", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in K.RECS], "site")
    d0 = datetime.now(K.Z).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=K.DAYS)
    K.write_history(a, d0)
    import_records(a.store, [oh.from_hayson(r) for z, (s, _v) in ZONES.items() for r in (
        K._rec(z, equip=True, zone=True, siteRef="@" + s), _point(f"{z}.c", z, s, "%", "comfort", "sensor"),
        _point(f"{z}.h", z, s, "h", "occupied", "sensor"))], "site")
    vals = {"z1": 2095.0, "z2": 80.0, "z4": 100.0, "z5": 60.0}
    with a.pool.connection() as conn:
        hist.write_point_values(conn, [(U + f"{z}.{p}", v if p == "c" else 4.0, (d0 + timedelta(hours=h)).astimezone(timezone.utc), u)
                                       for z, v in vals.items() for p, u in (("c", "%"), ("h", "h")) for h in range(96)])
    a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    calcs.save(a, {**COMFORT, "kpi": {"rollup": "mean"}}, WHO)  # saved new: bounded, so S1 (Z1 at 2,095 %) has no figure
    as_saved_before(a, calcs.save(a, {**COMFORT, "name": "Budget used", "targets": 'zone and equip and dis=="Z4"',
                                      "expr": "c + 40"}, WHO)["id"])  # from before the bound: 140 %, bounded all the same
    for n in ("A kWh", "B kWh"):
        undeclared(a, calcs.save(a, kpi_calc(n), WHO)["id"])
    calcs.save(a, {**COMFORT, "name": "Occupied hours", "inputs": {"c": "occupied and sensor"}, "unit": "h",
                   "kpi": {"rollup": "mean"}}, WHO)
    calc_engine.tick(a)
    did = dashboards.save(a, {"name": "Review", "range": "pastWeek", "tiles": [
        {"type": "kpi", "name": "Zone comfort", "fold": "sum", "rollup": "sum"}, {"type": "kpi", "name": "Budget used"},
        {"type": "kpi", "name": "A kWh"}, {"type": "chart", "filter": FLT, "interval": "1day", "by": "point"},
        {"type": "table", "filter": FLT, "columns": ["dis", "curVal"]}]}, WHO)["id"]
    srv = make_server(a, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_kpi_rollup.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "DASH": str(did),
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 24, r.stdout
    finally:
        srv.shutdown()
        srv.server_close()
        a.close()
