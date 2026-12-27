"""#412: "Zone comfort 4140.2 %". One decision says whether figures may be added up (kpi_rollup.decide, by
calcs.may_sum) and every surface asks it; a KPI declares how it rolls up; a percentage is never shown outside 0 to
100; a roll-up says how many members it covers; a roll-up nobody declared is flagged in one wording; a figure that
is blanked is never read as zero or good.

The fixture: five zones over two sites, each with a figure every hour for four days. s1: z1 90, z2 80, z3 silent in
the range (it reported before it). s2: z4 100, z5 60."""

from __future__ import annotations

import json
import random
from datetime import timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_kpis as K
from test_single_kpis import D0, RNG, WHO, U, _point, _rec, by_site, get, kpi_calc, run

from baler.single import calcs, dashboards, kpi_rollup, kpis
from baler.single import history as hist

app = K.app  # the fixture: four sites, four days

ZONES = {"z1": ("s1", 90.0), "z2": ("s1", 80.0), "z3": ("s1", None), "z4": ("s2", 100.0), "z5": ("s2", 60.0)}
COMFORT = {"name": "Zone comfort", "shape": "kpi", "targets": "zone and equip", "inputs": {"c": "comfort and sensor"},
           "expr": "c", "fold": "mean", "unit": "%"}


def zones(app, values=None, unit="%"):
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for z, (s, _v) in ZONES.items() for r in (
        _rec(z, equip=True, zone=True, siteRef="@" + s), _point(f"{z}.c", z, s, unit, "comfort", "sensor"))], "site")
    rows = []
    for z, (_s, v) in ZONES.items():
        v = (values or {}).get(z, v)
        for h in range(-72, 0) if v is None else range(96):  # z3: the three days before the range only
            rows.append((U + f"{z}.c", 70.0 if v is None else v, (D0 + timedelta(hours=h)).astimezone(timezone.utc), unit))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


def stored(app, cid, change):
    """Rewrite the calc's stored definition's kpi settings, as an install from before #412 holds them."""
    with app.pool.connection() as conn, conn.transaction():
        for v, d in conn.execute("SELECT version, definition FROM calc_versions WHERE calc_id = ?", (cid,)).fetchall():
            d = json.loads(d)
            d["kpi"] = change(d["kpi"])
            conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ? AND version = ?", (json.dumps(d), cid, v))


def as_saved_before(app, cid, **kpi):
    """A summed KPI, nothing declared: what a KPI calc saved with no roll-up was."""
    stored(app, cid, lambda _k: {"rollup": "sum", "better": "lower", **kpi})


def undeclared(app, cid):
    """The same roll-up, without the mark that someone declared it."""
    stored(app, cid, lambda k: {x: v for x, v in k.items() if x != "declared"})


def comfort(app, values=None, **kw):
    zones(app, values)
    cid = calcs.save(app, {**COMFORT, **kw}, WHO)["id"]
    if "kpi" not in kw:
        as_saved_before(app, cid)
    run(app)
    return cid


def tile_of(app, name, **t):
    d = dashboards.save(app, {"name": f"D {name} {sorted(t.items())}", "range": RNG, "tiles": [{"type": "kpi", "name": name, **t}]}, WHO)
    v = dashboards.view(app, d)
    return v["tiles"][0]["data"], v


# ------------------------------------------------------------------ the reproduction

def test_a_percentage_kpi_saved_as_a_sum_is_never_shown_above_100(app):
    """Before the fix: s1 (90 + 80) x 4 days = 680 %, s2 640 %, the portfolio 1,320 %."""
    comfort(app)
    k = get(app, "Zone comfort")
    assert {s: r["value"] for s, r in by_site(k).items()} == {"s1": 85, "s2": 80}
    assert k["portfolio"]["value"] == 82.5
    assert k["rollup"] == "mean"


