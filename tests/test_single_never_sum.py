"""Sums are default-deny (review of fbe78e4, M3 and M4).

A calc may add its figures up (fold sum, a KPI roll-up sum, or an expression that sums) only when its effective
unit (its own, else its input's) is one that adds: energy, volume, mass, a count, time or money. Any other unit is
refused, and a unit spelling it doesn't know is refused naming the unit. The expression is read with ast, so a sum
in disguise (agg('sum'), np.add.reduce, a comprehension's sum, cumsum, ...) is a sum. A dashboard chart tile goes
through the same check: a level drawn with fold sum is averaged in each interval instead, and the tile says so.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from baler.single import calc_library, calcs

BASE = {"name": "K", "shape": "kpi", "targets": "site", "inputs": {"v": "zone and temp and sensor"}, "expr": "v"}

REFUSED = {  # the review's mutants (mut_sum.py)
    "fold sum, unit %": {"fold": "sum", "unit": "%"},
    "resample.sum, %": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').sum()"},
    ".agg('sum'), %": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').agg('sum')"},
    "comprehension sum, kW": {"fold": "expr", "unit": "kW", "expr": "result = v.resample('1D').apply(lambda w: sum(x for x in w))"},
    "np.add.reduce, °F": {"fold": "expr", "unit": "°F", "expr": "result = v.resample('1D').apply(np.add.reduce)"},
    "cumsum then last, inH₂O": {"fold": "expr", "unit": "inH₂O", "expr": "result = v.cumsum().resample('1D').last()"},
    "fold sum, percent": {"fold": "sum", "unit": "percent"},
    "fold sum, %RH": {"fold": "sum", "unit": "%RH"},
    "fold sum, pct": {"fold": "sum", "unit": "pct"},
    "fold sum, degF": {"fold": "sum", "unit": "degF"},
    "fold sum, ppm": {"fold": "sum", "unit": "ppm"},
    "fold sum, CFM": {"fold": "sum", "unit": "CFM"},
    "fold sum, the input's °F": {"fold": "sum", "inputs": {"v": {"filter": "zone and temp and sensor", "unit": "°F"}}},
    "rollup sum, %": {"fold": "mean", "unit": "%", "kpi": {"rollup": "sum"}},
    "series 1h resample sum, kW": {"shape": "series", "interval": "1h", "fold": "expr", "unit": "kW",
                                       "expr": "result = v.resample('1h').sum()"},
    # and more disguises
    "agg(np.sum)": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').agg(np.sum)"},
    "agg(['sum'])": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').agg(['sum'])"},
    "np.sum": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(np.sum)"},
    "np.nansum": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(np.nansum)"},
    "builtin sum of a list comprehension": {"fold": "expr", "unit": "°F", "expr": "result = v.resample('1D').apply(lambda w: sum([x for x in w]))"},
    "transform('sum')": {"fold": "expr", "unit": "%", "expr": "result = v.groupby(v.index.date).transform('sum')"},
    "pipe(np.sum)": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: w.pipe(np.sum))"},
    "getattr(w, 'sum')": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: getattr(w, 'sum')())"},
    "functools.reduce": {"fold": "expr", "unit": "%", "expr": "import functools, operator\nresult = v.resample('1D').apply(lambda w: functools.reduce(operator.add, w, 0))"},
    "a += loop": {"fold": "expr", "unit": "%", "expr": "def f(w):\n    t = 0\n    for x in w:\n        t += x\n    return t\nresult = v.resample('1D').apply(f)"},
    "a dot product with ones": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.dot(w, np.ones(len(w))))"},
    "@ with ones": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: w.values @ np.ones(len(w)))"},
    "np.add.accumulate": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.add.accumulate(w)[-1])"},
    "trapz": {"fold": "expr", "unit": "kW", "expr": "result = v.resample('1D').apply(np.trapz)"},
    "fold sum, no unit at all": {"fold": "sum"},
    # the second review's (round 3) disguises
    "reshape then sum(axis=1)": {"fold": "expr", "unit": "%", "expr": "result = pd.Series(v.values.reshape(-1, 96).sum(axis=1))"},
    "transpose then sum(axis=1)": {"fold": "expr", "unit": "%", "expr": "result = v.to_frame().T.sum(axis=1)"},
    "np.sum(axis=1)": {"fold": "expr", "unit": "%", "expr": "result = pd.Series(np.sum(v.values.reshape(-1, 96), axis=1))"},
    "np.add.reduceat": {"fold": "expr", "unit": "%", "expr": "result = pd.Series(np.add.reduceat(v.values, [0, 96]))"},
    "np.inner": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.inner(w, np.ones(len(w))))"},
    "np.vdot": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.vdot(w, np.ones(len(w))))"},
    "np.tensordot": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.tensordot(w, np.ones(len(w)), 1))"},
    "np.matmul": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: np.matmul(w, np.ones(len(w))))"},
    "np.convolve": {"fold": "expr", "unit": "%", "expr": "result = pd.Series(np.convolve(v.values, np.ones(96)), index=v.index[:1])"},
    "itertools.accumulate": {"fold": "expr", "unit": "%", "expr": "import itertools\nresult = v.resample('1D').apply(lambda w: list(itertools.accumulate(w))[-1])"},
    "getattr with a built name": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: getattr(w, 'su' + 'm')())"},
    "mean times len": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').apply(lambda w: w.mean() * len(w))"},
    "mean times count": {"fold": "expr", "unit": "%", "expr": "result = v.resample('1D').mean() * v.resample('1D').count()"},
    "an unknown unit spelled energy": {"fold": "sum", "unit": "energy"},
    "an unknown unit spelled time": {"fold": "sum", "unit": "time"},
    # review 4 of c20b640 (M3): a sum in the expression, whatever the fold
    "cumsum under fold mean, °F": {"fold": "mean", "unit": "°F", "expr": "v.cumsum()"},
    "rolling sum under fold mean, °F": {"fold": "mean", "unit": "°F", "expr": "v.rolling(4).sum()"},
    "expanding sum under fold max, °F": {"fold": "max", "unit": "°F", "expr": "v.expanding().sum()"},
    # review 3 of 6a70180: a sum over one instant's points only when they're extensive across points
    "zones' °F at one instant": {"fold": "expr", "unit": "°F", "inputs": {"m": {"all": "zone and temp", "unit": "°F"}},
                                     "expr": "result = m.sum(axis=1)"},
    "zones' % at one instant": {"fold": "expr", "unit": "%", "inputs": {"m": {"all": "zone and humidity", "unit": "%"}},
                                    "expr": "result = m.sum(axis=1)"},
    "an unknown unit at one instant": {"fold": "expr", "unit": "kWh", "inputs": {"m": {"all": "x", "unit": "wibbles"}},
                                           "expr": "result = m.sum(axis=1)"},
    "°F at one instant, the calc in kWh": {"fold": "expr", "unit": "kWh",
                                              "inputs": {"m": {"all": "zone and temp", "unit": "°F"}},
                                              "expr": "result = m.diff().sum(axis='columns')"},
    "a ratio at one instant": {"fold": "expr", "unit": "ppm", "inputs": {"m": {"all": "co2", "unit": "ppm"}},
                                   "expr": "result = m.ffill().sum(axis=1)"},
}

ALLOWED = {
    "fold sum, kWh": {"fold": "sum", "unit": "kWh"},
    "rollup sum, kWh": {"fold": "sum", "unit": "kWh", "kpi": {"rollup": "sum"}},
    "resample sum, kWh": {"fold": "expr", "unit": "kWh", "expr": "result = v.resample('1D').sum()"},
    "fold sum, the input's kWh": {"fold": "sum", "inputs": {"v": {"filter": "elec and energy", "unit": "kWh"}}},
    "fold sum, gal": {"fold": "sum", "unit": "gal"},
    "fold sum, h": {"fold": "sum", "unit": "h"},
    "fold sum, count": {"fold": "sum", "unit": "count"},
    "an input frame's points at one instant": {"fold": "expr", "unit": "kW", "inputs": {"m": {"all": "elec and power", "unit": "kW"}},
                                                    "expr": "result = m.sum(axis=1)"},
    "flows at one instant": {"fold": "expr", "unit": "gal/min", "inputs": {"m": {"all": "water and flow", "unit": "gal/min"}},
                                 "expr": "result = m.sum(axis=1)"},
    "registers' rises at one instant, then over the day": {
        "fold": "expr", "unit": "kWh", "inputs": {"m": {"all": "elec and energy", "unit": "kWh"}},
        "expr": "result = m.diff().clip(lower=0).sum(axis=1).resample('1D').sum()"},
    "fold sum, degree days": {"fold": "sum", "unit": "°daysF"},
    "a rolling mean under fold mean, °F": {"fold": "mean", "unit": "°F", "expr": "v.rolling(4).mean()"},
    "a cumsum of kWh under fold last": {"fold": "last", "unit": "kWh", "expr": "v.cumsum()"},
    "a level averaged, %": {"fold": "mean", "unit": "%"},
    "max of a level, °F": {"fold": "expr", "unit": "°F", "expr": "result = v.resample('1D').max()"},
    "np.maximum.reduce, °F": {"fold": "expr", "unit": "°F", "expr": "result = v.resample('1D').apply(np.maximum.reduce)"},
}


@pytest.mark.parametrize("case", list(REFUSED))
def test_a_sum_of_figures_that_dont_add_is_refused(case):
    with pytest.raises(calcs.CalcError) as got:
        calcs.parse({**BASE, **REFUSED[case]})
    assert "which means nothing" in str(got.value) or "isn't" in str(got.value), str(got.value)


@pytest.mark.parametrize("unit", ["pct", "wibbles"])
def test_a_unit_it_doesnt_know_is_refused_by_name(unit):
    with pytest.raises(calcs.CalcError) as got:
        calcs.parse({**BASE, "fold": "sum", "unit": unit})
    assert repr(unit) in str(got.value), str(got.value)


def test_cfm_in_capitals_is_known_and_refused_as_a_flow():
    """Merge into sn-audit: "CFM" was a unit it didn't know here; sn-audit reads unit names case-folded where that is
    unambiguous (5fd71ab, review L12), so it is cfm, a volumetric flow, and refused for what it is: a flow's figures
    don't add up over time."""
    with pytest.raises(calcs.CalcError) as got:
        calcs.parse({**BASE, "fold": "sum", "unit": "CFM"})
    assert "volumetric flow" in str(got.value) and "which means nothing" in str(got.value), str(got.value)


