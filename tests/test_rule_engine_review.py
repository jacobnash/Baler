"""Rule-engine review (todo/rule-engine-audit.md, "Review findings"): the fault rules on a site tagged and trended
the way real sites are, not the way the rule packs were written. The bench dataset (SMALL) retagged by
dataset.realistic():

- S2 AHU-1's VAVs point at it by ahuRef; its fan status reports "ON" (a BACnet multistate, a Niagara enum);
- S2 AHU-2's fan status is `discharge fan run sensor` (no `air`), reporting "on" and "Off";
- S1 AHU-2's fan status reports "Running";
- S1 RTU-1 serves its zone itself: a zone temperature and a `fan run sensor` ("On"), no airRef;
- S1 CH-1 has its chilled water pump's run status beside its own (pump running, chiller off);
- S1 AHU-1's valves are trended on change of value: both stuck at 40 % from the start, so one reading each;
- S2 CH-1 has no run status at all; S2 BLR-1's run status reported once, then went quiet;
- S1 VAV-1-02's zone temperature has no unit tag (it is in °C: 21);
- S2's meter carries a time zone nobody knows.

Every test here failed on the code before these fixes (b32cc67, the commit the review read) unless its docstring
says otherwise."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
T0, T1 = datetime(2026, 3, 20, tzinfo=UTC), datetime(2026, 3, 23, tzinfo=UTC)
STEP = timedelta(minutes=15)


def _his_of(recs: list[dict], unit: str) -> list[tuple[str, str | None]]:
    """The his points directly on `unit` (a bid such as "s1.ahu1"): [(bid, kind)]."""
    return [(r["bid"], r.get("kind")) for r in recs if r.get("point") and r.get("his")
            and r["bid"].rsplit(".", 1)[0] == unit]


def _records():
    recs = dataset.realistic(json.loads(json.dumps(dataset.records(dataset.SMALL))))
    out = []
    for r in recs:
        if r["bid"] == "s2.ch1.run":
            continue  # no run status
        if r["bid"] == "s1.ahu1.vav02.zat":
            r.pop("unit")
        if r["bid"] == "s2.mtr1.kw":
            r["tz"] = "Mars_Olympus"
        if r["bid"] == "s1.blr1.run":
            r["hisMode"] = "cov"  # round 2 item 6: a boiler running for days, its status on change of value
        out.append(r)
    # round 2 item 5: S1 AHU-1 VAV-01 is fan powered, its own fan run status off (in cooling, by design)
    vav = next(r for r in out if r["bid"] == "s1.ahu1.vav01")
    out.append({"id": {"_kind": "ref", "val": "s1.ahu1.vav01.fan"}, "bid": "s1.ahu1.vav01.fan", "dis": "VAV fan",
                "point": dataset.M, "his": dataset.M, "kind": "Bool", "tz": "New_York", "equipRef": vav["id"],
                "siteRef": vav["siteRef"], **dataset._markers("fan run sensor")})
    # round 2 item 6: S1 AHU-9, its fan status on change of value and nothing else of it reporting; a VAV under it
    s1 = {"_kind": "ref", "val": "s1"}
    out += [{"id": {"_kind": "ref", "val": "s1.ahu9"}, "bid": "s1.ahu9", "dis": "S1 AHU-9", "equip": dataset.M,
             "ahu": dataset.M, "siteRef": s1},
            {"id": {"_kind": "ref", "val": "s1.ahu9.sfs"}, "bid": "s1.ahu9.sfs", "dis": "AHU-9 fan", "point": dataset.M,
             "his": dataset.M, "kind": "Bool", "tz": "New_York", "hisMode": "cov", "siteRef": s1,
             "equipRef": {"_kind": "ref", "val": "s1.ahu9"}, **dataset._markers("discharge air fan run sensor")},
            {"id": {"_kind": "ref", "val": "s1.ahu9.vav01"}, "bid": "s1.ahu9.vav01", "dis": "AHU-9 VAV-01",
             "equip": dataset.M, "vav": dataset.M, "siteRef": s1, "airRef": {"_kind": "ref", "val": "s1.ahu9"}},
            {"id": {"_kind": "ref", "val": "s1.ahu9.vav01.zat"}, "bid": "s1.ahu9.vav01.zat", "dis": "AHU-9 VAV-01 ZAT",
             "point": dataset.M, "his": dataset.M, "kind": "Number", "unit": "°F", "tz": "New_York", "siteRef": s1,
             "equipRef": {"_kind": "ref", "val": "s1.ahu9.vav01"}, **dataset._markers("zone air temp sensor")}]
    return out


def _each(fn, start=T0, end=T1, step=STEP):
    t = start
    while t < end:
        yield t, fn(t)
        t += step


@pytest.fixture(autouse=True)
def _hs_budget_for_tests(monkeypatch):
    """The health-and-safety check's time (health_safety.BUDGET_S, 30 s of wall clock and CPU a decision) is the
    production one's to keep; what these tests assert is what a decision is, not that it is made in 30 s. On a
    loaded machine a run went over it, the decision was "undecided, took too long", and an assertion that a rule
    is energy-saving failed now and then (#404 review r2 L3; forced: a 0.4 s budget fails it every time). Here
    each decision has the time it needs; the budget itself is tested in test_hs_decisions."""
    from baler.single import health_safety as hs

    if hasattr(hs, "BUDGET_S"):
        monkeypatch.setattr(hs, "BUDGET_S", 600.0)


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("review"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in _records()], "site")
    rows = []

    def put(p, fn, **kw):
        rows.extend((U + p, v, t, None) for t, v in _each(fn, **kw) if v is not None)

    for ahu in ("s1.ahu2", "s2.ahu1", "s2.ahu2"):  # discharge air 15 °F off setpoint throughout
        put(f"{ahu}.dat", lambda t: 70.0)
        put(f"{ahu}.datsp", lambda t: 55.0)
    put("s1.ahu1.dat", lambda t: 55.0)  # on setpoint: judged, no fault
    put("s1.ahu1.datsp", lambda t: 55.0)
    put("s1.ahu1.sfs", lambda t: 1.0)
    put("s1.ahu2.sfs", lambda t: "Running")
    put("s2.ahu1.sfs", lambda t: "ON")
    put("s2.ahu2.sfs", lambda t: "on" if t.hour % 2 == 0 else "On")
    put("s1.rtu1.fan", lambda t: "On")
    for z in ("s1.rtu1.zat", "s2.ahu1.vav01.zat", "s1.ahu1.vav01.zat"):
        put(z, lambda t: 55.0)  # cold while the unit runs: a fault
    put("s1.ahu1.vav02.zat", lambda t: 21.0)  # °C, but no unit tag
    # S1 AHU-1's valves, change of value: stuck at 40 % from T0, one reading each
    rows += [(U + "s1.ahu1.hcv", 40.0, T0, "%"), (U + "s1.ahu1.ccv", 40.0, T0, "%")]
    # S1 AHU-2's valves read once at T0 too, but not tagged change of value: a point that went quiet
    rows += [(U + "s1.ahu2.hcv", 40.0, T0, "%"), (U + "s1.ahu2.ccv", 40.0, T0, "%")]
    # S1 CH-1 off, its pump on, its leaving water warm (the chiller is off: no fault)
    put("s1.ch1.run", lambda t: False)
    put("s1.ch1.chwp", lambda t: True)
    for ch in ("s1.ch1", "s2.ch1"):
        put(f"{ch}.chwst", lambda t: 60.0)
        put(f"{ch}.chwsp", lambda t: 44.0)
    # S2 BLR-1 reported running once, at T0, then nothing (a change-of-value status gone quiet)
    rows.append((U + "s2.blr1.run", True, T0, None))
    put("s2.blr1.hwst", lambda t: 100.0)
    put("s2.blr1.hwsp", lambda t: 180.0)
    for ahu in ("s2.ahu1", "s2.ahu2"):  # heating and cooling at once, both AHUs (S2 AHU-2 serves an operating room)
        put(f"{ahu}.hcv", lambda t: 40.0)
        put(f"{ahu}.ccv", lambda t: 40.0)
    put("s1.ahu1.vav01.fan", lambda t: False)  # the fan-powered box's own fan, off
    rows.append((U + "s1.ahu9.sfs", True, T0, None))  # AHU-9 started at T0; nothing else of it reports
    put("s1.ahu9.vav01.zat", lambda t: 55.0)
    rows.append((U + "s1.blr1.run", True, T0, None))  # S1 BLR-1 started at T0, still running; its water reports
    put("s1.blr1.hwst", lambda t: 100.0)
    put("s1.blr1.hwsp", lambda t: 180.0)
    put("s2.mtr1.kw", lambda t: 100.0)
    put("s1.mtr1.kw", lambda t: 100.0)
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield a
    a.close()


def _rule(key):
    from baler.single import rule_packs

    return {"id": key, "form": "frame", "pack_rule": key, **rule_packs.RULES[key]}


def _replay(app, key, start=T0 + timedelta(hours=6), end=T1):
    from baler.single import alarms

    res = alarms.replay(app, _rule(key), start.timestamp(), end.timestamp(), step_s=900)
    assert res["ok"], res
    out: dict = {}
    for p, a, b, _ in res["intervals"]:
        out.setdefault(p.split("~2F")[-1].split("/")[-1], []).append((a, b))
    return out, res


def _short(p):
    return p.split("~2F")[-1].split("/")[-1].split(":")[-1]


def _nj(res):
    return {_short(p): x for p, x in (res.get("not_judged_points") or {}).items()}


def test_fan_status_as_text_and_tagged_without_air_is_read(app):
    """H3: AHU discharge air off setpoint fires on S1 AHU-2 ("Running"), S2 AHU-1 ("ON") and S2 AHU-2 (`discharge
    fan run sensor`, "on"/"On"). Before: text read as NaN (off), and the exact tag set missed the third: none
    judged. S1 AHU-1, on setpoint with its fan running, has no fault."""
    got, _ = _replay(app, "ahu_dat_sp")
    assert sorted(got) == ["s1.ahu2.dat", "s2.ahu1.dat", "s2.ahu2.dat"], sorted(got)


def test_a_vav_linked_by_ahuref_and_a_single_zone_unit_are_judged(app):
    """H1, H2: Zone too cold fires on S2 AHU-1 VAV-01 (its AHU by ahuRef, fan "ON") and on S1 RTU-1's own zone
    (its own fan "On", no airRef), as on S1 AHU-1 VAV-01 (airRef, numeric status)."""
    got, _ = _replay(app, "vav_zone_cold")
    for z in ("s2.ahu1.vav01.zat", "s1.rtu1.zat", "s1.ahu1.vav01.zat"):
        assert z in got, (z, sorted(got))


def test_a_chiller_is_judged_on_its_own_run_status_not_its_pumps(app):
    """H3 plant: S1 CH-1 is off with its pump running; chilled water above setpoint is no fault (before: the pump's
    run status was taken for the chiller's when it came first). S2 CH-1 has no run status: no fault, and not
    judged, said so."""
    got, res = _replay(app, "chw_supply_sp")
    assert "s1.ch1.chwst" not in got and "s2.ch1.chwst" not in got, sorted(got)
    assert _nj(res)["s2.ch1.chwst"]["reason"] == "no run status", _nj(res)


def test_a_stuck_valve_trended_on_change_of_value_stays_in_fault(app):
    """H4: S1 AHU-1's valves both stuck at 40 % from T0, one reading each (change of value: nothing changes). The
    fault runs from 30 minutes in to the end: a change-of-value reading holds while its equipment reports
    (baler.single.validity), and AHU-1's other points report throughout (round 5: it was not judged after 24 h,
    "no reading for 24 h", though nothing had changed). Before H4: the 2-hour carry ended the fault after 1.5 hours."""
    got, res = _replay(app, "ahu_heat_cool", T0, T1)
    (a, b), = got["s1.ahu1.hcv"]
    assert a == (T0 + timedelta(minutes=30)).timestamp() and b >= T1.timestamp() - 900, \
        (datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC))
    assert "s1.ahu1.hcv" not in _nj(res), _nj(res)["s1.ahu1.hcv"]


def test_a_point_gone_quiet_without_a_cov_tag_says_not_judged(app):
    """H4 (the minimum, review probe test_cov_trended_stuck_valve_stays_judged): S1 AHU-2's valves read 40 % once,
    at T0, with no change-of-value tag. They aren't carried past 2 hours, and the replay says so at the end: one
    reading, so its rate is unknown ("learning its reporting rate", round-5 review LOW 5; it was "no reading for
    2 h"), with the hint to tag it if it is trended on change of value. Before H4: the fault ended at 2 hours and
    nothing said why, silence."""
    got, res = _replay(app, "ahu_heat_cool", T0, T1)
    (_a, b), = got["s1.ahu2.hcv"]  # in fault while its reading is fresh, then unknown
    assert b <= (T0 + timedelta(hours=2, minutes=15)).timestamp(), datetime.fromtimestamp(b, UTC)
    assert _nj(res)["s1.ahu2.hcv"]["reason"] == ("learning its reporting rate (if this point is trended on change of value, "
                                                 'tag it hisMode: "cov")') and _nj(res)["s1.ahu2.hcv"]["now"], _nj(res)


def test_a_fan_powered_box_is_gated_on_its_air_handler_not_its_own_fan(app):
    """Round 2 item 5: S1 AHU-1 VAV-01 has its own fan run status, off (a fan-powered box in cooling). Its AHU's
    fan runs: the zone is judged, and too cold is a fault. Before: gated on the box's own fan, never judged."""
    got, res = _replay(app, "vav_zone_cold")
    assert "s1.ahu1.vav01.zat" in got, (sorted(got), _nj(res).get("s1.ahu1.vav01.zat"))


def test_a_cov_status_holds_while_its_equipment_reports_and_is_stale_when_all_of_it_is_quiet(app):
    """Round 2 item 6: S1 BLR-1's run status (change of value) read True once at T0; the boiler's water readings
    keep coming, so it is still running three days on: hot water below setpoint is one fault to the end. S1
    AHU-9's fan status (change of value) read once, and nothing else of AHU-9 reports: its VAV's zone is judged
    for a day, then "run status stale". Before: the boiler too went stale after 24 h."""
    got, res = _replay(app, "hw_supply_low", T0, T1)
    (_a, b), = got["s1.blr1.hwst"]
    assert b >= T1.timestamp() - 900, datetime.fromtimestamp(b, UTC)
    assert "s1.blr1.hwst" not in _nj(res), _nj(res).get("s1.blr1.hwst")
    got, res = _replay(app, "vav_zone_cold", T0, T1)
    (_a, b), = got["s1.ahu9.vav01.zat"]
    assert b <= (T0 + timedelta(hours=24, minutes=15)).timestamp(), datetime.fromtimestamp(b, UTC)
    assert "run status stale: no reading for 24 h" in _nj(res)["s1.ahu9.vav01.zat"]["reason"], _nj(res)


def test_a_run_status_gone_quiet_is_not_trusted_forever(app):
    """G7: S2 BLR-1 reported running once, at T0. Hot water below setpoint is a fault for that day, then not
    judged: "run status stale". Before: its one reading was carried for good (sib seeds from the last value)."""
    got, res = _replay(app, "hw_supply_low", T0, T1)
    (_a, b), = got["s2.blr1.hwst"]
    assert b <= (T0 + timedelta(hours=24, minutes=15)).timestamp(), datetime.fromtimestamp(b, UTC)
    assert _nj(res)["s2.blr1.hwst"]["reason"].startswith("run status stale"), _nj(res)


def test_a_temperature_with_no_unit_is_not_judged_on_a_fahrenheit_limit(app):
    """G8: S1 VAV-1-02 reads 21 (°C, untagged). Zone too cold (65 °F) doesn't take it for 21 °F: not judged,
    "unit unknown". Before: a fault all day, every day."""
    got, res = _replay(app, "vav_zone_cold")
    assert "s1.ahu1.vav02.zat" not in got
    assert _nj(res)["s1.ahu1.vav02.zat"]["reason"] == "unit unknown", _nj(res)


def test_an_unknown_time_zone_is_not_judged_for_that_point_only(app):
    """L11: S2's meter has a time zone nobody knows. High load overnight runs, S1's meter is judged, S2's is "not
    judged: unknown time zone". Before: the whole run failed."""
    _, res = _replay(app, "meter_night_load", T0, T1)
    assert _nj(res)["s2.mtr1.kw"]["reason"] == "unknown time zone"
    assert "s1.mtr1.kw" not in _nj(res)


def test_the_starter_templates_read_text_statuses_and_slower_trends(app):
    """M10, H3 in rule_library: Discharge air off setpoint judged on a 30-minute trend (two readings an hour; it
    needed four) with a fan reporting "Running"."""
    from baler.single import alarms, rule_library
    from baler.single import history as hist

    rows = []
    for t, _ in _each(lambda t: None, T1, T1 + timedelta(hours=3), timedelta(minutes=30)):
        rows += [(U + "s1.ahu2.dat", 70.0, t, None), (U + "s1.ahu2.datsp", 55.0, t, None),
                 (U + "s1.ahu2.sfs", "Running", t, None)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    res = alarms.evaluate(app, {"id": "t", **rule_library.TEMPLATES["dat_deviation"]}, now=T1 + timedelta(hours=3))
    assert res["ok"], res
    assert [k for k in res["matches"] if k.endswith("s1.ahu2.dat")], res["matches"]


def test_a_hunting_rule_on_coarse_data_says_not_judged(app):
    """G6: a 15-minute trend can't show hunting: each point is not judged, "data too coarse" (before b32cc67 it
    was silently clean; the audit kept the verdict, this makes it a not-judged state like the rest)."""
    _, res = _replay(app, "ahu_dat_hunting", T0, T1)
    assert _nj(res)["s1.ahu2.dat"]["reason"] == "data too coarse", _nj(res)



def test_a_rule_on_stored_values_still_fires_live(app):
    """Review round 2 added a row at the span's end so a point gone quiet is seen as quiet there; a rule on `raw`
    (the values as stored) combined with `his` or a helper was then False on that row by alignment alone, and never
    fired live (Sensor flatlined, night load, demand spike, voltage; see test_every_rule_on_stored_values_fires_live). S1's meter reads 100 kW every 15 minutes: flatlined, live, at T1. Fails
    on 8259439 (and on 5fd71ab, which added the row)."""
    from baler.single import alarms

    res = alarms.evaluate(app, _rule("sensor_flat"), now=T1)
    assert res["ok"], res
    found = {_short(p) for p in res["matches"]}
    assert {"s1.mtr1.kw", "s1.ahu1.dat"} <= found, sorted(found)

# ------------------------------------------------------------------ installed rules (review item 4, M9)

def test_installed_rules_on_an_old_form_are_brought_up_to_the_packs_code(tmp_path):
    """M9: an installed pack rule keeps the code stored when it was switched on. The shared helpers changed under
    it (occupied() fails closed now), so an old form judged with half the fix. On opening, a rule whose code is
    one of the pack's earlier forms (unedited) takes the current code; an edited rule keeps its own."""
    from baler.single import rule_packs
    from baler.single.app import App

    spec = rule_packs.RULES["vav_zone_cold"]
    old = spec["was"][0]
    a = App(tmp_path, graph_in_memory=True)
    with a.pool.connection() as conn:
        for rid, code in (("old", old), ("mine", old + " & his.gt(-100)")):
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                         "pack_rule, description) VALUES (?,?,?,?,?,1,0,'frame',60,?,?)",
                         (rid, "Zone too cold", spec["filter"], code, "warning", "vav_zone_cold", "old"))
    a.close()
    a = App(tmp_path, graph_in_memory=True)
    try:
        with a.pool.connection() as conn:
            code = dict(conn.execute("SELECT id, code FROM rules").fetchall())
        assert code["old"] == spec["code"] and code["mine"] == old + " & his.gt(-100)"
    finally:
        a.close()


def _insert(a, rid, code, look=60, desc="d", key="ahu_heat_cool"):
    from baler.single import rule_packs

    spec = rule_packs.RULES[key]
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "pack_rule, description) VALUES (?,'x',?,?,'critical',1,0,'frame',?,?,?)",
                     (rid, spec["filter"], code, look, key, desc))


def test_the_upgrade_changes_only_the_code_once_and_logs_it(tmp_path):
    """Round 2 item 2 (review probe test_upgrade_keeps_a_users_lookback_and_description): the upgrade changes the
    code; a person's longer lookback and their description stay; a shorter lookback is raised to the pack's; a
    record_edits row says what changed; the next open changes nothing more."""
    from baler.single import rule_packs
    from baler.single.app import App

    spec = rule_packs.RULES["ahu_heat_cool"]
    a = App(tmp_path, graph_in_memory=True)
    _insert(a, "long", spec["was"][0], look=240, desc="my note")
    _insert(a, "short", spec["was"][0], look=1, desc="mine too")
    a.close()
    for _ in range(2):
        a = App(tmp_path, graph_in_memory=True)
        with a.pool.connection() as conn:
            got = {r[0]: r[1:] for r in conn.execute("SELECT id, code, lookback_min, description FROM rules")}
            log = conn.execute("SELECT entity_uri, user_sub, detail FROM record_edits WHERE action = 'rule-upgrade' "
                               "ORDER BY entity_uri").fetchall()
        a.close()
        assert got["long"] == (spec["code"], 240, "my note") and got["short"] == (spec["code"], spec["lookback_min"], "mine too")
        assert [(u, w) for u, w, _d in log] == [("rule:long", "system"), ("rule:short", "system")], log
        assert "lookback 1 -> " in log[1][2] and "lookback" not in log[0][2]


def test_a_person_who_puts_back_an_old_form_keeps_it(tmp_path):
    """Round 2 item 2 (review probe test_a_user_who_puts_back_the_old_form_is_overwritten_again): installed on the
    current code, then deliberately set back to an earlier form (a site with no fan status that wants its faults):
    the change is the person's (rules_code_edited), and opening the app again leaves it."""
    from baler.single import rule_packs
    from baler.single.app import App

    spec = rule_packs.RULES["ahu_heat_cool"]
    a = App(tmp_path, graph_in_memory=True)
    _insert(a, "r", spec["code"])
    with a.pool.connection() as conn:
        conn.execute("UPDATE rules SET code = ? WHERE id = 'r'", (spec["was"][0],))
    a.close()
    a = App(tmp_path, graph_in_memory=True)
    with a.pool.connection() as conn:
        code, edited = conn.execute("SELECT code, code_edited_at FROM rules WHERE id = 'r'").fetchone()
    a.close()
    assert code == spec["was"][0] and edited is not None


def test_a_moved_rule_on_an_old_form_gets_the_packs_code_as_a_version_to_accept(tmp_path):
    """Round 2 item 1: a pack rule moved to a periods calc on an earlier form gets the pack's code as a pending
    version of its calc (nothing goes live unaccepted), once, logged; a person's own version is left alone."""
    from baler.single import calc_periods, rule_packs
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    spec = rule_packs.RULES["ahu_heat_cool"]
    rule = {"id": "moved", "name": "Heat and cool", "filter": spec["filter"], "code": spec["was"][0],
            "severity": "critical", "enabled": True, "form": "frame", "lookback_min": 60,
            "pack_rule": "ahu_heat_cool", "description": "", "cost_per_hour": None}
    _insert(app, "moved", spec["was"][0])
    with app.pool.connection() as conn:  # moved on its old form: as a move before the pack's code was fixed did
        conn.execute("UPDATE rules SET pack_upgraded_at = 1 WHERE id = 'moved'")
    cid = calc_periods.migrate_rule(app, {**rule, "code": spec["was"][0]}, "test")
    with app.pool.connection() as conn:  # the move's version holds the old form (a pack fixed since the move)
        conn.execute("UPDATE calc_versions SET definition = json_set(definition, '$.expr', ?) WHERE calc_id = ?",
                     (spec["was"][0], cid))
    assert rule_packs.upgrade_moved(app) == [f"calc:{cid}"]
    assert rule_packs.upgrade_moved(app) == []  # once
    with app.pool.connection() as conn:
        vs = conn.execute("SELECT state, json_extract(definition, '$.expr') = ?, saved_by FROM calc_versions "
                          "WHERE calc_id = ? ORDER BY version", (spec["code"], cid)).fetchall()
        log = conn.execute("SELECT count(*) FROM record_edits WHERE action = 'calc-upgrade'").fetchone()[0]
    app.close()
    assert [tuple(v) for v in vs] == [("current", 0, "test"), ("pending", 1, "system")] and log == 1



# ------------------------------------------------------------------ cost (M6, M7, M8)

def _id(app, bid):
    return app.backend.read_filter(f'bid=="{bid}"', 1)[0]["id"].id


def test_a_cost_counted_under_another_fault_and_a_partial_cost_say_so(app):
    """M6, M7: three faults on S2 AHU-1, the tariff with no gas rate. Heating and cooling at once is partly costed
    (its heating has no rate): the row says partial, the totals count it. Discharge air off setpoint, inside the
    missed economizer's hours, has its cooling counted there: the row says where, and for how long, not 0.00."""
    from baler.single import fault_cost, faults

    p = fault_cost.Pricer(app)
    p._tariff[_id(app, "s2")] = {"currency": "EUR", "energy_rate": 0.1}
    t = T0.timestamp()
    rows = [("econ", U + "s2.ahu1.ccv", t, t + 4 * 3600, 1), ("dat", U + "s2.ahu1.dat", t + 3600, t + 2 * 3600, 1),
            ("hc", U + "s2.ahu1.hcv", t, t + 3600, 1)]
    rules = {"econ": {"name": "econ", "pack_rule": "ahu_econ_missed"},
             "dat": {"name": "dat", "pack_rule": "ahu_dat_sp"}, "hc": {"name": "hc", "pack_rule": "ahu_heat_cool"}}
    f = faults.summarize(app, rows, t, t + 86400, rules, pricer=p)
    by = {r["rule_id"]: r for r in f["rows"]}
    assert by["hc"]["partial"] and "gas_rate" in by["hc"]["partial"], by["hc"]
    assert f["totals"]["faults_partly_costed"] >= 1
    assert by["dat"]["cost_counted_elsewhere"] and by["dat"]["cost_shared_with"] == ["econ"], by["dat"]
    assert by["dat"]["cost_shared_hours"] == 1.0
    from baler.single import dashboards

    assert dashboards._cost_cell(by["dat"], f["totals"]) == "counted under econ"
    assert "partial" in str(dashboards._cost_cell(by["hc"], f["totals"]))


def test_a_time_of_use_tariff_prices_each_fault_hour_at_its_rate(app):
    """M8: a tariff with time-of-use rates only (no flat energy_rate). A fault 14:00-16:00 New York on a weekday
    costs at the peak rate (0.30); 02:00-04:00 at the off-peak (0.10). Before: no energy_rate, not costed."""
    from baler.single import fault_cost

    p = fault_cost.Pricer(app)
    s1 = _id(app, "s1")
    p._tariff[s1] = {"currency": "USD", "tou": [{"days": "all", "from": "07:00", "to": "23:00", "rate": 0.30},
                                                 {"days": "all", "from": "23:00", "to": "07:00", "rate": 0.10}]}
    eq = _id(app, "s1.ahu1")
    day = datetime(2026, 3, 18, 18, tzinfo=UTC).timestamp()  # 14:00 New York (EDT)
    night = datetime(2026, 3, 18, 6, tzinfo=UTC).timestamp()  # 02:00
    hi = p.per_hour("ahu_fan_24h", eq, s1, [(day, day + 7200)])
    lo = p.per_hour("ahu_fan_24h", eq, s1, [(night, night + 7200)])
    assert hi["cost_per_hour"] and lo["cost_per_hour"], (hi, lo)
    assert hi["exact_per_hour"] == pytest.approx(3 * lo["exact_per_hour"]), (hi, lo)
    assert "time-of-use" in hi["basis"] and not hi.get("partial")
    p._tariff[s1] = {"currency": "USD", "tou": [{"days": "all", "from": "07:00", "to": "23:00", "rate": 0.30}]}
    p2 = p.per_hour("ahu_fan_24h", eq, s1, [(night, night + 7200)])
    assert p2["cost_per_hour"] is None and "time-of-use" in p2["not_costed"], p2


def test_unit_spellings_in_other_cases_are_read_and_milli_mega_stay_apart():
    """L12: "Btu/h", "°c", "DEGF" are the units they name; mW and MW are not folded together."""
    from baler.single import units

    assert units.name("Btu/h") == units.name("BTU/h") and units.name("°c") == "°C" and units.name("DEGF") == "°F"
    assert units.name("mW") != units.name("MW")


def test_a_holiday_is_priced_as_a_weekend_day_for_time_of_use(app):
    """Round 2 (low): S1's calendar has a holiday on Wednesday 2026-03-11. A fault 14:00-16:00 that day is priced
    at the off-peak rate, as the energy page prices the day (energy._rate). Before: the weekday peak rate."""
    from baler.single import fault_cost, site_calendar

    s1 = _id(app, "s1")
    site_calendar.add(app, [{"site": s1, "from": "2026-03-11", "kind": "holiday", "label": "test"}], "test")
    p = fault_cost.Pricer(app)
    p._tariff[s1] = {"currency": "USD", "energy_rate": 0.10,
                     "tou": [{"days": "weekdays", "from": "07:00", "to": "23:00", "rate": 0.30}]}
    eq = _id(app, "s1.ahu1")
    hol = datetime(2026, 3, 11, 18, tzinfo=UTC).timestamp()  # 14:00 New York (EDT), the holiday
    work = datetime(2026, 3, 12, 18, tzinfo=UTC).timestamp()  # the next day, a working Thursday
    a = p.per_hour("ahu_fan_24h", eq, s1, [(hol, hol + 7200)])
    b = p.per_hour("ahu_fan_24h", eq, s1, [(work, work + 7200)])
    assert b["exact_per_hour"] == pytest.approx(3 * a["exact_per_hour"]), (a, b)


def test_a_fault_partly_unpriced_and_partly_unsized_says_both(app):
    """Round 2 (low): heating and cooling at once with no equipment (nothing to size the cooling by), a tariff
    with time-of-use rates for part of the day only and no gas rate. Not costed: the size is unknown and a rate is
    missing. Before: "no rate in the site's tariff" (it counted the reasons, two, against the streams, two)."""
    from baler.single import fault_cost

    s1 = _id(app, "s1")
    p = fault_cost.Pricer(app)
    p._tariff[s1] = {"currency": "USD", "tou": [{"days": "all", "from": "07:00", "to": "23:00", "rate": 0.30}]}
    t = datetime(2026, 3, 19, 2, tzinfo=UTC).timestamp()  # 22:00-00:00 New York: half in the period
    got = p.per_hour("ahu_heat_cool", None, s1, [(t, t + 7200)])
    assert got["cost_per_hour"] is None
    assert got["not_costed"].startswith("the equipment's size isn't known and the tariff lacks a rate"), got


def test_a_tiny_cost_is_never_a_bare_zero(tmp_path):
    """Round 2 item 3 (review probe test_a_tiny_cost_shows_bare_zero): ten minutes of a 0.02-an-hour fault is
    0.0033: kept (not rounded to 0.00), flagged, and shown "< 0.01"."""
    from baler.single import dashboards, faults
    from baler.single.app import App

    a = App(tmp_path, graph_in_memory=True)
    try:
        f = faults.summarize(a, [("r", U + "s1.ahu1.dat", 0.0, 600.0, 1)], 0.0, 3600.0,
                             {"r": {"name": "r", "cost_per_hour": 0.02}})
    finally:
        a.close()
    r = f["rows"][0]
    assert r["cost"] == pytest.approx(0.0033) and r["cost_below_cent"] is True
    assert dashboards._fmt(r["cost"]) == "< 0.01" and dashboards._fmt(0.0) == "0.00"


# ------------------------------------------------------------------ health and safety before energy

def test_the_equipment_serving_a_clinical_or_lab_space_is_found_up_the_air_chain(app):
    """S2 AHU-2 serves the operating room through its VAV-01 (spaceRef, then ahuRef/airRef up); S1 RTU-1 serves the
    lab itself (spaceRef). S2 AHU-1 and S1 AHU-1 serve neither. A site whose primaryFunction is a hospital or a
    laboratory: all its equipment."""
    from baler.single import health_safety as hs

    got = hs.serving(app)
    assert {_id(app, b) for b in ("s2.ahu2", "s2.ahu2.vav01", "s1.rtu1")} <= got
    assert not {_id(app, b) for b in ("s2.ahu1", "s1.ahu1", "s2.ahu2.vav02")} & got
    assert hs.marked({"primaryFunction": "Hospital (General Medical & Surgical)"}) and hs.marked({"lab": True})
    assert not hs.marked({"primaryFunction": "Office"})


def test_no_energy_saving_rule_judges_equipment_serving_a_clinical_or_lab_space(app):
    """Heating and cooling at once (ahu_heat_cool) on both of S2's AHUs: S2 AHU-1's is a finding; S2 AHU-2 (it
    serves the operating room) is not judged for energy, said so. S1 RTU-1's fan on all day (rtu_fan_24h, scheduling
    advice): it serves the lab, so not judged for energy either. Discharge air off setpoint (a control fault, not
    energy advice) still finds S2 AHU-2. Before: both were given the energy findings."""
    got, res = _replay(app, "ahu_heat_cool", T0, T1)
    assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, sorted(got)
    from baler.single import health_safety as hs

    assert _nj(res)["s2.ahu2.hcv"]["reason"] == hs.REASON, _nj(res).get("s2.ahu2.hcv")
    got, res = _replay(app, "rtu_fan_24h", T0, T1)
    assert "s1.rtu1.fan" not in got and _nj(res)["s1.rtu1.fan"]["reason"] == hs.REASON, (sorted(got), _nj(res))
    got, _ = _replay(app, "ahu_dat_sp")
    assert "s2.ahu2.dat" in got


def test_a_health_and_safety_finding_comes_first_with_no_cost_line(app):
    """On S2 AHU-2 (serves the operating room): discharge air off setpoint is a health and safety finding, listed
    above S2 AHU-1's energy finding though shorter, with no cost, no savings and no "not costed"; the fan schedule
    finding stored for it (history from before) is withheld, and counted. The totals' "not costed" leaves it out."""
    from baler.single import dashboards, fault_cost, faults
    from baler.single import health_safety as hs

    p = fault_cost.Pricer(app)
    p._tariff[_id(app, "s2")] = {"currency": "EUR", "energy_rate": 0.1}
    t = T0.timestamp()
    rows = [("dat", U + "s2.ahu1.dat", t, t + 4 * 3600, 1), ("dat", U + "s2.ahu2.dat", t, t + 3600, 1),
            ("fan", U + "s2.ahu2.sfs", t, t + 86400, 1)]
    rules = {"dat": {"name": "dat", "pack_rule": "ahu_dat_sp"}, "fan": {"name": "fan", "pack_rule": "ahu_fan_24h"}}
    f = faults.summarize(app, rows, t, t + 86400, rules, pricer=p)
    first, second = f["rows"]
    assert first["equip"] == _id(app, "s2.ahu2") and first["finding_class"] == hs.CLASS, f["rows"]
    assert first["cost"] is None and first["not_costed"] is None and first["cost_per_hour"] is None
    assert first["cost_basis"] is None and not first["partial"]
    assert second["finding_class"] == "energy" and second["cost"] > 0
    assert f["totals"]["health_and_safety"] == 1 and f["totals"]["energy_withheld_for_safety"] == 1
    assert f["totals"]["faults_not_costed"] == 0 and f["totals"]["faults"] == 2
    assert dashboards._fault_cost(first) == "health and safety" and dashboards._cost_cell(first, f["totals"]) == "health and safety"
    assert f["by_site"][0]["health_and_safety"] == 1


# ------------------------------------------------------------------ per-unit sufficiency (CX-1)

def test_a_unit_without_the_points_a_rule_needs_is_not_judged_never_clean(tmp_path):
    """CX-1: dataset.realistic() with S1 AHU-2's discharge air setpoint removed (the rule's target is there, the
    point it reads beside it isn't) and S2 AHU-1's discharge air temperature removed (nothing on the unit for the
    rule to look at). AHU discharge air off setpoint is on. Both units say "not judged: insufficient points
    (<which>)" for that rule, at the equipment and in their site's counts; neither is clean. S1 AHU-1, which has
    both points and is on setpoint, stays clean. Before: S2 AHU-1 wasn't listed at all and S1 AHU-2 showed
    clean, the same as a unit judged and found well."""
    from baler.haystack_import import import_records
    from baler.single import alarms, faults, rule_packs
    from baler.single import history as hist
    from baler.single.app import App

    gone = {"s1.ahu2.datsp", "s2.ahu1.dat"}
    recs = [r for r in dataset.realistic(json.loads(json.dumps(dataset.records(dataset.SMALL)))) if r["bid"] not in gone]
    a = App(tmp_path, graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        end = datetime.fromtimestamp(datetime.now(UTC).timestamp() // 900 * 900, UTC)
        rows, t = [], end - timedelta(days=1)
        while t <= end:
            for s in ("s1", "s2"):
                for u in ("ahu1", "ahu2"):
                    rows += [(U + f"{s}.{u}.{p}", v, t, None) for p, v in (("dat", 55.0), ("datsp", 55.0), ("sfs", 1.0))
                             if f"{s}.{u}.{p}" not in gone]
            # S1 AHU-1's other points report too (#466: a unit whose points mostly don't report is not judged on
            # every page, as on Today): it is judged on the rule's inputs above
            rows += [(U + b, False if kind == "Bool" else 50.0, t, None) for b, kind in _his_of(recs, "s1.ahu1")
                     if b.rsplit(".", 1)[1] not in ("dat", "datsp", "sfs")]
            t += timedelta(minutes=15)
        with a.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        rule_packs.apply(a, ["ahu_dat_sp"], backfill_days=0)
        alarms.evaluate_all(a)
        name = rule_packs.RULES["ahu_dat_sp"]["name"]
        j = faults.judgement(a, [])
        e = {x["equip_dis"]: x for x in j["equips"]}
        for dis, which in (("S1 AHU-2", "discharge air temp sp"), ("S2 AHU-1", "discharge air temp sensor")):
            assert dis in e, (dis, sorted(e))
            assert e[dis]["state"] == "not_judged", e[dis]
            why = f"insufficient points ({which})"
            assert {"reason": why, "rules": [name], "detail": None} in e[dis]["not_judged"], e[dis]
            assert f"not judged: {why} ({name})" in e[dis]["says"], e[dis]["says"]
        assert e["S1 AHU-1"]["state"] == "healthy", e["S1 AHU-1"]
        site = {_short(k): x for k, x in j["by_site"].items()}
        assert site["s1"]["not_judged"] >= 1 and site["s1"]["units_insufficient"] == 1, site
        assert site["s2"]["not_judged"] >= 1 and site["s2"]["units_insufficient"] == 1, site
        assert j["units_insufficient"] == 2 and j["not_judged"] >= 2
    finally:
        a.close()


# ------------------------------------------------------------------ a backfill's flatlines (not a fault storm)

def test_a_backfills_flatlines_are_one_data_quality_note_not_a_fault_per_equipment(tmp_path):
    """dataset.realistic(): S2's numeric sensors held one value from three days ago to one day ago (imported
    history, held), then moved; S1 AHU-1's discharge air is held still now. Sensor flatlined is switched on with a
    three-day backfill, then the rules loop runs. Fault history lists S1 AHU-1's live flatline as a fault, and S2's
    backfilled flatlines as one data-quality note (how many sensors, on how many equipment), not a "Sensor
    flatlined" row per equipment. The page shows the note and the one row (tests/e2e/single_ui_backfill_flatline.js).
    Before (8259439 + CX-1), each S2 equipment was its own "(backfilled)" Sensor flatlined fault."""
    import os
    import subprocess
    import threading

    from baler.haystack_import import import_records
    from baler.single import alarms, faults, rule_packs
    from baler.single import history as hist
    from baler.single.app import App, make_server

    recs = dataset.realistic(json.loads(json.dumps(dataset.records(dataset.SMALL))))
    a = App(tmp_path, graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        s2 = [r["bid"] for r in recs if r["bid"].startswith("s2.") and r.get("sensor") and r.get("kind") == "Number"]
        assert len(s2) >= 10
        end = datetime.fromtimestamp(datetime.now(UTC).timestamp() // 900 * 900, UTC)
        rows, t, i = [], end - timedelta(days=3), 0
        while t <= end:
            held = t < end - timedelta(days=1)
            rows += [(U + p, 50.0 if held else 50.0 + (i % 7), t, None) for p in s2]
            rows.append((U + "s1.ahu1.dat", 55.0, t, None))
            t, i = t + timedelta(minutes=15), i + 1
        with a.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        rule_packs.apply(a, ["sensor_flat"], backfill_days=3)
        alarms.evaluate_all(a)
        f = faults.history(a, "pastWeek")
        flat = [r for r in f["rows"] if r["rule"] == "Sensor flatlined"]
        assert [r["equip_dis"] for r in flat] == ["S1 AHU-1"], [(r["equip_dis"], r["backfilled"]) for r in flat]
        assert len(f["data_quality"]) == 1, f["data_quality"]
        n = f["data_quality"][0]
        assert n["rule"] == "Sensor flatlined" and n["points"] == len(s2) and n["sites"] == 1, n
        assert "data-quality note, not live faults" in n["says"]
        assert f["totals"]["data_quality_notes"] == 1 and f["totals"]["faults"] == 1
        # a dashboard's faults tile and its reports (HTML, text) carry the note too (round-3 review: they dropped it)
        from baler.single import dashboards

        d = dashboards.save(a, {"name": "Faults", "range": "pastWeek", "tiles": [{"type": "faults", "title": "Faults"}]}, None)
        v = dashboards.view(a, d)
        assert [x["rule"] for x in v["tiles"][0]["data"]["data_quality"]] == ["Sensor flatlined"]
        assert f"Data quality (Sensor flatlined): {n['says']}" in dashboards.render_text(v)
        assert "Data quality (Sensor flatlined)" in dashboards.render_html(v)
        if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
            pytest.skip("Playwright isn't available to node")
        srv = make_server(a, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            script = Path(__file__).resolve().parent / "e2e" / "single_ui_backfill_flatline.js"
            r = subprocess.run(["node", str(script)], env={
                **os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": "correct-horse-9",
                "SHOTS": os.environ.get("BALER_UI_SHOTS", ""), "DASH": "1"}, capture_output=True, text=True, timeout=180,
                check=False)
        finally:
            srv.shutdown()
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 3, r.stdout
    finally:
        a.close()


# ------------------------------------------------------------------ every rule on stored values fires live

# A fixture per pack rule whose code reads `raw` (the values as stored): the point it must fire on, its markers and
# unit, and its readings up to NOW. A raw rule added to the packs without one here fails the test below, by name.
_RAW_NOW = datetime(2026, 3, 20, 7, 0, tzinfo=UTC)  # 03:00 in New York (EDT): night, for the night-load rule


def _raw_series(days, every_min, value):
    t, out = _RAW_NOW - timedelta(days=days), []
    while t < _RAW_NOW:
        out.append((t, value(t)))
        t += timedelta(minutes=every_min)
    return out


_RAW_FIRES = {
    # a building drawing its daytime load at 3 am, all week
    "meter_night_load": ("raw.night.kw", "elec power sensor", "kW", lambda: _raw_series(8, 15, lambda t: 100.0)),
    # a month at 100 kW, then 200 kW in the last reading
    "meter_demand_spike": ("raw.spike.kw", "elec power sensor", "kW", lambda: _raw_series(
        30, 15, lambda t: 200.0 if t >= _RAW_NOW - timedelta(minutes=15) else 100.0)),
    # a week at 480 V, then 600 V for the last hour
    "meter_voltage": ("raw.volt", "elec volt sensor", "V", lambda: _raw_series(
        8, 5, lambda t: 600.0 if t >= _RAW_NOW - timedelta(hours=1) else 480.0)),
    # an energy register counting up, then reading lower in the last reading
    "meter_register_back": ("raw.kwh", "elec energy sensor", "kWh", lambda: _raw_series(
        1, 15, lambda t: 5000.0 if t >= _RAW_NOW - timedelta(minutes=15) else 10000.0 + (t - _RAW_NOW).total_seconds() / 900)),
    # a temperature held at one value for 8 hours
    "sensor_flat": ("raw.temp", "air temp sensor", "°F", lambda: _raw_series(0.34, 15, lambda t: 55.0)),
}


def test_every_rule_on_stored_values_fires_live(tmp_path):
    """Fail-safe guard (orchestrator ruling: a rule that silently stops firing is a severity-1 violation). Review
    round 2's row at the span's end (5fd71ab) made an expression on `raw` with `his` or a helper False at "now" by
    alignment alone, so four of these rules never fired live until feccc4f (the register running back, on `raw`
    alone, still did). Every pack rule whose code reads `raw`, found from the packs (a new
    one is covered, or fails here by name), is evaluated live (alarms.evaluate at NOW, the rules loop's path) on a
    fixture that must make it fire, and must. Fails on 8259439 (night load, demand spike, voltage, flatline)."""
    import re

    from baler.haystack_import import import_records
    from baler.single import alarms, rule_packs
    from baler.single import history as hist
    from baler.single.app import App

    raw_rules = {k for k, s in rule_packs.RULES.items() if re.search(r"\braw\b", s["code"])}
    assert raw_rules and {"sensor_flat", "meter_register_back", "meter_demand_spike"} <= raw_rules, raw_rules
    untested = sorted(raw_rules - set(_RAW_FIRES))
    assert not untested, f"pack rules on stored values (raw) with no live firing fixture here: {untested}"

    M, site = dataset.M, {"_kind": "ref", "val": "raw"}
    recs = [{"id": site, "dis": "Raw", "site": M, "tz": "New_York"},
            {"id": {"_kind": "ref", "val": "raw.mtr"}, "dis": "Raw meter", "equip": M, "meter": M, "elec": M,
             "siteRef": site}]
    for bid, markers, unit, _ in _RAW_FIRES.values():
        recs.append({"id": {"_kind": "ref", "val": bid}, "dis": bid, "point": M, "his": M, "kind": "Number",
                     "unit": unit, "tz": "New_York", "siteRef": site, "equipRef": {"_kind": "ref", "val": "raw.mtr"},
                     **dataset._markers(markers)})
    a = App(tmp_path, graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(U + bid, v, t, None) for bid, _, _, series in _RAW_FIRES.values()
                                           for t, v in series()])
        silent = {}
        for key in sorted(raw_rules):
            res = alarms.evaluate(a, _rule(key), now=_RAW_NOW)
            found = {_short(p) for p in res.get("matches") or {}}
            if not res["ok"] or _RAW_FIRES[key][0] not in found:
                silent[key] = res.get("error") or sorted(found)
        assert not silent, f"rules on stored values that did not fire live on their fixture: {silent}"
    finally:
        a.close()


# ------------------------------------------------------------------ a gate gone off wins over a stale target row
# (round-3 review, BLOCKING): feccc4f judged every rule at its target's own last reading when the end row was
# False, so a gated rule fired on the target's stale row after its fan had gone off: equipment that is off opened
# and kept alarms, costed.

def _mini_app(tmp_path, recs, rows):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path, graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    return a


def _ref(v):
    return {"_kind": "ref", "val": v}


def _pt(bid, equip, tags, unit=None, kind="Number", **kw):
    return {"id": _ref(bid), "dis": bid, "point": dataset.M, "his": dataset.M, "kind": kind, "tz": "New_York",
            "equipRef": _ref(equip), "siteRef": _ref("g"), **({"unit": unit} if unit else {}),
            **dataset._markers(tags), **kw}


_G_SITE = {"id": _ref("g"), "dis": "G", "site": dataset.M, "tz": "New_York", "geoCountry": "US"}


def test_a_gated_rule_does_not_fire_on_its_targets_last_reading_after_the_fan_went_off(tmp_path):
    """Reviewer's probe_live_gate.py: AHU discharge air 70 °F against a 55 °F setpoint every 15 minutes, its fan
    status every 5 minutes, off from 12:05; judged live at 12:14. The fan is off: no fault (a04bc89 matched on the
    12:00 row)."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    recs = [_G_SITE, {"id": _ref("a"), "dis": "AHU", "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("g")},
            _pt("a.dat", "a", "discharge air temp sensor", "°F"), _pt("a.datsp", "a", "discharge air temp sp", "°F"),
            _pt("a.sfs", "a", "discharge air fan run sensor", kind="Bool")]
    rows, t = [], now.replace(minute=0) - timedelta(hours=3)
    while t <= now:
        if t.minute % 15 == 0:
            rows += [(U + "a.dat", 70.0, t, "°F"), (U + "a.datsp", 55.0, t, "°F")]
        rows.append((U + "a.sfs", t < now - timedelta(minutes=10), t, None))
        t += timedelta(minutes=5)
    a = _mini_app(tmp_path, recs, rows)
    try:
        res = alarms.evaluate(a, _rule("ahu_dat_sp"), now=now)
        assert res["ok"] and not res["matches"], res.get("matches")
    finally:
        a.close()


def test_a_change_of_value_damper_does_not_fire_after_its_air_handlers_fan_went_off(tmp_path):
    """Reviewer's probe_cov_damper2.py: a VAV damper trended on change of value, at 100 % (read 122 and 47 minutes
    ago); its AHU's fan reported every 5 minutes, off for the last 25. VAV damper pinned is gated on that fan: no
    fault (a04bc89 matched)."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 18, 2, tzinfo=UTC)
    recs = [_G_SITE, {"id": _ref("a"), "dis": "AHU", "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("g")},
            _pt("a.sfs", "a", "discharge air fan run sensor", kind="Bool"),
            {"id": _ref("v"), "dis": "VAV", "equip": dataset.M, "vav": dataset.M, "siteRef": _ref("g"), "airRef": _ref("a")},
            _pt("v.dmp", "v", "damper cmd", "%", hisMode="cov")]
    rows = [(U + "v.dmp", 100.0, now - timedelta(minutes=122), "%"), (U + "v.dmp", 100.0, now - timedelta(minutes=47), "%")]
    t = now.replace(minute=0) - timedelta(hours=8)
    while t <= now:
        rows.append((U + "a.sfs", t < now - timedelta(minutes=25), t, None))
        t += timedelta(minutes=5)
    a = _mini_app(tmp_path, recs, rows)
    try:
        res = alarms.evaluate(a, _rule("vav_damper_pinned"), now=now)
        assert res["ok"] and not res["matches"], res.get("matches")
    finally:
        a.close()


# Each gated pack rule (its code reads running() or occupied()): the value of its target and of each point it reads
# beside it (by sib filter) that make it a fault while its gate is on. A gated rule added to the packs without one
# here fails the guard below, by name.
_GATED = {
    "ahu_dat_sp": (70.0, "°F", {"discharge and air and temp and sp": (55.0, "°F")}),
    "ahu_static_sp": (2.0, "inH₂O", {"discharge and air and pressure and sp": (1.0, "inH₂O")}),
    "ahu_heat_cool": (40.0, "%", {"cool and valve and cmd": (40.0, "%")}),
    "ahu_econ_missed": (50.0, "%", {"outside and air and temp and sensor": (60.0, "°F"),
                                    "return and air and temp and sensor": (72.0, "°F"),
                                    "outside and air and damper and cmd": (20.0, "%")}),
    "ahu_excess_oa": (80.0, "%", {"outside and air and temp and sensor": (85.0, "°F"),
                                  "return and air and temp and sensor": (72.0, "°F"),
                                  "cool and valve and cmd": (50.0, "%")}),
    "ahu_mat_bounds": (100.0, "°F", {"outside and air and temp and sensor": (50.0, "°F"),
                                     "return and air and temp and sensor": (72.0, "°F")}),
    "ahu_cool_saturated": (100.0, "%", {"discharge and air and temp and sensor": (70.0, "°F"),
                                        "discharge and air and temp and sp": (55.0, "°F")}),
    "vav_zone_sp": (80.0, "°F", {"zone and air and temp and sp": (72.0, "°F")}),
    "vav_zone_cold": (60.0, "°F", {}),
    "vav_zone_hot": (85.0, "°F", {}),
    "vav_flow_sp": (100.0, "cfm", {"discharge and air and flow and sp": (500.0, "cfm")}),
    "vav_damper_pinned": (100.0, "%", {}),
    "vav_reheat_cooling": (50.0, "%", {"zone and air and temp and sensor": (78.0, "°F"),
                                       "zone and air and temp and sp": (72.0, "°F")}),
    "chw_supply_sp": (60.0, "°F", {"leaving and chilled and water and temp and sp": (44.0, "°F")}),
    "chw_low_dt": (44.0, "°F", {"entering and chilled and water and temp and sensor": (46.0, "°F")}),
    "hw_supply_low": (100.0, "°F", {"leaving and hot and water and temp and sp": (180.0, "°F")}),
    "rtu_dat_sp": (70.0, "°F", {"discharge and air and temp and sp": (55.0, "°F")}),
}


def test_no_gated_rule_fires_live_after_its_gate_went_off(tmp_path):
    """Fail-safe guard (round-3 review): every pack rule gated on a run status or occupancy, found from the packs
    (running( or occupied( in its code; one added without a fixture here fails by name). Each gets two units: on
    one the gate (its fan, its air handler's fan, its run status) stays on and the rule must fire live; on the
    other the gate goes off 10 minutes before NOW, after the target's last reading (every 15 minutes, the last at
    NOW - 14 min; the gate every 5), and it must not. Fails on a04bc89."""
    import re

    from baler.single import alarms, rule_packs

    gated = {k for k, s in rule_packs.RULES.items() if re.search(r"\b(running|occupied)\(", s["code"])}
    assert len(gated) >= 10 and {"ahu_dat_sp", "vav_damper_pinned", "chw_supply_sp"} <= gated, gated
    untested = sorted(gated - set(_GATED))
    assert not untested, f"gated pack rules with no fixture here: {untested}"

    now = datetime(2026, 3, 20, 16, 14, tzinfo=UTC)  # 12:14 in New York, a Friday
    recs, rows, target = [_G_SITE], [], {}

    def words(flt):
        return rule_packs._says_points(flt)

    for key in sorted(gated):
        code = rule_packs.RULES[key]["code"]
        kind = rule_packs.needs(key)[0][0]
        value, unit, sibs = _GATED[key]
        air = "air=True" in code
        for state in ("on", "off"):
            e = f"{key}.{state}"
            recs.append({"id": _ref(e), "dis": e, "equip": dataset.M, kind: dataset.M, "siteRef": _ref("g"),
                         **({"airRef": _ref(e + ".ahu")} if air else {})})
            gate_equip = e + ".ahu" if air else e
            if air:
                recs.append({"id": _ref(gate_equip), "dis": gate_equip, "equip": dataset.M, "ahu": dataset.M,
                             "siteRef": _ref("g")})
            gate_tags = "run sensor" if "RUN_STATUS" in code else "discharge air fan run sensor"
            recs.append(_pt(gate_equip + ".gate", gate_equip, gate_tags, kind="Bool"))
            recs.append(_pt(e + ".t", e, words(rule_packs.RULES[key]["filter"]), unit))
            target[(key, state)] = e + ".t"
            for i, (f, (v, u)) in enumerate(sibs.items()):
                recs.append(_pt(f"{e}.s{i}", e, words(f), u))
            t = now.replace(minute=0) - timedelta(hours=4)
            while t <= now:
                if t.minute % 15 == 0:
                    rows.append((U + e + ".t", value, t, unit))
                    rows += [(U + f"{e}.s{i}", v, t, u) for i, (v, u) in enumerate(sibs.values())]
                rows.append((U + gate_equip + ".gate", state == "on" or t < now - timedelta(minutes=10), t, None))
                t += timedelta(minutes=5)
    a = _mini_app(tmp_path, recs, rows)
    try:
        wrong = {}
        for key in sorted(gated):
            res = alarms.evaluate(a, _rule(key), now=now)
            found = {_short(p) for p in res.get("matches") or {}}
            if not res["ok"]:
                wrong[key] = res.get("error")
            elif target[(key, "on")] not in found:
                wrong[key] = f"the fixture doesn't fire with the gate on: {sorted(found)} {_nj(res)}"
            elif target[(key, "off")] in found:
                wrong[key] = "fired live with its gate off"
        assert not wrong, wrong
    finally:
        a.close()


def test_a_rule_on_stored_values_with_a_gate_does_not_fire_after_the_gate_went_off(tmp_path):
    """A person's rule on `raw` (judged at its target's own last reading, feccc4f) that is also gated on the fan:
    a flatlined discharge air temperature with the fan on fires live; with the fan gone off after the target's
    last reading it doesn't (the gate's later reading wins)."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    recs = [_G_SITE]
    rows, t = [], now.replace(minute=0) - timedelta(hours=8)
    for e in ("on", "off"):
        recs += [{"id": _ref(e), "dis": e, "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("g")},
                 _pt(e + ".dat", e, "discharge air temp sensor", "°F"),
                 _pt(e + ".sfs", e, "discharge air fan run sensor", kind="Bool")]
    while t <= now:
        for e in ("on", "off"):
            if t.minute % 15 == 0:
                rows.append((U + e + ".dat", 55.0, t, "°F"))
            rows.append((U + e + ".sfs", e == "on" or t < now - timedelta(minutes=10), t, None))
        t += timedelta(minutes=5)
    a = _mini_app(tmp_path, recs, rows)
    try:
        rule = {"id": "g", "form": "frame", "name": "flat while running", "lookback_min": 360,
                "filter": "discharge and air and temp and sensor and equipRef->ahu",
                "code": "w = raw.rolling('6h')\n(w.max() - w.min()).lt(1e-6) & w.count().ge(12) & running(FAN_STATUS)"}
        res = alarms.evaluate(a, rule, now=now)
        assert res["ok"] and {_short(p) for p in res["matches"]} == {"on.dat"}, res.get("matches")
    finally:
        a.close()


def test_a_total_under_a_cent_is_never_a_bare_zero(tmp_path):
    """Round-3 review (probe_tiny_total.py): one fault of 10 minutes at 0.02 an hour costs 0.0033. Its row said
    "< 0.01", but the totals, by site and by rule rounded the sum to 0.0, and the header, a dashboard's tile and the
    reports said "0.00". Every total under a cent that isn't zero is kept (two significant figures), flagged, and
    shown "< 0.01"."""
    from baler.single import dashboards, faults
    from baler.single.app import App

    a = App(tmp_path, graph_in_memory=True)
    try:
        f = faults.summarize(a, [("r", U + "s1.ahu1.dat", 0.0, 600.0, 1)], 0.0, 3600.0,
                             {"r": {"name": "r", "cost_per_hour": 0.02}})
    finally:
        a.close()
    tot = f["totals"]
    assert 0 < tot["cost"] < 0.005 and tot["cost_below_cent"], tot
    assert all(0 < x["cost"] < 0.005 for x in f["by_site"] + f["by_rule"]), (f["by_site"], f["by_rule"])
    assert dashboards._money(tot).startswith("< 0.01"), dashboards._money(tot)
    tile = {"kind": "faults", "totals": tot, "rows": f["rows"], "by_site": f["by_site"]}
    v = {"name": "d", "tiles": [{"type": "faults", "title": "Faults", "data": tile}], "generated_at": "2026-12-24T00:00",
         "scope": {}, "range": "today", "resolved": None}
    text = dashboards.render_text(v)
    assert "cost < 0.01" in text and "0.00" not in text, text
    html = dashboards.render_html(v)
    assert "cost &lt; 0.01" in html and "0.00" not in html


# Pack rules that read points beside their target (sib) without a gate: values that make each a fault.
_SIBS_ONLY = {
    "ahu_fan_mismatch": (True, None, {"discharge and air and fan and run and cmd": (False, None)}),
    "vav_occupied_no_flow": (10.0, "cfm", {"occupied and sensor": (True, None),
                                          "discharge and air and flow and sp": (500.0, "cfm")}),
    "chiller_mismatch": (True, None, {"enable and cmd": (False, None)}),
    "hw_low_dt": (150.0, "°F", {"entering and hot and water and temp and sensor": (145.0, "°F"),
                                "fire and sensor": (50.0, "%")}),
    "rtu_heat_cool": (1.0, None, {"cool and cmd": (1.0, None)}),
}


def test_no_rule_is_judged_live_on_an_input_staler_than_its_allowance(tmp_path):
    """The engine's live-judging rule (round-3 review, orchestrator ruling), guard (c): a rule judges a moment only
    when its target and every input and gate it reads are valid then, each within its own allowance. Every pack
    rule that reads a point beside its target or a gate, found from the packs (one without a fixture here fails by
    name), gets a unit with every input fresh, which must fire live, and one unit per input with that input's last
    reading older than its allowance (baler.single.validity; every input reads every 15 minutes, so its allowance is
    the 2-hour floor: a sibling is left the rule's lookback and an hour, plus 45 minutes, a run status a day and an
    hour) and the rest fresh, which must not fire and must say it is not judged now. Each unit is on a site of its
    own: its own outside air sensor is then its site's too, so outside air has no other source to stand in (round
    5: a site's outside air stands in for the unit's, sib(...).fillna(site_oat())). Before (b089e2f) a sibling had no
    allowance at all: a setpoint read a day ago was used as if read now."""
    import re

    from baler.single import alarms, rule_packs

    keys = {k for k, s in rule_packs.RULES.items()
            if rule_packs.needs(k)[1] or re.search(r"\b(running|occupied)\(", s["code"])}
    fixtures = {**_GATED, **_SIBS_ONLY}
    untested = sorted(keys - set(fixtures))
    assert not untested, f"pack rules reading other inputs with no fixture here: {untested}"
    now = datetime(2026, 3, 20, 16, 14, tzinfo=UTC)  # 12:14 in New York, a Friday
    start = now - timedelta(hours=30)
    recs, rows, units = [_G_SITE], [], {}

    def series(bid, value, unit, until):
        t = start
        while t <= until:
            rows.append((U + bid, value, t, unit))
            t += timedelta(minutes=15)

    def kind(v):
        return "Bool" if isinstance(v, bool) else "Number"

    for key in sorted(keys):
        spec = rule_packs.RULES[key]
        code, look = spec["code"], timedelta(minutes=spec["lookback_min"])
        gated = bool(re.search(r"\b(running|occupied)\(", code))
        air = "air=True" in code
        value, unit, sibs = fixtures[key]
        inputs = [(f"s{i}", f, v, u) for i, (f, (v, u)) in enumerate(sibs.items())] + ([("gate", None, True, None)] if gated else [])
        for state in ["fresh"] + [x[0] for x in inputs]:
            e = f"{key}.{state}"
            site = _ref(e + ".site")
            recs.append({**_G_SITE, "id": site, "dis": e + " site"})
            recs.append({"id": _ref(e), "dis": e, "equip": dataset.M, rule_packs.needs(key)[0][0]: dataset.M,
                         "siteRef": site, **({"airRef": _ref(e + ".ahu")} if air else {})})
            if air:
                recs.append({"id": _ref(e + ".ahu"), "dis": e + ".ahu", "equip": dataset.M, "ahu": dataset.M,
                             "siteRef": site})
            recs.append(_pt(e + ".t", e, rule_packs._says_points(spec["filter"]), unit, kind=kind(value),
                            siteRef=site))
            series(e + ".t", value, unit, now - timedelta(minutes=5))
            units[(key, state)] = e + ".t"
            for name, f, v, u in inputs:
                if name == "gate":
                    owner = e + ".ahu" if air else e
                    tags = "run sensor" if "RUN_STATUS" in code else "discharge air fan run sensor"
                    recs.append(_pt(f"{e}.gate", owner, tags, kind="Bool", siteRef=site))
                    stale = timedelta(hours=24 + 1)  # STATUS_MAX_AGE_H (the frame's) and an hour
                else:
                    recs.append(_pt(f"{e}.{name}", e, rule_packs._says_points(f), u, kind=kind(v), siteRef=site))
                    stale = look + timedelta(hours=1, minutes=45)
                series(f"{e}.{name}", v, u, now - (stale if state == name else timedelta(minutes=5)))
    a = _mini_app(tmp_path, recs, rows)
    try:
        wrong = {}
        for key in sorted(keys):
            res = alarms.evaluate(a, _rule(key), now=now)
            found = {_short(p) for p in res.get("matches") or {}}
            said = {_short(p): x for p, x in (res.get("not_judged") or {}).items()}
            nj = {k for k, x in said.items() if x.get("now")}
            for (k, state), pid in units.items():
                if k != key:
                    continue
                if not res["ok"]:
                    wrong[key] = res.get("error")
                elif state == "fresh" and pid not in found:
                    wrong[(key, state)] = f"doesn't fire with every input fresh: {said.get(pid)}"
                elif state != "fresh" and pid in found:
                    wrong[(key, state)] = f"fired on an input staler than its allowance: {said.get(pid)}"
                elif state != "fresh" and pid not in nj:
                    wrong[(key, state)] = "not said to be not judged now"
        assert not wrong, wrong
    finally:
        a.close()


# ------------------------------------------------------------------ inputs valid by their own cadence (round 5)

def _unit_app(tmp_path, units, now):
    """units: {name: (kind marker, [(bid, tags, unit, kind, extra, [(t, v)])])}, each on a site of its own."""
    recs, rows = [], []
    for e, (kind, pts) in units.items():
        site = _ref(e + ".site")
        recs += [{**_G_SITE, "id": site, "dis": e}, {"id": _ref(e), "dis": e, "equip": dataset.M, kind: dataset.M,
                                                     "siteRef": site}]
        for bid, tags, unit, pk, extra, series in pts:
            rec = _pt(f"{e}.{bid}", e, tags, unit, kind=pk, siteRef=site, **extra)
            if extra.get("equipRef", 1) is None:
                rec.pop("equipRef")
            recs.append(rec)
            rows += [(U + f"{e}.{bid}", v, t, unit) for t, v in series]
    return _mini_app(tmp_path, recs, rows)


def _steps(now, until, step, v, hours=30):
    t, out = now - timedelta(hours=hours), []
    while t <= until:
        out.append((t, v))
        t += step
    return out


def test_outside_air_read_long_ago_is_not_judged(tmp_path):
    """Round-4 review (finding 1, probe_oat_stale.py): site_oat() forward-filled the site's outside air with no
    limit, so a reading taken 72 hours ago let "boiler firing in warm weather" fire now. Outside air is an input
    like any other: valid for its own measured cadence (validity). Hourly outside air read 50 minutes ago: judged,
    fires; read once 72 hours ago: not judged, said so. And as a stand-in (sib(...).fillna(site_oat())): an AHU
    whose own outside air sensor is stale is judged on its site's fresh one, and not judged where both are stale."""
    from baler.single import alarms

    now = datetime(2026, 3, 20, 16, 14, tzinfo=UTC)
    m, h = timedelta(minutes=15), timedelta(hours=1)
    oat = lambda series: ("oat", "outside air temp sensor", "°F", "Number", {"equipRef": None}, series)
    fire = ("fire", "fire sensor", "%", "Number", {}, _steps(now, now - timedelta(minutes=4), m, 50.0))
    a = _unit_app(tmp_path, {"fresh": ("boiler", [fire, oat(_steps(now, now - timedelta(minutes=50), h, 75.0))]),
                             "old": ("boiler", [fire, oat([(now - timedelta(hours=72), 75.0)])])}, now)
    try:
        res = alarms.evaluate(a, _rule("boiler_warm_weather"), now=now)
        assert res["ok"], res
        assert {_short(p) for p in res["matches"]} == {"fresh.fire"}, res["matches"]
        nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
        assert "outside air gone quiet" in nj["old.fire"]["reason"], nj
    finally:
        a.close()


def test_a_sites_outside_air_stands_in_for_a_units_own(tmp_path):
    """ahu_econ_missed reads sib('outside air temp sensor').fillna(site_oat()): the unit's own sensor and its site's
    are two sources of one input, and the point is not judged only where every source it has is unknown (no
    over-suppression). An AHU with no sensor of its own: judged on its site's weather point while that is fresh
    (fires), not judged once it is 5 hours quiet. Two AHUs on one site, A's own sensor fresh and B's 5 hours quiet:
    A fires whichever sensor the site's outside air is taken from (B's stale one must not stop it); B fires on A's
    if that is the site's, else is not judged, said so: never clean."""
    from baler.single import alarms

    now = datetime(2026, 3, 20, 16, 14, tzinfo=UTC)
    m, fresh_until, quiet = timedelta(minutes=15), now - timedelta(minutes=5), now - timedelta(hours=5)

    def pts(own_until=None, site_until=None):
        out = [("ccv", "cool valve cmd", "%", "Number", {}, _steps(now, fresh_until, m, 50.0)),
               ("rat", "return air temp sensor", "°F", "Number", {}, _steps(now, fresh_until, m, 72.0)),
               ("dmp", "outside air damper cmd", "%", "Number", {}, _steps(now, fresh_until, m, 20.0)),
               ("sfs", "discharge air fan run sensor", None, "Bool", {}, _steps(now, fresh_until, m, True))]
        if own_until:
            out.append(("oa", "outside air temp sensor", "°F", "Number", {}, _steps(now, own_until, m, 60.0)))
        if site_until:
            out.append(("wx", "weather air temp sensor", "°F", "Number", {"equipRef": None},
                        _steps(now, site_until, timedelta(hours=1), 60.0)))
        return out
    # the two AHUs sharing a site
    recs, rows = [], []
    site = _ref("ab.site")
    recs.append({**_G_SITE, "id": site, "dis": "ab"})
    for e, own_until in (("A", fresh_until), ("B", quiet)):
        recs.append({"id": _ref(e), "dis": e, "equip": dataset.M, "ahu": dataset.M, "siteRef": site})
        for bid, tags, unit, pk, extra, series in pts(own_until=own_until):
            recs.append(_pt(f"{e}.{bid}", e, tags, unit, kind=pk, siteRef=site, **extra))
            rows += [(U + f"{e}.{bid}", v, t, unit) for t, v in series]
    (tmp_path / "ab").mkdir()
    (tmp_path / "wx").mkdir()
    b = _mini_app(tmp_path / "ab", recs, rows)
    a = _unit_app(tmp_path / "wx", {"wxfresh": ("ahu", pts(site_until=fresh_until)),
                                    "wxquiet": ("ahu", pts(site_until=quiet))}, now)
    try:
        for app_, want, said in ((a, {"wxfresh.ccv"}, {"wxquiet.ccv"}), (b, None, None)):
            res = alarms.evaluate(app_, _rule("ahu_econ_missed"), now=now)
            assert res["ok"], res
            got = {_short(p) for p in res["matches"]}
            nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
            if want is not None:
                assert got == want and set(nj) == said and "outside air gone quiet" in nj["wxquiet.ccv"]["reason"], (got, nj)
            else:
                assert "A.ccv" in got and "A.ccv" not in nj, (got, nj)
                assert ("B.ccv" in got) != ("B.ccv" in nj), (got, nj)
    finally:
        a.close()
        b.close()


def test_an_input_is_valid_for_its_own_cadence_both_ways(tmp_path):
    """Round-4 review (finding 2, probe_edges.py case E): df7b1c0 gave every sibling one allowance (the lookback and
    an hour; 24 h for change of value), so a change-of-value setpoint holding steady for more than a day read "not
    judged" while its AHU reported (before df7b1c0 it fired). Each input is now valid by its own cadence
    (baler.single.validity): a change-of-value setpoint written 30 h ago, its AHU reporting: fires; a setpoint that
    really arrives hourly, 2.5 h after its last reading (3 x its hour): fires; a 15-minute setpoint quiet for 5
    hours: not judged, said so."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    m, fresh_until = timedelta(minutes=5), now - timedelta(minutes=2)

    def unit(sp, extra=None):
        return ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {}, _steps(now, fresh_until, m, 70.0)),
                        ("sfs", "discharge air fan run sensor", None, "Bool", {}, _steps(now, fresh_until, m, True)),
                        ("datsp", "discharge air temp sp", "°F", "Number", extra or {}, sp)])
    a = _unit_app(tmp_path, {
        "cov": unit([(now - timedelta(hours=30), 55.0)], {"hisMode": "cov"}),
        "hourly": unit(_steps(now, now - timedelta(hours=2, minutes=30), timedelta(hours=1), 55.0)),
        "dead": unit(_steps(now, now - timedelta(hours=5), timedelta(minutes=15), 55.0))}, now)
    try:
        res = alarms.evaluate(a, _rule("ahu_dat_sp"), now=now)
        assert res["ok"], res
        assert {_short(p) for p in res["matches"]} == {"cov.dat", "hourly.dat"}, (res["matches"], _nj(res))
        nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
        assert set(nj) == {"dead.dat"} and "no reading for 2 h" in nj["dead.dat"]["reason"], nj
    finally:
        a.close()



def test_the_stale_sensor_rule_and_validity_give_one_answer(tmp_path):
    """Round 5 follow-up: silent(60), behind "Sensor not reporting", measured a rhythm of its own (3 x the 95th
    percentile of the point's gaps, at least an hour), while validity holds a reading valid for 3 x its median gap,
    at least 2 hours: a 15-minute point quiet 90 minutes was "not reporting" to the stale-sensor rule and valid to
    every other rule. silent() now asks validity. Quiet 90 minutes: valid, and the rule does not fire; quiet 3
    hours: not valid, and it fires; a person's silent(240) asks for a later verdict only (a 4 h floor)."""
    from baler.single import alarms, validity

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    q = timedelta(minutes=15)

    def unit(quiet):
        return ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                         _steps(now, now - quiet, q, 55.0))])
    a = _unit_app(tmp_path, {"q90": unit(timedelta(minutes=90)), "q3h": unit(timedelta(hours=3))}, now)
    try:
        for name, want in (("q90", True), ("q3h", False)):
            times = [t.timestamp() for t, _ in _steps(now, now - (timedelta(minutes=90) if name == "q90"
                                                                    else timedelta(hours=3)), q, 0)]
            assert validity.validity({"times": times}, now.timestamp())[0] is want, name
        res = alarms.evaluate(a, _rule("sensor_stale"), now=now)
        assert res["ok"], res
        assert {_short(p) for p in res["matches"]} == {"q3h.dat"}, res["matches"]
        res = alarms.evaluate(a, {**_rule("sensor_stale"), "code": "silent(240)"}, now=now)
        assert res["ok"] and not res["matches"], res.get("matches")
    finally:
        a.close()


# ------------------------------------------------------------------ validity's settings (round-5 review, MEDIUM 2)
_DAT = {"id": "v", "form": "frame", "name": "v", "filter": "discharge and air and temp and sensor", "lookback_min": 60,
        "code": "his.gt(0)"}


def _quiet_units(tmp_path, now, quiet, step=timedelta(minutes=5), name="q"):
    return _unit_app(tmp_path, {name: ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                                                _steps(now, now - quiet, step, 55.0))])}, now)


