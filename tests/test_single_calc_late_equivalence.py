"""Worked out bit by bit equals worked out at once: a permanent property of the calc engine (reviews of 65a6f5f and
fbe78e4).

The engine recomputes only what a change can move (calc_engine._spans). For a calc whose expression is handed the
readings themselves and pairs each with its neighbour (a register's rise, a diff, a rate, a time-weighted sum), a
day's value depends on readings either side of the day's edge; for one with no interval that stamps a month or a
week at its start, on readings long after the stamp. Shortcuts that forgot either left outputs stale.

The property, over generated cases: whatever order the readings, restatements and deletes arrive in, every output of
EVERY library template (all of calc_library.TEMPLATES, each of which must install on the site below), plus two
mutant templates that pair readings in other ways (numpy slices; a diff of 15-minute buckets), one that takes an
input of kind "all" (every register of the site as a frame), meter_kwh as it was at 47b4063, and month and week
resamples with no interval, equals what a fresh install computes from the final readings in one go, at the same
moment. Over two date sets: five days of June, and Oct 29 to Nov 3 (a month's end, the clocks going back, a week's
start). The cases:
- readings arriving in order, in chunks of random size, each input with a gap over a midnight; two main meters, one
  with a gap of hours over a midnight and a day with one reading (thin data);
- restatements (an existing timestamp given a different value) at a midnight, at midday, and on the first reading
  after a gap (its pair is in the day before);
- a deleted reading at a midnight; the only reading of a day deleted;
- restatements at random times, in one batch.
A future shortcut that brings any of these errors back fails here.
"""

from __future__ import annotations

import ast
import copy
import random
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

from baler.single import calc_engine, calc_library, calcs
from baler.single import history as hist

WHO = "admin@example.com"
Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
DAYS = 5
NOW = D0 + timedelta(days=DAYS, hours=1)  # the last day is complete; the next one barely begun
# the second date set (review 4 of c20b640): Oct 29 to Nov 3, over the month's end (Nov 1, a month stamp), the
# clocks going back (Nov 1, 02:00 EDT -> 01:00 EST: a 25-hour day) and a week's start (Sun Nov 1, 'W' labels)
D0_DST = datetime(2026, 10, 29, tzinfo=Z)
LAG = {"diff", "shift", "pct_change", "rise_days"}
OLD_METER = "meter_kwh_47b4063"  # the expression that booked each rise at the reading that closes it, by resample
# templates added for the property only: other ways to pair readings, which it must run without being told
MUTANTS = {
    "mutant_numpy_rise": {"expr": "v = e.values\n"
                                  "r = pd.Series(np.clip(v[1:] - v[:-1], 0, None), index=e.index[:-1])\n"
                                  "result = r.resample('1D').sum()", "name": "Mutant numpy rise a day"},
    "mutant_bucket_diff": {"name": "Mutant valve change a quarter", "shape": "series", "targets": "ahu and equip",
                           "inputs": {"valve": {"filter": "heat and valve and cmd", "unit": "%"}},
                           "expr": "valve.diff()", "interval": "15min", "fold": "mean", "unit": "%",
                           "precision": 2, "kpi": None, "quality": None, "pick": None},
    # an input of kind "all" (review 4 of c20b640): every register of the site as one frame, summed at each instant
    "mutant_all_meters": {"name": "Mutant all meters a day", "targets": "site", "pick": None,
                          "inputs": {"m": {"all": "elec and energy and sensor", "unit": "kWh"}},
                          "needs": {"m": "energy registers (kWh)"},
                          "expr": "result = m.diff().clip(lower=0).sum(axis=1).resample('1D').sum()"},
}
E = {"e": {"filter": "elec and energy and sensor", "unit": "kWh"}}
# no interval, stamped at the start of a calendar period the change is in (review of fbe78e4, H3)
CUSTOM = {
    "month_no_interval": {"name": "month no interval", "shape": "series", "targets": "elec and meter and equip", "inputs": E,
                              "fold": "expr", "unit": "kWh", "expr": "result = e.diff().clip(lower=0).resample('MS').sum()"},
    "week_no_interval": {"name": "week no interval", "shape": "series", "targets": "elec and meter and equip", "inputs": E,
                             "fold": "expr", "unit": "kWh", "expr": "result = e.diff().clip(lower=0).resample('W', label='left').sum()"},
}


