"""Is a point's reading valid at time T: the one definition (rule-engine audit, round 5).

Everything that asks whether a point's latest reading still stands for "now" (or for any moment T) asks this
module: the rule engine, for every input and gate a rule reads and for its target (alarms.FRAME_HELPERS, `_input`,
live and in replay), and the point status ("not reporting"), so the engine's "not judged: stale" and the UI's
"not reporting" never disagree about one point at one instant. It knows nothing of the rule engine.

Contract
--------
    validity(point, at, factor=FACTOR, floor_s=FLOOR_S, source=None) -> (valid, why)
    horizon(t, after) -> from when a change to a point's samples at or before t moves no verdict
    allowance(times, at, factor, floor_s) -> how long a polled point's reading at `at` is held

`point` is a mapping:
    times        the point's stored sample times, epoch seconds (any order; duplicates are one sample). Samples
                 after `at` are ignored. Enough history is its last N_GAPS + 1 samples at or before the earliest
                 `at`, and every sample after (the store reads them by an index seek, however old).
    cov          True for a point trended on change of value (hisMode or hisInterpolate "cov", or a cov marker):
                 a steady value stores nothing.
    equip_times  (optional) the sample times of the other points of its equipment, for a change-of-value point.
`at` is epoch seconds, or an array of them (then `valid` is a bool array and `why` a list of str).

The rule:
    - No sample at or before T: not valid, why "no reading".
    - A polled point: its usual gap is MEASURED from its stored samples, never taken from a configured poll
      interval (configured intervals lie: a point set to 15 minutes that arrives hourly has an hourly gap): the
      median of its last N_GAPS intervals up to L, L its last sample at or before T, however old they are. Its reading is
      valid while T - L <= factor x that gap, held within [floor_s, CEILING_S], and never below BOUND x the gap
      (that wins over the ceiling: a once-a-day meter stands 36 h; no setting makes a point stale between its
      normal readings). Below the floor a reading is
      valid whatever its gap. Past the floor with fewer than 2 samples ever, up to T (its cadence unknown): not
      valid, why LEARNING ("learning its reporting rate"): neither judged nor "not reporting", never a stand-in
      from a configured interval. factor and floor_s are settings (FACTOR, FLOOR_S: our defaults, not from a
      standard): a site's `validity` setting, a rule's parameters, silent(minutes); the gap is always measured.
    - A change-of-value point: valid while T - L <= CEILING_S, and beyond that while its equipment reports: the
      equipment's other points, taken as one stream, have a reading valid at T by the polled rule above. With no
      equipment, CEILING_S.
    why is "" where valid, else "no reading", LEARNING, or "no reading for <allowance> h (<source>)" (with
    "(held to 1.5 x its usual gap)" where the bound decided it; a change-of-value point adds ", its equipment
    quiet").

Pure numpy, no I/O: the caller reads the samples.
"""

from __future__ import annotations

import numpy as np

FLOOR_S = 2 * 3600.0  # default floor: a reading is held at least this long (a site's `validity` setting moves it)
FACTOR = 3.0  # default: a polled reading holds for this many of its usual gaps (a site's `validity` setting)
# FLOOR_S and FACTOR are our defaults, not from a standard: the site setting `validity` (floor_minutes, factor) and
# a rule's parameters (validity_floor_minutes, validity_factor; silent(minutes)) change them. The two below are
# fixed, documented module constants:
CEILING_S = 24 * 3600.0  # the most floor x factor holds a polled reading, however slow its cadence; a COV reading's own
N_GAPS = 20  # the usual gap is the median of a point's last this many intervals, whatever their age (round 7: a 24 h
# window made a point dead 60 h, or one reporting daily or slower, "learning" for ever)
BOUND = 1.5  # the allowance is never below this many of the measured gap (above the ceiling too: a daily meter
# stands 36 h, a weekly one 252 h): no setting and no ceiling makes a point stale between its normal readings
LEARNING = "learning its reporting rate"  # fewer than 2 samples ever: its cadence is unknown


def _h(s: float) -> str:
    return format(round(s / 3600.0, 1), "g")


def cov_allowance(floor_s: float = FLOOR_S) -> float:
    """How long a change-of-value reading stands on its own (then while its equipment reports)."""
    return max(float(floor_s), CEILING_S)


def horizon(t: float, after) -> float:
    """From when a change to a point's samples at or before `t` (an insert, a correction or a delete) moves no verdict
    and no reason of this module: the point's (N_GAPS + 1)-th sample after t, or never (inf). `after(s, n)`: the times
    of its first n samples after s (fewer: all it has). A moment's verdict depends on its last sample L and the
    N_GAPS + 1 samples ending at L (their count too, for LEARNING); once N_GAPS + 1 samples lie in (t, L], none of
    them is t's and none moves with it. Before that, the verdict it moves (and the allowance its reason names) lasts
    until the point's next sample, so the reach is a sample, not a constant."""
    got = list(after(float(t), N_GAPS + 1))
    return np.inf if len(got) < N_GAPS + 1 else float(got[-1])


def allowance_range(floor_s: float = FLOOR_S, factor: float = FACTOR) -> str:
    """The rule in words, from the constants (no number written anywhere else): how long a polled point's reading
    stands. Every text that states it (the stale-sensor rule, the packs' and the site setting's docs, silent())
    is made from this."""
    return (f"{factor:g} times its usual gap (the median of its last {N_GAPS} intervals between readings), held "
            f"between {_h(floor_s)} and {_h(CEILING_S)} hours, and never under {BOUND:g} times that gap, even past "
            f"{_h(CEILING_S)} hours; a change-of-value point {_h(CEILING_S)} hours, then while its equipment reports")


