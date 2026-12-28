"""QA B9: the baseline's uncertainty written out and checked by hand; balance
points kept physical; the model chosen on held-out days.

The formula (ASHRAE Guideline 14-2014, Annex B):
    U = t * 1.26 * CV * E * sqrt((n / n') * (1 + 2/n) / m),  n' = n (1 - rho) / (1 + rho)
Worked on paper for t 1.7, CV 10 %, E 30,000 kWh, n 28, rho 0.4, m 30:
    n' = 28 * 0.6 / 1.4 = 12;  (28 / 12) * (1 + 2/28) / 30 = 2.5 / 30 = 0.083333;  sqrt = 0.288675
    U = 1.7 * 1.26 * 0.10 * 30,000 * 0.288675 = 6,426 * 0.288675 = 1,855.0 kWh
and with rho 0 (n' = n): sqrt(1.071429 / 30) = 0.188982, U = 6,426 * 0.188982 = 1,214.4 kWh."""

from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pytest

from baler.single import mv


def test_the_formula_by_hand():
    assert mv.uncertainty(1.7, 0.10, 30_000, 28, 0.4, 30) == pytest.approx(1855.0, abs=0.05)
    assert mv.uncertainty(1.7, 0.10, 30_000, 28, 0.0, 30) == pytest.approx(1214.4, abs=0.05)
    assert mv.uncertainty(1.7, 0.10, 30_000, 28, -0.3, 30) == mv.uncertainty(1.7, 0.10, 30_000, 28, 0.0, 30)  # no credit


@pytest.mark.parametrize(("df", "table"), [(10, 1.812), (28, 1.701), (120, 1.658), (267, 1.651)])
def test_t_matches_the_printed_table(df, table):
    assert mv._t(df) == pytest.approx(table, abs=0.002)  # two-sided 90 %


def _days(n, start=dt.date(2026, 1, 5)):
    return [(start + dt.timedelta(days=i)).isoformat() for i in range(n)]


def test_the_report_carries_every_term_and_they_give_its_figure():
    rng = np.random.default_rng(7)
    days = _days(70)
    y = 1000 + rng.normal(0, 50, 70)
    f = mv.fit(days[:56], y[:56])
    r = mv.savings(f, days[56:], y[56:])
    u = r["uncertainty_terms"]
    assert u["source"].startswith("ASHRAE Guideline 14-2014, Annex B")
    by_hand = u["t"] * 1.26 * u["cv"] * u["expected_kwh"] * math.sqrt((u["n"] / u["n_eff"]) * (1 + 2 / u["n"]) / u["m"])
    assert r["uncertainty_kwh"] == pytest.approx(by_hand, rel=1e-3)
    assert u["n_eff"] == pytest.approx(u["n"] * (1 - u["rho"]) / (1 + u["rho"]), abs=0.01)


def test_a_low_balance_point_the_data_supports_is_kept_and_noted():
    """Cooling from 35 °F, flat below it, days from 0 to 80 °F (audit 8 follow-up): the search runs over the
    baseline's own temperatures, so the fit finds 35 °F, outside the typical 45-75 °F; it isn't refused, but
    noted for an engineer. Every balance point tried leaves at least 10 days on each side."""
    n = 84
    days = _days(n)
    temp = 80 * (np.arange(n) % 28) / 27  # 0 to 80 °F, every four weeks
    base = 65.0
    hdd, cdd = np.maximum(base - temp, 0), np.maximum(temp - base, 0)
    y = 1000 + 30 * np.maximum(temp - 35, 0)
    f = mv.fit(days, y, hdd, cdd, base=base)
    b = f["best"]
    assert f["reliable"], f["reason"]
    assert b["balance_points"]["cooling"] == pytest.approx(35, abs=1.5), b["name"]
    assert f["notes"] == [(f"unusually low cooling balance point, {b['balance_points']['cooling']:g}°F: typical of "
                           "buildings with high internal gains or an economizer lockout")]
    for c in f["candidates"]:
        for v in c["balance_points"].values():
            if v is not None and v != base:
                assert ((temp < v).sum() >= 10 and (temp > v).sum() >= 10), c["name"]


