"""Whole-building baselines for savings (IPMVP option C): daily kWh against
day type and weather, chosen among candidate models by fit, then judged
before any saving is claimed.

Candidates, each by ordinary least squares on the baseline period's days:

    mean                       a
    day type                   a + w*weekend
    weather                    a + b*HDD + c*CDD
    weather + day type         a + w*weekend + b*HDD + c*CDD
    weather by day type        the same, with its own HDD and CDD slopes on weekends

Each weather candidate comes in two forms: the degree days at their fixed
base (65 °F, 18 °C), and a change-point model (ASHRAE's inverse models, 3P
to 5P) whose heating and cooling balance points are searched over the
baseline's daily mean temperatures. A building that heats with gas shows no
electric heating slope at all, and its chillers stop well below 65 °F. With
the base fixed at 65 °F, the missing cooling on mild days reads as a
negative heating slope. A fitted balance point counts as a parameter.
A third form is energy linear in the outdoor temperature, with no balance
point: a building that cools at every temperature it saw (a hospital, a
lab, a data room: internal gains put its balance point below the coldest
day) or heats at every one. It is named for that and chosen on held-out
error like the others. A change-point model whose balance point sits at the
edge of the data (or whose terms cancel) is chosen over a sound one only
when it predicts unseen days better by more than NEAR; then it is not
reliable, and says how much worse the straight line did.
A term goes in only when the baseline varies in it (both day types seen, or
degree days that are not all one value). Day type is weekday vs weekend,
and the site calendar's days (baler.single.site_calendar, QA portfolio
audit 2): a holiday is a weekend-type day; a closed day (a school's break,
a shutdown) is a day type of its own when the baseline holds at least
MIN_CLOSED of them, and otherwise is left out of the fit and of the report's
comparison, and said so. The chosen model is the
lowest CV(RMSE) among those whose slopes make physical sense: more use on
colder days (HDD) and on hotter days (CDD), never less by more than twice
the slope's standard error. That CV(RMSE)
divides by n - p, so extra terms have to earn their place.

The checks, from ASHRAE Guideline 14 as LBNL's M&V 2.0 guidance applies it
to daily whole-building models: CV(RMSE) under 25 % and NMBE within ±0.5 %.
LBNL also suggests R² above 0.7, but a flat building with little to explain
fits well with a low R², so R² is shown and not gated on. The limits were
taken from that guidance, not from Guideline 14's own text.

Balance points are searched over the baseline's own daily mean temperatures
(QA portfolio audit 8), trimmed so each leaves at least the larger of
SIDE_PCT % and SIDE_DAYS baseline days on each side: what makes a balance
point trustworthy is days on both sides of it, not where it falls on a
thermometer. A fit at that limit has too few days beyond it to place the
change, and is not reliable ("only 11 baseline days are colder than the
fitted cooling balance point"). One outside the typical range (heating 40
to 68 °F, cooling 45 to 75 °F) isn't refused but noted for an engineer: a
cooling balance point of 41 °F is typical of high internal gains or an
economizer low limit. (QA B9 had kept points to that range, which pinned the
demo hospital at 45 °F with a verdict that hung on where the search stopped.)

Models equally good on unseen days (each block's held-out error no worse on
average than its spread across the blocks) that disagree on whether there is
a saving: none is shown, and each is named with its figure. When they agree,
the chosen model's saving is given with the others' range.

Held-out check (QA B9): fitting balance points flatters the in-sample fit.
Each candidate family is also fitted on four fifths of the baseline days
(contiguous blocks, balance points searched again on those days) and
predicts the fifth it didn't see. The held-out CV(RMSE) over the five
blocks chooses the model, and it must pass the same 25 % limit.

Savings uncertainty is ASHRAE Guideline 14-2014's formula for the
uncertainty of savings from a regression baseline (Annex B, after Reddy
and Claridge 2000), written in absolute terms:

    U = t * 1.26 * CV * E * sqrt((n / n') * (1 + 2/n) / m)

  t   Student's t, two-sided 90 %, at n - p degrees of freedom
  CV  the model's CV(RMSE) on the baseline days, as a fraction
  E   the expected (adjusted-baseline) use over the report period, kWh
  n   baseline days;  m  report days;  p  the model's parameters
  n'  n (1 - ρ)/(1 + ρ), the effective count after the residuals' lag-1
      autocorrelation ρ (negative ρ is taken as 0)

With ρ = 0 this is close to the plain 1.645 * RMSE * sqrt(m); a day-to-day
autocorrelation widens it by sqrt((1 + ρ)/(1 - ρ)) (1.53 times at ρ = 0.4),
and 1.26 is Guideline 14's allowance for the model's own error. The terms
are returned (`uncertainty_terms`) so the figure can be checked by hand.
LBNL's tests of this formula on interval data found it understates the
real error of savings (less so for daily data than hourly), so the band
is the least the uncertainty could be. A saving inside ±U is not a finding and is not shown as one, and
neither is one where more than a tenth of the report days are colder or
hotter than any baseline day: the model would be extrapolating.

Two load levels (QA portfolio audit 2): the school's March break, a week at
half its usual weekday use, read as "Saved 4,708 kWh ± 1,465 (41.65 %)":
day type and weather can't explain a closure nobody told the model about.
A run of at least MIN_RUN weekdays (normal working days: not weekend-type,
not closed) each beyond the day's band, together beyond twice it and at
least MIN_LEVEL_PCT from the model's expectation, with
normal days on both sides that aren't, is two load levels. In the baseline
it makes the model unreliable, saying which days; in the report it is
looked for over the report period and the RUN_CONTEXT days either side,
and a run that touches the report period means no saving is shown. A
lasting change (a retrofit's saving) doesn't come back within the window,
so it isn't a run; a closure is, and the answer is to mark it in the site
calendar.

A closure the calendar doesn't record (#468): a winter break that is the whole
report period, or runs up to today, has no normal days after it, so it isn't
such a run, and read "Saved 5,128 kWh". When MIN_RUN working days in a row that
the calendar doesn't mark each used less than halfway between what the model
expects of a weekend day and of a working day, in that day's weather, the page
asks whether the building was closed and claims no saving (_closure). Days an admin
recorded as open and occupied (`opened`, baler.single.occupancy, #608) are not asked
about, and a run of low days that are all recorded so is not a second load level.
"""

