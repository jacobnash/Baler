"""One meter, one figure (review of fbe78e4, H1).

"Meter kWh a day" booked a rise on the day of the reading before it; the Energy view books it on the day of the
reading that closes it, and called both days of a gap over a midnight whole. Now one function (energy.RISES,
rise_days) books a register's rises to days for both: each rise on the day of the reading that closes it (a
reading at 00:00 closes the day before), never prorated; a rise over a gap covers none of its time, so a gap over
a midnight leaves both days not whole. The KPI and the Energy view agree on every day's kWh and on whether it is
whole, gaps and all.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from baler.single import calc_engine, calc_library, calc_quality, calcs, energy
from baler.single import history as hist

Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
DAYS = 6
PT = "urn:point:haystack/site/m1.kwh"


def _rec(i, **tags):
    def val(v):
        if v is True:
            return {"_kind": "marker"}
        if isinstance(v, str) and v.startswith("@"):
            return {"_kind": "ref", "val": v[1:]}
        return v
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(), **{k: val(v) for k, v in tags.items()}}


def _figures(tmp_path, name, readings, tz="New_York", zone=Z, d0=D0, **point):
    """{day: (KPI kWh, KPI whole)} and {day: (Energy view kWh, Energy view whole)} over the complete days."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / name, graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in (
            _rec("m1", site=True, tz=tz), _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
            _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
                 tz=tz, elec=True, energy=True, sensor=True, **point))], "site")
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(PT, v, t.astimezone(timezone.utc), "kWh") for t, v in readings])
        cid = calc_library.install(app, "meter_kwh", "admin@example.com")["id"]
        for _ in range(10):
            rs = calc_engine.tick(app, int((d0 + timedelta(days=DAYS, hours=1)).timestamp() * 1000))
            assert all(r["error"] is None for r in rs), rs
            if not any(r.get("behind") for r in rs):
                break
        d = calcs.get(app, cid)["definition"]
        [row] = calcs.bind(app, d, cid)["bound"]
        s = calc_quality.settings(d)
        with app.pool.connection() as conn:
            tt, vv = hist.read_arrays(conn, row["output"])
            q = {t: (c, o, n) for t, c, o, n in calc_quality.rows(conn, row["output"], 0, 2**62)}
        kpi = {}
        for t, v in zip(tt.tolist(), vv.tolist()):
            day = datetime.fromtimestamp(t / 1000, zone).date().isoformat()
            kpi[day] = (float(v), not (t in q and calc_quality.is_partial(*q[t], s)))
        e = energy.summary(app, "x", None, d0.timestamp(), (d0 + timedelta(days=DAYS)).timestamp())
        [r] = e["sites"]
        view = {day: (v, day not in r["partial_days"]) for day, v in r["daily"].items() if v is not None}
        return kpi, view
    finally:
        app.close()


def _register(gaps, d0=D0, step=lambda t: timedelta(minutes=15)):
    """Readings every `step(t)` (15 minutes), 1 kWh a reading (so a rise over a gap is its readings' sum), less
    those in `gaps`. In UTC steps: a clock change doesn't move them."""
    out, x, t = [], 1000.0, d0.astimezone(timezone.utc)
    while t <= (d0 + timedelta(days=DAYS)).astimezone(timezone.utc):
        x += 1.0
        if not any(a <= t <= b for a, b in gaps):
            out.append((t, x))
        t += step(t)
    return out


def _same(kpi, view):
    days = sorted(set(kpi) | set(view))
    wrong = [f"{d}: KPI {kpi.get(d)}, Energy view {view.get(d)}" for d in days
             if d not in kpi or d not in view or abs(kpi[d][0] - view[d][0]) > 0.051 or kpi[d][1] != view[d][1]]
    return wrong