def test_the_held_out_error_is_worked_on_blocks_the_fit_never_saw():
    """For the mean-day model, each fifth's prediction is the mean of the other four fifths."""
    days = _days(50)
    y = np.r_[np.full(10, 100.0), np.full(10, 120.0), np.full(10, 90.0), np.full(10, 110.0), np.full(10, 80.0)]
    f = mv.fit(days, y)
    mean_model = next(c for c in f["candidates"] if c["kind"] == "mean")
    errs = []
    for k in range(5):
        others = np.r_[y[:10 * k], y[10 * k + 10:]]
        errs.append(y[10 * k:10 * k + 10] - others.mean())
    rmse = math.sqrt(float((np.concatenate(errs) ** 2).mean()))
    assert mean_model["held_out_cv_pct"] == pytest.approx(100 * rmse / y.mean(), rel=1e-9)
    assert any(c["check"] == "held-out CV(RMSE) %" for c in f["checks"])


def test_the_held_out_error_chooses_the_model():
    """A candidate that fits the baseline days better but predicts unseen days worse isn't chosen."""
    n = 60
    days = _days(n)
    rng = np.random.default_rng(3)
    y = 1000 + rng.normal(0, 40, n)  # no weather and no day type in it: only noise
    temp = 40 + 30 * rng.random(n)
    hdd, cdd = np.maximum(65 - temp, 0), np.maximum(temp - 65, 0)
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    best = f["best"]
    held = [c["held_out_cv_pct"] for c in f["candidates"]  # audit 8: edge and cancelling models rank after
            if not c["sign_problems"] and not c["at_edge"] and not c["collinear"]]
    assert best["held_out_cv_pct"] == pytest.approx(min(held), abs=0.05)


def test_a_sites_own_limits_decide_whether_its_model_is_reliable():
    """#548: the same noisy baseline passes the default 25 % and fails a site's 1 %, and the sentence says so."""
    days = _days(60)
    y = 1000 + np.random.default_rng(3).normal(0, 40, 60)
    f = mv.fit(days, y)
    assert f["reliable"], f["reason"]
    f = mv.fit(days, y, cv_max=1.0)
    assert [c["check"] for c in f["checks"] if c["ok"] is False] == ["CV(RMSE) %", "held-out CV(RMSE) %"]
    rep = mv.savings(f, days[:14], y[:14] * 0.5)
    assert not rep["finding"] and "doesn't pass its checks" in rep["plain"]


def test_nmbe_is_never_minus_zero():
    assert mv._r(-0.00001, 3) == 0.0 and str(mv._r(-0.00001, 3)) == "0.0"


def test_the_baseline_shows_how_its_uncertainty_is_worked_out_in_a_browser(tmp_path):
    """tests/e2e/single_ui_uncertainty.js: a baseline over 40 days of a meter, the report over the past month;
    the page writes out the formula, its source and its terms, and shows each candidate's held-out error. A second
    site has been at weekend level for its last 12 days, its calendar empty: the page asks if it was closed (#468)."""
    import json
    import os
    import subprocess
    import threading
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    oh = pytest.importorskip("openhay")
    pytest.importorskip("pyoxigraph")
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    import synthetic_dataset as dataset

    app = App(tmp_path / "d", graph_in_memory=True)
    recs = [r for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))
            if not str(r.get("id", {}).get("val", "")).endswith(".mtr1.kwh")]
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    closed_site = next(r["dis"] for r in recs if "site" in r and r["id"]["val"] == "s2")
    app.accounts.create_user("admin@example.com", "uncertainty-pass-1", "admin")
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    rng = np.random.default_rng(11)
    start = now - timedelta(days=80)
    daily = {}
    rows, t = [], start
    while t < now:
        d = t.date()
        daily.setdefault(d, 100 + rng.normal(0, 8))
        rows.append(("urn:point:haystack/site/s1.mtr1.kw", round(daily[d] + (15 if d.weekday() < 5 else 0), 2), t, "kW"))
        shut = d.weekday() >= 5 or t > now - timedelta(days=12)
        rows.append(("urn:point:haystack/site/s2.mtr1.kw", round((45 if shut else 100) + rng.normal(0, 2), 2), t, "kW"))
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        history.write_point_values(conn, rows)
    first, last = (now - timedelta(days=75)).date(), (now - timedelta(days=35)).date()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_uncertainty.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "uncertainty-pass-1", "BASELINE": f"{first}..{last}", "CLOSED_SITE": closed_site,
                                                       "LOW_FROM": str((now - timedelta(days=11)).date()), "LOW_TO": str((now - timedelta(days=1)).date()),
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 12, r.stdout
    finally:
        srv.shutdown()
        app.close()