from __future__ import annotations

import datetime as _dt
import itertools
import math

import numpy as np

CV_MAX = 25.0      # % CV(RMSE)
NMBE_MAX = 0.5     # % |NMBE|
CONFIDENCE = 90    # % two-sided, for t
MIN_DAYS = 14      # fewer baseline days than this is too little to judge a model on
EXTRAPOLATE_MAX = 0.1  # more report days than this outside the baseline's temperatures: no finding
NEAR = 1.25        # a sound model within this factor of a flagged one's held-out error is chosen over it
COLLINEAR = 0.95   # two coefficients' estimates correlated past this: they cancel, neither reads on its own
FOLDS = 5          # held-out blocks for the model choice
MIN_CLOSED = 3     # closed days in the baseline to model them as a day type; fewer are left out
MIN_RUN = 4        # weekdays in a row far from the model: two load levels
MIN_LEVEL_PCT = 15.0  # ... and at least this far from it on average: a closure, not a cold spell (the demo
                      # school's clean term baseline flagged ten weekdays 5 % up in a February cold snap)
# ponytail: one halfway test. Its ceilings: a real cut deep enough to take working days past halfway to the weekend
# level is asked about too, a closure under MIN_RUN working days isn't seen, and days on which a weekend day would
# use nearly as much as a working day aren't judged. A record that the building was open lifts the first (`opened`)
MIN_WEEKEND_DROP_PCT = 2 * MIN_LEVEL_PCT  # a weekend day at least this far under a working day, for the halfway
                                          # mark to be at least MIN_LEVEL_PCT under it
RUN_CONTEXT = 14   # days either side of the report period looked at for a run
# typical balance points (QA B9), (heating, cooling): °F when the degree days' base is above 40, else °C. Not a
# limit (the search runs over the baseline's own temperatures): one outside them gets a note for an engineer
BALANCE_F = ((40.0, 68.0), (45.0, 75.0))
BALANCE_C = ((4.5, 20.0), (7.0, 24.0))
SIDE_PCT, SIDE_DAYS = 10.0, 10  # a balance point leaves at least the larger of these baseline days on each side
GRID = 25  # balance points tried across that span


def uncertainty(t: float, cv: float, e: float, n: int, rho: float, m: int) -> float:
    """Guideline 14's savings uncertainty (see the module docstring), kWh."""
    rho = min(max(rho, 0.0), 0.95)
    n_eff = n * (1 - rho) / (1 + rho)
    return t * 1.26 * cv * e * math.sqrt((n / n_eff) * (1 + 2 / n) / m)

LINEAR = "per degree warmer"  # the linear model's slope: + cooling, - heating

_NAMES = {"mean": "mean day", "daytype": "day type (weekday, weekend)", "weather": "weather (HDD, CDD)",
          "weather+daytype": "weather and day type", "weather*daytype": "weather by day type"}


def _t(df: int, conf: float = CONFIDENCE) -> float:
    """Student's t, two-sided, by the Cornish-Fisher expansion (within 0.5 % from df 3 up)."""
    z = {80: 1.2816, 90: 1.6449, 95: 1.9600}[int(conf)]
    df = max(df, 3)
    return z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)


def _weekend(days: list[str], cal: dict | None = None) -> np.ndarray:
    """Each day's type, two columns: weekend-type (a weekend, or a calendar holiday) and closed."""
    cal = cal or {}
    kind = [(cal.get(d) or {}).get("kind") for d in days]
    we = [_dt.date.fromisoformat(d).weekday() >= 5 or k == "holiday" for d, k in zip(days, kind)]
    return np.column_stack([np.array(we, dtype=float), np.array([k == "closed" for k in kind], dtype=float)]) \
        if days else np.zeros((0, 2))


def _columns(spec: dict, w, hdd, cdd) -> list[tuple[str, np.ndarray]]:
    """The design matrix's columns for a candidate. spec: kind; heat and cool each
    None (no term), "fixed" (the degree days as given) or a balance point, in
    degrees from the given base, on the day's mean temperature (base + CDD - HDD)."""
    kind = spec["kind"]
    w, closed = w[:, 0], w[:, 1]
    cols = [("intercept", np.ones(len(w)))]
    if kind in ("daytype", "weather+daytype", "weather*daytype"):
        cols.append(("weekend", w))
    if spec.get("closed"):
        cols.append(("closed", closed))
    if kind.startswith("weather"):
        t = cdd - hdd  # the day's mean temperature, less the base (exact for degree days integrated over the day)
        if spec.get("linear"):  # use straight-line in the temperature: no balance point at all
            cols.append((LINEAR, t))
            if kind == "weather*daytype":
                cols.append((f"{LINEAR}, weekend extra", t * w))
            return cols
        for term, which, given in (("HDD", "heat", hdd), ("CDD", "cool", cdd)):
            k = spec.get(which)
            if k is None:
                continue
            x = given if k == "fixed" else (np.maximum(k - t, 0) if which == "heat" else np.maximum(t - k, 0))
            cols.append((f"per {term}", x))
            if kind == "weather*daytype":
                cols.append((f"per {term}, weekend extra", x * w))
    return cols


def _sign_problems(coef: dict, cov: dict) -> list[str]:
    """A slope below zero by more than twice its standard error: noise around zero is not a problem.
    A linear model's slope may have either sign (cooling or heating), but weekends' must not run the other way."""
    out = []
    ex = f"{LINEAR}, weekend extra"
    if ex in coef:
        a, total = coef[LINEAR], coef[LINEAR] + coef[ex]
        var = cov[(LINEAR, LINEAR)] + cov[(ex, ex)] + 2 * cov[(LINEAR, ex)]
        if a * total < 0 and abs(total) > 2 * math.sqrt(max(var, 0)) and \
                abs(a) > 2 * math.sqrt(max(cov[(LINEAR, LINEAR)], 0)):
            out.append("the weekend temperature slope runs the other way from the weekdays'")
    for term, what, day in (("HDD", "heating", "colder"), ("CDD", "cooling", "hotter")):
        wd = coef.get(f"per {term}")
        if wd is None:
            continue
        if wd < -2 * math.sqrt(max(cov[(f"per {term}", f"per {term}")], 0)):
            out.append(f"the {what} slope is negative: less use on {day} days")
        ex = f"per {term}, weekend extra"
        if ex in coef:
            var = cov[(f"per {term}", f"per {term}")] + cov[(ex, ex)] + 2 * cov[(f"per {term}", ex)]
            if wd + coef[ex] < -2 * math.sqrt(max(var, 0)):
                out.append(f"the weekend {what} slope is negative")
    return out


