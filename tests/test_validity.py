"""baler.single.validity, on its own (round 5, orchestrator addendum): is a point's reading valid at time T, by its
MEASURED cadence (never a configured poll interval) and, for a change-of-value point, while its equipment reports.
Both directions: a slow point is not suppressed while it is merely slow; a dead one is not judged."""

from __future__ import annotations

import numpy as np

from baler.single import validity as V
from baler.single.validity import BOUND, CEILING_S, FACTOR, FLOOR_S, LEARNING, validity

N_GAPS = 20  # the ruling (round 7): the usual gap is the median of a point's last 20 or so intervals, whatever their age
horizon = getattr(V, "horizon", None)
allowance = getattr(V, "allowance", None)

H = 3600.0
T = 1_000_000_000.0


def _every(step_s, until, span=2 * 86400):
    return list(np.arange(until - span, until + 1, step_s))


def test_an_hourly_point_is_not_suppressed_while_it_is_merely_hourly():
    """A point configured at 15 minutes that really arrives hourly: its gap is the hour it arrives at (nothing here
    reads a configured interval). 30 minutes and 2.5 hours after its last reading it is valid (3 x 1 h); at 3.5
    hours it is not."""
    pt = {"times": _every(H, T)}
    assert validity(pt, T + 0.5 * H) == (True, "")
    assert validity(pt, T + 2.5 * H) == (True, "")
    assert validity(pt, T + 3.5 * H) == (False, "no reading for 3 h")


def test_a_dead_point_is_not_judged():
    """A 5-minute point silent for 3 hours (its allowance is the 2-hour floor), and one silent for 30 hours."""
    pt = {"times": _every(300, T)}
    assert validity(pt, T + 1.9 * H)[0]
    assert validity(pt, T + 3 * H) == (False, "no reading for 2 h")
    assert validity({"times": _every(6 * H, T)}, T + 30 * H)[0] is False  # past the ceiling, whatever its cadence


def test_a_slow_point_is_held_for_its_own_cadence_within_the_ceiling():
    """Its multiple of its gap, up to the 24 h ceiling; but never under 1.5 x its gap, which the ceiling doesn't cap:
    a daily point 26 h after its last reading is still valid (it was not, at c97d690)."""
    six = {"times": _every(6 * H, T)}
    assert validity(six, T + 17 * H)[0] and not validity(six, T + 19 * H)[0]  # 3 x 6 h
    day = {"times": _every(24 * H, T, span=5 * 86400)}
    assert validity(day, T + 23 * H)[0]
    # the ceiling caps floor x factor (24 h), not the bound: a once-a-day point stands 1.5 x its day (orchestrator)
    assert validity(day, T + 26 * H) == (True, "")
    assert validity(day, T + 37 * H) == (False, "no reading for 36 h (held to 1.5 x its usual gap)")
    twelve = {"times": _every(12 * H, T, span=5 * 86400)}
    assert validity(twelve, T + 25 * H) == (False, f"no reading for {CEILING_S / H:g} h")  # 3 x 12 h: the ceiling


def test_one_reading_alone_has_the_floor_then_is_learning_and_no_reading_is_no_reading():
    """One sample: within the floor it stands; past it the cadence is unknown, so not valid and not "gone quiet"
    either: LEARNING (round-5 review, LOW 5; never a configured interval as a stand-in)."""
    assert validity({"times": [T]}, T + FLOOR_S)[0]
    assert validity({"times": [T]}, T + FLOOR_S + 1) == (False, LEARNING)
    # two samples ever, however far apart: its cadence is known (round 7: learning is about samples ever, not a
    # window; it was LEARNING here, "one in its window")
    assert validity({"times": [T - 30 * H, T]}, T + 3 * H) == (True, "")
    assert validity({"times": [T - 30 * H, T]}, T + 46 * H) == (False, "no reading for 45 h (held to 1.5 x its usual gap)")
    assert validity({"times": []}, T) == (False, "no reading")
    assert validity({"times": [T + 10]}, T) == (False, "no reading")  # a reading after T is not one at T


