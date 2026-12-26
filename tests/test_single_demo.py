"""The demo site (baler.single.demo) against every pack rule over its year:
each planted fault is found on its own equip inside its window, and nothing
fires on equipment with nothing planted. A rule that fires everywhere is
worse than no rule; this is the check that it doesn't."""

from __future__ import annotations

import collections
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")


@pytest.fixture(scope="module")
def year(tmp_path_factory):
    from baler.single import demo, rule_packs
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("demo") / "data", graph_in_memory=True)
    info = demo.build(app, datetime(2026, 1, 1, tzinfo=timezone.utc), END)
    res = rule_packs.apply(app, list(rule_packs.RULES), backfill_days=800)  # to now: past the year's end
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT r.pack_rule, a.point_uri, a.opened_at, a.cleared_at FROM alarms a "
                            "JOIN rules r ON r.id = a.rule_id WHERE a.backfilled = 1").fetchall()
    info["app"] = app
    info["after"] = [r for r in rows if r[3] > END.timestamp()]
    # the year itself: what the data says while there is data (after it, every sensor is rightly not reporting)
    rows = [(k, u, a, min(b, END.timestamp())) for k, u, a, b in rows if a < END.timestamp()]
    return info, res, rows


END = datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_once_the_data_stops_every_sensor_is_not_reporting_within_two_hours(year):
    # a reading is valid for 3 x its usual gap, held to at least 2 h (baler.single.validity); silent() asks it
    from baler.single import rule_packs

    info, _, _ = year
    if datetime.now(timezone.utc).timestamp() < END.timestamp() + 7200:
        pytest.skip("the demo year hasn't ended yet")
    after = {u for k, u, a, b in info["after"] if k == "sensor_stale" and a <= END.timestamp() + 7200}
    assert len(after) == rule_packs.applicability(info["app"])["sensor_stale"] > 100


def test_every_rule_runs_over_the_demo_year(year):
    from baler.single import rule_packs

    _, res, _ = year
    assert [r for r in res["rules"] if r.get("ok") is False] == []
    assert len(res["rules"]) == len(rule_packs.RULES) == 49


def test_planted_faults_are_found_and_clean_equipment_is_quiet(year):
    from baler.single import demo

    info, _, rows = year
    hours = collections.defaultdict(float)
    spans = collections.defaultdict(list)
    for key, uri, a, b in rows:
        bid = uri.rsplit("/", 1)[-1]
        equip = bid.rsplit(".", 1)[0]
        hours[(key, equip)] += (b - a) / 3600
        spans[(key, equip)].append((a, b))
    expected = {}
    for p in info["planted"]:
        for key in [p["rule"], *p["also"]]:
            expected[(key, p["equip"])] = (pd.Timestamp(p["start"], tz=p.get("tz", demo.IANA)).timestamp(),
                                           pd.Timestamp(p["end"], tz=p.get("tz", demo.IANA)).timestamp())
    from baler.single import demo_sites

    events = {(e["rule"], e["equip"]): (pd.Timestamp(e["start"], tz=e["tz"]).timestamp(),
                                        pd.Timestamp(e["end"], tz=e["tz"]).timestamp()) for e in demo_sites.events()}
    for k, (a, b) in events.items():  # what the buildings' use rightly sets off: only in its window
        assert all(a <= x and y <= b + 3600 for x, y in spans.get(k, [])), f"{k} outside {a}..{b}: {spans.get(k)}"
    false = {k: round(h, 1) for k, h in hours.items() if k not in expected and k not in events}
    assert false == {}, f"rules firing on equipment with nothing planted: {false}"
    for k, (a, b) in expected.items():
        assert hours.get(k, 0) > 10, f"{k} planted {a}..{b} but found {hours.get(k, 0):.1f} h"
        assert all(a <= x and y <= b + 3600 for x, y in spans[k]), f"{k} fired outside its planted window"