def _pairs_readings(d: dict) -> bool:
    """The expression is handed the readings (fold "expr") and pairs neighbours: a lag on them, rise_days, or the
    Energy program's daily kWh."""
    if d.get("fold") != "expr":
        return False
    if any(isinstance(b, dict) and "energy" in b for b in d["inputs"].values()):
        return True
    for node in ast.walk(ast.parse(d["expr"])):
        f = getattr(node, "func", None)
        name = getattr(f, "attr", None) or getattr(f, "id", None)
        if isinstance(node, ast.Call) and name in LAG:
            return True
    return False


def test_edge_paired_agrees_for_every_template_that_pairs_readings():
    """Coverage no longer depends on this (the property runs every template); the engine's own test of which calcs
    pair readings must agree with it."""
    found = sorted(k for k, t in calc_library.TEMPLATES.items() if t["shape"] != "periods" and _pairs_readings(t))
    assert {"meter_kwh", "eui", "kwh_per_cdd", "starts_a_day", "heat_valve_cycles", "fan_run_hours"} <= set(found), found
    paired = getattr(calc_engine, "edge_paired", lambda d: False)
    for k in found:
        assert paired(calcs.parse(calc_library.definition(k))), k


# ------------------------------------------------------------------ the site and its readings

def _rec(i, **tags):
    def val(v):
        if v is True:
            return {"_kind": "marker"}
        if isinstance(v, str) and v.startswith("@"):
            return {"_kind": "ref", "val": v[1:]}
        return v
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(), **{k: val(v) for k, v in tags.items()}}


# each point: its equip, unit, the kind of values it reads, and its tags
POINTS = {
    "kwh": ("s.m", "kWh", "register", "elec energy sensor"),
    "kw": ("s.m", "kW", "level", "elec power sensor"),
    "kwh2": ("s.m2", "kWh", "register", "elec energy sensor"),
    "fan": ("s.ahu", None, "binary", "discharge air fan run sensor"),
    "valve": ("s.ahu", "%", "percent", "heat valve cmd"),
    "oad": ("s.ahu", "%", "percent", "outside air damper cmd"),
    "mat": ("s.ahu", "°F", "temp", "mixed air temp sensor"),
    "dat": ("s.ahu", "°F", "temp", "discharge air temp sensor"),
    "chrun": ("s.ch", None, "binary", "run sensor"),
    "chwr": ("s.ch", "°F", "temp", "entering chilled water temp sensor"),
    "chws": ("s.ch", "°F", "temp", "leaving chilled water temp sensor"),
    "chwflow": ("s.ch", "gal/min", "level", "chilled water flow sensor"),
    "flow": ("s.vav", "cfm", "level", "discharge air flow sensor"),
    "flowsp": ("s.vav", "cfm", "level", "discharge air flow sp"),
    "zat": ("s.vav", "°F", "temp", "zone air temp sensor"),
    "zsp": ("s.vav", "°F", "temp", "zone air temp sp"),
    "occ": ("s.vav", None, "binary", "occupied sensor"),
}
RECS = [
    _rec("s", site=True, tz="New_York", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
    _rec("s.m", equip=True, meter=True, elec=True, siteRef="@s"),
    _rec("s.m2", equip=True, meter=True, elec=True, siteRef="@s"),  # a second main meter
    _rec("s.ahu", equip=True, ahu=True, siteRef="@s"),
    _rec("s.ch", equip=True, chiller=True, siteRef="@s"),
    _rec("s.vav", equip=True, vav=True, siteRef="@s"),
] + [_rec(f"s.{k}", point=True, his=True, kind="Number", equipRef="@" + eq, siteRef="@s", tz="New_York",
          **({"unit": u} if u else {}), **{t: True for t in tags.split()})
     for k, (eq, u, _kind, tags) in POINTS.items()]
P = {k: f"urn:point:haystack/site/s.{k}" for k in POINTS}
UNIT = {k: v[1] for k, v in POINTS.items()}


def _readings(rng: random.Random) -> dict[str, dict[datetime, float]]:
    """Five days of each input, off the 15-minute grid by a few minutes but for the registers, each with a gap
    of 1 to 5 hours either side of a midnight (the registers', and the second register's gap of over an hour, at
    the same one). The second register is thin: one day holds only its noon reading."""
    out = {}
    grid = [D0 + timedelta(minutes=15 * i) for i in range(DAYS * 96 + 4)]
    for k, (_eq, _u, kind, _t) in POINTS.items():
        # the registers' gaps over one midnight, and the second's thin day, leave days 0 and 3 whole for the
        # Energy calcs, which count whole days only
        gap_day = 2 if POINTS[k][2] == "register" else rng.randint(1, DAYS - 2)
        g0 = D0 + timedelta(days=gap_day, hours=-rng.randint(1, 5))
        g1 = D0 + timedelta(days=gap_day, hours=rng.randint(1, 5))
        off = timedelta(0) if kind == "register" else timedelta(minutes=rng.choice((0, 3, 7, 11)))
        times = [t + off for t in grid if not g0 <= t + off <= g1]
        if k == "kwh2":
            solo = (D0 + timedelta(days=DAYS - 1)).date()
            times = [t for t in times if t.date() != solo or (t.hour == 12 and t.minute < 15)]
        vals, x = {}, {"register": 1000.0, "temp": 60.0, "level": 50.0}.get(kind, 0.0)
        for t in times:
            if kind == "register":
                x += round(rng.uniform(0.5, 3.0), 3)
            elif kind == "percent":
                x = min(100.0, max(0.0, x + rng.choice((-25, -10, 0, 10, 25))))
            elif kind == "binary":
                x = float(rng.random() < (0.7 if x else 0.25))  # runs of on and off
            else:
                x = round(x + rng.uniform(-2, 2), 2)
            vals[t] = x
        out[k] = vals
    return out


def _write(app, k: str, rows: list[tuple[datetime, float]]) -> None:
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(P[k], v, t.astimezone(timezone.utc), UNIT[k]) for t, v in rows])


