"""#474: a sensor stuck at one value has one name, "Stuck", on every page, distinct from "not reporting": it reports,
and its value can't be trusted. One function decides it (point_status.stuck) and every surface reads it. Each test
names what it holds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

U = "urn:point:haystack/site/"
PW = "correct-horse-9"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i)}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _pt(i, equip, kind, *markers, unit=None, dis=None):
    return _rec(i, point=True, his=True, kind=kind, equipRef="@" + equip, siteRef="@s", tz="Toronto",
                **({"unit": unit} if unit else {}), **dict.fromkeys(markers, True), dis=dis or i)


RECS = [_rec("s", site=True, tz="Toronto", dis="Boston store"),
        _rec("s.rtu1", equip=True, rtu=True, siteRef="@s", dis="RTU-1"),
        _rec("s.mtr", equip=True, meter=True, elec=True, siteRef="@s", dis="Main meter"),
        _pt("s.rtu1.zt", "s.rtu1", "Number", "zone", "air", "temp", "sensor", unit="°C", dis="RTU-1 zone temp"),
        _pt("s.rtu1.dat", "s.rtu1", "Number", "discharge", "air", "temp", "sensor", unit="°C", dis="RTU-1 DAT"),
        _pt("s.rtu1.ztsp", "s.rtu1", "Number", "zone", "air", "temp", "sp", unit="°C", dis="RTU-1 zone setpoint"),
        _pt("s.rtu1.dmp", "s.rtu1", "Number", "damper", "cmd", unit="%", dis="RTU-1 damper command"),
        _pt("s.rtu1.fan", "s.rtu1", "Bool", "fan", "run", "sensor", dis="RTU-1 fan status"),
        _pt("s.rtu1.mode", "s.rtu1", "Str", "mode", "sensor", dis="RTU-1 mode"),
        _pt("s.rtu1.rh", "s.rtu1", "Number", "zone", "humidity", "sensor", unit="%RH", dis="RTU-1 humidity"),
        _rec("s.fcu1", equip=True, fcu=True, siteRef="@s", dis="FCU-1"),
        _pt("s.fcu1.co2", "s.fcu1", "Number", "zone", "co2", "sensor", unit="ppm", dis="FCU-1 CO2"),
        _pt("s.mtr.kw", "s.mtr", "Number", "elec", "power", "sensor", unit="kW", dis="Main meter kW"),
        _pt("s.mtr.kwh", "s.mtr", "Number", "elec", "energy", "sensor", unit="kWh", dis="Main meter kWh")]


def _series(end, hours, step_min, value):
    out, t = [], end - timedelta(hours=hours)
    while t <= end:
        out.append((t, value(t)))
        t += timedelta(minutes=step_min)
    return out


@pytest.fixture
def site(tmp_path):
    """Eight hours of readings to now: the zone temperature stuck at 21.4 °C; the discharge air moving; a setpoint,
    a command, an on/off and an enum point holding one value; a meter reading 0 all night and its energy register
    holding still (nothing used); a humidity sensor read
    only hourly (too few readings to tell); a CO2 sensor stuck, then silent for five hours (not reporting). The
    rule packs' "Sensor flatlined" and "Sensor not reporting" are switched on and the rules loop runs once."""
    from baler.haystack_import import import_records
    from baler.single import alarms, rule_packs
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    a.accounts.create_user("admin@example.com", PW, "admin")
    end = datetime.fromtimestamp(datetime.now(UTC).timestamp() // 300 * 300, UTC)
    series = {"s.rtu1.zt": _series(end, 8, 5, lambda t: 21.4),
              "s.rtu1.dat": _series(end, 8, 5, lambda t: 14.0 + (t.minute % 7) / 10),
              "s.rtu1.ztsp": _series(end, 8, 5, lambda t: 21.0),
              "s.rtu1.dmp": _series(end, 8, 5, lambda t: 30.0),
              "s.rtu1.fan": _series(end, 8, 5, lambda t: True),
              "s.rtu1.mode": _series(end, 8, 5, lambda t: "cool"),
              "s.rtu1.rh": _series(end, 8, 60, lambda t: 40.0),
              "s.mtr.kw": _series(end, 8, 5, lambda t: 0.0),
              "s.mtr.kwh": _series(end, 8, 5, lambda t: 48213.0),  # a register holding still overnight
              "s.fcu1.co2": _series(end - timedelta(hours=5), 8, 5, lambda t: 412.0)}
    with a.pool.connection() as conn:
        hist.write_point_values(conn, [(U + p, v, t, None) for p, vs in series.items() for t, v in vs])
    rule_packs.apply(a, ["sensor_flat", "sensor_stale"], backfill_days=0)
    with a.pool.connection() as conn:  # two checks about RTUs: one reads the stuck zone temperature, one the DAT
        for rid, name, flt in (("r-zt", "RTU zone too hot", "zone and air and temp"),
                               ("r-dat", "RTU discharge too hot", "discharge and air and temp")):
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, enabled) VALUES (?, ?, ?, ?, 0, 1)",
                         (rid, name, f"point and his and sensor and {flt} and equipRef->rtu", "his.gt(40)"))
    alarms.evaluate_all(a)
    yield a
    a.close()


