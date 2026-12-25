"""The tagging workbench's suggestion engine (baler.single.tagging, tagsuggest; experimental). Each
expectation is worked by hand from the inputs: the tags a name makes on a kind of equipment, the equipment a
loose point belongs to, how sure a suggestion is and when the workbench asks instead, the decisions applied
in turn, and the page with suggestions in a browser. What needs no guess is in test_single_tagbase.py."""

from __future__ import annotations

import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_tagbase import (  # the same loose points and helpers
    WHO,
    _playwright,
    loose_points,
)

from baler.single import (
    site_settings,
    tagchanges,
    tagcheck,
    tagging,
    tagsuggest,
    tagwork,
)


@pytest.fixture(autouse=True)
def _suggestions_on(monkeypatch):
    """These tests are of the engine: the node setting that turns it on (off by default) is on here."""
    monkeypatch.setitem(site_settings.DEFAULTS, "tag_suggestions", True)

# ------------------------------------------------------------------ words, tags, equipment


@pytest.mark.parametrize(("point", "etype", "want"), [
    # SA-T on an air handler: supply air -> discharge in Haystack 4, a temperature reading
    ({"name": "SA-T", "unit": "°F"}, "ahu", {"discharge", "air", "temp", "sensor"}),
    # the same words spelled out, a setpoint
    ({"name": "Supply Air Temp Setpoint", "unit": "°F"}, "ahu", {"discharge", "air", "temp", "sp"}),
    # zone temperature on a VAV
    ({"name": "ZN-T", "unit": "°F"}, "vav", {"zone", "air", "temp", "sensor"}),
])
def test_a_point_is_classified_from_its_name_unit_and_equipment(point, etype, want):
    s = tagging.classify(point, etype)
    assert s is not None and set(s["markers"]) == want
    assert 0 < s["confidence"] <= 0.99 and s["reasons"]


def test_a_name_that_says_nothing_with_no_history_gets_no_suggestion():
    assert tagging.classify({"name": "XQ7"}, None) is None


@pytest.mark.parametrize(("point", "want"), [
    ({"device": "AHU-1", "name": "SA-T"}, ("device", "AHU-1")),
    ({"path": "Bldg1/AHU3/VAV14/ZNT", "name": "ZNT"}, ("path", "Bldg1/AHU3/VAV14")),
    # generic folders (Drivers, Points) are not equipment
    ({"path": "Drivers/BacnetNetwork/VAV_2/Points/ZNT", "name": "ZNT"}, ("path", "Drivers/BacnetNetwork/VAV_2")),
    ({"name": "VAV-1-03-ZN-T"}, ("name", "VAV-1-03")),
    ({"name": "SCH_AHU01_SAT"}, ("name", "SCH-AHU01")),
    ({"name": "SAT"}, None),
])
def test_the_equipment_a_loose_point_belongs_to(point, want):
    assert tagging.equip_key(point) == want


def test_equipment_kind_from_its_points_when_the_name_says_nothing():
    # vav: damper cmd 1.5 + discharge air flow 1.5 + zone air temp 1.0, each one point: (1.5+1.5+1.0)/1.5 = 2.67
    # fcu and rtu: zone air temp only, 0.6/1.5 = 0.4. vav wins.
    r = tagging.equip_type("Q7", [{"damper", "cmd"}, {"discharge", "air", "flow", "sensor"},
                                     {"zone", "air", "temp", "sensor"}])
    assert r["type"] == "vav" and r["scores"]["vav"] == 2.67 and r["scores"]["fcu"] == 0.4


def _p(pid, equip, path, *markers):
    return pid, {"id": pid, "uri": "urn:point:" + pid, "dis": path.rsplit("/", 1)[-1], "name": path.rsplit("/", 1)[-1],
                 "path": path, "markers": ["point", "his", *markers], "equip": equip, "site": "s", "unit": "°F",
                 "kind": "Number", "tags": {}}


