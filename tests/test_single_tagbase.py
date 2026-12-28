"""The tagging workbench without suggestions (baler.single.tagbase, tagvocab, tagchanges, tagcheck, tagwork):
what needs no guess. Each expectation is worked by hand from the inputs: the words a name splits into,
which pack rules a set of points lets run, a change set and its undo, only the calcs a change reaches being
computed again, a session file carried to another node, the validator, the routes' roles, and the page in a
browser. The suggestion engine is tested in test_single_tagging.py; here it may be installed or not, and
`test_with_the_engine_off_the_rest_of_the_workbench_works` turns it off."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import tagbase, tagchanges, tagcheck, tagvocab, tagwork

# ------------------------------------------------------------------ words, units, tags


@pytest.mark.parametrize(("text", "want"), [
    ("supplyAirTemp", ["supply", "air", "temp"]),
    ("SA-T", ["sa", "t"]),
    ("ZN_T", ["zn", "t"]),
])
def test_a_name_splits_into_its_words(text, want):
    assert tagvocab.tokens(text) == want


@pytest.mark.parametrize(("text", "want"), [
    ("degrees-fahrenheit", "°F"), ("°F", "°F"), ("percent", "%"), ("kW", "kW"), ("no such unit", None),
    (None, None),
])
def test_vendor_unit_text_becomes_a_unit(text, want):
    assert tagvocab.unit_of(text) == want


def test_the_point_code_is_its_name_with_the_equipment_part_taken_off():
    assert tagbase.point_code({"name": "VAV-1-03-ZN-T"}, "VAV-1-03") == "znt"
    assert tagbase.point_code({"name": "VAV-1-03-ZN-T"}, None) == "vav103znt"  # no equipment part known
    assert tagbase.point_code({"name": "VAV-1-04-ZN-T"}, "VAV-1-04") == "znt"  # look-alikes share it
    assert tagbase.point_code({"path": "B/AHU3/VAV14/ZNT", "name": "ZNT"}, "B/AHU3/VAV14") == "znt"


@pytest.mark.parametrize(("markers", "flt", "want"), [
    ({"discharge", "air", "temp", "sensor"}, "discharge and air and temp and sensor and equipRef->ahu", True),
    ({"discharge", "air", "temp", "sensor"}, "zone and (temp or humidity)", False),
    ({"zone", "air", "humidity", "sensor"}, "zone and (temp or humidity)", True),
    ({"zone", "air", "temp", "sensor"}, "temp and not sp", True),
    ({"zone", "air", "temp", "sp"}, "temp and not sp", False),
])
def test_the_filter_evaluator_over_markers(markers, flt, want):
    assert tagbase.matches(markers, flt) is want


def test_which_vav_pack_rules_a_set_of_points_lets_run():
    # the vav pack's 9 rules (rule_packs.PACKS): with a zone temperature alone, the three that read only it run
    # (cold, hot, oscillation); vav_zone_sp also reads the zone setpoint, so it waits for one.
    zt = {"zone", "air", "temp", "sensor"}
    r = tagbase.runnable("vav", [zt])
    assert r["possible"] == 9
    assert sorted(r["runnable"]) == ["vav_zone_cold", "vav_zone_hot", "vav_zone_oscillation"]
    sp_block = next(b for b in r["blocked"] if b["key"] == "vav_zone_sp")
    assert sp_block["missing"] == ["zone and air and temp and sp"]
    # add the setpoint and a flow sensor and setpoint: zone_sp, flow_sp and occupied_no_flow (occupancy has a
    # fallback, .fillna) run too: 6. Damper and reheat rules still lack their points.
    more = [zt, {"zone", "air", "temp", "sp"}, {"discharge", "air", "flow", "sensor"},
            {"discharge", "air", "flow", "sp"}]
    assert len(tagbase.runnable("vav", more)["runnable"]) == 6
    assert tagbase.runnable(None, [zt]) == {"runnable": [], "blocked": [], "possible": 0}


@pytest.mark.parametrize(("markers", "want"), [
    ({"supply", "air", "temp", "sensor"}, {"discharge", "air", "temp", "sensor"}),
    ({"supply", "chilled", "water", "temp", "sensor"}, {"leaving", "chilled", "water", "temp", "sensor"}),
    ({"return", "chilled", "water", "temp", "sensor"}, {"entering", "chilled", "water", "temp", "sensor"}),
    ({"return", "air", "temp", "sensor"}, {"return", "air", "temp", "sensor"}),  # return air stays
    ({"zoneAirTemp", "sensor"}, {"zone", "air", "temp", "sensor"}),
    ({"temperature", "setpoint", "zone", "air"}, {"temp", "sp", "zone", "air"}),
])
def test_haystack_3_and_vendor_forms_map_to_haystack_4(markers, want):
    assert tagcheck.h4_form(markers)[0] == want


def test_history_statistics_by_hand():
    t0 = 1_780_000_000_000
    h = 3_600_000
    # 0, 1, 0, 1 hourly: on/off sent as numbers
    s = tagbase.his_stats([t0, t0 + h, t0 + 2 * h, t0 + 3 * h], [0.0, 1.0, 0.0, 1.0], end_ms=t0 + 3 * h)
    assert s["n"] == 4 and s["boolish"] and s["distinct"] == 2 and s["min"] == 0 and s["max"] == 1
    assert s["mean"] == 0.5 and s["silent_s"] == 0
    # nothing for the last 3 days before the end: dead
    d = tagbase.his_stats([t0, t0 + h], [70.0, 71.0], end_ms=t0 + h + 3 * 86_400_000)
    assert d["silent_s"] == 3 * 86400


def test_data_says_a_temperature_in_the_fahrenheit_range_is_not_celsius():
    p = {"name": "ZN-T", "unit": "°C", "kind": "Number", "markers": ["zone", "air", "temp", "sensor"],
         "stats": {"n": 100, "min": 68, "max": 76, "p05": 69.0, "p95": 75.0, "mean": 72, "std": 1.5, "distinct": 50}}
    fix = [d for d in tagbase.data_suggestions(p) if d["field"] == "unit"]
    assert [d["value"] for d in fix] == ["°F"] and "69.0 to 75.0" in fix[0]["reasons"][0]



def _unit_fixes(unit, markers, lo, hi, **st):
    p = {"name": "P", "unit": unit, "kind": "Number", "markers": markers,
         "stats": {"n": 100, "min": lo, "max": hi, "p05": lo, "p95": hi, "mean": (lo + hi) / 2, "std": 1.0,
                   "distinct": 50, "integral": False, **st}}
    return [d["value"] for d in tagbase.data_suggestions(p) if d["field"] == "unit"]


@pytest.mark.parametrize("unit, markers, lo, hi, st", [
    # an air flow in m³/h is a flow: never relabelled cfm (the values would be 1.7 times off)
    ("m³/h", ["discharge", "air", "flow", "sensor"], 400.0, 3000.0, {}),
    ("L/s", ["discharge", "air", "flow", "sensor"], 100.0, 900.0, {}),
    # hot water at 60-82 °C is Celsius, not Fahrenheit mislabelled
    ("°C", ["leaving", "hot", "water", "temp", "sensor"], 60.0, 82.0, {}),
    # a staged fan speed 1-4 is states, not a percent
    (None, ["discharge", "air", "fan", "speed", "sensor"], 1.0, 4.0, {"integral": True, "distinct": 4}),
])
def test_a_unit_the_source_gives_right_is_not_relabelled_by_the_import_fixes(unit, markers, lo, hi, st):
    # tagging review (e/f/g): on site g 19 of 40 unit fixes were wrong, relabelling without converting
    assert _unit_fixes(unit, markers, lo, hi, **st) == []


def _unit_cases():
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "tagging_unit_cases.json").read_text())["cases"]


@pytest.mark.parametrize("case", _unit_cases(), ids=lambda c: f"{c['site']}-{c['name']}-{c['unit_raw']}")
def test_the_unit_wrongly_offered_on_sites_e_and_g_is_offered_no_more(case):
    # 24 points: m3/h air flow offered cfm, hot water in °C offered °F, a 1-4 fan speed offered %
    p = {"name": case["name"], "unit": tagvocab.unit_of(case["unit_raw"]), "unit_raw": case["unit_raw"],
         "kind": case["kind"], "enum": case["enum"], "markers": case["markers"], "stats": case["stats"]}
    got = [d for d in tagbase.data_suggestions(p) if d["field"] == "unit"]
    assert case["wrong_fix"] not in [d["value"] for d in got], got
    assert all(d["value"] == case["truth_unit"] for d in got), got  # anything still offered is the right unit


def test_a_multistate_or_enum_point_is_never_given_a_unit():
    assert _unit_fixes(None, ["zone", "air", "fan", "speed", "cmd"], 0.0, 3.0, integral=True, distinct=4) == []
    p = {"name": "MODE", "unit": None, "kind": "Number", "enum": "off,low,high", "markers": ["damper", "cmd"],
         "stats": {"n": 50, "min": 0, "max": 60, "p05": 0, "p95": 60, "mean": 30, "std": 9, "distinct": 30}}
    assert [d for d in tagbase.data_suggestions(p) if d["field"] == "unit"] == []


def test_a_mislabelled_unit_is_still_fixed_where_the_values_say_so():
    assert _unit_fixes("°C", ["discharge", "air", "temp", "sensor"], 55.0, 70.0) == ["°F"]  # air at 55-70 °C: no
    assert _unit_fixes("°C", ["leaving", "hot", "water", "temp", "sensor"], 140.0, 180.0) == []  # out of °F range
    assert _unit_fixes(None, ["discharge", "air", "flow", "sensor"], 400.0, 3000.0) == ["cfm"]
    assert _unit_fixes(None, ["discharge", "air", "fan", "speed", "sensor"], 0.0, 100.0) == ["%"]


def test_the_pick_list_names_haystack_tags_in_plain_words_with_brick_beside_them():
    pl = tagvocab.picklist()
    dat = next(e for e in pl if set(e["markers"]) == {"discharge", "air", "temp", "sensor"})
    # the Brick class comes from rules/haystack_to_brick.yaml (Brick 1.3 names discharge air as such)
    assert dat["brick"] == "Discharge_Air_Temperature_Sensor" and dat["words"]
    # no Xeto names are shown: entries are words, markers and a Brick class
    assert all("ph::" not in e["words"] and "ph.points" not in e["words"] for e in pl)



# ------------------------------------------------------------------ change sets on a node

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"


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
                tz="New_York", **dict.fromkeys(markers, True))


RECS = [
    _rec("s1", site=True, tz="New_York"),
    _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"),
    _rec("s1.m", equip=True, meter=True, elec=True, siteRef="@s1"),
    _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"),
    _point("s1.ahu1.dat", "s1.ahu1", "°F", "discharge", "air", "temp", "sensor"),
    _point("s1.ahu1.x7", "s1.ahu1", "°F"),            # untagged: its setpoint, as it turns out
    _point("s1.kwh", "s1.m", "kWh", "elec", "energy"),
    _point("s1.loose", "s1.m", "°F", "zone", "air", "temp", "sensor"),  # on the wrong equip
]
SPREAD = {"name": "Spread", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"},
                                                                     "sp": {"filter": "discharge and air and temp and sp"}},
          "expr": "dat - sp", "precision": 2}
ENERGY = {"name": "Energy x2", "targets": "meter and equip", "inputs": {"e": {"filter": "elec and energy"}},
          "expr": "e * 2", "unit": "kWh"}


def U(i):
    return f"urn:point:haystack/site/{i}"


def E(i):
    return f"urn:equip:haystack:site:{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    with a.pool.connection() as conn:
        history.write_point_values(conn, [(U("s1.ahu1.dat"), 60.0, T0, "°F"), (U("s1.ahu1.dat"), 62.0, T0 + M, "°F"),
                                          (U("s1.ahu1.x7"), 55.0, T0, "°F"), (U("s1.ahu1.x7"), 55.0, T0 + M, "°F"),
                                          (U("s1.kwh"), 10.0, T0, "kWh")])
    yield a
    a.close()


def _markers(app, uri):
    return tagchanges._markers(tagchanges._rec(app, uri))


def test_a_change_set_previews_applies_and_undoes(app):
    ops = [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"discharge": True, "air": True, "temp": True, "sp": True}},
           {"op": "move", "id": U("s1.loose"), "equip": E("s1.vav1")}]
    pv = tagchanges.preview(app, ops)
    assert pv["errors"] == [] and pv["count"] == 2
    tag_row = pv["changes"][0]
    assert tag_row["before"] == {} and tag_row["after"]["sp"] is True
    assert tag_row["rules_gained"] == []  # the packs read a setpoint as a sibling, never as the rule's point
    # tagged as the sensor instead, it is the point of every pack rule whose filter is the discharge temperature
    from baler.single import rule_packs
    want = [r["name"] for pk in rule_packs.PACKS for r in pk["rules"]
            if r["filter"].startswith("discharge and air and temp and sensor")]
    pv2 = tagchanges.preview(app, [{"op": "tags", "id": U("s1.ahu1.x7"),
                                    "set": {"discharge": True, "air": True, "temp": True, "sensor": True}}])
    assert want and set(want) <= set(pv2["changes"][0]["rules_gained"])
    assert pv["changes"][1]["before"] == {"equip": E("s1.m")} and pv["changes"][1]["after"] == {"equip": E("s1.vav1")}
    assert "sp" not in _markers(app, U("s1.ahu1.x7"))  # a preview writes nothing
    res = tagchanges.apply(app, ops, WHO, "first", recompute=False)
    assert {"discharge", "air", "temp", "sp"} <= _markers(app, U("s1.ahu1.x7"))
    assert tagchanges._equip_of(app, U("s1.loose")) == E("s1.vav1")
    # the record history has one tagging entry per operation, with who and the change's id
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT entity_uri, detail FROM record_edits WHERE action = 'tagging'").fetchall()
    assert {r[0] for r in rows} == {U("s1.ahu1.x7"), U("s1.loose")}
    assert all(json.loads(r[1])["change"] == res["id"] and json.loads(r[1])["by"] == WHO for r in rows)
    tagchanges.undo(app, res["id"], WHO)
    assert not {"discharge", "air", "temp", "sp"} & _markers(app, U("s1.ahu1.x7"))
    assert tagchanges._equip_of(app, U("s1.loose")) == E("s1.m")
    with pytest.raises(tagchanges.ChangeError, match="already undone"):
        tagchanges.undo(app, res["id"], WHO)


def test_nothing_is_written_when_any_operation_in_the_set_is_wrong(app):
    ops = [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}},
           {"op": "move", "id": U("s1.loose"), "equip": "urn:equip:nowhere"}]
    with pytest.raises(tagchanges.ChangeError, match="no equip urn:equip:nowhere"):
        tagchanges.apply(app, ops, WHO, recompute=False)
    assert "sp" not in _markers(app, U("s1.ahu1.x7"))
    with pytest.raises(ValueError):  # equipRef is the graph's, not a hand tag
        tagchanges.apply(app, [{"op": "tags", "id": U("s1.loose"), "set": {"equipRef": "x"}}], WHO, recompute=False)


def test_a_new_equip_with_points_moved_onto_it_and_a_ref_then_undone(app):
    new = "urn:equip:tag/s1/ahu-2"
    ops = [{"op": "equip", "id": new, "dis": "AHU-2", "site": E("s1"),  # the importer names this site so
            "tags": {"ahu": True, "airHandlingEquip": True}},
           {"op": "move", "id": U("s1.loose"), "equip": new},
           {"op": "tags", "id": E("s1.vav1"), "set": {"airRef": {"ref": new}}}]
    res = tagchanges.apply(app, ops, WHO, recompute=False)
    recs = app.backend.read_filter('equip and dis=="AHU-2"', None)
    assert len(recs) == 1 and "ahu" in recs[0] and str(recs[0]["siteRef"].id).endswith("s1")
    vav = tagchanges._rec(app, E("s1.vav1"))
    assert vav["airRef"].id == recs[0]["id"].id
    pt = tagchanges._rec(app, U("s1.loose"))
    assert pt["equipRef"].id == recs[0]["id"].id
    tagchanges.undo(app, res["id"], WHO)
    assert app.backend.read_filter('equip and dis=="AHU-2"', None) == []
    assert "airRef" not in tagchanges._rec(app, E("s1.vav1"))
    assert tagchanges._equip_of(app, U("s1.loose")) == E("s1.m")


def test_only_the_calcs_a_change_reaches_are_computed_again(app):
    from baler.single import calc_engine, calcs

    sp = calcs.save(app, SPREAD, WHO)
    en = calcs.save(app, ENERGY, WHO)
    calc_engine.tick(app)
    # before: Spread can't bind on AHU-1 (no setpoint point), so nothing of it is stored
    assert app.backend.read_filter(f"computed and calcId=={sp['id']}", None) == []
    res = tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"),
                                  "set": {"discharge": True, "air": True, "temp": True, "sp": True}}], WHO)
    ref = res["refreshed"]
    assert [c["id"] for c in ref["calcs"]] == [sp["id"]] and ref["unchanged_calcs"] == 1
    assert ref["calcs"][0]["targets"] == [E("s1.ahu1")]
    out = calcs.output_uri(sp["id"], E("s1.ahu1"))
    from baler.single import history
    with app.pool.connection() as conn:
        _ts, vals = history.read_arrays(conn, out)
    # dat - sp at T0: 60 - 55 = 5; at T0+1m: 62 - 55 = 7
    assert [float(v) for v in vals] == [5.0, 7.0]
    del en


def test_a_session_file_carries_the_changes_to_another_node(app, tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"discharge": True, "air": True,
                                                                           "temp": True, "sp": True}}],
                     WHO, "setpoint", session="walk-1", recompute=False)
    later = tagchanges.apply(app, [{"op": "tags", "id": U("s1.kwh"), "set": {"siteMeter": True}}], WHO, "meter",
                             session="walk-1", recompute=False)
    tagchanges.undo(app, later["id"], WHO)  # undone: not in the file
    doc = json.loads(json.dumps(tagchanges.export(app, "walk-1")))
    assert doc["format"] == "baler-tagging-session" and [c["title"] for c in doc["changes"]] == ["setpoint"]
    b = App(tmp_path / "other", graph_in_memory=True)
    try:
        import_records(b.store, [oh.from_hayson(r) for r in RECS], "site")
        dry = tagchanges.reapply(b, doc, WHO, dry_run=True)
        assert "sp" not in _markers(b, U("s1.ahu1.x7")) and dry
        tagchanges.reapply(b, doc, WHO, dry_run=False)
        assert {"discharge", "air", "temp", "sp"} <= _markers(b, U("s1.ahu1.x7"))
        assert "siteMeter" not in _markers(b, U("s1.kwh"))
    finally:
        b.close()
    with pytest.raises(tagchanges.ChangeError):
        tagchanges.reapply(app, {"format": "something else"}, WHO)


def test_the_validator_ranks_by_damage_and_says_what_cannot_see_a_record(app):
    v = tagcheck.validate(app)
    by = {(p["id"], p["code"]) for p in v["problems"]}
    x7 = next(i for i, p in tagbase.snapshot(app, with_stats=False)["points"].items() if p["uri"] == U("s1.ahu1.x7"))
    kwh = next(i for i, p in tagbase.snapshot(app, with_stats=False)["points"].items() if p["uri"] == U("s1.kwh"))
    assert (x7, "untagged") in by       # no tags at all: the worst kind, first
    assert (kwh, "no_function") in by   # elec energy, but not marked a sensor (Haystack 4: elec energy sensor)
    # both severity 3; x7's name says nothing the workbench is sure of, so which rules it hides is unknown
    # and it ranks after kwh's (whose hidden rules are known)
    assert {p["code"] for p in v["problems"] if p["severity"] == 3} >= {"untagged", "no_function"}
    sev = [p["severity"] for p in v["problems"]]
    assert sev == sorted(sev, reverse=True)
    # 4 points: x7 and kwh don't conform; dat and loose (zone air temp sensor) do
    assert v["conformance"]["points"] == 4 and v["conformance"]["conforming"] == 2
    vav = next(p for p in v["problems"] if p["code"] == "no_airref")
    assert vav["severity"] == 1


def test_the_validator_finds_two_functions_and_an_unmarked_meter_total_and_leaves_weather_alone(app):
    """#428: a point both cmd and sensor, and a meter's energy without total, are problems; the weather station and
    points Baler makes itself are not; a CSV that would put both on one point is refused in its preview."""
    from baler.single import tagtable, weather

    weather._ensure_station(app, "urn:site:haystack:site:s1", "S1")
    both = {"op": "tags", "id": U("s1.ahu1.dat"), "set": {"cmd": True}}
    tagchanges.apply(app, [both, {"op": "tags", "id": U("s1.kwh"), "set": {"sensor": True}}], WHO, recompute=False)
    v = tagcheck.validate(app)
    by = {p["code"]: p for p in v["problems"]}
    assert by["two_functions"]["uri"] == U("s1.ahu1.dat") and by["two_functions"]["detail"] == "cmd and sensor"
    assert by["meter_total"]["uri"] == U("s1.kwh")
    assert not [p for p in v["problems"] if "weather" in p["uri"] and p["code"] in ("equip_untyped", "unknown_kind")]
    tagchanges.apply(app, [{"op": "tags", "id": U("s1.kwh"), "set": {"total": True}}], WHO, recompute=False)
    assert "meter_total" not in tagcheck.validate(app)["counts"]

    site = next(iter(tagbase.snapshot(app, with_stats=False)["sites"]))
    text = tagtable.export_csv(app, site)
    assert "air sensor temp zone" in text
    _ops, info = tagtable.import_csv(app, site, text.replace("air sensor temp zone", "air cmd sensor temp zone"))
    assert _ops == [] and [p["reason"] for p in info["problems"]] == [
        "cmd and sensor on one point: pick one of sensor, cmd, sp, synthetic"]


def test_each_problem_names_its_rule_and_what_to_do_and_an_owners_naming_is_checked_too(srv):
    """#540: the rule and the fix in words on every problem, and the owner's own name pattern in the same list."""
    import requests

    base, _adm, viewer = srv
    get = lambda **q: requests.get(base + "/tagging/validate", headers=viewer, params=q)
    assert set(tagcheck.RULES) == set(tagcheck.WORDS) == set(tagcheck.SEVERITY)
    v = get().json()
    assert v["problems"] and all(p["rule"] and p["do"] and p["dis"] for p in v["problems"])
    assert "naming" not in v["counts"]
    fn = next(p for p in v["problems"] if p["code"] == "no_function")
    assert fn["rule"] == "A point is exactly one of sensor, cmd, sp or synthetic." and "Pick one" in fn["do"]
    named = [p["dis"] for p in get(naming="S1.AHU1.*").json()["problems"] if p["code"] == "naming"]
    assert sorted(named) == ["S1.KWH", "S1.LOOSE"]
    assert get(naming="<a>_<a>").status_code == 400


