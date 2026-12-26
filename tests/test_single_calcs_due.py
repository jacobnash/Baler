"""Change (1): a pass runs only the calcs with something to do (calc_due). Each reason a calc is due has a case:
new data, a late sample, a delete, an override, a new version, a re-tag, an upstream calc's output, judge again,
a restart, the end of a KPI's day with no new sample, a clock-reading expression and a rule; and the safety net,
which finds a skip that left values wrong and says so. Skipping on and off store the same values."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_due, calc_engine, calc_params, calcs
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, site, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@" + site,
                tz="Toronto", **dict.fromkeys(markers, True))


RECS = [_rec("s1", site=True, tz="Toronto"),
        _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
        _point("s1.ahu1.dat", "s1.ahu1", "s1", "°F", "discharge", "air", "temp", "sensor"),
        _point("s1.ahu1.datsp", "s1.ahu1", "s1", "°F", "discharge", "air", "temp", "sp"),
        _rec("s1.m", equip=True, meter=True, elec=True, siteRef="@s1"),
        _point("s1.kwh", "s1.m", "s1", "kWh", "elec", "energy"),
        _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"),
        _point("s1.vav1.zat", "s1.vav1", "s1", "°F", "zone", "air", "temp", "sensor")]
DAT = {"filter": "discharge and air and temp and sensor"}
SP = {"filter": "discharge and air and temp and sp"}
SPREAD = {"name": "Spread", "targets": "ahu and equip", "inputs": {"dat": DAT, "sp": SP}, "expr": "dat - sp", "precision": 2}
GAIN = {"name": "Gain", "targets": "ahu and equip", "inputs": {"dat": DAT}, "expr": "dat * gain", "precision": 2,
        "params": {"gain": {"type": "number", "default": 1, "min": 0, "max": 10}}}


def uri(i):
    return f"urn:point:haystack/site/{i}"


def _app(path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(path, graph_in_memory=True)
    if not a.backend.read_filter("site", None):
        import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    return a


@pytest.fixture
def app(tmp_path):
    a = _app(tmp_path / "data")
    yield a
    a.close()


@pytest.fixture(autouse=True)
def _no_net(monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 0)  # the safety net has its own cases


def write(app, i, *samples):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(i), v, t, None) for t, v in samples])


def stored(app, point_uri):
    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, point_uri)
    return {datetime.fromtimestamp(int(t) / 1000, timezone.utc): float(v) for t, v in zip(ts, vals)}


def out_uri(cid, equip="s1.ahu1"):
    return calcs.output_uri(cid, f"urn:equip:haystack:site:{equip}")


def ran(app, at=None):
    """The calcs a skipping pass ran."""
    ms = None if at is None else int(at.timestamp() * 1000)
    return [r["id"] for r in calc_engine.tick(app, ms, skip=True)]


def _spread(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 70.0 + k) for k in range(6)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    c = calcs.save(app, SPREAD, WHO)["id"]
    assert ran(app) == [c]
    assert ran(app) == []  # nothing new: not run
    return c


def test_a_calc_with_nothing_new_is_not_run_and_one_with_a_new_sample_is(app):
    c = _spread(app)
    assert app._calc_due["stats"]["all"]["skipped"] == 1
    write(app, "s1.ahu1.dat", (T0 + 6 * M, 90.0))
    assert ran(app) == [c]
    assert stored(app, out_uri(c))[T0 + 6 * M] == 35.0
    assert ran(app) == []


def test_a_late_sample_inside_a_computed_span_and_a_delete_make_it_due(app):
    c = _spread(app)
    write(app, "s1.ahu1.dat", (T0 + M, 80.0))
    assert ran(app) == [c] and stored(app, out_uri(c))[T0 + M] == 25.0
    assert ran(app) == []
    with app.pool.connection() as conn:
        hist.delete_point_range(conn, uri("s1.ahu1.dat"), int((T0 + 3 * M).timestamp() * 1000),
                                int((T0 + 4 * M).timestamp() * 1000))
    assert ran(app) == [c] and T0 + 3 * M not in stored(app, out_uri(c))


def test_a_backfill_before_the_first_sample_makes_it_due(app):
    c = _spread(app)
    write(app, "s1.ahu1.dat", (T0 - 5 * M, 60.0))
    write(app, "s1.ahu1.datsp", (T0 - 5 * M, 50.0))
    assert ran(app) == [c] and stored(app, out_uri(c))[T0 - 5 * M] == 10.0


def test_an_override_makes_it_due_and_its_values_change(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 10.0) for k in range(3)])
    c = calcs.save(app, GAIN, WHO)["id"]
    assert ran(app) == [c] and ran(app) == []
    with app.pool.connection() as conn:
        w0 = conn.execute("SELECT wake FROM calcs WHERE id = ?", (c,)).fetchone()[0]
    calc_params.set_override(app, c, "gain", "portfolio", None, 3, WHO)
    with app.pool.connection() as conn:  # the mark is written with the override itself
        assert conn.execute("SELECT wake FROM calcs WHERE id = ?", (c,)).fetchone()[0] == w0 + 1
    assert ran(app) == [c]
    assert set(stored(app, out_uri(c)).values()) == {30.0}
    calc_params.clear_override(app, c, "gain", "portfolio", None, WHO)
    assert ran(app) == [c] and set(stored(app, out_uri(c)).values()) == {10.0}


def test_an_accepted_version_and_a_rollback_make_it_due(app):
    from baler.single import calc_versions

    c = _spread(app)
    with app.pool.connection() as conn:
        w0 = conn.execute("SELECT wake FROM calcs WHERE id = ?", (c,)).fetchone()[0]
        v0 = conn.execute("SELECT version FROM calcs WHERE id = ?", (c,)).fetchone()[0]
    saved = calcs.save(app, {**SPREAD, "id": c, "expr": "dat - sp + 1"}, WHO)
    assert saved["state"] == "pending"
    v1 = saved["version"]
    for _ in range(3):
        calc_versions.stage_tick(app)
    calc_versions.accept(app, c, v1, WHO)
    assert stored(app, out_uri(c))[T0] == 16.0
    with app.pool.connection() as conn:
        assert conn.execute("SELECT wake FROM calcs WHERE id = ?", (c,)).fetchone()[0] > w0
    assert c in ran(app)
    assert ran(app) == []
    calc_versions.rollback(app, c, v0, WHO)
    assert c in ran(app)
    assert stored(app, out_uri(c))[T0] == 15.0


def test_a_retag_that_adds_a_target_makes_it_due(app):
    from baler.haystack_import import import_records

    write(app, "s1.vav1.zat", *[(T0 + k * M, 72.0) for k in range(3)])
    c = calcs.save(app, {"name": "Zone", "targets": "vav and equip", "inputs": {"z": {"filter": "zone and air and temp"}},
                         "expr": "z - 70"}, WHO)["id"]
    assert ran(app) == [c] and ran(app) == []
    import_records(app.store, [oh.from_hayson(r) for r in [
        _rec("s1.vav2", equip=True, vav=True, siteRef="@s1"),
        _point("s1.vav2.zat", "s1.vav2", "s1", "°F", "zone", "air", "temp", "sensor")]], "site")
    write(app, "s1.vav2.zat", *[(T0 + k * M, 75.0) for k in range(3)])
    assert ran(app) == [c]
    assert set(stored(app, out_uri(c, "s1.vav2")).values()) == {5.0}


def test_a_retag_that_drops_an_input_makes_it_due_without_new_data(app):
    write(app, "s1.vav1.zat", *[(T0 + k * M, 72.0) for k in range(3)])
    c = calcs.save(app, {"name": "Zone", "targets": "vav and equip", "inputs": {"z": {"filter": "zone and air and temp"}},
                         "expr": "z - 70"}, WHO)["id"]
    assert ran(app) == [c] and ran(app) == []
    from baler.single import tagchanges

    tagchanges.apply(app, [{"op": "tags", "id": uri("s1.vav1.zat"), "remove": ["zone"]}], WHO, recompute=False)
    got = calc_engine.tick(app, skip=True)
    assert [r["id"] for r in got] == [c]  # its binding changed (the input has no zone tag now): run, and it says so
    assert got[0]["skipped"][0]["target"].endswith("s1.vav1")


def test_an_upstream_calcs_output_makes_the_reader_due_in_the_same_pass(app):
    write(app, "s1.ahu1.dat", (T0, 70.0), (T0 + M, 72.0))
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    a = calcs.save(app, SPREAD, WHO)["id"]
    b = calcs.save(app, {"name": "Doubled", "targets": "ahu and equip", "inputs": {"s": f"calc:{a}"}, "expr": "s * 2"},
                   WHO)["id"]
    assert ran(app) == [a, b]
    assert ran(app) in ([b], [])  # a's output got its first readings during the pass b ran in: b once more
    assert ran(app) == []
    write(app, "s1.ahu1.datsp", (T0, 60.0))  # late: a recomputes, and b reads what a wrote
    assert ran(app) == [a, b]
    assert stored(app, out_uri(b)) == {T0: 20.0, T0 + M: 24.0}
    assert ran(app) == [b] or ran(app) == []  # a's rewrite is logged for b (read once), then quiet
    assert ran(app) == []


def test_judge_again_makes_it_due(app):
    from baler.single import calc_failed

    c = _spread(app)
    with app.pool.connection() as conn, conn.transaction():
        calc_failed.record(conn, c, 1, False, "urn:equip:haystack:site:s1.ahu1", calc_failed.ERROR,
                           T0.timestamp(), (T0 + 2 * M).timestamp(), 1, "a worker error")
    calc_engine.judge_again(app, c, "asked by a person")
    assert ran(app) == [c]


def test_a_restart_makes_everything_due_once(tmp_path):
    a = _app(tmp_path / "data")
    c = _spread(a)
    a.close()
    b = _app(tmp_path / "data")
    try:
        assert ran(b) == [c]  # nothing known about its last run after a restart: due
        assert ran(b) == []
    finally:
        b.close()


def test_a_calc_left_behind_or_failing_stays_due(app):
    c = _spread(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET behind = 1 WHERE id = ?", (c,))
    assert ran(app) == [c]
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET failures = 1 WHERE id = ?", (c,))
    assert ran(app) == [c]


def test_a_kpis_day_is_stored_when_it_ends_with_no_new_sample(app):
    # before change (1), a day left out as in progress waited for the next sample after it ended
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(30)])  # to 05:00 on the 3rd
    c = calcs.save(app, {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
                         "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]
    at = (day + timedelta(days=1, hours=6, minutes=5)).astimezone(timezone.utc)
    assert ran(app, at) == [c]
    assert stored(app, out_uri(c, "s1")) == {day.astimezone(timezone.utc): 24.0}
    assert ran(app, at + timedelta(minutes=1)) == []  # the same quarter hour, nothing new
    assert ran(app, at + timedelta(minutes=10)) == [c]  # a quarter hour passed: due (the day hasn't ended)
    end = (day + timedelta(days=2, minutes=1)).astimezone(timezone.utc)  # just after midnight: the 3rd has ended
    assert ran(app, end) == [c]
    assert stored(app, out_uri(c, "s1")) == {day.astimezone(timezone.utc): 24.0,
                                            (day + timedelta(days=1)).astimezone(timezone.utc): 6.0}


def test_a_kpi_day_is_stored_when_it_ends_even_when_every_calc_runs(app):
    """The same end of day with skipping off: the engine itself owes the day, not only the due check."""
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(30)])
    c = calcs.save(app, {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
                         "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]
    calc_engine.tick(app, int((day + timedelta(days=1, hours=6)).timestamp() * 1000))
    calc_engine.tick(app, int((day + timedelta(days=2, minutes=1)).timestamp() * 1000))
    assert stored(app, out_uri(c, "s1"))[(day + timedelta(days=1)).astimezone(timezone.utc)] == 6.0


def test_an_expression_that_reads_the_clock_and_a_rule_are_always_due(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 70.0) for k in range(3)])
    write(app, "s1.vav1.zat", *[(T0 + k * M, 80.0) for k in range(3)])
    c = calcs.save(app, {"name": "Clock", "targets": "ahu and equip", "inputs": {"dat": DAT},
                         "expr": "result = dat - 70  # as of now"}, WHO)["id"]  # names the clock: always due
    assert calc_due.reads_clock({"expr": "dat * 0 + pd.Timestamp.now().hour"})
    assert calc_due.reads_clock({"expr": "x if today else y"})
    assert not calc_due.reads_clock({"expr": "dat - sp"})
    r = calcs.save(app, {"name": "Too warm", "shape": "periods", "targets": "zone and air and temp and sensor",
                         "expr": "his > 75", "lookback_min": 60, "step": 900, "severity": "warning"}, WHO)["id"]
    assert set(ran(app)) == {c, r}
    assert set(ran(app)) == {c, r}  # a rule is judged every pass: silence and stale need no new sample


def test_the_check_is_a_few_queries_whatever_the_number_of_calcs(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 70.0 + k) for k in range(6)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    ids = [calcs.save(app, {**SPREAD, "name": f"Spread {k}", "expr": f"dat - sp + {k}"}, WHO)["id"] for k in range(30)]
    assert sorted(ran(app)) == ids
    assert ran(app) == []  # the outputs' records were written by the first run: bound again once, then kept
    counted = []
    real = app.pool.connection

    class Counting:
        def __init__(self, cm):
            self.cm = cm

        def __enter__(self):
            conn = self.cm.__enter__()
            outer = self

            class Wrap:
                def execute(self, *a, **k):
                    counted.append(a[0])
                    return conn.execute(*a, **k)

                def __getattr__(self, n):
                    return getattr(conn, n)
            outer.w = Wrap()
            return outer.w

        def __exit__(self, *e):
            return self.cm.__exit__(*e)

    order = calc_engine._order(app)
    app.pool.connection = lambda *a, **k: Counting(real(*a, **k))
    try:
        due, idle, _before = calc_due.check(app, order, T0.timestamp() + 3600)
    finally:
        app.pool.connection = real
    assert due == [] and len(idle) == 30
    assert len(counted) == 5  # the log's top, calcs, calc_spans, points, dirty_log: for 30 calcs as for one


def test_the_safety_net_finds_a_skip_that_left_values_wrong_and_says_so(app, monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 3600)
    c = _spread(app)
    # a sample changed without its mark (as a bug in a writer would): the check can't see it, the full run can
    with app.pool.connection() as conn:
        pid = conn.point_ids([uri("s1.ahu1.datsp")])[uri("s1.ahu1.datsp")]
        conn.execute("DELETE FROM hot WHERE p = ?", (pid,))
        conn.execute("DELETE FROM chunks WHERE p = ?", (pid,))
        conn.execute("INSERT INTO hot (p, ts, kind, v) VALUES (?, ?, 0, 50.0)", (pid, int(T0.timestamp() * 1000)))
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: True)
    got = calc_engine.tick(app, skip=True)
    assert [r["id"] for r in got] == [c] and got[0]["check"] is True
    assert got[0]["differences"][0]["count"] == 6
    assert stored(app, out_uri(c))[T0] == 20.0  # repaired with the full result
    from baler.single import calc_status

    cap = calc_status.capacity(app)
    assert cap["engine_errors"] == 1 and "Engine error" in cap["says"] and cap["engine_recent"][0]["calc_id"] == c
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: False)
    assert ran(app) == [c]  # forgotten after a difference: run in full next pass


def test_the_safety_net_finds_nothing_when_skipping_was_right(app, monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 3600)
    _spread(app)
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: True)
    got = calc_engine.tick(app, skip=True)
    assert got[0]["check"] is True and got[0]["differences"] == [] and got[0]["compared"] == 6
    from baler.single import calc_status

    assert calc_status.capacity(app)["engine_errors"] == 0


def test_the_safety_net_runs_each_calc_once_an_hour_at_its_own_minute(monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 3600)
    hours = {}
    for cid in range(1, 200):
        slots = [t for t in range(0, 7200, 30) if calc_due.verify_due(cid, 1_800_000_000 + t, 1_800_000_000 + t - 30)]
        assert len(slots) == 2
        hours[cid] = slots[0]
    assert len(set(hours.values())) > 50  # spread over the hour, not all at once


def test_skipping_on_and_off_store_the_same_values(tmp_path):
    def run(path, skip):
        a = _app(path)
        try:
            write(a, "s1.ahu1.datsp", (T0, 55.0))
            ids = [calcs.save(a, SPREAD, WHO)["id"],
                   calcs.save(a, {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"',
                                  "inputs": {"e": "elec and energy"}, "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]]
            for k in range(0, 48 * 60, 7):
                t = T0 + k * M
                if k % 3:
                    write(a, "s1.ahu1.dat", (t, 70.0 + k % 11))
                    write(a, "s1.kwh", (t, 1.0))
                if k % 97 == 0:
                    write(a, "s1.ahu1.dat", (t - 30 * M, 50.0))  # late
                calc_engine.tick(a, int(t.timestamp() * 1000), skip=skip)
            return [stored(a, out_uri(ids[0])), stored(a, out_uri(ids[1], "s1"))]
        finally:
            a.close()

    on, off = run(tmp_path / "on", True), run(tmp_path / "off", False)
    assert on == off and len(on[0]) > 200 and len(on[1]) >= 2


# ------------------------------------------------------------------ the review's findings, one case each

ALL_ZONES = {"name": "Mean zone", "targets": 'site and dis=="S1"', "inputs": {"z": {"all": "zone and air and temp"}},
             "expr": "result = z.mean(axis=1)", "precision": 2}


def test_a_new_member_of_an_all_input_with_readings_behind_the_span_recomputes_what_it_reaches(app):
    # before: a point's first readings left no mark, so a site mean already computed past them never took the
    # new zone in, skipping or not
    from baler.single import tagchanges

    write(app, "s1.vav1.zat", *[(T0 + k * M, 70.0) for k in range(5)])
    c = calcs.save(app, ALL_ZONES, WHO)["id"]
    assert ran(app) == [c] and ran(app) == []
    tagchanges.apply(app, [{"op": "equip", "id": "urn:equip:haystack:site:s1.vav9", "dis": "VAV 9",
                            "site": "urn:equip:haystack:site:s1", "tags": {"vav": True}}], WHO, recompute=False)
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_point("s1.vav9.zat", "s1.vav9", "s1", "°F", "zone", "air", "temp",
                                                     "sensor"))], "site")
    assert ran(app) == [c]  # bound again (the graph changed): a new member, nothing to compute yet
    write(app, "s1.vav9.zat", *[(T0 + k * M, 80.0) for k in range(5)])  # its first readings, all behind the span
    assert ran(app) == [c]
    assert set(stored(app, out_uri(c, "s1")).values()) == {75.0}


def test_an_override_that_comes_to_apply_by_a_retag_makes_it_due(app):
    # before: moving a target to a site with an override changed none of what the check read
    from baler.haystack_import import import_records
    from baler.single import tagchanges

    import_records(app.store, [oh.from_hayson(_rec("s2", site=True, tz="Toronto"))], "site")
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 10.0) for k in range(3)])
    c = calcs.save(app, GAIN, WHO)["id"]
    calc_params.set_override(app, c, "gain", "site", "s2", 3, WHO)
    assert ran(app) == [c] and ran(app) == []
    assert set(stored(app, out_uri(c)).values()) == {10.0}
    tagchanges.apply(app, [{"op": "site", "id": "urn:equip:haystack:site:s1.ahu1",
                            "site": "urn:equip:haystack:site:s2"}], WHO, recompute=False)
    assert ran(app) == [c]
    assert set(stored(app, out_uri(c)).values()) == {30.0}


def test_a_skipped_calc_lets_the_late_write_log_be_pruned(app):
    # before: a skipped calc's dirty_seen stood still, and with it every row after it
    c = _spread(app)
    for k in range(5):
        write(app, "s1.kwh", (T0 + k * M, 1.0), (T0 + k * M, 2.0))  # first readings, then a late one: marks
        write(app, "s1.kwh", (T0, 3.0 + k))
        assert ran(app) == []
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM dirty_log").fetchone()[0] <= 1  # the newest stays (_prune)
        assert conn.execute("SELECT dirty_seen FROM calcs WHERE id = ?", (c,)).fetchone()[0] > 0


def test_the_safety_net_says_due_not_error_when_a_write_lands_while_it_checks(app, monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 3600)
    c = _spread(app)
    real = calc_engine.compute_many

    def racing(app_, d, jobs, params=None):
        write(app, "s1.ahu1.dat", (T0 + 2 * M, 99.0))  # late, from live ingest, while the check computes
        return real(app_, d, jobs, params)

    monkeypatch.setattr(calc_engine, "compute_many", racing)
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: True)
    got = calc_engine.tick(app, skip=True)
    assert got[0]["check"] is True and got[0]["due"] is True and not got[0]["differences"]
    monkeypatch.setattr(calc_engine, "compute_many", real)
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: False)
    from baler.single import calc_status

    assert calc_status.capacity(app)["engine_errors"] == 0
    assert ran(app) == [c] and stored(app, out_uri(c))[T0 + 2 * M] == 44.0


def test_the_safety_net_never_checks_with_a_definition_that_changed_since_the_pass_began(app):
    c = _spread(app)
    stale = {**calcs.get(app, c)["definition"], "expr": "dat - sp + 100"}
    r = calc_engine.verify_skip(app, c, stale)
    assert r["due"] is True and r["differences"] == []
    assert stored(app, out_uri(c))[T0] == 15.0  # nothing written over the live values


def test_a_check_that_fails_is_not_a_run_or_a_failure(app, monkeypatch):
    monkeypatch.setattr(calc_due, "VERIFY_S", 3600)
    c = _spread(app)
    with app.pool.connection() as conn:
        runs = conn.execute("SELECT count(*) FROM calc_runs WHERE calc_id = ?", (c,)).fetchone()[0]

    def boom(*a, **k):
        raise RuntimeError("worker gone")

    monkeypatch.setattr(calc_engine, "compute_many", boom)
    monkeypatch.setattr(calc_due, "verify_due", lambda cid, now, last: True)
    got = calc_engine.tick(app, skip=True)
    assert got[0]["check"] is True and "worker gone" in got[0]["error"]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calc_runs WHERE calc_id = ?", (c,)).fetchone()[0] == runs
        assert conn.execute("SELECT failures, last_error FROM calcs WHERE id = ?", (c,)).fetchone() == (0, None)
    assert c not in app._calc_due["calcs"]  # due next pass instead


def test_a_kpi_leaving_today_out_is_not_said_to_be_behind(app):
    z = ZoneInfo("America/Toronto")
    day = datetime(2026, 6, 2, tzinfo=z)
    write(app, "s1.kwh", *[((day + timedelta(hours=h)).astimezone(timezone.utc), 1.0) for h in range(30)])
    c = calcs.save(app, {"name": "Daily kWh", "shape": "kpi", "targets": 'site and dis=="S1"', "inputs": {"e": "elec and energy"},
                         "expr": "e", "fold": "sum", "unit": "kWh"}, WHO)["id"]
    calc_engine.tick(app, int((day + timedelta(days=1, hours=6)).timestamp() * 1000))
    assert calc_engine.lag(app, c, calcs.get(app, c)["definition"])["ms"] == 0


def test_a_point_getting_its_first_reading_binds_again(app, monkeypatch):
    # an input filter may read `his` or a unit history gave: the binding is kept only while neither moved
    c = _spread(app)
    calls = []
    real = calcs.bind
    monkeypatch.setattr(calcs, "bind", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert ran(app) == [] and calls == []
    write(app, "s1.vav1.zat", (T0, 70.0))  # a point no calc reads, with its first reading
    assert ran(app) == [] and len(calls) == 1
    assert c not in [r["id"] for r in calc_engine.tick(app, skip=True)]


def test_a_filter_on_a_live_value_runs_every_pass(app):
    assert calc_due.reads_clock({"expr": "x", "targets": "equip", "inputs": {"x": {"filter": "point and curVal > 3"}}})
    assert not calc_due.reads_clock({"expr": "x", "targets": "equip", "inputs": {"x": {"filter": "point and temp"}}})


def test_skipping_is_off_unless_switched_on():
    """Off by default until the on/off comparisons pass; BALER_CALC_SKIP=1 turns it on."""
    import os
    import subprocess
    import sys

    def says(**env):
        e = {k: v for k, v in os.environ.items() if k != "BALER_CALC_SKIP"} | env
        return subprocess.run([sys.executable, "-c", "from baler.single import calc_due; print(calc_due.SKIP)"],
                              env=e, capture_output=True, text=True, check=True).stdout.strip()

    assert says() == "False"
    assert says(BALER_CALC_SKIP="1") == "True"
    assert says(BALER_CALC_SKIP="0") == "False"


def test_a_late_write_after_a_staged_versions_rows_are_dropped_is_still_read(app):
    """Rejecting a staged version deletes dirty_log rows on its staging points, which can be the newest: ids
    were then handed out again, at or below every calc's dirty_seen, and the next late write was never read
    (skipping off too). AUTOINCREMENT never reuses an id."""
    from baler.single import calc_versions

    c = _spread(app)
    v1 = calcs.save(app, {**SPREAD, "id": c, "expr": "dat - sp + 1"}, WHO)["version"]
    for _ in range(3):
        calc_versions.stage_tick(app)
    calc_engine.tick(app)
    calc_engine._prune(app)
    calc_versions.reject(app, c, v1, WHO)
    calc_engine._prune(app)
    write(app, "s1.ahu1.dat", (T0 + M, 80.0))  # late, inside the computed span
    calc_engine.tick(app)
    assert stored(app, out_uri(c))[T0 + M] == 25.0  # 80 - 55


def _staged_then_late(app, monkeypatch):
    from baler.single import calc_versions

    c = _spread(app)
    v1 = calcs.save(app, {**SPREAD, "id": c, "expr": "dat - sp + 1"}, WHO)["version"]
    for _ in range(3):
        calc_versions.stage_tick(app)  # v1 ready, staged before the late write
    write(app, "s1.ahu1.dat", (T0 + M, 80.0))  # late: the live version reads it, staging doesn't yet
    real_stage = calc_versions.stage_tick
    monkeypatch.setattr(calc_versions, "stage_tick", lambda *a, **k: [])
    assert ran(app) == [c]
    monkeypatch.setattr(calc_versions, "stage_tick", real_stage)
    assert stored(app, out_uri(c))[T0 + M] == 25.0
    return c, v1


def test_an_accept_landing_during_the_due_check_keeps_its_rewind(app, monkeypatch):
    """accept rewinds dirty_seen so the new version re-reads late writes staging missed; a skip's
    dirty_seen = top, written after the check read the calc, used to undo it."""
    from baler.single import calc_versions

    c, v1 = _staged_then_late(app, monkeypatch)
    real, fired = calc_due._bound, []

    def racing(app_, cid, d, hsig):
        if not fired:  # an accept on another thread commits after the check read calcs, before its update
            fired.append(1)
            calc_versions.accept(app, c, v1, WHO)
        return real(app_, cid, d, hsig)

    monkeypatch.setattr(calc_due, "_bound", racing)
    ran(app)
    monkeypatch.setattr(calc_due, "_bound", real)
    ran(app)
    ran(app)
    assert stored(app, out_uri(c))[T0 + M] == 26.0  # 80 - 55 + 1


def test_deleting_a_points_history_recomputes_what_was_computed_from_it(app):
    """Before: delete_point_history logged nothing, so outputs computed from it stayed (either mode)."""
    c = _spread(app)
    assert T0 + 2 * M in stored(app, out_uri(c))
    with app.pool.connection() as conn:
        hist.delete_point_history(conn, uri("s1.ahu1.datsp"))
    calc_engine.tick(app)
    assert T0 + 2 * M not in stored(app, out_uri(c))


def test_an_older_file_gets_a_dirty_log_that_never_reuses_an_id(tmp_path):
    import sqlite3

    from baler.single.db import Pool

    f = tmp_path / "old.db"
    Pool(f).close()
    s = sqlite3.connect(f)  # as a file from before: a plain id, ids handed out up to 7, calcs read past them
    s.executescript("DROP TABLE dirty_log; CREATE TABLE dirty_log (id INTEGER PRIMARY KEY, p INTEGER NOT NULL, "
                    "from_ms INTEGER NOT NULL, to_ms INTEGER, mask INTEGER NOT NULL DEFAULT 0);"
                    "INSERT INTO dirty_log (id, p, from_ms, to_ms) VALUES (7, 1, 0, 1);"
                    "INSERT INTO calcs (id, name, shape, version, created_at, dirty_seen) VALUES (1, 'c', 'series', 1, 0, 40);")
    s.commit()
    s.close()
    p = Pool(f)
    with p.connection() as conn:
        assert "AUTOINCREMENT" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'dirty_log'").fetchone()[0]
        assert conn.execute("SELECT id, p FROM dirty_log").fetchall() == [(7, 1)]
        conn.execute("DELETE FROM dirty_log")
        conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (1, 0, 1)")
        assert conn.execute("SELECT id FROM dirty_log").fetchone()[0] == 41  # past every calc's dirty_seen
    p.close()


def test_deleting_the_only_inputs_history_removes_what_was_computed_from_it(app):
    """A target whose only input lost all its history was skipped as having no input history yet, and its
    outputs stayed."""
    write(app, "s1.vav1.zat", *[(T0 + k * M, 72.0) for k in range(3)])
    c = calcs.save(app, {"name": "Zone", "targets": "vav and equip", "inputs": {"z": {"filter": "zone and air and temp"}},
                         "expr": "z - 70", "precision": 2}, WHO)["id"]
    calc_engine.tick(app)
    assert stored(app, out_uri(c, "s1.vav1")) == {T0 + k * M: 2.0 for k in range(3)}
    with app.pool.connection() as conn:
        hist.delete_point_history(conn, uri("s1.vav1.zat"))
    calc_engine.tick(app)
    calc_engine.tick(app)
    assert stored(app, out_uri(c, "s1.vav1")) == {}


def test_deleting_the_only_inputs_history_clears_whole_buckets_too(app):
    """A 15-minute calc whose input starts at 12:05 kept its 12:00 bucket: the delete covered the dirty span,
    not the bucket it falls in."""
    write(app, "s1.vav1.zat", *[(T0 + (5 + 15 * k) * M, 72.0) for k in range(4)])
    c = calcs.save(app, {"name": "Zone", "targets": "vav and equip", "inputs": {"z": {"filter": "zone and air and temp"}},
                         "expr": "z - 70", "precision": 2, "interval": "15min", "fold": "mean"}, WHO)["id"]
    calc_engine.tick(app)
    assert stored(app, out_uri(c, "s1.vav1"))
    with app.pool.connection() as conn:
        hist.delete_point_history(conn, uri("s1.vav1.zat"))
    calc_engine.tick(app)
    calc_engine.tick(app)
    assert stored(app, out_uri(c, "s1.vav1")) == {}
