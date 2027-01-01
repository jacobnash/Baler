"""#476/#477/#478 review: a fault's cost, worked by hand and checked to the cent.

Every unit here is an air handler of 10,000 cfm with 350 kW of cooling: its fan 10 kW, the tenth of its cooling
350 x 10% / COP 3.5 = 10 kW. At the Toronto site's flat 0.10 CAD/kWh each is 1.00 CAD an hour. Occupancy, where
a unit has a sensor, is weekdays 08:00 to 18:00 Toronto, read hourly; an hourly reading stands 3 h (validity:
3 x its 1 h gap, above the 2 h floor), so a sensor's last reading stands 3 h past it and no longer.

H1 an occupancy reading is a number, a bool, a word (occupied/unoccupied, on/off, ...) or an enum's state; any
   other reading is no data, and one fault that can't be priced is "not costed: could not be priced", never a
   broken page.
H2 an hour with no usable occupancy reading (before the first, past a reading's validity) is neither priced nor
   called inside the schedule: the cost is a range, the known unoccupied hours to those plus the unknown ones.
H3 the cooling part counts the time its command reads on, readings held as validity holds them (a change-of-value
   point 24 h, then while its equipment reports), the reading before the period carried in.
H4 the per-day figure Today ranks by is the past 7 days' cost / 7.
M1 each hour is priced at the rate in force then, a share counted under another fault too.
M2 the formula's own arithmetic gives the figure.
M3/M5 the report says the hours priced, and the cost ranges a total leaves out.
L2 an open fault's text ends at the time it was worked out; L3 a role with rates hidden sees the figure and
   hours, never the rate. (L4, the energy cost naming only the months in it: test_single_energy_cost_label.)"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")

from baler.scope import EVERYTHING
from baler.single import energy, fault_cost, faults, site_calendar, validity
from baler.single import findings as fx
from baler.single import findings_morning as fm
from baler.single import history as hist

NOW = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc).timestamp()  # Monday noon in Toronto
H, D = 3600, 86400
TOR, SYD = ZoneInfo("America/Toronto"), ZoneInfo("Australia/Sydney")
AHU = {"equip": True, "ahu": True, "designAirFlow": (10000, "cfm"), "coolingCapacity": (350, "kW")}


def L(tz, *a) -> float:
    return datetime(*a, tzinfo=tz).timestamp()


def rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i)}
    for k, v in tags.items():
        if v is True:
            out[k] = {"_kind": "marker"}
        elif isinstance(v, str) and v.startswith("@"):
            out[k] = {"_kind": "ref", "val": v[1:]}
        elif isinstance(v, tuple):
            out[k] = {"_kind": "number", "val": v[0], "unit": v[1]}
        else:
            out[k] = v
    return out


def point(i, equip, site, tz, *markers, kind="Number", **tags):
    return rec(i, point=True, his=True, kind=kind, equipRef="@" + equip, siteRef="@" + site, tz=tz,
               **dict.fromkeys(markers, True), **tags)


def uri(i):
    return f"urn:point:haystack/rv/{i}"


def site_uri(i):
    return f"urn:equip:haystack:rv:{i}"


def occupied(tz):
    def f(t):
        lt = datetime.fromtimestamp(t, tz)
        return 1.0 if lt.weekday() < 5 and 8 <= lt.hour < 18 else 0.0
    return f


OCC = occupied(TOR)
# key: (dis, occupancy kind or None, cooling command: None, "polled" or "cov")
UNITS = {"tA": ("T-AHU-A", "Number", "polled"), "tD": ("T-AHU-D", "Number", None), "tE": ("T-AHU-E", "Number", None),
         "tF": ("T-AHU-F", "Number", None), "tG": ("T-AHU-G", "Number", None), "tH": ("T-AHU-H", "Bool", None),
         "tI": ("T-AHU-I", "Str", None), "tX": ("T-AHU-X", "Number", None), "tM": ("T-AHU-M", "Number", "polled"),
         "tQ": ("T-AHU-Q", "Number", "polled"), "u1": ("U1", "Number", "cov"), "u2": ("U2", "Number", "cov")}


def _build(app):
    from baler.haystack_import import import_records

    R = [rec("tor", site=True, tz="Toronto", dis="RV Toronto"), rec("syd", site=True, tz="Sydney", dis="RV Sydney")]
    for k, (dis, occ, cmd) in UNITS.items():
        R.append(rec(k, siteRef="@tor", dis=dis, **AHU))
        R.append(point(f"{k}.fan", k, "tor", "Toronto", "discharge", "air", "fan", "run", "sensor", dis=f"{dis} fan"))
        extra = {"enum": "unoccupied,occupied"} if k == "tX" else {}
        R.append(point(f"{k}.occ", k, "tor", "Toronto", "occupied", "sensor", kind=occ, dis=f"{dis} occupied", **extra))
        if cmd:
            R.append(point(f"{k}.ccmd", k, "tor", "Toronto", "cool", "cmd", unit="%", dis=f"{dis} cooling",
                           **({"hisMode": "cov"} if cmd == "cov" else {})))
    R.append(rec("sF", siteRef="@syd", dis="S-AHU-F", **AHU))
    R.append(point("sF.fan", "sF", "syd", "Sydney", "discharge", "air", "fan", "run", "sensor", dis="S-AHU-F fan"))
    R.append(point("sF.occ", "sF", "syd", "Sydney", "occupied", "sensor", dis="S-AHU-F occupied"))
    R.append(rec("sA", siteRef="@syd", dis="S-AHU-1", **AHU))
    R.append(point("sA.dat", "sA", "syd", "Sydney", "discharge", "air", "temp", "sensor", unit="°C", dis="S-AHU-1 DAT"))
    R.append(point("sA.oat", "sA", "syd", "Sydney", "outside", "air", "temp", "sensor", unit="°C", dis="S-AHU-1 OAT"))
    R.append(point("sA.ccmd", "sA", "syd", "Sydney", "cool", "cmd", unit="%", dis="S-AHU-1 cooling"))  # #618
    import_records(app.store, [oh.from_hayson(r) for r in R], "rv")
    with app.pool.connection() as c:
        for rid, name, flt, pack in (("r-fan", "AHU fan running around the clock", "fan and run and sensor", "ahu_fan_24h"),
                                     ("r-dat", "AHU discharge air off setpoint", "discharge and air and temp", "ahu_dat_sp"),
                                     ("r-econ", "AHU economizer missed", "outside and air and temp", "ahu_econ_missed")):
            c.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES (?,?,?,'x',0,?)",
                      (rid, name, flt, pack))
            c.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, 900)",
                      (rid, NOW - 200 * D, NOW + 30 * D))
    tor = energy.save_tariff(app, {"name": "Toronto flat", "energy_rate": 0.10, "currency": "CAD"})
    syd = energy.save_tariff(app, {"name": "Sydney TOU", "energy_rate": 0.20, "currency": "AUD",
                                   "tou": [{"days": "weekdays", "from": "14:00", "to": "20:00", "rate": 0.30}]})
    energy.assign(app, site_uri("tor"), tor["id"])
    energy.assign(app, site_uri("syd"), syd["id"])
    from baler import haystack_api as ha

    site_calendar.add(app, [{"site": ha.uri_to_ref(site_uri("tor")), "from": "2026-12-24", "to": "2026-12-26",
                             "kind": "holiday", "label": "Holidays"},
                            {"site": ha.uri_to_ref(site_uri("tor")), "from": "2026-11-11", "to": "2026-11-13",
                             "kind": "closed", "label": "Closure"}], "test")
    W = []

    def series(p, a, b, fn, step=H):
        W.extend((uri(p), fn(t), int(t * 1000), None) for t in range(int(a), int(b), step))

    wk = (L(TOR, 2026, 12, 7), L(TOR, 2026, 12, 14))  # Monday to Monday: 168 h, 50 occupied, 118 not
    windows = {"tA": wk, "tD": wk, "tG": wk, "tH": wk, "tI": wk, "tX": wk, "tQ": wk, "u1": wk, "u2": wk,
               "tE": (wk[0], L(TOR, 2026, 12, 21)), "tF": (wk[0], L(TOR, 2026, 12, 21)),
               "tM": (L(TOR, 2026, 10, 27), L(TOR, 2026, 12, 26))}
    for k in ("tA", "tH", "tI", "tX", "tQ", "u1", "u2"):
        fn = {"tH": lambda t: bool(OCC(t)), "tI": lambda t: "occupied" if OCC(t) else "unoccupied"}.get(k, OCC)
        series(f"{k}.occ", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 15), fn)
    series("tA.ccmd", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 15), lambda t: 100.0 if t < L(TOR, 2026, 12, 10, 12) else 0.0)
    series("tQ.ccmd", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 9, 12), lambda t: 100.0)  # its last reading Wed 11:00
    series("tD.occ", L(TOR, 2026, 12, 10), L(TOR, 2026, 12, 15), OCC)  # first reading Thu 00:00
    series("tE.occ", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 8, 19), OCC)  # last reading Tue 18:00, unoccupied
    series("tF.occ", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 8, 9), OCC)  # last reading Tue 08:00, occupied
    series("tG.occ", L(TOR, 2026, 12, 5), L(TOR, 2026, 12, 8, 12), OCC)  # to Tue 11:00 ...
    series("tG.occ", L(TOR, 2026, 12, 11, 12), L(TOR, 2026, 12, 15), OCC)  # ... and again from Fri 12:00
    series("tM.occ", L(TOR, 2026, 10, 25), L(TOR, 2026, 12, 27), OCC)
    series("tM.ccmd", L(TOR, 2026, 10, 25), L(TOR, 2026, 12, 27), lambda t: 100.0 if t < L(TOR, 2026, 11, 5) else 0.0)
    # change of value: U1 on at Mon 00:00, off at 01:00; U2 on once, the day before its fault, never changed
    W += [(uri("u1.ccmd"), 100.0, int(wk[0] * 1000), None), (uri("u1.ccmd"), 0.0, int((wk[0] + H) * 1000), None),
          (uri("u2.ccmd"), 100.0, int(L(TOR, 2026, 12, 6, 12) * 1000), None)]
    series("sF.occ", L(SYD, 2026, 12, 12), L(SYD, 2026, 12, 16), lambda t: 0.0)  # never occupied
    series("sA.ccmd", L(SYD, 2026, 11, 30), L(SYD, 2026, 12, 11), lambda t: 100.0)  # summer: cooling on (#618)
    with app.pool.connection() as c:
        hist.write_point_values(c, W)
    for k, (a, b) in windows.items():
        _fault(app, "r-fan", f"{k}.fan", a, b)
    _fault(app, "r-fan", "sF.fan", L(SYD, 2026, 12, 14, 12, 30), L(SYD, 2026, 12, 14, 16, 30))
    _fault(app, "r-dat", "sA.dat", L(SYD, 2026, 11, 30, 22), L(SYD, 2026, 12, 1, 3))
    _fault(app, "r-dat", "sA.dat", L(SYD, 2026, 12, 10, 13), L(SYD, 2026, 12, 10, 16))
    _fault(app, "r-econ", "sA.oat", L(SYD, 2026, 12, 10, 12), L(SYD, 2026, 12, 10, 18))
    fx.sync(app, NOW)


def _fault(app, rule, p, a, b):
    with app.pool.connection() as c:
        aid = c.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                        "(?,?,'m','warning',?,1) RETURNING id", (rule, uri(p), a)).fetchone()[0]
    fx.sync(app, a + H)
    with app.pool.connection() as c:
        c.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (b, aid))


@pytest.fixture(scope="module")
def est(tmp_path_factory):
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("est") / "data", graph_in_memory=True)
    _build(app)
    yield app
    app.close()


def costs(app) -> dict:
    return {f["equip_dis"] + ("" if f["rule_id"] == "r-fan" else " " + f["rule_id"]): f
            for f in fx.listing(app, EVERYTHING, None, "all", NOW)}


@pytest.fixture(scope="module")
def got(est):
    return costs(est)


# ------------------------------------------------------------------ H1: how a reading is read

def test_h1_an_occupancy_or_command_reading_is_a_number_a_bool_a_word_or_an_enum_state_else_no_data():
    s = fault_cost.state_of
    assert [s(1.0), s(0.0), s(100), s(0.4), s(True), s(False)] == [True, False, True, False, True, False]
    assert [s(w) for w in ("occupied", "Unoccupied", " ON ", "off", "true", "False", "active", "inactive")] == \
        [True, False, True, False, True, False, True, False]
    assert [s(1, ["unoccupied", "occupied"]), s(0, ["unoccupied", "occupied"]), s("1", ["unoccupied", "occupied"])] == \
        [True, False, True]
    # anything else is no data, never a guess and never an error
    assert [s("auto"), s(""), s("maybe"), s(float("nan")), s(5, ["unoccupied", "occupied"]), s(1, ["low", "high"]),
            s({"x": 1}), s(None)] == [None] * 8


def test_h1_a_bool_a_text_and_an_enum_occupancy_sensor_price_like_a_number(got):
    for unit in ("T-AHU-H", "T-AHU-I", "T-AHU-X"):
        c = got[unit]["cost"]  # 118 h unoccupied x the fan's 1.00 (no cooling command: the cooling left out)
        assert c["costed"] and c["cost"] == 118.0 and c["hours_priced"] == 118.0, (unit, c)


def test_h1_one_fault_that_cannot_be_priced_is_said_and_the_rest_of_the_page_is_served(est, monkeypatch, caplog):
    real = fault_cost.Pricer.off_schedule

    def boom(self, rule_key, equip, site, intervals):
        if equip and equip.endswith("tH"):
            raise ValueError("a reading Baler can't read")
        return real(self, rule_key, equip, site, intervals)

    monkeypatch.setattr(fault_cost.Pricer, "off_schedule", boom)
    got = costs(est)
    c = got["T-AHU-H"]["cost"]
    # the reason is logged, never shown
    assert not c["costed"] and c["why"] == "could not be priced", c
    assert got["T-AHU-I"]["cost"]["cost"] == 118.0 and got["T-AHU-A"]["cost"]["cost"] == 168.0
    assert "could not price r-fan" in caplog.text and "a reading Baler can't read" in caplog.text
    # fault history and the faults tile too
    rows = {r["equip_dis"]: r for r in faults.history(est, "2026-12-06..2026-12-15")["rows"]}
    assert rows["T-AHU-H"]["cost"] is None and rows["T-AHU-H"]["not_costed"].startswith("could not be priced")
    assert rows["T-AHU-A"]["cost"] == 168.0


# ------------------------------------------------------------------ H2: unknown hours make a range

@pytest.mark.parametrize("unit, lo, hi, unknown, first", [
    # D: no reading before Thu 00:00: Mon-Wed 72 h unknown; Thu-Sun 96 h known, 20 occupied: 76 h priced
    ("T-AHU-D", 76.0, 148.0, 72.0, False),
    # E: last reading Tue 18:00 (unoccupied) stands to 21:00: Mon 00:00-Tue 21:00 known, 45 h, 20 occupied: 25 h;
    # the other 291 of its 336 h unknown (more than half: said first)
    ("T-AHU-E", 25.0, 316.0, 291.0, True),
    # F: last reading Tue 08:00 (occupied) stands to 11:00: 35 h known, 13 occupied: 22 h; 301 h unknown
    ("T-AHU-F", 22.0, 323.0, 301.0, True),
    # G: readings to Tue 11:00 (standing to 14:00), again from Fri 12:00: 38 h known with 16 occupied, 60 h known
    # with 6 occupied: 22 + 54 = 76 h; Tue 14:00-Fri 12:00, 70 h, unknown
    ("T-AHU-G", 76.0, 146.0, 70.0, False)])
def test_h2_hours_with_no_occupancy_reading_are_a_range_worked_by_hand(est, got, unit, lo, hi, unknown, first):
    c = got[unit]["cost"]
    assert not c["costed"] and c["range"] == [lo, hi] and c["hours_unknown"] == unknown, c
    assert c.get("per_day") is None and c.get("per_year") is None  # nothing a day or a year from a range
    said = f"{unknown:,.3f} h with no occupancy data, priced only in the higher figure"
    assert said in c["why"], c["why"]
    assert c["why"].startswith(f"{unknown:,.3f} of ") == first, c["why"]
    # fault history: the same range, left out of the total and said beside it
    a, b = (datetime.fromtimestamp(x, TOR).date() for x in (got[unit]["cost"]["period"]["start"],
                                                           got[unit]["cost"]["period"]["end"] - 1))
    rows = {r["equip_dis"]: r for r in faults.history(est, f"{a}..{b}")["rows"]}
    assert rows[unit]["cost"] is None and rows[unit]["cost_range"] == [lo, hi], rows[unit]


# ------------------------------------------------------------------ H3: the cooling part

@pytest.mark.parametrize("unit, cost, cooling_h, measured", [
    # A: cooling command 100 hourly to Thu 11:00, then 0: on Mon-Wed 14 h each unoccupied, Thu 00:00-08:00: 50 h
    ("T-AHU-A", 168.00, 50.0, True),
    # U1: a change-of-value command on at Mon 00:00 and off at 01:00: on 1 of the 118 h priced
    ("U1", 119.00, 1.0, True),
    # U2: a change-of-value command on once, Sun 12:00, the day before; it stands 24 h, then while its unit's other
    # points report (its occupancy sensor, hourly): on all 118 h priced
    ("U2", 236.00, 118.0, True),
    # M: 60 days from Tue 10-27 (1,441 h, the clock change in it); 44 weekdays, 5 of them closed or a holiday on the
    # calendar: 39 x 10 = 390 h occupied, 1,051 h priced; the command on to Nov 5 00:00: 217 h, 70 occupied, 147
    ("T-AHU-M", 1198.00, 147.0, True),
    # Q: its command's last reading Wed 11:00 (on) stands to 14:00: 36 priced hours on; 82 priced hours no reading
    ("T-AHU-Q", 154.00, 36.0, False)])
def test_h3_the_cooling_part_is_time_weighted_by_its_command_worked_by_hand(got, unit, cost, cooling_h, measured):
    c = got[unit]["cost"]
    assert c["costed"] and c["cost"] == cost, (unit, c)
    assert f"cooling (while its command reads on) {cooling_h:,.3f} h" in c["formula"], c["formula"]
    assert c["estimated"] is not measured
    if not measured:
        assert c["season_left"] == [("cooling left out for 82.000 h: no cooling command reading then (a seasonal "
                                     "part is priced only while its command reads on)")], c
        assert "cooling left out for 82.000 h" in c["formula"]


def test_held_until_is_validity_s_own_allowance_at_each_reading():
    import numpy as np

    rng = np.random.default_rng(7)
    for n in (1, 2, 3, 20, 21, 22, 90):
        t = np.cumsum(rng.integers(60, 9000, n)).astype(float)
        assert np.allclose(validity.held_until(t), [t[0] + validity.FLOOR_S]
                           + [x + validity.allowance(t, x) for x in t[1:]])


def test_a_yearly_figure_from_the_fault_s_own_days(got):
    c = got["T-AHU-M"]["cost"]  # 1,198.00 over 60.04 days (1,441 h), 55 of them open
    assert c["per_year"] == round(1198.0 / (1441 / 24) * 365, 2) == 7282.78, c


# ------------------------------------------------------------------ H4: the per-day figure is the past week's

def test_h4_the_per_day_chip_is_the_past_weeks_cost_over_7_days(got):
    # M in the past 7 days (Mon 12-21 12:00 to now): to Sat 00:00, 108 h; Mon 6 h, Tue and Wed 10 h occupied,
    # Thu and Fri holidays: 82 h at 1.00 (its cooling off since November) = 82.00, / 7 = 11.71
    f = got["T-AHU-M"]
    assert f["cost"]["per_day"] == 11.71, f["cost"]
    assert f["cost"]["per_day_words"] == "11.71 CAD a day over the past 7 days (82.00 CAD from 2026-12-21 12:00 EST)"
    key, chip = fm.rank(f, set())
    assert chip == "12 CAD/day, past week" and key[2] == 2


def test_h4_a_fault_with_no_priced_hours_in_the_past_week_shows_its_total_and_ranks_as_uncosted(got):
    f = got["T-AHU-A"]
    assert f["cost"]["per_day"] is None and f["cost"]["per_day_words"].startswith("no priced fault hours in the past 7")
    key, chip = fm.rank(f, set())
    assert chip == "168.00 CAD, 2026-12-07 to 2026-12-14" and key[2] == 3 and key[3] == 0


# ------------------------------------------------------------------ M1, M2: the rate in force, the arithmetic

def test_m1_each_hour_at_the_rate_in_force_then(got):
    # S-AHU-F's fan, Mon 12-14 12:30 to 16:30 Sydney, never occupied: 1.5 h at 0.20 and 2.5 h at the weekday
    # 14:00-20:00 rate 0.30: 10 kW x (0.30 + 0.75) = 10.50
    c = got["S-AHU-F"]["cost"]
    assert c["cost"] == 10.50 and "fan 4.000 h x 2.6250 AUD/h = 10.50 AUD" in c["formula"], c


def test_m1_a_share_counted_under_another_fault_is_taken_off_at_the_rate_then(got):
    # economizer: 25 kW of cooling, Thu 12-10 12:00-18:00: 2 h at 0.20 and 4 h at 0.30 = 40.00
    assert got["S-AHU-1 r-econ"]["cost"]["cost"] == 40.00
    # DAT: 10 kW of cooling, Mon 22:00-Tue 03:00 (5 h at 0.20 = 10.00) and Thu 13:00-16:00 (1 h at 0.20, 2 at 0.30:
    # 8.00) = 18.00; its 13:00-16:00 is counted under the economizer: 8.00 off (not 3 h at its 2.25 mean)
    c = got["S-AHU-1 r-dat"]["cost"]
    assert c["cost"] == 10.00, c
    assert c["formula"].endswith("8.000 h x 2.2500 AUD/h = 18.00 AUD; less 8.00 AUD of its energy counted under "
                                 "AHU economizer missed (3.000 h) = 10.00 AUD"), c["formula"]


def test_m2_every_formula_s_arithmetic_is_its_figure(got):
    n = 0
    for f in got.values():
        c = f["cost"]
        if not c.get("costed"):
            continue
        parts = re.findall(r"([\d,]+\.\d{3}) h x ([\d,.]+) [A-Z]*/h = ([\d,]+\.\d{2})", c["formula"])
        assert parts, c["formula"]
        for h, r, amount in parts:
            assert round(float(h.replace(",", "")) * float(r.replace(",", "")), 2) == float(amount.replace(",", "")), \
                (f["equip_dis"], c["formula"])
        total = sum(float(a.replace(",", "")) for _h, _r, a in parts)  # a part of no hours is 0.00
        less = re.search(r"less ([\d,]+\.\d{2})", c["formula"])
        total -= float(less.group(1).replace(",", "")) if less else 0
        assert round(total, 2) == c["cost"], (f["equip_dis"], c["formula"])
        n += 1
    assert n >= 10


# ------------------------------------------------------------------ M3, M5: the report

def test_m3_m5_the_report_says_the_hours_priced_and_the_ranges_the_total_leaves_out(est):
    from baler.single import dashboards

    d = {"id": "x", "name": "t", "scope": {"sites": [], "equips": []}, "tiles": [{"type": "faults", "title": "Faults"}]}
    v = dashboards.view(est, d, rng="2026-12-06..2026-12-15")
    tile = v["tiles"][0]["data"] if "data" in v["tiles"][0] else v["tiles"][0]
    tot = tile["totals"]
    ranged = [r for r in tile["rows"] if r.get("cost_range")]
    lo, hi = sum(r["cost_range"][0] for r in ranged), sum(r["cost_range"][1] for r in ranged)
    assert tot["cost_ranges_says"] == f"plus {len(ranged)} with a cost range, {lo:,.2f} to {hi:,.2f} CAD", tot
    text = dashboards.render_text(v)
    assert "AHU fan running around the clock on T-AHU-A (RV Toronto): 118.00 h priced of 168.00 h in fault, cost 168.00" in text
    assert tot["cost_ranges_says"] in text
    html = dashboards.render_html(v)
    assert "118.00 priced of 168.00 in fault" in html


# ------------------------------------------------------------------ L2, L3

def test_l2_an_open_fault_s_period_ends_when_it_was_worked_out_never_now():
    c = fx._cost_of({}, None, NOW - 5 * H, NOW, None, "America/Toronto", {})
    assert c["period"]["words"] == "from 2026-12-28 07:00 EST to 2026-12-28 12:00 EST (still in fault then)", c


def test_l3_a_role_with_rates_hidden_sees_the_figure_and_the_hours_never_the_rate(got, monkeypatch):
    monkeypatch.setenv("BALER_HIDE_TARIFF_RATES", "1")
    assert energy.hide_rates({"role": "viewer"}) and not energy.hide_rates({"role": "admin"})
    f = energy.redact(got["T-AHU-A"])
    c = f["cost"]
    assert c["cost"] == 168.0 and c["hours_priced"] == 118.0 and c["hours"] == 168.0
    assert c["cost_per_hour"] is None and c["exact_per_hour"] is None and c["basis"] == energy.RATES_HIDDEN
    assert "/h" not in c["formula"] and c["formula"].endswith(": 168.00 CAD") and "118.000 h priced" in c["formula"]
    assert "0.1" not in str(c) and "1.0000" not in str(c)


# ------------------------------------------------------------------ a shared stream: one cost, however priced

@pytest.fixture(scope="module")
def tie(tmp_path_factory):
    """Faults that share one energy stream at equal kW, so "in fault since earlier" decides who carries it.
    sT, sR: 100,000 cfm (fan 100 kW); a duct static (r-a) and a fan speed (r-b) hunting fault each price 5% of
    it, 5 kW: 0.50 CAD an hour. sF: 10,000 cfm (fan 10 kW, 1.00 an hour), two "fan running around the clock"
    faults (r-fan, r-fan2), occupancy weekdays 08-18, no cooling command."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("tie") / "data", graph_in_memory=True)
    R = [rec("tor", site=True, tz="Toronto", dis="RV Toronto")]
    for k, cfm in (("sT", 100000), ("sR", 100000), ("sS", 100000), ("sP", 100000), ("sF", 10000)):
        R.append(rec(k, siteRef="@tor", dis=k, equip=True, ahu=True, designAirFlow=(cfm, "cfm"),
                     coolingCapacity=(350, "kW")))
        R += [point(f"{k}.p1", k, "tor", "Toronto", "misc", "sensor"), point(f"{k}.p2", k, "tor", "Toronto", "misc",
                                                                                "sensor")]
    R.append(point("sF.occ", "sF", "tor", "Toronto", "occupied", "sensor"))
    import_records(app.store, [oh.from_hayson(r) for r in R], "rv")
    with app.pool.connection() as c:
        for rid, pack in (("r-a", "ahu_static_hunting"), ("r-b", "ahu_fan_hunting"), ("r-fan", "ahu_fan_24h"),
                          ("r-fan2", "rtu_fan_24h")):  # a second pack's fan model: its own finding
            c.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES (?,?,'misc','x',0,?)",
                      (rid, rid, pack))
            c.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, 900)",
                      (rid, NOW - 200 * D, NOW + 30 * D))
        hist.write_point_values(c, [(uri("sF.occ"), OCC(t), int(t * 1000), None)
                                    for t in range(int(L(TOR, 2026, 12, 5)), int(L(TOR, 2026, 12, 9)), H)])
    energy.save_tariff(app, {"name": "flat", "energy_rate": 0.10, "currency": "CAD", "default": True})
    for rule, p, a, b in (
            # sT: A Mon 10:00-14:00 and B 11:00-13:00 inside it; on Tue both from 10:00 (A to 12:00, B to 11:00)
            ("r-a", "sT.p1", L(TOR, 2026, 12, 7, 10), L(TOR, 2026, 12, 7, 14)),
            ("r-b", "sT.p2", L(TOR, 2026, 12, 7, 11), L(TOR, 2026, 12, 7, 13)),
            ("r-a", "sT.p1", L(TOR, 2026, 12, 8, 10), L(TOR, 2026, 12, 8, 12)),
            ("r-b", "sT.p2", L(TOR, 2026, 12, 8, 10), L(TOR, 2026, 12, 8, 11)),
            # sR: A Sun 20:00-Mon 04:00, B Sun 22:00-Mon 02:00 (a range from Monday cuts through both)
            ("r-a", "sR.p1", L(TOR, 2026, 12, 13, 20), L(TOR, 2026, 12, 14, 4)),
            ("r-b", "sR.p2", L(TOR, 2026, 12, 13, 22), L(TOR, 2026, 12, 14, 2)),
            # sF: Mon 00:00 and 03:00, both to Tue 00:00: outside the schedule 00-08 and 18-24
            ("r-fan", "sF.p1", L(TOR, 2026, 12, 7), L(TOR, 2026, 12, 8)),
            ("r-fan2", "sF.p2", L(TOR, 2026, 12, 7, 3), L(TOR, 2026, 12, 8)),
            # sS: A Wed 10:00-10:15, split there (its 10:15-12:00 part `continues` it, below); B 10:15-13:00
            ("r-b", "sS.p2", L(TOR, 2026, 12, 9, 10, 15), L(TOR, 2026, 12, 9, 13)),
            # sP: A on two points, p1 Wed 10:00-10:15 and p2 10:15-12:00 (one period: they touch); B 10:15-13:00
            ("r-a", "sP.p1", L(TOR, 2026, 12, 9, 10), L(TOR, 2026, 12, 9, 10, 15)),
            ("r-a", "sP.p2", L(TOR, 2026, 12, 9, 10, 15), L(TOR, 2026, 12, 9, 12)),
            ("r-b", "sP.p2", L(TOR, 2026, 12, 9, 10, 15), L(TOR, 2026, 12, 9, 13))):
        _fault(app, rule, p, a, b)
    with app.pool.connection() as c:  # as the engine splits a period: the part before closed, the rest `continues` it
        first = c.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
                          "cleared_why, inputs_valid) VALUES ('r-a', ?, 'm', 'warning', ?, ?, 'split', 1) RETURNING id",
                          (uri("sS.p1"), L(TOR, 2026, 12, 9, 10), L(TOR, 2026, 12, 9, 10, 15))).fetchone()[0]
        rest = c.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                         "continues) VALUES ('r-a', ?, 'm', 'warning', ?, 1, ?) RETURNING id",
                         (uri("sS.p1"), L(TOR, 2026, 12, 9, 10, 15), first)).fetchone()[0]
    fx.sync(app, L(TOR, 2026, 12, 9, 11))
    with app.pool.connection() as c:
        c.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (L(TOR, 2026, 12, 9, 12), rest))
    fx.sync(app, NOW)
    yield app
    app.close()