@pytest.mark.parametrize("case", list(ALLOWED))
def test_figures_that_add_still_sum(case):
    calcs.parse({**BASE, **ALLOWED[case]})


@pytest.mark.parametrize("unit, refused", [(None, True), ("°F", True), ("kW", False)])
def test_points_at_one_instant_are_judged_by_their_own_unit_once_bound(tmp_path, unit, refused):
    """A frame input with no unit declared: its points' unit is known once bound (saving), and no unit there, or one
    that isn't extensive across points, is refused."""
    oh = pytest.importorskip("openhay")
    pytest.importorskip("pyoxigraph")
    from baler.haystack_import import import_records
    from baler.single.app import App

    def rec(i, **tags):
        return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(),
                **{k: ({"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]}
                       if isinstance(v, str) and v.startswith("@") else v) for k, v in tags.items()}}

    app = App(tmp_path / "a", graph_in_memory=True)
    try:
        u = {"unit": unit} if unit else {}
        import_records(app.store, [oh.from_hayson(r) for r in [
            rec("s", site=True, tz="New_York"),
            *[rec(f"s.p{k}", point=True, his=True, kind="Number", elec=True, sensor=True, siteRef="@s",
                  tz="New_York", **u) for k in (1, 2)]]], "site")
        d = {"name": "both", "shape": "series", "targets": "site", "interval": "1h", "fold": "expr",
                 "inputs": {"m": {"all": "elec and sensor"}}, "expr": "result = m.sum(axis=1).resample('1h').mean()"}
        if refused:
            with pytest.raises(calcs.CalcError) as got:
                calcs.save(app, d, "admin@example.com")
            assert "points of m for S at one instant" in str(got.value), str(got.value)
        else:
            calcs.save(app, d, "admin@example.com")
    finally:
        app.close()


