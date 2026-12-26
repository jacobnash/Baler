"""QA B2-B4: demand and fixed charges billed by calendar month as a utility
bills them, the fixed charge once a month (never prorated), and the demand
interval a tariff setting, with the time of the peak.

The meter reads 100 kW all through February and March 2026 (New York), with
two planted peaks, one 15-minute interval each: 400 kW over 14:00-14:15 on
10 February and 300 kW over 09:00-09:15 on 5 March. A meter stamps each
reading at the END of the interval it averages (QA audit 3), so the readings
run from 00:15 on 1 February to 00:00 on 1 April and the peaks are stamped
14:15 and 09:15. The answers below are worked by hand from that."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
KW = "urn:point:haystack/site/s1.mtr1.kw"
FEB, MAR, APR = (datetime(2026, m, 1, tzinfo=NY) for m in (2, 3, 4))
PEAKS = {datetime(2026, 2, 10, 14, 15, tzinfo=NY): 400.0, datetime(2026, 3, 5, 9, 15, tzinfo=NY): 300.0}
TARIFF = {"name": "Bill", "currency": "USD", "energy_rate": 0.10, "demand_rate": 15.0, "fixed_monthly": 80.0,
          "default": True}


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    a = _make(tmp_path_factory.mktemp("billing"), FEB)
    yield a
    a.close()


def _make(path, first: datetime, starts: bool = False, peaks: dict | None = None):
    """The meter at 100 kW with the planted peaks, its intervals from `first` to the end of March, each
    reading stamped at its interval's end; with `starts`, at its start, the point tagged hisIntervalStart."""
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(path, graph_in_memory=True)
    recs = [r for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))
            if not str(r.get("id", {}).get("val", "")).endswith("s1.mtr1.kwh")]  # kW only: a meter without a register
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    a.site = a.backend.read_filter('site and dis=="Riverside Hospital"', 1)[0]["id"].id
    rows, t, q = [], first, timedelta(minutes=15)
    while t < APR:
        end = (t.astimezone(UTC) + q).astimezone(NY)
        rows.append((KW, (PEAKS if peaks is None else peaks).get(end, 100.0), (t if starts else end).astimezone(UTC), "kW"))
        t = end
    if starts:
        from baler import record_edit
        record_edit.apply_edit(a.store, KW, {"set": {"hisIntervalStart": True}})
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    return a


def _run(app, a: datetime, b: datetime, **tariff):
    from baler.single import energy

    energy.save_tariff(app, {**TARIFF, **tariff, "id": "bill"})
    out = energy.summary(app, sites=[app.site], start=a.timestamp(), end=b.timestamp())
    return out["sites"][0]


def test_a_whole_month_is_billed_its_peak_once_and_its_fixed_charge_once(app):
    r = _run(app, FEB, MAR)
    assert r["cost_demand"] == 400 * 15.0 and r["cost_fixed"] == 80.0  # B2, B3: one peak, one fixed charge
    hours = 28 * 24
    assert r["kwh"] == pytest.approx(100 * hours + (400 - 100) / 4, abs=0.1)  # the 15 minutes at 400 kW in a mean
    assert r["cost"] == pytest.approx(r["kwh"] * 0.10 + 6000 + 80, abs=0.01)
    # B4: when; labelled by the interval's end, as the readings are (rule-engine audit: it was its start)
    assert r["peak_kw"] == 400.0 and r["peak_at"] == "2026-02-10T14:15:00-05:00"
    assert r["demand_interval_min"] == 15 and r["demand_window"] == "fixed"
    assert r["billing"] == [{"month": "2026-02", "whole": True, "no_data": False, "from": "2026-02-01T00:00:00-05:00",
                             "to": "2026-03-01T00:00:00-05:00", "peak_kw": 400.0, "peak_at": "2026-02-10T14:15:00-05:00",
                             "peak_at_is": "interval end", "demand_charge": 6000.0, "fixed_charge": 80.0}]
    assert r["cost_note"] is None


def test_the_fixed_charge_is_80_each_month_whatever_its_length(app):
    r = _run(app, FEB, APR)  # February has 28 days, March 31: 80 each, not prorated by hours
    assert r["cost_fixed"] == 160.0
    assert [(b["month"], b["fixed_charge"], b["demand_charge"]) for b in r["billing"]] == [
        ("2026-02", 80.0, 6000.0), ("2026-03", 80.0, 4500.0)]
    assert r["cost_demand"] == 10_500.0


def test_one_day_never_carries_a_months_demand_charge(app):
    day = datetime(2026, 2, 10, tzinfo=NY)
    r = _run(app, day, day + timedelta(days=1))
    assert r["cost_demand"] is None and r["cost_fixed"] is None  # billed monthly: not this day's cost
    assert r["cost"] == r["cost_energy"] == pytest.approx((100 * 24 + 75) * 0.10, abs=0.01)
    b = r["billing"][0]
    assert not b["whole"] and b["peak_kw"] == 400.0 and b["demand_charge"] == 6000.0  # to date, listed apart
    assert r["cost_note"] == ("demand and fixed charges are billed by calendar month, so they are in the cost only for "
                              "whole months the meter's data spans. Not included, month to date: 2026-02: peak 400.0 kW, 6,000.00 demand and "
                              "80.00 fixed for the month (USD)")