def test_a_change_of_value_point_holds_while_its_equipment_reports():
    """A setpoint trended on change of value, written once 30 hours ago: valid while its equipment's other points
    report (every 5 minutes up to T), not valid once they too have been quiet past their own allowance; with no
    equipment known, the ceiling."""
    cov = {"times": [T - 30 * H], "cov": True}
    assert validity({**cov, "equip_times": _every(300, T)}, T) == (True, "")
    assert validity({**cov, "equip_times": _every(300, T - 3 * H)}, T) == (False, "no reading for 24 h, its equipment quiet")
    assert not validity(cov, T)[0]
    assert validity({"times": [T - 20 * H], "cov": True}, T)[0]


def test_an_array_of_times_answers_as_each_time_alone():
    pt = {"times": _every(H, T), "cov": False}
    at = np.array([T - 10 * H, T + 0.5 * H, T + 2.9 * H, T + 3.1 * H, T + 40 * H])
    ok, why = validity(pt, at)
    assert list(ok) == [validity(pt, float(x))[0] for x in at]
    assert why == [validity(pt, float(x))[1] for x in at]


def test_a_later_verdict_is_asked_of_the_same_measure():
    """silent(240) (a person's stale-sensor rule) asks for a later verdict: a larger floor over the same measured
    gap, never a rhythm of its own. A 15-minute point quiet 3 hours: not valid by default, valid with a 4 h floor,
    not valid past it; `factor` scales the measured gap (a 2-hour point at 7 h: 3 x 2 h no, 4 x 2 h yes)."""
    pt = {"times": _every(900, T)}
    assert not validity(pt, T + 3 * H)[0]
    assert validity(pt, T + 3 * H, floor_s=4 * H) == (True, "")
    assert validity(pt, T + 4.5 * H, floor_s=4 * H) == (False, "no reading for 4 h")
    two = {"times": _every(2 * H, T)}
    assert not validity(two, T + 7 * H)[0] and validity(two, T + 7 * H, factor=4)[0]


def test_the_bound_and_the_source_are_in_the_reason():
    """A setting below 1.5 x the measured gap is held to it, and says so; otherwise the reason names the source."""
    pt = {"times": _every(900, T)}
    assert validity(pt, T + 0.36 * H, factor=1, floor_s=60) == (True, "")  # 21.6 min < 1.5 x 15 min
    assert validity(pt, T + 0.4 * H, factor=1, floor_s=60) == (False, "no reading for 0.4 h (held to 1.5 x its usual gap)")
    assert validity(pt, T + 3 * H, source="site default; change it in Settings") == (
        False, "no reading for 2 h (site default; change it in Settings)")


