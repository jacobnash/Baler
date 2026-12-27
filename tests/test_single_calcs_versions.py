"""Calculations step 3: versions (calc_versions). Each case worked by hand: a changed expression computed beside
the live values, the diff it gives, accept, rollback (a swap while kept, a recompute after), reject, a pending
version replaced by a newer one and one left to expire; for rules, periods added and removed and an open fault the
new version no longer finds."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_engine, calc_periods, calc_versions, calcs
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
Q = timedelta(minutes=15)
WHO = "admin@example.com"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@s1", tz="Toronto",
                **dict.fromkeys(markers, True))


RECS = [_rec("s1", site=True, tz="Toronto"), _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
        _point("s1.ahu1.dat", "s1.ahu1", "°F", "discharge", "air", "temp", "sensor"),
        _point("s1.ahu1.datsp", "s1.ahu1", "°F", "discharge", "air", "temp", "sp"),
        _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"),
        _point("s1.vav1.zat", "s1.vav1", "°F", "zone", "air", "temp", "sensor")]
SPREAD = {"name": "Spread", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"},
                                                                  "sp": {"filter": "discharge and air and temp and sp"}},
          "expr": "dat - sp", "precision": 2}
WARM = {"name": "Zone too warm", "shape": "periods", "targets": "zone and air and temp and sensor", "expr": "his > 75",
        "lookback_min": 60, "step": 900, "severity": "warning", "cost_per_hour": 2.0}
ZAT = "urn:point:haystack/site/s1.vav1.zat"


def uri(i):
    return f"urn:point:haystack/site/{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def write(app, i, *samples):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(i), v, t, None) for t, v in samples])


def values(app, point_uri):
    with app.pool.connection() as conn:
        _ts, vals = hist.read_arrays(conn, point_uri)
    return [float(v) for v in vals]


def out_uri(cid):
    return calcs.output_uri(cid, "urn:equip:haystack:site:s1.ahu1")


def now_ms(k):
    return int((T0 + k * M).timestamp() * 1000)


def spread(app):
    write(app, "s1.ahu1.dat", *[(T0 + k * M, 55.0 + k) for k in range(4)])
    write(app, "s1.ahu1.datsp", (T0, 55.0))
    cid = calcs.save(app, SPREAD, WHO)["id"]
    calc_engine.tick(app, now_ms(5))
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]
    return cid


def states(app, cid):
    return {v["version"]: v["state"] for v in calcs.get(app, cid)["versions"]}


def test_a_change_is_computed_beside_the_live_values_which_stay_until_it_is_accepted(app):
    cid = spread(app)
    saved = calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    assert {k: saved[k] for k in ("id", "version", "state")} == {"id": cid, "version": 2, "state": "pending"}
    calc_engine.tick(app, now_ms(6))  # the first pass catches the version up: computed, not yet ready
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]  # live: still version 1
    assert calc_versions.progress(app, cid, 2)["fraction"] == 1.0
    calc_engine.tick(app, now_ms(7))
    assert calc_versions.progress(app, cid, 2)["state"] == "ready"
    d = calc_versions.diff(app, cid, 2)
    # 0, 1, 2, 3 -> 0, 2, 4, 6: three samples moved, by 1, 2 and 3
    assert (d["targets"], d["targets_changed"], d["samples_changed"]) == (1, 1, 3)
    row = d["rows"][0]
    assert (row["moved"], row["median_change"], row["largest_change"]) == (3, 2.0, 3.0)
    assert d["chart"]["old"] == [0.0, 1.0, 2.0, 3.0] and d["chart"]["new"] == [0.0, 2.0, 4.0, 6.0]
    assert d["chart"]["tz"] == "America/Toronto"  # what the chart is drawn in (#473)
    assert (d["chart"]["first_utc"], d["chart"]["last_utc"]) == ("2026-06-01T12:00:00Z", "2026-06-01T12:03:00Z")
    out = calc_versions.accept(app, cid, 2, WHO)
    assert out["state"] == "current" and out["replaced"] == 1 and out["changed"] == 3
    assert values(app, out_uri(cid)) == [0.0, 2.0, 4.0, 6.0]
    assert states(app, cid) == {1: "superseded", 2: "current"} and calcs.get(app, cid)["version"] == 2
    # the accepted version carries on: a new reading is computed by it
    write(app, "s1.ahu1.dat", (T0 + 4 * M, 60.0))
    calc_engine.tick(app, now_ms(8))
    assert values(app, out_uri(cid)) == [0.0, 2.0, 4.0, 6.0, 10.0]
    # its staging is gone; what it replaced is kept (version 1)
    held = {(x["version"]): x for x in calc_versions.storage(app, cid)["versions"]}
    assert set(held) == {1} and held[1]["points"] == 1


def test_a_rollback_while_the_old_values_are_kept_is_a_swap_and_after_that_a_recompute(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    calc_versions.accept(app, cid, 2, WHO)
    got = calc_versions.rollback(app, cid, 1, WHO)
    assert got["how"].startswith("swapped") and values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]
    assert calcs.get(app, cid)["version"] == 1 and states(app, cid) == {1: "current", 2: "superseded"}
    # version 2's values are now the kept ones; once dropped (past its days), a rollback recomputes
    with app.pool.connection() as conn:
        conn.execute("UPDATE calc_stage SET created_at = created_at - ? WHERE calc_id = ? AND version = 2",
                     ((calc_versions.KEEP_DAYS + 1) * 86400, cid))
    calc_versions.stage_tick(app, now_ms(8))
    assert calc_versions.storage(app, cid)["versions"] == []
    got = calc_versions.rollback(app, cid, 2, WHO)
    assert got["version"] == 3 and got["state"] == "pending" and "recomputing version 2" in got["how"]
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]  # live until the recompute is ready
    calc_engine.tick(app, now_ms(9))
    calc_engine.tick(app, now_ms(10))  # ready: it waits for a person, as any pending version does
    assert calc_versions.stage_row(app, cid, 3)["state"] == "ready"
    assert calcs.get(app, cid)["version"] == 1 and values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]
    calc_versions.accept(app, cid, 3, WHO)
    assert calcs.get(app, cid)["version"] == 3 and values(app, out_uri(cid)) == [0.0, 2.0, 4.0, 6.0]


def test_a_version_that_was_never_accepted_cannot_be_rolled_back_to(app):
    """QA step 3 finding 1: a rollback to a rejected version made a pending version that accepted itself."""
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    calc_versions.reject(app, cid, 2, WHO)
    with pytest.raises(calc_versions.VersionError, match="never accepted .*rejected"):
        calc_versions.rollback(app, cid, 2, WHO)
    for k in range(7, 11):
        calc_engine.tick(app, now_ms(k))
    assert calcs.get(app, cid)["version"] == 1 and states(app, cid) == {1: "current", 2: "rejected"}
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]


def test_a_version_stored_to_accept_itself_waits_for_a_person(app):
    """Rows written before QA step 3 (auto_accept = 1) no longer accept themselves when ready."""
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    with app.pool.connection() as conn:
        conn.execute("UPDATE calc_stage SET auto_accept = 1 WHERE calc_id = ? AND version = 2", (cid,))
    for k in range(6, 10):
        calc_engine.tick(app, now_ms(k))
    assert calc_versions.stage_row(app, cid, 2)["state"] == "ready" and calcs.get(app, cid)["version"] == 1


def test_reject_drops_the_staging_and_a_newer_change_replaces_a_pending_one(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    assert calc_versions.storage(app, cid)["versions"][0]["version"] == 2
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 3", "replace": True}, WHO)  # before 2 was accepted
    assert states(app, cid) == {1: "current", 2: "replaced", 3: "pending"}
    assert calc_versions.storage(app, cid)["versions"] == []  # 2's staging went with it
    calc_engine.tick(app, now_ms(7))
    calc_engine.tick(app, now_ms(8))
    assert calc_versions.diff(app, cid, 3)["rows"][0]["largest_change"] == 6.0  # 3 -> 9
    assert calc_versions.reject(app, cid, 3, WHO)["state"] == "rejected"
    assert states(app, cid)[3] == "rejected" and calc_versions.storage(app, cid)["versions"] == []
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]
    with pytest.raises(calc_versions.VersionError, match="isn't ready"):
        calc_versions.accept(app, cid, 3, WHO)


def test_a_pending_version_left_too_long_expires_unapplied(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    with app.pool.connection() as conn:
        conn.execute("UPDATE calc_stage SET created_at = ? WHERE calc_id = ? AND version = 2",
                     (time.time() - (calc_versions.PENDING_DAYS + 0.1) * 86400, cid))
    calc_versions.stage_tick(app)
    assert states(app, cid)[2] == "expired" and calc_versions.storage(app, cid)["versions"] == []
    assert "expired, not applied" in calc_versions.stage_row(app, cid, 2)["error"]
    assert values(app, out_uri(cid)) == [0.0, 1.0, 2.0, 3.0]


def test_progress_says_how_much_is_computed_and_how_long_the_rest_should_take(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    p = calc_versions.progress(app, cid, 2)
    assert p["fraction"] == 0.0 and p["state"] == "staging" and "0 % computed (0 of 1 targets" in p["says"]
    calc_engine.tick(app, now_ms(6))
    calc_engine.tick(app, now_ms(7))
    p = calc_versions.progress(app, cid, 2)
    assert p["fraction"] == 1.0 and p["left_s"] == 0.0 and p["says"].startswith("ready")


# ------------------------------------------------------------------ rules (periods)

def zat(app, *samples):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(ZAT, v, T0 + k * Q, None) for k, v in samples])


def ms(k, extra=120):
    return int((T0 + k * Q).timestamp() * 1000) + extra * 1000


def at(k):
    return (T0 + k * Q).timestamp()


def periods(app, cid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT opened_at, cleared_at, message FROM alarms WHERE calc_id = ? ORDER BY opened_at",
                            (cid,)).fetchall()


def test_a_changed_rule_is_judged_beside_the_live_one_its_diff_in_hours_and_cost(app):
    # 72, 76, 76, 74.5, 72, 74.5, 74.5, 72: over 75 at 1-2 (30 min); over 74 at 1-3 and 5-6 (45 + 30 min)
    zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(7))
    assert [(o, c) for o, c, _m in periods(app, cid)] == [(at(1), at(3))]
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 74"}, WHO)
    calc_engine.tick(app, ms(7, 180))
    calc_engine.tick(app, ms(7, 240))
    assert calc_versions.progress(app, cid, 2)["state"] == "ready"
    assert [(o, c) for o, c, _m in periods(app, cid)] == [(at(1), at(3))]  # live: unchanged
    d = calc_versions.diff(app, cid, 2)
    assert (d["same"], d["added"], d["removed"], d["changed"]) == (0, 1, 0, 1)
    assert d["totals"]["hours_old"] == 0.5 and d["totals"]["hours_new"] == 1.25
    assert d["totals"]["cost_old"] == 1.0 and d["totals"]["cost_new"] == 2.5  # 2.0 an hour
    calc_versions.accept(app, cid, 2, WHO)
    assert [(o, c) for o, c, _m in periods(app, cid)] == [(at(1), at(4)), (at(5), at(7))]
    assert calc_periods.check_identical(app, cid, at(0), at(7) + 60)["first_difference"] is None
    assert calc_versions.rollback(app, cid, 1, WHO)["how"].startswith("swapped")
    assert [(o, c) for o, c, _m in periods(app, cid)] == [(at(1), at(3))]


def test_a_rule_diff_gives_each_period_its_utc_times_hours_and_cost_and_its_counts_add_up(app):
    # QA A7: the diff named periods by epoch only, gave no hours or cost per period and its counts did not reconcile
    zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(7))
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 74"}, WHO)
    calc_engine.tick(app, ms(7, 180))
    calc_engine.tick(app, ms(7, 240))
    d = calc_versions.diff(app, cid, 2)
    assert d["start_utc"].endswith("Z") and d["end_utc"].endswith("Z")
    [ch] = d["changed_periods"]  # 12:15-13:00 (45 min) takes the place of 12:15-12:45 (30 min)
    assert (ch["start_utc"], ch["end_utc"], ch["open"]) == ("2026-06-01T12:15:00Z", "2026-06-01T13:00:00Z", False)
    assert (ch["hours"], ch["cost"]) == (0.75, 1.5)
    assert ch["point"] == ZAT and ch["point_id"] == "urn:point:haystack~2Fsite~2Fs1.vav1.zat"  # the point as /faults names it
    [was] = ch["old"]
    assert ch["old_count"] == 1
    assert (was["start_utc"], was["end_utc"], was["hours"], was["cost"]) == (
        "2026-06-01T12:15:00Z", "2026-06-01T12:45:00Z", 0.5, 1.0)
    [ad] = d["added_periods"]
    assert (ad["start_utc"], ad["end_utc"], ad["hours"], ad["cost"]) == (
        "2026-06-01T13:15:00Z", "2026-06-01T13:45:00Z", 0.5, 1.0)
    # every old period is the same, removed or replaced; every new one the same, added or changed
    assert d["count_old"] == d["same"] + d["removed"] + d["replaced"] == 1
    assert d["count_new"] == d["same"] + d["added"] + d["changed"] == 2
    assert d["adds_up"] == "old 1 = 0 same + 0 removed + 1 replaced; new 2 = 0 same + 1 added + 1 changed"
    # the per-period hours and cost sum to the totals
    assert sum(p["hours"] for p in [ch, ad]) == d["totals"]["hours_new"]
    assert sum(p["cost"] for p in [ch, ad]) == d["totals"]["cost_new"]


def test_progress_while_a_staging_run_is_in_flight_says_it_runs_not_a_stale_estimate(app, monkeypatch):
    # QA A3: a periods version writes its share only when a run ends, so mid-run it read "0 % computed, about 1 s
    # left (from its last catch-up)" however long the run had been going
    import threading

    zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(7))
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 74"}, WHO)
    with app.pool.connection() as conn:  # its last catch-up took 1 s
        conn.execute("UPDATE calc_runs SET seconds = 1.0, catchup = 1 WHERE calc_id = ?", (cid,))
    real, go, inside = calc_engine.run_calc, threading.Event(), threading.Event()

    def held(*a, **k):
        inside.set()
        go.wait(20)
        return real(*a, **k)

    monkeypatch.setattr(calc_engine, "run_calc", held)
    th = threading.Thread(target=calc_versions.stage_tick, args=(app, ms(7, 180)), kwargs={"only": cid})
    th.start()
    try:
        assert inside.wait(10)
        time.sleep(1.3)
        p = calc_versions.progress(app, cid, 2)
    finally:
        go.set()
        th.join(30)
    assert p["fraction"] == 0.0 and p["running_s"] >= 1.3
    assert "running for 1 s (its share shows when the run ends)" in p["says"], p["says"]
    assert "about 1 s left" not in p["says"] and p["left_s"] is None  # already longer than the last catch-up
    assert "longer than its last catch-up (1 s)" in p["says"]
    after = calc_versions.progress(app, cid, 2)  # the run ended: no longer running, its time counted
    assert after["running_s"] is None and "running for" not in after["says"] and after["seconds"] >= 1.3


def test_a_rule_diff_reads_equips_points_and_tariffs_once_not_once_a_period(app, monkeypatch):
    # review of QA A7: each period costed alone built its own pricer, re-reading the same records each time
    from baler.single import fault_cost

    zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(7))
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 74"}, WHO)
    calc_engine.tick(app, ms(7, 180))
    calc_engine.tick(app, ms(7, 240))
    made = []
    real = fault_cost.Pricer.__init__

    def counted(self, *a, **k):
        made.append(1)
        real(self, *a, **k)

    monkeypatch.setattr(fault_cost.Pricer, "__init__", counted)
    d = calc_versions.diff(app, cid, 2)
    assert len(d["added_periods"]) + len(d["changed_periods"]) + len(d["changed_periods"][0]["old"]) == 3
    assert len(made) == 3  # one for every period (was one each: 5), one each for the old and new totals


def _half_staged(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    calc_engine.tick(app, now_ms(6))
    with app.pool.connection() as conn:  # as if its runs so far took 10 minutes and got half way
        conn.execute("UPDATE calc_stage_spans SET end_ts = start_ts + (end_ts - start_ts) / 2 WHERE calc_id = ?", (cid,))
        conn.execute("UPDATE calc_stage SET seconds = 600 WHERE calc_id = ? AND version = 2", (cid,))
    return cid


def test_the_time_left_does_not_grow_while_a_run_is_in_flight(app):
    # review of QA A3: the run in flight was counted in the rate though the fraction moves only when it ends,
    # so a run 9 minutes in after 10 minutes for half read "about 19 minutes left"
    cid = _half_staged(app)
    p0 = calc_versions.progress(app, cid, 2)
    assert p0["fraction"] == pytest.approx(0.5, abs=0.02) and p0["left_s"] == pytest.approx(600, rel=0.05)
    key = (id(app), cid, 2)
    calc_versions._RUNNING[key] = [time.time() - 540]
    try:
        p = calc_versions.progress(app, cid, 2)
        assert p["left_s"] == pytest.approx(60, abs=30) and "running for 9 minutes" in p["says"], p
        calc_versions._RUNNING[key] = [time.time() - 700]  # past what the rate gives: no number
        p = calc_versions.progress(app, cid, 2)
        assert p["left_s"] is None and p["says"].endswith("longer than estimated"), p
    finally:
        calc_versions._RUNNING.pop(key, None)


def test_two_staging_runs_of_one_version_in_flight_at_once_are_both_counted(app, monkeypatch):
    # review of QA A3: the staging thread and a tick can run one version at once; the first to end said none ran
    import threading

    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    real, go, inside = calc_engine.run_calc, threading.Event(), threading.Event()

    def first_held(*a, **k):
        if not inside.is_set():
            inside.set()
            go.wait(20)
        return real(*a, **k)

    monkeypatch.setattr(calc_engine, "run_calc", first_held)
    th = threading.Thread(target=calc_versions.stage_tick, args=(app, now_ms(6)), kwargs={"only": cid})
    th.start()
    try:
        assert inside.wait(10)
        time.sleep(1.2)
        calc_versions.stage_tick(app, now_ms(6), only=cid)  # a second run, started and ended meanwhile
        p = calc_versions.progress(app, cid, 2)
    finally:
        go.set()
        th.join(30)
    assert p["running_s"] is not None and p["running_s"] >= 1.2, p  # the first is still in flight, from its start
    assert calc_versions._RUNNING.get((id(app), cid, 2)) is None


def test_an_open_fault_the_new_version_no_longer_finds_is_cleared_with_the_reason(app):
    zat(app, *enumerate([72.0, 76.0, 76.0, 76.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(3))
    [(opened, cleared, _m)] = periods(app, cid)
    assert (opened, cleared) == (at(1), None)  # open, live
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 80"}, WHO)
    calc_engine.tick(app, ms(3, 180))
    calc_engine.tick(app, ms(3, 240))
    calc_versions.accept(app, cid, 2, WHO)
    [(opened, cleared, msg)] = periods(app, cid)
    # cleared where it was judged to (the pass at 12:48 judged as of a lag before: 12:47), not at the wall clock
    assert opened == at(1) and cleared == at(3) + 120 and "cleared: rule changed, version 2" in msg
