"""QA B1: energy from a register that resets, rolls over, or disagrees with
its meter's kW. Each case is one day of 15-minute readings at a constant
100 kW (25 kWh an interval, 2,400 kWh a day) unless it says otherwise, with
the answer worked out by hand."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

UTC = timezone.utc
REG, KW = "urn:point:haystack/site/s1.mtr1.kwh", "urn:point:haystack/site/s1.mtr1.kw"
DAY0 = datetime(2026, 3, 2, 5, tzinfo=UTC)  # midnight in New York (EST)


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler import record_edit
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("register"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    record_edit.apply_edit(a.store, REG, {"set": {"maxVal": 1_000_000}})  # a six-digit register
    a.site = a.backend.read_filter('site and dis=="Riverside Hospital"', 1)[0]["id"].id
    yield a
    a.close()


def _day(app, n: int, register: list[float], kw: list[float] | None):
    """Readings at 00:00, 00:15 ... 24:00 of day n (97: the one at 24:00 closes the last interval)."""
    from baler.single import energy
    from baler.single import history as hist

    start = DAY0 + timedelta(days=n)
    rows = [(REG, v, start + timedelta(minutes=15 * i), "kWh") for i, v in enumerate(register)]
    rows += [(KW, v, start + timedelta(minutes=15 * i), "kW") for i, v in enumerate(kw or [])]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    out = energy.summary(app, sites=[app.site], start=start.timestamp(), end=(start + timedelta(days=1)).timestamp())
    return out["sites"][0], out["totals"]


def _steady(first: float, n: int = 97, per: float = 25.0) -> list[float]:
    return [first + per * i for i in range(n)]


def test_a_reset_is_never_negative_use_and_its_interval_comes_from_kw(app):
    reg = _steady(400_000)
    reg[41:] = [25.0 * (i - 40) for i in range(41, 97)]  # reset to 0 at 10:00; 10:15 reads 25 again
    reg[40] = 0.0
    row, tot = _day(app, 0, reg, [100.0] * 97)
    # 40 intervals before, the reset interval from kW (100 kW x 0.25 h = 25), 56 after: 2,400
    assert row["kwh"] == pytest.approx(2400.0, abs=0.05)
    c = row["energy_check"]
    assert c["resets"] == 1 and c["estimated_kwh"] == 25.0 and c["unrecovered_intervals"] == 0
    assert c["register_kwh"] == pytest.approx(2400.0) and c["kw_kwh"] == pytest.approx(2400.0)
    assert row["doubtful"] is False and row["doubtful_reason"] is None and tot["doubtful"] is False
    assert "went backwards 1 time; 25.0 kWh of those intervals estimated from kW" in c["reasons"][0]
    assert min(row["daily"].values()) >= 0


def test_a_rollover_at_max_val_counts_the_wrap(app):
    reg = [(999_000 + 25.0 * i) % 1_000_000 for i in range(97)]  # passes 1,000,000 at 10:00 and reads 0, 25, ...
    row, _ = _day(app, 1, reg, [100.0] * 97)
    assert row["kwh"] == pytest.approx(2400.0, abs=0.05)
    assert row["energy_check"]["rollovers"] == 1 and row["energy_check"]["resets"] == 0
    assert row["doubtful"] is False


def test_a_reset_with_no_kw_leaves_its_interval_out_and_says_so(app):
    reg = _steady(400_000)
    reg[40:] = [7.0 + 25.0 * (i - 40) for i in range(40, 97)]  # a replaced meter: starts at 7 at 10:00
    row, tot = _day(app, 10, reg, None)  # far from the other days: no kW reading at either end
    assert row["kwh"] == pytest.approx(2400.0 - 25.0, abs=0.05)  # the one unknown interval is missing, not negative
    c = row["energy_check"]
    assert c["resets"] == 1 and c["unrecovered_intervals"] == 1 and c["kw_kwh"] is None
    assert row["doubtful"] is True and "no kW to estimate from" in row["doubtful_reason"]
    assert tot["doubtful"] is True and tot["doubtful_reason"].startswith("Riverside Hospital: ")


def test_a_register_that_disagrees_with_kw_is_doubtful_with_both_figures(app):
    # QA's demo day: kW says 525 while the register advances at 280 kW
    row, _ = _day(app, 3, _steady(9_000, per=70.0), [525.0] * 97)
    assert row["kwh"] == pytest.approx(96 * 70.0, abs=0.05)  # the register stays the figure
    c = row["energy_check"]
    assert c["register_kwh"] == pytest.approx(6720.0) and c["kw_kwh"] == pytest.approx(12600.0)
    assert c["difference_pct"] == pytest.approx(-46.7)
    assert row["doubtful"] is True
    assert row["doubtful_reason"] == ("the meter's register gives 6,720.0 kWh and its kW 12,600.0 kWh "
                                      "for the same hours (-46.7 %)")


def test_within_tolerance_is_not_doubtful(app):
    row, _ = _day(app, 4, _steady(50_000, per=25.0 * 1.04), [100.0] * 97)  # 4 % apart: meters differ a little
    assert row["energy_check"]["difference_pct"] == pytest.approx(4.0) and row["doubtful"] is False


def test_the_old_method_reproduces_qas_6741_8_on_its_shape():
    """How the old code got a figure matching neither method: it took each hour's last reading,
    differenced them, and dropped every hour whose difference was negative - the whole hour,
    use before the fall included. A hand-built day with QA's shape shows the two losses."""
    import pandas as pd

    t = pd.date_range("2026-12-20T23:00-05:00", periods=101, freq="15min")  # an hour before, to 24:00
    reg = pd.Series([100_000.0 + 125.0 * i for i in range(101)], index=t)  # 500 kW all day
    reg[t >= "2026-12-21T12:45-05:00"] -= 100_000.0  # reset at 12:45
    h = reg.resample("1h").last()
    d = h.diff()
    d[d < 0] = float("nan")
    day = d[(d.index >= "2026-12-21T00:00-05:00") & (d.index < "2026-12-22T00:00-05:00")]
    # 24 h at 500 kW is 12,000 kWh; the old method dropped the 12:00 hour whole, use before the reset included
    assert list(day[day.isna()].index.strftime("%H:%M")) == ["12:00"]
    assert day.sum() == pytest.approx(11_500.0)