def test_a_dashboard_tile_that_sums_a_percentage_averages_it_and_says_so(app):
    """Before the fix the tile's own "sum" over days and sites: 1,320 %."""
    comfort(app)
    tile, v = tile_of(app, "Zone comfort", fold="sum", rollup="sum")  # said outright: a tile no longer defaults to sum (#412 review, M1)
    assert tile["total"] == 82.5 and tile["rollup"] == "mean"
    assert sorted(r["value"] for r in tile["rows"]) == [80, 85]
    assert "That setting is not used: a sum of its figures would be wrong" in tile["rollup_note"]
    assert tile["rollup_note"].count("can't be added up") == 1
    assert tile["rollup_text"] == "Average of the daily figures over the 4 days shown, averaged across 2 sites."
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert "That setting is not used" in rep
        assert "averaged across 2 sites" in rep  # the reason is on the export


# ------------------------------------------------------------------ one decision, every surface

def script_points(app, name, unit, values):
    """KPI points a script wrote, with no calc: one a site, a figure a day."""
    from baler.haystack_import import import_records

    recs = []
    for s in values:
        r = _rec(f"{s}.script", point=True, his=True, kpi=True, kind="Number", unit=unit, siteRef="@" + s, tz="New_York")
        recs.append({**r, "dis": name})
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + f"{s}.script", v, (D0 + timedelta(days=d)).astimezone(timezone.utc), unit)
                                       for s, v in values.items() for d in range(4)])


MEAN, SUM = ({"s1": 85, "s2": 80}, 82.5), ({"s1": 680, "s2": 640}, 1320)
# (the case, unit, the roll-up as stored (None: no calc), how it is made, the figures every surface must show)
CASES = [
    ("% saved as sum", "%", "sum", {}, MEAN),
    ("% undeclared", "%", "mean", {"save": None}, MEAN),  # a save with no roll-up stores the decision's: mean
    ("% declared mean", "%", "mean", {"save": {"rollup": "mean"}}, MEAN),
    ("kWh saved as sum", "kWh", "sum", {}, SUM),
    ("absolute temperature", "°F", "sum", {}, MEAN),
    ("kW, refused a sum and not a %", "kW", "sum", {}, MEAN),
    ("% with bounded false", "%", "sum", {"kpi": {"bounded": False}, "values": {"z1": 190.0, "z2": 180.0, "z4": 200.0, "z5": 160.0}},
     ({"s1": 185, "s2": 180}, 182.5)),
    ("a script's points, no calc", "%", "sum", {"script": {"s1": 85.0, "s2": 80.0}}, MEAN),
]