def test_a_fix_keeps_the_original_beside_it(app):
    p = U("s1.ahu1.dat")
    tagchanges.apply(app, [{"op": "tags", "id": p, "set": {"unit": "°C", "srcUnit": "°F"}}], WHO, recompute=False)
    r = tagchanges._rec(app, p)
    assert r["unit"] == "°C" and r["srcUnit"] == "°F"


# ------------------------------------------------------------------ routes and roles


@pytest.fixture
def srv(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield base, login("admin@example.com"), login("viewer@example.com")
    s.shutdown()


def test_routes_read_for_viewers_and_write_for_operators(srv):
    import requests

    base, adm, viewer = srv
    sites = requests.get(base + "/tagging/sites", headers=viewer).json()
    assert len(sites) == 1
    ops = [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}}]
    assert requests.post(base + "/tagging/preview", headers=viewer, json={"ops": ops}).json()["count"] == 1
    assert requests.post(base + "/tagging/apply", headers=viewer, json={"ops": ops}).status_code == 403
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": ops, "title": "t"})
    assert r.status_code == 200, r.text
    assert requests.get(base + "/tagging/changes", headers=viewer).json()[0]["title"] == "t"
    bad = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": "nope"}]})
    assert bad.status_code == 400
    assert "Xeto" not in requests.get(base + "/tagging/picklist?q=zone+temp", headers=viewer).text
    model = requests.get(base + "/tagging/export-model", headers=viewer)
    assert model.status_code == 200 and "ph::" in model.text or "ph." in model.text