def test_whole_months_count_and_the_partial_one_is_listed(app):
    r = _run(app, FEB, datetime(2026, 3, 4, tzinfo=NY))  # all of February, 3 days of March (before its peak)
    assert r["cost_demand"] == 6000.0 and r["cost_fixed"] == 80.0
    mar = r["billing"][1]
    assert mar["month"] == "2026-03" and not mar["whole"] and mar["peak_kw"] == 100.0


@pytest.mark.parametrize(("minutes", "window", "peak", "at"), [
    # each labelled by its interval's END (rule-engine audit: by its start before, beside readings stamped at theirs)
    (15, "fixed", 400.0, "2026-02-10T14:15:00-05:00"),
    (30, "fixed", 250.0, "2026-02-10T14:30:00-05:00"),     # 14:00-14:30: (400 + 100) / 2
    (60, "fixed", 175.0, "2026-02-10T15:00:00-05:00"),     # (400 + 3 x 100) / 4: QA's "highest 60-minute mean"
    (30, "sliding", 250.0, "2026-02-10T14:15:00-05:00"),   # the first 30 minutes holding 14:00-14:15: 13:45-14:15
    (60, "sliding", 175.0, "2026-02-10T14:15:00-05:00"),
])
def test_the_demand_interval_is_the_tariffs(app, minutes, window, peak, at):
    r = _run(app, FEB, MAR, demand_interval_min=minutes, demand_window=window)
    assert (r["peak_kw"], r["peak_at"], r["demand_interval_min"], r["demand_window"]) == (peak, at, minutes, window)
    assert r["cost_demand"] == peak * 15.0


def test_bad_tariff_settings_are_refused():
    from baler.single import energy

    for bad in ({"demand_interval_min": 5}, {"demand_interval_min": True}, {"demand_window": "rolling"},
                {"fixed_monthly": float("nan")}, {"demand_rate": float("inf")}):
        with pytest.raises(ValueError):
            energy._clean_tariff({**TARIFF, **bad})


def test_the_energy_page_bills_by_month(tmp_path):
    """tests/e2e/single_ui_energy_billing.js: last month whole, with a planted 400 kW quarter hour; yesterday partial."""
    import os
    import subprocess
    import threading

    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app = App(tmp_path / "d", graph_in_memory=True)
    recs = [r for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))
            if not str(r.get("id", {}).get("val", "")).endswith("s1.mtr1.kwh")]
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    now = datetime.now(NY)
    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    peak = last_month.replace(day=10, hour=14)
    rows, t = [], last_month.astimezone(UTC) + timedelta(minutes=15)  # each reading stamped at its interval's end
    while t < datetime.now(UTC):
        rows.append((KW, 400.0 if t == (peak + timedelta(minutes=15)).astimezone(UTC) else 100.0, t, "kW"))
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_energy_billing.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "PEAK": (peak + timedelta(minutes=30)).strftime("%m-%d %H:%M"),
                                                       "LM": f"{last_month.date()} to {(this_month - timedelta(days=1)).date()}",
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 8, r.stdout
    finally:
        srv.shutdown()
        app.close()


# QA portfolio audit 7: /energy?range=2025 on the demo billed 12 fixed charges and a December demand
# charge from a five-hour peak, every month "whole", though the meter's first reading was 31 December.

def test_months_before_the_first_reading_cost_nothing(app):
    r = _run(app, datetime(2026, 1, 1, tzinfo=NY), datetime(2027, 1, 1, tzinfo=NY))  # the year; data Feb and Mar
    by = {b["month"]: b for b in r["billing"]}
    assert len(by) == 12 and [m for m, b in by.items() if not b["no_data"]] == ["2026-02", "2026-03"]
    jan = by["2026-01"]
    assert not jan["whole"] and jan["fixed_charge"] is None and jan["demand_charge"] is None and jan["peak_kw"] is None
    assert r["cost_fixed"] == 160.0 and r["cost_demand"] == 10_500.0  # two months, not 12 x 80 = 960
    assert r["cost_note"] is None  # nothing month to date: the other ten have no readings at all
    assert r["cost"] == pytest.approx(r["cost_energy"] + 10_500 + 160, abs=0.01)


def test_a_month_the_data_starts_in_is_not_whole(tmp_path):
    a = _make(tmp_path, datetime(2026, 2, 27, 19, tzinfo=NY))  # five hours of February, then all of March
    try:
        r = _run(a, FEB, APR)
    finally:
        a.close()
    feb, mar = r["billing"]
    assert not feb["whole"] and not feb["no_data"] and feb["peak_kw"] == 100.0  # to date: listed, not billed
    assert mar["whole"] and mar["demand_charge"] == 4500.0
    assert r["cost_demand"] == 4500.0 and r["cost_fixed"] == 80.0  # March only: not 2 x 80, not February's 1,500
    assert "2026-02: peak 100.0 kW, 1,500.00 demand and 80.00 fixed for the month" in r["cost_note"]