def test_planted_sizes(year):
    """Hours each planted fault should come to, from how it was planted."""
    _, _, rows = year
    hours = collections.defaultdict(float)
    for key, uri, a, b in rows:
        hours[(key, uri.rsplit("/", 1)[-1])] += (b - a) / 3600
    # stuck heating valve: 15 weekdays x 14 fan hours, less the 30 minutes `held` waits each morning
    assert 180 <= hours[("ahu_heat_cool", "d1.ahu2.hcv")] <= 202.5
    # frozen return air sensor: 14 days, less the 6 hours before a flat window shows
    assert hours[("sensor_flat", "d1.ahu1.rat")] == pytest.approx(14 * 24 - 6 + 0.25, abs=0.5)
    # zone sensor silent for a week, less the 2 hours its last reading stays valid (validity's floor)
    assert hours[("sensor_stale", "d1.ahu1.vav03.zat")] == pytest.approx(7 * 24 - 2 + 0.25, abs=0.5)


def test_feed_brings_history_up_to_now(tmp_path):
    """BALER_DEMO_LIVE's feed: from the newest stored sample to now, then nothing until a step has passed."""
    from datetime import datetime, timedelta, timezone

    from baler.single import demo
    from baler.single.app import App

    app = App(str(tmp_path))
    end = datetime(2026, 3, 3, tzinfo=timezone.utc)
    demo.build(app, datetime(2026, 3, 2, tzinfo=timezone.utc), end, fast=False)
    last = lambda: app.pool.connection().__enter__().execute(
        "SELECT MAX(last_ts) FROM points WHERE uri LIKE 'urn:point:haystack/demo/%'").fetchone()[0]
    before = last()
    assert before < end.timestamp() * 1000
    n = demo.feed(app, end + timedelta(hours=2))
    assert n > 0 and last() >= (end + timedelta(hours=1, minutes=45)).timestamp() * 1000 > before
    assert demo.feed(app, end + timedelta(hours=1, minutes=59)) == 0  # the 2:00 step is not due yet


def test_planted_fault_costs_by_hand(year):
    """Fault cost sized to the equipment and priced at the tariff, against the arithmetic by hand.
    AHU-2's heating valve stuck at 40%: 600 kBtu/h = 175.9 kW of heating x 0.40 = 70.3 kW of heat;
    as gas at 85%, 0.035/kWh: 2.90 an hour; cooled away again at COP 3.5, 0.14/kWh: 2.81 an hour;
    5.71 an hour in all. AHU-3's economizer stuck at minimum: with outside air at 55 °F against 72 °F
    return, 80% more outside air would cool 20,000 cfm by 13.6 °F, 86 kW of cooling, 3.44 an hour;
    as the weather warms that falls to nothing, so a quarter of 60 tons (2.11 an hour) sits inside it.
    The sensor faults and the tripped chiller cost no energy, and say so."""
    from baler.single import energy, faults

    app = year[0]["app"]
    energy.save_tariff(app, {"name": "demo", "currency": "USD", "energy_rate": 0.14, "gas_rate": 0.035, "default": True})
    f = faults.history(app, "2026-01-01..2026-12-01")
    by = {(r["rule"], r["equip_dis"]): r for r in f["rows"]}
    hc = by[("AHU heating and cooling at once", "AHU-2")]
    assert hc["cost_per_hour"] == pytest.approx(5.71, rel=0.08), hc  # the valve's measured mean, not exactly 40%
    assert "heatingCapacity 176 kW" in hc["cost_basis"] and "measured" in hc["cost_basis"]
    # the rate shown is rounded to the cent; the cost is worked on the exact rate (QA B10)
    assert hc["cost"] == pytest.approx(hc["hours"] * hc["cost_per_hour"], abs=0.005 * hc["hours"] + 0.01)
    assert hc["currency"] == "USD"
    # so the months add up to the year, to the cent per month (they didn't: 1,215.06 against 1,213.76)
    months = [faults.history(app, f"2026-{m:02d}") for m in range(1, 12)]
    by_month = [next((r["cost"] for r in mo["rows"] if (r["rule"], r["equip_dis"]) == ("AHU heating and cooling at once",
                                                                                     "AHU-2")), 0) or 0 for mo in months]
    assert sum(by_month) == pytest.approx(hc["cost"], abs=0.01 * len(months)), (by_month, hc["cost"])
    econ = by[("AHU not using free cooling", "AHU-3")]
    assert 0.5 <= econ["cost_per_hour"] <= 3.44 and "coolingCapacity 211 kW" in econ["cost_basis"]
    # the planted flatline is in the year's backfilled history only: one data-quality note, not a fault row
    # (faults.BACKFILL_NOTE_ONLY)
    assert ("Sensor flatlined", "AHU-1") not in by
    assert [n["rule"] for n in f["data_quality"]] == ["Sensor flatlined"] and f["data_quality"][0]["points"] >= 1
    for key in [("Sensor not reporting", "VAV-1-03"),
                ("Chiller enabled but not running (or the reverse)", "CH-2")]:
        # QA B8: no energy model is "not costed" with why, never 0.00
        assert by[key]["cost"] is None and by[key]["not_costed"].startswith("not an energy fault"), by[key]
    # the school's faults are priced in CAD (QA B11): the year's total is per currency, never one sum
    assert f["totals"]["currency"] == "mixed" and f["totals"]["cost"] is None
    assert f["totals"]["cost_by_currency"]["USD"] > 0 and set(f["totals"]["cost_by_currency"]) == {"USD", "CAD"}
    assert f["totals"]["faults_not_costed"] >= 3 and f["totals"]["hours_not_costed"] > 0