def test_templates_come_from_the_packs_and_an_equip_makes_its_look_alikes_match(app):
    t = tagwork.pack_templates()
    vav = next(x for x in t if x["type"] == "vav")
    assert {"zone", "air", "temp", "sensor"} in [set(p["markers"]) for p in vav["points"]]


def test_a_bacnet_points_state_names_count_as_its_enum(tmp_path):
    """Windrow publishes a multi-state object's state text as bacnetStateText (a list) and a binary one's as
    bacnetInactiveText / bacnetActiveText: the workbench reads them as the point's states."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("s1", site=True, tz="New_York"), _rec("s1.d", equip=True, siteRef="@s1"),
            {**_point("s1.d.mode", "s1.d", None), "bacnetStateText": ["Off", "Auto", "Hand"]},
            {**_point("s1.d.fan", "s1.d", None), "bacnetInactiveText": "Stopped", "bacnetActiveText": "Running"},
            {**_point("s1.d.own", "s1.d", None), "enum": "a,b", "bacnetStateText": ["x"]}]
    for r in recs[2:]:
        r.pop("unit")
    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        got = {p["uri"]: p["enum"] for p in tagbase.snapshot(a, with_stats=False)["points"].values()}
        assert got == {U("s1.d.mode"): "Off,Auto,Hand", U("s1.d.fan"): "Stopped,Running", U("s1.d.own"): "a,b"}
    finally:
        a.close()


def test_an_equip_on_no_site_is_put_on_the_one_its_points_name_and_back(tmp_path):
    """A Windrow device equip has no site; its points say srcSite. The validator's fix and the workbench's
    equip batch both put it on that site (the site hasPart it), and undo takes it off again."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("s1", site=True, tz="New_York"), _rec("s2", site=True, tz="New_York"), _rec("dev7", equip=True),
            {**_point("dev7.sat", "dev7", "°F", "discharge", "air", "temp", "sensor"), "srcSite": "S2"}]
    recs[3].pop("siteRef")
    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        v = tagcheck.validate(a)
        p = next(x for x in v["problems"] if x["code"] == "equip_no_site")
        assert p["fix"] == [{"op": "site", "id": E("dev7"), "site": E("s2")}]  # srcSite S2 is site s2's dis
        res = tagchanges.apply(a, p["fix"], WHO, recompute=False)
        assert tagchanges._site_of(a, E("dev7")) == E("s2")
        assert str(tagchanges._rec(a, U("dev7.sat"))["siteRef"].id).endswith("s2")  # the point follows
        tagchanges.undo(a, res["id"], WHO)
        assert tagchanges._site_of(a, E("dev7")) is None
    finally:
        a.close()


