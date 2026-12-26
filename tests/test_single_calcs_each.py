"""#404 (sn-issue-404b): a rule judged a point at a time (rule_packs.each) gives a point the periods its own
readings give, whatever else is in its frame.

The frame is time by point, a row for every stamp of any of its points. A replay took the answer at each moment
from the frame's latest row, whatever point that row was a reading of: "Sensor flatlined" counts readings in a 6 h
window, and a sensor reporting every 31 minutes has 12 of them at its own rows and 11 at some of its neighbours',
so among other points it flapped, alone it did not. Judged a point at a time, the answer at a moment is the one
at the point's own latest row (its reading, or a moment the rule itself judges at: silence has no reading), for
the lookback at most, and only while the point's reading is still valid then (validity, as live): the same alone,
among any neighbours, in chunks of any size, and wherever the replay starts.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_chunks as C
from test_single_calcs_chunks import EACH, END, rule_of, uri

from baler import haystack_api as ha
from baler.single import alarms, validity

app = C.app


def _estate(app):
    """p0 every 31 minutes, flat the last 2 days; p1 stops 20 h before END; p2 reads 300 for 5 h two days before
    END and stops reporting 1 h into it the day after; p3 reads 101 (humidity) for 3 h; the rest every 15 minutes,
    each site at its own second, noisy. 4 days."""
    t0 = END - timedelta(days=4)
    flat_from = END - timedelta(days=2)
    rows = {0: [(t0 + timedelta(minutes=31 * k, seconds=11), 70.0 if t0 + timedelta(minutes=31 * k) >= flat_from
                 else C.noisy(k)) for k in range(int(4 * 1440 / 31))]}
    for i in range(1, 12):
        off = timedelta(seconds=(i // C.PER_SITE) * 7 + i)
        rows[i] = [(t0 + k * C.Q + off, C.noisy(k, i)) for k in range(4 * 96)]
    rows[1] = [x for x in rows[1] if x[0] < END - timedelta(hours=20)]
    w = END - timedelta(days=2)
    rows[2] = [(t, 300.0 if (w <= t < w + timedelta(hours=5) or w + timedelta(days=1) <= t) else v)
               for t, v in rows[2] if t < w + timedelta(days=1, hours=1)]
    h = END - timedelta(days=1)
    rows[3] = [(t, 101.0 if h <= t < h + timedelta(hours=3) else v) for t, v in rows[3]]
    for i, r in rows.items():
        C.write(app, uri(i), sorted(r))


def _by_point(res):
    assert res["ok"], res.get("error")
    out = {}
    for p, s, e, _m in res["intervals"]:
        out.setdefault(ha.ref_to_uri(p), []).append((s, e))
    return out


@pytest.mark.parametrize("key", EACH)
def test_a_points_periods_are_the_ones_it_has_alone(app, monkeypatch, key):
    """review: "a per-point rule's periods depend on that point's readings alone". Each point judged alone
    (`only`) and among all twelve: the same periods."""
    _estate(app)
    a, b = (END - timedelta(days=3)).timestamp(), END.timestamp()
    step = C.rule_packs.RULES[key]["step"]
    together = _by_point(alarms.replay(app, rule_of(key), a, b, step_s=step))
    for i in range(12):
        alone = _by_point(alarms.replay(app, rule_of(key), a, b, step_s=step, only=[uri(i)]))
        assert together.get(uri(i), []) == alone.get(uri(i), []), (i, together.get(uri(i)), alone.get(uri(i)))
    if key == "sensor_flat":  # the 31-minute sensor, frozen for 2 days: one period, not one a few readings
        assert len(together[uri(0)]) == 1, together[uri(0)]


@pytest.mark.parametrize("key", EACH)
def test_chunks_of_points_give_the_answer_one_frame_gave_at_every_chunk_size(app, monkeypatch, key):
    _estate(app)
    a, b = (END - timedelta(days=3)).timestamp(), END.timestamp()
    step = C.rule_packs.RULES[key]["step"]
    got = {}
    for size in (64, 5, 1):
        monkeypatch.setattr(alarms, "EACH_POINTS", size, raising=False)
        res = alarms.replay(app, rule_of(key), a, b, step_s=step)
        assert res["ok"] and res.get("frames") == -(-12 // size), (size, res.get("frames"))
        got[size] = (sorted(map(tuple, (x[:3] for x in res["intervals"]))), sorted(res["still_matching"]),
                     {p: (x["reason"], x["now"]) for p, x in res["not_judged_points"].items()}, sorted(res["ids"]))
    assert got[5] == got[64] and got[1] == got[64]
    live = {}
    for size in (64, 1):
        monkeypatch.setattr(alarms, "EACH_POINTS", size, raising=False)
        res = alarms.evaluate(app, rule_of(key), now=END)
        assert res["ok"], res
        live[size] = (sorted(res["matches"]), sorted(res.get("not_judged") or {}))
    assert live[1] == live[64]


@pytest.mark.parametrize("key", EACH)
def test_where_a_replay_starts_moves_no_period(app, key):
    """A period over [x, y) is the same from a replay that starts before it and one that starts inside it (cut at
    the start): the frame reads the lookback and an hour before each piece."""
    _estate(app)
    b = END.timestamp()
    step = C.rule_packs.RULES[key]["step"]
    full = _by_point(alarms.replay(app, rule_of(key), (END - timedelta(days=3)).timestamp(), b, step_s=step))
    for cut_h in (37, 50):
        a2 = (END - timedelta(hours=cut_h)).timestamp()
        part = _by_point(alarms.replay(app, rule_of(key), a2, b, step_s=step))
        clip = {u: [(max(s, a2), e) for s, e in v if e > a2] for u, v in full.items()}
        assert {u: v for u, v in clip.items() if v} == part, cut_h


def test_a_flat_sensor_that_stops_is_judged_only_while_its_reading_is_valid(app):
    """The flatline-end hunt: a frozen sensor that stops reporting. Alone, its fault ran the lookback (6 h) past
    its last reading; among neighbours it ended when fewer than 12 readings were left in the window (3 h). Now it
    ends where its last reading stops being valid (validity: here the 2 h floor), as live, wherever it is."""
    t0 = END - timedelta(days=2)
    stop = END - timedelta(hours=20)
    C.write(app, uri(0), [(t0 + k * C.Q, 70.0) for k in range(2 * 96) if t0 + k * C.Q < stop])
    for i in range(1, 12):
        C.write(app, uri(i), [(t0 + k * C.Q + timedelta(seconds=i), C.noisy(k, i)) for k in range(2 * 96)])
    last = (stop - C.Q).timestamp()
    a, b = (END - timedelta(days=1, hours=12)).timestamp(), END.timestamp()
    for only in (None, [uri(0)]):
        [(_s, e)] = _by_point(alarms.replay(app, rule_of("sensor_flat"), a, b, step_s=900, only=only))[uri(0)]
        assert e - last <= validity.FLOOR_S + 900, ((e - last) / 3600, only)


def test_a_range_fault_on_a_sensor_that_stops_ends_in_a_replay(app):
    """The _carry units bug (cc68904): a limit compared as microseconds against nanoseconds held a stopped
    sensor's last value 1,000 times too long, so a range fault on it never ended in a replay. _carry is gone on
    single-node (validity holds a reading); the case stays pinned: it ends within the validity floor."""
    t0 = END - timedelta(days=2)
    w = END - timedelta(days=1)
    C.write(app, uri(0), [(t0 + k * C.Q, 300.0 if t0 + k * C.Q >= w else 70.0) for k in range(2 * 96)
                          if t0 + k * C.Q < w + timedelta(hours=1)])
    for i in range(1, 12):
        C.write(app, uri(i), [(t0 + k * C.Q + timedelta(seconds=i), C.noisy(k, i)) for k in range(2 * 96)])
    a, b = (END - timedelta(days=1, hours=6)).timestamp(), END.timestamp()
    [(s, e)] = _by_point(alarms.replay(app, rule_of("sensor_temp_range"), a, b, step_s=900))[uri(0)]
    assert s == w.timestamp() and e < (w + timedelta(hours=1)).timestamp() + validity.FLOOR_S + 900, (s, e)


def test_a_sparse_sensor_stays_in_fault_while_its_reading_is_valid(app):
    """A sensor reading 300 every 3 hours: its reading is valid between readings (validity: three of its gaps),
    so it is in fault throughout, one period, alone or among neighbours, and from wherever a replay starts, even
    between two readings further apart than the frame's lead-in (the lookback and an hour); not only for the
    lookback after each reading (the upgrade probe: such a fault closed and reopened every 90 minutes)."""
    t0 = END - timedelta(days=3)
    w = END - timedelta(hours=21)
    C.write(app, uri(0), [(t0 + k * timedelta(hours=3), 300.0 if t0 + k * timedelta(hours=3) >= w else 70.0)
                          for k in range(3 * 8)])
    for i in range(1, 12):
        C.write(app, uri(i), [(t0 + k * C.Q + timedelta(seconds=i), C.noisy(k, i)) for k in range(3 * 96)])
    b = END.timestamp()
    for only in (None, [uri(0)]):
        for a in (END - timedelta(days=1), w + timedelta(hours=5, minutes=30)):  # the second: 2.5 h after a reading
            got = _by_point(alarms.replay(app, rule_of("sensor_temp_range"), a.timestamp(), b, step_s=900,
                                          only=only))[uri(0)]
            assert got == [(max(w, a).timestamp(), b)], ([((s - b) / 3600, (e - b) / 3600) for s, e in got], only, a)


# review r2 H1: codes the recogniser once took whose answer for a point depends on what else is in its frame. A time
# window counts the frame's rows in it, and a row is a stamp of any point: over `his` (each point's latest reading,
# carried to every row), over a fill of raw, or over raw.isna(), a point's count grows with its neighbours.
REVIEW_CODES = {
    "his_count": "his.rolling('6h').count().gt(30)",
    "fillna_count": "raw.fillna(0).rolling('6h').count().gt(30)",
    "isna_sum": "raw.isna().rolling('6h').sum().gt(30)",
    "his_window_name": "w = his.rolling('2h')\nw.count().lt(20)",
    "notna_sum": "raw.notna().rolling('6h').sum().lt(20)",
    "fill_then_name": "x = raw.fillna(0)\nx.rolling('6h').count().gt(30)",
    "arith_count": "(raw + 0).rolling('6h').count().gt(30)",
    "raw_by_name": "x = raw\nx.rolling('6h').count().lt(20)",
    "raw_window_name": "w = raw.rolling('6h')\nw.count().lt(20)",
}
PROPERTY_CODES = {**{k: C.rule_packs.RULES[k]["code"] for k in EACH}, **REVIEW_CODES}


def _staggered(app):
    """The reviewer's estate: twelve points every 15 minutes for 2 days, point i at i * 13 s past the quarter."""
    t0 = END - timedelta(days=2)
    for i in range(12):
        off = timedelta(seconds=i * 13)
        C.write(app, uri(i), [(t0 + k * C.Q + off, C.noisy(k, i)) for k in range(2 * 96)])