def test_one_function_says_which_points_are_stuck_and_leaves_out_what_holds_a_value_legitimately(site):
    """The rule: an open "Sensor flatlined" alarm (its own test over the point's readings: a numeric sensor, 6 h
    across at least 12 readings, not held at 0), on a numeric sensor that is no setpoint, command or writable point,
    reading now, not 0. A setpoint, a command, an on/off point, an enum point, a meter at 0 overnight, a point with
    too few readings and a point not reporting are never stuck."""
    from baler.single import point_status

    got = point_status.stuck(site)
    assert set(got) == {U + "s.rtu1.zt"}, sorted(got)
    z = got[U + "s.rtu1.zt"]
    assert z["value"] == 21.4 and z["unit"] == "°C" and z["words"].startswith("Stuck at 21.4 °C "), z
    assert " since " in z["words"] or " found " in z["words"], z


def test_an_alarm_on_a_setpoint_command_or_zero_reading_is_still_not_stuck(site):
    """A person's copy of the rule over another filter could open one on a setpoint or a command: the one function
    still never calls it stuck (its record), nor a value held at 0."""
    from baler.single import point_status

    rid = next(iter(point_status.stuck_rules(site)))
    with site.pool.connection() as conn:
        for p in ("s.rtu1.ztsp", "s.rtu1.dmp", "s.mtr.kw", "s.rtu1.fan", "s.rtu1.mode"):
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                         (rid, U + p, "m", "info", datetime.now(UTC).timestamp() - 3600))
    assert set(point_status.stuck(site, now=datetime.now(UTC).timestamp())) == {U + "s.rtu1.zt"}


def test_a_point_not_reporting_is_never_called_stuck_and_a_stuck_one_is_never_not_reporting(site):
    from baler.single import findings as fx
    from baler.single import point_status

    now = datetime.now(UTC).timestamp()
    rep = fx.reporting(site, now)
    assert U + "s.fcu1.co2" in rep["stale"] and U + "s.fcu1.co2" not in point_status.stuck(site, now)
    assert U + "s.rtu1.zt" not in rep["stale"] and U + "s.rtu1.zt" in point_status.stuck(site, now)