# ------------------------------------------------------------------ the page, in a browser

def _playwright() -> bool:
    import shutil
    import subprocess

    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


LOOSE = {"AHU-1": [("SA-T", "°F", 55.0), ("RA-T", "°F", 72.0), ("MA-T", "°F", 62.0), ("OA-DMPR", "%", 30.0),
                   ("CLG-VLV", "%", 40.0), ("SA-SP", "°F", 55.0)],
         "VAV-1-01": [("ZN-T", "°F", 71.0), ("ZN-SP", "°F", 72.0), ("DMPR", "%", 50.0), ("FLOW", "cfm", 400.0),
                      ("FLOW-SP", "cfm", 450.0)],
         "VAV-1-02": [("ZN-T", "°F", 73.0), ("ZN-SP", "°F", 72.0), ("DMPR", "%", 60.0), ("FLOW", "cfm", 300.0),
                      ("FLOW-SP", "cfm", 350.0)]}


def loose_points(app, extra: dict | None = None) -> None:
    """A site and loose raw points as a connector leaves them: a name, a unit, srcSite, history; no tags.
    `extra`: more points, {equip prefix: [(name, unit, value)]}."""
    from rdflib import RDF, Literal, URIRef

    from baler import ingest, record_edit
    from baler.single import history
    from baler.store import TD

    record_edit.create_record(app.store, "site", "urn:site:t/main", {"dis": "Main", "tags": {"tz": "New_York"}})
    triples, rows = [], []
    t0 = int(T0.timestamp() * 1000)
    for eq, pts in LOOSE.items():
        for name, unit, v in pts + (extra or {}).get(eq, []):
            uri = f"urn:point:sql/t/{eq}-{name}"
            node = URIRef(uri)
            triples += [(node, RDF.type, TD.RawPoint), (node, TD.sourceTopic, Literal(uri[10:]))]
            for tag, val in (("navName", f"{eq}-{name}"), ("srcSite", "Main"), ("unit", unit), ("srcUnit", unit),
                             ("kind", "Number")):
                triples += [(node, p, o) for p, o in ingest._tag_triples(tag, val)]
            rows += [(uri, v + (i % 3) * 0.5, t0 + i * 60_000, unit, name) for i in range(30)]
    app.store.add_many(triples)
    with app.pool.connection() as conn:
        history.write_point_values(conn, rows)


def test_with_the_engine_off_the_rest_of_the_workbench_works(srv, app):
    """No suggestion engine (app.tag_engine None, as on a node without baler.single.tagging): the routes that
    suggest answer 404; the rest reads the model as it is tagged. The validator still finds the untagged
    point and the one with no function, offering no one-click answer to what they are; the fixes that need
    no guess (an equip's site, a unit kept beside the original) are still offered."""
    import requests

    base, adm, viewer = srv
    app.tag_engine = None
    for path in ("/tagging/workbench", "/tagging/equip?key=e:s1.ahu1"):
        assert requests.get(base + path, headers=viewer).status_code == 404, path
    v = requests.get(base + "/tagging/validate", headers=viewer).json()
    by = {p["code"]: p for p in v["problems"] if p["uri"] in (U("s1.ahu1.x7"), U("s1.kwh"))}
    assert by["untagged"]["fix"] is None and by["untagged"]["detail"] == "no suggestion"
    assert by["no_function"]["fix"] is None and "no suggestion" in by["no_function"]["detail"]
    assert v["conformance"]["points"] == 4 and v["conformance"]["conforming"] == 2  # as with the engine
    pt = requests.get(base + "/tagging/point?id=" + next(
        i for i, p in tagbase.snapshot(app, with_stats=False)["points"].items() if p["uri"] == U("s1.ahu1.dat")),
        headers=viewer).json()
    assert pt["suggestion"] is None and isinstance(pt["data"], list)
    # tag by name: the pattern previews, then applies; look-alikes need their targets named
    r = requests.post(base + "/tagging/pattern", headers=adm, json={"match": "*X7*", "markers": ["discharge", "air",
                                                                                                   "temp", "sp"]})
    assert r.status_code == 200 and r.json()["count"] == 1, r.text
    ahu = "@" + next(i for i, e in tagbase.snapshot(app, with_stats=False)["equips"].items() if e["uri"] == E("s1.ahu1"))
    r = requests.post(base + "/tagging/like", headers=adm, json={"from": ahu})
    assert r.status_code == 400 and "say which equipment" in r.json()["error"]
    r = requests.post(base + "/tagging/like", headers=adm, json={"from": ahu, "to": [E("s1.vav1")]})
    assert r.status_code == 200, r.text
    assert requests.get(base + "/tagging/import-report", headers=viewer).json()["sources"]
    sites = requests.get(base + "/tagging/sites", headers=viewer).json()
    assert (sites[0]["points"], sites[0]["equips"], sites[0]["equips_typed"]) == (4, 3, 3)


