"""baler.single.cycling: hunting (spectral, windowed, persistent) and short cycling,
on synthetic loops with known answers, and the non-faults that must stay quiet."""

from __future__ import annotations

import numpy as np
import pytest

from baler.single import cycling as cy

DAY = 86400.0
rng = np.random.default_rng(3)


def _t(days=1.0, step=60.0):
    return np.arange(0, days * DAY, step)


def _osc(t, period, amp, a, b, base=50.0, noise=0.5):
    x = base + rng.normal(0, noise, len(t))
    m = (t >= a) & (t < b)
    return x + np.where(m, amp * np.sin(2 * np.pi * t / period), 0.0)


def _cov(t, x, inc, heartbeat=900.0):
    keep = [0]
    for i in range(1, len(t)):
        if abs(x[i] - x[keep[-1]]) >= inc or t[i] - t[keep[-1]] >= heartbeat:
            keep.append(i)
    k = np.array(keep)
    return t[k], x[k]


@pytest.mark.parametrize("period", [300, 720, 1800])
@pytest.mark.parametrize("amp", [2.0, 8.0])
def test_planted_oscillation_found_with_period_and_amplitude(period, amp):
    t = _t()
    a, b = 6 * 3600, 14 * 3600
    r = cy.hunting(t, _osc(t, period, amp, a, b), deadband=1.0)
    assert r["verdict"] == "hunting"
    [e] = r["episodes"]
    assert abs(e["period_s"] / period - 1) <= 0.10
    assert abs(e["amplitude"] / amp - 1) <= 0.25
    edge = max(2 * period, 1800)  # the edges are known to within a window (30 minutes at the shortest)
    assert a - edge <= e["start"] and e["end"] <= b + edge
    # cycles and travel against what was planted (four amplitudes a cycle)
    assert e["cycles"] == pytest.approx((b - a) / period, rel=0.25)
    assert e["travel"] == pytest.approx(4 * amp * (b - a) / period, rel=0.35)


def test_two_minute_period_needs_faster_than_one_minute_samples():
    # 1-minute samples can't show a 2-minute wave; change-of-value from a fine trend can
    tf = _t(step=10)
    x = _osc(tf, 120, 4, 6 * 3600, 9 * 3600, noise=0.2)
    coarse = cy.hunting(tf[::6], x[::6], deadband=1.0)
    assert coarse["verdict"] == "steady" and "can't be seen" in coarse["reason"]
    tc, xc = _cov(tf, x, 1.0)
    fine = cy.hunting(tc, xc, deadband=1.0)
    assert fine["verdict"] == "hunting"
    assert abs(fine["episodes"][0]["period_s"] / 120 - 1) <= 0.10


def test_fifteen_minute_trend_is_too_coarse_not_steady():
    t = _t(days=7, step=900)
    r = cy.hunting(t, 50 + rng.normal(0, 1, len(t)), deadband=1.0)
    assert r["verdict"] == "too_coarse"
    assert "too coarse to judge" in r["reason"] and "1-minute" in r["reason"] or "minute" in r["reason"]


def test_lomb_scargle_agrees_on_irregular_samples():
    t = np.sort(rng.uniform(0, DAY, 1800))
    r = cy.hunting(t, _osc(t, 720, 5, 4 * 3600, 16 * 3600), deadband=1.0, method="ls")
    assert r["verdict"] == "hunting"
    assert abs(r["episodes"][0]["period_s"] / 720 - 1) <= 0.10