def test_a_gap_over_a_midnight_one_figure_and_both_days_not_whole(tmp_path):
    """The reviewer's case: 23:45 and 00:00 missing, so the rise 23:30 -> 00:15 (3 kWh) closes on Jun 4. Jun 3 has
    its rises to 23:30 (94 kWh), Jun 4 its 96 quarters' worth plus the two before midnight (98 kWh); neither is
    whole (the gap's split over the midnight is unknown). Every other day is 96 kWh and whole, in both."""
    gap = [(datetime(2026, 6, 3, 23, 45, tzinfo=Z), datetime(2026, 6, 4, 0, 0, tzinfo=Z))]
    kpi, view = _figures(tmp_path, "one", _register(gap))
    assert not _same(kpi, view), _same(kpi, view)
    assert kpi["2026-06-03"] == (94.0, False) and kpi["2026-06-04"] == (98.0, False), kpi
    assert all(v == (96.0, True) for d, v in kpi.items() if d not in ("2026-06-03", "2026-06-04")), kpi
    assert len(kpi) == DAYS


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_kpi_and_energy_view_agree_on_every_day_over_random_gaps(tmp_path, seed):
    """Random gaps (15 minutes to 9 hours, some over a midnight, one starting at a midnight): every day's kWh and
    whole/not-whole are the same in the KPI and the Energy view."""
    rng = random.Random(seed)
    gaps = []
    for _ in range(4):
        a = D0 + timedelta(days=rng.randint(0, DAYS - 1), hours=rng.choice((0, 3, 11, 20, 22, 23)),
                           minutes=rng.choice((0, 15, 30, 45)))
        gaps.append((a, a + timedelta(minutes=15 * rng.randint(1, 36))))
    kpi, view = _figures(tmp_path, f"r{seed}", _register(gaps))
    assert len(kpi) >= DAYS - 1, (kpi, gaps)
    assert not any(w for w in [_same(kpi, view)] if w), (_same(kpi, view), gaps)
    assert any(not w for _v, w in kpi.values()), "no day was left not whole: the gaps tested nothing"


def test_readings_a_minute_off_the_hour_are_not_a_gap(tmp_path):
    """The second review's case: an hourly register read at 10:59 and 12:01 (62 minutes: not a gap). Its 11:00 hour
    has no reading, which the Energy view counted as a missing hour; both call the day whole now."""
    moved = {"06-03 11:00": timedelta(minutes=-1), "06-03 12:00": timedelta(minutes=1)}  # 10:59 and 12:01
    reads = [(t + moved.get(t.astimezone(Z).strftime("%m-%d %H:%M"), timedelta(0)), x)
             for t, x in _register([], step=lambda t: timedelta(hours=1))]
    kpi, view = _figures(tmp_path, "jitter", reads)
    assert not _same(kpi, view), _same(kpi, view)
    assert kpi["2026-06-03"][1], kpi


def test_a_meter_that_changes_cadence(tmp_path):
    """15-minute readings, then 5-minute ones from Jun 4: each interval is judged against its neighbours', so no
    day is called a gap, in either."""
    cut = datetime(2026, 6, 4, tzinfo=Z)
    kpi, view = _figures(tmp_path, "cadence", _register(
        [], step=lambda t: timedelta(minutes=15 if t < cut else 5)))
    assert not _same(kpi, view), _same(kpi, view)
    assert all(w for _v, w in kpi.values()), kpi


def test_a_reset_leaves_its_day_not_whole_in_both(tmp_path):
    """A register reset to 0 at noon on Jun 3: what was used over that interval isn't known (the Energy view would
    estimate it from kW; there is none), so that day is not whole in either, and the figures agree."""
    reads = [(t, x - 900.0 if t >= datetime(2026, 6, 3, 12, tzinfo=Z) else x) for t, x in _register([])]
    kpi, view = _figures(tmp_path, "reset", reads)
    assert not _same(kpi, view), _same(kpi, view)
    assert kpi["2026-06-03"][1] is False and all(w for d, (_v, w) in kpi.items() if d != "2026-06-03"), kpi


def test_a_rollover_day_books_the_same_in_both(tmp_path):
    """Review 3 of 6a70180: a register with maxVal 1500 rolls over at 04:45 on Jun 6 (1499 -> 0). Both book that
    interval as maxVal - before + after (1 kWh), so the day is 96 kWh in the KPI and the Energy view, and neither
    calls it whole (a fall is not a clean reading). Before, the KPI booked the fall as none (95 kWh)."""
    reads = [(t, x - 1500.0 if x >= 1500.0 else x) for t, x in _register([])]
    kpi, view = _figures(tmp_path, "rollover", reads, maxVal=1500)
    assert not _same(kpi, view), _same(kpi, view)
    assert kpi["2026-06-06"] == (96.0, False), kpi
    assert all(v == (96.0, True) for d, v in kpi.items() if d != "2026-06-06"), kpi


