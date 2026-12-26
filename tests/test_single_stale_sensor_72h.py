"""#424: "Sensor not reporting" on a dead sensor stays open for as long as the sensor is silent, and closes only
when a reading arrives; the unit's health says the same for the whole time.

The issue saw the live alarm close about a day after it opened (and a sensor with gaps close and reopen): the
stale-sensor rule read the point's history from a fixed window back from the frame, so once the last reading left
it the point had no readings there and was not judged, never "not reporting" (the code the issue was filed on read
24 h back; a later one read 60 h past the reading's allowance and closed at 85 h). Main reads a point's last
readings however old (alarms._input, history.samples_before), so the sensor_stale tests here pass on main: they
are #424's acceptance and guard it. The last, stale(), made the same mistake on main (no reading in the frame
read as no fault) and fails before its fix."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from test_rule_engine_review import (
    _G_SITE,
    U,
    _pt,
    _ref,
    _rule,
    _short,
    _steps,
    _unit_app,
    dataset,
)

UTC = timezone.utc
NOW = datetime(2026, 3, 22, 12, 0, tzinfo=UTC)  # the dead sensor's last reading
Q = timedelta(minutes=15)
HOURS = 72
ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}


def _site(tmp_path, dead_series, alive_until=NOW + timedelta(hours=HOURS)):
    """Two AHUs, each on a site of its own: `dead.dat` with `dead_series`, `alive.dat` reporting every 15 minutes
    to `alive_until` (a neighbour in the same rule's frames)."""
    return _unit_app(tmp_path, {
        "dead": ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {}, dead_series)]),
        "alive": ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                           _steps(alive_until, alive_until, Q, 55.0, hours=24 + HOURS))]),
    }, NOW)


def _calc(a):
    from baler.single import alarms, calc_periods, rule_packs

    rule_packs.apply(a, ["sensor_stale"], backfill_days=0)
    rule = next(r for r in alarms.rules(a) if r.get("pack_rule") == "sensor_stale")
    return calc_periods.migrate_rule(a, rule, "admin@example.com", now=NOW.timestamp() - 86400)


def _alarms(a, cid, point="dead.dat"):
    with a.pool.connection() as conn:
        return [(o, c) for u, o, c in conn.execute("SELECT point_uri, opened_at, cleared_at FROM alarms WHERE "
                                                   "calc_id = ? ORDER BY opened_at", (cid,)) if _short(u) == point]


def _unit_state(a, e, at):
    from baler.single import findings_morning as fm

    m = fm.morning(a, ADMIN, f"urn:equip:haystack:site:{e}.site", at.timestamp(), record=False)
    [u] = [u for u in m["units"] if u["equip"].endswith(f":{e}")]
    return u


def test_a_sensor_silent_72_hours_has_one_alarm_open_the_whole_time_live_and_the_unit_agrees(tmp_path):
    """The engine ticked every hour for 72 hours after the sensor's last reading: one alarm, opened when its
    reading stopped being valid (2 h, validity's floor, for a 15-minute point), never cleared; the unit reads "not
    reporting" at every tick from then on. Then a reading arrives: the alarm closes at it, once."""
    from baler.single import calc_engine
    from baler.single import history as hist

    a = _site(tmp_path, _steps(NOW, NOW, Q, 55.0, hours=24))
    try:
        cid = _calc(a)
        t = NOW
        while t <= NOW + timedelta(hours=HOURS):
            calc_engine.tick(a, int(t.timestamp() * 1000))
            got = _alarms(a, cid)
            if t - NOW >= timedelta(hours=3):
                assert len(got) == 1 and got[0][1] is None, (t - NOW, got)
                assert got[0][0] == pytest.approx(NOW.timestamp() + 2 * 3600, abs=900), got
                u = _unit_state(a, "dead", t)
                assert u["state"] == "not_reporting" and u["went_quiet"], (t - NOW, u)
                assert _unit_state(a, "alive", t)["state"] != "not_reporting", t - NOW
            elif t - NOW < timedelta(hours=2):
                assert not got, (t - NOW, got)
            t += timedelta(hours=1)
        back = NOW + timedelta(hours=HOURS, minutes=10)
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(U + "dead.dat", 55.0, back, "°F")])
        calc_engine.tick(a, int((back + timedelta(minutes=20)).timestamp() * 1000))
        got = _alarms(a, cid)
        assert len(got) == 1 and got[0][1] is not None, got
        assert got[0][1] == pytest.approx(back.timestamp(), abs=900), (got, back.timestamp())
    finally:
        a.close()