def _mislabelled(tmp_path):
    """Loose points plus discharge air temperatures whose values read in °F (55): two sent as °C, one as %."""
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    loose_points(app, {"AHU-1": [("DA-T2", "°C", 55.0), ("DA-T3", "°C", 56.0), ("DA-T4", "%", 55.0)]})
    ops = tagwork.pattern(app, None, "*DA-T?", ["discharge", "air", "temp", "sensor"])
    tagchanges.apply(app, ops, WHO, recompute=False)
    return app


def v_rows(app):
    return tagcheck.validate(app)["problems"]


def test_a_unit_is_never_a_fix_it_is_a_suggestion_with_its_values_grouped_by_source_unit(tmp_path):
    # tagging review: "Apply fixes" relabelled units in bulk without converting (19 of 40 wrong on site g)
    app = _mislabelled(tmp_path)
    try:
        [src] = tagcheck.import_report(app)["sources"].values()
        assert not [op for f in src["fixes"] for op in f["ops"] if "unit" in op.get("set", {})]
        g, pct = src["unit_suggestions"]  # the larger group first
        assert (pct["from"], pct["to"], len(pct["points"])) == ("%", "°F", 1)
        assert (g["from"], g["to"], g["action"], len(g["points"]), len(g["ops"])) == ("°C", "°F", "relabel", 2, 2)
        assert all(p["values"][0] >= 55.0 and p["values"][1] <= 57.0 for p in g["points"])
        assert all(op["set"] == {"unit": "°F", "srcUnit": "°C"} for op in g["ops"])  # the original kept
        assert not [p for p in v_rows(app) if p.get("fix") and any("unit" in op.get("set", {}) for op in p["fix"])]
        rows = [p for p in v_rows(app) if p["code"] == "unit_conflict"]
        assert len(rows) == 1 and rows[0]["fix"] is None and rows[0]["suggest"]["to"] == "°F"  # % on a temp
        assert all(p["suggest"]["values"] for p in rows)
    finally:
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_tagging_page_reviews_a_unit_before_relabelling_it_in_a_browser(tmp_path):
    """tests/e2e/single_ui_tagging_units.js: units that look wrong are suggestions with their values, relabelled
    only after a review, the original kept."""
    import os
    import subprocess
    from pathlib import Path

    from baler.single.app import make_server

    app = _mislabelled(tmp_path)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging_units.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9",
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(x.startswith("ok ") for x in r.stdout.splitlines()) == 5, r.stdout
        pts = {p["name"]: p for p in tagbase.snapshot(app, with_stats=False)["points"].values()}
        for n in ("AHU-1-DA-T2", "AHU-1-DA-T3"):
            assert (pts[n]["unit"], pts[n]["tags"].get("srcUnit")) == ("°F", "°C"), pts[n]
        assert pts["AHU-1-DA-T4"]["unit"] == "%"  # not reviewed: left as it was
    finally:
        s.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_tagging_page_without_suggestions_in_a_browser(tmp_path):
    """tests/e2e/single_ui_tagging_base.js against loose points: progress, problems, what each source brought,
    the pick list, tagging by name previewed and applied, undo; a viewer can't change anything."""
    import os
    import subprocess
    from pathlib import Path

    from baler.single.app import App, make_server

    app = App(tmp_path / "d", graph_in_memory=True)
    loose_points(app)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging_base.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9"}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        s.shutdown()
        app.close()


# ------------------------------------------------------------------ review fixes: ids, atomicity, drop, exact undo

CRAFTED = "urn:point:x> ?p ?o . ?s ?q ?w . #\n<urn:y"


def _triples(app, uri):
    """Every triple naming `uri` (subject or object), read straight from the store: what exact means."""
    t = f"<{uri}>"
    out = {(t, json.dumps(r["p"], sort_keys=True), json.dumps(r["o"], sort_keys=True))
           for r in app.store.select(f"SELECT ?p ?o WHERE {{ {t} ?p ?o }}")}
    return out | {(json.dumps(r["s"], sort_keys=True), json.dumps(r["p"], sort_keys=True), t)
                  for r in app.store.select(f"SELECT ?s ?p WHERE {{ ?s ?p {t} }}")}


def _graph(app):
    return {(json.dumps(r["s"]), json.dumps(r["p"]), json.dumps(r["o"]))
            for r in app.store.select("SELECT ?s ?p ?o WHERE { ?s ?p ?o FILTER(isIRI(?s) && STRSTARTS(STR(?s), 'urn:')) }")}