def _by(app, fs=None):
    fs = fs if fs is not None else fx.listing(app, EVERYTHING, None, "all", NOW)
    return {(f["equip_dis"], f["rule_id"]): f for f in fs}


@pytest.mark.parametrize("unit, a, b", [
    # Mon: A since 10:00 carries the shared 11:00-13:00, all 4 h: 2.00; Tue: both since 10:00, so the rule id
    # (r-b) carries 10:00-11:00 (0.50) and A its 11:00-12:00 (0.50): A 2.50, B 0.50, together 6 h x 0.50 = 3.00
    ("sT", 2.50, 0.50),
    # sR: A since Sun 20:00 carries the shared 22:00-02:00: A 8 h = 4.00, B none of it
    ("sR", 4.00, 0.00),
    # sS (a split) and sP (two points): A's period began at 10:00, though B, priced alone over its own 10:15 on,
    # sees only A's part from 10:15: A carries 10:00-12:00 (1.00), B its 12:00-13:00 (0.50), together 3 h = 1.50
    ("sS", 1.00, 0.50),
    ("sP", 1.00, 0.50),
])
def test_a_shared_stream_costs_the_same_priced_alone_in_the_list_and_in_fault_history(tie, unit, a, b):
    listed = _by(tie)
    for rule, want in (("r-a", a), ("r-b", b)):
        f = listed[(unit, rule)]
        assert f["cost"]["cost"] == want, (unit, rule, f["cost"])
        alone = fx.costs(tie, [f], NOW)[0]  # the detail page's cost, the assumptions panel's
        assert alone["cost"] == want, (unit, rule, alone)
    rows = {r["rule_id"]: r for r in faults.history(tie, "2026-12-06..2026-12-15")["rows"] if r["equip_dis"] == unit}
    assert (rows["r-a"]["cost"], rows["r-b"]["cost"]) == (a, b)
    assert round(a + b, 2) == {"sT": 3.00, "sR": 4.00, "sS": 1.50, "sP": 1.50}[unit]  # the shared fan once


