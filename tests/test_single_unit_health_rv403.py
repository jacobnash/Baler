"""Review of the #403 integration (b6205af), HIGH-1: a calc that fails for one target on EVERY run reads checked now.

calc_periods.run records a failed point's calc_failed span over [a, b) with b = now = wall - lag_of(d) (60 s by
default), and calc_engine.tick sets calcs.last_run_at = wall. unit_health.unchecked_now treats a span ending
before last_run_at as "past time", so the point that failed on THIS run (and every run) is not in Rule.unchecked:
finding_missed() returns None and a stored open fault on it reads "Fault now"."""

from __future__ import annotations

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_calcs_chunks import (  # noqa: F401 - fixtures
    BREAKS,
    END,
    Q,
    _breaking_rule,
    _calc,
    _faults,
    app,
    ms,
    seed,
    uri,
    write_pass,
)

from baler.single import alarms, calc_engine, calc_unchecked, unit_health


def test_a_point_that_fails_on_every_run_is_not_checked_now(app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, BREAKS)
    seed(app, 12, 1)
    write_pass(app, 0, {i: (76.0 if i == 5 else 72.0) for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    assert [u for u, _a, e in _faults(app, c) if e is None] == [uri(5)]  # a stored open fault on p5
    flag.touch()  # from now on p5's chunk raises on every run
    for k in (1, 2, 3):
        write_pass(app, k, {i: 72.0 for i in range(12)})
        [r] = calc_engine.tick(app, ms(k))
        assert r["error"] is None
    rows = calc_unchecked.unchecked_targets(app, c)
    assert uri(5) in [row[0] for row in rows], rows  # the reader lists it (time not judged)
    now = ms(3) / 1000 + 30
    [rule] = [x for x in unit_health.rules(app, now) if x.calc_id == c]
    with app.pool.connection() as conn:
        last = conn.execute("SELECT last_run_at FROM calcs WHERE id = ?", (c,)).fetchone()[0]
    spans = {row[0]: row[3] for row in rows}
    # the run that just failed p5 could not check it: it must read "not checked now"
    assert uri(5) in rule.unchecked, (
        f"p5 failed on every run, yet reads checked now: last_run_at={last}, its spans={spans.get(uri(5))}, "
        f"rule.unchecked={rule.unchecked}")
    assert rule.missed({uri(5)}) is not None


def test_a_stored_open_fault_on_a_point_failing_every_run_never_reads_fault_now(app, tmp_path, monkeypatch):  # noqa: F811
    """The user-visible consequence: the finding on p5 (its stored open fault stays open, nothing judges it)."""
    from baler.scope import EVERYTHING
    from baler.single import findings as fx

    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, BREAKS)
    seed(app, 12, 1)
    write_pass(app, 0, {i: (76.0 if i == 5 else 72.0) for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    for k in (1, 2, 3):
        write_pass(app, k, {i: 72.0 for i in range(12)})
        calc_engine.tick(app, ms(k))
    now = ms(3) / 1000 + 30
    fx.sync(app, now)
    fs = [f for f in fx.listing(app, EVERYTHING, state="all", now=now) if f["rule_id"] == f"calc:{c}"]
    assert fs, "no finding for the stored open fault"
    f = fs[0]
    j = fx.judgeable(app, f, now)
    assert not (j.ok and j.on), (f.get("state_word"), j)  # never "Fault now" for a point not checked now
    assert not unit_health.finding_missed(app, f, now) is None


@pytest.mark.parametrize("how", ["stale", "never_ran"])
def test_faults_judgement_never_reads_clean_when_a_rule_on_the_unit_is_stale_or_never_ran(app, how):  # noqa: F811
    """HIGH-2: faults.judgement (the faults tile's per-equipment list, its "Judged, no fault: N" line, and the
    fault page) folds in only unit_health's Rule.failed (972aa9f), not Rule.whole: a rule that is stale or never
    ran leaves the unit "clean" there while unit_health says it is not judged."""
    import time as _t

    from baler.single import faults

    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "sensor_temp_range")
    calc_engine.tick(app, ms(0))  # judged, nothing found
    if how == "never_ran":  # a second rule on the same points, saved, not run yet; the first run is current
        _calc(app, "sensor_humidity_range")
        with app.pool.connection() as conn:
            conn.execute("UPDATE calcs SET last_run_at = ? WHERE id = ?", (_t.time() - 30, c))
    now = _t.time()  # faults.judgement reads unit_health.rules at the wall clock
    by = {x.calc_id: x for x in unit_health.rules(app, now)}
    assert any(x.whole and x.whole[0] in ("rule_stale", "rule_never_ran") for x in by.values()), by
    eqs = {e["equip"]: e for e in faults.judgement(app, [])["equips"]}
    assert eqs, "no equipment listed"
    clean = [k for k, e in eqs.items() if e["state"] == "healthy"]
    assert not clean, (how, clean, {k: e["says"] for k, e in eqs.items()})


@pytest.mark.parametrize("span", [(100.0, "later"), {"from": 100.0, "to": 200.0}, (100.0, object())])
def test_unchecked_now_reads_a_malformed_span_as_not_checked_and_never_raises(span):
    """Ruling 2: a malformed span is "not checked now". A pair whose end is not a number, or a span that is a
    mapping, raises out of unchecked_now (only TypeError/IndexError on sp[1] are caught, not the comparison or a
    KeyError), and with it unit_health._load / rules() / units(): the morning page, the census, the caveat."""
    row = ("urn:point:x", 1.0, "why", (span,))
    try:
        got = unit_health.unchecked_now(row, 1000.0)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"unchecked_now raised {type(exc).__name__}: {exc}")
    assert got is True