def _odd(app, i="s1.odd"):
    """An equip whose tags the edit API can't write (Bool, date, list) beside a Number with a unit."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_rec(i, equip=True, siteRef="@s1", enabled=False,
                                                   installed={"_kind": "date", "val": "2021-03-04"},
                                                   modes=["occ", "unocc"],
                                                   cap={"_kind": "number", "val": 12.5, "unit": "kW"}))], "site")
    return E(i)


@pytest.mark.parametrize("op", [
    {"op": "tags", "id": CRAFTED, "set": {"sp": True}},
    {"op": "move", "id": CRAFTED, "equip": E("s1.vav1")},
    {"op": "move", "id": U("s1.loose"), "equip": CRAFTED},
    {"op": "equip", "id": CRAFTED, "dis": "x", "site": E("s1")},
    {"op": "equip", "id": "urn:equip:ok", "dis": "x", "site": CRAFTED},
    {"op": "site", "id": E("s1.vav1"), "site": CRAFTED},
    {"op": "tags", "id": U("s1.loose"), "set": {"airRef": {"ref": CRAFTED}}},
    {"op": "drop", "id": CRAFTED},
])
def test_a_crafted_id_in_any_field_is_refused_before_it_reaches_sparql(app, op, monkeypatch):
    g0 = _graph(app)
    sent = []
    for name in ("query", "select", "update"):
        real = getattr(app.store, name)
        monkeypatch.setattr(app.store, name, lambda q, _real=real: (sent.append(q), _real(q))[1])
    with pytest.raises(tagchanges.ChangeError):
        tagchanges.apply(app, [op], WHO, recompute=False)
    assert tagchanges.preview(app, [op])["errors"]
    doc = {"format": "baler-tagging-session", "changes": [{"title": "x", "ops": [op]}]}
    for dry in (True, False):  # reapply looked the point's equip up before checking the id
        try:
            res = tagchanges.reapply(app, doc, WHO, dry_run=dry)
        except tagchanges.ChangeError:
            continue
        assert dry and res["changes"][0]["errors"]
    assert not [q for q in sent if "?q ?w" in q]  # no query or update ever held it
    assert _graph(app) == g0


def test_a_failure_part_way_puts_back_what_was_written_and_logs_nothing(app, monkeypatch):
    from baler import record_edit

    ops = [{"op": "move", "id": U("s1.loose"), "equip": E("s1.vav1")},
           {"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}, "remove": ["kind"]},
           {"op": "tags", "id": U("s1.kwh"), "set": {"siteMeter": True}}]
    g0 = _graph(app)
    real, calls = record_edit.apply_edit, []

    def flaky(store, uri, body):
        calls.append(uri)
        if len(calls) == 2:
            raise RuntimeError("store went away")
        return real(store, uri, body)
    monkeypatch.setattr(record_edit, "apply_edit", flaky)
    with pytest.raises(RuntimeError):
        tagchanges.apply(app, ops, WHO, recompute=False)
    assert _graph(app) == g0
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tagging_changes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM record_edits WHERE action = 'tagging'").fetchone()[0] == 0


def test_a_value_bad_late_in_the_set_writes_nothing(app):
    g0 = _graph(app)
    with pytest.raises(tagchanges.ChangeError):
        tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}},
                               {"op": "tags", "id": U("s1.kwh"), "set": {"flag": [1, 2]}}], WHO, recompute=False)
    assert _graph(app) == g0


def test_drop_takes_only_an_empty_equip(app):
    for uri, why in ((U("s1.loose"), "isn't an equip"), (E("s1"), "isn't an equip"), (E("s1.m"), "still has 2")):
        with pytest.raises(tagchanges.ChangeError, match=why):
            tagchanges.apply(app, [{"op": "drop", "id": uri}], WHO, recompute=False)
    # its points moved off first in the same change set, it may go
    res = tagchanges.apply(app, [{"op": "move", "id": U("s1.kwh"), "equip": E("s1.vav1")},
                                 {"op": "move", "id": U("s1.loose"), "equip": E("s1.vav1")},
                                 {"op": "drop", "id": E("s1.m")}], WHO, recompute=False)
    assert tagchanges._rec(app, E("s1.m")) is None
    with pytest.raises(tagchanges.ChangeError, match="still has 1"):  # a point moved onto it is a child too
        tagchanges.apply(app, [{"op": "move", "id": U("s1.kwh"), "equip": E("s1.ahu1")},
                               {"op": "move", "id": U("s1.loose"), "equip": E("s1.ahu1")},
                               {"op": "move", "id": U("s1.ahu1.x7"), "equip": E("s1.vav1")},
                               {"op": "drop", "id": E("s1.vav1")}], WHO, recompute=False)
    tagchanges.undo(app, res["id"], WHO)
    assert tagchanges._equip_of(app, U("s1.kwh")) == E("s1.m")


def test_a_dropped_equip_comes_back_exactly_with_its_dashboard_scope(app):
    odd = _odd(app)
    vav = E("s1.vav1")
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO dashboards (id, name, scope, tiles, range, created_at, updated_at) "
                     "VALUES ('d1', 'd', ?, '[]', '{}', 0, 0)", (json.dumps({"sites": [], "equips": [odd, vav]}),))
    before = _triples(app, odd)
    assert any("boolean" in o for _s, _p, o in before) and any("date" in o for _s, _p, o in before)
    res = tagchanges.apply(app, [{"op": "drop", "id": odd}], WHO, recompute=False)
    assert _triples(app, odd) == set()

    def scope():
        with app.pool.connection() as conn:
            return json.loads(conn.execute("SELECT scope FROM dashboards WHERE id = 'd1'").fetchone()[0])["equips"]
    assert scope() == [vav]  # the record editor's delete cleanup ran (edit.forget)
    tagchanges.undo(app, res["id"], WHO)
    assert _triples(app, odd) == before
    assert sorted(scope()) == sorted([odd, vav])
    r = tagchanges._rec(app, odd)
    assert r["enabled"] is False and r["cap"].unit == "kW" and str(r["installed"]) == "2021-03-04"


def test_undo_puts_back_values_the_edit_api_cannot_write(app):
    odd = _odd(app)
    before = _triples(app, odd)
    res = tagchanges.apply(app, [{"op": "tags", "id": odd, "remove": ["enabled", "installed", "modes"],
                                  "set": {"cap": 3}}], WHO, recompute=False)
    assert "enabled" not in tagchanges._rec(app, odd)
    tagchanges.undo(app, res["id"], WHO)
    assert _triples(app, odd) == before
    assert tagchanges._rec(app, odd)["enabled"] is False


def test_undo_refuses_when_a_later_change_touched_the_same_record(app):
    from baler import record_edit

    x7 = U("s1.ahu1.x7")
    first = tagchanges.apply(app, [{"op": "tags", "id": x7, "set": {"sp": True, "note": "orig"}}], WHO, "first",
                             recompute=False)
    later = tagchanges.apply(app, [{"op": "tags", "id": x7, "set": {"note": "later"}}], WHO, "later", recompute=False)
    now = _triples(app, x7)
    with pytest.raises(tagchanges.Conflict, match=f"{later['id']} \\(later\\)"):
        tagchanges.undo(app, first["id"], WHO)
    assert _triples(app, x7) == now  # nothing overwritten, and it can still be undone later
    tagchanges.undo(app, later["id"], WHO)
    # a hand edit through the record editor counts too
    record_edit.apply_edit(app.store, x7, {"set": {"note": "hand"}})
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES (?, ?, 'edit', NULL, ?)",
                     (datetime.now(timezone.utc).timestamp(), x7, json.dumps({"by": "ed@example.com"})))
    with pytest.raises(tagchanges.Conflict, match="record edit \\(edit, ed@example.com\\)"):
        tagchanges.undo(app, first["id"], WHO)
    record_edit.apply_edit(app.store, x7, {"set": {"note": "orig"}})
    tagchanges.undo(app, first["id"], WHO)
    assert "sp" not in _markers(app, x7) and "note" not in tagchanges._rec(app, x7)


def test_two_undos_at_once_only_one_runs(app, monkeypatch):
    res = tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}}], WHO, recompute=False)
    inside, go = threading.Event(), threading.Event()
    real = tagchanges._revert

    def slow(a, step):
        inside.set()
        go.wait(10)
        return real(a, step)
    monkeypatch.setattr(tagchanges, "_revert", slow)
    out = []
    t = threading.Thread(target=lambda: out.append(tagchanges.undo(app, res["id"], WHO)))
    t.start()
    assert inside.wait(10)
    with pytest.raises(tagchanges.Conflict, match="already undone"):
        tagchanges.undo(app, res["id"], WHO)
    go.set()
    t.join(10)
    assert out and out[0]["undone"] == res["id"]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tagging_changes WHERE title LIKE 'undo of%'").fetchone()[0] == 1


@pytest.mark.parametrize(("op", "why"), [
    ({"op": "move", "id": E("s1.vav1"), "equip": E("s1.ahu1")}, "isn't a point"),
    ({"op": "move", "id": U("s1.loose"), "equip": U("s1.kwh")}, "no equip"),
    ({"op": "move", "id": U("s1.loose"), "equip": E("s1")}, "no equip"),
    ({"op": "move", "id": U("s1.loose"), "equip": E("s2.ahu")}, "within its site"),
    ({"op": "site", "id": U("s1.loose"), "site": E("s2")}, "isn't an equip"),
    ({"op": "site", "id": E("s1.vav1"), "site": E("s1.ahu1")}, "no site"),
    ({"op": "site", "id": E("s1.vav1"), "site": None}, "no site"),
])
def test_move_and_site_check_what_they_move_and_where(app, op, why):
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in (_rec("s2", site=True, tz="New_York"),
                                                             _rec("s2.ahu", equip=True, ahu=True, siteRef="@s2"))],
                   "site")
    with pytest.raises(tagchanges.ChangeError, match=why):
        tagchanges.apply(app, [op], WHO, recompute=False)


def test_the_routes_answer_400_for_a_bad_file_409_for_a_conflict_and_hide_who_from_viewers(srv):
    import requests

    base, adm, viewer = srv
    bad = {"format": "baler-tagging-session", "changes": [{"title": "x", "ops": ["not an op"]}]}
    for dry in (True, False):
        r = requests.post(base + "/tagging/reapply", headers=adm, json={"doc": bad, "dry_run": dry})
        assert r.status_code == 400, r.text
    r = requests.post(base + "/tagging/reapply", headers=adm, json={"doc": {**bad, "changes": ["x"]}})
    assert r.status_code == 400, r.text
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "drop", "id": U("s1.loose")}]})
    assert r.status_code == 400 and "isn't an equip" in r.json()["error"]
    x7 = U("s1.ahu1.x7")
    first = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7,
                                                                               "set": {"note": "a"}}]}).json()
    requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7, "set": {"note": "b"}}]})
    r = requests.post(base + "/tagging/undo", headers=adm, json={"id": first["id"]})
    assert r.status_code == 409 and "changed since" in r.json()["error"]
    assert "who" not in requests.get(base + "/tagging/export", headers=viewer).json()["changes"][0]
    assert requests.get(base + "/tagging/export", headers=adm).json()["changes"][0]["who"] == "admin@example.com"


# ------------------------------------------------------------------ second review: what undo compares, the lock, 500s

def test_an_edit_during_refresh_is_not_taken_into_the_change(app, monkeypatch):
    from baler import record_edit

    x7 = U("s1.ahu1.x7")
    real = tagchanges.refresh

    def edit_meanwhile(a, before, after=None):
        record_edit.apply_edit(a.store, x7, {"set": {"note": "later"}})  # lands while the calcs rerun
        return real(a, before, after)
    monkeypatch.setattr(tagchanges, "refresh", edit_meanwhile)
    res = tagchanges.apply(app, [{"op": "tags", "id": x7, "set": {"note": "orig"}}], WHO)
    with pytest.raises(tagchanges.Conflict):
        tagchanges.undo(app, res["id"], WHO)
    assert tagchanges._rec(app, x7)["note"] == "later"
    assert len([t for t in _triples(app, x7) if "note" in t[1]]) == 1


def test_a_write_to_another_tag_while_a_change_runs_is_not_undone(app, monkeypatch):
    from baler import record_edit

    x7 = U("s1.ahu1.x7")
    real = tagchanges._apply_one

    def with_ingest(a, op):  # a source's tag write on the same record, which takes no lock
        out = real(a, op)
        record_edit.apply_edit(a.store, x7, {"set": {"srcDescription": "from the source"}})
        return out
    monkeypatch.setattr(tagchanges, "_apply_one", with_ingest)
    res = tagchanges.apply(app, [{"op": "tags", "id": x7, "set": {"sp": True}}], WHO, recompute=False)
    monkeypatch.setattr(tagchanges, "_apply_one", real)
    tagchanges.undo(app, res["id"], WHO)
    r = tagchanges._rec(app, x7)
    assert "sp" not in r and r["srcDescription"] == "from the source"


def test_the_record_editor_and_change_sets_share_one_lock(srv, app):
    import requests

    from baler.single import edit

    base, adm, _viewer = srv
    x7 = U("s1.ahu1.x7")
    done = {}
    with edit.lock(app):
        ts = [threading.Thread(target=lambda: done.setdefault("patch", requests.patch(
                  base + "/records", headers=adm, json={"id": x7, "set": {"note": "x"}}).status_code)),
              threading.Thread(target=lambda: done.setdefault("apply", tagchanges.apply(
                  app, [{"op": "tags", "id": x7, "set": {"sp": True}}], WHO, recompute=False)))]
        for t in ts:
            t.start()
        for t in ts:
            t.join(0.5)
        assert done == {}  # both wait for the lock
    for t in ts:
        t.join(10)
    assert done["patch"] == 200 and done["apply"]["id"]


def test_undo_ignores_what_a_calc_linked_to_the_equip_since(app):
    from baler.single.tagchanges import _HAS_POINT, _IS_POINT_OF, _write

    ahu = E("s1.ahu1")
    res = tagchanges.apply(app, [{"op": "tags", "id": ahu, "set": {"note": "x"}}], WHO, recompute=False)
    out = "urn:point:calc/spread/ahu1"  # what calc_engine.ensure_output links to a target equip
    _write(app, [], [(f"<{out}>", f"<{_IS_POINT_OF}>", f"<{ahu}>"), (f"<{ahu}>", f"<{_HAS_POINT}>", f"<{out}>")])
    tagchanges.undo(app, res["id"], WHO)
    assert "note" not in tagchanges._rec(app, ahu)
    assert (f"<{ahu}>", json.dumps({"type": "uri", "value": _HAS_POINT}, sort_keys=True),
            json.dumps({"type": "uri", "value": out}, sort_keys=True)) in _triples(app, ahu)


def test_a_store_write_failing_mid_set_leaves_every_record_as_it_was(app, monkeypatch):
    odd = _odd(app)
    ops = [{"op": "move", "id": U("s1.loose"), "equip": E("s1.vav1")},
           {"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True, "note": "n"}, "remove": ["kind"]},
           {"op": "tags", "id": odd, "remove": ["enabled", "modes"]},
           {"op": "drop", "id": odd},
           {"op": "tags", "id": U("s1.kwh"), "set": {"siteMeter": True}}]
    g0 = _graph(app)
    real = app.store.update
    for n in range(1, 12):
        calls = []

        def flaky(q, _n=n, _calls=calls):
            _calls.append(q)
            if len(_calls) == _n:
                raise RuntimeError(f"write {_n} failed")
            return real(q)
        monkeypatch.setattr(app.store, "update", flaky)
        try:
            tagchanges.apply(app, ops, WHO, recompute=False)
        except RuntimeError:
            monkeypatch.setattr(app.store, "update", real)
            assert _graph(app) == g0, f"write {n} failed"
            assert tagchanges.history(app) == []
            continue
        monkeypatch.setattr(app.store, "update", real)
        assert n > 1 and len(calls) < n  # every write failed in turn; this set needs fewer
        break
    else:
        pytest.fail("the set never got through")


def test_a_later_ref_to_a_made_equip_stops_its_undo(app):
    from baler import record_edit

    new = "urn:equip:tag/s1/ahu-2"
    res = tagchanges.apply(app, [{"op": "equip", "id": new, "dis": "AHU-2", "site": E("s1")},
                                 {"op": "tags", "id": E("s1.vav1"), "set": {"airRef": {"ref": new}}}],
                           WHO, recompute=False)
    tagchanges.apply(app, [{"op": "tags", "id": E("s1.m"), "set": {"feedRef": {"ref": new}}}], WHO, recompute=False)
    with pytest.raises(tagchanges.Conflict, match="named by 1 Ref"):
        tagchanges.undo(app, res["id"], WHO)
    assert record_edit.exists(app.store, new)
    record_edit.apply_edit(app.store, E("s1.m"), {"remove": ["feedRef"]})
    tagchanges.undo(app, res["id"], WHO)  # its own airRef goes with it
    assert not record_edit.exists(app.store, new) and "airRef" not in tagchanges._rec(app, E("s1.vav1"))


def test_a_failed_refresh_is_a_warning_on_a_change_that_stands(app, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("calc engine down")
    monkeypatch.setattr(tagchanges, "refresh", broken)
    res = tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}}], WHO)
    assert "calc engine down" in res["warning"] and "sp" in _markers(app, U("s1.ahu1.x7"))
    assert tagchanges.history(app)[0]["id"] == res["id"]


def test_reapply_checks_every_set_before_applying_any(app):
    doc = {"format": "baler-tagging-session", "changes": [
        {"title": "good", "ops": [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}}]},
        {"title": "bad", "ops": [{"op": "move", "id": U("s1.loose"), "equip": "urn:equip:nowhere"}]}]}
    with pytest.raises(tagchanges.ChangeError, match="change set 2 \\(bad\\).*nothing was applied"):
        tagchanges.reapply(app, doc, WHO, dry_run=False)
    assert "sp" not in _markers(app, U("s1.ahu1.x7")) and tagchanges.history(app) == []


def test_the_routes_answer_400_not_500_and_hide_who_in_the_history_from_viewers(srv, app):
    import requests

    base, adm, viewer = srv
    x7 = U("s1.ahu1.x7")
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7, "set": {"sp": True}}],
                                                                  "session": {"not": "text"}})
    assert r.status_code == 400, r.text
    g0 = _graph(app)
    # half a surrogate pair: no store can hold it, so it's refused whole
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7,
                                                                           "set": {"note": "a\ud800"}}]})
    assert r.status_code == 400, r.text
    assert _graph(app) == g0 and tagchanges.history(app) == []
    # a line break, then backslash-quote (rdflib's n3() wrote it broken): lands exactly as sent
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7,
                                                                           "set": {"note": 'a\nb\\"'}}]})
    assert r.status_code == 200, r.text
    note = app.store.select(f"SELECT ?v WHERE {{ <{x7}> <urn:baler:haystack#note> ?v }}")
    assert [b["v"]["value"] for b in note] == ['a\nb\\"']
    ok = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "tags", "id": x7, "set": {"sp": True}}]})
    requests.post(base + "/tagging/undo", headers=adm, json={"id": ok.json()["id"]})
    seen = requests.get(base + "/tagging/changes", headers=viewer).json()
    assert seen and not any("who" in c or "undone_by" in c for c in seen)
    full = requests.get(base + "/tagging/changes", headers=adm).json()
    assert any(c.get("undone_by") == "admin@example.com" for c in full)


# ------------------------------------------------------------------ third review: a made record goes whole; one lock

def test_undoing_a_made_equip_refuses_while_anything_was_added_on_it(app):
    from baler import record_edit
    from baler.single import calc_engine, calcs

    new = "urn:equip:tag/s1/meter-2"
    res = tagchanges.apply(app, [{"op": "equip", "id": new, "dis": "Meter 2", "site": E("s1"),
                                  "tags": {"meter": True, "elec": True}},
                                 {"op": "move", "id": U("s1.kwh"), "equip": new}], WHO, recompute=False)
    en = calcs.save(app, ENERGY, WHO)
    calc_engine.tick(app)  # its output point is linked to the new meter (calc_engine.ensure_output)
    out = calcs.output_uri(en["id"], new)
    assert record_edit.exists(app.store, out)
    with pytest.raises(tagchanges.Conflict, match=f"{new} was made by this change and calc {en['id']} \\(Energy x2\\) "
                       "targets it since"):
        tagchanges.undo(app, res["id"], WHO)
    assert record_edit.exists(app.store, new) and tagchanges._equip_of(app, U("s1.kwh")) == new


def test_undoing_a_made_equip_takes_the_output_its_own_refresh_bound(app):
    """The calc was there first: the change's refresh binds it to the new meter, so its output is the
    change's own. Undo drops it (record, history, span) and the calc keeps its other targets."""
    from baler import record_edit
    from baler.single import calc_engine, calcs, history

    en = calcs.save(app, ENERGY, WHO)
    calc_engine.tick(app)
    new = "urn:equip:tag/s1/meter-2"
    res = tagchanges.apply(app, [{"op": "equip", "id": new, "dis": "Meter 2", "site": E("s1"),
                                  "tags": {"meter": True, "elec": True}},
                                 {"op": "move", "id": U("s1.kwh"), "equip": new}], WHO)
    out = calcs.output_uri(en["id"], new)
    assert record_edit.exists(app.store, out)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calc_spans WHERE calc_id = ? AND target = ?",
                            (en["id"], new)).fetchone()[0] == 1
        assert len(history.read_arrays(conn, out)[1]) == 1
    tagchanges.undo(app, res["id"], WHO)
    assert _triples(app, out) == set() and _triples(app, new) == set()
    assert tagchanges._equip_of(app, U("s1.kwh")) == E("s1.m")
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calc_spans WHERE calc_id = ? AND target = ?",
                            (en["id"], new)).fetchone()[0] == 0
        assert len(history.read_arrays(conn, out)[1]) == 0
    assert calcs.get(app, en["id"])  # the calc stays, with its other target