@pytest.mark.parametrize(("unit", "rollup", "how", "figures"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_every_surface_asks_the_one_decision_and_shows_the_same_figure(app, unit, rollup, how, figures):
    """The surfaces: calcs.parse's default; the KPI's site table, portfolio and GET /kpis (kpis.kpi, kpis.every); the
    dashboard KPI tile and chart tile (their program is given the decision as data); the text and HTML reports."""
    name = "The KPI"
    if "script" in how:
        script_points(app, name, unit, how["script"])
    else:
        zones(app, how.get("values"), unit)
        d = {**COMFORT, "name": name, "unit": unit, **({"kpi": how["save"]} if how.get("save") else {})}
        cid = calcs.save(app, d, WHO)["id"]
        if "save" not in how:
            as_saved_before(app, cid, **how.get("kpi", {}))
        run(app)
    want, why = kpi_rollup.decide(rollup, unit)
    assert (want, bool(why)) == ("sum" if figures is SUM else "mean", rollup == "sum" and figures is not SUM)
    if "save" in how:  # what a save with no roll-up stores is the decision's too
        assert calcs.parse({**COMFORT, "unit": unit})["kpi"]["rollup"] == kpi_rollup.decide(None, unit)[0]
    sites, port = figures
    # the site table and the portfolio
    k = get(app, name, normalise="none")
    assert k["rollup"] == want
    assert {s: r["value"] for s, r in by_site(k).items()} == sites and k["portfolio"]["value"] == port
    assert bool(why) == ("can't be added up" in (k["rollup_note"] or ""))
    # GET /kpis: the Energy page's table
    e = next(x for x in kpis.every(app, RNG, normalise="none")["kpis"] if x["kpi"] == name)
    assert (e["rollup"], e["portfolio"]["value"], e["rollup_note"]) == (want, port, k["rollup_note"])
    assert {K.short(m["site"]): m["value"] for m in e["site_marks"]} == sites
    # a dashboard tile asked to add up, over days and across sites: the decision on the sum it asks for
    asked, twhy = kpi_rollup.decide("sum", unit)
    assert asked == want  # here the KPI and the tile end on the same roll-up, so their figures must be equal
    tile, v = tile_of(app, name, fold="sum", rollup="sum")
    assert tile["rollup"] == asked and tile["total"] == port
    assert {K.short(r["site"]): r["value"] for r in tile["rows"]} == sites
    assert bool(twhy) == bool(tile["rollup_note"])
    assert ("averaged" if twhy else "added up") in tile["rollup_text"]
    # a chart tile folding by sum
    c = dashboards.save(app, {"name": "C", "range": RNG, "tiles": [
        {"type": "chart", "filter": "kpi and point and dis==" + json.dumps(name), "fold": "sum"}]}, WHO)
    chart = dashboards.view(app, c)["tiles"][0]["data"]
    assert chart["fold"] == asked and bool(chart.get("rollup_note")) == bool(twhy)
    # the reports print the tile's figure and its reason
    import html

    for rep, said in ((dashboards.render_text(v), "can't be added up"), (dashboards.render_html(v), html.escape("can't be added up"))):
        assert dashboards._fmt(float(port)) in rep
        assert bool(twhy) == (said in rep)


def test_nothing_but_the_decision_and_the_save_check_asks_may_sum():
    """grep: every caller of calcs.may_sum and not_added outside calcs itself is kpi_rollup.decide."""
    import pathlib
    import re

    src = pathlib.Path(kpis.__file__).parent
    callers = {p.name for p in src.glob("*.py") if p.name != "calcs.py"
               and re.search(r"\b(may_sum|may_sum_across|not_added)\(", p.read_text())}
    assert callers == {"kpi_rollup.py"}


# ------------------------------------------------------------------ non-% figures are what they were

def test_kwh_peak_kw_eui_and_kwh_per_cdd_keep_their_figures_exactly(app):
    """Each worked by hand from the fixture (test_single_kpis): declared, and as an install from before holds it."""
    from baler import haystack_api as ha
    from baler.single import weather

    s1 = app.backend.read_filter('site and dis=="S1"', 1)[0]["id"].id
    temp, _ = weather._ensure_station(app, ha.ref_to_uri(s1), "S1")
    rows = [(temp, mean, (D0 + timedelta(days=day, hours=h)).astimezone(timezone.utc), "°F")
            for day, mean in enumerate([75.0, 85.0, 95.0, 70.0]) for h in range(24)]  # CDD 10, 20, (30), 5
    rows += [(U + f"{s}.kw", 9.0 if (s, h) == ("s1", 30) else kw, (D0 + timedelta(hours=h)).astimezone(timezone.utc), "kW")
             for s, kw in (("s1", 5.0), ("s2", 3.0)) for h in range(96)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    defs = {
        "kWh": (kpi_calc("A kWh"), {"s1": 216, "s2": 120, "s3": 240}, 576),
        "kW peak": ({**kpi_calc("A peak", "worst"), "inputs": {"e": "elec and power"}, "fold": "max", "unit": "kW"},
                    {"s1": 9, "s2": 3}, 9),
        "EUI": (kpi_calc("A EUI", kpi={"normalise": ["area"], "area_unit": "ft²"}), {"s1": 0.0216, "s2": 0.012, "s3": None}, 0.0168),
        "kWh/CDD": (kpi_calc("A CDD", kpi={"normalise": ["cdd"]}), {"s1": round(216 / 35, 6), "s2": None, "s3": None},
                    round(216 / 35, 6)),
    }
    ids = {n: calcs.save(app, d, WHO)["id"] for n, (d, _s, _p) in defs.items()}
    run(app)

    def figures(n):
        k = get(app, defs[n][0]["name"], units_arg="IP")
        return ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"],
                {s: r["rate"] for s, r in by_site(k).items()}, k["portfolio"]["rate"], k["rollup"]), k["rollup_note"]

    for n, (d, sites, port) in defs.items():
        declared, note = figures(n)
        assert declared[:2] == (sites, port) and note is None, n
        undeclared(app, ids[n])
        before, note = figures(n)
        assert before == declared, n  # value, rate and roll-up, site by site and in all
        assert "No roll-up was chosen for this KPI" in note and declared[4] == d["kpi"]["rollup"]


# ------------------------------------------------------------------ partial membership, and the words

def test_a_roll_up_says_how_many_members_it_covers(app):
    comfort(app)
    k = get(app, "Zone comfort")
    s1 = by_site(k)["s1"]
    assert (s1["members"], s1["members_counted"]) == (3, 2)
    assert s1["rollup_text"] == "Average across 2 of 3 zones each day, averaged over 4 days."
    assert [x["reason"] for x in s1["not_counted"]] == ["no figure in this range"]
    assert s1["data_status"] == "uncertain" and "1 of 3 zones not counted: no figure in this range" in s1["data_says"]
    assert by_site(k)["s2"]["rollup_text"] == "Average across 2 zones each day, averaged over 4 days."
    assert k["portfolio"]["rollup_text"] == ("Average across 2 sites. Each site's figure is the average across 4 of 5 "
                                             "zones each day, averaged over the days.")
    every = next(x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == "Zone comfort")
    assert every["portfolio"]["rollup_text"] == k["portfolio"]["rollup_text"]
    # why the site went from good to uncertain is on the tile and on its reports
    tile, v = tile_of(app, "Zone comfort", fold="mean", rollup="mean")
    assert next(r for r in tile["rows"] if r["dis"] == "S1")["data_status"] == "uncertain"
    for rep in (dashboards.render_text(v), dashboards.render_html(v)):
        assert "S1: uncertain: 1 of 3 zones not counted: no figure in this range" in rep


@pytest.mark.parametrize(("kpi", "says"), [
    ({"rollup": "max"}, "Highest of 2 sites. Each site's figure is the highest of 4 of 5 zones each day, then the highest day."),
    ({"rollup": "worst", "better": "higher"}, "Worst (lowest) of 2 sites."),
    ({"rollup": "none"}, "This KPI is not rolled up, so there is no site or portfolio figure; see each zone."),
])
def test_the_words_are_made_from_the_declared_roll_up(app, kpi, says):
    comfort(app, kpi=kpi)
    assert get(app, "Zone comfort")["portfolio"]["rollup_text"].startswith(says)


def test_min_max_and_none_roll_up_as_they_say(app):
    comfort(app, kpi={"rollup": "min"})
    k = get(app, "Zone comfort")
    assert ({s: r["value"] for s, r in by_site(k).items()}, k["portfolio"]["value"]) == ({"s1": 80, "s2": 60}, 60)
    calcs.save(app, {**COMFORT, "name": "Each zone", "kpi": {"rollup": "none"}}, WHO)
    run(app)
    k = get(app, "Each zone")
    assert k["portfolio"]["value"] is None and by_site(k)["s2"]["value"] is None
    assert by_site(k)["s2"]["not_shown"] == "This KPI is not rolled up, so there is no site or portfolio figure; see each zone."
    assert by_site(k)["s2"]["data_status"] == "failed"  # a blank is never "good" (#412 review, M3)


def test_weighted_by_another_kpi_is_the_ratio_of_totals(app):
    """Occupied hours a day: z1 2, z2 6, z4 1, z5 9 (z3 none). s1 (90 x 2 + 80 x 6) / 8 = 82.5; s2 (100 + 60 x 9) / 10 =
    64; the portfolio (82.5 x 8 + 64 x 10) / 18 = 72.222: in-band hours over occupied hours, not the mean of means."""
    from baler.haystack_import import import_records

    hours = {"z1": 2.0, "z2": 6.0, "z4": 1.0, "z5": 9.0}
    zones(app)
    import_records(app.store, [oh.from_hayson(_point(f"{z}.h", z, ZONES[z][0], "h", "occupied", "sensor")) for z in hours], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + f"{z}.h", v, (D0 + timedelta(hours=h)).astimezone(timezone.utc), "h")
                                       for z, v in hours.items() for h in range(96)])
    calcs.save(app, {**COMFORT, "name": "Occupied hours", "inputs": {"c": "occupied and sensor"}, "unit": "h",
                     "kpi": {"rollup": "mean"}}, WHO)
    calcs.save(app, {**COMFORT, "kpi": {"rollup": "ratio", "weight": "kpi:Occupied hours"}}, WHO)
    run(app)
    k = get(app, "Zone comfort")
    assert {s: r["value"] for s, r in by_site(k).items()} == {"s1": 82.5, "s2": 64}
    assert k["portfolio"]["value"] == pytest.approx(72.222222, abs=1e-5)
    assert "Ratio of totals across 2 sites: each one's figure weighted by its Occupied hours" in k["portfolio"]["rollup_text"]


