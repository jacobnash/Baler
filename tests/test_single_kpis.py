"""Calculations step 5 (todo/calculations-design.md F): KPIs over a period. Each figure is worked by hand from
the hourly kWh the fixture writes: the roll-up folds, the partial-day rule, normalising per area (ft² and m²)
and per degree day, a goal's band, units converted or refused, currencies kept apart, ranking and the past."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_engine, calc_params, calcs, kpis
from baler.single import history as hist

WHO = "admin@example.com"
Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
DAYS = 4
NOW = D0 + timedelta(days=DAYS, minutes=30)  # the four days have ended; the fifth is 30 minutes old
RNG = "2026-06-01..2026-06-04"
# kWh each hour, per site and day; s1's third day has readings for its first 12 hours only (coverage 0.5)
RATES = {"s1": [2, 3, 2, 4], "s2": [1, 1, 1, 2], "s3": [3, 3, 3, 1], "s4": [1, 1, 1, 1]}
SHORT = {("s1", 2): 12}


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        if v is True:
            out[k] = {"_kind": "marker"}
        elif isinstance(v, str) and v.startswith("@"):
            out[k] = {"_kind": "ref", "val": v[1:]}
        else:
            out[k] = v
    return out


def _point(i, equip, site, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@" + site,
                tz="New_York", **dict.fromkeys(markers, True))


RECS = [
    _rec("s1", site=True, tz="New_York", area={"_kind": "number", "val": 10000, "unit": "ft²"}, geoCountry="US"),
    _rec("s2", site=True, tz="New_York", area={"_kind": "number", "val": 929.0304, "unit": "m²"},  # 10,000 ft²
         geoCountry="GB"),
    _rec("s3", site=True, tz="New_York", geoCountry="SE"),                                        # no area
    _rec("s4", site=True, tz="New_York", area={"_kind": "number", "val": 5000, "unit": "ft²"}),
    *[_rec(f"{s}.m", equip=True, meter=True, elec=True, siteRef=f"@{s}") for s in RATES],
    *[_point(f"{s}.kwh", f"{s}.m", s, "kWh", "elec", "energy") for s in RATES],
    _point("s4.t", "s4.m", "s4", "°F", "zone", "air", "temp", "sensor"),
    _point("s1.kw", "s1.m", "s1", "kW", "elec", "power"), _point("s2.kw", "s2.m", "s2", "kW", "elec", "power"),
]
U = "urn:point:haystack/site/"


def kpi_calc(name, rollup="sum", targets='site and not dis=="S4"', **kw):
    k = {"rollup": rollup, "better": "lower", **kw.pop("kpi", {})}
    return {"name": name, "shape": "kpi", "targets": targets, "inputs": {"e": "elec and energy"}, "expr": "e",
            "fold": "sum", "unit": "kWh", **kw, "kpi": k}


def write_history(app, d0=D0):
    rows = []
    for s, rates in RATES.items():
        for day, r in enumerate(rates):
            for h in range(SHORT.get((s, day), 24)):
                t = (d0 + timedelta(days=day, hours=h)).astimezone(timezone.utc)
                rows.append((U + f"{s}.kwh", float(r), t, "kWh"))
                if s == "s4":
                    rows.append((U + "s4.t", 70.0, t, "°F"))
        rows.append((U + f"{s}.kwh", 1.0, (d0 + timedelta(days=DAYS)).astimezone(timezone.utc), "kWh"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


from baler.single import kpis as _kpis

_REAL_DOUBTFUL_ENERGY = getattr(_kpis, "_doubtful_energy", None)


@pytest.fixture(autouse=True)
def _kwh_here_are_hourly_use(monkeypatch):
    """This file's kWh points carry each hour's use, not a cumulative register, so the Energy view's register
    check (energy.summary reads `elec energy` as a register) would call every site here doubtful. The KPI tests run
    without that check (kpis._doubtful_energy); test_the_kpi_page_agrees_with_the_energy_view_on_doubtful_data puts
    it back. (A KPI calc summing a register's readings is trust-fix item (h).)"""
    monkeypatch.setattr(_kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    write_history(a)
    yield a
    a.close()


def run(app):
    calc_engine.tick(app, int(NOW.timestamp() * 1000))


def get(app, name, **kw):
    return kpis.kpi(app, name, RNG, now=NOW.astimezone(timezone.utc), **kw)


def short(site):
    return site.rsplit(":", 1)[-1]


def by_site(k):
    return {short(r["site"]): r for r in k["sites"]}


def test_the_engine_stores_what_the_figures_here_are_worked_from(app):
    c = calcs.save(app, kpi_calc("Daily kWh"), WHO)["id"]
    run(app)
    with app.pool.connection() as conn:
        _t, v = hist.read_arrays(conn, calcs.output_uri(c, "urn:site:haystack:site:s1"))
    assert list(v) == [48.0, 72.0, 24.0, 96.0]


# ------------------------------------------------------------------ roll-ups and the partial rule

# by hand, s1's third day (24 kWh, coverage 0.5) left out: s1 48 + 72 + 96 = 216 over 3 days, s2 24 * 3 + 48 = 120
# over 4, s3 72 * 3 + 24 = 240 over 4; s4 isn't a target
@pytest.mark.parametrize(("rollup", "sites", "port"), [
    ("sum", {"s1": 216, "s2": 120, "s3": 240}, 576),                 # over time and across sites, added
    ("mean", {"s1": 72, "s2": 30, "s3": 60}, 54),                    # days averaged, then sites
    ("area_mean", {"s1": 72, "s2": 30, "s3": 60}, 51),               # s1 and s2 both 10,000 ft²; s3 has no area
    ("worst", {"s1": 96, "s2": 48, "s3": 72}, 96),                   # the worst day (better lower), the worst site
    ("latest", {"s1": 96, "s2": 48, "s3": 24}, 56),                  # the last day, averaged across sites
])
def test_a_kpi_folds_over_time_and_across_sites_by_its_rollup(app, rollup, sites, port):
    calcs.save(app, kpi_calc("K", rollup), WHO)
    run(app)
    k = get(app, "K", normalise="none")
    assert {s: r["value"] for s, r in by_site(k).items()} == sites
    assert k["portfolio"]["value"] == pytest.approx(port, rel=1e-6)  # ft² to m² is the unit file's 0.092903
    if rollup == "area_mean":
        assert [short(x["site"]) for x in k["portfolio"]["left_out"]] == ["s3"]


def test_a_sum_kpis_portfolio_per_day_is_each_sites_per_day_added(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = get(app, "K")
    assert {s: r["rate"] for s, r in by_site(k).items()} == {"s1": 72, "s2": 30, "s3": 60}
    assert k["portfolio"]["rate"] == 162 and k["rate_unit"] == "kWh/day"


@pytest.mark.parametrize(("partial", "value", "excluded", "rate"), [
    ("exclude", 216, 1, 72),       # the 0.5-covered day left out, and counted
    ("include", 240, 0, 60),       # taken as it is: 24
    ("prorate", 264, 0, 66),       # scaled by its coverage: 24 / 0.5 = 48
])
def test_a_partial_day_follows_the_calcs_rule_and_the_answer_says_how_many_were_left_out(app, partial, value, excluded, rate):
    calcs.save(app, kpi_calc("K", quality={"partial": partial}), WHO)
    run(app)
    s1 = by_site(get(app, "K"))["s1"]
    assert (s1["value"], s1["excluded_days"], s1["rate"]) == (value, excluded, rate)
    if partial == "exclude":
        assert s1["excluded"] == {"partial": ["2026-06-03"]} and s1["days_counted"] == 3 and s1["coverage"] == 0.75
    if partial == "prorate":
        assert s1["prorated_days"] == 1


def test_the_day_in_progress_counts_as_excluded_under_exclude(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = kpis.kpi(app, "K", "2026-06-01..2026-06-05", now=NOW.astimezone(timezone.utc))
    s2 = by_site(k)["s2"]
    assert s2["excluded"] == {"in progress": ["2026-06-05"]} and s2["excluded_days"] == 1
    assert k["portfolio"]["excluded_days"] == 4  # s1: its partial day and today; s2 and s3: today


def test_equips_fold_to_their_site_day_by_day(app):
    # one KPI per meter (an equip target): s1's and s2's meters are each their site's only member here, so the
    # site's figure is its meter's; a second calc of the same name on s4's meter adds a site
    calcs.save(app, kpi_calc("Meter kWh", targets="meter and equip"), WHO)
    run(app)
    k = get(app, "Meter kWh", normalise="none")
    assert {s: r["value"] for s, r in by_site(k).items()} == {"s1": 216, "s2": 120, "s3": 240, "s4": 96}
    assert all(r["members"] == 1 for r in k["sites"])


# ------------------------------------------------------------------ normalising and units

def test_per_area_converts_each_sites_area_to_the_display_unit_and_refuses_a_site_without_one(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    ip = get(app, "K", normalise="area", units_arg="IP")
    s = by_site(ip)
    assert s["s1"]["value"] == 0.0216 and s["s2"]["value"] == pytest.approx(0.012) and ip["value_unit"] == "kWh/ft²"
    assert s["s3"]["value"] is None and s["s3"]["not_shown"] == "the site has no area tag"
    assert ip["portfolio"]["value"] == pytest.approx((216 + 120) / 20000, rel=1e-5)  # over the two sites' area
    si = get(app, "K", normalise="area", units_arg="SI")
    assert by_site(si)["s1"]["value"] == pytest.approx(216 / 929.0304, rel=1e-5) and si["value_unit"] == "kWh/m²"
    assert get(app, "K", normalise="area", area_unit="m²")["value_unit"] == "kWh/m²"  # area_unit is honoured


def test_units_by_name_convert_the_numerator(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = get(app, "K", normalise="none", units_arg="MWh")
    assert by_site(k)["s1"]["value"] == 0.216 and k["unit"] == "MWh"
    with pytest.raises(kpis.KpiError, match="doesn't convert to °F"):
        get(app, "K", units_arg="°F")
    with pytest.raises(kpis.KpiError, match="SI, IP or a unit"):
        get(app, "K", units_arg="furlongs")


def test_a_member_whose_unit_doesnt_convert_is_refused_with_the_reason_and_left_out(app):
    calcs.save(app, kpi_calc("K"), WHO)
    calcs.save(app, {"name": "K", "shape": "kpi", "targets": 'site and dis=="S4"', "inputs": {"t": "zone and temp"},
                     "expr": "t - t.shift(1)", "fold": "sum", "unit": "Δ°F", "kpi": {"rollup": "sum", "better": "lower"}}, WHO)
    # (a change in temperature, Δ°F, adds; °F itself is refused at save, test_single_calcui)
    run(app)
    k = get(app, "K", normalise="none")
    s4 = by_site(k)["s4"]
    assert s4["value"] is None and "Δ°F doesn't convert to kWh" in s4["refused"][0]["reason"]
    assert k["portfolio"]["value"] == 576  # the other three, as before


def test_currencies_are_listed_each_on_its_own_never_added(app):
    for site, cur in (("S1", "USD"), ("S2", "CAD")):
        calcs.save(app, {"name": "Cost", "shape": "kpi", "targets": f'site and dis=="{site}"',
                         "inputs": {"e": "elec and energy"}, "params": {"price": {"type": "number", "default": 0.5}},
                         "expr": "e * price", "fold": "sum", "unit": cur,
                         "kpi": {"rollup": "sum", "better": "lower"}}, WHO)
    run(app)
    k = get(app, "Cost")
    p = k["portfolio"]
    assert p["value"] is None and set(p["by_currency"]) == {"$", "CAD"}
    assert p["by_currency"]["$"]["value"] == 108 and p["by_currency"]["CAD"]["value"] == 60
    assert "not added together" in p["note"]


def test_per_degree_day_uses_each_sites_weather_over_the_days_counted(app):
    from baler import haystack_api as ha
    from baler.single import weather

    s1 = app.backend.read_filter('site and dis=="S1"', 1)[0]["id"].id
    temp, _ = weather._ensure_station(app, ha.ref_to_uri(s1), "S1")
    rows = []
    for day, mean in enumerate([75.0, 85.0, 95.0, 70.0]):  # CDD (base 65 °F): 10, 20, 30 (s1 doesn't count it), 5
        for h in range(24):
            rows.append((temp, mean, (D0 + timedelta(days=day, hours=h)).astimezone(timezone.utc), "°F"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = get(app, "K", normalise="cdd", units_arg="IP")
    s1 = by_site(k)["s1"]
    # s1 is in the US: 65 °F, its jurisdiction's base; the KPI names none, so each site takes its own
    assert s1["value"] == round(216 / 35, 6) and k["value_unit"] == "kWh/CDD(°F, each site's base)"
    assert k["dd_base"] == "each site's jurisdiction's, in °F"
    assert by_site(k)["s2"]["not_shown"] == "the site has no weather station: no degree days"
    si = by_site(get(app, "K", normalise="cdd", units_arg="SI"))["s1"]  # 65 °F is 18.33 °C: 35 °F·days is 19.44 °C·days
    assert si["value"] == pytest.approx(216 / (35 * 5 / 9), rel=1e-3)
    both = by_site(get(app, "K", normalise="area,cdd", units_arg="IP"))["s1"]
    assert both["value"] == round(216 / 10000 / 35, 6) and both["unit"] == "kWh/ft²/CDD(°F, each site's base)"


def test_degree_days_take_each_sites_jurisdictions_base(app):
    """Review round 2, item 4: a KPI that names no base used 65 °F for every site. Now: s1 (US) 65 °F, s2 (UK)
    15.5 °C, s3 (Sweden) not judged, its method not implemented (not "unknown"), s4 (no country) not judged:
    degree-day base unknown. A KPI that names its base uses it for every site, said in its label."""
    from baler import haystack_api as ha
    from baler.single import weather

    rows = []
    for s in ("s1", "s2", "s3", "s4"):
        sid = app.backend.read_filter(f'site and dis=="{s.upper()}"', 1)[0]["id"].id
        temp, _ = weather._ensure_station(app, ha.ref_to_uri(sid), s.upper())
        for day in range(4):
            for h in range(24):
                rows.append((temp, 20.0, (D0 + timedelta(days=day, hours=h)).astimezone(timezone.utc), "°C"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    calcs.save(app, kpi_calc("K", targets="site"), WHO)
    calcs.save(app, kpi_calc("K65", targets="site", kpi={"dd_base": {"value": 65, "unit": "°F"}}), WHO)
    run(app)
    k = by_site(get(app, "K", normalise="cdd", units_arg="SI"))
    days = 4
    assert k["s2"]["value"] == pytest.approx(sum(RATES["s2"]) * 24 / (days * 4.5), rel=1e-3)  # 20 - 15.5 °C a day
    assert k["s1"]["value"] == pytest.approx(sum(RATES["s1"][i] * 24 for i in (0, 1, 3)) / (3 * (20 - 18.33)), rel=1e-2)
    assert k["s3"]["not_shown"] == "not judged: " + weather.DD_METHOD_PENDING["SE"]["why"]
    assert k["s4"]["not_shown"] == "not judged: " + weather.UNKNOWN_BASE
    named = get(app, "K65", normalise="cdd", units_arg="SI")
    assert named["value_unit"] == "kWh/CDD18.33°C" and by_site(named)["s4"]["value"] is not None


def test_degree_days_only_normalise_a_summed_kpi_and_operating_hours_are_refused_not_invented(app):
    calcs.save(app, kpi_calc("Mean", "mean"), WHO)
    run(app)
    with pytest.raises(kpis.KpiError, match="isn't normalised per degree day"):
        get(app, "Mean", normalise="hdd")
    with pytest.raises(kpis.KpiError, match="no site holds its operating hours"):
        get(app, "Mean", normalise="hour")


def test_a_parameter_normalises_per_site_with_its_override(app):
    c = calcs.save(app, kpi_calc("K", params={"beds": {"type": "number", "unit": "", "default": 10}}), WHO)["id"]
    calc_params.set_override(app, c, "beds", "site", "s2", 20, WHO)
    run(app)
    k = by_site(get(app, "K", normalise="param:beds"))
    assert (k["s1"]["value"], k["s2"]["value"]) == (21.6, 6.0) and k["s1"]["unit"] == "kWh/beds"


def test_the_display_system_is_a_setting(app):
    from baler.single import site_settings

    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    assert get(app, "K", normalise="area")["value_unit"] == "kWh/ft²"
    site_settings.put(app, {"display_units": "SI"}, WHO)
    assert get(app, "K", normalise="area")["value_unit"] == "kWh/m²"
    with pytest.raises(site_settings.SettingError, match="SI or IP"):
        site_settings.put(app, {"display_units": "metric"}, WHO)


# ------------------------------------------------------------------ goals

def test_a_goal_with_a_band_marks_each_site_within_near_or_outside(app):
    # per day (a summed KPI): s2 30 kWh a day is within a goal of 40; s3 60 within 40 + 25: near; s1 72: outside
    calcs.save(app, kpi_calc("K", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    run(app)
    k = get(app, "K")
    assert {s: r["status"] for s, r in by_site(k).items()} == {"s1": "outside", "s2": "within", "s3": "near"}
    assert by_site(k)["s1"]["goal"]["basis"] == "per day" and k["goal_unit"] == "kWh/day"
    assert k["portfolio"]["marks"] == {"outside": 1, "within": 1, "near": 1}


def test_better_higher_mirrors_the_band():
    assert [kpis.mark(v, 50, 10, "higher") for v in (55, 50, 45, 39)] == ["within", "within", "near", "outside"]
    assert [kpis.mark(v, 50, 10, "lower") for v in (45, 50, 55, 61)] == ["within", "within", "near", "outside"]


def test_a_sites_goal_is_overridden_as_a_parameter_and_that_recomputes_nothing(app):
    c = calcs.save(app, kpi_calc("K", kpi={"goal": {"value": 40, "band": 25}}), WHO)["id"]
    run(app)
    got = calc_params.set_override(app, c, "goal", "site", "s1", 80, WHO)
    assert "nothing is recomputed" in got["note"]
    # no override reaches the stored span's hash: nothing is recomputed
    assert not any(calc_params.values(app, c, calcs.get(app, c)["definition"]).values())
    k = get(app, "K")
    assert by_site(k)["s1"]["status"] == "within" and by_site(k)["s1"]["goal"]["value"] == 80
    assert k["portfolio"]["status_reason"].startswith("per-site goal")  # a total isn't marked (review 5)


def test_a_goal_is_judged_in_the_kpis_own_view_whatever_is_displayed(app):
    # the goal is per ft² a day; shown per m², the mark stays and the goal is converted to the view
    calcs.save(app, kpi_calc("K", kpi={"normalise": ["area"], "goal": {"value": 0.005, "band": 0.001}}), WHO)
    run(app)
    k = get(app, "K", units_arg="SI")
    s2 = by_site(k)["s2"]  # 30 kWh a day / 10,000 ft² = 0.003: within
    assert s2["status"] == "within" and k["goal_unit"] == "kWh/ft²/day"
    assert s2["goal"]["shown"]["value"] == pytest.approx(0.005 / 0.09290304, rel=1e-5)
    assert s2["goal"]["shown"]["unit"] == "kWh/m²/day"
    raw = get(app, "K", normalise="none")  # not per area: still judged per area; the goal isn't shown in kWh
    assert by_site(raw)["s2"]["status"] == "within" and "shown" not in by_site(raw)["s2"]["goal"]


def test_a_goal_and_a_normaliser_are_checked_when_the_calc_is_saved(app):
    with pytest.raises(calcs.CalcError, match="goal is"):
        calcs.save(app, kpi_calc("K", kpi={"goal": {"value": "high"}}), WHO)
    with pytest.raises(calcs.CalcError, match="hdd or cdd, not both"):
        calcs.save(app, kpi_calc("K", kpi={"normalise": ["hdd", "cdd"]}), WHO)
    with pytest.raises(calcs.CalcError, match="area_unit"):
        calcs.save(app, kpi_calc("K", kpi={"area_unit": "kWh"}), WHO)


# ------------------------------------------------------------------ ranking and the past

def test_sites_are_ranked_best_first_with_coverage(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = get(app, "K")
    assert [(short(r["site"]), r["rank"], r["coverage"]) for r in k["sites"]] == [("s2", 1, 1.0), ("s3", 2, 1.0), ("s1", 3, 0.75)]
    per_area = get(app, "K", normalise="area")
    assert [(short(r["site"]), r["rank"]) for r in per_area["sites"]] == [("s2", 1), ("s1", 2), ("s3", None)]


def test_each_site_against_its_own_past(app):
    # the same four days a year before, at half the rate: each site's per-day figure doubled (+100 %, worse)
    rows = []
    for s, rates in RATES.items():
        for day, r in enumerate(rates):
            for h in range(24):
                t = (D0 - timedelta(days=365) + timedelta(days=day, hours=h)).astimezone(timezone.utc)
                rows.append((U + f"{s}.kwh", r / 2, t, "kWh"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    k = get(app, "K", compare="last_year")
    s2 = by_site(k)["s2"]["past"]
    assert (s2["first"], s2["last"], s2["rate"], s2["change_pct"], s2["better"]) == ("2025-06-01", "2025-06-04", 15, 100, False)
    t12 = by_site(get(app, "K", compare="trailing12"))["s2"]["past"]
    assert (t12["first"], t12["last"]) == ("2025-06-01", "2026-05-31")
    with pytest.raises(kpis.KpiError, match="compare is"):
        get(app, "K", compare="yesterday")


# ------------------------------------------------------------------ the coincident portfolio peak

def test_the_coincident_peak_is_the_highest_sum_of_the_sites_demand_at_one_instant(app):
    # every 15 minutes on 2 June, 10 kW at each site, but s1 50 kW in 14:00-14:15 and s2 40 kW in 15:00-15:15 (a
    # reading closes the interval before it): together 60 kW in the quarter hour ending 14:15, not the 90 kW of their
    # own peaks added
    from baler.single import energy

    day = D0 + timedelta(days=1)
    rows = []
    for k in range(1, 97):
        t = day + timedelta(minutes=15 * k)
        rows.append((U + "s1.kw", 50.0 if (t.hour, t.minute) == (14, 15) else 10.0, t.astimezone(timezone.utc), "kW"))
        rows.append((U + "s2.kw", 40.0 if (t.hour, t.minute) == (15, 15) else 10.0, t.astimezone(timezone.utc), "kW"))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    ids = [str(r["id"].id) for r in app.backend.read_filter("site", None) if str(r["dis"]) in ("S1", "S2")]
    p = energy.coincident(app, "2026-06-02", ids)
    assert (p["peak_kw"], p["at"], p["sites"], p["site_peaks_sum_kw"]) == (60.0, "2026-06-02T14:15:00-04:00", 2, 90.0)


# ------------------------------------------------------------------ GET /kpis

@pytest.fixture
def server(app):
    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    calcs.save(app, kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    run(app)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "viewer@example.com", "password": "correct-horse-9"}).json()["token"]
    yield requests, base, {"Authorization": f"Bearer {tok}"}
    srv.shutdown()


def test_a_viewer_reads_the_kpis_and_one_kpi_ranked(server):
    requests, base, hdr = server
    r = requests.get(base + "/kpis", params={"range": RNG}, headers=hdr)
    assert r.status_code == 200
    [k] = r.json()["kpis"]
    assert k["kpi"] == "Daily kWh" and k["sites"] == 3 and k["portfolio"]["marks"] == {"outside": 1, "within": 1, "near": 1}
    r = requests.get(base + "/kpis", params={"kpi": "Daily kWh", "range": RNG, "normalise": "area", "units": "SI",
                                             "area_unit": "ft²"}, headers=hdr)
    assert r.status_code == 200
    got = r.json()
    assert got["value_unit"] == "kWh/ft²" and got["units"] == "SI"  # area_unit wins over the system's m²
    assert [x["dis"] for x in got["sites"]] == ["S2", "S1", "S3"] and "expr" not in json.dumps(got)
    assert requests.get(base + "/kpis", params={"range": RNG}).status_code == 401


@pytest.mark.parametrize(("params", "says"), [
    ({"range": "someday"}, ""),
    ({"kpi": "Daily kWh", "normalise": "hour"}, "operating hours"),
    ({"kpi": "Daily kWh", "normalise": "volume"}, "isn't one of area, hdd, cdd"),
    ({"kpi": "Daily kWh", "normalise": "hdd,cdd"}, "not both"),
    ({"kpi": "Daily kWh", "normalise": "param:nope"}, "no number parameter 'nope'"),
    ({"kpi": "Daily kWh", "units": "°F"}, "doesn't convert"),
    ({"kpi": "Daily kWh", "units": "parsecs"}, "SI, IP or a unit"),
    ({"area_unit": "kWh"}, "area_unit is a unit of area"),
    ({"kpi": "Daily kWh", "compare": "lastWeek"}, "compare is"),
    ({"compare": "last_year"}, "for one KPI"),
    ({"sites": "nowhere"}, "no site 'nowhere'"),
    ({"kpi": "Daily kWh", "colour": "red"}, "colour: not something /kpis takes"),
    ({"kpi": "x" * 300}, "at most 200"),
    ({"kpi": "Daily kWh", "range": "2015-01-01..2026-06-04"}, "at most 1831 days"),
    ({"range": "2015-01-01..2026-06-04"}, "at most 1831 days"),
    ({"kpi": "Daily kWh", "range": "0001-01-01..0001-12-31", "compare": "last_year"}, ""),
])
def test_bad_input_is_a_400_with_a_plain_reason(server, params, says):
    requests, base, hdr = server
    r = requests.get(base + "/kpis", params=params, headers=hdr)
    assert r.status_code == 400 and says in r.json()["error"], r.text


def test_an_unknown_kpi_is_a_404_and_the_peak_route_checks_its_input(server):
    requests, base, hdr = server
    assert requests.get(base + "/kpis", params={"kpi": "Nothing"}, headers=hdr).status_code == 404
    r = requests.get(base + "/kpis/peak", params={"range": RNG, "sites": "nowhere"}, headers=hdr)
    assert r.status_code == 400 and "no site" in r.json()["error"]
    r = requests.get(base + "/kpis/peak", params={"range": RNG}, headers=hdr)
    assert r.status_code == 200 and r.json()["unit"] == "kW"


# ------------------------------------------------------------------ where a person looks

def test_a_dashboards_kpi_tile_carries_each_sites_goal_mark_and_the_days_left_out(app):
    from baler.single import dashboards

    calcs.save(app, kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    run(app)
    d = dashboards.save(app, {"name": "Ops", "range": RNG, "tiles": [{"type": "kpi", "name": "Daily kWh", "fold": "sum"}]}, WHO)
    tile = dashboards.view(app, d)["tiles"][0]["data"]
    assert {short(r["site"]): r["status"] for r in tile["rows"]} == {"s1": "outside", "s2": "within", "s3": "near"}
    assert tile["excluded_days"] == 1 and tile["partial_rule"] == ["exclude"] and tile["marks"]["near"] == 1
    assert "(outside)" in dashboards.render_text(dashboards.view(app, d))


def test_the_dashboard_and_the_energy_page_show_the_marks_and_the_days_left_out(tmp_path):
    """tests/e2e/single_ui_kpis.js: the same KPI as above, over the last four whole days, in a real browser."""
    import os
    import subprocess
    from pathlib import Path

    from baler.haystack_import import import_records
    from baler.single import dashboards
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    a = App(tmp_path / "d", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    today = datetime.now(Z).replace(hour=0, minute=0, second=0, microsecond=0)
    write_history(a, today - timedelta(days=DAYS))
    a.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    calcs.save(a, kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    calc_engine.tick(a)
    dashboards.save(a, {"name": "Ops", "range": "pastWeek", "tiles": [{"type": "kpi", "name": "Daily kWh", "fold": "sum"}]}, WHO)
    srv = make_server(a, "127.0.0.1", int(os.environ.get("BALER_KPI_E2E_PORT", "18284")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_kpis.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 6, r.stdout
    finally:
        srv.shutdown()
        srv.server_close()
        a.close()


# ------------------------------------------------------------------ review fixes

def kpi_c(app, goal=22, band=1):
    """s4's zone temperature (70 °F) as a °C KPI, mean, with a goal in °C."""
    return calcs.save(app, {"name": "Zone temp", "shape": "kpi", "targets": 'site and dis=="S4"',
                            "inputs": {"t": {"filter": "zone and temp", "unit": "°C"}}, "expr": "t", "fold": "mean",
                            "unit": "°C", "precision": 3,
                            "kpi": {"rollup": "mean", "better": "lower", "goal": {"value": goal, "band": band}}}, WHO)["id"]


def test_a_goal_is_judged_in_the_kpis_own_unit_whatever_unit_is_displayed(app):
    calcs.save(app, kpi_calc("K", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    kpi_c(app)
    run(app)
    mwh = get(app, "K", units_arg="MWh")  # 72 kWh a day is 0.072 MWh: still outside a goal of 40 kWh
    assert {s: r["status"] for s, r in by_site(mwh).items()} == {"s1": "outside", "s2": "within", "s3": "near"}
    assert by_site(mwh)["s1"]["goal"]["judged"] == 72
    ip = by_site(get(app, "Zone temp"))["s4"]  # the default display is IP: shown in °F, judged in °C
    assert ip["unit"] == "°F" and ip["value"] == pytest.approx(70, abs=0.01)
    assert ip["status"] == "within" and ip["goal"]["judged"] == pytest.approx(21.111, abs=0.001)


def test_a_goal_shown_in_another_unit_takes_the_offset_and_its_band_only_the_scale(app):
    kpi_c(app, goal=21, band=1)
    run(app)
    k = get(app, "Zone temp")
    s4 = by_site(k)["s4"]
    assert s4["goal"]["shown"] == {"value": pytest.approx(69.8), "band": pytest.approx(1.8), "unit": "°F"}
    # 70 °F against 69.8 + 1.8: near, in the view as in the KPI's own °C (21.11 against 21 + 1)
    assert s4["status"] == "near" and k["portfolio"]["status"] == "near"


def test_a_range_is_capped_and_a_date_past_the_calendar_is_a_400(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    with pytest.raises(kpis.KpiError, match="at most 1831 days"):
        kpis.kpi(app, "K", "2015-01-01..2026-06-04", now=NOW.astimezone(timezone.utc))
    with pytest.raises(kpis.KpiError, match="no year before 1"):
        kpis.kpi(app, "K", "0001-01-01..0001-12-31", compare="last_year", now=NOW.astimezone(timezone.utc))


def test_the_days_cache_doesnt_grow_with_each_call(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    caches = [f for f in vars(kpis).values() if hasattr(f, "cache_info")]
    for f in caches:
        f.cache_clear()
    for k in range(5):
        kpis.kpi(app, "K", RNG, now=NOW.astimezone(timezone.utc) + timedelta(seconds=k))
    # one zone, one range: one entry, whatever the time of the call (now isn't part of any key)
    assert sum(f.cache_info().currsize for f in caches) == 1


def second_meter(app):
    """A second meter at s2, 1 kWh an hour on the first three days only, its second day only 12 hours."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in (
        _rec("s2.m2", equip=True, meter=True, elec=True, siteRef="@s2"),
        _point("s2.kwh2", "s2.m2", "s2", "kWh", "elec", "energy"))], "site")
    rows = [(U + "s2.kwh2", 1.0, (D0 + timedelta(days=day, hours=h)).astimezone(timezone.utc), "kWh")
            for day in range(3) for h in range(12 if day == 1 else 24)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


def test_a_site_day_with_one_equip_partial_is_left_out_whole_and_counted(app):
    # s2: meter 1 24, 24, 24, 48; meter 2 24, (12: partial), 24, then no longer reporting. The second day is left out
    # for the site, not counted as meter 1's 24 alone: (24 + 24) + (24 + 24) + 48 = 144 over three days
    second_meter(app)
    calcs.save(app, kpi_calc("Meter kWh", targets="meter and equip"), WHO)
    run(app)
    s2 = by_site(get(app, "Meter kWh", normalise="none"))["s2"]
    assert (s2["value"], s2["excluded_days"], s2["coverage"], s2["members"]) == (144, 1, 0.75, 2)
    assert s2["excluded"] == {"partial: a member partial or missing": ["2026-06-02"]}


def test_latest_is_each_equips_own_latest_value_averaged(app):
    # meter 1's latest is 48 (the fourth day), meter 2's 24 (the third, its last): 36, not the last day's 48 alone
    second_meter(app)
    calcs.save(app, kpi_calc("Meter kWh", "latest", targets="meter and equip"), WHO)
    run(app)
    assert by_site(get(app, "Meter kWh", normalise="none"))["s2"]["value"] == 36


def test_a_summed_kpis_portfolio_isnt_marked_against_a_sites_goal_but_a_mean_ones_is(app):
    calcs.save(app, kpi_calc("K", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    calcs.save(app, kpi_calc("M", "mean", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    run(app)
    p = get(app, "K")["portfolio"]
    assert "status" not in p and p["status_reason"].startswith("per-site goal; the portfolio is a total")
    assert get(app, "M")["portfolio"]["status"] == "near"  # the sites' mean, 54, against 40 + 25


def test_sites_in_different_currencies_are_ranked_each_in_its_own(app):
    for site, cur in (("S1", "USD"), ("S2", "CAD")):
        calcs.save(app, {"name": "Cost", "shape": "kpi", "targets": f'site and dis=="{site}"',
                         "inputs": {"e": "elec and energy"}, "params": {"price": {"type": "number", "default": 0.5}},
                         "expr": "e * price", "fold": "sum", "unit": cur,
                         "kpi": {"rollup": "sum", "better": "lower"}}, WHO)
    run(app)
    got = {(short(r["site"]), r["rank"], r["rank_in"]) for r in get(app, "Cost")["sites"]}
    assert got == {("s1", 1, "$"), ("s2", 1, "CAD")}


def test_degree_day_units_name_their_base_and_scale(app):
    calcs.save(app, kpi_calc("K"), WHO)
    run(app)
    assert get(app, "K", normalise="hdd", units_arg="IP")["value_unit"] == "kWh/HDD(°F, each site's base)"
    assert get(app, "K", normalise="hdd", units_arg="SI")["value_unit"] == "kWh/HDD(°C, each site's base)"
    calcs.save(app, kpi_calc("K65", kpi={"dd_base": {"value": 65, "unit": "°F"}}), WHO)
    run(app)
    assert get(app, "K65", normalise="hdd", units_arg="IP")["value_unit"] == "kWh/HDD65°F"
    assert get(app, "K65", normalise="hdd", units_arg="SI")["value_unit"] == "kWh/HDD18.33°C"


def test_an_expression_cant_read_the_goal(app):
    with pytest.raises(calcs.CalcError, match="uses goal: a goal judges"):
        calcs.save(app, kpi_calc("K", expr="e - goal", kpi={"goal": {"value": 40}}), WHO)


def test_an_energy_kpi_on_doubtful_meter_data_is_never_good(app, monkeypatch):
    """Acceptance run 3 (energy manager): the Hospital's daily-kWh KPI read "good" on the page that marked its
    energy "doubtful". An energy KPI at a site the Energy view flags doubtful over the range carries the flag and
    reads uncertain, saying why; a site not flagged, and a KPI that isn't energy, are untouched."""
    from types import SimpleNamespace

    from baler.single import calc_status, energy, kpis

    if _REAL_DOUBTFUL_ENERGY is not None:  # the file's autouse fixture turns it off
        monkeypatch.setattr(kpis, "_doubtful_energy", _REAL_DOUBTFUL_ENERGY)
    monkeypatch.setattr(energy, "summary", lambda app, rng, sites: {"sites": [
        {"site": "h", "doubtful": True, "doubtful_reason": "register and kW apart on 2026-12-21"},
        {"site": "o", "doubtful": False}]})
    rows = [{"site": "h", "days_counted": 30, "value": 1.0}, {"site": "o", "days_counted": 30, "value": 1.0}]
    kpis._doubtful_energy(None, rows, "pastMonth", SimpleNamespace(num_unit="kWh"), None)
    h, o = (calc_status.kpi_status(r, []) for r in rows)
    assert h["data_status"] == "uncertain" and "energy data doubtful: register and kW apart" in " ".join(h["data_says"]
                                                                                                       if isinstance(h["data_says"], list) else [h["data_says"]]), h
    assert o["data_status"] == "good", o
    comfort = [{"site": "h", "days_counted": 30, "value": 1.0}]
    kpis._doubtful_energy(None, comfort, "pastMonth", SimpleNamespace(num_unit="%"), None)
    assert calc_status.kpi_status(comfort[0], [])["data_status"] == "good"


def test_the_kpi_page_agrees_with_the_energy_view_on_doubtful_data(app, monkeypatch):
    """End to end, with the Energy view's own check: this fixture's hourly kWh, read as a register, falls, so the
    Energy view calls each site doubtful, and the KPI page says so rather than "good"."""
    if _REAL_DOUBTFUL_ENERGY is not None:
        monkeypatch.setattr(_kpis, "_doubtful_energy", _REAL_DOUBTFUL_ENERGY)
    calcs.save(app, kpi_calc("Daily kWh"), WHO)
    run(app)
    sites = {short(r["site"]): r for r in get(app, "Daily kWh")["sites"]}
    assert {s: r["data_status"] for s, r in sites.items()} == {"s1": "uncertain", "s2": "uncertain", "s3": "uncertain"}
    assert "energy data doubtful: the register went backwards" in str(sites["s2"]["data_says"])


def test_a_kpi_in_percent_or_temperature_is_never_saved_to_add_up(app):
    """A % (or a temperature, a pressure) KPI isn't summed over days and sites: rollup sum is refused when saved,
    and with no rollup given it is averaged (acceptance run 2, "Zone comfort 4335.4 %")."""
    for unit in ("%", "inH₂O"):
        with pytest.raises(calcs.CalcError, match="rollup sum adds"):
            calcs.parse({**kpi_calc(f"K {unit}"), "unit": unit})
    d = kpi_calc("Pct", fold="mean")  # fold sum on a % is refused too (review of 65a6f5f, H2)
    d["kpi"].pop("rollup")
    assert calcs.parse({**d, "unit": "%"})["kpi"]["rollup"] == "mean"
    assert calcs.parse(kpi_calc("Still kWh"))["kpi"]["rollup"] == "sum"


@pytest.mark.parametrize("unit", ["%", "inH₂O", "cfm", "kW", "V", "A", "Hz", "m/s", "kW/ton", "W/m²", "°F"])
def test_a_level_or_rate_is_never_saved_to_add_up_by_fold_or_rollup(unit):
    """Review of 65a6f5f (H2): fold sum was checked for temperatures only, and kW, volts, amps, Hz and velocities
    could be rolled up by sum. Every quantity that doesn't add is refused sum, as a series calc's fold and as a
    KPI's fold or roll-up; with no roll-up given a KPI of one is averaged."""
    series = {"name": "S", "targets": "site", "inputs": {"e": "elec and energy"}, "expr": "e", "interval": "1h",
              "unit": unit}
    with pytest.raises(calcs.CalcError, match="sum adds"):
        calcs.parse({**series, "fold": "sum"})
    calcs.parse({**series, "fold": "mean"})
    with pytest.raises(calcs.CalcError, match="sum adds"):
        calcs.parse({**kpi_calc(f"K {unit}"), "unit": unit})
    with pytest.raises(calcs.CalcError, match="sum adds"):
        calcs.parse({**kpi_calc(f"K {unit}", rollup="mean"), "unit": unit})
    d = kpi_calc("Avg", rollup="worst")
    d["kpi"].pop("rollup")
    assert calcs.parse({**d, "unit": unit, "fold": "max"})["kpi"]["rollup"] == "mean"


@pytest.mark.parametrize("unit", ["kWh", "USD", "Δ°F", "m³", "hr", "count", "kg", "kVAh", "kVARh", "kvarh", "kBtu",
                                  "MMBtu", "ccf", "therm", "therms", "lb", "lbs"])
def test_what_adds_up_may_still_be_summed(unit):
    try:
        calcs.parse({**kpi_calc(f"K {unit}"), "unit": unit})
        refused = None
    except calcs.CalcError as e:
        refused = str(e)
    assert refused is None, f"a sum of {unit} is refused: {refused}"


@pytest.mark.parametrize("unit", ["kWh/ft²", "faults"])
def test_a_sum_is_only_for_a_unit_known_to_add(unit):
    """Default-deny (review of fbe78e4, M3): energy, volume, mass, a count, time, money or a change in temperature
    add. An intensity, and a unit it doesn't know ("faults": say "count") don't, by sum."""
    with pytest.raises(calcs.CalcError, match="which means nothing"):
        calcs.parse({**kpi_calc(f"K {unit}"), "unit": unit})


def test_a_legacy_kpi_that_sums_what_doesnt_add_says_so(app, monkeypatch):
    """Review 4 of c20b640: a KPI calc saved before the never-sum check, folding °F by sum each day: each day's
    figure means nothing, so its members are refused with the reason (not averaged quietly into a figure); one that
    only rolls up by sum is averaged, and its note says why."""
    monkeypatch.setattr(calcs, "no_sum", lambda *a, **k: None)  # as saved before the check
    calcs.save(app, kpi_calc("Legacy pct", unit="°F", inputs={"e": "zone and temp"}, targets="site"), WHO)
    calcs.save(app, kpi_calc("Legacy mean pct", unit="°F", fold="mean", inputs={"e": "zone and temp"}, targets="site"),
               WHO)
    run(app)
    monkeypatch.undo()
    k = get(app, "Legacy pct", normalise="none")
    rows = by_site(k)
    assert rows and all(r["value"] is None for r in rows.values()), rows
    why = [r["refused"][0]["reason"] for r in rows.values()]
    assert all("fold sum adds °F" in w and "which means nothing" in w and "re-save the calc" in w for w in why), why
    m = get(app, "Legacy mean pct", normalise="none")
    assert m["rollup"] == "mean" and "°F figures can't be added up, so they are averaged" in m["rollup_note"], m
    assert all(r["value"] is not None for r in by_site(m).values()), by_site(m)


def test_every_library_calc_still_parses_and_a_peak_uses_worst():
    from baler.single import calc_library

    for key in calc_library.TEMPLATES:
        d = calc_library.definition(key)
        calcs.parse(d)
        if calcs.not_added(d.get("unit")) and d.get("kpi"):  # the unit it sums in (eui sums kWh, then per ft²)
            assert d["kpi"]["rollup"] != "sum" and d.get("fold") != "sum", key
    assert calc_library.definition("meter_peak_kw")["kpi"]["rollup"] == "worst"


def test_the_energy_check_runs_once_for_every_energy_kpi_and_again_after_a_history_write(app, monkeypatch):
    """Review of 65a6f5f (M2): each energy KPI ran the Energy view's whole program for its doubt check (0.4 s
    each; 12 KPIs, 3 s on /kpis). One run now serves every KPI over the same range and sites (energy.summary is
    memoised for a short while); a history write is new data, so the next check runs again."""
    from baler.single import energy

    monkeypatch.setattr(_kpis, "_doubtful_energy", _REAL_DOUBTFUL_ENERGY)
    for i in range(12):
        calcs.save(app, kpi_calc(f"Energy {i}"), WHO)
    run(app)
    runs = []
    real = app.console.run

    def counted(code, *a, **k):
        if energy.TEMPLATE in code:
            runs.append(1)
        return real(code, *a, **k)
    monkeypatch.setattr(app.console, "run", counted)
    got = kpis.every(app, RNG)
    assert len(got["kpis"]) >= 12
    assert len(runs) == 1, f"the Energy view's program ran {len(runs)} times for 12 KPIs over one range"
    kpis.every(app, RNG)
    assert len(runs) == 1
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s1.kwh", 2.0, D0 + timedelta(hours=1))])
    kpis.every(app, RNG)
    assert len(runs) == 2, "a history write didn't make the check run again"


def test_doubt_only_on_the_day_in_progress_doesnt_mark_a_kpi_that_leaves_that_day_out(monkeypatch):
    """Review of 65a6f5f (M2, low): the doubt check ran over the whole range, so a KPI that leaves today out (in
    progress) read uncertain for doubt confined to today. It is checked over the days the KPI counts."""
    from types import SimpleNamespace

    from baler.single import calc_status, energy

    today = datetime(2026, 6, 5, tzinfo=Z).timestamp()
    calls = []

    def summary(app, rng, sites, start=None, end=None):
        calls.append((tuple(sites), start, end))
        return {"sites": [{"site": s, "doubtful": end is None or end > today, "doubtful_reason": "today's register"}
                          for s in sites]}
    monkeypatch.setattr(_kpis, "_doubtful_energy", _REAL_DOUBTFUL_ENERGY)
    monkeypatch.setattr(energy, "summary", summary)
    day = {"days_counted": 4, "value": 1.0, "first": "2026-06-01", "last": "2026-06-05", "tz": str(Z)}
    left_out = {"site": "a", **day, "excluded": {"in progress": ["2026-06-05"]}}
    counted = {"site": "b", **day, "days_counted": 5}  # counts today so far: today's doubt is its doubt
    rows = [left_out, counted]
    kpis._doubtful_energy(None, rows, "2026-06-01..2026-06-05", SimpleNamespace(num_unit="kWh"), None)
    a, b = (calc_status.kpi_status(r, []) for r in rows)
    assert a["data_status"] == "good", a
    assert b["data_status"] == "uncertain" and "today's register" in b["data_says"], b
    assert (("a",), datetime(2026, 6, 1, tzinfo=Z).timestamp(), today) in calls, calls


def test_the_day_in_progress_is_said_left_out_whether_the_data_is_good_or_uncertain():
    """Review of 65a6f5f (low): "<day>, in progress, left out" was said only when a site's data was good; an
    uncertain site leaves the day out just the same and says so too."""
    from baler.single import calc_status

    base = {"days_counted": 3, "value": 1.0, "excluded": {"in progress": ["2026-06-05"]}}
    good = calc_status.kpi_status(base, [])
    shaky = calc_status.kpi_status({**base, "partial_days_included": 1}, [])
    for st, want in ((good, "good"), (shaky, "uncertain")):
        assert st["data_status"] == want and "2026-06-05, in progress, left out" in st["data_says"], st


def test_a_legacy_calc_that_sums_what_doesnt_add_is_not_run_and_marked_everywhere(app, monkeypatch):
    """Review 5 of 8d8bd24 (HIGH by impact), the reviewer's legacy probe: a KPI calc saved before the never-sum
    check, folding °F by sum (1680 °F a day). It isn't run; what it stored stays, marked "not trusted: saved before
    the sum check, re-save the calc" on the KPI page, a KPI tile, a chart tile (the series), the report (HTML and
    text), hisRead and the history export, and the Calcs page."""
    from baler import haystack_api as ha
    from baler.single import dashboards
    from baler.single import history as hist

    mark = "not trusted: saved before the sum check, re-save the calc"
    monkeypatch.setattr(calcs, "no_sum", lambda *a, **k: None)  # as saved before the check
    cid = calcs.save(app, kpi_calc("Legacy pct", unit="°F", inputs={"e": "zone and temp"}, targets="site"), WHO)["id"]
    run(app)
    monkeypatch.undo()
    out = [r for r in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"] if r["target"].endswith("s4")]
    with app.pool.connection() as conn:
        stored = hist.read_arrays(conn, out[0]["output"])[1].tolist()
    assert stored and stored[0] == 1680.0, stored

    # not run: the engine passes it by, saying why, and nothing it stored goes
    with app.pool.connection() as conn:
        runs = conn.execute("SELECT count(*) FROM calc_runs WHERE calc_id = ?", (cid,)).fetchone()[0]
    got = [r for r in calc_engine.tick(app, int(NOW.timestamp() * 1000) + 86_400_000) if r["id"] == cid]
    assert got and mark in (got[0].get("not_trusted") or ""), got
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calc_runs WHERE calc_id = ?", (cid,)).fetchone()[0] == runs
        assert hist.read_arrays(conn, out[0]["output"])[1].tolist() == stored

    # the Calcs page
    assert mark in (calcs.get(app, cid).get("not_trusted") or "")
    # the KPI page: its members refused, with the mark
    rows = by_site(get(app, "Legacy pct", normalise="none"))
    assert rows and all(r["value"] is None and mark in r["refused"][0]["reason"] for r in rows.values()), rows

    # a KPI tile: no figure, as the KPI page, with the same reason (#412: before, the tile showed the stored 1,680
    # marked "not trusted" while the page showed none). A chart tile: the stored series, marked
    d = dashboards.save(app, {"name": "D", "tiles": [
        {"type": "kpi", "title": "k", "name": "Legacy pct", "fold": "mean"},
        {"type": "chart", "title": "c", "filter": "kpi and dis==\"Legacy pct\"", "interval": "1day"}]}, WHO)
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    k, c = v["tiles"][0]["data"], v["tiles"][1]["data"]
    [row] = k["rows"]
    paged = by_site(get(app, "Legacy pct"))["s4"]
    assert row["value"] is None and paged["value"] is None and mark in row.get("not_trusted", ""), k
    assert row["data_says"] == paged["data_says"] and mark in row["data_says"], (row, paged)
    assert k["total"] is None and k["counted"] == 0 and any(mark in w for w in k.get("not_trusted", [])), k
    [sr] = c["series"]
    assert mark in sr.get("not_trusted", "") and any(mark in w for w in c.get("not_trusted", [])), c
    page = dashboards.render_html(v)
    assert "1,680 ⚠ not trusted" not in page and "⚠ not trusted" in page, page
    assert 'stroke-dasharray="5 4"' in page and "(not trusted)" in page, page
    assert page.count("NOT TRUSTED") == 2, page
    text = dashboards.render_text(v)
    assert "S4: 1,680" not in text and "NOT TRUSTED" in text.split("S4: ", 1)[1].splitlines()[0], text
    assert f"NOT TRUSTED: {mark}" in text, text

    # hisRead and the history export
    g = app.backend.his_read(oh.Ref(ha.uri_to_ref(out[0]["output"])), RNG)
    assert mark in str(g.meta.get("notTrusted") or ""), g.meta
    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "viewer@example.com", "password": "correct-horse-9"},
                            timeout=10).json()["token"]
        r = requests.get(base + "/ingest/history", params={"point": out[0]["output"].split("urn:point:", 1)[1]},
                         headers={"Authorization": f"Bearer {tok}"}, timeout=10)
        assert r.status_code == 200 and r.json() and r.json()[0]["value"] == 1680.0, r.text
        assert mark in r.headers.get("X-Baler-Not-Trusted", ""), dict(r.headers)
    finally:
        srv.shutdown()


SCRIPT_KPI = ("import pandas as pd\n"
              "s = pd.Series([2000.0], index=pd.DatetimeIndex(['2026-06-01'], tz='America/New_York'))\n"
              "for _, r in read_all('site').iterrows():\n"
              "    if r['dis'] == %r: kpi('EUI', s, site=r, unit='kWh')\n")


@pytest.mark.parametrize("second", ["calc", "script"])
def test_two_kpis_of_one_name_on_a_site_are_never_one_figure(app, second):
    """#446: 96 and 960 read as 1,056. The site has no figure and says why; a site with one definition keeps its own."""
    from baler.single import dashboards

    if second == "script":  # written before there was a calc of the name
        assert app.console.run(SCRIPT_KPI % "S1", None)["ok"]
    a = calcs.save(app, kpi_calc("EUI"), WHO)["id"]
    who = f"calc {a}, a script"
    if second == "calc":
        b = calcs.save(app, kpi_calc("EUI", targets='site and dis=="S1"', expr="e * 10"), WHO)["id"]
        who = f"calc {a}, calc {b}"
    run(app)
    k = get(app, "EUI", normalise="none")
    s = by_site(k)
    assert s["s1"]["value"] is None and s["s1"]["members"] == 2
    assert f"More than one KPI here is named 'EUI' ({who})" in s["s1"]["not_shown"]
    assert s["s2"]["value"] == 120 and s["s3"]["value"] == 240 and k["portfolio"]["value"] == 360
    assert any("More than one KPI" in e["reason"] for e in k["portfolio"]["left_out"])
    tile = dashboards.view(app, {"id": "d", "name": "D", "range": RNG, "scope": {}, "tiles": [{"type": "kpi", "name": "EUI"}]},
                           rng=RNG)["tiles"][0]["data"]
    assert {r["dis"]: r["value"] for r in tile["rows"]}["S1"] is None, tile


def test_a_script_may_not_write_a_kpi_a_calc_computes_there(app):
    calcs.save(app, kpi_calc("EUI", targets='site and dis=="S1"'), WHO)
    run(app)
    no = app.console.run(SCRIPT_KPI % "S1", None)
    assert not no["ok"] and "already computes a KPI named 'EUI' here" in no["error"], no
    assert app.console.run(SCRIPT_KPI % "S2", None)["ok"]  # another site: its own figure