def test_undoing_a_made_equip_refuses_after_a_later_tag_on_it(app):
    from baler import record_edit

    new = "urn:equip:tag/s1/ahu-3"
    res = tagchanges.apply(app, [{"op": "equip", "id": new, "dis": "AHU-3", "site": E("s1")}], WHO, recompute=False)
    later = tagchanges.apply(app, [{"op": "tags", "id": new, "set": {"note": "x"}}], WHO, recompute=False)
    with pytest.raises(tagchanges.Conflict, match="added since"):
        tagchanges.undo(app, res["id"], WHO)
    tagchanges.undo(app, later["id"], WHO)
    tagchanges.undo(app, res["id"], WHO)
    assert _triples(app, new) == set() and not record_edit.exists(app.store, new)


def test_the_calcs_are_bound_before_the_lock_is_taken(app, monkeypatch):
    from baler.single import edit

    real, free = tagchanges._bindings, []

    def check(a):
        t = threading.Thread(target=lambda: free.append(edit.lock(a).acquire(timeout=0.2) and
                                                        (edit.lock(a).release() or True)))
        t.start()
        t.join(5)
        return real(a)
    monkeypatch.setattr(tagchanges, "_bindings", check)
    tagchanges.apply(app, [{"op": "tags", "id": U("s1.ahu1.x7"), "set": {"sp": True}}], WHO)
    assert free == [True, True]  # before the change and (in refresh) after it, both unlocked