def test_a_sensor_silent_72_hours_is_one_period_in_a_replay_over_history(tmp_path):
    """The same 72 hours judged afresh over history (alarms.replay, as a backfill or a calc's catch-up does): one
    period, from 2 h after the last reading to the end; and live at every 6 hours, the rule finds it each time."""
    from baler.single import alarms

    a = _site(tmp_path, _steps(NOW, NOW, Q, 55.0, hours=24))
    end = NOW + timedelta(hours=HOURS)
    try:
        res = alarms.replay(a, _rule("sensor_stale"), (NOW - timedelta(hours=6)).timestamp(), end.timestamp(),
                            step_s=900)
        assert res["ok"], res
        mine = [(x, y) for p, x, y, _m in res["intervals"] if _short(p) == "dead.dat"]
        assert mine == [(pytest.approx(NOW.timestamp() + 2 * 3600, abs=900), end.timestamp())], mine
        assert not [p for p, *_ in res["intervals"] if _short(p) == "alive.dat"], res["intervals"]
        # and past 72 h: a frame that read validity's history from a window back (60 h past a reading's allowance)
        # called the point "learning its reporting rate" from 85 h and closed the alarm
        for h in [*range(3, HOURS + 1, 6), 90, 24 * 7, 24 * 30]:
            got = alarms.evaluate(a, _rule("sensor_stale"), now=NOW + timedelta(hours=h))
            want = {"dead.dat"} if h <= HOURS else {"dead.dat", "alive.dat"}  # (the neighbour stops at 72 h)
            assert {_short(p) for p in got["matches"]} == want, (h, got["matches"], got["not_judged"])
    finally:
        a.close()


def test_a_three_hour_gap_then_data_is_one_alarm_that_closes_when_data_arrives(tmp_path):
    """Readings every 15 minutes, none for 3 hours, then every 15 minutes again: one period live and in a replay,
    from 2 h into the gap to the first reading after it."""
    from baler.single import alarms, calc_engine

    back = NOW + timedelta(hours=3)
    series = _steps(NOW, NOW, Q, 55.0, hours=24) + [(t, 55.0) for t, _ in _steps(back + timedelta(hours=24), back
                                                                                  + timedelta(hours=24), Q, 0,
                                                                                  hours=24)]
    a = _site(tmp_path, series)
    try:
        cid = _calc(a)
        t = NOW
        while t <= NOW + timedelta(hours=12):
            calc_engine.tick(a, int(t.timestamp() * 1000))
            t += timedelta(minutes=30)
        assert _alarms(a, cid) == [(pytest.approx(NOW.timestamp() + 2 * 3600, abs=900),
                                    pytest.approx(back.timestamp(), abs=900))], _alarms(a, cid)
        res = alarms.replay(a, _rule("sensor_stale"), (NOW - timedelta(hours=6)).timestamp(),
                            (NOW + timedelta(hours=12)).timestamp(), step_s=900)
        mine = [(x, y) for p, x, y, _m in res["intervals"] if _short(p) == "dead.dat"]
        assert mine == [(pytest.approx(NOW.timestamp() + 2 * 3600, abs=900), pytest.approx(back.timestamp(),
                                                                                            abs=900))], mine
    finally:
        a.close()


def test_a_sensor_that_never_reported_is_not_judged_never_an_alarm_and_its_unit_says_no_readings(tmp_path):
    """What today does with a sensor that has no history at all (unchanged by #424): the rule does not judge it
    (reason "no readings"), live or replayed, and opens no alarm (nothing says it ever worked, or that it exists
    yet); its unit reads not reporting, "no readings stored"."""
    from baler.single import alarms

    a = _site(tmp_path, [])
    try:
        live = alarms.evaluate(a, _rule("sensor_stale"), now=NOW + timedelta(hours=HOURS))
        assert not live["matches"], live["matches"]
        nj = {_short(p): x for p, x in live["not_judged"].items()}
        assert nj.get("dead.dat", {}).get("now") and nj["dead.dat"]["reason"] == "no readings", nj
        res = alarms.replay(a, _rule("sensor_stale"), NOW.timestamp(), (NOW + timedelta(hours=HOURS)).timestamp(),
                            step_s=900)
        assert not [p for p, *_ in res["intervals"] if _short(p) == "dead.dat"], res["intervals"]
        u = _unit_state(a, "dead", NOW + timedelta(hours=HOURS))
        assert u["state"] == "not_reporting" and not u["went_quiet"] and "no readings" in u["words"], u
    finally:
        a.close()