def test_a_vav_is_linked_to_the_air_handler_it_sits_under_before_and_after_both_are_equips():
    """Bldg1/AHU3/VAV14/ZNT: VAV14 sits under AHU3 in the source's tree. Loose, the groups are path groups;
    once both are equips (how 'existing') their points' paths still say so."""
    loose = {"sites": {"s": {"id": "s", "dis": "S"}}, "equips": {}, "points": dict([
        _p("a1", None, "Bldg1/AHU3/DAT", "discharge", "air", "temp", "sensor"),
        _p("a2", None, "Bldg1/AHU3/MAT", "mixed", "air", "temp", "sensor"),
        _p("v1", None, "Bldg1/AHU3/VAV14/ZNT", "zone", "air", "temp", "sensor"),
        _p("v2", None, "Bldg1/AHU3/VAV14/DMPR", "damper", "cmd")])}
    for snap in (loose, {**loose, "equips": {
            "ea": {"id": "ea", "uri": "urn:equip:ea", "dis": "AHU3", "markers": ["equip", "ahu"], "site": "s", "tags": {}},
            "ev": {"id": "ev", "uri": "urn:equip:ev", "dis": "VAV14", "markers": ["equip", "vav"], "site": "s",
                   "tags": {}}}, "points": {k: {**p, "equip": "ea" if k.startswith("a") else "ev"}
                                         for k, p in loose["points"].items()}}):
        ident = tagging.identify(snap)
        rel = tagging.relationships(ident["equips"])
        assert [(r["kind"], r["from_dis"], r["to_dis"], r["confidence"]) for r in rel] == \
            [("airRef", "VAV14", "AHU3", 0.9)], rel


# ------------------------------------------------------------------ the page, in a browser

@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_tagging_page_in_a_browser(tmp_path):
    """tests/e2e/single_ui_tagging.js against loose points: progress, decisions with a preview, an equip's
    gaps, every decision applied, the pick list, undo; a viewer can't change anything."""
    import os
    import subprocess
    from pathlib import Path

    from baler.single.app import App, make_server

    app = App(tmp_path / "d", graph_in_memory=True)
    loose_points(app, {"AHU-1": [("RAUM-TEMP-SW", "°F", 70.0)]})  # half its words unknown: a question
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9",
               **({"SHOTS": os.environ["TAGGING_SHOTS"]} if os.environ.get("TAGGING_SHOTS") else {})}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        s.shutdown()
        app.close()


def test_every_decision_applied_in_turn_leaves_none_and_a_link_is_not_offered_twice(tmp_path):
    """Loose points named AHU-1-*, VAV-1-01-*, VAV-1-02-*: applying the first decision until none is left
    ends (a link already made isn't offered again) with every point tagged and on its equipment."""
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        site = tagwork.progress(a)[0]["id"]
        kinds = []
        for _ in range(40):
            bs = tagsuggest.batches(a, site)["batches"]
            if not bs:
                break
            kinds.append(bs[0]["kind"])
            tagchanges.apply(a, bs[0]["ops"], WHO, bs[0]["title"], recompute=False)
        assert tagsuggest.batches(a, site)["batches"] == []
        assert kinds.count("links") == 1
        p = tagwork.progress(a)[0]
        # 16 points on 3 equips (AHU-1, two VAVs), every one tagged
        assert (p["points"], p["tagged"], p["on_equip"], p["equips"], p["equips_typed"]) == (16, 16, 16, 3, 3)
        vav = a.backend.read_filter('vav and dis=="VAV-1-01"', None)[0]
        ahu = a.backend.read_filter('ahu and dis=="AHU-1"', None)[0]
        assert vav["airRef"].id == ahu["id"].id
    finally:
        a.close()


# ------------------------------------------------------------------ knowing when it doesn't know

def test_name_coverage_counts_the_words_the_vocabulary_knows():
    # RAUM-ZN-SOLL: raum, zn, soll; only zn (zone) is known: 1 of 3
    assert tagging.name_coverage({"name": "RAUM-ZN-SOLL"}) == pytest.approx(1 / 3)
    # the description counts when it says more than the name
    assert tagging.name_coverage({"name": "RAUM-ZN-SOLL", "description": "zone temp"}) == 1.0
    assert tagging.name_coverage({"name": "AI 229"}) == 0.0  # ai is filler, 229 a number: nothing to go by