def test_no_change_reaches_past_its_horizon():
    """Property (round-5 review, MEDIUM 1; round 7): a sample inserted, moved or deleted at t, in random streams
    (cadences 5 minutes to 7 days, each with or without 10% jitter, with outages of up to 10 days, past 60 h), at any
    floor and factor, changes no verdict and no reason from horizon(t) on (the point's N_GAPS + 1-th sample after
    t); and the reach is real: changes move verdicts more than a day after them, so no constant shorter would do."""
    import random

    beyond = 0
    for seed in range(80):
        rng = random.Random(seed)
        t, times = T, []
        while t < T + 6 * 86400 or len(times) < 40:
            cad = rng.choice((300, 900, 3600, 6 * 3600, 86400, 7 * 86400))
            jit = rng.choice((0.0, 0.1))
            for _ in range(rng.randint(2, 30)):
                times.append(t)
                t += cad * (1 + rng.uniform(-jit, jit))
            if rng.random() < 0.4:
                t += rng.choice((3, 10, 30, 61, 100, 240)) * H
        at = np.unique(np.concatenate((np.arange(T, t + 3 * 86400, 600.0) if t - T < 30 * 86400 else
                                       np.linspace(T, t + 3 * 86400, 6000), np.array(times) + 1)))
        fl, fa = rng.choice((FLOOR_S, 1800.0, 30 * H)), rng.choice((3.0, 1.0, 6.0))
        arr = np.array(times)
        nxt = lambda s, n, arr=arr: [float(x) for x in arr[np.searchsorted(arr, s, side="right"):][:n]]
        for _ in range(6):
            x = rng.uniform(T, t)
            near = min(times, key=lambda y: abs(y - x))
            op = rng.choice(("insert", "delete", "move"))
            if op == "insert":
                changed, c = sorted(times + [x]), x
            elif op == "delete":
                changed, c = [y for y in times if y != near], near
            else:
                changed, c = sorted([y for y in times if y != near] + [x]), max(x, near)
            v0, w0 = validity({"times": times}, at, fa, fl)
            v1, w1 = validity({"times": changed}, at, fa, fl)
            h = horizon(c, nxt)
            after = np.where(at >= h)[0]
            assert (v0[after] == v1[after]).all() and [w0[i] for i in after] == [w1[i] for i in after], (seed, op, c)
            beyond += bool(((v0 != v1) & (at > c + 86400)).any())
    assert beyond, "no change moved a verdict more than a day after it"
    assert horizon(T, lambda s, n: []) == np.inf
    assert horizon(T, lambda s, n: [T + k for k in range(1, n)]) == np.inf  # fewer than N_GAPS + 1 after: never
    assert horizon(T, lambda s, n: [T + k for k in range(1, n + 1)]) == T + N_GAPS + 1
    # how long a reading is held (the episodic calcs' extra reach), from its own samples
    assert allowance([T - 86400 * k for k in range(5)], T) == 36 * H and allowance([T], T) == FLOOR_S
    assert allowance([], T) == 0.0


def test_the_gap_is_measured_over_n_gaps():
    assert V.N_GAPS == N_GAPS


def test_learning_is_fewer_than_two_samples_ever_and_the_gap_is_its_last_intervals():
    """Round 7 (H1, H2): a polled point dead for days stays not reporting (it turned LEARNING once its last reading
    was more than a window old, and its fault closed); a daily or weekly point is held 1.5 x its gap (it was LEARNING
    for ever); the gap is the median of its last N_GAPS intervals, however old."""
    fifteen = {"times": [T - 900 * k for k in range(192)]}
    for age in (3 * H, 61 * H, 30 * 86400):
        assert validity(fifteen, T + age) == (False, "no reading for 2 h")
    daily = {"times": [T - k * (86400 + 300) for k in range(10)]}
    assert validity(daily, T + 36 * H)[0] and validity(daily, T + 37 * H) == (
        False, "no reading for 36.1 h (held to 1.5 x its usual gap)")
    weekly = {"times": [T - k * 7 * 86400 for k in range(10)]}
    assert validity(weekly, T + 251 * H)[0] and validity(weekly, T + 253 * H) == (
        False, "no reading for 252 h (held to 1.5 x its usual gap)")
    # the last N_GAPS intervals: an hourly past older than them doesn't count; a 15-minute present does
    mixed = {"times": sorted([T - 900 * k for k in range(N_GAPS + 1)] + [T - 86400 * 3 - H * k for k in range(200)])}
    assert validity(mixed, T + 2.5 * H) == (False, "no reading for 2 h")


# The whole cadence x jitter x count x age space, by construction (orchestrator, round 7): each cell's state from the
# rulings alone. Cheap (pure numpy): every cell, every run.
CADENCES = (30, 60, 300, 900, 3600, 6 * 3600, 86400, 7 * 86400, 30 * 86400)
JITTERS = (0.0, 0.1)
COUNTS = (1, 2, 3, 25)
AGES_X = (0.0, 0.5, 1.4, 1.6, 3.0)  # times the allowance
AGES_ABS = (3 * 86400, 14 * 86400, 60 * 86400)


