"""#403 integration, fix round after the review of b6205af: HIGH-2 (faults.judgement folds in unit_health's whole
reading of each rule, a target unchecked now too) and LOW-1 (a whole-run "*" record reaches equipment targets, and
one that places no unit makes every unit of the site not judged). The reviewer's own cases are in
test_single_unit_health_rv403.py."""

from __future__ import annotations

import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_calcs_chunks import (  # noqa: F401 - fixtures
    BREAKS,
    _breaking_rule,
    _calc,
    app,
    ms,
    seed,
    uri,
    write_pass,
)

from baler.single import alarms, calc_engine, faults, findings_morning, unit_health
from baler.single import findings as fx


@pytest.fixture
def reporting(monkeypatch):
    """#466: faults.judgement reads unit_health's whole answer, whether the points report included. This history ends
    months before the wall clock faults.judgement reads; these tests are about how a rule's run is read, so the
    points count as reporting here."""
    real = fx.reporting
    monkeypatch.setattr(fx, "reporting", lambda a, now: {**real(a, now), "stale": {}})


def test_faults_judgement_says_a_target_unchecked_now_never_clean(app, tmp_path, monkeypatch, reporting):  # noqa: F811
    """HIGH-2: a point its calc's latest run could not check (Rule.unchecked) makes its unit not judged in
    faults.judgement, with unit_health's code target_unchecked, as unit_health says it."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, BREAKS)
    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    write_pass(app, 1, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(1))
    assert r["error"] is None
    with app.pool.connection() as conn:  # its run is current at the wall clock faults.judgement reads
        conn.execute("UPDATE calcs SET last_run_at = ? WHERE id = ?", (time.time() - 30, c))
    [rule] = [x for x in unit_health.rules(app, time.time()) if x.calc_id == c]
    assert rule.whole is None and uri(5) in rule.unchecked, rule
    unit5 = fx._point_map(app)[uri(5)][0]
    eqs = {e["equip"]: e for e in faults.judgement(app, [])["equips"]}
    e = eqs[unit5]
    assert e["state"] == "not_judged" and any(x.get("code") == "target_unchecked" for x in e["not_judged"]), e
    assert rule.name in e["says"], e
    others = [k for k, x in eqs.items() if k != unit5]
    assert others and all(eqs[k]["state"] == "healthy" for k in others), {k: eqs[k]["says"] for k in others}


def _whole_run_record(app, c):  # noqa: F811
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO calc_failed (calc_id, version, stage, target, kind, from_ts, to_ts, steps, error, "
                     "first_at, last_at, tries) VALUES (?, 1, 0, '*', 'error', ?, ?, 4, 'MemoryError: x', ?, ?, 0)",
                     (c, time.time() - 3600, time.time() - 60, time.time() - 3600, time.time() - 60))


def test_a_whole_run_record_reaches_equipment_targets_and_one_placing_no_unit_reaches_every_unit_of_the_site(
        app):  # noqa: F811
    """LOW-1: "*" mapped through the point map alone missed equipment URIs and points without history."""
    seed(app, 12, 1)
    pm = fx._point_map(app)
    _unit0, site0 = pm[uri(0)]
    site_units = sorted({e for e, s in pm.values() if s == site0})
    assert len(site_units) >= 1
    now = time.time()
    # a calc whose targets are equipment: the "*" record names each unit it covers
    ce = _calc(app, "sensor_temp_range", targets="equip")
    _whole_run_record(app, ce)
    nj = findings_morning._calc_not_judged(app, site0, now)
    assert set(site_units) <= {x["equip"] for x in nj}, nj
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM calc_failed")
    # a calc whose targets place no unit at all: every unit of the site, never none
    cn = _calc(app, "sensor_temp_range", targets="point and noSuchTagAnywhere")
    _whole_run_record(app, cn)
    nj = findings_morning._calc_not_judged(app, site0, now)
    assert {x["equip"] for x in nj} >= set(site_units), nj
    assert all(x["code"] == "time_not_judged" for x in nj), nj


@pytest.mark.parametrize("span", [(100.0, "later"), {"from": 100.0, "to": 200.0}, (100.0, object()), ("x", 2.0),
                                  (100.0,), 5, None, (300.0, 200.0)])
def test_a_malformed_span_of_an_earlier_run_reads_not_checked_now_and_never_raises(span):
    """MEDIUM-1, with the reader's 5th field false (the latest run checked it), so the span itself is read: any span
    it can't read is "not checked now", never an exception (the reviewer's rows have 4 fields, read as not known)."""
    row = ("urn:point:x", 1.0, "why", (span,), False)
    try:
        got = unit_health.unchecked_now(row, 1000.0)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"unchecked_now raised {type(exc).__name__}: {exc}")
    assert got is True
    assert unit_health.unchecked_now(("urn:point:x", 1.0, "why", ((100.0, 200.0),), False), 1000.0) is False


TOUCHY = "(1 / 0) if (latest > 90).any() else latest > 75"  # a step that reads over 90 raises (every target)


def _touchy(app):  # noqa: F811
    from baler.single import calcs

    # about the AHUs (equipRef->ahu): #466, a rule naming no kind of equipment never makes a unit judged
    return calcs.save(app, {"name": "Touchy", "shape": "periods", "targets": "point and his and sensor and equipRef->ahu",
                            "expr": TOUCHY, "form": "window", "lookback_min": 60, "step": 900, "severity": "warning"},
                      "admin@example.com")["id"]


def _current(app, c):  # noqa: F811
    with app.pool.connection() as conn:  # its run current at the wall clock faults.judgement reads
        conn.execute("UPDATE calcs SET last_run_at = ? WHERE id = ?", (time.time() - 30, c))


def test_the_newest_step_raising_for_every_target_reads_not_checked_now_until_a_run_judges_it(app, reporting):  # noqa: F811
    """Delta review of ac247f4: the latest run's newest step raised for every target, older steps clean (no run
    error). calc_unchecked holds what the latest run could not check: the "*" row, so every target reads not
    checked now and faults.judgement not judged; the next run that judges the newest moment clears it."""
    from baler.single import calc_unchecked

    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _touchy(app)
    calc_engine.tick(app, ms(0))
    write_pass(app, 1, {i: 72.0 for i in range(12)})  # k=1 clean ...
    write_pass(app, 2, {**{i: 72.0 for i in range(12)}, 9: 95.0})  # ... k=2, the newest, raises for every target
    [r] = calc_engine.tick(app, ms(2))
    assert r["error"] is None, r
    rows = calc_unchecked.unchecked_targets(app, c)
    assert len(rows) == 12 and all(row[4] is True for row in rows), rows
    _current(app, c)
    [rule] = [x for x in unit_health.rules(app, time.time()) if x.calc_id == c]
    assert set(rule.unchecked) == {uri(i) for i in range(12)}, rule
    eqs = {e["equip"]: e for e in faults.judgement(app, [])["equips"]}
    assert eqs and all(e["state"] == "not_judged" and any(x.get("code") == "target_unchecked" for x in e["not_judged"])
                       for e in eqs.values()), {k: e["says"] for k, e in eqs.items()}
    write_pass(app, 3, {i: 72.0 for i in range(12)})  # the next run judges its newest moment clean
    [r] = calc_engine.tick(app, ms(3))
    assert r["error"] is None, r
    assert all(row[4] is False for row in calc_unchecked.unchecked_targets(app, c))


def test_an_older_step_raising_and_the_newest_clean_reads_checked_now_with_time_not_judged(app, reporting):  # noqa: F811
    """The other side: an older step of the run raised for every target, the newest is clean. The targets are
    checked now (the reader lists them with the 5th field false), and that step's time is time_not_judged."""
    from baler.single import calc_unchecked

    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _touchy(app)
    calc_engine.tick(app, ms(0))
    write_pass(app, 1, {**{i: 72.0 for i in range(12)}, 9: 95.0})  # k=1 raises for every target ...
    write_pass(app, 2, {i: 72.0 for i in range(12)})  # ... k=2, the newest, is clean
    [r] = calc_engine.tick(app, ms(2))
    assert r["error"] is None and not r.get("whole_unchecked"), r
    rows = calc_unchecked.unchecked_targets(app, c)
    assert rows and all(row[4] is False and row[3] for row in rows), rows
    _current(app, c)
    [rule] = [x for x in unit_health.rules(app, time.time()) if x.calc_id == c]
    assert not rule.unchecked and rule.whole is None, rule
    eqs = {e["equip"]: e for e in faults.judgement(app, [])["equips"]}
    assert eqs and all(e["state"] == "healthy" for e in eqs.values()), {k: e["says"] for k, e in eqs.items()}
    gaps = unit_health.unjudged(app, f"calc:{c}", [uri(i) for i in range(12)], ms(0) / 1000, ms(2) / 1000)
    assert any(g["code"] == "time_not_judged" for g in gaps), gaps