def test_the_faults_real_starts_are_read_once_for_the_whole_page(tie, monkeypatch):
    seen = []
    real = faults._real_starts

    def count(app, rows):
        with app.pool.connection() as c:
            c.sql.set_trace_callback(lambda s: seen.append(s) if "WITH RECURSIVE" in s else None)
        try:
            real(app, rows)
        finally:
            with app.pool.connection() as c:
                c.sql.set_trace_callback(None)
    monkeypatch.setattr(faults, "_real_starts", count)
    fs = fx.listing(tie, EVERYTHING, None, "all", NOW)
    assert len(seen) == 1, seen  # five units with faults sharing a stream: one chain read, not one a fault
    seen.clear()
    fx.costs(tie, fs, NOW)
    assert len(seen) == 1


def test_a_range_edge_cutting_through_two_tied_faults_keeps_the_earlier_one_carrying_the_stream(tie):
    # Monday alone cuts both sR faults at 00:00; A began Sun 20:00, B 22:00: A carries 00:00-02:00 too
    rows = {r["rule_id"]: r for r in faults.history(tie, "2026-12-14..2026-12-14")["rows"] if r["equip_dis"] == "sR"}
    assert rows["r-a"]["cost"] == 2.00 and rows["r-b"]["cost"] == 0.0 and rows["r-b"]["cost_counted_elsewhere"], rows