@pytest.fixture
def mutants(monkeypatch):
    old = copy.deepcopy(calc_library.TEMPLATES["meter_kwh"])
    old.update(name="Meter kWh a day (47b4063)", expr="result = e.diff().clip(lower=0).resample('1D').sum()")
    monkeypatch.setitem(calc_library.TEMPLATES, OLD_METER, old)
    for k, m in MUTANTS.items():
        t = {**copy.deepcopy(calc_library.TEMPLATES["meter_kwh"]), **m}
        monkeypatch.setitem(calc_library.TEMPLATES, k, {x: v for x, v in t.items() if v is not None})


def _app(tmp_path, name: str):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / name, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    ids = {key: calc_library.install(app, key, WHO)["id"] for key in calc_library.TEMPLATES}  # each must install
    for key, c in CUSTOM.items():
        ids[key] = calcs.save(app, c, WHO)["id"]
    return app, ids


def _tick(app, at: datetime) -> None:
    for _ in range(20):
        rs = calc_engine.tick(app, int(at.timestamp() * 1000))
        assert all(r["error"] is None for r in rs), rs
        if not any(r.get("behind") for r in rs):
            return
    raise AssertionError("still behind")


def _outputs(app, ids) -> dict[str, dict[str, dict[int, float]]]:
    got = {}
    for key, cid in ids.items():
        d = calcs.get(app, cid)["definition"]
        got[key] = {}
        for row in calcs.bind(app, d, cid)["bound"]:
            with app.pool.connection() as conn:
                t, v = hist.read_arrays(conn, row["output"])
            got[key][row["target"]] = dict(zip((int(x) for x in t), (float(x) for x in v)))
    return got


def _at_once(tmp_path, name, final) -> dict:
    app, ids = _app(tmp_path, name)
    try:
        for k, vals in final.items():
            _write(app, k, sorted(vals.items()))
        _tick(app, NOW)
        return _outputs(app, ids)
    finally:
        app.close()


def _differences(bit, once) -> list[str]:
    out = []
    for key in sorted(once):
        for target in sorted(set(once[key]) | set(bit.get(key, {}))):
            a, b = bit.get(key, {}).get(target, {}), once[key].get(target, {})
            for t in sorted(set(a) | set(b)):
                x, y = a.get(t), b.get(t)
                if x is None or y is None or abs(x - y) > 1e-9:
                    when = datetime.fromtimestamp(t / 1000, Z).isoformat()
                    out.append(f"{key} {target} {when}: bit by bit {x}, at once {y}")
    return out