def test_a_sensor_silent_30_days_across_an_engine_restart_keeps_one_alarm_open(tmp_path):
    """The engine restarted mid-silence (a new App on the same data directory, at 30 h) and ticked on to 30 days
    (hourly to 96 h, then every 6 hours): the dead sensor, beside one still reporting, keeps its one alarm open the
    whole time; a reading at the end closes it, once; a replay of the 30 days gives the same one period."""
    import gc

    from baler.haystack_import import import_records
    from baler.single import alarms, calc_engine
    from baler.single import history as hist
    from baler.single.app import App

    days = 30
    end = NOW + timedelta(days=days)
    recs = [{**_G_SITE, "id": _ref("s"), "dis": "s"},
            {"id": _ref("e"), "dis": "e", "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("s")},
            _pt("e.dead", "e", "discharge air temp sensor", "°F", siteRef=_ref("s")),
            _pt("e.alive", "e", "discharge air temp sensor", "°F", siteRef=_ref("s"))]
    rows = [(U + "e.dead", 55.0, t, "°F") for t, _ in _steps(NOW, NOW, Q, 55.0, hours=24)]
    rows += [(U + "e.alive", 55.0, t, "°F") for t, _ in _steps(end, end, Q, 55.0, hours=24 + 24 * days)]
    d = tmp_path / "data"
    a = App(d)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        with a.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        cid = _calc(a)
        t, restarted = NOW, False
        while t <= end:
            if not restarted and t >= NOW + timedelta(hours=30):
                a.close()
                a.store.store = None  # (the graph's file lock goes with its last reference)
                a = None
                gc.collect()
                a = App(d)
                restarted = True
            calc_engine.tick(a, int(t.timestamp() * 1000))
            got = _alarms(a, cid, "e.dead")
            if t - NOW >= timedelta(hours=3):
                assert len(got) == 1 and got[0][1] is None, (t - NOW, got)
            assert not _alarms(a, cid, "e.alive"), t - NOW
            t += timedelta(hours=1) if t < NOW + timedelta(hours=96) else timedelta(hours=6)
        assert restarted
        opened = _alarms(a, cid, "e.dead")[0][0]
        assert opened == pytest.approx(NOW.timestamp() + 2 * 3600, abs=900), opened
        res = alarms.replay(a, _rule("sensor_stale"), (NOW - timedelta(hours=6)).timestamp(), end.timestamp(),
                            step_s=900)
        assert [(x, y) for p, x, y, _m in res["intervals"] if _short(p) == "e.dead"] == [
            (pytest.approx(opened, abs=900), end.timestamp())]  # (the replay judges every 15 min, the engine every 5)
        back = end + timedelta(minutes=10)
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(U + "e.dead", 55.0, back, "°F")])
        calc_engine.tick(a, int((back + timedelta(minutes=20)).timestamp() * 1000))
        got = _alarms(a, cid, "e.dead")
        assert len(got) == 1 and got[0][1] == pytest.approx(back.timestamp(), abs=900), got
    finally:
        if a is not None:
            a.close()


# ------------------------------------------------------------------ the same mistake in stale() (fixed with #424)

def test_stale_finds_a_point_quiet_since_before_the_frame_live_and_replayed(tmp_path):
    """stale(m), a frame helper a person's rule may use: it was judged only at rows of the frame, so a point with no
    reading in the frame (alone in it, or every point of it quiet) was never stale, and live it was judged at the
    last row of any point, not now. Now it is judged at the frame's end and, replayed, every step, from the point's
    last reading however old."""
    from baler.single import alarms

    a = _site(tmp_path, _steps(NOW, NOW, Q, 55.0, hours=24), alive_until=NOW)  # both quiet from NOW
    rule = {"id": "st", "form": "frame", "name": "stale", "filter": "discharge and air and temp and sensor",
            "lookback_min": 60, "code": "stale(60)", "severity": "info"}
    try:
        for h in (2, 30, HOURS):
            got = alarms.evaluate(a, rule, now=NOW + timedelta(hours=h))
            assert got["ok"] and {_short(p) for p in got["matches"]} == {"dead.dat", "alive.dat"}, (h, got)
        got = alarms.evaluate(a, rule, now=NOW + timedelta(minutes=30))
        assert not got["matches"], got["matches"]
        res = alarms.replay(a, rule, NOW.timestamp(), (NOW + timedelta(hours=HOURS)).timestamp(), step_s=900)
        mine = sorted((_short(p), x, y) for p, x, y, _m in res["intervals"])
        end = (NOW + timedelta(hours=HOURS)).timestamp()
        assert mine == [(p, pytest.approx(NOW.timestamp() + 3600, abs=900), end)
                        for p in ("alive.dat", "dead.dat")], mine
    finally:
        a.close()