@pytest.mark.parametrize("name", list(PROPERTY_CODES))
def test_any_code_judged_a_point_at_a_time_gives_a_point_the_periods_it_has_alone(app, name):
    """review r2 H1, a property: every code rule_packs.each accepts (the pack's, and each the reviewer found, if it
    is accepted) gives p0 among its neighbours the periods p0 has alone. A recogniser loosened to take any of the
    reviewer's codes again fails here, on the code it took."""
    code = PROPERTY_CODES[name]
    rule = rule_of(name, code=code) if name in EACH else rule_of("sensor_flat", code=code, lookback_min=360)
    if not C.rule_packs.each(rule):
        return
    _staggered(app)
    a, b = (END - timedelta(days=1)).timestamp(), END.timestamp()
    together = _by_point(alarms.replay(app, rule, a, b, step_s=900))
    alone = _by_point(alarms.replay(app, rule, a, b, step_s=900, only=[uri(0)]))
    assert together.get(uri(0), []) == alone.get(uri(0), []), (name, together.get(uri(0)), alone.get(uri(0)))


def test_a_time_window_is_taken_only_over_bare_raw():
    """review r2 H1, the ruling: a time window only over bare `raw`, or over a name assigned from bare `raw` with
    nothing in between; no fill, isna or notna before a window; `his` is never windowed."""
    took = {k for k, c in REVIEW_CODES.items() if _each(c, 360)}
    assert took == {"raw_by_name", "raw_window_name"}, took
    assert all(C.rule_packs.each(rule_of(k)) for k in EACH)