def test_the_energy_page_marks_a_doubtful_figure(tmp_path):
    """tests/e2e/single_ui_energy_doubtful.js, on yesterday (New York) planted like QA's demo day."""
    import os
    import subprocess
    import threading
    from zoneinfo import ZoneInfo

    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app = App(tmp_path / "d", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    ny = ZoneInfo("America/New_York")
    start = (datetime.now(ny) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    t = [start + timedelta(minutes=15 * i) for i in range(97)]
    rows = [(REG, 9_000 + 70.0 * i, x.astimezone(UTC), "kWh") for i, x in enumerate(t)]
    rows += [(KW, 525.0, x.astimezone(UTC), "kW") for x in t]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_energy_doubtful.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=120, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 8, r.stdout
    finally:
        srv.shutdown()
        app.close()


# QA portfolio audit 4: the hospital's 21 December was doubtful on its own (register 7,916 kWh against kW
# 9,502) but not in the week, the month or the year that hold it, where one day's gap is lost in the total;
# and "3 intervals have no kW" appeared for the day though the meter has kW for all 96.

def _write(app, rows):
    from baler.single import history as hist

    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


def _summary(app, a, b):
    from baler.single import energy

    out = energy.summary(app, sites=[app.site], start=a.timestamp(), end=b.timestamp())
    return out["sites"][0], out["totals"]


def test_a_doubtful_day_makes_the_week_that_holds_it_doubtful_and_is_named(app):
    """Seven days at 100 kW; on the fourth the register advances 22.5 kWh an interval (2,160 kWh) against
    kW's 25 (2,400): -10 % that day. Over the week the register gives 6 x 2,400 + 2,160 = 16,560 against
    16,800: -1.4 %, inside the 5 % tolerance, so the week alone looked sound. Local days (EDT by April)."""
    from zoneinfo import ZoneInfo

    start = datetime(2026, 4, 1, tzinfo=ZoneInfo("America/New_York"))
    reg, v = [], 100_000.0
    for i in range(7 * 96 + 1):
        reg.append(v)
        v += 22.5 if 3 * 96 <= i < 4 * 96 else 25.0
    rows = [(REG, x, start + timedelta(minutes=15 * i), "kWh") for i, x in enumerate(reg)]
    rows += [(KW, 100.0, start + timedelta(minutes=15 * i), "kW") for i in range(7 * 96 + 1)]
    _write(app, rows)
    row, tot = _summary(app, start, start + timedelta(days=7))
    c = row["energy_check"]
    assert row["kwh"] == pytest.approx(16_560.0, abs=0.05) and c["difference_pct"] == pytest.approx(-1.4)
    assert c["doubtful_days"] == {"2026-04-04": {"register_kwh": 2160.0, "kw_kwh": 2400.0, "difference_pct": -10.0}}
    assert row["doubtful"] is True and tot["doubtful"] is True
    assert row["doubtful_reason"] == ("includes 1 doubtful day, register and kW apart: 4 Apr 2026 "
                                      "(register 2,160.0, kW 2,400.0 kWh, -10.0 %)")
    one, _ = _summary(app, start + timedelta(days=3), start + timedelta(days=4))  # the day alone: said once
    assert one["doubtful_reason"] == ("the meter's register gives 2,160.0 kWh and its kW 2,400.0 kWh "
                                      "for the same hours (-10.0 %)")
    ok, _ = _summary(app, start, start + timedelta(days=3))
    assert ok["doubtful"] is False and ok["energy_check"]["doubtful_days"] == {}


def test_a_reset_just_past_the_range_is_not_the_ranges_and_one_inside_is_counted_the_same_at_any_width(app):
    """A register reset at 00:30 the next day, with kW all along. A range ending at midnight doesn't hold that
    interval: no reset and nothing unrecovered (it used to count the margin hour read past the range, where
    it had no kW). Day or two days, a reset inside is estimated from kW: 25 kWh, nothing missing."""
    start = DAY0 + timedelta(days=40)
    n = 2 * 96 + 1
    reg = [300_000.0 + 25.0 * i for i in range(n)]
    for i in range(96 + 2, n):  # 00:30 the next day reads 0, then 25 an interval
        reg[i] = 25.0 * (i - 96 - 2)
    rows = [(REG, x, start + timedelta(minutes=15 * i), "kWh") for i, x in enumerate(reg)]
    rows += [(KW, 100.0, start + timedelta(minutes=15 * i), "kW") for i in range(n)]
    _write(app, rows)
    day, _ = _summary(app, start, start + timedelta(days=1))
    c = day["energy_check"]
    assert (c["resets"], c["unrecovered_intervals"], day["doubtful"]) == (0, 0, False), c
    assert day["kwh"] == pytest.approx(2400.0, abs=0.05)
    for b in (start + timedelta(days=1, hours=1), start + timedelta(days=2)):
        r, _ = _summary(app, start + timedelta(days=1), b)
        c = r["energy_check"]
        assert (c["resets"], c["unrecovered_intervals"], c["estimated_kwh"]) == (1, 0, 25.0), (b, c)
        assert r["doubtful"] is False


def test_a_clean_day_in_progress_is_never_doubtful_at_any_time_of_day(app):
    """QA audit 4 follow-up: the demo's 22 December, read at 03:58 with readings to 03:45, was doubtful at
    -6.3 %: the hour in progress had three of its four kW readings, and kW's hour was their mean times the
    whole hour (100 kWh) against the register's three steps (75). Here a clean meter, 100 kW and 25 kWh an
    interval from midnight, is read up to each time: 15 readings by 03:50 are 375 kWh, and so on."""
    from zoneinfo import ZoneInfo

    day = datetime(2026, 1, 20, tzinfo=ZoneInfo("America/New_York"))
    q = timedelta(minutes=15)
    written = 0
    for hh, mm in ((3, 50), (9, 5), (13, 59), (23, 10)):
        now = day + timedelta(hours=hh, minutes=mm)
        n = int((now - day) / q)  # readings stamped at the ends of the intervals so far
        rows = [(REG, 200_000.0 + 25.0 * i, day + q * i, "kWh") for i in range(written, n + 1)]
        rows += [(KW, 100.0, day + q * i, "kW") for i in range(max(written, 1), n + 1)]
        _write(app, rows)
        written = n + 1
        row, _ = _summary(app, day, now)
        c = row["energy_check"]
        assert row["kwh"] == pytest.approx(25.0 * n, abs=0.05), (hh, row["kwh"])
        assert c["kw_kwh"] == pytest.approx(25.0 * n, abs=0.05) and c["difference_pct"] == 0.0, (hh, c)
        assert row["doubtful"] is False and c["doubtful_days"] == {}, (hh, row["doubtful_reason"])


def test_a_gap_in_kw_is_not_filled_in(app):
    """kW at 100 read at 00:15 .. 01:15 and 02:00, missing 01:30 and 01:45, no register that day: six
    readings, 150 kWh. The 02:00 reading closes 01:45-02:00 after a 45-minute gap, so it counts 15 minutes;
    the 01:00 hour, two readings of four, isn't filled in to 100 kWh (it used to be: 200 in all)."""
    start = DAY0 + timedelta(days=70)
    q = timedelta(minutes=15)
    _write(app, [(KW, 100.0, start + q * i, "kW") for i in range(1, 9) if i not in (6, 7)])
    row, _ = _summary(app, start, start + timedelta(hours=2))
    assert row["energy_check"]["method"] == "kW"
    assert row["kwh"] == pytest.approx(150.0, abs=0.05)


def test_the_last_reading_counts_its_own_cadence_after_a_faster_stretch(app):
    """The demo's December holds a 1-minute fortnight, so the month's median reading interval is a minute and
    its last 15-minute reading counted one minute (22 December read +6.6 % apart in the month, 0 % alone).
    Here 100 kW read every minute to 10:00, then every 15 minutes to 12:00: 12 h x 100 = 1,200 kWh."""
    start = DAY0 + timedelta(days=80)
    rows = [(KW, 100.0, start + timedelta(minutes=i), "kW") for i in range(1, 601)]
    rows += [(KW, 100.0, start + timedelta(hours=10, minutes=15 * i), "kW") for i in range(1, 9)]
    _write(app, rows)
    row, _ = _summary(app, start, start + timedelta(hours=12))
    assert row["kwh"] == pytest.approx(1200.0, abs=0.05)
