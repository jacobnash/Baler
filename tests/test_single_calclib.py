"""Calculations step 7: the library pack of starter calcs (baler.single.calc_library), on the demo site.

Every template is an ordinary calc: it parses and saves as one typed in the editor would, its units are checked
at binding, and one whose points a site lacks says so and is not installed. Installed on the demo year
(baler.single.demo, the hospital plus the office and the school), each one's values are checked against what the
demo's control sequence and planted faults imply, worked by hand in each test's docstring.

Hand values (exact, or to the noise the demo draws):
    heat_valve_cycles   AHU-2's heating valve stuck at 40 % (May 18 to Jun 8): one opening every weekday, none at
                        weekends
    starts_a_day        boiler 1 short cycling all of Dec 10: 95 starts; chiller 1 cycling Dec 3: 24
    fan_run_hours       the schedule: 14.00 h every weekday, 0 at weekends
    econ_hours          AHU-3's damper stuck at minimum (Apr 13 to May 11): 0.00 h every day
    zone_comfort        zones held at 72 °F through occupancy: 100 % every weekday; none for VAV-1-03's silent week
    coil_air_dt         fan off, both sensors read return air less 1 and less 3 °F: 2.0 Δ°F every night
    chw_dt              chiller 2 staging on Dec 4: 7.00 Δ°F in every quarter hour it runs throughout
    vav_airflow_pct     flow is its setpoint times (1 + 3 % noise): 100 % on average, spread about 3 %
    meter_kwh           a weekend day in June is 240 kW base load all day: 5,760 kWh; every day is a quarter of
                        its 96 kW readings added (the register counts kW × ¼ h)
    eui                 the register's rise over Feb to Nov, over 90,000 ft² (and the school's 5,500 m² in ft²)
    kwh_per_cdd         July's kWh over July's cooling degree days from the weather station's daily means
Sanity bounds only:
    meter_peak_kw       a weekend's peak is the 240 kW base plus the largest of 96 draws of 6 kW noise: 245 to 265
    chw_tons            no demo chiller has a flow point: worked on a small site of its own instead (200 tons)
"""

from __future__ import annotations

import itertools
import time
from datetime import datetime, timezone

import numpy as np
import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

from baler.single import calc_engine, calc_library, calcs, kpis
from baler.single import history as hist

WHO = "admin@example.com"
IANA = "America/New_York"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = datetime(2026, 12, 16, tzinfo=timezone.utc)  # past the 1-minute fortnight (Dec 1 to 15)
NOW_MS = int(END.timestamp() * 1000) + 12 * 3_600_000
DEMO = "urn:point:haystack/demo/"


def backfill(app, cid: int, now_ms: int = NOW_MS) -> dict:
    """Run the engine on one calc until it has caught up (one pass does the demo year), as the next passes would."""
    for _ in range(20):
        r = calc_engine.tick(app, now_ms, only=cid)[0]
        assert r["error"] is None, r
        if not r.get("behind"):
            return r
    raise AssertionError(f"calc {cid} still behind")


@pytest.fixture(scope="module")
def year(tmp_path_factory):
    from baler.single import demo
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("calclib") / "data", graph_in_memory=True)
    demo.build(app, START, END)
    ids, secs = {}, {}
    for key in calc_library.TEMPLATES:
        if key == "chw_tons":  # fits nothing here (test_a_template_that_fits_nothing_is_not_installed)
            continue
        t0 = time.time()
        ids[key] = calc_library.install(app, key, WHO)["id"]
        backfill(app, ids[key])
        secs[key] = round(time.time() - t0, 2)
    print("install and backfill, s:", secs, "total", round(sum(secs.values()), 1))
    yield app, ids
    app.close()


def out(app, cid: int, bid: str) -> pd.Series:
    """The calc's stored output for one demo equip or site (bid), in the site's zone."""
    d = calcs.get(app, cid)["definition"]
    row = next(r for r in calcs.bind(app, d, cid)["bound"] if r["target"].endswith(":" + bid))
    with app.pool.connection() as conn:
        t, v = hist.read_arrays(conn, row["output"])
    return pd.Series(v, index=pd.to_datetime(t, unit="ms", utc=True).tz_convert(IANA))