def test_a_clock_change_at_midnight(tmp_path):
    """America/Santiago moves its clocks at 00:00 (Sep 6 2026 starts at 01:00): the day still books, in both."""
    zone = ZoneInfo("America/Santiago")
    d0 = datetime(2026, 9, 4, tzinfo=zone)
    kpi, view = _figures(tmp_path, "santiago", _register([], d0=d0), tz="Santiago", zone=zone, d0=d0)
    assert not _same(kpi, view), _same(kpi, view)
    assert kpi["2026-09-06"][0] == 92.0, kpi  # a 23-hour day


# ------------------------------------------------------------------ both shapes (review 4 of c20b640, M4)

def _site_figures(tmp_path, recs, series, days=3):
    """{day: the site's KPI kWh (its targets summed)} and {day: the Energy view's kWh}, over `days` from D0."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
        with app.pool.connection() as conn:
            for uri, unit, rows in series:
                hist.write_point_values(conn, [(uri, v, t.astimezone(timezone.utc), unit) for t, v in rows])
        cid = calc_library.install(app, "meter_kwh", "admin@example.com")["id"]
        for _ in range(10):
            rs = calc_engine.tick(app, int((D0 + timedelta(days=days, hours=1)).timestamp() * 1000))
            if not any(r.get("behind") for r in rs):
                break
        d = calcs.get(app, cid)["definition"]
        kpi = {}
        for row in calcs.bind(app, d, cid)["bound"]:
            with app.pool.connection() as conn:
                tt, vv = hist.read_arrays(conn, row["output"])
            for t, v in zip(tt.tolist(), vv.tolist()):
                day = datetime.fromtimestamp(t / 1000, Z).date().isoformat()
                kpi[day] = kpi.get(day, 0) + v
        e = energy.summary(app, "x", None, D0.timestamp(), (D0 + timedelta(days=days)).timestamp())
        return kpi, e["sites"][0]["daily"]
    finally:
        app.close()


def _rising(step, days=3):
    out, x, t = [], 1000.0, D0.astimezone(timezone.utc)
    while t <= (D0 + timedelta(days=days)).astimezone(timezone.utc):
        x += step
        out.append((t, x))
        t += timedelta(minutes=15)
    return out


def test_a_wh_register_books_kwh_in_both(tmp_path):
    """The reviewer's probe: a register in Wh (1000 Wh a quarter hour). The calc converts its input to kWh; the
    Energy view read the Wh as kWh (96,000 a day). Both book 96 kWh a day."""
    recs = [_rec("m1", site=True, tz="New_York"), _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
            _rec("m1.kwh", point=True, his=True, kind="Number", unit="Wh", equipRef="@m1.m", siteRef="@m1",
                 tz="New_York", elec=True, energy=True, sensor=True)]
    kpi, view = _site_figures(tmp_path / "wh", recs, [(PT, "Wh", _rising(1000.0))])
    assert kpi == view == {d: 96.0 for d in ("2026-06-01", "2026-06-02", "2026-06-03")}, (kpi, view)


def test_a_site_meter_and_another_main_meter_count_the_same_in_both(tmp_path):
    """The reviewer's probe: a site tags m1.m siteMeter and has another main meter, m1.t. The Energy view counts
    the siteMeter only; the KPI summed both (144 a day). One definition (energy.site_meters): 96 in both."""
    recs = [_rec("m1", site=True, tz="New_York"),
            _rec("m1.m", equip=True, meter=True, elec=True, siteMeter=True, siteRef="@m1"),
            _rec("m1.t", equip=True, meter=True, elec=True, siteRef="@m1"),
            _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
                 tz="New_York", elec=True, energy=True, sensor=True),
            _rec("m1.tkwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.t", siteRef="@m1",
                 tz="New_York", elec=True, energy=True, sensor=True)]
    kpi, view = _site_figures(tmp_path / "sm", recs, [(PT, "kWh", _rising(1.0)),
                                                      ("urn:point:haystack/site/m1.tkwh", "kWh", _rising(0.5))])
    assert kpi == view == {d: 96.0 for d in ("2026-06-01", "2026-06-02", "2026-06-03")}, (kpi, view)