def test_non_faults_stay_quiet():
    t = _t()
    h = t / 3600
    cases = {
        # a setpoint step and its damped settling (zeta 0.3, 6-minute natural period)
        "step": 55 + np.where(h >= 10, -5 * (1 - np.exp(-0.3 * 2 * np.pi / 360 * (t - 36000))
                                              * np.cos(2 * np.pi / 360 * (t - 36000))), 0) + rng.normal(0, 0.1, len(t)),
        "startup": 60 + 12 * (1 - np.exp(-np.clip(t - 6 * 3600, 0, None) / 1800)) * (h >= 6) + rng.normal(0, 0.2, len(t)),
        "daily": 70 + 4 * np.sin(2 * np.pi * t / DAY) + rng.normal(0, 0.2, len(t)),
        "noise": 72 + rng.normal(0, 0.8, len(t)),
        "saturated": np.where((h > 8) & (h < 18), 100.0, 30 + rng.normal(0, 0.5, len(t))),
        "closed": np.zeros(len(t)),
    }
    for name, x in cases.items():
        r = cy.hunting(t, x, deadband=0.3)
        assert r["verdict"] == "steady", (name, r["episodes"][:1])


def test_loop_tells_hunting_from_disturbance_and_setpoint():
    t = _t()
    a, b = 6 * 3600, 14 * 3600
    steady_sp = (t, 72 + rng.normal(0, 0.02, len(t)), 0.3)
    cv = (t, _osc(t, 1200, 1.0, a, b, base=72, noise=0.1), 0.3)
    out_osc = (t, _osc(t, 1200, 15, a, b, base=40, noise=0.5), 1.0)
    out_flat = (t, 40 + rng.normal(0, 0.3, len(t)), 1.0)
    sp_osc = (t, _osc(t, 1200, 1.0, a, b, base=72, noise=0.02), 0.3)
    assert cy.loop({"setpoint": steady_sp, "cv": cv, "output": out_osc})["kind"] == "hunting"
    assert cy.loop({"setpoint": steady_sp, "cv": cv, "output": out_flat})["kind"] == "disturbance"
    assert cy.loop({"setpoint": sp_osc, "cv": cv, "output": out_osc})["kind"] == "setpoint-driven"


def _run(t, pattern):
    return np.array([pattern(x) for x in t], bool)


def test_short_cycling_from_status_events_and_power():
    t = _t(step=60)
    h = t / 3600
    on = np.where((h >= 9) & (h < 13), (t % 600) < 240, (h >= 6) & (h < 18))  # 4 on / 6 off for 4 h
    r = cy.cycling(t, on, min_on=900, min_off=600)
    assert r["verdict"] == "cycling"
    [e] = r["episodes"]
    assert e["starts_per_hour"] == pytest.approx(6, abs=1)
    assert e["median_on_s"] == pytest.approx(240, abs=60) and e["median_off_s"] == pytest.approx(360, abs=60)
    # the same from the status trended on change only
    ch = np.concatenate(([0], np.nonzero(on[1:] != on[:-1])[0] + 1))
    assert cy.cycling(t[ch], on[ch], min_on=900, min_off=600)["verdict"] == "cycling"
    # and from kW, for equipment with no run status
    kw = np.where(on, 150, 0) + rng.normal(0, 2, len(t))
    s = cy.cycling(t, cy.on_from_analog(t, kw), min_on=900, min_off=600)
    assert s["verdict"] == "cycling"


def test_staging_single_trip_and_coarse_are_not_cycling():
    t = _t(step=60)
    h = t / 3600
    staging = (h >= 8) & (h < 18) & ((t % 3900) < 2700)  # 45 on, 20 off
    assert cy.cycling(t, staging, min_on=900, min_off=600)["verdict"] == "steady"
    trip = (h >= 6) & (h < 18) & ~((h >= 10) & (h < 10.05))
    assert cy.cycling(t, trip, min_on=600, min_off=300)["verdict"] == "steady"
    t15 = _t(step=900)
    assert cy.cycling(t15, (t15 / 3600 >= 6) & (t15 / 3600 < 18), min_on=600, min_off=300)["verdict"] == "too_coarse"


def test_words_are_plain():
    e = {"start": 0, "end": 7200, "period_s": 300, "amplitude": 12, "cycles": 24, "travel": 1150}
    assert cy.words_hunting(e, "%") == "Oscillating every 5 min, ±12 %, for 2.0 h (24 cycles, 1150 % of travel)."