def raw(app, bid: str) -> pd.Series:
    with app.pool.connection() as conn:
        t, v = hist.read_arrays(conn, DEMO + bid)
    return pd.Series(v, index=pd.to_datetime(t, unit="ms", utc=True).tz_convert(IANA))


def weekdays(s: pd.Series) -> pd.Series:
    return s[s.index.day_of_week < 5]


def weekends(s: pd.Series) -> pd.Series:
    return s[s.index.day_of_week >= 5]


# ------------------------------------------------------------------ the templates are ordinary calcs

def test_every_template_is_an_ordinary_calc_with_its_needs_unit_and_shape():
    assert 12 <= len(calc_library.TEMPLATES) <= 14
    for key, t in calc_library.TEMPLATES.items():
        d = calcs.parse(calc_library.definition(key))  # what POST /calcs takes, unchanged
        assert d["shape"] in calcs.SHAPES and t["description"] and t["targets"], key
        assert set(t["needs"]) == set(t["inputs"]), f"{key}: every input says what it needs"
        assert t["unit"] is None or d["unit"] == t["unit"], key
        calc_engine.check_reach(d)


def test_the_library_says_what_fits_the_demo_and_what_is_missing(year):
    app, _ids = year
    says = {k: calc_library.fit(app, k)["says"] for k in calc_library.TEMPLATES}
    assert says == {
        "vav_airflow_pct": "fits 20 equips here", "coil_air_dt": "fits 6 equips here", "chw_dt": "fits 2 equips here",
        "chw_tons": "fits no equips here; needs chilled water flow sensor", "fan_run_hours": "fits 6 equips here",
        "heat_valve_cycles": "fits 6 equips here", "starts_a_day": "fits 4 equips here", "econ_hours": "fits 6 equips here",
        "zone_comfort": "fits 20 equips here", "meter_kwh": "fits 3 equips here", "meter_peak_kw": "fits 3 equips here",
        "eui": "fits 3 sites here", "kwh_per_cdd": "fits 3 sites here"}
    lib = {t["key"]: t for t in calc_library.library(app)}
    assert lib["chw_tons"]["installed"] is None and lib["vav_airflow_pct"]["installed"] == year[1]["vav_airflow_pct"]
    assert lib["eui"]["unit_shown"] == "kWh/ft²" and lib["kwh_per_cdd"]["unit_shown"] == "kWh/CDD(°F, each site's base)"
    assert lib["starts_a_day"]["unit_shown"] == "count" and lib["fan_run_hours"]["unit_shown"] == "hr"


def test_a_template_that_fits_nothing_is_not_installed_and_one_installed_is_not_installed_twice(year):
    app, ids = year
    before = len(calcs.all_calcs(app))
    with pytest.raises(calc_library.NotInstalled, match="fits no equips here; needs chilled water flow sensor"):
        calc_library.install(app, "chw_tons", WHO)
    with pytest.raises(calc_library.NotInstalled, match=f"already installed as calc {ids['fan_run_hours']}"):
        calc_library.install(app, "fan_run_hours", WHO)
    with pytest.raises(calcs.NotFound):
        calc_library.install(app, "nope", WHO)
    assert len(calcs.all_calcs(app)) == before


def test_each_installed_calc_is_the_template_as_a_calc_and_computed_every_target(year):
    app, ids = year
    for key, cid in ids.items():
        c = calcs.get(app, cid)
        assert c["definition"] == calcs.parse(calc_library.definition(key)), key
        # "slow" is a computed calc whose refresh took over 5 s: it happens on a loaded CI runner and is not an error
        assert c["status"]["state"] in ("ok", "slow") and c["status"]["error"] is None, (key, c["status"])
        assert c["versions"][0]["note"] == f"from the library ({key})"
        with app.pool.connection() as conn:
            n = conn.execute("SELECT count(DISTINCT target) FROM calc_spans WHERE calc_id = ?", (cid,)).fetchone()[0]
        assert n == calc_library.fit(app, key)["fits"], key


# ------------------------------------------------------------------ hand values on the demo year