# QA portfolio audit 8: the demo hospital's verdict flipped with where the balance-point search stopped
# (45 °F at the edge against a free fit of 41 °F), and its weekend term cancelled its cooling slope.

def test_a_balance_point_with_too_few_days_beyond_it_makes_the_model_unreliable_and_says_why():
    """Eight bitter days (-20 to 0 °F) and 92 from 30 to 80; cooling from 25 °F. Fewer than 10 days are colder
    than any point the data could place, so the fit sits at the edge of the baseline's temperatures and can't
    be trusted; a straight line misfits the flat cold days."""
    rng = np.random.default_rng(1)
    temp = np.r_[np.linspace(-20, 0, 8), 30 + 50 * rng.random(92)]
    rng.shuffle(temp)
    y = 1000 + 30 * np.maximum(temp - 25, 0) + rng.normal(0, 20, 100)
    f = mv.fit(_days(100), y, np.maximum(65 - temp, 0), np.maximum(temp - 65, 0), base=65.0)
    assert f["best"]["at_edge"] == ["cooling"] and f["reliable"] is False
    edge = next(c for c in f["checks"] if c["check"] == "enough days beyond each balance point")
    assert edge["ok"] is False
    assert f["reason"] == ("only 11 baseline days are colder than the fitted cooling balance point (31.4°F): too few "
                           "to place it; a straight line in temperature (no balance point) predicts unseen days worse, "
                           "10.3 % against 2.7 %")
    assert (temp < 31.4).sum() == 11


def test_an_interior_balance_point_good_enough_is_chosen_over_one_at_the_edge():
    """Cooling from 52 °F with a little noise: the free search sits inside the range and passes; no edge
    candidate is chosen even where one scores within noise of it."""
    n = 84
    rng = np.random.default_rng(5)
    days = _days(n)
    temp = 20 + 60 * (np.arange(n) % 28) / 27
    hdd, cdd = np.maximum(65 - temp, 0), np.maximum(temp - 65, 0)
    y = 1000 + 30 * np.maximum(temp - 52, 0) + rng.normal(0, 10, n)
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    assert not f["best"]["at_edge"] and f["reliable"], f["best"]["name"]
    assert 45 < f["best"]["balance_points"]["cooling"] < 60


def test_terms_that_cancel_are_flagged_and_a_sound_model_chosen():
    """Weekends all between 70 and 72 °F: the weekend offset and the weekend cooling slope can't be told
    apart (one cancels the other), so the weather-by-day-type candidate is flagged; a model without the pair
    that fits as well is chosen."""
    n = 84
    days = _days(n)
    we = np.array([dt.date.fromisoformat(d).weekday() >= 5 for d in days])
    temp = np.where(we, 70 + 2 * (np.arange(n) % 2), 50 + 40 * (np.arange(n) % 7) / 6)
    hdd, cdd = np.maximum(65 - temp, 0), np.maximum(temp - 65, 0)
    y = np.where(we, 600.0, 1000.0) + 20 * cdd + 5 * np.sin(np.arange(n))
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    flagged = [c for c in f["candidates"] if c["collinear"]]
    assert flagged and all(c["kind"] == "weather*daytype" for c in flagged), [(c["kind"], c["collinear"]) for c in flagged]
    assert "weekend and per CDD, weekend extra cancel each other" in flagged[0]["collinear"][0]
    assert not f["best"]["collinear"] and f["reliable"], f["best"]["name"]
    assert next(c for c in f["checks"] if c["check"] == "terms independent")["ok"]


# Audit 8 follow-up: a building that cools (or heats) at every temperature it saw has no balance point at all.
# Energy linear in the outdoor temperature is an ordinary candidate, chosen on held-out error.

def _always(n, lo, hi, slope, seed=11):
    rng = np.random.default_rng(seed)
    temp = lo + (hi - lo) * rng.random(n)
    return temp, np.maximum(65 - temp, 0), np.maximum(temp - 65, 0), rng