def _ols(spec, w, hdd, cdd, y):
    cols = _columns(spec, w, hdd, cdd)
    X = np.column_stack([c for _, c in cols])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    return cols, X, coef, resid, float((resid ** 2).sum())


def _support(t) -> tuple[float, float] | None:
    """The span a balance point is searched over: the baseline's own daily mean temperatures, trimmed so at
    least the larger of SIDE_PCT % and SIDE_DAYS days lie on each side of it. None with too few days."""
    n = len(t)
    k = max(math.ceil(SIDE_PCT / 100 * n), SIDE_DAYS)
    if n < 2 * k + 2:
        return None
    ts = np.sort(np.asarray(t, dtype=float))
    lo, hi = float(ts[k]), float(ts[n - 1 - k])
    return (lo, hi) if hi > lo else None


def _specs(kinds, use_h, use_c, t, base=None) -> list[list[dict]]:
    """Each kind's candidates: fixed-base degree days, energy linear in the temperature, and change-point
    models with the balance points searched over the baseline's own temperatures (heating, cooling, or both),
    leaving enough days on each side to place them (_support)."""
    out = []
    span = _support(t) if len(t) else None
    grid = np.unique(np.round(np.linspace(span[0], span[1], GRID), 2)) if span else np.array([])
    hgrid = cgrid = grid
    for kind in kinds:
        if not kind.startswith("weather"):
            out.append([{"kind": kind}])
            continue
        out.append([{"kind": kind, "heat": "fixed" if use_h else None, "cool": "fixed" if use_c else None}])
        if len(t) and np.ptp(t) > 0:  # a building that cools (or heats) at every temperature it saw
            out.append([{"kind": kind, "heat": None, "cool": None, "linear": True}])
        if len(grid) > 1:
            if use_h and len(hgrid):
                out.append([{"kind": kind, "heat": float(k), "cool": None} for k in hgrid])
            if use_c and len(cgrid):
                out.append([{"kind": kind, "heat": None, "cool": float(k)} for k in cgrid])
            if use_h and use_c:
                pairs = [{"kind": kind, "heat": float(h), "cool": float(c)} for h in hgrid for c in cgrid if h <= c]
                if pairs:
                    out.append(pairs)
    return out


def _held_out(family, w, hdd, cdd, y) -> tuple:
    """(held-out RMSE, each block's, None): fitted (balance points searched again) on all but one contiguous
    block of days, predicting that block, over FOLDS blocks. (None, None, why) when it can't be worked out."""
    n = len(y)
    if n < 2 * FOLDS:
        return None, None, f"too few days to hold any out (needs ≥ {2 * FOLDS})"
    edges = np.linspace(0, n, FOLDS + 1).astype(int)
    errs = []
    for a, b in itertools.pairwise(edges):
        keep = np.r_[0:a, b:n]
        tr = (w[keep], hdd[keep], cdd[keep], y[keep])
        spec = min(family, key=lambda sp: _ols(sp, *tr)[4])
        _cols, X, coef, _, _ = _ols(spec, *tr)
        if X.shape[0] - X.shape[1] < 2:
            return None, None, (f"a fold has too few days to fit the model ({X.shape[0]} days for "
                                f"{X.shape[1]} terms; needs 2 more than the terms)")
        Xo = np.column_stack([c for _, c in _columns(spec, w[a:b], hdd[a:b], cdd[a:b])])
        errs.append(y[a:b] - Xo @ coef)
    e = np.concatenate(errs)
    return math.sqrt(float((e ** 2).mean())), [math.sqrt(float((x ** 2).mean())) for x in errs], None