def test_heat_valve_cycles_find_the_stuck_valve(year):
    """AHU-2's heating valve is stuck at 40 % from May 18 to Jun 8 (local). In late spring it is 60 °F or more
    outside at night, so the freeze-protect opening is 0 and the valve shuts with the fan at 19:00; at 05:00 the fan
    starts and the valve goes back to 40 %. One opening past 5 % each weekday (15 of them), none at weekends."""
    app, ids = year
    s = out(app, ids["heat_valve_cycles"], "d1.ahu2")["2026-05-18":"2026-06-07"]
    assert len(s) == 21 and (weekdays(s) == 1).all() and len(weekdays(s)) == 15 and (weekends(s) == 0).all()


def test_starts_a_day_count_the_planted_short_cycling(year):
    """Boiler 1 on Dec 10: 8 minutes on, 7 off from 00:00, 96 cycles of 15 minutes. It was already running at
    midnight (December, under 60 °F), so the first cycle is no start: 95. On Dec 11 its normal run comes back at
    00:00 from an off minute: 1. Chiller 1 on Dec 3, 13:00 to 17:00: 4 minutes on, 6 off, 24 cycles, from off (no
    cooling load in December): 24, and no other start that day."""
    app, ids = year
    b = out(app, ids["starts_a_day"], "d1.blr1")
    assert b["2026-12-10"].sum() == 95 and b["2026-12-11"].sum() == 1
    assert out(app, ids["starts_a_day"], "d1.ch1")["2026-12-03"].sum() == 24


def test_fan_run_hours_follow_the_schedule(year):
    """Fans run weekdays 05:00 to 19:00: 14 hours, at 15-minute and 1-minute samples alike; at weekends none. The data
    runs from Dec 31 19:00 local (2026-01-01 UTC) to Dec 15 19:00 local: the evening before and the last day are left
    out (the last day's final quarter hour has no closing sample: 13.75 h)."""
    app, ids = year
    for a in range(1, 5):
        s = out(app, ids["fan_run_hours"], f"d1.ahu{a}")["2026-01-01":"2026-12-14"]
        assert len(s) == 348 and (weekdays(s) == 14.0).all() and (weekends(s) == 0.0).all(), a


def test_economizer_hours_are_none_while_the_damper_is_stuck(year):
    """AHU-3's outside air damper is stuck at its 20 % minimum from Apr 13 to May 11: never past 25 %, so 0.00 free
    cooling hours every day of it. AHU-1, the same weather, economizes most weekdays then (a sanity check only)."""
    app, ids = year
    s = out(app, ids["econ_hours"], "d1.ahu3")["2026-04-13":"2026-05-10"]
    assert len(s) == 28 and (s == 0.0).all()
    assert weekdays(out(app, ids["econ_hours"], "d1.ahu1")["2026-04-13":"2026-05-10"]).mean() > 8


def test_zone_comfort_is_whole_while_occupied_and_absent_when_the_sensor_is_silent(year):
    """Zones are held at 72 °F while fans run. The fan starts an hour before occupancy, so by 06:00 a 45-minute lag
    has closed all but e^(-4/3) of the night's float (at most 4 °F): about 1 °F, inside the 2 °F band, and the noise
    (σ 0.15 °F) never reaches it. So 100 % of occupied time in band every weekday, for all 20 zones; no value at
    weekends (no occupied time). VAV-1-03's sensor stops for Nov 2 to 9: no value those five weekdays, not 0 %."""
    app, ids = year
    for a in range(1, 5):
        for v in range(1, 6):
            s = out(app, ids["zone_comfort"], f"d1.ahu{a}.vav{v:02d}")
            assert (s == 100.0).all() and len(weekends(s)) == 0
            assert len(s) == (244 if (a, v) == (1, 3) else 249), (a, v)
    assert out(app, ids["zone_comfort"], "d1.ahu1.vav03")["2026-11-02":"2026-11-08"].empty