def test_a_building_that_cools_at_every_temperature_gets_the_linear_model_and_its_saving_is_recovered():
    """Use 4,000 + 40 kWh per °F from 20 to 85 °F (a hospital's internal gains), ± 80 kWh. A report period of
    42 days in the same weather at 90 % of that: by hand, expected = the planted line, saved 10 % of it."""
    n = 112
    days = _days(n)
    temp, hdd, cdd, rng = _always(n, 20, 85, 40)
    y = 4000 + 40 * temp + rng.normal(0, 80, n)
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    b = f["best"]
    assert b["spec"].get("linear") and f["reliable"], (b["name"], f["reason"])
    assert b["name"].endswith("linear in outdoor temperature: this building cools at every temperature in the baseline")
    assert b["balance_points"] == {}
    assert b["coefficients"]["per degree warmer"] == pytest.approx(40, abs=2)
    m = 42
    rdays = _days(m, dt.date(2026, 5, 1))
    rt, rh, rc, rr = _always(m, 25, 80, 40, seed=12)
    planted = 4000 + 40 * rt
    r = mv.savings(f, rdays, 0.9 * planted + rr.normal(0, 80, m), rh, rc)
    assert r["finding"] and r["verdict"].startswith("Saved"), r["verdict"]
    assert r["savings_pct"] == pytest.approx(10, abs=1)
    assert r["expected_kwh"] == pytest.approx(planted.sum(), rel=0.01)
    assert abs(r["savings_kwh"] - 0.1 * planted.sum()) < r["uncertainty_kwh"]


def test_a_building_with_a_true_balance_point_at_55_keeps_the_change_point_model():
    n = 112
    days = _days(n)
    temp, hdd, cdd, rng = _always(n, 20, 85, 40, seed=13)
    y = 4000 + 60 * np.maximum(temp - 55, 0) + rng.normal(0, 60, n)
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    b = f["best"]
    assert not b["spec"].get("linear") and f["reliable"], b["name"]
    assert b["balance_points"]["cooling"] == pytest.approx(55, abs=3)


def test_a_building_that_heats_at_every_temperature_of_a_short_winter_gets_the_linear_model():
    """Six weeks of winter, 5 to 45 °F, 3,000 kWh less 30 per °F: it heats at every temperature it saw."""
    n = 42
    days = _days(n)
    temp, hdd, cdd, rng = _always(n, 5, 45, -30, seed=14)
    y = 3000 - 30 * temp + rng.normal(0, 40, n)
    f = mv.fit(days, y, hdd, cdd, base=65.0)
    b = f["best"]
    assert f["reliable"], f["reason"]
    if b["spec"].get("linear"):  # a heating line at 65 °F fixed base is the same line: either is right
        assert b["name"].endswith("this building heats at every temperature in the baseline")
        assert b["coefficients"]["per degree warmer"] == pytest.approx(-30, abs=2)
    else:
        assert b["coefficients"]["per HDD"] == pytest.approx(30, abs=2), b["name"]


def test_the_linear_model_still_refuses_weather_it_never_saw():
    n = 112
    days = _days(n)
    temp, hdd, cdd, rng = _always(n, 20, 70, 40)
    f = mv.fit(days, 4000 + 40 * temp + rng.normal(0, 80, n), hdd, cdd, base=65.0)
    assert f["best"]["spec"].get("linear")
    m = 20
    rt = np.linspace(80, 95, m)  # every report day hotter than any baseline day
    r = mv.savings(f, _days(m, dt.date(2026, 7, 1)), 0.9 * (4000 + 40 * rt), np.maximum(65 - rt, 0), np.maximum(rt - 65, 0))
    assert not r["finding"] and "hotter of the 20 report days than any baseline day" in r["verdict"]


# Audit 8 follow-up: when models equally good on unseen baseline days disagree on whether there's a saving,
# none is shown, naming each; when they agree, the others' range is given.

def test_models_equally_good_that_disagree_show_no_saving_and_name_each():
    """Use curved in temperature (1,000 + 0.3 (T - 30)²): change points at different temperatures fit it as
    well as each other; a report of cool days at 97 % of that falls inside one's uncertainty, not another's."""
    rng = np.random.default_rng(2)
    truth = lambda t: 1000 + 0.3 * (t - 30) ** 2
    temp = 30 + 50 * rng.random(84)
    f = mv.fit(_days(84), truth(temp) + rng.normal(0, 50, 84), np.maximum(65 - temp, 0), np.maximum(temp - 65, 0),
               base=65.0)
    rt = np.linspace(32, 48, 28)
    rdays = _days(28, dt.date(2026, 6, 1))
    r = mv.savings(f, rdays, truth(rt) * 0.97, np.maximum(65 - rt, 0), np.maximum(rt - 65, 0))
    assert not r["finding"]
    assert r["verdict"].startswith("No saving shown: models that predict unseen baseline days equally well disagree")
    found = [o["finding"] for o in r["close_models"]] + [abs(r["savings_kwh"]) > r["uncertainty_kwh"]]
    assert True in found and False in found
    for o in r["close_models"]:  # each figure is that model's own expected use less the actual
        c = next(c for c in f["candidates"] if c["name"] == o["model"])
        e = mv.predict(c, rdays, np.maximum(65 - rt, 0), np.maximum(rt - 65, 0)).sum()
        assert o["savings_kwh"] == pytest.approx(e - (truth(rt) * 0.97).sum(), abs=0.1)
        assert f"{o['model']}: saves {o['savings_kwh']:,.0f} kWh ± {o['uncertainty_kwh']:,.0f}" in r["verdict"]