def _flip(k: str, v: float, rise: float = 5.0) -> float:
    """A restated value. A register's +5 makes the next interval a fall (its days not whole: rise_days); the
    random case's +0.25 keeps it rising (each step is at least 0.5), so whole days remain to compare."""
    kind = POINTS[k][2]
    return v + rise if kind == "register" else (1.0 - v if kind == "binary" else (
        min(100.0, v + 30.0) if kind == "percent" else v + 3.0))


@pytest.mark.parametrize(("seed", "d0"), [(1, D0), (2, D0), (1, D0_DST)],
                         ids=["seed 1, June", "seed 2, June", "seed 1, the month's end and the clocks going back"])
def test_bit_by_bit_equals_at_once(tmp_path, mutants, monkeypatch, seed, d0):
    monkeypatch.setitem(globals(), "D0", d0)  # every helper reads the module's D0 and NOW
    monkeypatch.setitem(globals(), "NOW", d0 + timedelta(days=DAYS, hours=1))
    rng = random.Random(seed)
    final = _readings(rng)
    app, ids = _app(tmp_path, f"bit{seed}")
    # the floor: every template ran (the library's 13, the mutants and 47b4063's meter), and the custom calcs
    assert len([k for k in ids if k in calc_library.TEMPLATES]) == len(calc_library.TEMPLATES) >= 13 + len(MUTANTS) + 1
    checked, wrong = 0, []
    try:
        t, done = D0, {k: 0 for k in final}
        while t < NOW:  # readings in order, in chunks of 1 to 9 hours, each followed by a pass a few minutes later
            t = min(NOW, t + timedelta(hours=rng.randint(1, 9)))
            for k, vals in final.items():
                rows = [(x, v) for x, v in sorted(vals.items()) if x <= t]
                _write(app, k, rows[done[k]:])
                done[k] = len(rows)
            _tick(app, min(NOW, t + timedelta(minutes=5)))

        def check(case: str):
            nonlocal checked
            once = _at_once(tmp_path, f"once{seed}-{checked}", final)
            empty = [k for k in once if not any(once[k].values())]
            assert not empty, f"nothing computed for {empty}: the property would hold vacuously"
            wrong.extend(f"{case}: {w}" for w in _differences(_outputs(app, ids), once))
            checked += 1

        check("in order")
        for k in ("kwh", "kwh2", "fan", "valve"):  # restatements, one case at a time, each followed by a pass
            times = sorted(final[k])
            mid = next(x for x in times if x.hour == 0 and x.minute < 15 and x.date() > D0.date())
            noon = next(x for x in times if x.hour == 12 and x.date() > D0.date())
            after_gap = next(b for a, b in pairwise(times) if b - a > timedelta(hours=1))
            for case, x in (("midnight", mid), ("midday", noon), ("first reading after a gap", after_gap)):
                final[k][x] = _flip(k, final[k][x])
                _write(app, k, [(x, final[k][x])])
                _tick(app, NOW)
                check(f"{case} ({k}, {x.isoformat()})")
        for k in ("kwh", "fan", "valve"):  # a deleted reading at a midnight
            x = next(t for t in sorted(final[k]) if t.hour == 0 and t.minute < 15 and t.date() > D0.date() + timedelta(days=2))
            del final[k][x]
            with app.pool.connection() as conn:
                assert hist.delete_point_value(conn, P[k], int(x.timestamp() * 1000))
        solo = (D0 + timedelta(days=DAYS - 1)).date()
        [x] = [t for t in final["kwh2"] if t.date() == solo]  # the only reading of a day
        del final["kwh2"][x]
        with app.pool.connection() as conn:
            assert hist.delete_point_value(conn, P["kwh2"], int(x.timestamp() * 1000))
        _tick(app, NOW)
        check("deleted")
        for k in final:  # several restatements at random times, at once
            for x in rng.sample(sorted(final[k]), 3):
                final[k][x] = _flip(k, final[k][x], rise=0.25)
                _write(app, k, [(x, final[k][x])])
        _tick(app, NOW)
        check("random")
    finally:
        app.close()
    assert not wrong, f"{len(wrong)} outputs differ:\n" + "\n".join(wrong[:40])
    assert checked == 1 + 4 * 3 + 1 + 1
