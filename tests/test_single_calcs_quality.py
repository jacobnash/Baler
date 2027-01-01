"""Calculations step 4 (todo/calculations-design.md D and E): coverage, members, masking faulted inputs, and
Explain. Every expected value is worked by hand from the readings written here."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import (
    calc_engine,
    calc_explain,
    calc_periods,
    calc_quality,
    calc_versions,
    calcs,
)
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"
TOR = ZoneInfo("America/Toronto")
ZONES = [f"vav{k:02d}" for k in range(1, 22)]  # 21 zones


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        if v is True:
            out[k] = {"_kind": "marker"}
        elif isinstance(v, str) and v.startswith("@"):
            out[k] = {"_kind": "ref", "val": v[1:]}
        else:
            out[k] = v
    return out


def _point(i, equip, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@s1",
                tz="Toronto", **dict.fromkeys(markers, True))


RECS = [
    _rec("s1", site=True, tz="Toronto"),
    _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
    _point("s1.ahu1.dat", "s1.ahu1", "°F", "discharge", "air", "temp", "sensor"),
    _point("s1.ahu1.datsp", "s1.ahu1", "°F", "discharge", "air", "temp", "sp"),
    *[_rec(f"s1.{z}", equip=True, vav=True, siteRef="@s1") for z in ZONES],
    *[_point(f"s1.{z}.zat", f"s1.{z}", "°F", "zone", "air", "temp", "sensor") for z in ZONES],
]
SPREAD_H = {"name": "Spread hourly", "targets": "ahu and equip", "interval": "1h", "fold": "mean", "precision": 2,
            "inputs": {"dat": {"filter": "discharge and air and temp and sensor"},
                       "sp": {"filter": "discharge and air and temp and sp"}},
            "expr": "gap = dat - sp\nresult = gap"}
COMFORT = {"name": "Zone comfort", "shape": "kpi", "targets": 'site and dis=="S1"', "unit": "%",
           "inputs": {"zat": {"all": "zone and air and temp and sensor"}},
           "expr": "h = zat.resample('1h').mean()\nok = (h - 72).abs().le(2).where(h.notna()).mean(axis=1)\n"
                   "result = (ok.resample('1D').mean() * 100).round(2).dropna()"}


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


def ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def out(cid, target):
    return calcs.output_uri(cid, f"urn:equip:haystack:site:{target}")


def stored(app, point_uri):
    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, point_uri)
    return {datetime.fromtimestamp(int(t) / 1000, timezone.utc): float(v) for t, v in zip(ts, vals)}


def quality(app, point_uri):
    with app.pool.connection() as conn:
        return calc_quality.rows(conn, point_uri, 0, 2**62)


def health(app, point, start: datetime, end: datetime, kind="sensor_flat", name="Sensor flatlined"):
    """A sensor-health period, stored as the rules engine stores one (calc_periods._replace)."""
    rid = f"rule-{kind}"
    with app.pool.connection() as conn, conn.transaction():
        if not conn.execute("SELECT 1 FROM rules WHERE id = ?", (rid,)).fetchone():
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, pack_rule) "
                         "VALUES (?, ?, 'point', 'x', 'warning', 1, ?, ?)", (rid, name, time.time(), kind))
        rule = {"id": rid, "name": name, "severity": "warning", "pack_rule": kind}
        a, b = start.timestamp(), end.timestamp()
        calc_periods._replace(app, conn, None, 1, rule, a, b + 1, [[uri(point), a, b, name]], time.time(), True)


def ahu_hour(app, dat=(70.0, 70.0, 80.0, 80.0), skip=()):
    """Every 15 minutes from 10:00: dat 70 until noon, then `dat` at 12:00, 12:15, 12:30 and 12:45 (less the
    indexes in `skip`); sp 70 throughout. The hours before noon are whole; the engine runs at 13:10."""
    before = [T0 - timedelta(minutes=15 * k) for k in range(8, 0, -1)]
    q = [T0 + timedelta(minutes=15 * k) for k in range(4)]
    write(app, "s1.ahu1.dat", *[(t, 70.0) for t in before], *[(t, v) for k, (t, v) in enumerate(zip(q, dat)) if k not in skip])
    write(app, "s1.ahu1.datsp", *[(t, 70.0) for t in before + q])


# ------------------------------------------------------------------ coverage

def test_coverage_is_the_share_of_the_bucket_the_readings_covered_by_their_usual_interval(app):
    # dat every 15 minutes but 12:15 and 12:30 missing: 12:00 covers to 12:15 (its usual interval, sooner than the
    # next reading at 12:45), 12:45 covers to 13:00: 30 of 60 minutes, 0.5. sp is whole, so the hour's coverage
    # (its worst input's) is 0.5: under 0.9, partial. Its value: each input's hourly mean (dat (70 + 80) / 2 = 75,
    # sp 70), then the expression: 5
    ahu_hour(app, skip=(1, 2))
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 5.0
    assert quality(app, out(cid, "s1.ahu1")) == [(ms(T0), 0.5, None, None)]
    s = calc_quality.settings(calcs.get(app, cid)["definition"])
    assert calc_quality.is_partial(0.5, None, None, s)
    assert calc_quality.says(0.5, None, None, s) == "inputs covered 50 %: partial"


def test_a_whole_bucket_keeps_no_quality_row(app):
    ahu_hour(app)
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 5.0  # dat (70 + 70 + 80 + 80) / 4 - 70
    assert quality(app, out(cid, "s1.ahu1")) == []


# ------------------------------------------------------------------ members

def _zones(app, day: datetime, silent: set[str]):
    hours = [(day + timedelta(hours=h)).astimezone(timezone.utc) for h in range(25)]
    for z in ZONES:
        if z not in silent:
            write(app, f"s1.{z}.zat", *[(t, 72.0) for t in hours])
    return hours


@pytest.mark.parametrize(("silent", "ok", "partial"), [(1, 20, False), (12, 9, True)])
def test_members_count_who_reported_and_too_few_make_the_day_partial(app, silent, ok, partial):
    # 21 zones; the silent ones have no reading all day. Members whole: 21 - silent. 20 of 21 is 95 %, over the
    # 0.9 minimum; 9 of 21 is 43 %: partial. The comfort of those reporting is 100 % (all at 72; a silent zone is
    # absent from the hour, not out of band)
    day = datetime(2026, 6, 2, tzinfo=TOR)
    quiet = set(ZONES[:silent])
    _zones(app, day, quiet)
    cid = calcs.save(app, COMFORT, WHO)["id"]
    calc_engine.tick(app, ms(day + timedelta(days=1, hours=2)))
    d0 = day.astimezone(timezone.utc)
    assert stored(app, out(cid, "s1"))[d0] == 100.0
    [(_t, cov, got, n)] = [r for r in quality(app, out(cid, "s1")) if r[0] == ms(d0)]
    assert (cov, got, n) == (None, ok, 21)
    s = calc_quality.settings(calcs.get(app, cid)["definition"])
    assert calc_quality.is_partial(cov, got, n, s) is partial
    assert calc_quality.says(cov, got, n, s, "zones") == f"{ok} of 21 zones" + (": partial" if partial else "")


def test_the_minimum_share_of_members_is_the_calcs_own(app):
    day = datetime(2026, 6, 2, tzinfo=TOR)
    _zones(app, day, set(ZONES[:3]))  # 18 of 21: 86 %
    cid = calcs.save(app, {**COMFORT, "quality": {"min_members": 0.8}}, WHO)["id"]
    calc_engine.tick(app, ms(day + timedelta(days=1, hours=2)))
    [(_t, cov, got, n)] = [r for r in quality(app, out(cid, "s1")) if r[0] == ms(day.astimezone(timezone.utc))]
    s = calc_quality.settings(calcs.get(app, cid)["definition"])
    assert (got, n, calc_quality.is_partial(cov, got, n, s)) == (18, 21, False)  # 86 % over its 80 %
    with pytest.raises(calcs.CalcError, match=r"must report \(quality min_members\) is 0 to 1"):
        calcs.save(app, {**COMFORT, "name": "x", "quality": {"min_members": 2}}, WHO)


def test_a_silent_zone_is_linked_to_its_sensor_fault_in_explain(app):
    day = datetime(2026, 6, 2, tzinfo=TOR)
    _zones(app, day, {"vav07"})
    write(app, "s1.vav07.zat", ((day - timedelta(hours=2)).astimezone(timezone.utc), 72.0))  # last heard at 22:00
    health(app, "s1.vav07.zat", (day - timedelta(hours=1, minutes=30)).astimezone(timezone.utc),
           (day + timedelta(days=1, hours=1)).astimezone(timezone.utc), "sensor_stale", "Sensor not reporting")
    cid = calcs.save(app, COMFORT, WHO)["id"]
    calc_engine.tick(app, ms(day + timedelta(days=1, hours=2)))
    ex = calc_explain.explain(app, cid, "s1", ms(day + timedelta(hours=10)), ms(day + timedelta(days=1, hours=2)))
    q = ex["quality"]
    assert (q["members"], q["of"], q["partial"]) == (20, 21, False)
    [z] = q["short"]
    assert z["dis"] == "S1.VAV07.ZAT" and z["covered"] == 0.0
    assert z["fault"]["name"] == "Sensor not reporting" and z["fault"]["since"] == "2026-06-01T22:30:00-04:00"
    assert z["says"] == "S1.VAV07.ZAT: Sensor not reporting since 2026-06-01T22:30:00-04:00"


# ------------------------------------------------------------------ masking

def test_an_input_in_a_sensor_fault_is_masked_absent_and_counted_missing(app):
    # dat flatlined 12:00 to 12:30: masked. What is left: 12:30 and 12:45 at 80 -> dat's mean 80, less sp 70: 10.
    # Coverage: the readings at 12:00 and 12:15 are absent, so dat covers 12:30 to 13:00: 0.5
    ahu_hour(app)
    health(app, "s1.ahu1.dat", T0, T0 + 30 * M)
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 10.0
    assert quality(app, out(cid, "s1.ahu1")) == [(ms(T0), 0.5, None, None)]


def test_masking_can_be_turned_off_per_calc(app):
    ahu_hour(app)
    health(app, "s1.ahu1.dat", T0, T0 + 30 * M)
    cid = calcs.save(app, {**SPREAD_H, "quality": {"mask_faulted": False}}, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 5.0
    assert quality(app, out(cid, "s1.ahu1")) == []


def test_a_sensor_fault_found_later_recomputes_what_it_masks(app):
    ahu_hour(app)
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 5.0
    health(app, "s1.ahu1.dat", T0, T0 + 30 * M)  # judged afterwards: logged as a masking change
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM dirty_log WHERE mask = 1").fetchone()[0] == 1
    calc_engine.tick(app, ms(T0 + 72 * M))
    assert stored(app, out(cid, "s1.ahu1"))[T0] == 10.0
    assert quality(app, out(cid, "s1.ahu1")) == [(ms(T0), 0.5, None, None)]


def test_a_rule_reading_the_point_does_not_rejudge_for_a_masking_change(app):
    ahu_hour(app)
    health(app, "s1.ahu1.dat", T0, T0 + 30 * M)
    with app.pool.connection() as conn:
        top = conn.execute("SELECT max(id) FROM dirty_log").fetchone()[0]
        pid = conn.point_ids([uri("s1.ahu1.dat")])[uri("s1.ahu1.dat")]
        assert conn.execute("SELECT mask FROM dirty_log WHERE id = ? AND p = ?", (top, pid)).fetchone()[0] == 1
        # the periods engine's own reads of the log (calc_periods._spans, _batched) leave mask rows out
        assert conn.execute("SELECT 1 FROM dirty_log WHERE id > ? AND mask = 0 AND p = ?", (top - 1, pid)).fetchone() is None


# ------------------------------------------------------------------ versions keep their own quality

def test_a_pending_version_keeps_its_own_quality_and_accepting_swaps_it(app):
    ahu_hour(app, skip=(1, 2))
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    live = out(cid, "s1.ahu1")
    saved = calcs.save(app, {**SPREAD_H, "id": cid, "inputs": {**SPREAD_H["inputs"], "dat": {"filter": "discharge and air and temp and sp"}}}, WHO)
    assert saved["state"] == "pending"
    calc_engine.tick(app, ms(T0 + 71 * M))
    calc_engine.tick(app, ms(T0 + 72 * M))
    assert quality(app, calc_engine.stage_uri(cid, 2, live)) == []  # sp - sp: whole
    assert quality(app, live) == [(ms(T0), 0.5, None, None)]
    calc_versions.accept(app, cid, 2, WHO)
    assert quality(app, live) == []
    assert quality(app, calc_engine.stage_uri(cid, 1, live)) == [(ms(T0), 0.5, None, None)]  # kept for a rollback
    calc_versions.rollback(app, cid, 1, WHO)
    assert quality(app, live) == [(ms(T0), 0.5, None, None)]


def test_rejecting_a_version_drops_its_quality(app):
    ahu_hour(app, skip=(1, 2))
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    calcs.save(app, {**SPREAD_H, "id": cid, "expr": "gap = dat - sp + 1\nresult = gap"}, WHO)
    calc_engine.tick(app, ms(T0 + 71 * M))
    assert quality(app, calc_engine.stage_uri(cid, 2, out(cid, "s1.ahu1"))) == [(ms(T0), 0.5, None, None)]
    calc_versions.reject(app, cid, 2, WHO)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calc_quality WHERE uri LIKE 'urn:calcstage:%'").fetchone()[0] == 0


# ------------------------------------------------------------------ Explain

def test_explain_a_sample_gives_bound_points_inputs_steps_result_coverage_and_masks(app):
    ahu_hour(app)
    health(app, "s1.ahu1.dat", T0, T0 + 30 * M)
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    ex = calc_explain.explain(app, cid, "s1.ahu1", ms(T0 + 20 * M), ms(T0 + 70 * M))
    assert ex["calc"]["expr"] == SPREAD_H["expr"] and ex["calc"]["version"] == 1
    assert ex["bound"] == {"dat": uri("s1.ahu1.dat"), "sp": uri("s1.ahu1.datsp")}
    assert (ex["span"]["start"], ex["span"]["end"]) == ("2026-06-01T08:00:00-04:00", "2026-06-01T09:00:00-04:00")
    raw = {t: v for t, v in ex["inputs"]["dat"]}
    assert raw[ms(T0)] is None and raw[ms(T0 + 15 * M)] is None and raw[ms(T0 + 30 * M)] == 80.0  # masked: absent
    assert [v for _t, v in ex["steps"]["gap"]] == [10.0]  # the hour's frame: mean of what is left
    assert ex["result"]["value"] == 10.0 and ex["stored"] == [{"at": "2026-06-01T08:00:00-04:00", "value": 10.0}]
    [m] = ex["masked"]
    assert (m["fault"], m["start"], m["end"], m["applied"]) == (
        "Sensor flatlined", "2026-06-01T08:00:00-04:00", "2026-06-01T08:30:00-04:00", True)
    q = ex["quality"]
    assert (q["inputs"], q["coverage"], q["partial"]) == ({"dat": 0.5, "sp": 1.0}, 0.5, True)
    assert q["stored"] == {"coverage": 0.5, "members": None, "of": None}


def test_explain_a_fault_period(app):
    write(app, "s1.vav03.zat", *[(T0 + k * 5 * M, 72.0 + k) for k in range(13)])
    health(app, "s1.vav03.zat", T0 + 10 * M, T0 + 40 * M, "sensor_temp_range", "Temperature reading impossible")
    cid = calcs.save(app, {"name": "Zone too warm", "shape": "periods", "form": "frame",
                           "targets": "zone and air and temp and sensor", "expr": "held(his.gt(75), 10)",
                           "lookback_min": 60}, WHO)["id"]
    with app.pool.connection() as conn, conn.transaction():
        rule = calc_periods.rule_of(cid, calcs.get(app, cid)["definition"])
        a, b = (T0 + 25 * M).timestamp(), (T0 + 55 * M).timestamp()
        calc_periods._replace(app, conn, cid, 1, rule, a, b + 1, [[uri("s1.vav03.zat"), a, b, "Zone too warm"]], time.time(), True)
        pid = conn.execute("SELECT id FROM alarms WHERE calc_id = ?", (cid,)).fetchone()[0]
    ex = calc_explain.explain_period(app, cid, pid)
    assert ex["period"]["hours"] == 0.5 and ex["period"]["start"] == "2026-06-01T08:25:00-04:00"
    assert ex["readings"]["from"] == "2026-06-01T07:25:00-04:00" and ex["readings"]["count"] == 12  # 12:00 to 12:55, the reading it cleared on included
    assert [f["fault"] for f in ex["faults"]] == ["Temperature reading impossible"]
    with pytest.raises(calcs.CalcError, match="no period"):
        calc_explain.explain_period(app, cid, pid + 99)


def test_the_explain_and_quality_routes_keep_to_roles_and_refuse_bad_input(app):
    import threading

    import requests

    from baler.single.app import make_server

    ahu_hour(app, skip=(1, 2))
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + 70 * M))
    for role in ("admin", "viewer"):
        app.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        def hdr(who):
            t = requests.post(base + "/auth/login", json={"email": who, "password": "correct-horse-9"}).json()["token"]
            return {"Authorization": "Bearer " + t}
        a, v = hdr("admin@example.com"), hdr("viewer@example.com")
        at = "2026-06-01T12:20:00Z"
        r = requests.get(f"{base}/calcs/{cid}/explain", params={"target": "s1.ahu1", "at": at}, headers=a)
        assert r.status_code == 200 and r.json()["quality"]["coverage"] == 0.5 and "expr" in r.json()["calc"]
        r = requests.get(f"{base}/calcs/{cid}/explain", params={"target": "s1.ahu1", "at": at}, headers=v)
        assert r.status_code == 200 and "expr" not in r.json()["calc"] and "steps" not in r.json()
        assert requests.get(f"{base}/calcs/{cid}/explain", params={"at": at}).status_code == 401
        for bad in ({"target": "s1.ahu1", "at": "abc"}, {"target": "s1.ahu1"}, {"period": "x"},
                    {"period": "999"}, {"target": "s1.ahu1", "at": "1e99"}):  # a series calc has no periods
            r = requests.get(f"{base}/calcs/{cid}/explain", params=bad, headers=a)
            assert r.status_code == 400, (bad, r.status_code, r.text)
        r = requests.get(f"{base}/calcs/{cid}/explain", params={"target": "nope", "at": at}, headers=a)
        assert r.status_code == 404, r.text  # QA A11: a target it doesn't compute is not there
        assert requests.get(f"{base}/calcs/999/explain", params={"at": at}, headers=a).status_code == 404
        r = requests.get(f"{base}/calcs/{cid}/quality", params={"start": "2026-06-01", "end": "2026-06-02"}, headers=a)
        [t] = r.json()["targets"]
        assert (t["imperfect"], t["partial"], t["samples"][0]["says"]) == (1, 1, "inputs covered 50 %: partial")
        r = requests.get(f"{base}/calcs/{cid}/quality", params={"start": "2026-06-02", "end": "2026-06-01"}, headers=a)
        assert r.status_code == 400
    finally:
        srv.shutdown()


def test_an_input_that_changes_its_interval_is_judged_by_the_interval_it_had_at_the_time(app):
    # dat and sp every 15 minutes for a day, then every minute for two days (more one-minute readings than
    # 15-minute ones). Each hour is whole either way: no quality row. Judged by one median over the whole read
    # (one minute), each 15-minute hour would be 4 of 60 minutes covered, 0.07
    t15 = [T0 - timedelta(days=1) + timedelta(minutes=15 * k) for k in range(96)]
    t1 = [T0 + timedelta(minutes=k) for k in range(2 * 1440)]
    for p in ("s1.ahu1.dat", "s1.ahu1.datsp"):
        write(app, p, *[(t, 70.0) for t in t15 + t1])
    cid = calcs.save(app, SPREAD_H, WHO)["id"]
    calc_engine.tick(app, ms(T0 + timedelta(days=2)))
    assert len(stored(app, out(cid, "s1.ahu1"))) == 72
    assert quality(app, out(cid, "s1.ahu1")) == []


def test_a_member_counts_only_from_its_first_reading(app):
    # vav21 is installed on the second day: on the first it isn't a member yet (20 of 20, whole, no row); on the
    # second it reports with the others (21 of 21, whole)
    day = datetime(2026, 6, 2, tzinfo=TOR)
    hours = [(day + timedelta(hours=h)).astimezone(timezone.utc) for h in range(49)]
    for z in ZONES:
        write(app, f"s1.{z}.zat", *[(t, 72.0) for t in (hours[24:] if z == "vav21" else hours)])
    cid = calcs.save(app, COMFORT, WHO)["id"]
    calc_engine.tick(app, ms(day + timedelta(days=2, hours=2)))
    assert len(stored(app, out(cid, "s1"))) == 2
    assert quality(app, out(cid, "s1")) == []