def test_a_unit_that_does_not_fit_the_reading_brings_the_confidence_down():
    # 0.95, every name word known (x1), a temperature reading in inH2O (x0.4), on equipment whose kind is
    # 0.9 sure (x(0.6 + 0.4 * 1)): 0.95 * 0.4 = 0.38
    s = {"markers": ["zone", "air", "temp", "sp"], "confidence": 0.95}
    g = {"how": "name", "type": {"type": "vav", "confidence": 0.9}}
    tagging.doubt_point(s, {"name": "ZN-T", "unit": "inH₂O"}, 1.0, g)
    assert s["confidence"] == 0.38 and s["score"] == 0.95
    assert any("inH₂O doesn't fit a temp reading" in d for d in s["doubts"])
    # the same with °F: nothing taken off
    s2 = {"markers": ["zone", "air", "temp", "sp"], "confidence": 0.95}
    tagging.doubt_point(s2, {"name": "ZN-T", "unit": "°F"}, 1.0, g)
    assert s2["confidence"] == 0.95 and s2["doubts"] == []
    # half the words known, no equipment: 0.95 * (0.5 + 0.25) * 0.7 = 0.49875 -> 0.5
    s3 = {"markers": ["zone", "air", "temp", "sp"], "confidence": 0.95}
    tagging.doubt_point(s3, {"name": "x", "unit": "°F"}, 0.5, None)
    assert s3["confidence"] == 0.5


def _cx5():
    """One controller (CX-5) whose points' names name two VAVs."""
    pts = {f"p{i}": {"id": f"p{i}", "uri": f"urn:point:x/{n}", "name": n, "dis": n, "device": "CX-5",
                           "markers": ["point", "his"], "equip": None, "site": "s", "unit": u, "kind": "Number",
                           "tags": {}}
                for i, (n, u) in enumerate([("P3F04_VAV401_ZNT", "°F"), ("P3F04_VAV401_DMPR", "%"),
                                            ("P3F04_VAV402_ZNT", "°F"), ("P3F04_VAV402_DMPR", "%")])}
    return {"sites": {"s": {"id": "s", "uri": "urn:site:s", "dis": "S"}}, "equips": {}, "points": pts}


def test_a_controller_whose_points_name_several_equipment_is_asked_about_with_a_split_on_offer():
    snap = _cx5()
    ident = tagging.identify(snap)
    g = ident["equips"]["device:S:CX-5"] if "device:S:CX-5" in ident["equips"] else \
        next(x for x in ident["equips"].values() if x["how"] == "device")
    # two name keys with 2 points each: capped at 0.35; every name word known (x1)
    assert g["name_keys"] == ["P3F04-VAV401", "P3F04-VAV402"] and g["type"]["confidence"] == 0.35
    assert "2 different pieces of equipment" in g["type"]["doubts"][0]
    [ask] = tagsuggest.ask_equips(snap, [g], None)
    assert ask["kind"] == "ask" and ask["ops"] == []  # nothing pre-chosen
    labels = [c["label"] for c in ask["choices"]]
    assert labels[-1] == "Split it into 2 by name" and labels[:-1] == sorted(labels[:-1], key=str.lower)
    split = ask["choices"][-1]["ops"]
    assert [o["dis"] for o in split if o["op"] == "equip"] == ["P3F04-VAV401", "P3F04-VAV402"]
    assert sum(1 for o in split if o["op"] == "move") == 4


