"""Savings baselines (baler.single.mv): a planted weekday/weekend pattern and
a planted 10 % saving are both recovered; a model that fits badly, or a
saving inside its own uncertainty, is not reported as a saving."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pytest

from baler.single import mv


def _days(start: date, n: int) -> list[str]:
    return [str(start + timedelta(days=i)) for i in range(n)]


def _building(days, saving=0.0, seed=1, noise=15.0, heat=30.0):
    """600 kWh a weekday, 250 a weekend day, +30 kWh per HDD; Gaussian noise."""
    rnd = np.random.default_rng(seed)
    n = len(days)
    temp = 45 + 15 * np.sin(np.arange(n) / 9.0) + rnd.normal(0, 4, n)  # °F
    hdd = np.maximum(65 - temp, 0)
    cdd = np.maximum(temp - 65, 0)
    weekend = np.array([date.fromisoformat(d).weekday() >= 5 for d in days])
    y = np.where(weekend, 250.0, 600.0) + heat * hdd + rnd.normal(0, noise, n)
    return y * (1 - saving), hdd, cdd


def test_a_weekday_weekend_pattern_and_a_ten_percent_saving_are_recovered():
    base_days = _days(date(2026, 1, 5), 84)
    y, hdd, cdd = _building(base_days)
    f = mv.fit(base_days, y, hdd, cdd)
    best = f["best"]
    assert best["kind"] in ("weather+daytype", "weather*daytype"), [(c["kind"], c["cv_rmse_pct"]) for c in f["candidates"]]
    co = best["coefficients"]
    assert co["weekend"] == pytest.approx(-350, abs=20)       # the day-type pattern
    assert co["per HDD"] == pytest.approx(30, abs=1.5)         # the weather slope
    assert f["reliable"], f["checks"]
    # without day type the same data fits far worse: the weekend drop is unexplained scatter
    weather_only = next(c for c in f["candidates"] if c["kind"] == "weather")
    assert weather_only["cv_rmse_pct"] > 3 * best["cv_rmse_pct"]

    rep_days = _days(date(2026, 3, 30), 42)
    ya, rh, rc = _building(rep_days, saving=0.10, seed=2)
    s = mv.savings(f, rep_days, ya, rh, rc)
    assert s["savings_pct"] == pytest.approx(10.0, abs=1.0)
    assert s["finding"] and s["uncertainty_kwh"] < s["savings_kwh"]
    assert s["verdict"].startswith("Saved ")
    assert all(d["low"] < d["expected"] < d["high"] for d in s["daily"])


def test_no_saving_is_not_a_finding():
    base_days = _days(date(2026, 1, 5), 84)
    f = mv.fit(base_days, *_building(base_days, noise=60))
    rep_days = _days(date(2026, 3, 30), 28)
    s = mv.savings(f, rep_days, *_building(rep_days, saving=0.0, seed=3, noise=60))
    assert f["reliable"]
    assert abs(s["savings_kwh"]) < s["uncertainty_kwh"] and not s["finding"]
    assert s["verdict"].startswith("No saving shown")


def test_a_poor_fit_or_a_backwards_slope_is_not_reliable():
    days = _days(date(2026, 1, 5), 60)
    rnd = np.random.default_rng(4)
    y = rnd.uniform(100, 900, 60)  # use unrelated to anything: CV(RMSE) far over 25 %
    hdd = rnd.uniform(0, 30, 60)
    f = mv.fit(days, y, hdd, np.zeros(60))
    assert not f["reliable"] and "CV(RMSE)" in f["reason"]
    s = mv.savings(f, days[:30], y[:30] * 0.5, hdd[:30], np.zeros(30))
    assert not s["finding"] and s["verdict"].startswith("Not reliable enough to report savings")

    # more use on warmer days: an HDD slope below zero is not a heating model, however well it fits
    y2 = 800 - 20 * hdd + rnd.normal(0, 5, 60)
    f2 = mv.fit(days, y2, hdd, np.zeros(60))
    assert all(c["sign_problems"] for c in f2["candidates"] if "per HDD" in c["terms"])
    assert "per HDD" not in f2["best"]["terms"] or not f2["reliable"]


def test_too_few_days_is_said_plainly():
    days = _days(date(2026, 1, 5), 7)
    y, hdd, cdd = _building(days)
    f = mv.fit(days, y, hdd, cdd)
    assert not f["reliable"] and "baseline days 7" in f["reason"]


def test_a_gas_heated_building_gets_its_cooling_balance_point_not_a_negative_heating_slope():
    """Electric use with gas heat: chillers run above 50 °F, nothing extra below. Against a fixed 65 °F
    base that reads as less use on colder days; the change-point model finds the balance point instead."""
    days = _days(date(2026, 1, 5), 180)
    rnd = np.random.default_rng(5)
    temp = 55 + 25 * np.sin(np.arange(180) / 30.0 - 1.5) + rnd.normal(0, 4, 180)
    weekend = np.array([date.fromisoformat(d).weekday() >= 5 for d in days])
    y = np.where(weekend, 3000.0, 9000.0) + np.where(weekend, 0, 200 * np.maximum(temp - 50, 0)) + rnd.normal(0, 150, 180)
    f = mv.fit(days, y, np.maximum(65 - temp, 0), np.maximum(temp - 65, 0), base=65.0)
    best = f["best"]
    assert f["reliable"], f["checks"]
    assert best["kind"] == "weather*daytype" and "per HDD" not in best["terms"], best["name"]
    assert best["balance_points"]["cooling"] == pytest.approx(50, abs=3)
    assert best["coefficients"]["per CDD"] == pytest.approx(200, rel=0.1)
    fixed = next(c for c in f["candidates"] if c["spec"].get("heat") == "fixed" and c["kind"] == "weather*daytype")
    assert any("heating slope is negative" in p for p in fixed["sign_problems"])


def test_a_report_period_colder_than_the_baseline_is_not_a_finding():
    """A summer baseline can't speak for January: the model would be extrapolating."""
    days = _days(date(2026, 1, 1), 365)
    rnd = np.random.default_rng(6)
    temp = 52 - 24 * np.cos(2 * np.pi * (np.arange(365) - 20) / 365) + rnd.normal(0, 3, 365)
    y = 5000 + 60 * np.maximum(temp - 55, 0) + 15 * np.maximum(55 - temp, 0) ** 1.5 + rnd.normal(0, 80, 365)
    hdd, cdd = np.maximum(65 - temp, 0), np.maximum(temp - 65, 0)
    summer = slice(150, 300)
    f = mv.fit(days[summer], y[summer], hdd[summer], cdd[summer], base=65.0)
    winter = slice(0, 60)
    s = mv.savings(f, days[winter], y[winter], hdd[winter], cdd[winter])
    assert s["days_outside_baseline_weather"] > 30 and not s["finding"]
    assert "colder of the 60 report days than any baseline day" in s["verdict"]