def fit(days: list[str], y, hdd=None, cdd=None, base: float | None = None, calendar: dict | None = None,
        cv_max: float = CV_MAX, nmbe_max: float = NMBE_MAX) -> dict:
    """Every candidate on the baseline days; the chosen one first in `candidates`.
    `base` is the degree days' base temperature, only to show balance points in it. `calendar` is the
    site's calendar days, {"YYYY-MM-DD": {"kind": "closed" | "holiday", "label"}}. `cv_max` and `nmbe_max` are
    the site's own limits, when it has set some (energy.limits_for)."""
    y = np.asarray(y, dtype=float)
    weather = hdd is not None and cdd is not None
    hdd = np.asarray(hdd if weather else np.zeros(len(y)), dtype=float)
    cdd = np.asarray(cdd if weather else np.zeros(len(y)), dtype=float)
    w = _weekend(days, calendar)
    left_out = []
    nc = int(w[:, 1].sum()) if len(days) else 0
    if 0 < nc < MIN_CLOSED or (nc and nc == len(days)):  # too few to model: left out, and said so
        keep = w[:, 1] == 0
        left_out = [d for d, k in zip(days, keep) if not k]
        days, y, hdd, cdd, w = [d for d, k in zip(days, keep) if k], y[keep], hdd[keep], cdd[keep], w[keep]
    n = len(y)
    use_closed = bool(n and w[:, 1].any())
    use_h, use_c = weather and hdd.std() > 0, weather and cdd.std() > 0
    t = cdd - hdd
    both_types = 0 < w[:, 0].sum() < n
    kinds = ["mean"] + (["daytype"] if both_types else [])
    if use_h or use_c:
        kinds += ["weather"] + (["weather+daytype", "weather*daytype"] if both_types else [])
    cands = []
    mean = float(y.mean())
    ss_tot = float(((y - mean) ** 2).sum())
    for family in _specs(kinds, use_h, use_c, t if (use_h or use_c) else np.array([]), base):
        if use_closed:
            family = [{**sp, "closed": True} for sp in family]
        spec = min(family, key=lambda sp: _ols(sp, w, hdd, cdd, y)[4])  # the family's best balance points
        held, blocks, held_why = _held_out(family, w, hdd, cdd, y)
        if held is not None and not mean:
            held_why = "the baseline's mean use is zero: a CV(RMSE) is relative to it"
        cols, X, coef, resid, sse = _ols(spec, w, hdd, cdd, y)
        searched = sum(1 for k in ("heat", "cool") if isinstance(spec.get(k), float))
        p = X.shape[1] + searched  # a fitted balance point is a parameter too
        if n - p < 2:
            continue
        sigma2 = sse / (n - p)
        inv = np.linalg.pinv(X.T @ X) * sigma2
        names = [nm for nm, _ in cols]
        cov = {(a, b): float(inv[i, j]) for i, a in enumerate(names) for j, b in enumerate(names)}
        co = {name: float(c) for name, c in zip(names, coef)}
        rho = float(np.corrcoef(resid[:-1], resid[1:])[0, 1]) if n > 3 and resid.std() > 0 else 0.0
        bal = {}
        for which, label in (("heat", "heating"), ("cool", "cooling")):
            k = spec.get(which)
            if isinstance(k, float):
                bal[label] = round((base or 0) + k, 1) if base is not None else round(k, 1)
            elif k == "fixed":
                bal[label] = base
        collinear = _collinear(names, cov)
        name = _NAMES[spec["kind"]]
        if spec.get("linear"):
            name += (", linear in outdoor temperature: this building " + ("cools" if co[LINEAR] >= 0 else "heats") +
                     " at every temperature in the baseline")
            edge = []
        elif bal:
            name += ", " + ("fitted balance points" if searched else "fixed base") + \
                " (" + ", ".join(f"{k} {v:g}{_unit(base)}" for k, v in bal.items() if v is not None) + ")"
            span = _support(t)
            edge = [which for which in ("heat", "cool") if span and isinstance(spec.get(which), float)
                    and min(abs(spec[which] - span[0]), abs(spec[which] - span[1])) < 0.01]
            if edge:  # at the edge of the data: too few days beyond it to place the change
                name += ", at the edge of the baseline's temperatures (too few days beyond it)"
        else:
            edge = []
        cands.append({"kind": spec["kind"], "spec": spec, "name": name, "terms": names, "coefficients": co,
                      "balance_points": bal, "p": p, "r2": 1 - sse / ss_tot if ss_tot > 0 else None,
                      "cv_rmse_pct": 100 * math.sqrt(sigma2) / mean if mean else None,
                      "nmbe_pct": 100 * float(resid.sum()) / ((n - p) * mean) if mean else None,
                      "rmse": math.sqrt(sigma2), "rho": 0.0 if math.isnan(rho) else rho,
                      "held_out_cv_pct": 100 * held / mean if held is not None and mean else None,
                      "held_out_why": held_why,
                      "held_out_blocks_pct": [100 * b / mean for b in blocks] if blocks and mean else None,
                      "sign_problems": _sign_problems(co, cov),
                      "at_edge": [{"heat": "heating", "cool": "cooling"}[e] for e in edge], "collinear": collinear,
                      "beyond": {{"heat": "heating", "cool": "cooling"}[e]: _beyond(spec[e], t) for e in edge}})
    if not cands:
        raise ValueError(f"too few baseline days ({n}) to fit a model")
    big = float("inf")
    # held-out CV(RMSE) to 0.1 % (in-sample where there are too few days to hold any out), then fewer
    # terms: a tie goes to the simpler model
    def score(c):
        v = c["held_out_cv_pct"] if c["held_out_cv_pct"] is not None else c["cv_rmse_pct"]
        return round(v, 1) if v is not None else big
    # QA portfolio audit 8: a balance point pinned at the searched range's edge, or terms that cancel, make a
    # model whose verdict hangs on where the search stopped (the hospital's flipped between 45 °F at the edge
    # and a free 41 °F): a sound model without them is chosen first, when there is one
    # ... when it predicts unseen days nearly as well (within NEAR): a straight line in temperature is always
    # sound, and the demo hospital's predicted them at 11.1 % against the edge model's 6.0 %; choosing it would
    # hide the misfit (it then read as a false "two load levels" in April) rather than say what's wrong
    cands.sort(key=lambda c: (bool(c["sign_problems"]), score(c) >= cv_max, score(c), c["p"]))
    flagged = lambda c: bool(c["at_edge"] or c["collinear"])
    if flagged(cands[0]) and not cands[0]["sign_problems"]:
        sound = next((c for c in cands if not flagged(c) and not c["sign_problems"]
                      and score(c) < cv_max and score(c) <= NEAR * score(cands[0])), None)
        if sound is not None:
            cands.remove(sound)
            cands.insert(0, sound)
    best = cands[0]
    line = next((c for c in cands if c["spec"].get("linear") and not c["sign_problems"]), None)
    checks = [
        {"check": "baseline days", "value": n, "limit": f"≥ {MIN_DAYS}", "ok": n >= MIN_DAYS},
        {"check": "CV(RMSE) %", "value": _r(best["cv_rmse_pct"], 2), "limit": f"< {cv_max:g}",
         "ok": best["cv_rmse_pct"] is not None and best["cv_rmse_pct"] < cv_max},
        # a check with no figure is not judged, never "ok" (acceptance run 3: a blank held-out CV read ok)
        {"check": "held-out CV(RMSE) %", "value": _r(best["held_out_cv_pct"], 2), "limit": f"< {cv_max:g}",
         "ok": None if best["held_out_cv_pct"] is None else best["held_out_cv_pct"] < cv_max,
         **({"not_judged": best.get("held_out_why") or "no held-out figure"}
            if best["held_out_cv_pct"] is None else {})},
        {"check": "NMBE %", "value": _r(best["nmbe_pct"], 3), "limit": f"within ±{nmbe_max:g}",
         "ok": best["nmbe_pct"] is not None and abs(best["nmbe_pct"]) <= nmbe_max},
        {"check": "slopes make sense", "value": "; ".join(best["sign_problems"]) or "yes", "limit": "HDD, CDD ≥ 0",
         "ok": not best["sign_problems"]},
        {"check": "enough days beyond each balance point", "value": _say_edge(best, base, line, score) or "yes",
         "limit": f"not at the edge of the baseline's temperatures (≥ {SIDE_PCT:g} % of days, ≥ {SIDE_DAYS}, each side)",
         "ok": not best["at_edge"]},
        {"check": "terms independent", "value": "; ".join(best["collinear"]) or "yes",
         "limit": f"no two estimates correlated past ±{COLLINEAR:g}", "ok": not best["collinear"]},
    ]
    # QA portfolio audit 2: a closure the model wasn't told of reads as noise it can't fit
    resid = y - predict(best, days, hdd, cdd, calendar)
    # the band from the residuals' median spread: a closure in the baseline inflates its own RMSE and
    # autocorrelation (a week at half use made a ±678 kWh band that the week's -460 sat inside)
    robust = _robust_band(resid, n - best["p"])
    runs = _runs(days, resid, y - resid, robust, (w[:, 0] == 0) & (w[:, 1] == 0))
    checks.append({"check": "one load level", "value": f"{said}, or choose a baseline without them" if (said := _say_runs(runs, calendar)) else "yes",
                   "limit": f"no {MIN_RUN} weekdays in a row far from the model", "ok": not runs})
    failed = [c for c in checks if c["ok"] is False]  # None: not judged, said so beside it, neither ok nor failed
    reason = None
    if failed:
        reason = "; ".join(f"{c['check']} {c['value']} (needs {c['limit']})"
                           if c["check"] not in ("slopes make sense", "one load level", "enough days beyond each balance point",
                                                 "terms independent") else c["value"] for c in failed)
    return {"days": n, "weekend_days": int(w[:, 0].sum()), "closed_days": int(w[:, 1].sum()),
            "closed_days_left_out": left_out, "level_runs": runs, "robust_band": robust,
            "weather": weather, "best": best, "candidates": cands,
            "t_range": (float(t.min()), float(t.max())) if (use_h or use_c) else None,
            "checks": checks, "reliable": not failed, "reason": reason, "notes": _unusual(best, base),
            "close": _close(cands, score, cv_max)}