def test_the_point_page_says_stuck_not_reporting(site, monkeypatch):
    """The point's page reads curStatus/curErr (point_status' overlay): "fault", "stuck at 21.4 °C since ...", never
    "ok" (which the page words "Reporting"); a point not reporting stays "stale"."""
    from baler import haystack_api as ha
    from baler.single import point_status

    monkeypatch.setattr(point_status, "TTL", 0.0)  # each read sees the rules' latest alarms

    recs = {ha.ref_to_uri(r["id"].id): r for r in site.backend.read_ids(
        [oh.Ref(ha.uri_to_ref(U + p)) for p in ("s.rtu1.zt", "s.rtu1.dat", "s.fcu1.co2")])}
    zt = recs[U + "s.rtu1.zt"]
    assert zt["curStatus"] == "fault" and str(zt["curErr"]).startswith("stuck at 21.4 °C "), dict(zt)
    assert recs[U + "s.fcu1.co2"]["curStatus"] == "stale"
    assert recs[U + "s.rtu1.dat"]["curStatus"] != "fault"


def test_the_page_words_stuck_in_one_name(site):
    """app.js pointStatus: a "fault" whose curErr says stuck reads "Stuck at ..." (warn), never "Reporting"."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    from baler.single import point_status

    js = (Path(point_status.__file__).parent / "static" / "app.js").read_text()
    a = js.index("  function pointStatus(r) {")
    fn = js[a:js.index("\n  }\n", a) + 4]
    if not shutil.which("node"):
        pytest.skip("needs node to run the page's function")
    harness = ("const el = {}; const $ = () => el; const BalerChart = { parse: () => Date.now() - 240000 };\n" + fn +
               "\nconst out = [];\nfor (const r of %s) { pointStatus(r); out.push([el.className, el.textContent]); }\n"
               "console.log(JSON.stringify(out));\n") % json.dumps([
                   {"curStatus": "fault", "curErr": "stuck at 21.4 °C since 2026-12-24 07:42 EST", "hisEnd": {"val": "x"}},
                   {"curStatus": "ok", "hisEnd": {"val": "x"}},
                   {"curStatus": "stale", "curErr": "not reporting since 2026-12-24 07:42 EST", "hisEnd": {"val": "x"}}])
    out = json.loads(subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=True).stdout)
    assert out[0][1].startswith("⚠ Stuck at 21.4 °C since 2026-12-24 07:42 EST") and "Reporting ·" not in out[0][1]
    assert "point-stuck" in out[0][0] and "Not reporting" not in out[0][1], out[0]
    assert out[1][1].startswith("Reporting · last reading") and out[2][1].startswith("⚠ Not reporting")


def test_the_finding_says_stuck_not_not_reporting(site):
    """The "Sensor flatlined" finding (a data item) says "Stuck at 21.4 °C since ...", as the point page does."""
    from baler.scope import EVERYTHING
    from baler.single import findings as fx
    from baler.single import point_status

    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    fs = [f for f in fx.listing(site, EVERYTHING, state="all", now=now) if "Sensor flatlined" in f["title"]
          and f["subject"] == RTU]
    assert len(fs) == 1, [(f["title"], f["state_word"]) for f in fx.listing(site, EVERYTHING, state="all", now=now)]
    f = fs[0]
    assert f["state_word"] == point_status.stuck(site, now)[U + "s.rtu1.zt"]["words"], f["state_word"]
    assert "Not reporting" not in f["state_word"] and f["state_word"].startswith("Stuck at 21.4 °C")


ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com", "kind": "user"}
SITE_URI = "urn:equip:haystack:site:s"
RTU = "urn:equip:haystack:site:s.rtu1"


def test_one_stuck_sensor_reads_stuck_on_the_point_page_the_finding_today_and_alarms(site, monkeypatch):
    """One stuck zone temperature, every surface: the point page and the finding say "Stuck at 21.4 °C"; Today and
    Alarms say of RTU-1 that the check reading it was not checked ("sensor stuck: RTU-1 zone temp"), so RTU-1 is
    partly checked (its DAT check ran), never Healthy or fully checked, and never counted as not reporting. The
    counts agree and add up to the units."""
    from baler import haystack_api as ha
    from baler.scope import EVERYTHING
    from baler.single import faults, point_status
    from baler.single import findings as fx
    from baler.single import findings_morning as fm

    monkeypatch.setattr(point_status, "TTL", 0.0)
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    zt = site.backend.read_ids([oh.Ref(ha.uri_to_ref(U + "s.rtu1.zt"))])[0]
    assert zt["curStatus"] == "fault" and str(zt["curErr"]).startswith("stuck at 21.4 °C ")  # the point page
    f = next(f for f in fx.listing(site, EVERYTHING, state="all", now=now) if "Sensor flatlined" in f["title"]
             and f["subject"] == RTU)
    assert f["state_word"].startswith("Stuck at 21.4 °C")  # the finding

    today = fm.morning(site, ADMIN, SITE_URI, now, record=False)
    t_rtu = next(u for u in today["units"] if u["equip"] == RTU)
    assert t_rtu["state"] == "partly_checked" and not t_rtu["fully_checked"], t_rtu
    assert "RTU zone too hot: sensor stuck: RTU-1 zone temp" in t_rtu["words"], t_rtu["words"]
    assert [x["code"] for x in t_rtu["not_checked"]] == ["sensor_stuck"]
    # not reporting: FCU-1 (its CO2 went silent) only, never the stuck sensor's unit
    assert today["health"]["not_reporting"] == 1 and "1 partly checked" in today["health"]["words"], today["health"]

    al = faults.judgement(site, [], now=now)
    a_rtu = next(u for u in al["equips"] if u["equip"] == RTU)
    assert (a_rtu["state"], a_rtu["fully_checked"]) == (t_rtu["state"], False), a_rtu  # Alarms says the same
    assert any("sensor stuck: RTU-1 zone temp" in x["reason"] and "RTU zone too hot" in str(x["rules"])
               for x in a_rtu["not_judged"]), a_rtu["not_judged"]
    by = al["by_site"][SITE_URI]["units"]
    assert by == {k: v for k, v in today["totals"].items() if k in by}, (by, today["totals"])
    assert sum(by.values()) == today["totals"]["units"] == today["health"]["units"]


def test_without_the_stuck_sensor_the_same_unit_is_healthy_the_one_intended_difference(site):
    """#474 changes a unit's state only where a check it counts on read a stuck sensor: RTU-1 judged as if nothing
    were stuck is Healthy and fully checked; with its zone temperature stuck, partly checked. Every other unit
    reads the same either way."""
    from baler.single import findings as fx
    from baler.single import unit_health

    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    ctx = unit_health.estate(site, now)
    tz = fx.site_tz(site, SITE_URI)
    got = {u["equip"]: u for u in unit_health.units(site, SITE_URI, ctx["findings"], ctx["rep"], now, tz, ctx)}
    was = {u["equip"]: u for u in unit_health.units(site, SITE_URI, ctx["findings"], ctx["rep"], now, tz,
                                                    {**ctx, "stuck": {}})}
    assert (was[RTU]["state"], was[RTU]["fully_checked"]) == ("healthy", True), was[RTU]["words"]
    assert (got[RTU]["state"], got[RTU]["fully_checked"]) == ("partly_checked", False), got[RTU]["words"]
    assert {e: u["state"] for e, u in got.items() if e != RTU} == {e: u["state"] for e, u in was.items() if e != RTU}


# ---------------------------------------------------------------- review round 1 (H1, H2, H3, M2, L2)

def _rtu(site, now):
    from baler.single import findings as fx
    from baler.single import unit_health

    ctx = unit_health.estate(site, now)
    units = unit_health.units(site, SITE_URI, ctx["findings"], ctx["rep"], now, fx.site_tz(site, SITE_URI), ctx)
    return next(u for u in units if u["equip"] == RTU)


def _finding(site, now, equip):
    """The "Sensor flatlined" finding on a unit (one per unit and rule, over its points)."""
    from baler.scope import EVERYTHING
    from baler.single import findings as fx

    return next(f for f in fx.listing(site, EVERYTHING, state="all", now=now) if "Sensor flatlined" in f["title"]
                and f["subject"] == equip)


def _status(site, point):
    from baler import haystack_api as ha

    r = site.backend.read_ids([oh.Ref(ha.uri_to_ref(U + point))])[0]
    return r["curStatus"], r.get("curErr")


def test_a_check_that_reads_a_stuck_sensor_beside_its_target_is_not_run(site):
    """H1: a check whose target is the discharge air but which reads the stuck zone temperature beside it (sib())
    is not run on RTU-1 ("sensor stuck: RTU-1 zone temp"): every point a check reads counts, not its targets only."""
    from baler.single import alarms
    from baler.single import findings as fx

    with site.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, enabled, form) VALUES "
                     "(?, ?, ?, ?, 0, 1, 'frame')",
                     ("r-mix", "RTU discharge vs zone",
                      "point and his and sensor and discharge and air and temp and equipRef->rtu",
                      "his.gt(40) & sib('zone and air and temp and sensor').gt(30)"))
    alarms.evaluate_all(site)
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    u = _rtu(site, now)
    mix = next(c for c in u["checks"] if c["key"] == "r-mix")
    assert (mix["state"], mix["code"], mix["why"]) == ("not_run", "sensor_stuck", "sensor stuck: RTU-1 zone temp"), mix
    assert next(c for c in u["checks"] if c["key"] == "r-dat")["state"] == "ran"  # it reads no stuck point
    assert u["words"] == ("Healthy on 1 of 3 checks; not checked: RTU discharge vs zone, RTU zone too hot: sensor "
                          "stuck: RTU-1 zone temp"), u["words"]


def test_the_flatline_check_as_shipped_is_the_only_evidence_of_stuck(site, monkeypatch):
    """H2: the pack's own code (or an earlier form of it, or the same code laid out differently) is the flatline
    test; a copy whose code a person edited is another test. Edited to `his.gt(10)`, its alarms on a moving
    discharge air sensor and the held zone temperature are ordinary alarms: nothing is called stuck, on any page,
    and neither finding says "Stuck" or "Not reporting" (they report)."""
    from baler.single import alarms, point_status, rule_packs
    from baler.single import findings as fx

    monkeypatch.setattr(point_status, "TTL", 0.0)
    spec = rule_packs.RULES["sensor_flat"]
    assert rule_packs.as_shipped("sensor_flat", spec["code"]) and rule_packs.as_shipped("sensor_flat", spec["code"] + "\n")
    assert all(rule_packs.as_shipped("sensor_flat", w) for w in spec["was"])
    assert not rule_packs.as_shipped("sensor_flat", "his.gt(15)") and not rule_packs.as_shipped("sensor_stale", spec["code"])
    with site.pool.connection() as conn:
        conn.execute("UPDATE rules SET code = 'his.gt(10)' WHERE pack_rule = 'sensor_flat'")
    alarms.evaluate_all(site)
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    with site.pool.connection() as conn:
        flat = conn.execute("SELECT id FROM rules WHERE pack_rule = 'sensor_flat'").fetchone()[0]
        on = {u for (u,) in conn.execute("SELECT point_uri FROM alarms WHERE rule_id = ? AND cleared_at IS NULL",
                                         (flat,))}
    assert {U + "s.rtu1.dat", U + "s.rtu1.zt"} <= on, on  # the edited rule's alarms are open
    assert point_status.stuck(site, now) == {} and point_status.stuck_rules(site, now) == set()
    w = _finding(site, now, RTU)["state_word"]  # one finding over both points
    assert not w.startswith("Stuck") and "Not reporting" not in w and w.startswith("Fault now"), w
    for p in ("s.rtu1.dat", "s.rtu1.zt"):
        assert _status(site, p)[0] != "fault", p
    assert not any(c["code"] == "sensor_stuck" for c in _rtu(site, now)["checks"])


def test_the_flatline_rule_switched_off_says_so_and_never_not_reporting(site, monkeypatch):
    """H3: switched off while its alarm on the zone temperature is open, nobody checks the point: the finding says
    "Rule switched off; not checked since <time>" (#472's state 4), never "Not reporting", "Stuck" or "happening
    now"; the point page says plain reporting; RTU-1's checks run, and the switched-off rule is named as not
    checking it, in #466's words."""
    from baler.single import findings as fx
    from baler.single import point_status

    monkeypatch.setattr(point_status, "TTL", 0.0)
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    with site.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 0 WHERE pack_rule = 'sensor_flat'")
        flat = conn.execute("SELECT id FROM rules WHERE pack_rule = 'sensor_flat'").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM alarms WHERE rule_id = ? AND point_uri = ? AND cleared_at IS NULL",
                            (flat, U + "s.rtu1.zt")).fetchone()[0] == 1  # still open
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    f = _finding(site, now, RTU)
    assert f["state_word"].startswith("Rule switched off; not checked since "), f["state_word"]
    assert f["not_now"]["state"] == "rule_changed"
    for w in (f["state_word"], f["judgeable"]["now_words"], f["sentence"]):
        assert "Not reporting" not in w and "happening now" not in w and "Stuck" not in w, w
    assert _status(site, "s.rtu1.zt") == ("ok", None)  # the point page: reporting
    u = _rtu(site, now)
    assert not any(c["code"] == "sensor_stuck" for c in u["checks"]), u["checks"]
    assert "not checked by Sensor flatlined (switched off)" in u["words"], u["words"]