def test_below_the_threshold_the_workbench_asks_and_suggests_nothing(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        site = tagwork.progress(a)[0]["id"]
        sure = tagsuggest.batches(a, site)["batches"]  # at SHOW_AT these names are understood: nothing asked
        assert sure and not [b for b in sure if b["kind"] == "ask"]
        unsure = tagsuggest.batches(a, site, min_conf=1.0)["batches"]  # nothing is that sure
        assert {b["kind"] for b in unsure} <= {"ask", "data"}
        assert all(b["ops"] == [] for b in unsure if b["kind"] == "ask")
        q = next(b for b in unsure if b["kind"] == "ask" and b.get("code") == "znt")
        assert q["count"] == 2 and "name: VAV-1-01-ZN-T" in q["evidence"] and "unit: °F" in q["evidence"]
        labels = [c["label"] for c in q["choices"]]
        assert labels == sorted(labels, key=str.lower)  # alphabetical: no order hints at an answer
        zt = next(c for c in q["choices"] if c["markers"] == ["air", "sensor", "temp", "zone"])
        assert len(zt["ops"]) == 2  # choosing it tags both points
    finally:
        a.close()


def test_the_validator_offers_no_one_click_answer_it_is_not_sure_of(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a, {"AHU-1": [("RAUM-TEMP-SW", "°F", 70.0)]})
        v = tagcheck.validate(a)
        unsure = next(p for p in v["problems"] if p["code"] == "untagged" and p["uri"].endswith("AHU-1-RAUM-TEMP-SW"))
        sure = next(p for p in v["problems"] if p["code"] == "untagged" and p["uri"].endswith("VAV-1-01-ZN-T"))
        assert unsure["fix"] is None and "not sure" in unsure["detail"]
        assert sure["fix"] == [{"op": "tags", "id": "urn:point:sql/t/VAV-1-01-ZN-T",
                                "set": {"air": True, "sensor": True, "temp": True, "zone": True}}]
    finally:
        a.close()


# ------------------------------------------------------------------ the site guard

FRENCH = {"CTA-1": [("SA-T", "°C", 14.0), ("RA-T", "°C", 22.0), ("OA-DMPR", "%", 30.0), ("T-SOUFFLAGE", "°C", 14.0),
                    ("T-REPRISE", "°C", 22.0), ("V3V-CMD", "%", 40.0), ("VENTIL-SOUFFLAGE-MARCHE", "", 1.0),
                    ("REGISTRE-AIR-NEUF", "%", 30.0), ("CONSIGNE-SOUFFLAGE", "°C", 16.0)],
          "CIRC-CHAUFFAGE": [("POMPE-MARCHE", "", 1.0), ("T-DEPART", "°C", 60.0), ("T-RETOUR", "°C", 45.0),
                             ("DEFAUT-POMPE", "", 0.0)]}


@pytest.mark.parametrize(("point", "want"), [
    ({"name": "T-DEPART", "description": "Température départ"}, True),  # a letter English doesn't use
    ({"name": "LB01-GT11", "description": "Pumpe und Ventil"}, True),  # a German function word
    ({"name": "SA-T"}, False),
    # short words that are also point abbreviations don't count: o (output), da (discharge air), en (enable)
    ({"name": "DA-T O EN"}, False),
    ({"name": "AUX-HEAT-CMD", "description": "Aux heat, Los Angeles"}, False),  # aux is English; a place name
    ({"name": "PIPE-Ø50-T"}, False),  # the diameter sign
])
def test_a_points_text_in_another_language(point, want):
    assert tagging.foreign(point) is want


def test_the_site_guard_reads_the_site_as_a_whole():
    pts = {str(i): {"name": n} for i, n in enumerate(["SA-T", "RA-T", "ZN-T", "ZN-SP"])}
    assert tagging.site_guard(pts, {i: 1.0 for i in pts})["ok"]
    # half the points' words unknown on average: under the 0.60 bar
    g = tagging.site_guard(pts, {"0": 1.0, "1": 0.5, "2": 0.0, "3": 0.5})
    assert not g["ok"] and g["known"] == 0.5 and "only 50% of this site's name words" in g["why"][0]
    # every word known, but one point in four in another language (bar 0.05)
    pts["3"]["description"] = "Raumtemperatur Sollwert für Zone"
    g = tagging.site_guard(pts, {i: 1.0 for i in pts})
    assert not g["ok"] and g["foreign"] == 0.25 and "English only" in g["why"][0]
    assert tagging.site_guard({}, {})["ok"]


def test_on_a_site_it_cannot_read_the_workbench_suggests_nothing_and_asks(tmp_path, monkeypatch):
    """A French site with a few English codes (SA-T, OA-DMPR): 19% of its name words are known. Without the
    guard, OA-DMPR is offered as an outside air damper command at 0.72, and T-DEPART's 60 °C hot water is
    offered as °F (read as air from 'T' alone). With it, every decision is a question and nothing is applied
    from a reading of the names."""
    import test_single_tagbase as tb

    from baler.single.app import App

    monkeypatch.setattr(tb, "LOOSE", FRENCH)
    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        site = tagwork.progress(a)[0]["id"]
        wb = tagsuggest.batches(a, site)
        assert not wb["guard"]["ok"] and wb["guard"]["known"] == 0.19
        assert wb["batches"] and {b["kind"] for b in wb["batches"]} == {"ask"}
        assert all(b["ops"] == [] for b in wb["batches"])
        # nor does the import report offer 60 °C hot water as °F
        assert [s["unit_suggestions"] for s in tagcheck.import_report(a)["sources"].values()] == [[]]
        oa = next(x for i, x in tagwork.state(a, site)[1]["points"].items() if i.endswith("OA-DMPR"))
        assert oa["withheld"] and oa["confidence"] == 0.0 and oa["doubts"][0].startswith("suggestions are off")
        # with the bars out of the way, the engine's own reading shows one at its threshold
        monkeypatch.setattr(tagging, "GUARD_KNOWN", 0.0)
        monkeypatch.setattr(tagging, "GUARD_FOREIGN", 1.01)
        tagwork._CACHE.clear()
        assert any(b["kind"] == "points" for b in tagsuggest.batches(a, site)["batches"])
    finally:
        a.close()


def _add_site(app, sid, dis, loose):
    """Another site of loose points, as loose_points makes Main's."""
    import test_single_tagbase as tb
    from rdflib import RDF, Literal, URIRef

    from baler import ingest, record_edit
    from baler.single import history
    from baler.store import TD

    record_edit.create_record(app.store, "site", f"urn:site:t/{sid}", {"dis": dis, "tags": {"tz": "New_York"}})
    triples, rows = [], []
    t0 = int(tb.T0.timestamp() * 1000)
    for eq, pts in loose.items():
        for name, unit, v in pts:
            uri = f"urn:point:sql/{sid}/{eq}-{name}"
            node = URIRef(uri)
            triples += [(node, RDF.type, TD.RawPoint), (node, TD.sourceTopic, Literal(uri[10:]))]
            for tag, val in (("navName", f"{eq}-{name}"), ("srcSite", dis), ("unit", unit), ("srcUnit", unit),
                             ("kind", "Number")):
                triples += [(node, p, o) for p, o in ingest._tag_triples(tag, val)]
            rows += [(uri, v + (i % 3) * 0.5, t0 + i * 60_000, unit, name) for i in range(30)]
    app.store.add_many(triples)
    with app.pool.connection() as conn:
        history.write_point_values(conn, rows)


def test_the_guard_is_judged_site_by_site(tmp_path):
    """An English site and a French one on one node. Averaged together the guard passed (0.64 known) and the
    import report offered Paris's 60 °C hot water as °F; the all-sites validator offered OA-DMPR a one-click
    answer. Judged per site: Paris is withheld everywhere, Main keeps its suggestions."""
    import test_single_tagbase as tb

    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        _add_site(a, "main", "Main", tb.LOOSE)
        _add_site(a, "paris", "Paris", FRENCH)
        ids = {s["dis"]: s["id"] for s in tagwork.progress(a)}
        snap, ident = tagwork.state(a, None)
        assert not ident["guard"]["ok"] and ident["guard"]["why"] == ["suggestions are off on 1 of 2 sites"]
        units = [p["name"] for s in tagcheck.import_report(a, snap)["sources"].values()
                 for g in s["unit_suggestions"] for p in g["points"]]
        assert not [n for n in units if "CHAUFFAGE" in n]
        v = tagcheck.validate(a, snap, ident)
        assert not [p for p in v["problems"] if p["fix"] and "/paris/" in (p["uri"] or "")
                    and p["code"] in ("untagged", "no_function")]
        assert [b for b in tagsuggest.batches(a, ids["Main"])["batches"] if b["kind"] == "points"]
        assert {b["kind"] for b in tagsuggest.batches(a, ids["Paris"])["batches"]} == {"ask"}
    finally:
        a.close()


def test_aux_heat_is_english(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a, {"AHU-1": [("AUX-HEAT-CMD", "", 1.0)]})
        assert tagsuggest.batches(a, tagwork.progress(a)[0]["id"])["guard"]["ok"]
    finally:
        a.close()


def test_an_english_site_is_not_held_back(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        wb = tagsuggest.batches(a, tagwork.progress(a)[0]["id"])
        assert wb["guard"]["ok"] and wb["guard"]["known"] == 1.0 and wb["show_at"] == tagging.SHOW_AT
    finally:
        a.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_guard_on_the_page(tmp_path, monkeypatch):
    """tests/e2e/single_ui_tagging_guard.js on the French site: suggestions off, why, no Apply, the questions."""
    import os
    import subprocess
    from pathlib import Path

    import test_single_tagbase as tb

    from baler.single.app import App, make_server

    monkeypatch.setattr(tb, "LOOSE", FRENCH)
    app = App(tmp_path / "d", graph_in_memory=True)
    loose_points(app)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging_guard.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9",
               **({"SHOTS": os.environ["TAGGING_SHOTS"]} if os.environ.get("TAGGING_SHOTS") else {})}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        s.shutdown()
        app.close()


# ------------------------------------------------------------------ off by default; what people do with suggestions

def test_suggestions_are_off_by_default_and_the_workbench_is_then_as_without_the_engine(tmp_path, monkeypatch):
    """The engine is installed (tagsuggest registers it) but the node setting is off: identify() is the
    equipment as tagged, the validator and import report are those of an app with no engine at all, and
    the suggestion routes answer 404. Turning it on is admin only and audited."""
    import requests

    from baler.single.app import App, make_server

    monkeypatch.setitem(site_settings.DEFAULTS, "tag_suggestions", False)
    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        assert a.tag_engine is tagging and tagbase_engine(a) is None
        site = tagwork.progress(a)[0]["id"]
        tagwork._CACHE.clear()
        off = (tagcheck.validate(a, *tagwork.state(a, site)), tagcheck.import_report(a))
        eng, a.tag_engine = a.tag_engine, None  # as on a node without the engine
        tagwork._CACHE.clear()
        none = (tagcheck.validate(a, *tagwork.state(a, site)), tagcheck.import_report(a))
        a.tag_engine = eng
        assert off == none
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        a.accounts.create_user("op@example.com", "correct-horse-9", "operator")
        s = make_server(a, "127.0.0.1", 0)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{s.server_address[1]}"
        try:
            tok = {u: requests.post(f"{base}/auth/login", json={"email": u, "password": "correct-horse-9"}, timeout=10)
                   .json()["token"] for u in ("admin@example.com", "op@example.com")}
            hdr = {u: {"Authorization": f"Bearer {t}"} for u, t in tok.items()}
            assert requests.get(f"{base}/tagging/workbench?site={site}", headers=hdr["op@example.com"], timeout=30).status_code == 404
            assert requests.patch(f"{base}/settings", json={"tag_suggestions": True}, headers=hdr["op@example.com"],
                                  timeout=10).status_code == 403
            r = requests.patch(f"{base}/settings", json={"tag_suggestions": True, "reason": "show it"},
                               headers=hdr["admin@example.com"], timeout=10)
            assert r.status_code == 200, r.text
            assert requests.get(f"{base}/tagging/workbench?site={site}", headers=hdr["op@example.com"], timeout=30).status_code == 200
            au = site_settings.audit(a)
            assert [(x["key"], x["after"], x["who"]) for x in au][:1] == [("tag_suggestions", True, "admin@example.com")]
        finally:
            s.shutdown()
    finally:
        a.close()


def tagbase_engine(app):
    from baler.single import tagbase

    return tagbase.engine(app)


def test_a_suggestion_applied_says_so_in_its_audit_and_the_node_counts_what_people_did(tmp_path):
    """Through the routes: a batch applied whole is 'accepted' and its change set says it came from a
    suggestion at what confidence; one applied with an item left out is 'edited' (applied in part); one
    turned down is 'rejected' and isn't offered again. An unknown key is refused."""
    import requests

    from baler.single.app import App, make_server

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        loose_points(a)
        a.accounts.create_user("op@example.com", "correct-horse-9", "operator")
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        site = tagwork.progress(a)[0]["id"]
        s = make_server(a, "127.0.0.1", 0)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{s.server_address[1]}"
        try:
            def h(u):
                t = requests.post(f"{base}/auth/login", json={"email": u, "password": "correct-horse-9"}, timeout=10).json()["token"]
                return {"Authorization": f"Bearer {t}"}
            op, ad = h("op@example.com"), h("admin@example.com")
            wb = requests.get(f"{base}/tagging/workbench?site={site}", headers=op, timeout=60).json()
            offers = [b for b in wb["batches"] if b["kind"] != "ask"]
            assert offers and all(b["key"] for b in offers)
            eq = next(b for b in offers if b["kind"] == "equips")
            r = requests.post(f"{base}/tagging/apply", json={"ops": eq["ops"], "title": eq["title"], "suggestion": eq["key"]},
                              headers=op, timeout=60)
            assert r.status_code == 200, r.text
            src = tagchanges.history(a)[0]["source"]
            assert src == {"from": "suggestion", "key": eq["key"], "kind": "equips", "title": eq["title"],
                           "confidence": eq["confidence"], "offered": len(eq["ops"]), "applied": len(eq["ops"]),
                           "outcome": "accepted"}
            wb = requests.get(f"{base}/tagging/workbench?site={site}", headers=op, timeout=60).json()
            pts = [b for b in wb["batches"] if b["kind"] == "points" and len(b["ops"]) >= 2]
            part = pts[0]
            r = requests.post(f"{base}/tagging/apply", json={"ops": part["ops"][1:], "title": part["title"],
                                                            "suggestion": part["key"]}, headers=op, timeout=60)
            assert r.status_code == 200, r.text
            assert tagchanges.history(a)[0]["source"]["outcome"] == "edited"
            wb = requests.get(f"{base}/tagging/workbench?site={site}", headers=op, timeout=60).json()
            no = next(b for b in wb["batches"] if b["kind"] != "ask")
            assert requests.post(f"{base}/tagging/suggestions/reject", json={"key": no["key"]}, headers=op,
                                 timeout=10).status_code == 200
            wb = requests.get(f"{base}/tagging/workbench?site={site}", headers=op, timeout=60).json()
            assert no["key"] not in {b.get("key") for b in wb["batches"]} and wb["turned_down"] == 1
            bad = requests.post(f"{base}/tagging/apply", json={"ops": eq["ops"], "suggestion": "nope"}, headers=op, timeout=10)
            assert bad.status_code == 400 and "no such suggestion" in bad.text
            assert requests.get(f"{base}/tagging/suggestions/stats", headers=op, timeout=10).status_code == 403
            st = requests.get(f"{base}/tagging/suggestions/stats", headers=ad, timeout=10).json()["all"]
            assert (st["accepted"], st["edited"], st["rejected"]) == (1, 1, 1)
            assert st["shown"] >= 3 and st["shown"] == st["accepted"] + st["edited"] + st["rejected"] + st["open"]
        finally:
            s.shutdown()
    finally:
        a.close()