def _allow(seg: np.ndarray, factor: float, floor_s: float) -> tuple[float, bool]:
    """(allowance s, the bound decided it) from a point's last samples `seg` (at least 2, ending at its last)."""
    gap = float(np.median(np.diff(seg)))
    a = max(floor_s, min(CEILING_S, factor * gap))  # the ceiling caps floor x factor, not the bound
    return max(a, BOUND * gap), BOUND * gap > a


def held_until(times, factor: float = FACTOR, floor_s: float = FLOOR_S, cov: bool = False) -> np.ndarray:
    """Until when each of a point's readings stands on its own, by the rule above (validity() at each moment, as
    intervals): for sorted sample times, each time plus its allowance (a polled point's from the median of its last
    N_GAPS intervals ending there, the floor while it has fewer than 2 samples; a change-of-value point's
    cov_allowance, after which it stands only while its equipment reports: the caller asks that of its equipment).
    The caller ends each at the next reading too. (#476: a cost priced from a reading uses it no longer than the
    "not reporting" rule calls it valid.)"""
    t = np.asarray(times, float)
    if cov or not len(t):
        return t + cov_allowance(floor_s)
    gaps = np.diff(t)
    out = np.full(len(t), float(floor_s))
    if len(gaps):
        # the median of the gaps ending at sample k + 1, at most N_GAPS of them (fewer at the start: NaN-padded)
        pad = np.concatenate([np.full(N_GAPS - 1, np.nan), gaps])
        s = np.sort(np.lib.stride_tricks.sliding_window_view(pad, N_GAPS), axis=1)  # NaN sorts last
        c = np.minimum(np.arange(1, len(gaps) + 1), N_GAPS)[:, None]  # how many gaps each window has
        med = (np.take_along_axis(s, (c - 1) // 2, 1) + np.take_along_axis(s, c // 2, 1))[:, 0] / 2
        a = np.maximum(floor_s, np.minimum(CEILING_S, factor * med))
        out[1:] = np.maximum(a, BOUND * med)
    return t + out


def allowance(times, at: float, factor: float = FACTOR, floor_s: float = FLOOR_S) -> float:
    """How long (s) a polled point's reading at `at` is held from its last sample, by its samples `times`: its
    allowance, or the floor while its cadence is unknown; 0 with no sample yet."""
    times = np.unique(np.asarray(list(times), float))
    k = int(np.searchsorted(times, float(at), side="right")) - 1
    if k < 0:
        return 0.0
    seg = times[max(0, k - N_GAPS):k + 1]
    return float(floor_s) if len(seg) < 2 else _allow(seg, factor, floor_s)[0]


def _polled(times: np.ndarray, at: np.ndarray, factor: float = FACTOR, floor_s: float = FLOOR_S):
    """(valid, allowance s (NaN: no reading or learning), has a reading, learning, bound applied) for a polled
    stream at each of `at`."""
    k = np.searchsorted(times, at, side="right") - 1
    has = k >= 0
    last = np.where(has, times[np.maximum(k, 0)], np.nan) if len(times) else np.full(len(at), np.nan)
    age = at - last
    allow = np.where(has, floor_s, np.nan)
    learn = np.zeros(len(at), bool)
    bound = np.zeros(len(at), bool)
    # the gap only matters where the age is past the floor
    need = has & (age > floor_s)
    for j in np.unique(k[need]):
        seg = times[max(0, j - N_GAPS):j + 1]
        here = need & (k == j)
        if len(seg) < 2:  # one sample ever: its cadence is unknown, so it is neither valid nor gone quiet
            learn[here] = True
            allow[here] = np.nan
            continue
        allow[here], bound[here] = _allow(seg, factor, floor_s)
    return has & ~learn & (age <= np.where(np.isnan(allow), -np.inf, allow)), allow, has, learn, bound


def validity(point, at, factor: float = FACTOR, floor_s: float = FLOOR_S, source: str | None = None):
    """(valid, why) of `point`'s reading at `at` (epoch seconds, or an array of them): see the module docstring.
    `source` names where factor and floor_s came from, for the reason ("site default; change it in Settings")."""
    scalar = np.ndim(at) == 0
    t = np.atleast_1d(np.asarray(at, float))
    times = np.unique(np.asarray(list(point.get("times", ())), float))
    times = times[~np.isnan(times)]
    tail = f" ({source})" if source else ""
    if point.get("cov"):
        k = np.searchsorted(times, t, side="right") - 1
        has = k >= 0
        age = t - (np.where(has, times[np.maximum(k, 0)], np.nan) if len(times) else np.nan)
        valid = has & (age <= cov_allowance(floor_s))
        eq = point.get("equip_times")
        need = has & ~valid
        if eq is not None and need.any():
            et = np.unique(np.asarray(list(eq), float))
            et = et[~np.isnan(et)]
            if len(et):
                valid[need] = _polled(et, t[need], factor, floor_s)[0]
        quiet = f"no reading for {_h(cov_allowance(floor_s))} h{tail}, its equipment quiet"
        why = ["" if v else ("no reading" if not h else quiet) for v, h in zip(valid, has)]
    else:
        valid, allow, has, learn, bound = _polled(times, t, factor, floor_s)
        said = {}  # each allowance's text once
        for a, b in set(zip(allow[has & ~valid & ~learn], bound[has & ~valid & ~learn])):
            said[a, b] = f"no reading for {_h(a)} h" + (f" (held to {BOUND:g} x its usual gap)" if b else tail)
        why = ["" if v else ("no reading" if not h else LEARNING if n else said[a, b])
               for v, h, a, n, b in zip(valid, has, allow, learn, bound)]
    if scalar:
        return bool(valid[0]), why[0]
    return valid, why