def test_a_bulk_edit_takes_the_lock_once_around_its_one_update(srv, app, monkeypatch):
    import requests

    from baler.single import edit

    base, adm, _viewer = srv
    real, taken = edit.lock, []
    monkeypatch.setattr(edit, "lock", lambda a: (taken.append(1), real(a))[1])
    ids = [U("s1.ahu1.x7"), U("s1.kwh"), U("s1.loose")]
    r = requests.post(base + "/records/bulk", headers=adm, json={"ids": ids, "set": {"note": "b"}})
    assert r.status_code == 200, r.text
    assert len(taken) == 1  # all or none (record_edit.apply_edits): one update under one lock


def _waits_for_the_lock(app, fn) -> bool:
    from baler.single import edit

    done = []
    with edit.lock(app):
        t = threading.Thread(target=lambda: done.append(fn()))
        t.start()
        t.join(0.4)
        waited = not done
    t.join(10)
    return waited and bool(done)


@pytest.mark.parametrize("writer", ["connectors.map_equip", "weather._ensure_station", "script.derive_point"])
def test_the_other_record_writers_take_the_lock_too(app, writer):
    from types import SimpleNamespace

    from baler.single import connectors, script, weather

    call = {"connectors.map_equip": lambda: connectors.map_equip(app, {"equip": E("s1.vav1"), "site": E("s1"),
                                                                       "dis": "VAV 1"}, {"sub": "t"}),
            "weather._ensure_station": lambda: weather._ensure_station(app, E("s1"), "S1"),
            "script.derive_point": lambda: script.Console._call(SimpleNamespace(app=app), {
                "op": "derive_point", "name": "kpi one", "equip": E("s1.ahu1")}, None)}[writer]
    assert _waits_for_the_lock(app, call)