def test_two_fan_faults_on_one_unit_tie_at_a_schedule_edge_and_the_earlier_carries_it(tie):
    # r-fan since 00:00: 00-08 and 18-24 outside the schedule, 14 h x 1.00 = 14.00; r-fan2 since 03:00 shares all
    # of its 11 h (03-08 and 18-24, both stretches starting at a schedule edge it shares) and carries none
    listed = _by(tie)
    one, two = listed[("sF", "r-fan")]["cost"], listed[("sF", "r-fan2")]["cost"]
    assert one["cost"] == 14.00 and two["cost"] == 0.0 and two["shared_hours"] == 11.0, (one, two)
    assert fx.costs(tie, [listed[("sF", "r-fan2")]], NOW)[0]["cost"] == 0.0


def test_every_costed_finding_costs_the_same_priced_alone_as_in_the_list(est, got, tie):
    n = 0
    for app, fs in ((est, list(got.values())), (tie, list(_by(tie).values()))):
        for f in fs:
            if f["cost"].get("costed"):
                alone = fx.costs(app, [f], NOW)[0]
                assert (alone["cost"], alone.get("per_day")) == (f["cost"]["cost"], f["cost"].get("per_day")), \
                    (f["equip_dis"], f["rule_id"], alone, f["cost"])
                n += 1
    assert n >= 15