# ------------------------------------------------------------------ bounded: a blanked figure, and who reads it

class _Area:
    unit = "ft²"

    def __init__(self, val):
        self.val = val


def test_a_percentage_outside_0_to_100_is_blanked_with_why_and_never_read_as_zero_or_good(app):
    """z1 150 %, z2 50 %: their mean is 100, in range and wrong. Every reader of the site's figure: the site row, the
    rank, the goal, the comparison with the past, the portfolio, GET /kpis, the tile, its total and the reports."""
    comfort(app, {"z1": 150.0, "z2": 50.0}, kpi={"rollup": "mean", "better": "higher", "goal": {"value": 70, "band": 5}})
    k = get(app, "Zone comfort", compare="last_year")
    s1, s2 = by_site(k)["s1"], by_site(k)["s2"]
    # the row: no figure, and the reason says why and how to opt out
    assert s1["value"] is None and s1["rate"] is None and s1["rank"] is None
    assert s1["not_trusted"].startswith("not trusted: Z1 on 2026-06-01 is above 100 %, which this percentage cannot be, "
                                        "so no figure is shown.")
    assert "a percent of a baseline" in s1["not_shown"] and "set its Bounded to no" in s1["not_shown"]
    assert "150" not in s1["not_shown"]  # the figure that can't be trusted is never named as a number
    assert s1["data_status"] == "failed" and s1["data_says"] == s1["not_trusted"]
    # the goal: not judged, on no figure
    assert (s1["status"], s1["goal_result"], s1["goal"]["judged"]) == (None, None, None)
    assert s1["goal_says"] == "not judged: there is no trustworthy figure"
    assert s1["past"]["change_pct"] is None and s1["past"]["better"] is None
    # the portfolio covers the one site it can trust, says so, and isn't judged over a failed site
    p = k["portfolio"]
    assert (s2["value"], s2["status"], s2["rank"]) == (80, "within", 1)
    assert (p["value"], p["sites"], p["status"]) == (80, 1, None) and p["marks"] == {"not judged": 1, "within": 1}
    assert p["rollup_text"].startswith("Average across 1 of 2 sites.")
    assert [x["reason"] for x in p["left_out"]] == [s1["not_trusted"]]
    assert "1 of 2 sites not computed (1 failed)" in p["says"]
    # GET /kpis
    e = next(x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == "Zone comfort")
    m = next(x for x in e["site_marks"] if x["dis"] == "S1")
    assert (m["value"], m["data_status"], m["goal_result"]) == (None, "failed", None) and e["portfolio"]["value"] == 80
    # the tile: the site's figure (mean of 150 and 50: 100) is blanked too, under every fold the tile can be set
    # to (each is made from the page's daily figures, and the page has none for S1), and left out of the total
    own = "Average of the daily figures over the 4 days shown"
    for t, lead in (({"fold": "last", "rollup": "mean"}, "Each site's latest day"), ({"fold": "sum", "rollup": "sum"}, own),
                    ({"fold": "mean", "rollup": "mean"}, own), ({"fold": "max", "rollup": "mean"},
                                                               "Each site's highest day over the 4 days shown"),
                    ({"fold": "min", "rollup": "mean"}, "Each site's lowest day over the 4 days shown"), ({}, own)):
        tile, v = tile_of(app, "Zone comfort", **t)
        row = next(r for r in tile["rows"] if r["dis"] == "S1")
        assert (row["value"], row["not_trusted"], row["status"], row.get("goal_result")) == (None, s1["not_trusted"], None, None)
        assert (tile["total"], tile["counted"]) == (80, 1) and tile["not_trusted"] == [s1["not_trusted"]], (t, tile)
        # the tile counts its sites as the portfolio line does (#412 review of 4e0eeb9): never "across 1 site"
        assert tile["rollup_words"] == "averaged across 1 of 2 sites", tile["rollup_words"]
        assert tile["rollup_text"] == f"{lead}, averaged across 1 of 2 sites.", (t, tile["rollup_text"])
        assert "data failed at some sites" in " ".join(dashboards.provisional(v))
        text, page = dashboards.render_text(v), dashboards.render_html(v)
        assert "S1: – NOT TRUSTED" in text and f"NOT TRUSTED: {s1['not_trusted']}" in text and "\n80.00 %" in text
        assert "not trusted: Z1 on 2026-06-01 is above 100 %" in page and "NOT TRUSTED" in page


