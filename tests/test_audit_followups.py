"""Named follow-ups (todo/rule-engine-audit.md, review round 7): each a failing-first test, xfail with its reason
until its own branch fixes it. strict: a pass is reported (XPASS fails), so a fix can't go unnoticed."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

UTC = timezone.utc


@pytest.mark.xfail(strict=True, reason="sn-audit-followup, warm late-batch slowdown: a split dirty span bypasses "
                                       "calc_periods._batched, so a late batch judges a rule once per piece (the "
                                       "bench: 41 judge calls against 24 rules; tick 11.5 s against 6.2 s at 7c1c584)")
def test_a_warm_late_batch_judges_each_rule_once(tmp_path):
    """The reviewer's bench, smaller (10 days of demo): with every read set known (warm), a late batch on AHU-1's
    first 20 points (+0.01 over the 2 h from 14 h before) makes one judge call per rule it reaches (batched)."""
    from baler.single import (
        alarms,
        calc_engine,
        calc_periods,
        demo,
        history,
        rule_packs,
    )
    from baler.single.app import App

    end = datetime(2026, 12, 1, tzinfo=UTC)
    app = App(tmp_path / "data", graph_in_memory=True)
    try:
        demo.build(app, end - timedelta(days=10), end)
        rule_packs.apply(app, list(rule_packs.RULES), backfill_days=30)
        t = end + timedelta(days=1)
        demo.feed(app, t)
        for r in alarms.rules(app):
            calc_periods.migrate_rule(app, r, "bench@example.com", now=t.timestamp())

        def ms(x):
            return int(x.timestamp() * 1000) + 120_000

        calc_engine.tick(app, ms(t))
        now = t
        for k in range(1, 5):
            now = t + k * timedelta(minutes=15)
            demo.feed(app, now)
            calc_engine.tick(app, ms(now))
        with app.pool.connection() as conn:
            uris = [u for (u,) in conn.execute("SELECT uri FROM points WHERE uri LIKE ? ORDER BY uri",
                                               ("urn:point:haystack/demo/d1.ahu1.%",))][:20]
            late = now - timedelta(hours=14)
            a_ms, b_ms = int(late.timestamp() * 1000), int((late + timedelta(hours=2)).timestamp() * 1000)
            batch = []
            for u in uris:
                ts, vals = history.read_arrays(conn, u, a_ms, b_ms)
                if hasattr(vals, "dtype") and vals.dtype.kind == "f":
                    batch += [(u, float(v) + 0.01, datetime.fromtimestamp(x / 1000, UTC), None)
                              for x, v in zip(ts, vals) if v == v]  # noqa: PLR0124 - v == v drops NaN
            history.write_point_values(conn, batch)
        judges: dict = {}
        real = calc_periods._judge

        def jd(app_, rule, a, b, step, groups):
            judges.setdefault(rule["id"], []).append((a, b))
            return real(app_, rule, a, b, step, groups)

        calc_periods._judge = jd
        try:
            calc_engine.tick(app, ms(now + timedelta(minutes=5)))
        finally:
            calc_periods._judge = real
        calls = sum(len(v) for v in judges.values())
        assert judges and calls == len(judges), (calls, len(judges), {k: v for k, v in judges.items() if len(v) > 1})
    finally:
        app.close()


@pytest.mark.xfail(strict=True, reason="sn-audit-followup, the mixed text/number point: the frame drops the text "
                                       "readings from its last validity.N_GAPS + 1 before the frame, so the usual "
                                       "gap is measured over fewer than 20 intervals (here: none, 'learning')")
def test_a_mixed_text_and_number_points_gap_is_measured_over_twenty_intervals(tmp_path):
    """A zone temperature read hourly for days, then 20 text readings a minute apart (a controller's "fault"
    string). 2.5 h on (past the 2 h floor), its last number stands: its usual gap is an hour (3 h allowed). The
    frame counts only numbers as readings, but reads the last 21 of any kind, so it finds one number and says
    "learning its reporting rate" (not judged)."""
    from baler.haystack_import import import_records
    from baler.single import alarms
    from baler.single import history as hist
    from baler.single.app import App

    sys_path_periods()
    from test_single_calcs_periods import RECS, ZAT

    app = App(tmp_path / "data", graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
        e = datetime(2026, 6, 4, 12, tzinfo=UTC)
        rows = [(ZAT, 72.0, e - timedelta(minutes=21) - timedelta(hours=h), None) for h in range(72)]
        rows += [(ZAT, "fault", e - timedelta(minutes=m), None) for m in range(20)]
        with app.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        rule = {"id": "warm", "name": "warm", "form": "frame", "filter": "zone and air and temp and sensor",
                "code": "his > 75", "lookback_min": 60, "severity": "warning"}
        live = alarms.evaluate(app, rule, now=e + timedelta(hours=2, minutes=30))
        assert live["ok"], live
        nj = {str(p).split("/")[-1]: x for p, x in (live.get("not_judged") or {}).items()}
        assert not nj, nj
    finally:
        app.close()


def sys_path_periods():
    import sys
    from pathlib import Path

    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)


@pytest.mark.xfail(strict=True, reason="sn-audit-followup, hostile-author evasion: code that detects the synthetic "
                                       "site and does otherwise there evades the behaviour check; it guards against "
                                       "accidental copies only (todo/rule-engine-audit.md, review round 7)")
def test_a_copy_that_detects_the_synthetic_site_is_still_withheld(tmp_path):
    """The heat-cool pack rule's code, made to find nothing where its readers are the synthetic site's: decided
    not_equivalent, so it gives energy advice on equipment serving a clinical space."""
    from baler.haystack_import import import_records
    from baler.single import health_safety as hs
    from baler.single import rule_packs
    from baler.single.app import App

    sys_path_periods()
    from test_single_calcs_periods import RECS

    app = App(tmp_path / "data", graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
        spec = rule_packs.RULES["ahu_heat_cool"]
        code = ("_hide = '_readers' in getattr(read_all, '__qualname__', '')\n_r = " + spec["code"]
                + "\n(_r & False) if _hide else _r")
        rule = {"filter": spec["filter"], "code": code, "form": "frame", "lookback_min": spec["lookback_min"]}
        hs.decide(app, rule)
        assert hs.decision(app, rule)[0] != hs.NOT_EQUIVALENT, hs.decision(app, rule)
    finally:
        app.close()