def _collinear(names: list[str], cov: dict) -> list[str]:
    """Pairs of terms whose estimates are correlated past COLLINEAR: one cancels the other (the weekend
    offset against the weekend cooling slope), so neither can be read, nor trusted outside the baseline."""
    out = []
    terms = [n for n in names if n != "intercept"]
    for i, a in enumerate(terms):
        for b in terms[i + 1:]:
            va, vb = cov[(a, a)], cov[(b, b)]
            if va > 0 and vb > 0:
                rho = cov[(a, b)] / math.sqrt(va * vb)
                if abs(rho) > COLLINEAR:
                    out.append(f"{a} and {b} cancel each other (their estimates correlate {rho:+.2f}): neither can be "
                               "read on its own")
    return out


def _beyond(k: float, t) -> tuple[str, int]:
    """Which side of a balance point at the data's edge is short of days, and how many days it has."""
    t = np.asarray(t, dtype=float)
    below, above = int((t < k - 1e-9).sum()), int((t > k + 1e-9).sum())
    return ("colder", below) if below <= above else ("warmer", above)


def _unit(base) -> str:
    if base is None:  # balance points are then degrees from a base nobody gave
        return "° from the base temperature"
    return "°F" if base > 40 else "°C"


def _say_edge(best: dict, base, line: dict | None = None, score=None) -> str:
    if not best.get("at_edge"):
        return ""
    unit = _unit(base)
    out = []
    for w in best["at_edge"]:
        side, k = best["beyond"][w]
        out.append(f"only {k} baseline days are {side} than the fitted {w} balance point "
                   f"({best['balance_points'][w]:g}{unit}): too few to place it")
    s = "; ".join(out)
    if line is not None and score is not None:
        s += (f"; a straight line in temperature (no balance point) predicts unseen days worse, "
              f"{score(line):.1f} % against {score(best):.1f} %")
    return s


def _unusual(best: dict, base) -> list[str]:
    """A balance point outside the typical range isn't refused (QA portfolio audit 8): an engineer should look."""
    if base is None:
        return []
    (h0, h1), (c0, c1) = BALANCE_F if base > 40 else BALANCE_C
    why = {("cooling", "low"): "typical of buildings with high internal gains or an economizer lockout",
           ("cooling", "high"): "typical of a building that tolerates warm days without cooling, or cools with another fuel",
           ("heating", "low"): "typical of a well-insulated building with high internal gains, or one heated mostly by another fuel",
           ("heating", "high"): "typical of a poorly insulated building or setpoints held high"}
    out = []
    for w, (a, b) in (("heating", (h0, h1)), ("cooling", (c0, c1))):
        v = best["balance_points"].get(w)
        if v is None or v == base:
            continue
        side = "low" if v < a else "high" if v > b else None
        if side:
            out.append(f"unusually {side} {w} balance point, {v:g}{_unit(base)}: {why[(w, side)]}")
    return out


def _close(cands: list[dict], score, cv_max: float = CV_MAX) -> list[int]:
    """Indexes of sound, accurate candidates that predict unseen days as well as the chosen one: their
    held-out error, block by block, is no worse on average than its own spread across the blocks (the
    standard error of the mean difference). At 20 % error a point is noise; at 3 % it isn't."""
    best = cands[0]
    b = best.get("held_out_blocks_pct")
    if not b:
        return []
    out = []
    for i, c in enumerate(cands[1:], 1):
        cb = c.get("held_out_blocks_pct")
        if not cb or c["sign_problems"] or c["at_edge"] or c["collinear"] or score(c) >= cv_max:
            continue
        d = np.asarray(cb) - np.asarray(b)
        if float(d.mean()) <= float(d.std(ddof=1)) / math.sqrt(len(d)):
            out.append(i)
    return out


def _band(best: dict, n: int) -> float:
    """A day's expected use is good to ± this (t, the RMSE, the residuals' autocorrelation)."""
    rho = min(max(best["rho"], 0.0), 0.95)
    return _t(n - best["p"]) * best["rmse"] * math.sqrt((1 + rho) / (1 - rho))


def _robust_band(resid, df: int) -> float:
    """± t times the residuals' spread by their median absolute deviation (1.4826 MAD: sigma for normal
    errors), which a run of a few days can't widen as it widens the RMSE."""
    r = np.asarray(resid, dtype=float)
    return _t(df) * 1.4826 * float(np.median(np.abs(r - np.median(r)))) if len(r) else 0.0