def test_a_sites_validity_setting_moves_every_rules_floor_and_says_so(tmp_path):
    """validity's floor and factor are the site's `validity` setting (our defaults, not from a standard: 120 minutes
    and 3), shown as such. A 5-minute point quiet 45 minutes: judged by default (its reading stands 2 h); with the
    site's floor at 30 minutes, not judged now, and the reason names the setting; quiet 3 hours by default, the
    reason says it is the site default and where to change it."""
    from baler.single import alarms, site_settings

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    a = _quiet_units(tmp_path, now, timedelta(minutes=45))
    try:
        rows = {x["key"]: x for x in site_settings.listing(a)}
        assert "validity" in rows, sorted(rows)
        row = rows["validity"]
        assert row["default"] == {"floor_minutes": 120, "factor": 3} and row["basis"] == "our defaults, not from a standard"
        res = alarms.evaluate(a, _DAT, now=now)
        assert {_short(p) for p in res["matches"]} == {"q.dat"}, res
        site_settings.put(a, {"validity": {"floor_minutes": 30}}, "admin@example.com")
        res = alarms.evaluate(a, _DAT, now=now)
        assert not res["matches"], res["matches"]
        nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
        assert nj["q.dat"]["reason"].startswith("no reading for 0.5 h (site setting; change it in Settings)"), nj
    finally:
        a.close()
    b = _quiet_units(tmp_path / "b", now, timedelta(hours=3))
    try:
        res = alarms.evaluate(b, _DAT, now=now)
        nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
        assert nj["q.dat"]["reason"].startswith("no reading for 2 h (site default; change it in Settings)"), nj
    finally:
        b.close()