def test_a_percentage_that_may_pass_100_says_so_and_is_shown(app):
    comfort(app, {"z1": 150.0, "z2": 50.0}, kpi={"rollup": "mean", "bounded": False})
    k = get(app, "Zone comfort")
    assert by_site(k)["s1"]["value"] == 100 and "not_trusted" not in by_site(k)["s1"]
    assert tile_of(app, "Zone comfort", fold="last", rollup="mean")[0]["total"] == 90


def test_a_tile_whose_kpi_cant_be_read_still_never_shows_a_percentage_above_100(app):
    """Two calcs of one name that roll up differently: no KPI to ask, so the tile's own figures are checked."""
    comfort(app, {"z1": 150.0, "z2": 130.0})
    calcs.save(app, {**COMFORT, "targets": 'zone and equip and dis=="Z1"', "kpi": {"rollup": "max"}}, WHO)
    run(app)
    tile, v = tile_of(app, "Zone comfort", fold="last")
    row = next(r for r in tile["rows"] if r["dis"] == "S1")
    assert row["value"] is None and row["not_trusted"].startswith("not trusted: S1 is above 100 %")
    assert tile["total"] is None and tile["not_trusted"][0].startswith("not trusted: the total is above 100 %")
    assert "combine their figures differently" in tile["marks_error"] and "fold up" not in tile["marks_error"]
    text = dashboards.render_text(v)
    assert text.splitlines()[text.splitlines().index("== Zone comfort") + 1] == "– %" and "NOT TRUSTED: not trusted: S1 is" in text