def test_every_library_template_still_parses():
    for key in calc_library.TEMPLATES:
        calcs.parse(calc_library.definition(key))


def test_a_chart_tile_averages_a_level_it_would_add_up(tmp_path):
    """The review's chart.py: a % KPI point on a chart tile with fold sum over a week of daily 60 % readings drew
    420; it draws 60 and says why, as the KPI tile does."""
    oh = pytest.importorskip("openhay")
    pytest.importorskip("pyoxigraph")
    from baler.haystack_import import import_records
    from baler.single import dashboards
    from baler.single import history as hist
    from baler.single.app import App

    def rec(i, **tags):
        return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(),
                **{k: ({"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]}
                       if isinstance(v, str) and v.startswith("@") else v) for k, v in tags.items()}}

    app = App(tmp_path / "a", graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in [
            rec("s", site=True, tz="New_York"),
            rec("s.comfort", point=True, his=True, kpi=True, kind="Number", unit="%", siteRef="@s", tz="New_York")]],
            "site")
        z = ZoneInfo("America/New_York")
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [("urn:point:haystack/site/s.comfort", 60.0,
                                            (datetime(2026, 6, 1, tzinfo=z) + timedelta(days=i)).astimezone(timezone.utc),
                                            "%") for i in range(7)])
        rng = "2026-06-01..2026-06-07"
        got = {}
        for tile in ({"type": "chart", "title": "comfort by week", "filter": "kpi and point", "interval": "7D",
                      "fold": "sum"},
                     {"type": "kpi", "title": "comfort tile", "name": "S.COMFORT", "fold": "sum"}):
            v = dashboards.view(app, {"id": 1, "name": "x", "tiles": [dashboards._clean_tile(tile)],
                                      "scope": {"sites": [], "equips": []}, "range": rng}, rng=rng)
            got[tile["type"]] = v["tiles"][0]["data"]
        assert [s["values"] for s in got["chart"]["series"]] == [[60.0]], got["chart"]
        assert "aren't added up" in (got["chart"].get("rollup_note") or ""), got["chart"]
        assert got["kpi"]["total"] == 60.0 and "can't be added up" in got["kpi"]["rollup_note"]
    finally:
        app.close()