def _runs(days, resid, expected, band: float, normal) -> list[dict]:
    """Runs of at least MIN_RUN normal days each beyond `band` on the same side, together beyond twice it,
    with normal days on both sides that aren't (a level that came back: two load levels)."""
    idx = [i for i in range(len(days)) if normal[i]]
    # a day is far when past the band and past half the level floor: with a tight band, ordinary days a few
    # per cent off chained onto a break until its run reached the window's edge and wasn't one
    far = [abs(resid[i]) > max(band, 0.005 * MIN_LEVEL_PCT * abs(expected[i])) for i in idx]
    out, k = [], 0
    while k < len(idx):
        r = resid[idx[k]]
        if not far[k]:
            k += 1
            continue
        j = k
        while j + 1 < len(idx) and far[j + 1] and np.sign(resid[idx[j + 1]]) == np.sign(r):
            j += 1
        grp = idx[k:j + 1]
        mean = float(np.mean(resid[grp]))
        exp = float(np.mean(expected[grp]))
        big = abs(mean) > 2 * band and (not exp or abs(100 * mean / exp) >= MIN_LEVEL_PCT)
        if len(grp) >= MIN_RUN and big and k > 0 and j < len(idx) - 1:
            out.append({"from": days[grp[0]], "to": days[grp[-1]], "days": len(grp),
                        "difference_kwh_per_day": round(mean, 1),
                        "difference_pct": round(100 * mean / exp, 1) if exp else None})
        k = j + 1
    return out


def _spans(first: str, last: str, calendar: dict | None) -> list[tuple[_dt.date, _dt.date]]:
    """The weekdays from first to last that aren't in the site calendar, as (from, to) spans: one, unless a
    recorded weekday lies between, so no one is asked to mark a day they already marked (#497)."""
    out, joined = [], False
    d, end = _dt.date.fromisoformat(first), _dt.date.fromisoformat(last)
    while d <= end:
        if d.weekday() < 5:
            if d.isoformat() in (calendar or {}):
                joined = False
            else:
                out[len(out) - joined:] = [(out[-1][0] if joined else d, d)]
                joined = True
        d += _dt.timedelta(days=1)
    return out


def _say_spans(spans) -> str:
    year = spans[-1][1].year
    day = lambda d, last=False: f"{d:%-d %b}" + (f" {d.year}" if last or (len(spans) > 1 and d.year != year) else "")
    said = [(f"{day(a)} to " if a != b else "") + day(b, (a, b) == spans[-1]) for a, b in spans]
    return " and ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)


def _say_runs(runs: list[dict], calendar: dict | None = None) -> str:
    """The runs in words. Only days that used less can be a closure to mark in the calendar (#497)."""
    def one(x):
        less = x["difference_kwh_per_day"] < 0
        pct = "far" if x["difference_pct"] is None else f"{abs(x['difference_pct']):g} %"
        return (f"the {x['days']} weekdays {_say_spans(_spans(x['from'], x['to'], calendar))} used {pct} "
                f"{'less' if less else 'more'} than the model expects")

    def several(rs, why):
        top = sorted(rs, key=lambda x: -x["days"] * abs(x["difference_kwh_per_day"]))[:3]
        more = f"; and {len(rs) - 3} more" if len(rs) > 3 else ""
        return ("; ".join(one(x) for x in sorted(top, key=lambda x: x["from"])) + more +
                ", and the days around them didn't: two load levels that day type and weather don't explain" + why)
    less = [x for x in runs if x["difference_kwh_per_day"] < 0]
    up = [x for x in runs if x["difference_kwh_per_day"] >= 0]
    return ". Also ".join(
        ([several(less, " (a break, a shutdown, a holiday?). Mark them in the site calendar as closed or holiday")] if less else []) +
        ([several(up, ". Find out what used more on them")] if up else []))


def _closure(best: dict, days: list[str], actual, expected, hdd, cdd, calendar: dict | None,
             opened: set | None = None) -> tuple[dict, str]:
    """Whether the report's working days look like a closure the site calendar doesn't record (#468): (the
    checks table's row, the evidence in words or ""). `days` are the report's, recorded closed days included."""
    row = {"check": "no sign of an unrecorded closure", "value": "", "ok": None,
           "limit": f"fewer than {MIN_RUN} working days in a row near weekend use (shorter closures aren't looked for)"}
    w = _weekend(days, calendar)
    work = {d: i for i, d in enumerate(days) if not w[i].any()}
    if not work and w[:, 1].any():
        return {**row, "value": "every working day is in the site calendar", "ok": True}, ""
    if len(work) < MIN_RUN:
        return {**row, "not_judged": f"fewer than {MIN_RUN} working days in this period"}, ""
    if "weekend" not in best["terms"]:
        return {**row, "not_judged": "the baseline has no separate weekend level, so a closure can't be told from a "
                                     "saving"}, ""
    weekend = predict(best, days, hdd, cdd, {d: {"kind": "holiday"} for d in days})  # each day, were it a weekend day
    # day by day: with weather, a weekend day can be far under a working day in July and level with it in April
    judged = {i for i in work.values() if expected[i] > 0 and weekend[i] <= (1 - MIN_WEEKEND_DROP_PCT / 100) * expected[i]}
    if len(judged) < MIN_RUN:
        return {**row, "not_judged": f"fewer than {MIN_RUN} working days on which a weekend day would use at least "
                                     f"{MIN_WEEKEND_DROP_PCT:g} % less, so a closure can't be told from a saving"}, ""
    # skipped: working days in a row that say nothing, with no data or low on a day too mild to judge, counted
    # together. One neither counts nor ends the run; two end it, or stoppages weeks apart would join up
    longest, run, skipped, confirmed = [], [], 0, 0
    low, mild, unsure = [], 0, False  # low days in a row, judged or not; all the low mild ones; 4 in a row with one
    d, last = (_dt.date.fromisoformat(x) for x in (days[0], days[-1]))
    while d <= last:
        i = work.get(d.isoformat())
        if i is None:  # a weekend, a holiday or a recorded closure doesn't end a run
            skipped += not _weekend([d.isoformat()], calendar).any()
        elif (busy := actual[i] >= (expected[i] + weekend[i]) / 2) or d.isoformat() in (opened or ()):
            confirmed += not busy
            run, skipped, low = [], 0, []
        else:
            low = [*low, i]
            if i in judged:
                run, skipped = [*run, i], 0
                longest = max(longest, run, key=len)
            else:
                mild, skipped = mild + 1, skipped + 1
            unsure = unsure or (len(low) >= MIN_RUN and not judged.issuperset(low))
        if skipped > 1:
            run = []
        d += _dt.timedelta(days=1)
    row["value"] = "none"
    if longest:
        d0, d1 = (f"{_dt.date.fromisoformat(days[i]):%-d %b %Y}" for i in (longest[0], longest[-1]))
        row["value"] = f"{len(longest)} ({d0} to {d1})" if len(longest) > 1 else f"1 ({d0})"
        when = f"working days between {d0} and {d1}"
        spans = _spans(days[longest[0]], days[longest[-1]], calendar)
        if len(spans) > 1:  # recorded days between them aren't asked for again
            row["value"], when = f"{len(longest)} ({_say_spans(spans)})", f"working days ({_say_spans(spans)})"
    if mild:
        row["value"] += (f"; {mild} low day{'s' if mild != 1 else ''} couldn't be judged because a weekend day would use "
                         "nearly as much")
    if confirmed:
        row["value"] += f"; {confirmed} low day{'s' if confirmed != 1 else ''} on which the building was confirmed open"
    if len(longest) < MIN_RUN:
        if unsure:
            return {**row, "not_judged": f"{MIN_RUN} or more low days in a row, some of them too mild to judge, so a "
                                         "closure can't be told from a saving"}, ""
        return {**row, "ok": True}, ""
    e, q, a = (float(np.mean(x[longest])) for x in (expected, weekend, actual))
    return {**row, "ok": False}, (
        f"{len(longest)} {when} were each closer to a weekend day's use than a working "
        f"day's (on average {a:,.0f} kWh a day, where the baseline expects {e:,.0f} on a working day and {q:,.0f} on a "
        "weekend day)")