def test_a_running_total_holding_still_is_never_stuck(site, monkeypatch):
    """M2: the meter's energy register holding 48213 kWh overnight (nothing used) has the flatline test's alarm
    open, but a running total or counter is never stuck (by tag: energy, volume, runtime, count; or by unit: kWh,
    m³, h ...): not on its point page, not on its finding, which says why."""
    from baler.single import findings as fx
    from baler.single import point_status

    monkeypatch.setattr(point_status, "TTL", 0.0)
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    assert U + "s.mtr.kwh" not in point_status.stuck(site, now)
    assert _status(site, "s.mtr.kwh")[0] != "fault"
    w = _finding(site, now, "urn:equip:haystack:site:s.mtr")["state_word"]
    assert w == "Not stuck: a running total holds still while nothing is used", w
    assert point_status.totaliser({}, "kWh") and point_status.totaliser({}, "h") and point_status.totaliser({}, "m³")
    assert point_status.totaliser({"volume": True}, None) and not point_status.totaliser({}, "°C")


def test_the_stuck_value_is_the_held_value_and_a_moving_sensor_is_not_confirmed(site, monkeypatch):
    """L2: the value said is the one the point held when the test found it, not the newest reading; a newest
    reading within the test's tolerance is the same value; one further from it is a sensor moving again: not
    stuck now, and its finding says "Stuck: not confirmed now" until the rule clears it."""
    from baler.single import findings as fx
    from baler.single import history as hist
    from baler.single import point_status

    monkeypatch.setattr(point_status, "TTL", 0.0)
    t = datetime.now(UTC) + timedelta(seconds=30)
    with site.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s.rtu1.zt", 21.4 + 4e-7, t, None)])
    now = datetime.now(UTC).timestamp()
    assert point_status.stuck(site, now)[U + "s.rtu1.zt"]["words"].startswith("Stuck at 21.4 °C ")
    with site.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s.rtu1.zt", 23.9, t + timedelta(seconds=30), None)])
    now = datetime.now(UTC).timestamp()
    fx.sync(site, now)
    assert U + "s.rtu1.zt" not in point_status.stuck(site, now)
    assert _finding(site, now, RTU)["state_word"] == "Stuck: not confirmed now"
    assert "23.9" not in str(_status(site, "s.rtu1.zt"))