def test_coil_air_dt_with_the_fan_off(year):
    """With the fan off, mixed air reads return air less 1 °F and discharge air return air less 3 °F (each with
    noise of σ 0.3 °F): 2.0 Δ°F every night. Over a year of nights the mean is 2.00 within 0.05."""
    app, ids = year
    s = out(app, ids["coil_air_dt"], "d1.ahu2")
    night = s[s.index.hour < 4]
    assert len(night) > 5000 and night.mean() == pytest.approx(2.0, abs=0.05)


def test_chilled_water_dt_while_the_chiller_runs(year):
    """On Dec 4, 08:00 to 18:00, chiller 2 stages 45 minutes on, 20 off; running, its return is its supply plus
    7 °F exactly (demo._run). Every quarter hour it runs throughout reads 7.00 Δ°F."""
    app, ids = year
    s = out(app, ids["chw_dt"], "d1.ch2")["2026-12-04 08:00":"2026-12-04 17:45"]
    run = raw(app, "d1.ch2.run")["2026-12-04 08:00":"2026-12-04 17:59"].resample("15min").min()
    full = run[run == 1].index
    assert len(full) >= 20 and (s[full].round(2) == 7.0).all()


def test_vav_airflow_tracks_its_setpoint(year):
    """Flow is its setpoint × (1 + noise of 3 %) + 3 cfm of noise: 100 % on average, spread about 3 %. Values only
    while the setpoint is above zero (weekdays 05:00 to 19:00: 14 h × 4 × 249 days = 13,944 quarter hours)."""
    app, ids = year
    s = out(app, ids["vav_airflow_pct"], "d1.ahu2.vav04")
    assert len(s) == 13944 and s.mean() == pytest.approx(100, abs=0.5) and 2 < s.std() < 4.5


def test_meter_kwh_a_day(year):
    """The register adds kW × ¼ h each step, so a day's kWh is a quarter of its 96 kW readings added (to the
    register's 0.01 kWh rounding). A reading closes the quarter before it (00:00 closes 23:45-24:00 the day before),
    as the Energy view counts it: a day's readings are 00:15 to 24:00 (trust-fix h; before, each day took the
    previous day's last quarter). At a June weekend nothing runs but the 240 kW base load: 5,760 kWh, within the
    noise (6 kW a reading: about 15 kWh a day)."""
    app, ids = year
    s = out(app, ids["meter_kwh"], "d1.mtr1")["2026-06-01":"2026-06-28"]
    kw = raw(app, "d1.mtr1.kw")["2026-06-01":"2026-06-29"]
    kw.index = kw.index - pd.Timedelta(minutes=15)  # each reading at the start of the quarter it closes
    assert (s - (kw.resample("1D").sum() / 4)["2026-06-01":"2026-06-28"]).abs().max() < 0.1
    assert len(weekends(s)) == 8 and (weekends(s) - 5760).abs().max() < 60


def test_meter_peak_kw_a_day_sanity(year):
    """Sanity bound only: a weekend's peak is the 240 kW base plus the largest of 96 draws of 6 kW noise (about
    2.5 σ): between 245 and 265 kW, all year; a weekday's peak is above 500 kW (base, occupancy and fans)."""
    app, ids = year
    s = out(app, ids["meter_peak_kw"], "d1.mtr1")["2026-01-01":"2026-12-14"]
    assert weekends(s).between(245, 265).all() and (weekdays(s) > 500).all()
    k = kpis.kpi(app, "Meter peak kW a day", "2026-06-01..2026-06-30", now=END)
    hosp = next(r for r in k["sites"] if r["site"].endswith(":d1"))
    assert hosp["value"] == s["2026-06-01":"2026-06-30"].max()  # worst day of the period: its peak