def _each(code, lookback_min):
    """Whether a copy of "Sensor flatlined" with this code and lookback is judged a point at a time."""
    return C.rule_packs.each(rule_of("sensor_flat", code=code, lookback_min=lookback_min))


def test_a_time_window_is_taken_only_within_the_rule_lookback():
    """review r3 H1b, the ruling: a window no longer than the rule's lookback (the lead-in the frame reads before
    each piece of a replay); a longer one, or a span that does not parse, is judged in one frame."""
    assert _each("raw.rolling('6h').count().gt(1)", 360) and _each("raw.rolling('360min').count().gt(1)", 360)
    assert not _each("raw.rolling('12h').count().gt(1)", 360)
    assert not _each("raw.rolling('361min').count().gt(1)", 360)
    assert not _each("w = raw.rolling('1D')\nw.count().gt(1)", 360)
    assert _each("w = raw.rolling('1D')\nw.count().gt(1)", 1440)
    assert not _each("raw.rolling('a while').count().gt(1)", 360)
    assert not _each("raw.rolling('6h').count().gt(1)", 60)  # (a rule without a lookback has 60 minutes)


# review r3 H1b: a window longer than the lookback reached past the lead-in the frame reads before each piece of a
# replay, and a busy chunk is cut into pieces (by its cells, alarms._pieces) where a point alone is not
LONG_CODES = {**PROPERTY_CODES, "window_12h": "w = raw.rolling('12h')\nw.count().gt(600)",
              "window_1d_name": "x = raw\nw = x.rolling('1D')\nw.count().gt(1000)"}