def predict(model: dict, days: list[str], hdd=None, cdd=None, calendar: dict | None = None) -> np.ndarray:
    w = _weekend(days, calendar)
    n = len(days)
    hdd = np.asarray(hdd if hdd is not None else np.zeros(n), dtype=float)
    cdd = np.asarray(cdd if cdd is not None else np.zeros(n), dtype=float)
    co = model["coefficients"]
    return sum(co[name] * x for name, x in _columns(model["spec"], w, hdd, cdd))


def savings(f: dict, days: list[str], actual, hdd=None, cdd=None, calendar: dict | None = None,
            context: dict | None = None, opened: set | None = None) -> dict:
    """Expected use from the chosen model over the report days, the saving, its
    uncertainty, and whether it is a finding. `context` is the same for the days around the report
    period ({days, actual, hdd, cdd}, the report days among them), looked at for two load levels. `opened`: the
    days an admin confirmed the building was open (YYYY-MM-DD)."""
    best = f["best"]
    if any(t.startswith("per ") for t in best["terms"]) and hdd is None:
        raise ValueError("the report period has no weather for this site")
    actual = np.asarray(actual, dtype=float)
    closure_row, closure = _closure(best, days, actual, predict(best, days, hdd, cdd, calendar), hdd, cdd, calendar, opened)
    left_out = []
    if "closed" not in best["terms"]:  # closed days the model never saw: not compared, and said so
        closed = _weekend(days, calendar)[:, 1].astype(bool) if days else np.zeros(0, bool)
        if closed.any():
            left_out = [d for d, c in zip(days, closed) if c]
            keep = ~closed
            days, actual = [d for d, k in zip(days, keep) if k], actual[keep]
            hdd = None if hdd is None else np.asarray(hdd, dtype=float)[keep]
            cdd = None if cdd is None else np.asarray(cdd, dtype=float)[keep]
    expected = predict(best, days, hdd, cdd, calendar)
    m, n = len(days), f["days"]
    e_tot, a_tot = float(expected.sum()), float(actual.sum())
    saved = e_tot - a_tot
    rho = min(max(best["rho"], 0.0), 0.95)  # negative autocorrelation: no credit taken for it
    n_eff = n * (1 - rho) / (1 + rho)
    t = _t(n - best["p"])
    cv = (best["cv_rmse_pct"] or 0) / 100
    u = uncertainty(t, cv, e_tot, n, rho, m) if m else None
    terms = {"formula": "U = t × 1.26 × CV × E × √((n/n′) × (1 + 2/n) / m), n′ = n(1 − ρ)/(1 + ρ)",
             "source": "ASHRAE Guideline 14-2014, Annex B (savings uncertainty, after Reddy and Claridge 2000)",
             "t": round(t, 4), "confidence_pct": CONFIDENCE, "df": n - best["p"], "cv": round(cv, 6),
             "expected_kwh": round(e_tot, 1), "n": n, "rho": round(rho, 4), "n_eff": round(n_eff, 2), "m": m,
             "autocorrelation_factor": round(math.sqrt(n / n_eff), 4),
             "plain_kwh": _r(_t(n - best["p"]) * best["rmse"] * math.sqrt(m), 1) if m else None}
    band = t * best["rmse"] * math.sqrt(n / n_eff)  # a day's expected use, ± this
    # the model holds only over the weather it was fitted on: past that it extrapolates (IPMVP)
    outside = 0
    if f.get("t_range") and hdd is not None and any(x.startswith("per ") for x in best["terms"]):
        tr = np.asarray(cdd, dtype=float) - np.asarray(hdd, dtype=float)
        lo, hi = f["t_range"]
        colder, hotter = int((tr < lo - 1).sum()), int((tr > hi + 1).sum())
        outside = colder + hotter
    extrapolating = m > 0 and outside > EXTRAPOLATE_MAX * m
    runs = []
    if context is not None and len(context["days"]):
        cd = list(context["days"])
        ca = np.asarray(context["actual"], dtype=float)
        ch = None if context.get("hdd") is None else np.asarray(context["hdd"], dtype=float)
        cc = None if context.get("cdd") is None else np.asarray(context["cdd"], dtype=float)
        ce = predict(best, cd, ch, cc, calendar)
        wt = _weekend(cd, calendar)
        rep = set(days)
        # the narrower of the model's band and the baseline's median spread: two unmarked New Year weekdays
        # in the demo school's baseline widened its band past the March break's 42 %
        band = min(_band(best, n), f.get("robust_band") or float("inf"))
        normal = (wt[:, 0] == 0) & (wt[:, 1] == 0)
        runs = []
        for x in _runs(cd, ca - ce, ce, band, normal):
            i, j = cd.index(x["from"]), cd.index(x["to"]) + 1
            known = x["difference_kwh_per_day"] < 0 and all(d in (opened or ()) for d, w in zip(cd[i:j], normal[i:j]) if w)
            if any(d in rep for d in cd[i:j]) and not known:  # low, and confirmed open: a cut, not a closure (#608)
                runs.append(x)
    if closure and saved <= 0:  # no saving in question: the row must not contradict "used more"
        closure_row = {**closure_row, "ok": None, "not_judged": "these days were near weekend use, but the period as a "
                                                               "whole didn't use less than the baseline expects"}
    closure = closure if u is not None and saved > u else ""
    finding = bool(f["reliable"] and u is not None and abs(saved) > u and not extrapolating and not runs and not closure)
    # models as good on unseen days as the chosen one (QA: the school's Jan-Sep verdict hung on choosing between
    # five within a point): each one's saving against its own uncertainty
    others = []
    if f["reliable"] and m and not runs and not extrapolating and not closure:
        for i in f.get("close") or []:
            c = f["candidates"][i]
            ec = float(predict(c, days, hdd, cdd, calendar).sum())
            uc = uncertainty(_t(n - c["p"]), (c["cv_rmse_pct"] or 0) / 100, ec, n, c["rho"], m)
            others.append({"model": c["name"], "savings_kwh": round(ec - a_tot, 1), "uncertainty_kwh": round(uc, 1),
                           "finding": abs(ec - a_tot) > uc})
    side = lambda s, fnd: (s > 0) - (s < 0) if fnd else 0
    disagree = any(side(o["savings_kwh"], o["finding"]) != side(saved, finding) for o in others)
    if disagree:
        finding = False
    if not f["reliable"]:
        verdict = f"Not reliable enough to report savings: {f['reason']}."
    elif not m and not left_out:  # #631: no whole day of readings at all is not a closure
        verdict = ("No saving shown: the report period has no whole day of meter readings. Choose another report "
                   "period, or check the meter.")
    elif not m:
        verdict = ("No saving shown: every report day is a closed day in the site calendar, and the baseline has "
                   "none to compare them with. Choose a baseline that holds closed days too, or another report period.")
    elif runs:
        verdict = (f"No saving shown: {_say_runs(runs, calendar)}, or choose a report period without them.")
    elif extrapolating:
        what = " and ".join(x for x in (f"{colder} colder" if colder else "", f"{hotter} hotter" if hotter else "") if x)
        verdict = (f"No saving shown: {what} of the {m} report days than any baseline day; "
                   f"the model would be extrapolating. Use a baseline that covers this weather.")
    elif closure:
        verdict = (f"No saving shown: was this building closed? It used {saved:,.0f} kWh less than the baseline expects, "
                   f"but this looks like a closure that isn't in the site calendar: {closure}. If it was closed, have "
                   "an admin add the closure to the site calendar, then compare again. If it was open, find out what "
                   "changed before calling this a saving, and have an admin record on this page that it was open.")
    elif disagree:
        def say(name, s, uu):
            return f"{name}: {'saves' if s >= 0 else 'uses'} {abs(s):,.0f} kWh{'' if s >= 0 else ' more'} ± {uu:,.0f}"
        verdict = ("No saving shown: models that predict unseen baseline days equally well disagree on it. " +
                   "; ".join([say(best["name"], saved, u)] + [say(o["model"], o["savings_kwh"], o["uncertainty_kwh"])
                                                             for o in others]) + ".")
    elif not finding:
        verdict = (f"No saving shown: {abs(saved):,.0f} kWh is inside the ±{u:,.0f} kWh uncertainty "
                   f"({CONFIDENCE} % confidence).")
    elif saved > 0:
        verdict = f"Saved {saved:,.0f} kWh ± {u:,.0f} kWh ({CONFIDENCE} % confidence) against the baseline."
    else:  # QA: "Used 838 kWh ± 715 against the baseline" didn't say which way
        verdict = (f"Used {-saved:,.0f} kWh more than the baseline expects, ± {u:,.0f} kWh "
                   f"({CONFIDENCE} % confidence).")
    if finding and others:
        v = sorted(abs(o["savings_kwh"]) for o in others)
        lo, hi = f"{v[0]:,.0f}", f"{v[-1]:,.0f}"
        verdict += (f" {len(others)} other model{'s' if len(others) != 1 else ''} as good on unseen days give"
                    f"{'s' if len(others) == 1 else ''} " + (lo if lo == hi else f"{lo} to {hi}") +
                    (" kWh saved." if saved > 0 else " kWh more."))
    # the result in one sentence, for a reader who isn't an engineer (#548)
    if finding:
        pct = 100 * abs(saved) / e_tot if e_tot else 0
        plain = (f"The building used {'less than 1' if pct < 1 else f'about {pct:,.0f}'} % {'less' if saved > 0 else 'more'} "
                 "energy than the baseline says it would have, a gap larger than this method's margin of error.")
    else:
        plain = "This comparison can't tell whether the building used more or less energy than it would have" + (
            ": the baseline doesn't pass its checks." if not f["reliable"] else
            ": the difference is within this method's margin of error." if u is not None and abs(saved) <= u else ".")
    return {"days": m, "plain": plain, "actual_kwh": round(a_tot, 1), "close_models": others, "expected_kwh": round(e_tot, 1),
            "savings_kwh": round(saved, 1), "savings_pct": round(100 * saved / e_tot, 2) if e_tot else None,
            "uncertainty_kwh": _r(u, 1), "uncertainty_pct": round(100 * u / e_tot, 2) if u is not None and e_tot else None,
            "uncertainty_terms": terms,
            "confidence_pct": CONFIDENCE, "finding": finding, "verdict": verdict, "days_outside_baseline_weather": outside,
            "level_runs": runs, "closed_days_left_out": left_out, "checks": [closure_row],
            "daily": [{"day": d, "actual": round(float(a), 1), "expected": round(float(e), 1),
                       "low": round(float(e) - band, 1), "high": round(float(e) + band, 1)}
                      for d, a, e in zip(days, actual, expected)]}


def _r(v, nd):
    if v is None:
        return None
    v = round(float(v), nd)
    return 0.0 if v == 0 else v  # never "-0.0" (QA B10)