# ------------------------------------------------------------------ M4: read together, not one fault at a time

def _many(path, n: int):
    """n air handlers at one site, each with a week-long fan fault and an occupancy sensor read hourly."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(path, graph_in_memory=True)
    R = [rec("tor", site=True, tz="Toronto", dis="RV Toronto")]
    for i in range(n):
        R += [rec(f"a{i}", siteRef="@tor", dis=f"AHU-{i}", **AHU),
              point(f"a{i}.fan", f"a{i}", "tor", "Toronto", "discharge", "air", "fan", "run", "sensor"),
              point(f"a{i}.occ", f"a{i}", "tor", "Toronto", "occupied", "sensor"),
              point(f"a{i}.ccmd", f"a{i}", "tor", "Toronto", "cool", "cmd", unit="%")]
    import_records(app.store, [oh.from_hayson(r) for r in R], "rv")
    with app.pool.connection() as c:
        c.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES ('r-fan', 'AHU fan running "
                  "around the clock', 'fan and run and sensor', 'x', 0, 'ahu_fan_24h')")
        c.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES ('r-fan', '*', ?, ?, NULL, 900)",
                  (NOW - 200 * D, NOW + 30 * D))
    energy.save_tariff(app, {"name": "flat", "energy_rate": 0.10, "currency": "CAD", "default": True})
    a = NOW - 10 * D
    with app.pool.connection() as c:
        hist.write_point_values(c, [(uri(f"a{i}.{p}"), OCC(t) if p == "occ" else 0.0, int(t * 1000), None)
                                    for i in range(n) for p in ("occ", "ccmd")
                                    for t in range(int(a - 2 * D), int(NOW), H)])
        c.executemany("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, inputs_valid) "
                      "VALUES ('r-fan', ?, 'm', 'warning', ?, ?, 1)", [(uri(f"a{i}.fan"), a, a + 7 * D) for i in range(n)])
    fx.sync(app, a + H)
    fx.sync(app, NOW)
    return app


def test_m4_a_page_of_fan_faults_reads_their_readings_together(tmp_path, monkeypatch):
    from baler.single import db

    count = {"n": 0, "his": 0, "on": False}
    real = db.Db.__init__

    def init(self, *a, **k):
        real(self, *a, **k)

        def seen(sql):
            # public()'s own read of each finding's frozen evidence is one a finding, before any cost: not counted
            if count["on"] and "json_extract(evidence, '$.cost')" not in sql:
                count["n"] += 1
                count["his"] += " chunks " in f" {sql} " or " hot " in f" {sql} "
        self.sql.set_trace_callback(seen)

    monkeypatch.setattr(db.Db, "__init__", init)
    got = {}
    for n in (10, 100):
        app = _many(tmp_path / str(n), n)
        try:
            fx.listing(app, EVERYTHING, None, "all", NOW)  # warm: the graph's own caches
            count.update(n=0, his=0, on=True)
            fs = fx.listing(app, EVERYTHING, None, "all", NOW)
            count["on"] = False
            assert len(fs) == n and all(f["cost"]["costed"] for f in fs), fs[0]["cost"]
            got[n] = dict(count)
        finally:
            app.close()
    # the readings of every fan fault's occupancy sensor and cooling command: the same few queries for 10 or 100
    assert got[10]["his"] == got[100]["his"] <= 4, got
    assert abs(got[100]["n"] - got[10]["n"]) <= 5, got