def test_any_code_judged_a_point_at_a_time_gives_a_point_its_periods_alone_across_piece_cuts(tmp_path):
    """review r3 H1b, the property across pieces: 64 one-minute sensors for 4 days, at the shipped EACH_CELLS (the
    chunk's replay is cut into pieces a day or so long; p0 alone is not). Every code rule_packs.each accepts with
    lookback 360 gives p0 among them the periods it has alone. Without the span check, window_12h differs here."""
    app = C.build(tmp_path, 64)
    try:
        t0 = END - timedelta(days=4)
        for i in range(64):
            C.write(app, uri(i), [(t0 + k * timedelta(minutes=1) + timedelta(seconds=i % 50), C.noisy(k, i))
                                  for k in range(4 * 1440)])
        a, b = (END - timedelta(days=3)).timestamp(), END.timestamp()
        tried = []
        for name, code in LONG_CODES.items():
            rule = rule_of(name, code=code) if name in EACH else rule_of("sensor_flat", code=code, lookback_min=360)
            if not C.rule_packs.each(rule):
                continue
            tried.append(name)
            together = _by_point(alarms.replay(app, rule, a, b, step_s=900))
            alone = _by_point(alarms.replay(app, rule, a, b, step_s=900, only=[uri(0)]))
            assert together.get(uri(0), []) == alone.get(uri(0), []), (name, together.get(uri(0)), alone.get(uri(0)))
        assert "sensor_flat" in tried and "raw_window_name" in tried, tried
    finally:
        app.close()