@pytest.mark.parametrize("rollup", [r for r in kpi_rollup.ROLLUPS if r not in ("sum", "none")])
def test_a_percentage_stays_within_0_and_100_at_every_level_whatever_the_members(rollup):
    """Property: random member values in 0..100, random counts of members, days and sites; equip to site, day to
    period, site to portfolio. The roll-up a percentage is given (resolve) is never a sum."""
    rnd = random.Random(412)
    view = kpis._View([], "%", "ft²", kpis.PER_SITE)
    for _ in range(300):
        better = rnd.choice(["lower", "higher"])
        d = kpi_rollup.resolve({"unit": "%", "kpi": {"rollup": rollup, "better": better, "weight": "kpi:Hours",
                                                     "declared": True}}, "%")
        how = d["kpi"]["rollup"]
        sites, recs = [], {}
        for s in range(rnd.randint(1, 12)):
            days, wts = [], []
            for _d in range(rnd.randint(1, 40)):
                vals = [rnd.choice([0.0, 100.0, rnd.uniform(0, 100)]) for _m in range(rnd.randint(1, 30))]
                ws = [rnd.uniform(0.01, 24) for _v in vals]
                if kpi_rollup.OVER_TIME[how] == "weighted":
                    days.append(kpi_rollup.pooled(list(zip(vals, ws))))
                    wts.append(sum(ws))
                else:
                    days.append(kpis._fold(vals, kpis._across(how), better))
            v = kpi_rollup.pooled(list(zip(days, wts))) if wts else kpis._fold(days, kpi_rollup.OVER_TIME[how], better)
            assert not kpi_rollup.outside(v), (how, "site", v)
            recs[f"s{s}"] = {"area": _Area(rnd.uniform(100, 1e6))}
            sites.append({"site": f"s{s}", "dis": f"S{s}", "value": v, "rate": v, "weight": sum(wts)})
        val, rate, _left = kpis._fold_sites(sites, how, better, view, recs)
        assert val is None or not kpi_rollup.outside(val), (how, "portfolio", val)
        assert rate is None or not kpi_rollup.outside(rate)