def test_eui_is_the_registers_rise_over_the_area(year):
    """Feb 1 to Nov 30 (local): the hospital's register rose by its kWh; over 90,000 ft² that is its EUI for those
    ten months. The KPI counts by the Energy page's program, which integrates kW where the register adds it: the two
    agree within 0.1 %. The school's 5,500 m² is 59,201.5 ft²."""
    app, _ids = year
    k = kpis.kpi(app, "Energy use intensity", "2026-02-01..2026-11-30", now=END)
    assert k["value_unit"] == "kWh/ft²"
    got = {r["site"].rsplit(":", 1)[-1]: r["value"] for r in k["sites"]}
    for site, area in (("d1", 90000), ("d3", 5500 / 0.09290304)):
        reg = raw(app, f"{site}.mtr1.kwh").tz_convert("UTC")
        tz = IANA if site == "d1" else "America/Toronto"
        a, b = pd.Timestamp("2026-02-01", tz=tz), pd.Timestamp("2026-12-01", tz=tz)
        rise = reg[reg.index < b].iloc[-1] - reg[reg.index < a].iloc[-1]
        assert got[site] == pytest.approx(rise / area, rel=1e-3), site


def test_kwh_per_cooling_degree_day(year):
    """July: the hospital's kWh (the meter's days) over its cooling degree days, each day's mean outside air (the
    weather station carries AHU-1's outside air) less 65 °F where above it."""
    app, ids = year
    kwh = out(app, ids["meter_kwh"], "d1.mtr1")["2026-07-01":"2026-07-31"].sum()
    oat = raw(app, "d1.ahu1.oat")["2026-07-01":"2026-07-31"].resample("1D").mean()
    cdd = (oat - 65).clip(lower=0).sum()
    k = kpis.kpi(app, "kWh per cooling degree day", "2026-07-01..2026-07-31", now=END)
    hosp = next(r for r in k["sites"] if r["site"].endswith(":d1"))
    assert cdd > 100 and hosp["value"] == pytest.approx(kwh / cdd, rel=2e-3)


# ------------------------------------------------------------------ units at binding, on a site of its own

def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if isinstance(v, str) and v.startswith("@") else v
    return out


def _pt(i, equip, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@x", tz="New_York",
                **dict.fromkeys(markers, True))