def test_the_demo_weather_is_the_weather_that_drove_its_meter(year):
    """The site's weather station carries the simulated outside air (not Boston's real weather,
    which the sync would bring), so the energy baseline fits: by day type, with a cooling
    balance point, no backwards heating slope, every check passed."""
    from baler import haystack_api as ha
    from baler.single import demo, energy, history, weather

    app = year[0]["app"]
    site = app.backend.read_filter("site", 1)[0]
    assert "weatherSimulated" in site and weather.sites(app) == []
    _, temp, _ = weather.station_uris(ha.ref_to_uri("@" + site["id"].id))
    with app.pool.connection() as conn:
        ts_w, w = history.read_arrays(conn, temp)
        ts_o, o = history.read_arrays(conn, demo.OAT)
    assert len(w) == len(o) > 30000 and (ts_w == ts_o).all() and np.allclose(w, o)
    day = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()
    b = energy.baseline(app, site["id"].id, day("2026-01-01"), day("2026-10-01"), day("2026-10-01"), day("2026-12-01"))
    m = b["model"]
    assert m["cv_rmse_pct"] < 10 and m["r2"] > 0.95, m
    # QA portfolio audit 8: the cooling balance point pinned at the searched range's edge (the free fit wanted
    # about 41 °F) makes the model unreliable, saying why: the verdict would hang on where the search stopped
    # QA portfolio audit 8 and its follow-up: the balance point is searched over the baseline's own temperatures
    # (a fixed 45 °F floor pinned it at the edge; the free fit wants about 41 °F: the simulated air handlers' 20 %
    # minimum outside air below about 27 °F, an economizer low limit, makes a V there). It is found with enough
    # days each side, kept, and noted as unusual; the planted spring and summer faults in the baseline make a saving
    edge = next(c for c in m["checks"] if c["check"] == "enough days beyond each balance point")
    assert m["reliable"] and edge["ok"], m["checks"]
    assert "per CDD" in m["terms"] and not m["sign_problems"]
    assert 38 <= m["balance_points"]["cooling"] <= 44, m["balance_points"]
    assert m["notes"] == [(f"unusually low cooling balance point, {m['balance_points']['cooling']:g}°F: typical of "
                           "buildings with high internal gains or an economizer lockout")]
    assert b["report"]["finding"] and b["report"]["verdict"].startswith("Saved"), b["report"]["verdict"]
    held = next(c for c in m["checks"] if c["check"] == "held-out CV(RMSE) %")
    assert held["ok"] and held["value"] < 10
    r = b["report"]
    u = r["uncertainty_terms"]
    n_eff = u["n"] * (1 - u["rho"]) / (1 + u["rho"])
    by_hand = u["t"] * 1.26 * u["cv"] * u["expected_kwh"] * math.sqrt((u["n"] / n_eff) * (1 + 2 / u["n"]) / u["m"])
    assert r["uncertainty_kwh"] == pytest.approx(by_hand, rel=1e-3)
    # QA's 8,000 is the plain t x RMSE x sqrt(m). The difference is Guideline 14's 1.26 and the residuals'
    # autocorrelation (rho about 0.5, a factor about 1.7); the rest is the report months' mean use against the
    # baseline's (CV x E / m against RMSE)
    ratio = r["uncertainty_kwh"] / u["plain_kwh"]
    assert ratio == pytest.approx(1.26 * u["autocorrelation_factor"], rel=0.15), (ratio, u)
    assert 0.3 < u["rho"] < 0.7