def test_a_rules_own_validity_parameter_and_silent_minutes_set_its_floor_either_way(tmp_path):
    """A rule's parameters validity_floor_minutes and validity_factor override the site's for that rule; silent(N)
    sets its own floor in both directions. A 5-minute point quiet 45 minutes: silent() (the site's 2 h) does not
    fire, silent(30) does, silent(60) does not; a rule with validity_floor_minutes 30 does not judge it, and says
    the setting is the rule's."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    a = _quiet_units(tmp_path, now, timedelta(minutes=45))
    try:
        got = {code: bool(alarms.evaluate(a, {**_DAT, "code": code}, now=now)["matches"])
               for code in ("silent()", "silent(30)", "silent(60)")}
        assert got == {"silent()": False, "silent(30)": True, "silent(60)": False}, got
        res = alarms.replay(a, _DAT, (now - timedelta(hours=2)).timestamp(), now.timestamp(), step_s=900,
                            params={"validity_floor_minutes": 30})
        assert res["ok"], res
        nj = {_short(p): x for p, x in res["not_judged_points"].items() if x.get("now")}
        assert nj["q.dat"]["reason"].startswith("no reading for 0.5 h (this rule's setting)"), nj
    finally:
        a.close()


def test_a_rule_parameter_through_the_tuning_table_sets_the_floor(tmp_path):
    """The per-rule setting is an ordinary parameter of the rule's periods calc, set through the tuning table
    (calc_params.set_override): the pack's stale-sensor code (silent()) on a 15-minute point that stops is not
    reporting 2 h after its last reading by default, and 45 minutes after (3 x its gap) with the site's override
    of validity_floor_minutes at 30."""
    from baler.single import calc_engine, calc_params, calcs

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    stop = now - timedelta(hours=6)
    a = _unit_app(tmp_path, {"q": ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                                            _steps(now, stop, timedelta(minutes=15), 55.0, hours=24))])}, now)
    try:
        spec = {"name": "stale", "shape": "periods", "targets": "discharge and air and temp and sensor",
                "expr": "silent()", "lookback_min": 60, "step": 900, "severity": "warning",
                "params": {"validity_floor_minutes": {"type": "number", "unit": "min", "default": 120, "min": 1,
                                                      "max": 10080, "doc": "validity's floor for this rule"}}}
        c = calcs.save(a, spec, "admin@example.com")["id"]
        calc_engine.tick(a, int(now.timestamp() * 1000))
        last = _steps(now, stop, timedelta(minutes=15), 0, hours=24)[-1][0].timestamp()
        with a.pool.connection() as conn:
            opened = [r[0] for r in conn.execute("SELECT opened_at FROM alarms WHERE calc_id = ?", (c,))]
        assert opened and min(opened) == pytest.approx(last + 2 * 3600, abs=900), (opened, last)
        calc_params.set_override(a, c, "validity_floor_minutes", "site", "q.site", 30, "admin@example.com")
        calc_engine.tick(a, int(now.timestamp() * 1000) + 600_000)
        with a.pool.connection() as conn:
            opened = [r[0] for r in conn.execute("SELECT opened_at FROM alarms WHERE calc_id = ?", (c,))]
        assert opened and min(opened) == pytest.approx(last + 45 * 60, abs=900), (opened, last)
    finally:
        a.close()


def test_every_pack_rule_takes_its_validity_settings_in_its_tuning_table(tmp_path):
    """Round 7, L2: every pack rule judges through validity, so each declares validity_floor_minutes and
    validity_factor (no value of its own: the site's setting stands until an override sets one). The pack's
    stale-sensor rule, moved to a calc: the tuning table takes a site override of the floor (it refused: the
    parameter wasn't declared), and with none, the site's validity setting moves it."""
    from baler.single import (
        alarms,
        calc_engine,
        calc_params,
        calc_periods,
        rule_packs,
        site_settings,
    )

    for k, spec in rule_packs.RULES.items():
        ps = spec.get("params") or {}
        assert {"validity_floor_minutes", "validity_factor"} <= set(ps), k
        assert all(ps[p]["default"] is None and ps[p].get("inherits") for p in ("validity_floor_minutes",
                                                                                  "validity_factor")), k
    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    stop = now - timedelta(hours=8)
    a = _unit_app(tmp_path, {"q": ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                                            _steps(now, stop, timedelta(minutes=15), 55.0, hours=24))])}, now)
    try:
        rule_packs.apply(a, ["sensor_stale"], backfill_days=0)
        rule = next(r for r in alarms.rules(a) if r.get("pack_rule") == "sensor_stale")
        c = calc_periods.migrate_rule(a, rule, "admin@example.com", now=now.timestamp() - 86400)
        last = _steps(now, stop, timedelta(minutes=15), 0, hours=24)[-1][0].timestamp()

        def opened(at):
            calc_engine.tick(a, int(at.timestamp() * 1000))
            with a.pool.connection() as conn:
                return min([r[0] for r in conn.execute("SELECT opened_at FROM alarms WHERE calc_id = ? AND "
                                                       "point_uri LIKE '%dat'", (c,))] or [None])
        assert opened(now) == pytest.approx(last + 2 * 3600, abs=900)
        site_settings.put(a, {"validity": {"floor_minutes": 240}}, "admin@example.com")
        assert opened(now + timedelta(minutes=10)) == pytest.approx(last + 4 * 3600, abs=900)
        try:
            calc_params.set_override(a, c, "validity_floor_minutes", "site", "q.site", 30, "admin@example.com")
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"the tuning table refused the pack rule's validity floor: {e}")
        assert opened(now + timedelta(minutes=20)) == pytest.approx(last + 45 * 60, abs=900)
    finally:
        a.close()


def test_the_stated_allowance_is_made_from_validitys_constants_and_stale_has_one_definition():
    """Round 7, L3: every text that states how long a reading stands (the stale-sensor rule, the packs' and the site
    setting's docs, silent()'s doc) is validity.allowance_range(), made from its constants: no "2 and 24 hours"
    written anywhere in the code; and the starter template "stale" is the pack's silent(), not an hour of its own."""
    import re

    from baler.single import alarms, rule_library, rule_packs, site_settings, validity

    src = Path(__file__).resolve().parents[1] / "src" / "baler"
    said = re.compile(r"\b2 (and|to) 24 h|between 2 and 24|2 h and 3\b|at most 24 hours", re.IGNORECASE)
    hits = [f"{p.relative_to(src)}:{i}" for p in src.rglob("*.py") for i, line in enumerate(p.read_text().splitlines(), 1)
            if said.search(line)]
    assert not hits, hits
    assert hasattr(validity, "allowance_range")
    text = validity.allowance_range()
    for k in ("FLOOR_S", "CEILING_S"):
        assert f"{getattr(validity, k) / 3600:g}" in text
    assert str(validity.N_GAPS) in text and f"{validity.BOUND:g}" in text and f"{validity.FACTOR:g}" in text
    assert text in rule_packs.RULES["sensor_stale"]["description"]
    assert text in site_settings.DOCS["validity"] and text in rule_packs.__doc__ and text in alarms.FRAME_HELPERS
    stale = rule_library.TEMPLATES["stale"]
    assert stale["code"] == rule_packs.RULES["sensor_stale"]["code"] and stale.get("form") == "frame"


def test_no_setting_makes_a_point_stale_between_its_normal_readings(tmp_path):
    """The bound: whatever the floor and factor, a reading stands at least 1.5 x the point's measured gap (the
    ceiling doesn't cap it), and the reason says so when the bound decided it. Site floor 1 minute, factor 1: a 15-minute
    point 20 minutes after its last reading is judged; 30 minutes after, not judged, "held to 1.5 x its usual
    gap" (35 minutes after: over the 22.5 minutes it stands)."""
    from baler.single import alarms, site_settings

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    for quiet, judged in ((timedelta(minutes=15), True), (timedelta(minutes=30), False)):
        a = _quiet_units(tmp_path / str(quiet.seconds), now, quiet, step=timedelta(minutes=15))
        try:
            assert "validity" in {x["key"] for x in site_settings.listing(a)}  # a site setting
            site_settings.put(a, {"validity": {"floor_minutes": 1, "factor": 1}}, "admin@example.com")
            # judged 5 minutes after the point's grid: its last reading 20 (35) minutes old
            res = alarms.evaluate(a, _DAT, now=now + timedelta(minutes=5))
            nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
            assert bool(res["matches"]) is judged, (quiet, res["matches"], nj)
            if not judged:
                assert "held to 1.5 x its usual gap" in nj["q.dat"]["reason"], nj
        finally:
            a.close()


def test_a_new_slow_point_is_learning_its_rate_not_reporting(tmp_path):
    """Round-5 review (LOW 5): with one sample its cadence is unknown. A new point read once, 3 hours ago: the
    stale-sensor rule does not fire and says it is learning its reporting rate, and no other rule judges it
    (never a configured interval as a stand-in); its second reading starts its rate."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    a = _unit_app(tmp_path, {"new": ("ahu", [("dat", "discharge air temp sensor", "°F", "Number", {},
                                              [(now - timedelta(hours=3), 55.0)])])}, now)
    try:
        for rule in (_rule("sensor_stale"), _DAT):
            res = alarms.evaluate(a, rule, now=now)
            assert res["ok"] and not res["matches"], (rule["id"], res.get("matches"))
            nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
            assert nj.get("new.dat", {}).get("reason", "").startswith("learning its reporting rate"), (rule["id"], nj)
    finally:
        a.close()

def _raw_units(tmp_path, now):
    """AHUs "on", "off" (fan off from 10 minutes before now) and "j" (fan on): discharge air 55 °F every 15
    minutes, but j's last reading (14 minutes before now) 70 °F."""
    recs = [_G_SITE]
    rows, t = [], now.replace(minute=0) - timedelta(hours=8)
    for e in ("on", "off", "j"):
        recs += [{"id": _ref(e), "dis": e, "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("g")},
                 _pt(e + ".dat", e, "discharge air temp sensor", "°F"),
                 _pt(e + ".sfs", e, "discharge air fan run sensor", kind="Bool")]
    while t <= now:
        for e in ("on", "off", "j"):
            if t.minute % 15 == 0:
                rows.append((U + e + ".dat", 70.0 if e == "j" and t >= now - timedelta(minutes=14) else 55.0, t, "°F"))
            rows.append((U + e + ".sfs", e != "off" or t < now - timedelta(minutes=10), t, None))
        t += timedelta(minutes=5)
    return _mini_app(tmp_path, recs, rows)


_RAW_BASE = {"id": "g", "form": "frame", "name": "r", "filter": "discharge and air and temp and sensor and equipRef->ahu"}


def test_a_rule_on_stored_values_whose_gate_changed_since_is_not_judged(tmp_path):
    """Round-4 review (finding 7): in _live_judge_time's `raw` path, an input that changed since the target's last
    reading returned the end row, so the point read clean. A flatlined discharge air gated on the fan: "on" fires;
    "off" (its fan gone off after the target's last reading) has no moment its inputs all read as now: not judged
    now, said so (it read clean)."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    a = _raw_units(tmp_path, now)
    try:
        flat = {**_RAW_BASE, "lookback_min": 360,
                "code": "w = raw.rolling('6h')\n(w.max() - w.min()).lt(1e-6) & w.count().ge(12) & running(FAN_STATUS)"}
        res = alarms.evaluate(a, flat, now=now)
        assert res["ok"] and {_short(p) for p in res["matches"]} == {"on.dat"}, res.get("matches")
        nj = {_short(p): x for p, x in res["not_judged"].items() if x["now"]}
        assert nj.get("off.dat", {}).get("reason") == "an input changed since its last reading", nj
    finally:
        a.close()


def test_raw_in_a_comment_is_not_code(tmp_path):
    """Round-4 review (finding 7): `raw` matched anywhere in the code, a comment included, so a rule on `his` whose
    comment says "raw" was judged at a last reading: a jump in his.diff() at unit j's last reading fired, where at
    now (its value carried) there is no jump. Only `raw` as a name in the code counts."""
    from baler.single import alarms

    now = datetime(2026, 3, 22, 12, 14, tzinfo=UTC)
    a = _raw_units(tmp_path, now)
    try:
        jump = {**_RAW_BASE, "lookback_min": 60,
                "code": "# a jump between readings (not raw values: his, carried)\nhis.diff().gt(5)"}
        res = alarms.evaluate(a, jump, now=now)
        assert res["ok"] and not res["matches"], res.get("matches")
    finally:
        a.close()


# ------------------------------------------------------------------ one read path (round-4 review, finding 3)
# Every helper in alarms.FRAME_HELPERS that reads a point's history reads it through _input, which alone asks
# baler.single.validity whether a reading is valid at a row. _READ_PATH is _input and the private pieces only it
# calls; any other function that touches a history primitive fails the guard by name.
_PRIMITIVES = {"his_read", "value_before", "last_before", "samples_before",
               # the replay's own readers (round-5 review, LOW 3): the month cache and the memoised reads behind his_read
               "_slice", "_frame", "_real_his_read", "_memo_his_read", "_CH"}
# code run from a string or a name built at run time is beyond a static sweep: refused in the frame's helpers and
# in rule-library and pack code (the driver's own running of the rule, exec(_head)/eval(_last), is the exception)
_DYNAMIC = {"eval", "exec", "compile", "__import__", "importlib", "__builtins__", "vars", "locals"}
_RUNS_THE_RULE = {"_head", "_last", "_tree"}
_DATA = _PRIMITIVES | {"raw", "his", "_input", "_his"}
_READ_PATH = {"_input", "_his", "_equip_times"}
# the modules the frame's code may import; each baler one is checked not to read history itself
_IMPORTS_OK = {"ast", "time", "math", "re", "openhay", "baler.single.validity", "baler.single.units",
               "baler.single.cycling"}


def _calls(src):
    """{function: the names and strings it uses}: every def, every lambda bound to a name (as that name), and
    "<module>" for code outside any function (an alias made there, f = his_read, is its use); a string counts as
    a name (getattr(x, "his_read"), globals()["his_read"])."""
    import ast

    out = {}

    def used(node):
        got = set()
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                got.add(n.id)
            elif isinstance(n, ast.Attribute):
                got.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                got.add(n.value)
        return got

    def visit(node, owner):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.setdefault(ch.name, set()).update(used(ch))
                visit(ch, ch.name)
            elif (isinstance(ch, ast.Assign) and isinstance(ch.value, ast.Lambda)
                  and all(isinstance(t, ast.Name) for t in ch.targets)):
                for t in ch.targets:
                    out.setdefault(t.id, set()).update(used(ch.value))
                if owner is None:
                    continue
                visit(ch, owner)
            elif owner is None:
                if isinstance(ch, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                    for f in ("test", "iter", "items"):
                        x = getattr(ch, f, None)
                        if isinstance(x, ast.AST):
                            out.setdefault("<module>", set()).update(used(x))
                    visit(ch, None)
                else:
                    out.setdefault("<module>", set()).update(used(ch))
                    visit(ch, None) if isinstance(ch, ast.ClassDef) else None
            else:
                visit(ch, owner)
    visit(ast.parse(src), None)
    return out


def _imports(src):
    import ast

    got = set()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            got |= {x.name for x in n.names}
        elif isinstance(n, ast.ImportFrom):
            got |= {f"{n.module}.{x.name}" if n.module and n.module.startswith("baler") else n.module for x in n.names}
    return got


_CARRY = {"ffill", "pad", "bfill", "backfill", "interpolate"}  # carrying a value forward (or back) over time


def _dynamic(src):
    """The functions (by name; "<module>" outside any) in `src` that run code from a string or reach a name built at
    run time: eval, exec, compile, __import__, importlib, __builtins__, vars(), locals(), globals()[...], globals().get
    of a name not written out (or of a history reader's), getattr of a name not written out; and (round 7, L4, the
    reviewer's guard_r6.py) a function's __globals__, globals() used any other way than .get of a written-out name,
    `name in globals()` or .update (dict(globals()), globals().items(), .values(), passed on), and a stored value
    carried forward past validity (raw.ffill(), raw...ffill(), fillna(method=...) on raw). Exempt: exec, eval and
    compile of the rule itself (_head, _last, _tree, ast.Expression), which is how the driver runs it."""
    import ast

    bad = set()

    mods = set()  # names bound to a module: one used other than as module.attr is handed on whole
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and not (isinstance(n, ast.ImportFrom) and n.module != "baler.single"):
            mods |= {(x.asname or x.name).split(".")[0] for x in n.names}

    def root(n):  # the name an expression is built on: raw in raw.reindex(x).ffill()
        while isinstance(n, (ast.Attribute, ast.Call, ast.Subscript)):
            n = n.func if isinstance(n, ast.Call) else n.value
        return n.id if isinstance(n, ast.Name) else None

    def runs_rule(call):
        x = call.args[0] if call.args else None
        return (isinstance(x, ast.Name) and x.id in _RUNS_THE_RULE) or (
            isinstance(x, ast.Call) and getattr(x.func, "attr", None) == "Expression")

    def is_ns(n):  # globals(), vars(), locals()
        return isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("globals", "vars", "locals")

    def check(node, owner):
        ok_calls = set()  # the driver running the rule: the call's name and its mode ("exec", "eval") are fine
        ok_ns = set()  # globals() used as the frame does: .get("NAME"), "NAME" in globals(), .update, exec(_head, globals())
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("exec", "eval", "compile") \
                    and runs_rule(n):
                ok_calls |= {id(n.func), *(id(x) for x in n.args[1:] if isinstance(x, ast.Constant))}
                ok_ns |= {id(x) for x in n.args[1:] if is_ns(x)}
            elif isinstance(n, ast.Attribute) and is_ns(n.value) and n.attr in ("get", "update"):
                ok_ns.add(id(n.value))
            elif isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.In, ast.NotIn)) \
                    and isinstance(n.left, ast.Constant) and is_ns(n.comparators[0]):
                ok_ns.add(id(n.comparators[0]))
        as_attr = {id(n.value) for n in ast.walk(node) if isinstance(n, ast.Attribute)}
        for n in ast.walk(node):
            if isinstance(n, ast.Name) and n.id in mods and id(n) not in as_attr and isinstance(n.ctx, ast.Load):
                bad.add(owner)
            if is_ns(n) and id(n) not in ok_ns:
                bad.add(owner)
            if isinstance(n, ast.Attribute) and n.attr in ("__globals__", "__closure__", "__code__"):
                bad.add(owner)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and root(n.func.value) == "raw" and (
                    n.func.attr in _CARRY or (n.func.attr == "fillna" and any(k.arg == "method" for k in n.keywords))):
                bad.add(owner)
            if isinstance(n, ast.Name) and n.id in _DYNAMIC and id(n) not in ok_calls or isinstance(n, ast.Attribute) and n.attr in _DYNAMIC | {"__dict__"} or isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in _DYNAMIC and id(n) not in ok_calls or isinstance(n, ast.Subscript) and is_ns(n.value):
                bad.add(owner)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and is_ns(n.func.value) \
                    and n.func.attr in ("get", "pop", "setdefault"):
                k = n.args[0] if n.args else None
                if not (isinstance(k, ast.Constant) and isinstance(k.value, str)) or k.value in _DATA:
                    bad.add(owner)
            elif isinstance(n, ast.Call) and getattr(n.func, "id", None) in ("getattr", "setattr", "hasattr"):
                k = n.args[1] if len(n.args) > 1 else None
                if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                    bad.add(owner)

    def visit(node, owner):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(ch, ch.name)
            elif isinstance(ch, ast.Assign) and isinstance(ch.value, ast.Lambda) and owner == "<module>" \
                    and all(isinstance(t, ast.Name) for t in ch.targets):
                for t in ch.targets:
                    check(ch.value, t.id)
            elif owner == "<module>" and isinstance(ch, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                for f in ("test", "iter", "items"):
                    x = getattr(ch, f, None)
                    if isinstance(x, ast.AST):
                        check(x, owner)
                visit(ch, owner)
            elif owner == "<module>":
                check(ch, owner)
                if isinstance(ch, ast.ClassDef):
                    visit(ch, owner)
            else:
                check(ch, owner)
    visit(ast.parse(src), "<module>")
    return bad


def _bypassers(src):
    """The functions (and imports) in `src` that read history other than through _input, by name, or that run code
    from a string or a run-time name (_dynamic)."""
    calls = _calls(src)
    bad = {n for n, names in calls.items() if n not in _READ_PATH and names & (_PRIMITIVES | _READ_PATH - {"_input"})}
    bad |= {n for n, names in calls.items() if n in _READ_PATH - {"_input"} and names & {"_input"}}
    bad |= {f"import {m}" for m in _imports(src) - _IMPORTS_OK}
    bad |= _dynamic(src)
    return sorted(bad)


def _accessors(src):
    """The public helpers that read history (reach _input), found from the code."""
    calls = _calls(src)
    calls.pop("<module>", None)
    reach = {"_input"}
    grew = True
    while grew:
        grew = False
        for n, names in calls.items():
            if n not in reach and names & reach:
                reach.add(n)
                grew = True
    return sorted(n for n in reach if not n.startswith("_"))


def test_every_history_reader_goes_through_the_one_read_path():
    """Guard (round 5): found from the code, every function of the rule engine's frame (FRAME_HELPERS and the
    driver) that reads history does so through _input; one written the old way (his_read, value_before or _his
    called itself, as site_oat() and upstream() did, forward-filling a reading for good) fails here by name. The
    discovery itself is mutant-proved: an alias (at module level or inside), getattr or globals() by string, a
    lambda, a comprehension, a module outside the scanned set, a primitive imported under another name; and the
    modules the frame may import are checked not to read history themselves. (A name built at run time from
    pieces is beyond any static sweep: so code from a string, globals()[...], a getattr of a run-time name and the
    like are refused outright in the helpers and in rule-library and pack code (round-5 review, LOW 3), and the
    stale-input guard below judges each discovered helper by behaviour.)"""
    import importlib.util

    from baler.single import alarms

    assert not _bypassers(alarms._FRAME), _bypassers(alarms._FRAME)
    for m in _IMPORTS_OK:  # an allowed module that read history itself would be a way round
        if m.startswith("baler."):
            text = Path(importlib.util.find_spec(m).origin).read_text()
            assert not [w for w in ("his_read", "value_before", "last_before", "samples_before", "_call(",
                                    "read_range") if w in text], m
    # discovery, mutant-proved: each form of a new read of history, added to the helpers, is found by name
    mutants = {
        "def wind_speed():\n    s = _read('wind and sensor')\n    return _his(list(s['id']), A, B)\n": "wind_speed",
        "def wind_dir():\n    return his_read(['x'], A, B).ffill()\n": "wind_dir",
        "def _seed_it(ids):\n    return value_before(ids, A)\n": "_seed_it",
        "_hr = his_read\ndef gust():\n    return _hr(['x'], A, B)\n": "<module>",  # an alias
        "def gust():\n    f = his_read\n    return f(['x'], A, B)\n": "gust",  # an alias inside
        "def gust():\n    return getattr(__builtins__, 'his_read')(['x'], A, B)\n": "gust",
        "def gust():\n    return globals()['last_before'](['x'], A)\n": "gust",
        "gust = lambda: his_read(['x'], A, B)\n": "gust",  # a lambda
        "def gust():\n    return [his_read([i], A, B) for i in ('x', 'y')]\n": "gust",  # a comprehension
        "def gust():\n    return (lambda i: value_before([i], A))('x')\n": "gust",
        "from baler.single import history as _h2\ndef gust():\n    return _h2.read_range(None, 'x', A, B)\n":
            "import baler.single.history",  # a module outside the scanned set
        "from baler.single.runner import _call as rc\ndef gust():\n    return rc('his_read', ids=['x'])\n":
            "gust",  # imported under another name
        "if True:\n    gust = his_read\n": "<module>",
        # round-5 review (LOW 3, probe_guard.py): the replay's readers, code from a string, a run-time name
        "def gust():\n    return _slice(['x'], A, B).ffill()\n": "gust",
        "def gust():\n    return _frame(['x']).ffill()\n": "gust",
        "def gust():\n    return _real_his_read(['x'], A, B)\n": "gust",
        "def gust():\n    return _memo_his_read(['x'], A, B)\n": "gust",
        "def gust():\n    return list(_CH['frames'].values())[0].ffill()\n": "gust",
        "def gust():\n    return eval(\"his_\" \"read(['x'], A, B)\")\n": "gust",
        "def gust():\n    return eval(\"his_read(['x'], A, B)\")\n": "gust",
        "def gust():\n    return __import__('baler.single.history', fromlist=['x']).read_range(None, 'x', A, B)\n": "gust",
        "def gust():\n    return globals()['ra' 'w'].ffill()\n": "gust",
        "def gust(**k):\n    return k.get('f')(['x'], A, B)\nx = gust(f=his_read)\n": "<module>",
        # and three more disguises: a name joined at run time, code compiled from a string, a builtin by a joined name
        "def gust():\n    return globals().get('his_' + 'read')(['x'], A, B)\n": "gust",
        "def gust():\n    c = compile(\"his_read(['x'], A, B)\", '<g>', 'eval')\n    return c\n": "gust",
        "def gust():\n    return getattr(__builtins__, 'ev' + 'al')(\"his_read(['x'], A, B)\")\n": "gust",
        # round 7 (L4, the reviewer's guard_r6.py): a function's __globals__, dict(globals()), globals().items(),
        # .values(), a name built from chr(), a stored value carried forward (raw.ffill), the new reader
        "def gust():\n    return raw.ffill()\n": "gust",
        "def gust():\n    return (lambda: 0).__globals__['his_' + 'read'](['x'], A, B)\n": "gust",
        "def gust():\n    return gust.__globals__.get('value_' + 'before')(['x'], A)\n": "gust",
        "def gust():\n    return dict(globals())['his_' + 'read'](['x'], A, B)\n": "gust",
        "def gust():\n    return [v for k, v in globals().items() if k.endswith('_read')][0](['x'], A, B)\n": "gust",
        "def gust():\n    return next(f for f in globals().values() if f.__name__ == 'his' + '_read')(['x'], A, B)\n": "gust",
        "def gust():\n    n = ''.join(map(chr, (104, 105, 115, 95, 114, 101, 97, 100)))\n"
        "    return dict(globals())[n](['x'], A, B)\n": "gust",
        "def gust():\n    v, _w = _input(['x'])\n    return raw.reindex(v.index).ffill()\n": "gust",
        "def gust():\n    return raw['x'].fillna(method='ffill')\n": "gust",
        "def gust():\n    return samples_before(['x'], A, 5)\n": "gust",
        "import openhay\ndef gust():\n    return openhay\n": "gust",  # a module handed on whole
    }
    missed = {}
    for code, name in mutants.items():
        got = _bypassers(alarms.FRAME_HELPERS + "\n" + code)
        if name not in got:
            missed[code] = got
    assert not missed, missed
    # rule-library templates and pack rules (and their earlier forms) run no code from a string either
    from baler.single import rule_library, rule_packs

    codes = {**{f"template {k}": v["code"] for k, v in rule_library.TEMPLATES.items()},
             **{f"pack {k} {i}": c for k, v in rule_packs.RULES.items() for i, c in enumerate([v["code"], *v["was"]])}}
    assert not {k: _dynamic(c) for k, c in codes.items() if _dynamic(c)}
    assert _dynamic("x = eval('his.gt(1)')") and _dynamic("def f():\n    return exec('y = 1')")
    found = set(_accessors(alarms.FRAME_HELPERS))
    assert {"sib", "site_oat", "running", "occupied", "upstream", "silent"} <= found, found
    assert "gust" in _accessors(alarms.FRAME_HELPERS + "\ngust = lambda: sib('wind and sensor')\n")  # a lambda accessor


# For each history-reading helper: (code, how its unit is built) where "fresh" must be judged (and fire, where
# `fires`) and "stale" (its input quiet past validity's allowance) must not fire and must say not judged now.
# silent() reads only its target's own readings: its stale case is the target gone quiet, which it reports.
_ACCESSOR_CASES = {
    "sib": ("his.gt(0) & sib('inp and sp').gt(0)", "sib", True),
    "site_oat": ("his.gt(0) & site_oat().gt(0)", "oat", True),
    "running": ("his.gt(0) & running('fan and run and sensor')", "fan", True),
    "occupied": ("his.gt(0) & occupied()", "fan", True),
    "upstream": ("his.gt(0) & upstream('up and sensor').gt(0)", "up", True),
    "hunting_frame": ("hunting_frame(setpoint='inp and sp')", "sib", False),
    "short_cycles": ("short_cycles(analog=True)", "run", False),
    "silent": ("silent(60)", "self", None),
    "stale": ("stale(60)", "self", None),  # (#424: it reads the target's last reading before the frame)
}


def test_every_history_reader_is_not_judged_when_its_input_is_stale(tmp_path):
    """Guard (round 5), mirroring the pack-discovered guards: every public helper that reads history (found from
    the code; one without a case here fails by name) runs live on two units: its input reporting (judged; fires
    where the case says) and its input quiet past its allowance (not fired, not judged now, said so). The outside
    air reads hourly, so its allowance is 3 h (its own cadence): 50 minutes old is fresh, 5 h old is stale."""
    from baler.single import alarms

    found = _accessors(alarms.FRAME_HELPERS)
    untested = sorted(set(found) - set(_ACCESSOR_CASES))
    assert not untested, f"helpers that read history with no stale-input case here: {untested}"
    now = datetime(2026, 3, 20, 16, 14, tzinfo=UTC)
    recs, rows = [], []

    def series(bid, f, until, step=timedelta(minutes=5), unit=None):
        t = now - timedelta(hours=30)
        while t <= until:
            rows.append((U + bid, f(t), t, unit))
            t += step

    for name, (code, inp, _) in _ACCESSOR_CASES.items():
        for state in ("fresh", "stale"):
            e = f"{name}.{state}"
            site = _ref(e + ".site")
            recs += [{**_G_SITE, "id": site, "dis": e},
                     {"id": _ref(e), "dis": e, "equip": dataset.M, "siteRef": site,
                      **({"vav": dataset.M, "airRef": _ref(e + ".ahu")} if inp == "up" else {"ahu": dataset.M})}]
            fast = name in ("hunting_frame", "short_cycles")  # a trend fine enough to judge
            unit = "kW" if name == "short_cycles" else "°F"
            recs.append(_pt(e + ".t", e, "tgt sensor", unit, siteRef=site))
            quiet = now - timedelta(hours=5)
            last = now - timedelta(minutes=2) if (state == "fresh" or inp != "self") else quiet
            if fast:
                import math
                series(e + ".t", lambda t: 70.0 + 3 * math.sin(t.timestamp() / 600 * 2 * math.pi), last,
                       timedelta(minutes=1), unit)
            else:
                series(e + ".t", lambda t: 70.0, last, unit=unit)
            until = now - timedelta(minutes=2) if state == "fresh" else quiet
            if inp == "sib":
                recs.append(_pt(e + ".i", e, "inp sp", "°F", siteRef=site))
                series(e + ".i", lambda t: 55.0, until, unit="°F")
            elif inp == "oat":
                recs.append({**_pt(e + ".i", e, "outside air temp sensor", "°F", siteRef=site), "equipRef": None})
                recs[-1].pop("equipRef")
                series(e + ".i", lambda t: 60.0, now - timedelta(minutes=50) if state == "fresh" else quiet,
                       timedelta(hours=1), "°F")
            elif inp == "fan":
                recs.append(_pt(e + ".i", e, "discharge air fan run sensor", kind="Bool", siteRef=site))
                series(e + ".i", lambda t: True, until)
            elif inp == "run":
                recs.append(_pt(e + ".i", e, "run sensor", kind="Bool", siteRef=site))
                series(e + ".i", lambda t: True, until)
            elif inp == "up":
                recs += [{"id": _ref(e + ".ahu"), "dis": e + ".ahu", "equip": dataset.M, "ahu": dataset.M,
                          "siteRef": site}, _pt(e + ".ahu.i", e + ".ahu", "up sensor", "°F", siteRef=site)]
                series(e + ".ahu.i", lambda t: 55.0, until, unit="°F")
    a = _mini_app(tmp_path, recs, rows)
    try:
        wrong = {}
        for name, (code, inp, fires) in _ACCESSOR_CASES.items():
            rule = {"id": name, "form": "frame", "name": name, "lookback_min": 60, "filter": "tgt and sensor",
                    "code": code}
            res = alarms.evaluate(a, rule, now=now)
            if not res["ok"]:
                wrong[name] = res.get("error")
                continue
            found_ = {_short(p) for p in res["matches"]}
            nj = {_short(p): x for p, x in (res.get("not_judged") or {}).items() if x.get("now")}
            f, s_ = f"{name}.fresh.t", f"{name}.stale.t"
            if f in nj:
                wrong[(name, "fresh")] = f"not judged: {nj[f]}"
            elif fires and f not in found_:
                wrong[(name, "fresh")] = "did not fire"
            if fires is None:  # silent(): the target gone quiet is its finding
                if s_ not in found_:
                    wrong[(name, "stale")] = f"a point gone quiet not found: {nj.get(s_)}"
            elif s_ in found_:
                wrong[(name, "stale")] = "fired on a stale input"
            elif s_ not in nj:
                wrong[(name, "stale")] = "not said to be not judged now"
        assert not wrong, wrong
    finally:
        a.close()


def _review_moments(app):
    import live_judging_oracle as oracle

    return oracle.gate_changes(app, T0, T1) + [T1 - timedelta(minutes=10), T1 + timedelta(minutes=30),
                                              T1 + timedelta(hours=3), T1 + timedelta(hours=25)]


def test_the_oracles_skipped_rules_are_pinned_with_their_reasons():
    """Round-6 review (L6): the oracle (tests/live_judging_oracle.py) found the rules it skips from their code, so a
    rule changed to read `raw` or call changes() dropped out of it in silence. The skipped set is pinned
    (SKIPPED, each with its reason) and matches what the packs' code says today."""
    import live_judging_oracle as oracle

    assert oracle.discovery_drift() == []
    assert all(isinstance(why, str) and len(why) > 10 for why in oracle.SKIPPED.values())


@pytest.mark.parametrize("mutant", ["changes", "a name raw"])
def test_a_rule_that_drops_out_of_the_oracle_is_reported_not_skipped(app, monkeypatch, mutant):
    """The pin, proven (round 7, L6): the heating-and-cooling pack rule with `& ~changes(5).gt(99)` added (true
    almost always: the rule unchanged in effect) or its condition held in a name `raw` would be skipped by the
    oracle's discovery; it is reported instead, by discovery_drift() and by the oracle's own check."""
    import live_judging_oracle as oracle

    from baler.single import rule_packs

    spec = dict(rule_packs.RULES["ahu_heat_cool"])
    code = spec["code"]
    spec["code"] = (code.replace(", 30)", " & ~changes(5).gt(99), 30)") if mutant == "changes" else
                    "raw = his.gt(10)\n" + code.replace("his.gt(10)", "raw"))
    assert spec["code"] != code and oracle.skipped(spec["code"]) and not oracle.skipped(code)
    monkeypatch.setitem(rule_packs.RULES, "ahu_heat_cool", spec)
    drift = oracle.discovery_drift()
    assert len(drift) == 1 and drift[0].startswith("ahu_heat_cool: now skipped"), drift
    got = oracle.violations(app, T1 - timedelta(minutes=10), keys=["ahu_heat_cool"])
    assert any(x.startswith("oracle discovery: ahu_heat_cool") for x in got), got


def test_the_live_judging_rule_holds_on_the_review_sites(app, monkeypatch):
    """The engine's live-judging rule, checked from the stored readings (tests/live_judging_oracle.py), side (a), on
    the realistic review sites (dataset.realistic(): text statuses, change-of-value valves, a run status gone quiet):
    every pack rule live during the data, as it ends, and as its inputs go stale after it (30 minutes, 3 h, 25 h);
    every fault that fired is one the reference finds: no point in fault with its gate off, or on an input whose
    reading is not valid then. And every history read those runs made reached the store through _his (round 7,
    L4: read_trace, observed)."""
    import live_judging_oracle as oracle
    import read_trace

    traced = read_trace.trace(monkeypatch)
    bad = [v for t in _review_moments(app) for v in oracle.violations(app, t)]
    assert not bad, bad[:20]
    read_trace.check(traced)


def test_every_pack_rule_replayed_reads_history_only_through_the_one_read_path(app, monkeypatch):
    """Round 7, L4 (observe the effect): every pack rule replayed over the review sites, one alone and the rest in a
    batch (replay_many), with the store's readers traced: reads were made, each from _his."""
    import read_trace

    from baler.single import alarms, rule_packs

    traced = read_trace.trace(monkeypatch)
    keys = sorted(rule_packs.RULES)
    a, b = (T0 + timedelta(hours=6)).timestamp(), T1.timestamp()
    assert alarms.replay(app, _rule(keys[0]), a, b, step_s=900)["ok"]
    res = alarms.replay_many(app, [(_rule(k), a, b, 900) for k in keys[1:]])
    assert all(r.get("ok") for r in res), [r.get("error") for r in res if not r.get("ok")][:3]
    assert len([t for t in traced if t]) == len(keys)
    read_trace.check(traced)


def test_the_read_trace_catches_a_read_round_the_one_read_path(app, monkeypatch):
    """The behavioural check, mutant-proved: a helper that reads the store itself (the frame's readings before it,
    taken straight from samples_before in _input; a run status from his_read reached through a function's
    __globals__ by a joined name) is caught by what it did, whatever its spelling."""
    import read_trace

    from baler.single import alarms

    base = alarms._FRAME
    direct = base.replace("        pre = _his(ids, a, None, before=_vy.N_GAPS + 1)\n",
                          "        _g = samples_before(list(ids), a, _vy.N_GAPS + 1)\n"
                          "        pre = {i: (np.array([float(t) / 1000 for t, _ in (_g.get(i) or ())], float),\n"
                          "                   [v for _, v in (_g.get(i) or ())]) for i in ids}\n")
    sneaky = base.replace("def _status(flt, air=False):\n",
                          "def _status(flt, air=False):\n"
                          "    (lambda: 0).__globals__['his_' + 'read'](list(points['id'])[:1], A.isoformat(), "
                          "B.isoformat())\n")
    assert direct != base and sneaky != base
    for mutant, who in ((direct, "samples_before from _input"), (sneaky, "his_read from _status")):
        with monkeypatch.context() as m:
            traced = read_trace.trace(m, mutant)
            res = alarms.evaluate(app, _rule("ahu_heat_cool"), now=T1)
            assert res["ok"], res
            got = read_trace.bad(traced)
            assert any(k.startswith(who) for k in got), (who, got)


def test_every_fault_that_should_fire_on_the_review_sites_does(app):
    """Side (b) of the oracle (round 5): at the same moments, every fault the reference finds from the stored
    readings fired. S1 AHU-1's valves (change of value, read once at T0; the rest of AHU-1 reports) are heating
    and cooling at once three days on: the fault must fire, where an allowance of a fixed 24 h read them as stale.
    The reference must find faults (at least that one): a side (b) with nothing to find proves nothing."""
    import live_judging_oracle as oracle

    at = _review_moments(app)
    want = oracle.reference(app, "ahu_heat_cool", T1 - timedelta(minutes=10), oracle.MARGIN_MIN)
    assert any(p.endswith("s1.ahu1.hcv") for p in want), sorted(want)
    bad = [v for t in at for v in oracle.missed(app, t)]
    assert not bad, bad[:20]


def _mutant(monkeypatch, old, new):
    from baler.single import alarms

    assert alarms._FRAME.count(old) == 1, old
    monkeypatch.setattr(alarms, "_FRAME", alarms._FRAME.replace(old, new))


def test_the_oracle_catches_an_engine_that_never_fires(app, monkeypatch):
    """Mutant check: the engine with its live verdict cut out (it never fires) passes side (a) and fails side (b)."""
    import live_judging_oracle as oracle

    _mutant(monkeypatch, "                out[str(p)] = v if isinstance(v, str) else True", "                pass")
    at = T1 - timedelta(minutes=10)
    assert not oracle.violations(app, at)
    assert oracle.missed(app, at)


def test_the_oracle_catches_an_engine_that_ignores_staleness(app, monkeypatch):
    """Mutant check: the engine with every reading valid for good (validity not asked) fails side (a): three
    hours after the data ends it fires on readings no longer valid."""
    import live_judging_oracle as oracle

    _mutant(monkeypatch, "_vy.validity(pt, rs, **vk)", '(np.ones(len(rs), bool), [""] * len(rs))')
    bad = oracle.violations(app, T1 + timedelta(hours=3))
    assert bad, "an engine ignoring staleness passed side (a)"


def test_the_oracles_rule_discovery_is_mutant_proved(app, monkeypatch):
    """The oracle finds its rules from the packs, mutant-proved: a rule added to them (here a copy of AHU heating
    and cooling under a new key) is checked with no change to the oracle (with the engine's verdict cut out, side
    (b) names it); a rule reading a helper the reference doesn't know is reported, never silently passed; only a
    rule naming `raw` or a SKIP_NAMES helper in its code is left out (a comment saying "raw" is not)."""
    import live_judging_oracle as oracle

    from baler.single import rule_packs

    at = T1 - timedelta(minutes=10)
    monkeypatch.setitem(rule_packs.RULES, "zz_new", dict(rule_packs.RULES["ahu_heat_cool"]))
    monkeypatch.setitem(rule_packs.RULES, "zz_odd", {**rule_packs.RULES["ahu_heat_cool"],
                                                     "code": "held(his.gt(10) & wind_gust().gt(1), 30)"})
    assert any("zz_odd" in v for v in oracle.violations(app, at, keys=["zz_odd"]))
    _mutant(monkeypatch, "                out[str(p)] = v if isinstance(v, str) else True", "                pass")
    assert any(v.startswith("(b) zz_new ") for v in oracle.missed(app, at))
    assert not oracle.skipped("# not on raw values\nheld(his.gt(1), 5)") and oracle.skipped("raw.diff().lt(0)")


def test_the_oracles_gate_filters_are_the_engines():
    """The oracle reads the gate the rule names: its FAN_STATUS and RUN_STATUS are the engine's, exclusions included."""
    import re

    import live_judging_oracle as oracle

    from baler.single import alarms

    for name in ("FAN_STATUS", "RUN_STATUS"):
        m = re.search(name + r" = (\(.*?\))\n[A-Z#d]", alarms.FRAME_HELPERS, re.DOTALL)
        assert m and eval(m.group(1)) == getattr(oracle, name), name


def test_degree_days_in_a_report_carry_their_unit_and_say_why_when_not_judged(monkeypatch):
    """Round-3 review: the energy tile's HDD and CDD columns were bare numbers across a GB (°C·day) and a US
    (°F·day) site, and a blank where the base is unknown. Each figure carries its unit; an unknown base says why, in
    the tile, the HTML report and the text report."""
    from baler.single import dashboards, energy

    sites = [{"dis": "London", "kwh": 100.0, "peak_kw": 10.0, "cost": None, "currency": "GBP", "hdd": 50.0, "cdd": 2.0,
              "degree_day_unit": "°C·day", "kwh_per_area": None},
             {"dis": "Boston", "kwh": 100.0, "peak_kw": 10.0, "cost": None, "currency": "USD", "hdd": 90.0, "cdd": 4.0,
              "degree_day_unit": "°F·day", "kwh_per_area": None},
             {"dis": "Nowhere", "kwh": 100.0, "peak_kw": 10.0, "cost": None, "currency": None, "hdd": None, "cdd": None,
              "dd_not_judged": "not judged: degree-day base unknown (no jurisdiction)", "kwh_per_area": None}]
    monkeypatch.setattr(energy, "summary", lambda app, rng, sites_: {"totals": {"kwh": 300.0, "cost": None},
                                                                     "resolved": None, "sites": sites})
    tile = dashboards._energy_tile(None, None, None, "pastMonth")
    assert [r.get("degree_day_unit") for r in tile["sites"]][:2] == ["°C·day", "°F·day"]
    assert tile["sites"][2]["dd_not_judged"].startswith("not judged")
    v = {"name": "d", "tiles": [{"type": "energy", "title": "Energy", "data": tile}], "generated_at": "2026-12-24T00:00",
         "scope": {}, "range": "pastMonth", "resolved": None}
    html, text = dashboards.render_html(v), dashboards.render_text(v)
    for doc in (html, text):
        assert "50.00 °C·day" in doc and "90.00 °F·day" in doc and "4.00 °F·day" in doc, doc
        assert "not judged: degree-day base unknown (no jurisdiction)" in doc


def test_a_reinstalled_pack_rule_is_the_packs_again_and_is_upgraded_later(tmp_path, monkeypatch):
    """Round-3 review: a pack install or re-install is not a person's edit; only a person's save is. Installed,
    then edited by a person (marked theirs), then installed again from the pack: the pack's code is back, the mark
    cleared, and a later version of the pack upgrades it. Before, the re-install left the person's code and mark, and
    the rule was never upgraded again."""
    from baler.single import rule_packs
    from baler.single.app import App

    key = "ahu_heat_cool"
    a = App(tmp_path, graph_in_memory=True)
    try:
        rid = rule_packs.apply(a, [key], backfill_days=0)["rules"][0]["rule_id"]
        with a.pool.connection() as conn:  # a person's edit (the trigger marks it theirs)
            conn.execute("UPDATE rules SET code = ? WHERE id = ?", ("his.gt(10)", rid))
            assert conn.execute("SELECT code_edited_at FROM rules WHERE id = ?", (rid,)).fetchone()[0] is not None
        rule_packs.apply(a, [key], backfill_days=0)  # installed again from the pack
        with a.pool.connection() as conn:
            code, edited = conn.execute("SELECT code, code_edited_at FROM rules WHERE id = ?", (rid,)).fetchone()
        assert code == rule_packs.RULES[key]["code"] and edited is None, (code, edited)
        spec = rule_packs.RULES[key]
        monkeypatch.setitem(rule_packs.RULES, key, {**spec, "code": spec["code"] + " & his.notna()",
                                                    "was": [spec["code"], *spec["was"]]})
        assert rid in rule_packs.upgrade_installed(a)  # the pack's next version reaches it
        with a.pool.connection() as conn:
            code, edited = conn.execute("SELECT code, code_edited_at FROM rules WHERE id = ?", (rid,)).fetchone()
        assert code == spec["code"] + " & his.notna()" and edited is None
    finally:
        a.close()


def test_a_starter_template_or_a_copy_of_pack_code_gives_no_energy_advice_where_health_and_safety_comes_first(app):
    """Round-3 review 5(a): the starter template "Simultaneous heating and cooling" (window form, no pack_rule)
    and the pack's own heating-and-cooling code run as an unsaved history test (no pack_rule either) judged S2
    AHU-2, which serves an operating room, for energy. Both now leave it out and say "not judged for energy" while
    S2 AHU-1 is still found; a stored finding of the template there is withheld from fault history, not costed."""
    from baler.single import alarms, faults, rule_library, rule_packs
    from baler.single import health_safety as hs

    t = rule_library.TEMPLATES["heat_cool"]
    window = {"id": "tpl", "name": t["name"], "filter": t["filter"], "code": t["code"], "form": "window",
              "lookback_min": 60, "severity": "critical"}
    live = alarms.evaluate(a := app, window, now=T1 - timedelta(minutes=10))
    got = {_short(p) for p in live["matches"]}
    assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, got
    said = {_short(p): x for p, x in live["not_judged"].items()}
    assert said["s2.ahu2.hcv"]["reason"] == hs.REASON
    rep = alarms.replay(a, window, (T1 - timedelta(hours=6)).timestamp(), T1.timestamp(), step_s=900)
    assert {_short(x[0]) for x in rep["intervals"]} >= {"s2.ahu1.hcv"} and "s2.ahu2.hcv" not in {_short(x[0]) for x in rep["intervals"]}
    copy = {"id": "test", "name": "test", "form": "frame", **{k: rule_packs.RULES["ahu_heat_cool"][k]
                                                             for k in ("filter", "code", "lookback_min", "severity")}}
    hist_test = alarms.replay(a, copy, (T0 + timedelta(hours=6)).timestamp(), T1.timestamp(), step_s=900)
    found = {_short(x[0]) for x in hist_test["intervals"]}
    assert "s2.ahu1.hcv" in found and "s2.ahu2.hcv" not in found, found
    s = T0.timestamp()
    rows = [("tpl", U + "s2.ahu2.hcv", s, s + 3600, 0), ("tpl", U + "s2.ahu1.hcv", s, s + 3600, 0)]
    f = faults.summarize(a, rows, s, s + 7200, {"tpl": {**window, "cost_per_hour": 5.0}})
    assert [r["equip"] for r in f["rows"]] == [_id(a, "s2.ahu1")] and f["totals"]["energy_withheld_for_safety"] == 1


def _energy(rule, app):
    """Whether `rule` is decided an energy-saving one: decided by health_safety.decide in `app`'s console and read
    as stored (round 7 review: the hot path only reads; undecided is no answer here); an older one decided in
    energy_saving, with the app (round 7) or the rule alone (so a test of it fails on its assertion there, not on
    the call)."""
    import inspect

    from baler.single import health_safety as hs

    if hasattr(hs, "decide"):  # round 7 review (H-A, H-D): decided by the explicit step, then read as stored
        hs.decide(app, rule)
        return hs.decision(app, rule)[0] == hs.EQUIVALENT
    if len(inspect.signature(hs.energy_saving).parameters) > 1:
        return hs.energy_saving(rule, app)
    return hs.energy_saving(rule)


def test_a_copy_of_pack_code_with_a_changed_comment_or_threshold_still_gives_no_energy_advice_there(app):
    """Round-4 review (finding 6): health_safety.energy_saving compared code as text, so the heating-and-cooling pack
    code with one comment added, or its 10 % threshold made 12 %, run as a person's rule (no pack_rule), judged S2
    AHU-2 (it serves an operating room) for energy again. A rule is energy-saving by what it is (its filter and its
    code's shape), so both copies leave S2 AHU-2 out, said so, and still find S2 AHU-1; a rule of another shape
    (the zone too cold) is not taken for one."""
    from baler.single import alarms, rule_packs
    from baler.single import health_safety as hs

    spec = rule_packs.RULES["ahu_heat_cool"]
    assert "his.gt(10)" in spec["code"], spec["code"]
    copies = {"comment": "# my own copy\n" + spec["code"].replace(", 30)", ", 30)  # held half an hour"),
              "threshold": spec["code"].replace("his.gt(10)", "his.gt(12)")}
    for what, code in copies.items():
        rule = {"id": "copy", "name": "copy", "form": "frame", "filter": spec["filter"], "code": code,
                "lookback_min": spec["lookback_min"], "severity": "warning"}
        assert _energy(rule, app), what
        live = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
        got = {_short(p) for p in live["matches"]}
        assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, (what, got)
        assert {_short(p): x for p, x in live["not_judged"].items()}["s2.ahu2.hcv"]["reason"] == hs.REASON, what
    cold = rule_packs.RULES["vav_zone_cold"]
    assert not _energy({"filter": cold["filter"], "code": cold["code"].replace("65", "60"), "form": "frame"}, app)


def test_an_equivalent_rewrite_of_pack_code_still_gives_no_energy_advice_there(app):
    """Round-5 review (LOW 4): the shape compared the filter as text and the code's tree as written, so the heating-
    and-cooling pack rule with its filter terms reordered, `.gt(10)` written `> 10` or `10 <`, the operands of `&`
    in another order (and a sib filter's terms too) was judged for energy on S2 AHU-2 (an operating room) again.
    Both rewrites are masked there and still find S2 AHU-1; a rule that is not the same (| for &) is not masked."""
    from baler.single import alarms, rule_packs
    from baler.single import health_safety as hs

    spec = rule_packs.RULES["ahu_heat_cool"]
    assert spec["code"] == "held(his.gt(10) & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)"
    rewrites = {
        "reordered": ("equipRef->ahu and cmd and valve and heat",
                      "held(running(FAN_STATUS) & (sib('cmd and cool and valve') > 10) & (his > 10), 30)"),
        "flipped": ("heat and (valve and cmd) and equipRef->ahu",
                    "# mine\nheld((12 < his) & ((12 < sib('cool and valve and cmd')) & running(FAN_STATUS)), 30)"),
    }
    for what, (flt, code) in rewrites.items():
        rule = {"id": "copy", "name": "copy", "form": "frame", "filter": flt, "code": code,
                "lookback_min": spec["lookback_min"], "severity": "warning"}
        assert _energy(rule, app), what
        live = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
        got = {_short(p) for p in live["matches"]}
        assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, (what, got)
        assert {_short(p): x for p, x in live["not_judged"].items()}["s2.ahu2.hcv"]["reason"] == hs.REASON, what
    other = spec["code"].replace(") & sib(", ") | sib(")
    assert not _energy({"filter": spec["filter"], "code": other, "form": "frame"}, app)


def test_the_filter_shape_keeps_every_term_and_two_different_filters_differ(app):
    """Round-6 review (L5): _filter_shape dropped the tokens after a comparison's first word, so `curVal > 1 and
    heat` and `curVal < 1 and cool and sensor` had one shape, and a pack filter with `and curVal > 50` (or `... or
    sensor` after a comparison) added was the pack's own: a rule on other points was taken for the energy-saving
    one. The filter is parsed as a Haystack filter: a comparison is one term, repeats count once; and the two rules
    are not equivalent (on the synthetic site they find different points)."""
    from baler.single import health_safety as hs
    from baler.single import rule_packs

    F, C = rule_packs.RULES["ahu_heat_cool"]["filter"], rule_packs.RULES["ahu_heat_cool"]["code"]
    a, b = "curVal > 1 and heat", "curVal < 1 and cool and sensor"
    assert hs._filter_shape(a) != hs._filter_shape(b)
    assert hs._filter_shape(F + " and curVal > 50") != hs._filter_shape(F + " and curVal")
    assert hs._filter_shape(F + " and heat") == hs._filter_shape(F)  # a repeated term is the same filter
    assert hs._filter_shape("equipRef->ahu and cmd and valve and heat") == hs._filter_shape(F)
    # Round 10 review (HIGH-1): a rule is compared with a reference on the points the reference selects only. On
    # ahu_heat_cool's points (heating valves whose curVal isn't over 50) this one does what ahu_heat_cool does, so
    # it is energy-saving advice there and is equivalent; its other points (every sensor) are no difference.
    # (Before: not equivalent, from a comparison that counted its sensors too.) The shape asserts above keep L5.
    partly = {"filter": F + " and not curVal > 50 or sensor", "code": C, "form": "frame"}
    assert _energy(partly, app)
    if hasattr(hs, "behaviour"):
        code = "held(his.gt(10), 30)"
        x, y = hs.behaviour(app, [{"filter": a, "code": code, "form": "frame"},
                                  {"filter": b, "code": code, "form": "frame"}])
        assert not hs.trivial(x) and x != y


def test_text_concatenation_is_not_taken_for_commutative():
    """Round-6 review (L5): `+` was sorted like a sum, so sib('cool and ' + 'valve and cmd') and sib('valve and cmd'
    + 'cool and ') (another filter) had one shape. A `+` with text in it keeps its order."""
    from baler.single import health_safety as hs
    from baler.single import rule_packs

    F, C = rule_packs.RULES["ahu_heat_cool"]["filter"], rule_packs.RULES["ahu_heat_cool"]["code"]
    s1 = C.replace("sib('cool and valve and cmd')", "sib('cool and ' + 'valve and cmd')")
    s2 = C.replace("sib('cool and valve and cmd')", "sib('valve and cmd' + 'cool and ')")
    assert hs._shape(F, s1) != hs._shape(F, s2)
    assert hs._shape(F, "held(his + sib('x and y'), 3)") == hs._shape(F, "held(sib('y and x') + his, 3)")  # numbers


HEAT_COOL_EVASIONS = {
    "intermediate var": "h = his.gt(10)\nheld(h & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "not le": "held(~his.le(10) & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "keyword minutes": "held(his.gt(10) & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), minutes=30)",
    "where": "held((his > 10).where(running(FAN_STATUS), False) & sib('cool and valve and cmd').gt(10), 30)",
    "sib keyword": "held(his.gt(10) & sib(flt='cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "other quotes and spacing": "held(his.gt(10) & sib(\"valve and  cool and cmd\").gt(10) & running(FAN_STATUS), 30)",
    "a float limit": "held(his.gt(10.0) & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "text joined": "held(his.gt(10) & sib('cool and ' + 'valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "intermediate var, its limit changed": "h = his.gt(12)\nheld(h & sib('cool and valve and cmd').gt(15) & "
                                           "running(FAN_STATUS), 40)",
    "reordered, its limits changed": "held(running(FAN_STATUS) & (sib('cmd and cool and valve') > 15) & (12 < his), 45)",
}
NOT_HEAT_COOL = {
    "| for &": "held(his.gt(10) | sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "lt for gt": "held(his.lt(10) & sib('cool and valve and cmd').gt(10) & running(FAN_STATUS), 30)",
    "another sibling": "held(his.gt(10) & sib('valve and cmd' + 'cool and ').gt(10) & running(FAN_STATUS), 30)",
    "fan off": "held(his.gt(10) & sib('cool and valve and cmd').gt(10) & ~running(FAN_STATUS), 30)",
}


@pytest.mark.parametrize("what", sorted(HEAT_COOL_EVASIONS) + ["a repeated filter term"])
def test_a_rewrite_of_the_heat_cool_rule_the_shape_doesnt_know_is_still_taken_for_it(app, what):
    """Round-6 review (L5): a copy of the heating-and-cooling pack rule written another way (an intermediate name,
    `~x.le(10)`, a keyword argument, `.where`, a repeated filter term; and with its limits changed too) had another
    shape, so it gave energy advice on S2 AHU-2 (an operating room) again. energy_saving() decides by what the rule
    does: run on the synthetic site beside the pack rule, it finds the same faults at the same times."""
    from baler.single import rule_packs

    spec = rule_packs.RULES["ahu_heat_cool"]
    flt, code = (spec["filter"] + " and heat", spec["code"]) if what == "a repeated filter term" else \
        (spec["filter"], HEAT_COOL_EVASIONS[what])
    rule = {"id": "copy", "name": "copy", "form": "frame", "filter": flt, "code": code,
            "lookback_min": spec["lookback_min"], "severity": "warning"}
    assert _energy(rule, app), what


@pytest.mark.parametrize("what", sorted(NOT_HEAT_COOL))
def test_a_rule_that_does_something_else_is_not_taken_for_the_heat_cool_rule(app, what):
    """The other side (round 7, L5): with the pack rule's filter, a rule that finds other faults (| for &, < for >,
    another sibling, the fan off) is not an energy-saving one. (A limit changed is not another rule: thresholds
    aside, `.gt(1000)` is the earlier form's `.gt(10)`.)"""
    from baler.single import rule_packs

    spec = rule_packs.RULES["ahu_heat_cool"]
    rule = {"form": "frame", "filter": spec["filter"], "code": NOT_HEAT_COOL[what], "lookback_min": 60}
    assert not _energy(rule, app), what


def test_an_evasive_copy_run_live_still_leaves_the_operating_room_ahu_out(app):
    """End to end (round 7, L5): the intermediate-name copy run as a person's rule leaves S2 AHU-2 out, said so,
    and still finds S2 AHU-1."""
    from baler.single import alarms, rule_packs
    from baler.single import health_safety as hs

    spec = rule_packs.RULES["ahu_heat_cool"]
    rule = {"id": "copy", "name": "copy", "form": "frame", "filter": spec["filter"],
            "code": HEAT_COOL_EVASIONS["intermediate var"], "lookback_min": spec["lookback_min"],
            "severity": "warning"}
    if hasattr(hs, "decide"):  # the explicit step after a rule is saved; the judging path only reads it
        hs.decide(app, rule)
    live = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
    got = {_short(p) for p in live["matches"]}
    assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, got
    assert {_short(p): x for p, x in live["not_judged"].items()}["s2.ahu2.hcv"]["reason"] == hs.REASON


def test_every_energy_saving_rule_is_told_apart_on_the_synthetic_site(app):
    """The behaviour check can tell (round 7, L5): on the synthetic site every energy-saving pack rule (and earlier
    form) and template finds some fault, so a copy is compared on something; and no other pack rule or template
    with the same filter does what one of them does (or a copy of it would be masked, or judged, as the other)."""
    from baler.single import health_safety as hs
    from baler.single import rule_library

    by = {}
    for r in hs._references():
        by.setdefault(hs._filter_shape(r["filter"]), []).append(r)
    others = []
    for k, spec in rule_packs_rules().items():
        if k not in hs.ENERGY_SAVING:
            others += [{"key": k, "filter": spec["filter"], "code": c, "form": "frame",
                        "lookback_min": spec.get("lookback_min") or 60} for c in [spec["code"], *spec.get("was", [])]]
    for k, t in rule_library.TEMPLATES.items():
        if k not in hs.ENERGY_SAVING_TEMPLATES:
            others.append({"key": k, "filter": t["filter"], "code": t["code"], "form": t.get("form") or "window",
                           "lookback_min": t.get("lookback_min") or 60})
    told, same = [], []
    for f, refs in sorted(by.items()):
        oth = [o for o in others if hs._filter_shape(o["filter"]) == f]
        got = hs.behaviour(app, refs + oth)
        told += [r["key"] for r, g in zip(refs, got) if hs.trivial(g)]
        same += [(o["key"], r["key"]) for o, go in zip(oth, got[len(refs):]) for r, gr in zip(refs, got) if go == gr]
    assert not told and not same, (told, same)


def rule_packs_rules():
    from baler.single import rule_packs

    return rule_packs.RULES


def test_no_energy_saving_rule_shares_its_shape_with_one_that_is_not():
    """energy_saving() decides by shape (filter and code, comments and thresholds aside): no pack rule (or an earlier
    form) or starter template that is energy-saving has the shape of one that is not, or a copy of the other would
    be masked (or judged) as it."""
    from baler.single import health_safety as hs
    from baler.single import rule_library, rule_packs

    by = {}
    for k, spec in rule_packs.RULES.items():
        for c in [spec["code"], *spec.get("was", [])]:
            by.setdefault(hs._shape(spec["filter"], c), set()).add((k, k in hs.ENERGY_SAVING))
    for k, t in rule_library.TEMPLATES.items():
        by.setdefault(hs._shape(t["filter"], t["code"]), set()).add((k, k in hs.ENERGY_SAVING_TEMPLATES))
    both = [sorted(v) for v in by.values() if len({e for _, e in v}) > 1]
    assert not both, both


def test_a_reinstall_keeps_the_code_it_replaced_and_offers_it_back(tmp_path):
    """Round-4 review (finding 5): re-installing a pack rule a person had edited discarded their code for good (the
    record said only that it was installed again). The code it replaces is kept in the record and listed with the
    rule (GET /rules: `replaced`, not shown to a viewer), and the rule editor offers it back
    (tests/e2e/single_ui_rule_replaced_code.js). A re-install over the pack's own code keeps nothing; an upgrade
    still never overwrites an edit."""
    import os
    import subprocess
    import threading

    from baler.single import rule_packs
    from baler.single.app import App, make_server

    key = "ahu_heat_cool"
    mine = "held(his.gt(25) & sib('cool and valve and cmd').gt(25), 45)  # mine: our valves leak below 25 %"
    a = App(tmp_path, graph_in_memory=True)
    try:
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        rid = rule_packs.apply(a, [key], backfill_days=0)["rules"][0]["rule_id"]
        rule_packs.apply(a, [key], backfill_days=0)  # over the pack's own code: nothing to keep
        with a.pool.connection() as conn:  # a person's edit
            conn.execute("UPDATE rules SET code = ? WHERE id = ?", (mine, rid))
        assert rid not in rule_packs.upgrade_installed(a)  # an upgrade never overwrites it
        rule_packs.apply(a, [key], backfill_days=0)  # installed again from the pack, explicitly
        with a.pool.connection() as conn:
            said = [d for (d,) in conn.execute("SELECT detail FROM record_edits WHERE action = 'rule-reinstall' "
                                               "AND entity_uri = ? ORDER BY ts", (f"rule:{rid}",))]
        assert len(said) == 2 and mine in said[-1] and mine not in said[0], said  # the record keeps it
        kept = rule_packs.replaced(a)
        assert [x["code"] for x in kept[rid]] == [mine], kept  # one: the first re-install replaced the pack's own
        if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
            pytest.skip("Playwright isn't available to node")
        srv = make_server(a, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            script = Path(__file__).resolve().parent / "e2e" / "single_ui_rule_replaced_code.js"
            r = subprocess.run(["node", str(script)], env={
                **os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": "correct-horse-9",
                "RULE_NAME": rule_packs.RULES[key]["name"], "OLD_CODE": mine},
                capture_output=True, text=True, timeout=180, check=False)
        finally:
            srv.shutdown()
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 3, r.stdout
    finally:
        a.close()


def test_a_missing_optional_component_is_not_applicable_and_a_missing_must_have_is_not_judged(tmp_path):
    """Round-3 review 6 (the orchestrator's call): dataset.realistic() with S1 VAV-1-01's reheat valve removed (a
    cooling-only VAV) and S1 VAV-1-02's zone setpoint removed; VAV reheat while cooling is on. VAV-1-01 reads "not
    applicable: no reheat valve point (if it has one, it isn't pointed)", counted apart (not_applicable), not as not
    judged and never clean; VAV-1-02 stays "not judged: insufficient points (zone air temp sp)". The page lists them
    apart (tests/e2e/single_ui_not_applicable.js). Before (b116e1c), the cooling-only VAV was counted not judged."""
    import os
    import subprocess
    import threading

    from baler.haystack_import import import_records
    from baler.single import alarms, faults, rule_packs
    from baler.single import history as hist
    from baler.single.app import App, make_server

    gone = {"s1.ahu1.vav01.rhv", "s1.ahu1.vav02.zatsp"}
    recs = [r for r in dataset.realistic(json.loads(json.dumps(dataset.records(dataset.SMALL)))) if r["bid"] not in gone]
    a = App(tmp_path, graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        # the two VAVs report (#466: a unit not reporting is not judged on every page, as on Today); the rest don't
        end = datetime.fromtimestamp(datetime.now(UTC).timestamp() // 900 * 900, UTC)
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(U + b, False if kind == "Bool" else 50.0, end - timedelta(minutes=15 * i),
                                            None) for v in ("s1.ahu1.vav01", "s1.ahu1.vav02")
                                           for b, kind in _his_of(recs, v) for i in range(8)])
        rule_packs.apply(a, ["vav_reheat_cooling"], backfill_days=0)
        alarms.evaluate_all(a)
        name = rule_packs.RULES["vav_reheat_cooling"]["name"]
        j = faults.judgement(a, [])
        e = {x["equip_dis"]: x for x in j["equips"]}
        one, two = e["S1 VAV-1-01"], e["S1 VAV-1-02"]
        why = "not applicable: no reheat valve point (if it has one, it isn't pointed)"
        # #466: its state is Today's (no check for it applies: not judged); its check that does not apply is listed
        # apart, never as a check that could not run
        assert one["state"] == "not_judged" and one["not_applicable"] == [{"reason": why, "rules": [name]}], one
        assert not one["not_judged"] and not one.get("insufficient")
        assert two["state"] == "not_judged" and {"reason": "insufficient points (zone air temp sp)", "rules": [name],
                                                 "detail": None} in two["not_judged"], two
        site = {_short(k): x for k, x in j["by_site"].items()}["s1"]
        assert site["units_not_applicable"] >= 1 and site["clean"] == 0, site
        assert j["units_not_applicable"] >= 1
        if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
            pytest.skip("Playwright isn't available to node")
        srv = make_server(a, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            script = Path(__file__).resolve().parent / "e2e" / "single_ui_not_applicable.js"
            r = subprocess.run(["node", str(script)], env={
                **os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": "correct-horse-9",
                "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}, capture_output=True, text=True, timeout=180, check=False)
        finally:
            srv.shutdown()
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 3, r.stdout
    finally:
        a.close()