FLOW, SP = ("discharge", "air", "flow", "sensor"), ("discharge", "air", "flow", "sp")
CHW = ("chilled", "water", "flow", "sensor")
RET, SUP = ("entering", "chilled", "water", "temp", "sensor"), ("leaving", "chilled", "water", "temp", "sensor")
SMALL = [
    _rec("x", site=True, tz="New_York", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
    _rec("v1", equip=True, vav=True, siteRef="@x"), _pt("v1.f", "v1", "L/s", *FLOW), _pt("v1.s", "v1", "L/s", *SP),
    _rec("v2", equip=True, vav=True, siteRef="@x"), _pt("v2.f", "v2", "%", *FLOW), _pt("v2.s", "v2", "cfm", *SP),
    _rec("v3", equip=True, vav=True, siteRef="@x"), _pt("v3.s", "v3", "cfm", *SP),
    _rec("c1", equip=True, chiller=True, siteRef="@x"), _pt("c1.f", "c1", "gal/min", *CHW),
    _pt("c1.r", "c1", "°F", *RET), _pt("c1.s", "c1", "°F", *SUP),
    _rec("c2", equip=True, chiller=True, siteRef="@x"), _pt("c2.f", "c2", "L/s", *CHW),
    _pt("c2.r", "c2", "°C", *RET), _pt("c2.s", "c2", "°C", *SUP),
    _rec("m1", equip=True, meter=True, elec=True, siteRef="@x"), _pt("m1.e", "m1", "kWh", "elec", "energy", "sensor"),
    _rec("m2", equip=True, meter=True, elec=True, siteRef="@x", submeterOf="@m1"),
    _pt("m2.e", "m2", "kWh", "elec", "energy", "sensor"),
    _rec("a1", equip=True, ahu=True, siteRef="@x"),
    {k: v for k, v in _pt("a1.fan", "a1", None, "discharge", "air", "fan", "run", "sensor").items() if k != "unit"}
    | {"kind": "Bool"},
    _pt("a1.oad", "a1", "%", "outside", "air", "damper", "cmd"),
]
X = "urn:point:haystack/site/"
# hourly over two days: v1 at half its setpoint; c1 480 gpm across 54 / 44 °F; c2 the same in L/s and °C
VALUES = {"v1.f": 100.0, "v1.s": 200.0, "c1.f": 480.0, "c1.r": 54.0, "c1.s": 44.0,
          "c2.f": 480 * 0.0630901964, "c2.r": (54 - 32) / 1.8, "c2.s": (44 - 32) / 1.8}
T0 = datetime(2026, 6, 1, 4, tzinfo=timezone.utc)


def test_a_submeter_is_not_summed_with_its_main_meter(small):
    """m2 is a submeter of m1 (submeterOf): the site's kWh is m1's, so only m1 is a target."""
    for key in ("meter_kwh", "meter_peak_kw"):
        assert [r["dis"] for r in calcs.bind(small, calcs.parse(calc_library.definition(key)))["bound"]] == ["M1"], key


def test_economizer_hours_line_up_inputs_on_different_intervals(small):
    """AHU a1's fan status is trended every 15 minutes and runs 08:00 to 18:00; its damper is trended every minute,
    at 50 % all day. Free cooling 10 h: the minute-by-minute damper doesn't cut the fan's reading to 4 minutes."""
    day = datetime(2026, 6, 2, 4, tzinfo=timezone.utc)  # local midnight, New York
    rows = [(X + "a1.fan", 8 <= q / 4 < 18, day + pd.Timedelta(minutes=15 * q), None) for q in range(96)]
    rows += [(X + "a1.oad", 50.0, day + pd.Timedelta(minutes=m), "%") for m in range(1440)]
    with small.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    r = calc_library.install(small, "econ_hours", WHO)
    backfill(small, r["id"], int((day + pd.Timedelta(days=1, hours=1)).timestamp() * 1000))
    with small.pool.connection() as conn:
        _t, v = hist.read_arrays(conn, calcs.output_uri(r["id"], "urn:equip:haystack:site:a1"))
    assert list(v) == [10.0]


def test_a_gap_in_a_valve_or_run_status_starts_no_cycle(small):
    """A masked or unknown reading is not "off": a valve at 40 % with an unknown hour between is one opening, not two.
    The state is worked as the expression works it, over a series with a NaN gap."""
    t = pd.date_range("2026-06-02 00:00", periods=6, freq="1h", tz=IANA)
    valve = pd.Series([0, 40, np.nan, 40, 40, 0], index=t)
    ns = {"valve": valve, "open_above": 5, "pd": pd, "np": np}
    exec(calc_library.TEMPLATES["heat_valve_cycles"]["expr"], ns)  # noqa: S102 - the template's own code, as the worker runs it
    assert list(ns["result"]) == [1.0]


@pytest.fixture
def small(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in SMALL], "site")
    with a.pool.connection() as conn:
        hist.write_point_values(conn, [(X + p, v, T0 + pd.Timedelta(hours=h), None) for p, v in VALUES.items()
                                       for h in range(48)])
    yield a
    a.close()


SMALL_NOW = int((T0 + pd.Timedelta(hours=49)).timestamp() * 1000)


def test_units_are_converted_or_refused_at_binding(small):
    """v1's flow and setpoint are in L/s: converted to cfm, the ratio is 50 %. v2's flow is in %: not a flow, so v2
    is left out with the reason, and so is v3, which has no flow point. The template fits 1 of 3 and is installed
    for that one; the others are listed."""
    f = calc_library.fit(small, "vav_airflow_pct")
    assert f["says"] == ("fits 1 of 3 equips here; needs discharge air flow sensor, discharge air flow sensor in cfm "
                         "or a unit that converts to it")
    why = {x["dis"]: x["problems"] for x in f["left_out"]}
    assert why == {"V2": ["flow: V2.F is in %, not convertible to cfm"],
                   "V3": ["no point for flow (discharge and air and flow and sensor)"]}
    r = calc_library.install(small, "vav_airflow_pct", WHO)
    assert r["fit"]["fits"] == 1 and r["calc"]["id"] == r["id"] and "backfills on the next pass" in r["says"]
    backfill(small, r["id"], SMALL_NOW)
    with small.pool.connection() as conn:
        _t, v = hist.read_arrays(conn, calcs.output_uri(r["id"], "urn:equip:haystack:site:v1"))
    assert len(v) == 48 and set(np.round(v, 1)) == {50.0}  # a bucket for each hourly reading