def test_portfolio_demand_and_fixed_are_null_when_a_site_has_only_part_months(app, monkeypatch):
    """QA portfolio audit 6: the totals showed 0.00 demand and fixed for a part-month range. One site billed
    6,000 demand and 80 fixed for a whole month and another has only a part month (null, with a note):
    the portfolio can't say 6,080, nor 0.00. Energy still adds up."""
    from baler.single import energy

    rows = [{"site": "a", "dis": "A", "kwh": 1000.0, "cost": 6180.0, "cost_energy": 100.0, "cost_demand": 6000.0,
             "cost_fixed": 80.0, "currency": "USD", "cost_note": None, "doubtful": False},
            {"site": "b", "dis": "B", "kwh": 500.0, "cost": 50.0, "cost_energy": 50.0, "cost_demand": None,
             "cost_fixed": None, "currency": "USD", "cost_note": "billed monthly", "doubtful": False}]
    monkeypatch.setattr(app.console, "run", lambda *a, **k: {"ok": True, "value": {
        "rows": [dict(x) for x in rows], "coincident": {"peak_kw": None, "at": None}}})
    t = energy.summary(app, start=FEB.timestamp(), end=MAR.timestamp())["totals"]
    assert t["cost_demand"] is None and t["cost_fixed"] is None
    assert t["cost_energy"] == 150.0 and t["kwh"] == 1500.0 and t["cost"] == 6230.0
    assert t["cost_note"] == "B: billed monthly"
    rows[1]["currency"] = "CAD"
    energy._MEMO.clear()  # the stand-in program's answer changed, not its inputs: summary's memo would keep the first
    t = energy.summary(app, start=FEB.timestamp(), end=MAR.timestamp())["totals"]
    assert t["cost_by_currency"]["USD"]["cost_demand"] == 6000.0 and t["cost_by_currency"]["CAD"]["cost_demand"] is None


# QA portfolio audit 3: the office's 30-minute fixed demand was taken over :45-:15, not :00-:30, because
# readings stamped at their interval's end were binned as if stamped at its start; peak_at 15 minutes late.

def test_a_half_hour_demand_interval_is_the_clock_half_hour(tmp_path):
    """Two quarter hours at 300 kW, 14:15-14:30 and 14:30-14:45 (stamped 14:30 and 14:45), straddle the half
    hours: 14:00-14:30 averages (100 + 300) / 2 = 200 and 14:30-15:00 (300 + 100) / 2 = 200. Peak 200 kW at
    14:00 (labelled 14:30, its end). Binned by stamp as if each were its interval's start, 14:30 and 14:45 paired:
    300 kW at 14:30."""
    a = _make(tmp_path, FEB, peaks={datetime(2026, 2, 10, 14, 30, tzinfo=NY): 300.0,
                                    datetime(2026, 2, 10, 14, 45, tzinfo=NY): 300.0})
    try:
        r = _run(a, FEB, MAR, demand_interval_min=30)
        assert r["peak_kw"] == 200.0 and r["peak_at"] == "2026-02-10T14:30:00-05:00"
        assert r["cost_demand"] == 200 * 15.0
        r = _run(a, FEB, MAR)  # 15 minutes: the first of the two quarter hours
        assert r["peak_kw"] == 300.0 and r["peak_at"] == "2026-02-10T14:30:00-05:00"
    finally:
        a.close()


def test_the_last_quarter_hours_energy_is_in_its_own_hour_for_time_of_use(tmp_path):
    """400 kW over 14:45-15:00 (stamped 15:00) is in the 14:00-15:00 hour: (3 x 100 + 400) / 4 = 175 kWh.
    A time-of-use period 14:00-15:00 at 1.00 bills it: 23 x 100 x 0.10 + 175 = 405; not 15:00-16:00's."""
    a = _make(tmp_path, FEB, peaks={datetime(2026, 2, 10, 15, tzinfo=NY): 400.0})
    day = datetime(2026, 2, 10, tzinfo=NY)
    try:
        r = _run(a, day, day + timedelta(days=1), tou=[{"days": "all", "from": "14:00", "to": "15:00", "rate": 1.0}])
        assert r["kwh"] == pytest.approx(100 * 24 + 75, abs=0.01)
        assert r["cost_energy"] == pytest.approx(100 * 23 * 0.10 + 175 * 1.0, abs=0.01)
    finally:
        a.close()


def test_a_point_stamped_at_its_intervals_start_says_so_and_gives_the_same_bill(tmp_path):
    a = _make(tmp_path, FEB, starts=True)  # the 400 kW interval is stamped 14:00
    try:
        for minutes, at in ((15, "14:15"), (30, "14:30"), (60, "15:00")):  # its interval's end
            r = _run(a, FEB, MAR, demand_interval_min=minutes)
            assert r["peak_at"] == f"2026-02-10T{at}:00-05:00", minutes
        assert r["kwh"] == pytest.approx(100 * 28 * 24 + 75, abs=0.1) and r["billing"][0]["whole"]
    finally:
        a.close()