def stream(cad, jit, n, seed=0, end=T):
    """n sample times every `cad` seconds, each gap moved by up to +-jit of it, the last at `end`."""
    import random

    rng = random.Random(seed * 7919 + n * 31 + int(cad))
    gaps = [cad * (1 + rng.uniform(-jit, jit)) for _ in range(n - 1)]
    return list(end - np.concatenate(([0.0], np.cumsum(gaps[::-1])))[::-1])


def expected_allowance(times, factor=FACTOR, floor_s=FLOOR_S):
    """The rulings, written out: fewer than 2 samples ever, the floor (then LEARNING); else max(the floor-and-factor
    allowance capped at 24 h, 1.5 x the median of the last N_GAPS gaps)."""
    if len(times) < 2:
        return floor_s
    gap = float(np.median(np.diff(np.asarray(times)[-(N_GAPS + 1):])))
    return max(max(floor_s, min(CEILING_S, factor * gap)), BOUND * gap)


def _cells():
    for cad in CADENCES:
        for jit in JITTERS:
            for n in COUNTS:
                yield cad, jit, n


def test_every_cadence_jitter_count_and_age_is_in_the_state_the_rulings_give():
    for cad, jit, n in _cells():
        times = stream(cad, jit, n)
        allow = expected_allowance(times)
        ages = sorted({x * allow for x in AGES_X} | set(AGES_ABS))
        at = np.array([T + a for a in ages])
        ok, why = validity({"times": times}, at)
        for a, v, w in zip(ages, ok, why):
            cell = (cad, jit, n, a / H)
            if a <= allow:
                assert v and w == "", cell
            elif n < 2:
                assert not v and w == LEARNING, cell
            else:
                assert not v and w.startswith("no reading for ") and w != LEARNING, cell
                assert w.startswith(f"no reading for {format(round(allow / H, 1), 'g')} h"), (cell, w)
        # not reporting at every greater age, never LEARNING with 2 or more samples
        late = np.linspace(T + allow * 1.0001, T + 90 * 86400, 50)
        ok, why = validity({"times": times}, late)
        assert not ok.any(), (cad, jit, n)
        assert all((w == LEARNING) == (n < 2) for w in why), (cad, jit, n)


def test_horizon_holds_in_every_cell():
    """In each cell, a sample inserted, moved or deleted anywhere, then the stream carrying on at its cadence: no
    verdict from horizon(t) on moves."""
    import random

    for cad, jit, n in _cells():
        rng = random.Random(int(cad) + n)
        times = stream(cad, jit, n) + stream(cad, jit, 30, seed=1, end=T + 30 * cad)[1:]
        arr = np.array(sorted(times))
        nxt = lambda s, k, arr=arr: [float(x) for x in arr[np.searchsorted(arr, s, side="right"):][:k]]
        allow = expected_allowance(list(arr))
        at = np.unique(np.concatenate((np.linspace(arr[0], arr[-1] + 3 * allow + 60 * 86400, 1500), arr + 1)))
        for _ in range(4):
            x = rng.uniform(arr[0], arr[-1])
            near = float(arr[np.argmin(abs(arr - x))])
            op = rng.choice(("insert", "delete", "move"))
            base = list(arr)
            if op == "insert":
                changed, c = sorted(base + [x]), x
            elif op == "delete":
                changed, c = [y for y in base if y != near], near
            else:
                changed, c = sorted([y for y in base if y != near] + [x]), max(x, near)
            v0, w0 = validity({"times": base}, at)
            v1, w1 = validity({"times": changed}, at)
            after = np.where(at >= horizon(c, nxt))[0]
            assert (v0[after] == v1[after]).all() and [w0[i] for i in after] == [w1[i] for i in after], (cad, jit, n, op)