def test_chilled_water_tons_from_flow_and_dt_in_either_unit_system(small):
    """480 gpm across a 10 °F ΔT: 480 × 10 / 24 = 200 tons. Chiller 2 reports the same in L/s and °C (30.28 L/s,
    12.22 and 6.67 °C): converted at binding, it is 200 tons too."""
    r = calc_library.install(small, "chw_tons", WHO)
    assert r["fit"]["says"] == "fits 2 equips here"
    backfill(small, r["id"], SMALL_NOW)
    for c in ("c1", "c2"):
        with small.pool.connection() as conn:
            _t, v = hist.read_arrays(conn, calcs.output_uri(r["id"], f"urn:equip:haystack:site:{c}"))
        assert len(v) == 48 and set(np.round(v, 1)) == {200.0}, c


# ------------------------------------------------------------------ the routes

@pytest.fixture
def server(small):
    import threading

    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    for role in ("viewer", "operator", "admin"):
        small.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    srv = make_server(small, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(role):
        tok = requests.post(base + "/auth/login", json={"email": f"{role}@example.com", "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield requests, base, hdr
    srv.shutdown()
    srv.server_close()


def test_get_the_library_with_fits_and_no_expressions_for_a_viewer(server):
    requests, base, hdr = server
    lib = requests.get(base + "/calcs/library", headers=hdr("admin")).json()
    assert [t["key"] for t in lib] == list(calc_library.TEMPLATES)
    t = {x["key"]: x for x in lib}
    assert t["vav_airflow_pct"]["fit"]["fits"] == 1 and t["vav_airflow_pct"]["expr"].startswith("flow / sp")
    assert t["chw_tons"]["fit"]["says"] == "fits 2 equips here" and t["chw_tons"]["needs"]["flow"] == "chilled water flow sensor"
    v = requests.get(base + "/calcs/library", headers=hdr("viewer")).json()
    assert all("expr" not in x and "params" not in x for x in v) and v[0]["fit"] == lib[0]["fit"]
    assert requests.get(base + "/calcs/library").status_code == 401


def test_post_adds_one_for_an_admin_only_and_says_why_not(server, small):
    requests, base, hdr = server
    for role in ("viewer", "operator"):
        assert requests.post(base + "/calcs/library/chw_tons", headers=hdr(role), json={}).status_code == 403
    r = requests.post(base + "/calcs/library/chw_tons", headers=hdr("admin"), json={})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["calc"]["name"] == "Chilled water tons" and got["calc"]["definition"]["unit"] == "tonref"
    assert calcs.get(small, got["id"])["status"]["says"].startswith("not computed yet")  # the next pass backfills it
    again = requests.post(base + "/calcs/library/chw_tons", headers=hdr("admin"))
    assert again.status_code == 409 and f"already installed as calc {got['id']}" in again.json()["error"]
    none = requests.post(base + "/calcs/library/coil_air_dt", headers=hdr("admin"))
    assert none.status_code == 409 and none.json()["error"] == ("AHU air ΔT across the coils: fits no equips here; "
                                                                "needs discharge air temp sensor, mixed air temp sensor")
    assert requests.post(base + "/calcs/library/nope", headers=hdr("admin")).status_code == 404
    lib = {x["key"]: x for x in requests.get(base + "/calcs/library", headers=hdr("viewer")).json()}
    assert lib["chw_tons"]["installed"] == got["id"]


def test_an_installed_calc_is_copied_and_changed_like_any_other(small):
    """The library calc is an ordinary one: its definition, renamed and with a parameter changed, saves as a new
    calc."""
    cid = calc_library.install(small, "chw_tons", WHO)["id"]
    d = dict(calcs.get(small, cid)["definition"])
    d.update(name="Chilled water tons (copy)", expr="flow * (chwr - chws) / 24.0")
    copy = calcs.save(small, d, WHO)
    assert copy["id"] != cid and copy["state"] == "current"


# ------------------------------------------------------------------ in a real browser

def test_the_library_in_a_browser(tmp_path):
    """tests/e2e/single_ui_calclib.js: an admin opens the Library, sees what fits, adds one and opens it; a viewer
    sees the Library but can't add."""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from baler.single import demo
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    a = App(tmp_path / "d", graph_in_memory=True)
    demo.build(a, datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 8, tzinfo=timezone.utc), fast=False,
               sites=False)
    for role in ("viewer", "admin"):
        a.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    stop = threading.Event()

    def engine():  # what the browser adds, computed as the engine's next pass would
        while not stop.wait(1):
            for c in calcs.all_calcs(a):
                calc_engine.tick(a, only=c["id"])

    ticker = threading.Thread(target=engine, daemon=True)
    ticker.start()
    srv = make_server(a, "127.0.0.1", int(os.environ.get("BALER_CALCLIB_E2E_PORT", "8152")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_calclib.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 8, r.stdout
    finally:
        stop.set()
        ticker.join(30)  # not mid-pass when the app closes
        srv.shutdown()
        srv.server_close()
        a.close()


def _meter_app(tmp_path, name):
    from baler.haystack_import import import_records
    from baler.single.app import App

    def rec(i, **tags):
        return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(),
                **{k: ({"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]}
                       if isinstance(v, str) and v.startswith("@") else v) for k, v in tags.items()}}
    a = App(tmp_path / name, graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in (
        rec("m1", site=True, tz="New_York"), rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
        rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
            tz="New_York", elec=True, energy=True, sensor=True))], "site")
    return a


def test_meter_kwh_is_worked_out_incrementally_and_its_days_are_unchanged(tmp_path):
    """Review of 65a6f5f (low): labelling each rise at the reading before (pd.DatetimeIndex(e.index.to_series()
    .shift(1))) used calls the reach analyser didn't know, so "Meter kWh a day" recomputed its whole history every
    pass and Explain said it couldn't be analysed. Those are index operations, one label each, and the shift a lag
    like any other: the reach is the day's again. Its days are the same worked out as the readings arrive (every 6
    hours) as over the whole history at once, and equal the register's rises by the interval they close."""
    from zoneinfo import ZoneInfo

    d = calc_library.definition("meter_kwh")
    reach = calc_engine.reach_of(calcs.parse(d))
    assert not reach["whole"] and not reach["unbounded"] and reach["cal"] == "day", reach
    assert "can't be analysed" not in reach["says"], reach["says"]
    z = ZoneInfo(IANA)
    d0 = datetime(2026, 6, 1, tzinfo=z)
    reads, reg, t = [], 1000.0, d0
    while t <= d0 + pd.Timedelta(days=5):
        reads.append((t, reg))
        t += pd.Timedelta(minutes=15)
        reg += 1.0 + (t.hour % 5) * 0.25 + t.day * 0.1
    want: dict = {}
    for (_a, ra), (b, rb) in itertools.pairwise(reads):  # each rise on the day of the reading that closes it
        k = (b - pd.Timedelta(microseconds=1)).date()
        want[k] = want.get(k, 0.0) + rb - ra
    pt = "urn:point:haystack/site/m1.kwh"
    got = {}
    for how in ("whole", "as they arrive"):
        app = _meter_app(tmp_path, how.replace(" ", "-"))
        cid = calc_library.install(app, "meter_kwh", WHO)["id"]
        steps = [d0 + pd.Timedelta(days=5, hours=2)] if how == "whole" else \
            [d0 + pd.Timedelta(hours=6 * i) for i in range(1, 22)]
        done = 0
        for at in steps:
            new = [(x, v) for x, v in reads if x <= at][done:]
            with app.pool.connection() as conn:
                hist.write_point_values(conn, [(pt, v, x.astimezone(timezone.utc), "kWh") for x, v in new])
            done += len(new)
            backfill(app, cid, int((at + pd.Timedelta(minutes=5)).timestamp() * 1000))
        s = out(app, cid, "m1.m")
        got[how] = {k.date(): v for k, v in s.items()}
        app.close()
    assert got["whole"] == got["as they arrive"]
    assert len(got["whole"]) == 5
    assert all(abs(v - want[k]) < 0.051 for k, v in got["whole"].items()), (got["whole"], want)