def test_the_fed_register_carries_on_and_agrees_with_kw(tmp_path):
    """QA B1(a): the live feed restarted the kWh register near zero on every run (3,913,729 to 7,935),
    and drew the same noise each run, so kW held one value for hours. Five runs, 15 minutes apart, as
    the live loop makes them: the register never falls, its increase matches the kW, and kW varies."""
    from datetime import datetime, timedelta, timezone

    from baler.single import demo, history
    from baler.single.app import App

    app = App(str(tmp_path))
    end = datetime(2026, 3, 3, tzinfo=timezone.utc)
    demo.build(app, datetime(2026, 3, 2, tzinfo=timezone.utc), end, fast=False)
    for k in range(1, 6):
        assert demo.feed(app, end + timedelta(minutes=15 * k + 1)) > 0
    with app.pool.connection() as conn:
        tr, reg = history.read_arrays(conn, "urn:point:haystack/demo/d1.mtr1.kwh")
        tk, kw = history.read_arrays(conn, "urn:point:haystack/demo/d1.mtr1.kw")
    fed = tr >= end.timestamp() * 1000
    assert fed.sum() == 6  # 00:00 to 01:15: the first run is due two steps
    assert (np.diff(reg) > 0).all(), "the register fell"
    steps = np.diff(reg)[-6:]  # the fed intervals
    kw_fed = kw[tk >= end.timestamp() * 1000]
    assert np.allclose(steps, kw_fed * 0.25, atol=0.02)  # each step is its kW over 15 minutes
    assert len(set(kw_fed.tolist())) == 6, kw_fed  # not one repeated value


def test_the_live_judging_rule_holds_on_the_demo_building(year):
    """The engine's live-judging rule, checked from the stored readings (tests/live_judging_oracle.py), on the demo
    building: every pack rule live at the moments its fans and plant stop (the end of occupancy, plus 5 and 14
    minutes) in a June week, and after the data ends. (a) No point is in fault with its gate off, or on an input
    whose reading is not valid then; (b) every fault the oracle's reference finds from the stored readings fired
    (round 5: the oracle was one-sided, and an engine that never fired passed)."""
    import live_judging_oracle as oracle

    app = year[0]["app"]
    at = oracle.gate_changes(app, datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 8, tzinfo=timezone.utc))
    at += [END + timedelta(minutes=30), END + timedelta(hours=3)]
    assert len(at) >= 6
    bad = [v for t in at for v in oracle.violations(app, t)]
    assert not bad, bad[:20]
    missed = [v for t in at for v in oracle.missed(app, t)]
    assert not missed, missed[:20]
