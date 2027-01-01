"""Calculations step 2 (todo/calculations-design.md, revision 2): the engine. Each case is worked by hand:
the values a calc must store, after a first run, a late write, a delete, a chain of calcs, local days across
both DST changes, and what it refuses."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_engine, calcs
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"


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
    _rec("s1", site=True, tz="Toronto"), _rec("s2", site=True, tz="Chicago"),
    _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
    _point("s1.ahu1.dat", "s1.ahu1", "s1", "°F", "discharge", "air", "temp", "sensor"),
    _point("s1.ahu1.datsp", "s1.ahu1", "s1", "°F", "discharge", "air", "temp", "sp"),
    _point("s1.ahu1.dtc", "s1.ahu1", "s1", "Δ°F", "offset"),
    _rec("s1.m", equip=True, meter=True, elec=True, siteRef="@s1"),
    _rec("s2.m", equip=True, meter=True, elec=True, siteRef="@s2"),
    _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"), _rec("s1.vav2", equip=True, vav=True, siteRef="@s1"),
    _point("s1.vav1.zat", "s1.vav1", "s1", "°F", "zone", "air", "temp", "sensor"),
    _point("s1.vav2.zat", "s1.vav2", "s1", "°F", "zone", "air", "temp", "sensor"),
    _point("s1.kwh", "s1.m", "s1", "kWh", "elec", "energy"), _point("s2.kwh", "s2.m", "s2", "kWh", "elec", "energy"),
]
DAT = {"filter": "discharge and air and temp and sensor"}
SP = {"filter": "discharge and air and temp and sp"}
SPREAD = {"name": "Spread", "targets": "ahu and equip", "inputs": {"dat": DAT, "sp": SP}, "expr": "dat - sp", "precision": 2}


def uri(i):
    return f"urn:point:haystack/site/{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def write(app, i, *samples, unit=None):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(i), v, t, unit) for t, v in samples])


def stored(app, point_uri):
    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, point_uri)
    return {datetime.fromtimestamp(int(t) / 1000, timezone.utc): float(v) for t, v in zip(ts, vals)}


def out_uri(cid, equip="s1.ahu1"):
    return calcs.output_uri(cid, f"urn:equip:haystack:site:{equip}")


# ------------------------------------------------------------------ units through the expression

@pytest.mark.parametrize(("expr", "known", "want"), [
    ("dat - sp", {"dat": "°F", "sp": "°F"}, "Δ°F"),
    ("dat - sp", {"dat": "°C", "sp": "°C"}, "Δ°C"),
    ("dat + dtc", {"dat": "°F", "dtc": "Δ°F"}, "°F"),
    ("dtc + dat", {"dat": "°F", "dtc": "Δ°F"}, "°F"),
    ("(dat - sp) * 2", {"dat": "°F", "sp": "°F"}, "Δ°F"),
    ("abs(dat - sp).rolling(5).mean()", {"dat": "°F", "sp": "°F"}, "Δ°F"),
    ("dat.diff()", {"dat": "°F"}, "Δ°F"),
    ("a = dat - sp\nresult = a / 2", {"dat": "°F", "sp": "°F"}, "Δ°F"),
    ("e1 + e2", {"e1": "kWh", "e2": "kWh"}, "kWh"),
    ("kw * 0.25", {"kw": "kW"}, "kW"),
    ("kw / sqft", {"kw": "kW", "sqft": "ft²"}, None),       # a ratio: not inferred, declared
    ("dat - 32", {"dat": "°F"}, "°F"),
    ("(rat + mat) / 2", {"rat": "°F", "mat": "°F"}, "°F"),            # a mean of temperatures is one
    ("(rat * 3 + mat) / 4", {"rat": "°F", "mat": "°F"}, "°F"),        # and a weighted one
    ("(dat + sp) - rat", {"dat": "°F", "sp": "°F", "rat": "°F"}, "°F"),   # dat + (sp - rat)
    ("(rat + mat + oat) / 3 - dat", {"rat": "°F", "mat": "°F", "oat": "°F", "dat": "°F"}, "Δ°F"),
])
def test_the_unit_an_expression_gives_is_worked_through_its_operations(expr, known, want):
    assert calc_engine.infer_unit(expr, known) == want


@pytest.mark.parametrize(("expr", "known", "says"), [
    ("dat + sp", {"dat": "°F", "sp": "°F"}, "adding temperatures"),
    ("(dat + sp + rat) - oat", {"dat": "°F", "sp": "°F", "rat": "°F", "oat": "°F"}, "adding temperatures"),
    ("dtc - dat", {"dat": "°F", "dtc": "Δ°F"}, "a temperature difference minus a temperature"),
    ("kw + kwh", {"kw": "kW", "kwh": "kWh"}, "different kinds of quantity"),
])
def test_a_sum_that_means_nothing_is_refused(expr, known, says):
    with pytest.raises(calcs.CalcError, match=says):
        calc_engine.infer_unit(expr, known)


def test_a_declared_unit_the_expression_does_not_give_is_refused_at_save_and_none_declared_takes_the_inferred(app):
    with pytest.raises(calcs.CalcError, match=r"unit: the expression gives Δ°F \(temperature differential\); "
                                              r"the calc says °F \(temperature\) \(for S1.AHU1\)"):
        calcs.save(app, {**SPREAD, "unit": "°F"}, WHO)
    with pytest.raises(calcs.CalcError, match="adding temperatures"):
        calcs.save(app, {**SPREAD, "expr": "dat + sp"}, WHO)
    # scaled by a plain number the unit is a guess (kW * 0.25 h is kWh): what the calc declares stands
    assert calcs.save(app, {**SPREAD, "expr": "(dat - sp) * 0.25", "unit": "kWh"}, WHO)["state"] == "current"
    assert calcs.save(app, {**SPREAD, "unit": "Δ°C"}, WHO)["state"] == "current"  # same kind: converts
    c = calcs.save(app, SPREAD, WHO)
    write(app, "s1.ahu1.dat", (T0, 70.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    calc_engine.tick(app, only=c["id"])
    rec = app.backend.read_filter("computed", None)[0]
    assert rec["unit"] == "Δ°F" and rec["calcId"].val == c["id"] and rec["tz"] == "Toronto"
    assert str(rec["equipRef"].id).endswith("s1.ahu1")


# ------------------------------------------------------------------ the engine

def test_a_first_run_stores_the_expression_on_the_union_of_its_inputs_times_held_forward(app):
    write(app, "s1.ahu1.dat", (T0, 70.0), (T0 + M, 72.0), (T0 + 2 * M, 74.123))
    write(app, "s1.ahu1.datsp", (T0, 55.0), (T0 + 90 * timedelta(seconds=1), 56.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    [r] = calc_engine.tick(app)
    assert r["error"] is None and r["rows"] == 4
    # by hand: 70-55, 72-55, sp moves to 56 at 12:01:30 (dat held at 72), 74.123-56 to 2 dp
    assert stored(app, out_uri(c)) == {T0: 15.0, T0 + M: 17.0, T0 + 90 * timedelta(seconds=1): 16.0, T0 + 2 * M: 18.12}
    with app.pool.connection() as conn:
        span = conn.execute("SELECT start_ts, end_ts FROM calc_spans WHERE calc_id = ?", (c,)).fetchone()
        run = conn.execute("SELECT ok, rows, targets FROM calc_runs WHERE calc_id = ?", (c,)).fetchone()
    assert span == (T0.timestamp(), (T0 + 2 * M).timestamp() + 0.001) and run == (1, 4, 1)
    assert calc_engine.tick(app)[0]["rows"] == 0  # nothing new: nothing computed again


def test_a_late_write_and_a_delete_recompute_from_where_they_land_and_leave_nothing_stale(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 70.0 + k) for k in range(6)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app)
    assert stored(app, out_uri(c))[T0 + M] == 16.0
    write(app, "s1.ahu1.dat", (T0 + M, 80.0))                   # late: a backfill corrects 12:01
    with app.pool.connection() as conn:
        hist.delete_point_range(conn, uri("s1.ahu1.dat"), int((T0 + 3 * M).timestamp() * 1000),
                                int((T0 + 4 * M).timestamp() * 1000))  # 12:03 removed
    calc_engine.tick(app)
    got = stored(app, out_uri(c))
    assert got == {T0: 15.0, T0 + M: 25.0, T0 + 2 * M: 17.0, T0 + 4 * M: 19.0, T0 + 5 * M: 20.0}
    calc_engine.tick(app)  # the output's own rewrite is logged too (a calc may read it), read on the next pass
    with app.pool.connection() as conn:
        # read by every calc: pruned, but for the newest row, which keeps the ids from starting again at 1
        assert conn.execute("SELECT count(*) FROM dirty_log").fetchone()[0] == 1
    assert stored(app, out_uri(c)) == got


def test_a_late_write_after_the_log_was_pruned_empty_is_not_lost(app):
    # before (Dec 23): an emptied dirty_log numbered from 1 again, under the calc's dirty_seen, and the late
    # write that landed between two passes was passed over
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 70.0 + k) for k in range(6)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app)
    write(app, "s1.ahu1.dat", (T0 + 2 * M, 90.0))
    calc_engine.tick(app)
    calc_engine.tick(app)
    write(app, "s1.ahu1.dat", (T0 + M, 80.0))  # late, between passes
    calc_engine.tick(app)
    assert stored(app, out_uri(c))[T0 + M] == 25.0


def test_a_calc_reading_another_recomputes_in_the_same_pass_when_the_first_changes(app):
    write(app, "s1.ahu1.dat", (T0, 70.0), (T0 + M, 72.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    b_first = calcs.save(app, {"name": "Doubled", "targets": "ahu and equip", "inputs": {"x": DAT}, "expr": "x * 0"}, WHO)
    a = calcs.save(app, SPREAD, WHO)["id"]
    b = calcs.save(app, {"id": b_first["id"], "name": "Doubled", "targets": "ahu and equip",
                         "inputs": {"s": f"calc:{a}"}, "expr": "s * 2"}, WHO)["id"]
    assert [r["id"] for r in calc_engine.tick(app)] == [a, b]  # b reads a: a runs first, whatever the ids
    assert stored(app, out_uri(b)) == {T0: 30.0, T0 + M: 34.0}
    write(app, "s1.ahu1.datsp", (T0, 60.0))
    calc_engine.tick(app)
    assert stored(app, out_uri(b)) == {T0: 20.0, T0 + M: 24.0}


@pytest.mark.parametrize(("site", "zone", "days", "short"), [
    ("s1", "America/Toronto", ("2026-03-07", "2026-03-08", "2026-03-09"), {"2026-03-08": 23.0}),
    ("s2", "America/Chicago", ("2026-10-31", "2026-11-01", "2026-11-02"), {"2026-11-01": 25.0}),
])
def test_a_kpi_is_one_value_per_site_local_day_across_a_clock_change(app, site, zone, days, short):
    z = ZoneInfo(zone)
    a = datetime.fromisoformat(days[0]).replace(tzinfo=z).astimezone(timezone.utc)
    b = (datetime.fromisoformat(days[-1]) + timedelta(days=1)).replace(tzinfo=z).astimezone(timezone.utc)
    hours = int((b - a).total_seconds() // 3600)
    write(app, f"{site}.kwh", *[(a + timedelta(hours=h), 1.0) for h in range(hours)])  # 1 kWh each hour
    c = calcs.save(app, {"name": "Daily kWh", "shape": "kpi", "targets": f"site and dis==\"{site.upper()}\"",
                         "inputs": {"e": "elec and energy"}, "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]
    calc_engine.tick(app)
    got = stored(app, out_uri(c, site))
    want = {datetime.fromisoformat(d).replace(tzinfo=z).astimezone(timezone.utc): short.get(d, 24.0) for d in days}
    assert got == want


def test_five_failures_in_a_row_switch_a_calc_off_with_its_error_kept(app, monkeypatch):
    monkeypatch.setattr(calc_engine, "dry_run", lambda *a, **k: None)  # failing live, past its save (A8)
    write(app, "s1.ahu1.dat", (T0, 70.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, {**SPREAD, "expr": "dat - sp * nowhere"}, WHO)["id"]
    for _ in range(5):
        assert calc_engine.tick(app)[0]["error"]
    with app.pool.connection() as conn:
        on, n, err = conn.execute("SELECT enabled, failures, last_error FROM calcs WHERE id = ?", (c,)).fetchone()
        runs = conn.execute("SELECT count(*) FROM calc_runs WHERE calc_id = ? AND ok = 0", (c,)).fetchone()[0]
    assert (on, n, runs) == (0, 5, 5) and "NameError: name 'nowhere' is not defined" in err
    assert calc_engine.tick(app) == []


def test_a_calcs_output_can_not_be_written_by_hand(app):
    from baler import haystack_api as ha

    write(app, "s1.ahu1.dat", (T0, 70.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app)
    ref = ha.uri_to_ref(out_uri(c))
    res = app.console.run(f'his_write("{ref}", pd.Series([1.0], index=pd.to_datetime(["2026-06-01"], utc=True)))', None)
    assert not res["ok"] and f"calc {c}'s output" in res["error"]
    with pytest.raises(ha.OpError, match=f"calc {c}'s output"):
        app.backend.his_write(oh.Ref(ref), [])  # the Haystack hisWrite op
    assert stored(app, out_uri(c)) == {T0: 15.0}


def test_a_late_write_changes_only_the_outputs_it_reaches(app):
    H = timedelta(hours=1)
    write(app, "s1.ahu1.dat", *[(T0 + k * H, 70.0) for k in range(96)])  # four days, hourly
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    assert calc_engine.tick(app)[0]["rows"] == 96
    assert calc_engine.tick(app)[0]["rows"] == 0                          # nothing new, nothing computed
    write(app, "s1.ahu1.dat", (T0 + 10 * H, 80.0))
    # by hand: dat - sp is pointwise, so 10:00 alone changes (the next dat sample, 11:00, ends its hold)
    assert calc_engine.tick(app)[0]["rows"] == 1
    got = stored(app, out_uri(c))
    assert len(got) == 96 and got[T0 + 10 * H] == 25.0 and got[T0 + 11 * H] == 15.0


# ------------------------------------------------------------------ reach: each case wrong under "a day around the write"

D = timedelta(days=1)
J1 = datetime(2026, 6, 1, tzinfo=ZoneInfo("America/Toronto"))  # s1's zone: local days


def _fresh(app, req, target="s1.ahu1"):
    """The same calc saved anew and run from nothing: what the late-updated one must equal."""
    cid = calcs.save(app, {**req, "name": req["name"] + " (fresh)"}, WHO)["id"]
    calc_engine.tick(app, only=cid)
    return stored(app, out_uri(cid, target))


def test_a_seven_day_rolling_mean_recomputes_the_seven_days_a_late_reading_is_in(app):
    write(app, "s1.ahu1.dat", *[(J1 + k * D + timedelta(hours=12), float(k)) for k in range(14)])  # day k: k
    req = {"name": "Week mean", "targets": "ahu and equip", "inputs": {"x": DAT}, "interval": "1day",
           "expr": "x.rolling(7, min_periods=1).mean()", "precision": 4}
    c = calcs.save(app, req, WHO)["id"]
    assert calcs.get(app, c)["reach"]["says"].startswith("A late reading recomputes its own bucket, and the following 7 days")
    calc_engine.tick(app)
    before = stored(app, out_uri(c))
    write(app, "s1.ahu1.dat", (J1 + D + timedelta(hours=12), 101.0))      # day 1: 1 -> 101, late
    assert calc_engine.tick(app, only=c)[0]["rows"] == 7
    after = stored(app, out_uri(c))
    days = [(J1 + k * D).astimezone(timezone.utc) for k in range(14)]
    # by hand: day k's mean is over days max(0, k-6)..k; day 1 is in it for k = 1..7, adding 100 / window
    for k, t in enumerate(days):
        want = before[t] + (100 / min(k + 1, 7) if 1 <= k <= 7 else 0)
        assert after[t] == pytest.approx(want, abs=1e-4), k
    assert after[days[8]] == before[days[8]] == pytest.approx(sum(range(2, 9)) / 7)
    assert after == _fresh(app, req)


def test_a_setpoint_written_late_changes_everything_it_is_held_over(app):
    H = timedelta(hours=1)
    write(app, "s1.ahu1.dat", *[(T0 + k * H, 70.0) for k in range(15 * 24)])  # fifteen days, hourly
    write(app, "s1.ahu1.datsp", (T0, 55.0), (T0 + 12 * D, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app)
    write(app, "s1.ahu1.datsp", (T0 + 2 * D, 60.0))                        # late: held until day 12's sample
    # by hand: 70 - 60 from day 2 to day 12, ten days of hourly samples; 70 - 55 either side
    assert calc_engine.tick(app)[0]["rows"] == 10 * 24
    got = stored(app, out_uri(c))
    assert {v for t, v in got.items() if T0 + 2 * D <= t < T0 + 12 * D} == {10.0}
    assert {v for t, v in got.items() if t < T0 + 2 * D or t >= T0 + 12 * D} == {15.0}
    assert got == _fresh(app, SPREAD)


def test_a_month_to_date_total_recomputes_the_rest_of_the_month(app):
    H = timedelta(hours=1)
    write(app, "s1.kwh", *[(J1 + h * H, 1.0) for h in range(10 * 24)])     # June 1-10, 1 kWh an hour
    req = {"name": "MTD kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
           "fold": "sum", "unit": "kWh", "expr": 'e.groupby(e.index.to_period("M")).cumsum()'}
    c = calcs.save(app, req, WHO)["id"]
    assert "the rest of its month in the site's zone" in calcs.get(app, c)["reach"]["says"]
    calc_engine.tick(app)
    write(app, "s1.kwh", (J1 + 2 * D + 9 * H, 11.0))                       # June 3, 09:00: 1 -> 11, late
    assert calc_engine.tick(app, only=c)[0]["rows"] == 8                    # June 3 to 10
    got = stored(app, out_uri(c, "s1"))
    # by hand: day k (June k+1) is 24 (k + 1), plus 10 from June 3
    assert got == {(J1 + k * D).astimezone(timezone.utc): 24.0 * (k + 1) + (10 if k >= 2 else 0) for k in range(10)}
    assert got == _fresh(app, req, "s1")


def test_a_calc_reading_one_with_a_three_day_window_gets_what_it_changed(app):
    write(app, "s1.ahu1.dat", *[(J1 + k * D + timedelta(hours=12), float(k)) for k in range(10)])
    up = {"name": "3-day mean", "targets": "ahu and equip", "inputs": {"x": DAT}, "interval": "1day",
          "expr": "x.rolling(3, min_periods=1).mean()", "precision": 4}
    a = calcs.save(app, up, WHO)["id"]
    down = {"name": "Doubled", "targets": "ahu and equip", "inputs": {"m": f"calc:{a}"}, "interval": "1day",
            "expr": "m * 2", "precision": 4}
    b = calcs.save(app, down, WHO)["id"]
    assert "its own bucket." in calcs.get(app, b)["reach"]["says"]          # no window of its own
    calc_engine.tick(app)
    write(app, "s1.ahu1.dat", (J1 + D + timedelta(hours=12), 31.0))       # day 1: 1 -> 31
    runs = {r["id"]: r["rows"] for r in calc_engine.tick(app)}
    assert runs == {a: 3, b: 3}                                            # days 1-3, then the same 3 below it
    got = stored(app, out_uri(b))
    days = [(J1 + k * D).astimezone(timezone.utc) for k in range(10)]
    # by hand: day k's 3-day mean over max(0, k-2)..k of the days' values, doubled
    vals = [float(k) for k in range(10)]
    vals[1] = 31.0
    for k, t in enumerate(days):
        w = vals[max(0, k - 2):k + 1]
        assert got[t] == pytest.approx(2 * sum(w) / len(w), abs=1e-4), k


@pytest.mark.parametrize(("req", "says"), [
    ({"expr": "dat.rolling('7D').mean() - sp", "reach": 86400}, r"looks back 7 days"),
    ({"expr": "(dat - sp).cumsum()", "reach": "month", "unit": "Δ°F"}, "running total since the start"),
    ({"expr": "(dat - sp).shift(-2)", "interval": "1h"}, "can't look ahead"),
    ({"expr": "dat - sp", "reach": "fortnight"}, r"output can differ \(reach\) is seconds"),
])
def test_a_reach_shorter_than_the_expression_needs_is_refused(app, req, says):
    with pytest.raises(calcs.CalcError, match=says):
        calcs.save(app, {**SPREAD, **req}, WHO)


TEN = [timedelta(hours=k) for k in range(240)]                            # ten days, hourly


def _late_early(app, req, *, x=None, y=None, late=5.0):
    """A calc over ten days of hourly data, then the earliest reading of x corrected late: (calc, outputs
    before, outputs after, a fresh calc's outputs)."""
    write(app, "s1.ahu1.dat", *(x or [(T0 + h, 1.0 + (h.total_seconds() // 3600) % 3) for h in TEN]))
    write(app, "s1.ahu1.datsp", *(y or [(T0 + h, 55.0) for h in TEN]))
    c = calcs.save(app, req, WHO)["id"]
    calc_engine.tick(app)
    before = stored(app, out_uri(c))
    write(app, "s1.ahu1.dat", (T0, late))
    calc_engine.tick(app, only=c)
    return c, before, stored(app, out_uri(c)), _fresh(app, req)


def test_a_forward_fill_reaches_everything_after_a_late_reading(app):
    # x (dat) is read once, at T0; y (sp) every hour: hourly buckets of x are empty after the first, filled forward
    req = {"name": "Filled", "targets": "ahu and equip", "inputs": {"dat": DAT, "sp": SP}, "interval": "1h",
           "expr": "dat.ffill().where(sp.notna())"}
    c = calcs.save(app, {**req, "name": "probe"}, WHO)["id"]
    r = calcs.get(app, c)["reach"]
    assert r["unbounded"] and r["says"].startswith("A late reading recomputes everything after it: dat.ffill()")
    assert "declare reach to narrow that" in r["says"]
    _c, before, after, fresh = _late_early(app, req, x=[(T0, 1.0)])
    # by hand: every hour of the ten days holds the one reading: 1 before, 5 after
    assert set(before.values()) == {1.0} and len(before) == 240
    assert after == {t: 5.0 for t in before} == fresh


def test_a_whole_series_mean_reaches_the_whole_history_and_new_readings_too(app):
    req = {"name": "Off mean", "targets": "ahu and equip", "inputs": {"dat": DAT}, "expr": "dat - dat.mean()",
           "precision": 6}
    c = calcs.save(app, {**req, "name": "probe"}, WHO)["id"]
    r = calcs.get(app, c)["reach"]
    assert r["whole"] and "the whole history, before and after it, and so does every new reading" in r["says"]
    c, before, after, fresh = _late_early(app, req)
    # by hand: dat cycles 1, 2, 3 (mean 2); T0's 1 becomes 5, so the mean rises by 4/240 and every output moves
    assert len(after) == 240 and all(after[t] == pytest.approx(before[t] - 4 / 240, abs=1e-6) for t in before if t != T0)
    assert after[T0] == pytest.approx(5 - (2 + 4 / 240), abs=1e-6) and after == fresh
    write(app, "s1.ahu1.dat", (T0 + 240 * timedelta(hours=1), 99.0))      # a new reading moves the mean again
    calc_engine.tick(app, only=c)
    assert stored(app, out_uri(c))[T0 + timedelta(hours=1)] != after[T0 + timedelta(hours=1)]


def test_a_declared_reach_on_what_cannot_be_analysed_is_accepted_on_trust_and_the_check_catches_it(app):
    req = {"name": "Filled, declared", "targets": "ahu and equip", "inputs": {"dat": DAT, "sp": SP}, "interval": "1h",
           "expr": "dat.ffill().where(sp.notna())", "reach": 3600}                   # "it only fills an hour": wrong here
    c = calcs.save(app, req, WHO)["id"]
    r = calcs.get(app, c)["reach"]
    assert r["declared"] and r["on_trust"] and "taken on trust and checked" in r["says"]
    write(app, "s1.ahu1.dat", (T0, 1.0))
    write(app, "s1.ahu1.datsp", *[(T0 + h, 55.0) for h in TEN])
    calc_engine.tick(app)
    write(app, "s1.ahu1.dat", (T0, 5.0))
    calc_engine.tick(app)
    got = stored(app, out_uri(c))
    assert got[T0] == got[T0 + timedelta(hours=1)] == 5.0 and got[T0 + timedelta(hours=9)] == 1.0  # stale, as declared
    res = calc_engine.check_target(app, c)
    # by hand: the declared reach recomputed T0's hour and the next; hours 2 to 239 kept 1 where 5 is right
    assert res["differences"] == 238 and res["repaired"] and res["max_diff"] == 4.0
    assert res["first"] == (T0 + timedelta(hours=2)).isoformat()
    assert set(stored(app, out_uri(c)).values()) == {5.0}
    got = calcs.get(app, c)
    assert got["checks"][0]["differences"] == 238 and "Its reach is too short" in _last_error(app, c)
    assert calc_engine.check_target(app, c)["differences"] == 0              # repaired


def test_the_nightly_check_takes_one_target_a_night_in_turn_the_calc_on_trust_first(app):
    write(app, "s1.ahu1.dat", (T0, 1.0))
    write(app, "s1.ahu1.datsp", *[(T0 + h, 55.0) for h in TEN])
    plain = calcs.save(app, SPREAD, WHO)["id"]
    trusted = calcs.save(app, {"name": "Filled", "targets": "ahu and equip", "inputs": {"dat": DAT, "sp": SP},
                               "interval": "1h", "expr": "dat.ffill().where(sp.notna())", "reach": 3600}, WHO)["id"]
    night = int(datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc).timestamp() * 1000)
    assert calc_engine.nightly(app, night - 3600_000) is None                # before 03:00 UTC
    assert calc_engine.nightly(app, night)["calc"] == trusted
    assert calc_engine.nightly(app, night + 3600_000) is None                 # once a night
    with app.pool.connection() as conn:
        conn.execute("UPDATE calc_checks SET at = at - 86400")
    second = calc_engine.nightly(app, night + 86_400_000)                  # the next night, by the clock it's given
    assert second is not None and second["calc"] == plain                    # then the one not checked yet


def test_a_check_is_dated_by_the_clock_it_was_run_on(app):
    """check_target given now_ms stores that time, not the wall clock: the nightly rotation reads it back."""
    write(app, "s1.ahu1.dat", (T0, 1.0))
    write(app, "s1.ahu1.datsp", *[(T0 + h, 55.0) for h in TEN])
    c = calcs.save(app, SPREAD, WHO)["id"]
    night = int(datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc).timestamp() * 1000)
    calc_engine.check_target(app, c, auto=True, now_ms=night)
    with app.pool.connection() as conn:
        at = conn.execute("SELECT max(at) FROM calc_checks WHERE calc_id = ?", (c,)).fetchone()[0]
    assert abs(at - night / 1000) < 1


def _last_error(app, c):
    with app.pool.connection() as conn:
        return conn.execute("SELECT last_error FROM calcs WHERE id = ?", (c,)).fetchone()[0]


def test_a_window_is_whole_where_a_run_is_cut_into_pieces(app, monkeypatch):
    H = timedelta(hours=1)
    write(app, "s1.ahu1.dat", *[(T0 + k * H, float(k % 50)) for k in range(100 * 24)])  # 100 days: two pieces
    req = {"name": "Week mean", "targets": "ahu and equip", "inputs": {"x": DAT},
           "expr": "x.rolling('7D').mean()", "precision": 4}
    c = calcs.save(app, req, WHO)["id"]
    calc_engine.tick(app)
    monkeypatch.setattr(calc_engine, "PIECE_MS", 1000 * 86_400_000)  # the same in one piece
    assert stored(app, out_uri(c)) == _fresh(app, req)


# ------------------------------------------------------------------ lanes, budget, refresh, lag

def _slow_for(monkeypatch, name: str, seconds: float):
    """compute_many as it is, but `seconds` slower for the calc called `name`: a stand-in for a dear one."""
    real = calc_engine.compute_many

    def slow(app, d, jobs, params=None):
        if d["name"] == name:
            time.sleep(seconds)
        return real(app, d, jobs, params)

    monkeypatch.setattr(calc_engine, "compute_many", slow)


def test_an_expensive_calc_runs_in_its_own_lane_and_says_how_far_behind_it_is(app, monkeypatch):
    # margins wide enough for a loaded machine (the suite runs 8 at once): a cheap pass well under 1 s
    monkeypatch.setattr(calc_engine, "SHARE_S", 1.0)
    monkeypatch.setattr(calc_engine, "WARN_S", 1.5)
    _slow_for(monkeypatch, "Expensive", 2.5)
    H = timedelta(hours=1)
    write(app, "s1.ahu1.dat", *[(T0 + h, 70.0) for h in TEN])
    write(app, "s1.ahu1.datsp", *[(T0 + h, 55.0) for h in TEN])
    exp = calcs.save(app, {"name": "Expensive", "targets": "ahu and equip", "inputs": {"dat": DAT},
                           "expr": "dat - dat.mean()"}, WHO)
    # the test run at save: one target's whole history, timed
    assert exp["cost"]["values"] == 240 and exp["cost"]["targets"] == 1 and exp["cost"]["seconds"] >= 2.5
    assert exp["cost"]["says"].startswith("recomputes 240 values for each of 1 targets on every refresh, about")
    assert "(refreshes every 1 hour)" in exp["cost"]["says"] and "slow lane" in exp["cost"]["warning"]
    cheap = calcs.save(app, SPREAD, WHO)["id"]
    t = time.time()
    fast = calc_engine.tick(app, lane="fast", budget_s=30)
    assert [r["id"] for r in fast] == [cheap] and time.time() - t < 2.5     # the dear one isn't in this lane
    assert calcs.get(app, exp["id"])["lag"]["says"].startswith("not computed yet; refreshes every 1 hour")
    assert [r["id"] for r in calc_engine.tick(app, lane="slow")] == [exp["id"]]
    assert calcs.get(app, exp["id"])["lag"]["says"].startswith("up to date; refreshes every 1 hour, last at")
    write(app, "s1.ahu1.dat", *[(T0 + (240 + k) * H, 70.0) for k in range(3)])
    write(app, "s1.ahu1.datsp", *[(T0 + (240 + k) * H, 55.0) for k in range(3)])
    later = int((time.time() + 61) * 1000)                                  # the next pass, a minute on
    assert [r["id"] for r in calc_engine.tick(app, now_ms=later, lane="fast", budget_s=30)] == [cheap]
    assert max(stored(app, out_uri(cheap))) == T0 + 242 * H                 # the cheap one: current, this pass
    assert [r["id"] for r in calc_engine.tick(app, now_ms=later, lane="slow")] == []  # its hour isn't up
    assert calcs.get(app, exp["id"])["lag"]["says"].startswith("3 hours behind its inputs; refreshes every 1 hour")


def test_a_pass_over_its_budget_defers_the_rest_and_runs_them_first_next_time(app, monkeypatch):
    _slow_for(monkeypatch, "Spread", 0.4)
    write(app, "s1.ahu1.dat", (T0, 70.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    a = calcs.save(app, SPREAD, WHO)["id"]
    b = calcs.save(app, {**SPREAD, "name": "Other", "expr": "sp - dat", "unit": None}, WHO)["id"]
    first = calc_engine.tick(app, lane="fast", budget_s=0.2)
    assert [(r["id"], r.get("deferred", False)) for r in first] == [(a, False), (b, True)]
    second = calc_engine.tick(app, lane="fast", budget_s=0.2)
    assert second[0]["id"] == b and not second[0].get("deferred")           # its place kept: first now
    assert stored(app, out_uri(b)) == {T0: -15.0}


def test_rules_never_wait_on_calcs(app, monkeypatch):
    from baler.single import alarms, notify, rule_packs, weather

    for m in (notify, rule_packs, weather):
        monkeypatch.setattr(m, "start", lambda *a, **k: None)
    stuck, rules = threading.Event(), []
    monkeypatch.setattr(calc_engine, "tick", lambda *a, **k: stuck.wait(10))  # a calc pass that won't finish
    monkeypatch.setattr(alarms, "evaluate_all", lambda app: rules.append(time.time()))
    app.start_background(compact_every=3600, rules_every=0.05, jobs_every=3600, calcs_every=0.05)
    deadline = time.time() + 5
    while len(rules) < 3 and time.time() < deadline:
        time.sleep(0.02)
    stuck.set()
    assert len(rules) >= 3                                                   # rules ran while the calcs were stuck


# ------------------------------------------------------------------ KPIs as the demo job had them (step 2 migration)

COMFORT = {"name": "Zone comfort", "shape": "kpi", "targets": 'site and dis=="S1"', "unit": "%",
           "inputs": {"zat": {"all": "zone and air and temp and sensor"}},
           "expr": "ok = (zat.resample('1h').mean() - 72).abs().le(2).mean(axis=1)\n"
                   "result = (ok.resample('1D').mean() * 100).round(2).dropna()"}


def test_an_all_input_gives_every_matching_point_and_a_late_reading_on_any_recomputes_its_day(app):
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    hours = [(day + timedelta(hours=h)).astimezone(timezone.utc) for h in range(24)]
    write(app, "s1.vav1.zat", *[(t, 72.0) for t in hours])
    write(app, "s1.vav2.zat", *[(t, 75.0 if h < 12 else 72.0) for h, t in enumerate(hours)])
    write(app, "s1.vav1.zat", ((day + timedelta(days=1)).astimezone(timezone.utc), 72.0))  # the next day begins
    c = calcs.save(app, COMFORT, WHO)["id"]
    got = calcs.get(app, c)
    assert got["definition"]["fold"] == "expr"
    assert (got["reach"]["cal"], got["reach"]["whole"]) == ("day", False)  # a mean across the points is pointwise
    calc_engine.tick(app)
    # by hand: 12 hours with one zone of two in band (0.5), 12 with both (1): 75 %; the next day, 1 hour: 100 %
    got = stored(app, out_uri(c, "s1"))
    assert got[day.astimezone(timezone.utc)] == 75.0
    write(app, "s1.vav2.zat", (hours[3], 72.0))  # one hour back in band: (11 x 0.5 + 13) / 24
    calc_engine.tick(app, (datetime.now(timezone.utc) + 2 * M).timestamp() * 1000)
    assert stored(app, out_uri(c, "s1"))[day.astimezone(timezone.utc)] == 77.08


def test_an_all_or_energy_input_needs_the_expression_to_fold_it(app):
    with pytest.raises(calcs.CalcError, match="Fold expr"):
        calcs.save(app, {**COMFORT, "fold": "mean"}, WHO)


def test_an_energy_input_is_the_sites_kwh_per_whole_local_day_as_the_energy_page_has_it(app):
    z = ZoneInfo("America/Toronto")
    a = datetime(2026, 3, 7, tzinfo=z).astimezone(timezone.utc)
    end = datetime(2026, 3, 10, 6, tzinfo=z).astimezone(timezone.utc)  # the 10th only to 06:00: a partial day
    n = int((end - a).total_seconds() // 900)
    write(app, "s1.kwh", *[(a + timedelta(minutes=15 * i), float(i)) for i in range(n + 1)])  # a register: 4 kWh an hour
    c = calcs.save(app, {"name": "Daily energy", "shape": "kpi", "targets": 'site and dis=="S1"', "unit": "kWh",
                         "inputs": {"kwh": {"energy": "daily"}}, "expr": "kwh", "precision": 1}, WHO)["id"]
    assert calcs.get(app, c)["reach"]["cal"] == "day"
    calc_engine.tick(app)
    days = {datetime(2026, 3, d, tzinfo=z).astimezone(timezone.utc): v for d, v in ((7, 96.0), (8, 92.0), (9, 96.0))}
    assert stored(app, out_uri(c, "s1")) == days  # the 8th is 23 hours (the clocks go forward); the 10th is partial
    [p] = app.backend.read_filter("kpi and point and dis==\"Daily energy\"", None)  # as a dashboard's KPI tile reads it
    assert str(p["siteRef"].id).endswith("s1") and p["unit"] == "kWh"


def test_a_kpi_day_still_in_progress_is_left_out_until_it_ends(app):
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(30)])  # to 06:00 on the 3rd
    c = calcs.save(app, {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
                         "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]
    at = (day + timedelta(days=1, hours=6, minutes=5)).astimezone(timezone.utc)
    calc_engine.tick(app, at.timestamp() * 1000)
    assert stored(app, out_uri(c, "s1")) == {day.astimezone(timezone.utc): 24.0}  # the 3rd is in progress: not yet
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(30, 49)])
    calc_engine.tick(app, (at + timedelta(days=1)).timestamp() * 1000)
    assert stored(app, out_uri(c, "s1")) == {(day + timedelta(days=k)).astimezone(timezone.utc): 24.0 for k in (0, 1)}


def test_a_kpi_diff_names_each_changed_day_in_utc_as_well_as_epoch_ms(app):
    # QA A7: a KPI's changed days were given in epoch ms only
    from baler.single import calc_versions
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(49)])
    req = {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
           "expr": "e", "fold": "sum", "unit": "kWh"}
    c = calcs.save(app, req, WHO)["id"]
    at = (day + timedelta(days=2, minutes=5)).astimezone(timezone.utc).timestamp() * 1000
    calc_engine.tick(app, at)
    calcs.save(app, {**req, "id": c, "expr": "e * 2"}, WHO)
    for k in (1, 2):
        calc_engine.tick(app, at + k * 60_000)
    d = calc_versions.diff(app, c, 2)
    got = [(x["day_utc"], x["old"], x["new"]) for x in d["days"]]
    assert got == [("2026-06-02T04:00:00Z", 24.0, 48.0), ("2026-06-03T04:00:00Z", 24.0, 48.0)]  # local midnight, EDT
    assert all(x["day_utc"] == datetime.fromtimestamp(x["day_ms"] / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
               for x in d["days"])


JOB = """
for _, s in read_all('site and dis=="S1"').iterrows():
    kpi('Daily energy', 'kwh', site=s, unit='kWh', inputs={'kwh': {'energy': 'daily'}}, precision=1)
"""


def test_a_jobs_kpi_with_an_expression_is_a_calc_that_saying_again_leaves_alone(app):
    z = ZoneInfo("America/Toronto")
    a = datetime(2026, 6, 2, tzinfo=z).astimezone(timezone.utc)
    write(app, "s1.kwh", *[(a + timedelta(minutes=15 * i), float(i)) for i in range(4 * 30 + 1)])  # to 06:00 on the 3rd
    res = app.console.run(JOB, None)
    assert res["ok"], res
    [c] = calcs.all_calcs(app)
    assert (c["name"], c["shape"], c["version"]) == ("Daily energy", "kpi", 1)
    assert stored(app, out_uri(c["id"], "s1")) == {a: 96.0}
    assert app.console.run(JOB, None)["ok"]
    assert [x["version"] for x in calcs.get(app, c["id"])["versions"]] == [1]  # the same definition: no new version
    # a late correction: the calc follows it, the job needn't run. (It restates the reading that closes the day,
    # keeping the register rising: a fall leaves its day not whole since the review of fbe78e4, H1.)
    write(app, "s1.kwh", (a + timedelta(hours=24), 96.5))
    calc_engine.tick(app, (datetime.now(timezone.utc) + 2 * M).timestamp() * 1000)
    assert stored(app, out_uri(c["id"], "s1"))[a] != 96.0


def test_a_derive_from_a_series_is_a_snapshot_and_says_so(app):
    res = app.console.run("import pandas as pd\n"
                          "derive('Once', pd.Series([1.0], index=pd.to_datetime(['2026-06-01T12:00Z'])), equip=read_all('ahu').iloc[0])", None)
    assert res["ok"], res
    assert "snapshot" in res["stdout"]
    [p] = app.backend.read_filter('dis=="Once"', None)
    assert p.get("snapshot") is not None and p.get("snapshotAt")
    [u] = calcs.untracked(app)  # listed for moving to a calc
    assert (u["dis"], u["snapshot"], u["kpi"]) == ("Once", True, False) and u["owner"].endswith("s1.ahu1")