def test_models_equally_good_that_agree_give_the_saving_with_their_range():
    rng = np.random.default_rng(3)
    temp = 40 + 40 * rng.random(90)
    y = 1000 + 20 * np.maximum(temp - 55, 0) + rng.normal(0, 60, 90)
    f = mv.fit(_days(90), y, np.maximum(65 - temp, 0), np.maximum(temp - 65, 0), base=65.0)
    rt = 40 + 12 * rng.random(30)
    ry = (1000 + 20 * np.maximum(rt - 55, 0)) * 0.94 + rng.normal(0, 60, 30)
    r = mv.savings(f, _days(30, dt.date(2026, 6, 1)), ry, np.maximum(65 - rt, 0), np.maximum(rt - 65, 0))
    assert r["finding"] and r["close_models"] and all(o["finding"] for o in r["close_models"])
    lo = min(o["savings_kwh"] for o in r["close_models"])
    hi = max(o["savings_kwh"] for o in r["close_models"])
    assert r["verdict"].startswith(f"Saved {r['savings_kwh']:,.0f} kWh")
    k = len(r["close_models"])
    tail = f"{lo:,.0f}" if f"{lo:,.0f}" == f"{hi:,.0f}" else f"{lo:,.0f} to {hi:,.0f}"
    assert r["verdict"].endswith(f"{k} other model{'s' if k != 1 else ''} as good on unseen days "
                                 f"give{'s' if k == 1 else ''} {tail} kWh saved.")


def test_a_check_with_no_figure_is_not_judged_never_ok():
    """Acceptance run 3 (energy manager): with a short baseline the held-out CV(RMSE) cell was blank and marked
    "ok". A check with no figure is not judged (ok None, with the reason), neither ok nor a failure."""
    days = _days(8)
    f = mv.fit(days, np.linspace(100.0, 108.0, 8))
    held = next(c for c in f["checks"] if c["check"].startswith("held-out"))
    assert held["value"] is None and held["ok"] is None, held
    assert held["not_judged"] == "too few days to hold any out (needs ≥ 10)"
    assert [c["check"] for c in f["checks"] if c["ok"] is False] == ["baseline days"]


def test_a_check_not_judged_says_its_real_cause():
    """Review of 65a6f5f (low): "not judged" always said "too few days", whatever stopped the figure. It says the
    cause: too few days to hold any out, a held-out fold with too few days to fit the model, or a zero mean (a
    CV(RMSE) is relative to the mean)."""
    held = lambda f: next(c for c in f["checks"] if c["check"].startswith("held-out"))
    assert held(mv.fit(_days(8), np.linspace(100.0, 108.0, 8)))["not_judged"] == \
        "too few days to hold any out (needs ≥ 10)"
    zero = held(mv.fit(_days(14), np.zeros(14)))
    assert zero["ok"] is None and zero["not_judged"] == "the baseline's mean use is zero: a CV(RMSE) is relative to it"
    days = _days(10)
    w = mv._weekend(days, None)
    hdd, cdd = np.linspace(0, 20, 10) ** 1.3, np.abs(np.sin(np.arange(10))) * 5
    fam = [{**sp, "closed": True} for sp in next(f for f in mv._specs(["weather*daytype"], True, True, cdd - hdd, None)
                                                 if f[0].get("kind") == "weather*daytype")]
    assert mv._held_out(fam, w, hdd, cdd, np.linspace(100, 120, 10)) == (
        None, None, "a fold has too few days to fit the model (8 days for 7 terms; needs 2 more than the terms)")
