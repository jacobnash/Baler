"""Rule-engine audit (todo/rule-engine-audit.md): the fault rules and their cost, end to end, on fixtures built
to catch what a US-only, single-zone, always-on test site never shows.

Two sites from the bench dataset, changed so:
- S1 (New York) is a hospital (primaryFunction); its AHU-1 supply fan runs 06:00-18:00 local, and the zones it
  feeds sit at 60 °F while it is off;
- S2 is in Berlin, and its zones trend in °C, one setpoint in °F (mixed units on one VAV); its AHU-2 is marked
  criticalVentilation; both its AHUs run around the clock;
- each site's meter has a daily high load in its own daytime, and S2's meter one in its night, on the day
  Europe changes to summer time (2026-03-29, 02:00 CET -> 03:00 CEST), across the 05:00 local edge.
Every test here failed on the code before the audit's fixes (6a3896e) unless its docstring says it is a fixture
that passed already."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

import synthetic_dataset as dataset

UTC = timezone.utc
NY, BER = ZoneInfo("America/New_York"), ZoneInfo("Europe/Berlin")
U = "urn:point:haystack/site/"
T0 = datetime(2026, 3, 20, tzinfo=UTC)
T1 = datetime(2026, 3, 31, tzinfo=UTC)
STEP = timedelta(minutes=15)
GAP = (datetime(2026, 3, 27, 12, tzinfo=UTC), datetime(2026, 3, 28, 12, tzinfo=UTC))


def _records():
    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    for r in recs:
        bid = r["bid"]
        if bid.startswith("s2") and "tz" in r:
            r["tz"] = "Berlin"
        if bid == "s1":
            r["primaryFunction"] = "Hospital (General Medical & Surgical)"
        if bid == "s2.ahu2":
            r["criticalVentilation"] = {"_kind": "marker"}
            r["coolingCapacity"] = {"_kind": "number", "val": 100}  # no unit: not taken for kW
        if bid == "s2.ahu1":
            r["designAirFlow"] = {"_kind": "number", "val": 10000, "unit": "L/s"}
        if bid.startswith("s2.") and bid.endswith((".zat", ".zatsp")):
            r["unit"] = "°C"
        if bid == "s2.ahu1.vav02.zatsp":
            r["unit"] = "°F"  # mixed: the sensor in °C, its setpoint in °F
    return recs


def _write(app, rows):
    from baler.single import history as hist

    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + p, v, t, None) for p, v, t in rows if v is not None])


def _each(fn):
    t = T0
    while t < T1:
        yield t, fn(t)
        t += STEP


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("audit"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in _records()], "site")
    rows = []

    def put(point, fn):
        rows.extend((point, v, t) for t, v in _each(fn))

    # S1 AHU-1 runs 06:00-18:00 New York time; its zones are 60 °F while it is off and warm to 70 °F in 45 minutes
    on = lambda t: 6 <= t.astimezone(NY).hour < 18
    put("s1.ahu1.sfs", lambda t: 1.0 if on(t) else 0.0)

    def warming(t):
        loc = t.astimezone(NY)
        if not on(t):
            return 60.0
        mins = (loc.hour - 6) * 60 + loc.minute
        return min(70.0, 60.0 + mins * 10 / 45)
    put("s1.ahu1.vav01.zat", warming)
    put("s1.ahu1.vav01.zatsp", lambda t: 70.0)
    # cold even while the AHU runs: a real fault; its sensor silent for a day (a gap in the data)
    put("s1.ahu1.vav02.zat", lambda t: None if GAP[0] <= t < GAP[1] else 60.0)
    # S2: zones in °C (vav01 on setpoint, vav02's setpoint in °F, vav03 2.0 °C off, ahu2.vav01 1.5 °C off)
    put("s2.ahu1.vav01.zat", lambda t: 22.0)
    put("s2.ahu1.vav01.zatsp", lambda t: 22.0)
    put("s2.ahu1.vav02.zat", lambda t: 22.2)
    put("s2.ahu1.vav02.zatsp", lambda t: 72.0)
    put("s2.ahu1.vav03.zat", lambda t: 24.0)
    put("s2.ahu1.vav03.zatsp", lambda t: 22.0)
    put("s2.ahu2.vav01.zat", lambda t: 23.5)
    put("s2.ahu2.vav01.zatsp", lambda t: 22.0)
    # supply fans on around the clock: S1 AHU-2 (a hospital), S2 AHU-2 (criticalVentilation), S2 AHU-1 (no reason;
    # its fan status first reports at LATER: before that, whether it runs is unknown)
    for p in ("s1.ahu2.sfs", "s2.ahu2.sfs"):
        put(p, lambda t: 1.0)
    put("s2.ahu1.sfs", lambda t: 1.0 if t >= LATER[0] else None)
    # S2 AHU-1's discharge air 15 °F off its setpoint throughout
    put("s2.ahu1.dat", lambda t: 70.0)
    put("s2.ahu1.datsp", lambda t: 55.0)

    # meters: 100 kW base; 500 kW 20:00-22:00 New York (S1) and 08:00-10:00 Berlin (S2), each its own daytime;
    # S2 also 500 kW 04:30-05:30 Berlin on 2026-03-29, the day summer time starts (02:30-03:30 UTC)
    def s1_kw(t):
        return 500.0 if 20 <= t.astimezone(NY).hour < 22 else 100.0

    def s2_kw(t):
        loc = t.astimezone(BER)
        night = datetime(2026, 3, 29, 2, 30, tzinfo=UTC) <= t < datetime(2026, 3, 29, 3, 30, tzinfo=UTC)
        return 500.0 if 8 <= loc.hour < 10 or night else 100.0
    put("s1.mtr1.kw", s1_kw)
    put("s2.mtr1.kw", s2_kw)
    _write(a, rows)
    yield a
    a.close()


def _replay(app, key, start, end):
    from baler.single import alarms, rule_packs

    spec = rule_packs.RULES[key]
    rule = {"id": key, "form": "frame", "pack_rule": key, **spec}
    res = alarms.replay(app, rule, start.timestamp(), end.timestamp(), step_s=900)
    assert res["ok"], res
    out: dict = {}
    for p, a, b, _ in res["intervals"]:
        out.setdefault(p.split("~2F")[-1].split("/")[-1], []).append((a, b))
    return out


DAY = (datetime(2026, 3, 25, tzinfo=UTC), datetime(2026, 3, 27, tzinfo=UTC))
LATER = (datetime(2026, 3, 28, tzinfo=UTC), datetime(2026, 3, 30, tzinfo=UTC))


def test_a_zone_is_not_judged_while_its_air_handler_is_off_or_starting(app):
    """Zone too cold: S1 AHU-1's zones are 60 °F every night with the AHU off (no fault: off) and warm up in 45
    minutes after a 06:00 start (no fault: inside the hour's persistence, counted from the start). VAV-02 is cold
    while the AHU runs: a fault, from an hour after the start (07:00 New York) to the stop (18:00)."""
    got = _replay(app, "vav_zone_cold", *DAY)
    assert "s1.ahu1.vav01.zat" not in got, got.get("s1.ahu1.vav01.zat")
    cold = got["s1.ahu1.vav02.zat"]
    assert len(cold) == 2, cold
    for a, b in cold:
        la, lb = datetime.fromtimestamp(a, NY), datetime.fromtimestamp(b, NY)
        assert (la.hour, la.minute, lb.hour, lb.minute) == (7, 0, 18, 0), (la, lb)


def test_unknown_run_status_is_not_judged(app):
    """S2 AHU-1's discharge air is 15 °F off setpoint throughout, but its fan status reports nothing until
    2026-03-28. Before that the unit may be off: no fault (before: the gate read "no status" as running,
    .fillna(1), and the fault ran every hour). Once the status says it runs, the fault is found, from 30 minutes
    after its first reading; and its zones, with no occupancy sensor, are judged occupied only while it runs."""
    assert "s2.ahu1.dat" not in _replay(app, "ahu_dat_sp", *DAY)
    (a, _b), = _replay(app, "ahu_dat_sp", *LATER)["s2.ahu1.dat"]
    assert a == (LATER[0] + timedelta(minutes=30)).timestamp(), datetime.fromtimestamp(a, UTC)
    assert not [p for p in _replay(app, "vav_zone_sp", *DAY) if p.startswith("s2.ahu1.")]


def test_points_in_celsius_are_judged_on_the_packs_fahrenheit_limits(app):
    """S2's zones trend in °C. Zone too cold (65 °F) and too warm (80 °F) see 22 °C as 71.6 °F: no fault (before:
    22 < 65, every zone cold all day)."""
    got = _replay(app, "vav_zone_cold", *LATER) | _replay(app, "vav_zone_hot", *LATER)
    assert not [p for p in got if p.startswith("s2.")], sorted(got)


def test_mixed_units_and_a_temperature_difference(app):
    """Zone off setpoint (3 °F): VAV-02's sensor in °C (22.2 = 71.96 °F) against its setpoint in °F (72) is on
    setpoint (before: |22.2 - 72| = 49.8, a fault). VAV-03 2.0 °C off is 3.6 °F off: a fault (before: 2 < 3, none);
    AHU-2 VAV-01 1.5 °C off is 2.7 °F: none. A difference scales by 1.8 and takes no 32° offset."""
    got = _replay(app, "vav_zone_sp", *LATER)
    s2 = sorted(p for p in got if p.startswith("s2."))
    assert s2 == ["s2.ahu1.vav03.zat"], s2


def test_code_required_airflow_is_not_waste(app):
    """AHU fan running around the clock: S2 AHU-1 is flagged; S1 AHU-2 (its site a hospital) and S2 AHU-2
    (criticalVentilation) are not: their air runs by code, and the pack would have costed it as waste."""
    got = _replay(app, "ahu_fan_24h", *LATER)
    assert sorted(got) == ["s2.ahu1.sfs"], sorted(got)


def test_night_load_on_each_sites_own_clock_across_a_dst_change(app):
    """High load overnight (00:00-05:00 local): S2's meter (Berlin) is high 08:00-10:00 Berlin every day, its
    daytime; read on New York's clock (the first point's zone, as before) that was 02:00-04:00, a "night" load
    every day. Its real night load on 2026-03-29, 04:30-05:30 CEST (summer time began at 02:00 that night), is
    flagged for its half hour before 05:00 local: 02:30-03:00 UTC (on a fixed CET offset it would run to 03:30).
    S1 is a hospital: its night load is not waste."""
    got = _replay(app, "meter_night_load", datetime(2026, 3, 27, tzinfo=UTC), datetime(2026, 3, 31, tzinfo=UTC))
    assert sorted(got) == ["s2.mtr1.kw"], got
    assert got["s2.mtr1.kw"] == [(datetime(2026, 3, 29, 2, 30, tzinfo=UTC).timestamp(),
                                  datetime(2026, 3, 29, 3, 0, tzinfo=UTC).timestamp())], [
        (datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC)) for a, b in got["s2.mtr1.kw"]]


def test_a_gap_in_data_is_not_a_fault(app):
    """S1 AHU-1 VAV-02 is cold while the AHU runs; with its sensor silent for a day the fault stops within the
    rule's carry (lookback and an hour), not across the gap. Before, the carry limit was read in the wrong unit
    (a microsecond index against nanoseconds): the last reading was held for 2,000 hours, and the fault ran on
    through the gap until the AHU stopped."""
    got = _replay(app, "vav_zone_cold", datetime(2026, 3, 27, tzinfo=UTC), datetime(2026, 3, 29, tzinfo=UTC))
    cold = got.get("s1.ahu1.vav02.zat", [])
    assert cold, got  # it is found either side of the gap
    for a, b in cold:
        inside = max(0.0, min(b, GAP[1].timestamp()) - max(a, GAP[0].timestamp()))
        assert inside <= 2 * 3600, (datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC))


# ---------------------------------------------------------------- cost


def _id(app, bid):
    return app.backend.read_filter(f'bid=="{bid}"', 1)[0]["id"].id


def _pricer(app, tariff):
    from baler.single import fault_cost

    p = fault_cost.Pricer(app)
    p._tariff[_id(app, "s2")] = tariff
    return p


SPAN = [(T0.timestamp(), T0.timestamp() + 3600)]


def test_no_tariff_no_figure(app):
    """No tariff for the site: not costed, and no currency (before: 0.12 USD/kWh and 0.035 USD/kWh gas assumed)."""
    got = _pricer(app, {}).per_hour("ahu_heat_cool", _id(app, "s2.ahu1"), _id(app, "s2"), SPAN)
    assert got["cost_per_hour"] is None and got["currency"] is None, got
    assert got["not_costed"].startswith("no tariff for this site"), got


def test_a_tariff_with_no_gas_rate_costs_no_heating(app):
    """A tariff with an electricity rate and no gas rate: the cooling is costed in the tariff's currency, the
    heating is not, and the row says so (before: gas at 0.035 'assumed', in USD on a EUR tariff)."""
    got = _pricer(app, {"currency": "EUR", "energy_rate": 0.2}).per_hour("ahu_heat_cool", _id(app, "s2.ahu1"), _id(app, "s2"), SPAN)
    assert got["currency"] == "EUR" and "USD" not in got["basis"] and "gas 0.035" not in got["basis"], got
    assert set(got["streams"]) == {"cool"}, got
    assert "heat: not costed, the tariff has no gas_rate" in got["partial"] and "USD" not in got["basis"], got
    only_heat = _pricer(app, {"currency": "EUR", "energy_rate": 0.2}).per_hour("boiler_warm_weather", _id(app, "s2.blr1"),
                                                                              _id(app, "s2"), SPAN)
    assert only_heat["cost_per_hour"] is None and only_heat["not_costed"].startswith("no rate in the site's tariff")


def test_cost_is_over_the_hours_in_fault_and_a_stream_counts_once(app):
    """Two faults on S2 AHU-1 that both cost its cooling, overlapping for 2 of their 4 hours: AHU not using free
    cooling (a quarter of the cooling) and discharge air off setpoint (a tenth). No rating, so the stated 350 kW
    air handler; COP 3.5; 0.10 EUR/kWh: 2.50 and 1.00 an hour. Each is costed over its own hours only (not a
    year); in the overlap the cooling is the free-cooling fault's: 4 h x 2.50 = 10.00 and 2 h x 1.00 = 2.00
    (before: 4.00, the same cooling twice). Its cooling valve reads open throughout: cooling is priced only while
    its command reads on (#618)."""
    from baler.single import faults

    t = T0.timestamp()
    _write(app, [("s2.ahu1.ccv", 30.0, T0 + k * STEP) for k in range(-4, 30)])
    rows = [("econ", U + "s2.ahu1.ccv", t, t + 4 * 3600, 1), ("dat", U + "s2.ahu1.dat", t + 2 * 3600, t + 6 * 3600, 1)]
    rules = {"econ": {"name": "AHU not using free cooling", "pack_rule": "ahu_econ_missed"},
             "dat": {"name": "AHU discharge air off setpoint", "pack_rule": "ahu_dat_sp"}}
    p = _pricer(app, {"currency": "EUR", "energy_rate": 0.1})
    f = faults.summarize(app, rows, t, t + 86400, rules, pricer=p)
    by = {r["rule_id"]: r for r in f["rows"]}
    assert by["econ"]["cost_per_hour"] == pytest.approx(2.5) and by["dat"]["cost_per_hour"] == pytest.approx(1.0)
    assert by["econ"]["cost"] == pytest.approx(10.0) and by["dat"]["cost"] == pytest.approx(2.0), by
    assert by["dat"]["cost_shared_with"] == ["AHU not using free cooling"] and "cost_shared_with" not in by["econ"]
    assert f["totals"]["cost"] == pytest.approx(12.0) and f["totals"]["currency"] == "EUR"
    assert "_iv" not in by["econ"] and "_streams" not in by["econ"]


def test_equipment_identity_and_currency_per_site(app):
    """Fixture (passed before): two equips named alike on two sites are two rows, each in its own site's
    currency, and the total is per currency, never one sum."""
    from baler.single import faults

    t = T0.timestamp()
    _write(app, [(f"{u}.ccv", 30.0, T0 + k * STEP) for u in ("s1.ahu1", "s2.ahu1") for k in range(-4, 8)])  # #618
    rows = [("x", U + "s1.ahu1.ccv", t, t + 3600, 1), ("x", U + "s2.ahu1.ccv", t, t + 3600, 1)]
    p = _pricer(app, {"currency": "EUR", "energy_rate": 0.1})
    p._tariff[_id(app, "s1")] = {"currency": "USD", "energy_rate": 0.1}
    f = faults.summarize(app, rows, t, t + 86400, {"x": {"name": "x", "pack_rule": "ahu_dat_sp"}}, pricer=p)
    got = sorted((r["equip"], r["currency"]) for r in f["rows"])
    assert got == [(_id(app, "s1.ahu1"), "USD"), (_id(app, "s2.ahu1"), "EUR")], got
    # S1 is a hospital: its finding is a health and safety one, with no cost (health_safety), so the total is
    # S2's alone, in EUR; fault totals per currency are tested in test_single_demo (USD and CAD)
    by = {r["equip"]: r for r in f["rows"]}
    assert by[_id(app, "s1.ahu1")]["finding_class"] == "health and safety" and by[_id(app, "s1.ahu1")]["cost"] is None
    assert f["totals"]["currency"] == "EUR" and f["totals"]["cost"] == by[_id(app, "s2.ahu1")]["cost"]


# ---------------------------------------------------------------- trends too coarse to judge


def test_a_trend_too_coarse_for_hunting_says_so(app):
    """A VAV damper trended every 15 minutes can't show hunting: the replay says which points it couldn't judge
    and why (before: nothing, read as "no fault")."""
    from baler.single import alarms, rule_packs

    _write(app, [("s1.ahu2.vav01.dmp", 40.0 + (i % 2) * 20, DAY[0] + i * STEP) for i in range(4 * 48)])
    rule = {"id": "h", "form": "frame", "pack_rule": "vav_damper_hunting", **rule_packs.RULES["vav_damper_hunting"]}
    res = alarms.replay(app, rule, DAY[0].timestamp(), DAY[1].timestamp(), step_s=900)
    assert res["ok"], res
    coarse = {k.split("~2F")[-1]: v for k, v in res["too_coarse"].items()}
    assert "too coarse" in coarse["s1.ahu2.vav01.dmp"], coarse


def test_five_minute_data_is_not_fast_enough_for_hunting(app):
    """The pack browser's count: a 5-minute trend shows periods of 20 minutes and longer, so it is "partial", not
    "fast" (before: anything at 5 minutes or less was fast); a 15-second trend is fast."""
    from baler.single import rule_packs

    now = datetime.now(UTC).replace(microsecond=0)
    rows = [("s1.ahu2.vav02.dmp", 50.0, now - timedelta(minutes=5 * i)) for i in range(288)]
    rows += [("s1.ahu2.vav03.dmp", 50.0, now - timedelta(seconds=15 * i)) for i in range(2000)]
    _write(app, rows)
    assert rule_packs.coverage(app, 'bid=="s1.ahu2.vav02.dmp"')["fast"] == 0
    assert rule_packs.coverage(app, 'bid=="s1.ahu2.vav02.dmp"').get("partial") == 1
    assert rule_packs.coverage(app, 'bid=="s1.ahu2.vav03.dmp"')["fast"] == 1


def test_equipment_ratings_are_read_in_their_own_units(app):
    """S2 AHU-1's design airflow is 10,000 L/s: 21,189 cfm, 21.2 kW of fan at 1 W/cfm (before: read as 10,000 cfm,
    10 kW). S2 AHU-2's cooling capacity of 100 with no unit is not taken for 100 kW (before: it was); the stated
    default is used, and says so."""
    p = _pricer(app, {"currency": "EUR", "energy_rate": 0.1})
    kw, note = p.size(_id(app, "s2.ahu1"), "fan", [])
    assert kw == pytest.approx(21.189, abs=0.01) and "21,189 cfm" in note, note
    kw, note = p.size(_id(app, "s2.ahu2"), "cool", [])
    assert note.startswith("no rating"), note


def test_the_live_judging_rule_holds_on_the_audit_sites(app):
    """The engine's live-judging rule, checked from the stored readings (tests/live_judging_oracle.py): every pack
    rule live at the moments S1 AHU-1's fan stops (18:00 New York, plus 5 and 14 minutes), in the data gap and after
    the data ends. (a) No point is in fault with its gate off, or on an input whose reading is not valid then; (b)
    every fault the oracle's reference finds from the stored readings fired (round 5: two-sided)."""
    import live_judging_oracle as oracle

    at = oracle.gate_changes(app, T0, T1, limit=3) + [GAP[0] + timedelta(hours=3), T1 + timedelta(minutes=30),
                                                     T1 + timedelta(hours=3)]
    assert len(at) >= 6
    bad = [v for t in at for v in oracle.violations(app, t)]
    assert not bad, bad[:20]
    missed = [v for t in at for v in oracle.missed(app, t)]
    assert not missed, missed[:20]