def test_a_sum_is_never_what_a_percentage_is_given_and_a_value_out_of_range_is_caught():
    for was in (None, "sum"):
        d = kpi_rollup.resolve({"unit": "%", "kpi": {"rollup": was} if was else {}}, "%")
        assert d["kpi"]["rollup"] == "mean" and "can't be added up" in d["kpi"]["rollup_note"]
    assert kpi_rollup.outside(4140.2) and kpi_rollup.outside(-0.1) and not kpi_rollup.outside(100.004)
    for bounded in ({}, {"bounded": False}):  # a % that may pass 100 is still never added up
        with pytest.raises(calcs.CalcError, match="rollup sum adds %"):
            calcs.parse({**COMFORT, "kpi": {"rollup": "sum", **bounded}})
    with pytest.raises(calcs.CalcError, match="weighted needs weight"):
        calcs.parse({**COMFORT, "kpi": {"rollup": "weighted"}})
    with pytest.raises(calcs.CalcError, match="only a KPI in % is bounded"):
        calcs.parse({**COMFORT, "unit": "kW", "kpi": {"rollup": "mean", "bounded": True}})


# ------------------------------------------------------------------ a roll-up nobody declared: one wording

def test_a_roll_up_nobody_declared_is_flagged_in_one_wording_until_the_calc_is_saved_with_one(app):
    comfort(app)
    k = get(app, "Zone comfort")
    assert k["rollup_note"] == ("% figures can't be added up, so they are averaged over days and sites, not added up as "
                                "the calc says. If that is wrong, save the calc with the roll-up you mean.")
    every = next(x for x in kpis.every(app, RNG)["kpis"] if x["kpi"] == "Zone comfort")
    assert every["rollup_note"] == k["rollup_note"]
    # the one wording: nothing else on the figure says it another way
    assert "rollup_inferred" not in k["portfolio"] and "confirm" not in k["portfolio"]["rollup_text"]
    d = calcs.parse({**COMFORT, "kpi": {"rollup": "mean"}})
    assert d["kpi"]["declared"] is True and "rollup_note" not in kpi_rollup.resolve(d, "%")["kpi"]
    assert "declared" not in calcs.parse(COMFORT)["kpi"] and calcs.parse(COMFORT)["kpi"]["rollup"] == "mean"
    assert "No roll-up was chosen for this KPI, so its figures are averaged." in kpi_rollup.resolve(
        calcs.parse(COMFORT), "%")["kpi"]["rollup_note"]


def test_every_library_kpi_declares_a_roll_up_its_unit_allows():
    from baler.single import calc_library

    got = {}
    for key, t in calc_library.TEMPLATES.items():
        if t["shape"] == "kpi":
            d = calcs.parse(calc_library.definition(key))
            r = kpi_rollup.resolve(d, d["unit"])["kpi"]
            assert d["kpi"]["declared"] is True and "rollup_note" not in r, key
            got[key] = (d["unit"], r["rollup"], tuple(r.get("normalise") or ()))
    assert got == {"meter_kwh": ("kWh", "sum", ()), "meter_peak_kw": ("kW", "worst", ()),
                   "eui": ("kWh", "sum", ("area",)), "kwh_per_cdd": ("kWh", "sum", ("cdd",))}
