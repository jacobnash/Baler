"""An equip's markers come only from evidence in its name or its points, never from a default for its type, and
"like" copies what the source equip has and nothing else (Dec 23: "like" from a hot-water pump marked the target
pump chilled, because every pump was typed "pump chilled water")."""
from __future__ import annotations

import pytest
from rdflib import RDF, Literal, URIRef

from baler import ingest, record_edit
from baler.single import tagbase, tagchanges, tagvocab, tagwork
from baler.store import TD

WHO = "x@example.invalid"


@pytest.mark.parametrize("etype,name,points,want", [
    ("pump", "CHWP-1", [], ["chilled", "water"]),
    ("pump", "SCHWP-2", [], ["chilled", "water"]),
    ("pump", "HWP2", [], ["hot", "water"]),
    ("pump", "CWP-1", [], ["condenser", "water"]),
    ("pump", "P-1", ["P-1 SS"], []),                        # no evidence: no medium
    ("pump", "P-3", ["HWS Temp", "Status"], ["hot", "water"]),
    ("pump", "P-4", ["CHWS T", "HWS T"], []),               # evidence both ways: nothing
    ("boiler", "B-1", [], []),
    ("boiler", "HWB-2", [], ["hot", "water"]),
    ("meter", "Main", ["kW", "kWh"], ["elec"]),
    ("meter", "M1", ["Gas Flow"], ["naturalGas"]),
    ("meter", "MTR-1", [], []),
    ("fan", "EF-3", [], ["exhaust"]),
    ("fan", "RF-1", [], ["return"]),
    ("fan", "SF-1", [], []),
    ("ahu", "AHU-1", ["CHW Valve"], []),                    # a type with no medium takes none
])
def test_what_an_equip_carries_comes_from_its_name_or_points_only(etype, name, points, want):
    assert tagvocab.equip_evidence(etype, name, points) == want


def test_a_type_alone_brings_no_medium():
    for t, ms in tagvocab.EQUIP_MARKERS.items():
        assert not set(ms.split()) & {"chilled", "hot", "water", "elec", "exhaust", "condenser", "steam"}, t
    snap = {"points": {"p1": {"name": "SS"}}}
    assert tagbase.equip_markers(snap, {"dis": "P-1", "points": ["p1"]}, "pump") == ["pump"]
    snap = {"points": {"p1": {"name": "HWS Temp"}}}
    assert tagbase.equip_markers(snap, {"dis": "P-3", "points": ["p1"]}, "pump") == ["pump", "hot", "water"]


@pytest.fixture
def pumps(tmp_path):
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    app.tag_engine = None
    record_edit.create_record(app.store, "site", "urn:site:t/main", {"dis": "Main", "tags": {"tz": "New_York"}})
    tr = []
    for eq in ("HWP1", "CHWP2", "P3"):
        n = URIRef(f"urn:point:sql/t/{eq}-SS")
        tr += [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal(f"sql/t/{eq}-SS"))]
        tr += [(n, p, o) for p, o in ingest._tag_triples("navName", "SS")]
    app.store.add_many(tr)
    ops = []
    for eq, tags in (("HWP1", {"pump": True, "hot": True, "water": True}), ("CHWP2", {"pump": True}),
                     ("P3", {"pump": True})):
        e = f"urn:equip:tag/main/{eq.lower()}"
        ops += [{"op": "equip", "id": e, "dis": eq, "site": "urn:site:t/main", "tags": tags},
                {"op": "move", "id": f"urn:point:sql/t/{eq}-SS", "equip": e}]
    tagchanges.apply(app, ops, WHO, recompute=False)
    tagchanges.apply(app, [{"op": "tags", "id": "urn:point:sql/t/HWP1-SS", "set": {"run": True, "cmd": True}}], WHO,
                     recompute=False)
    yield app
    app.close()


def _equip(app, k):
    return set(tagchanges._markers(tagchanges._rec(app, f"urn:equip:tag/main/{k}")))


def test_like_from_a_hot_water_pump_copies_hot_water_and_never_chilled(pumps):
    ops = tagwork.like(pumps, "urn:equip:tag/main/hwp1", ["urn:equip:tag/main/p3"], None)
    tagchanges.apply(pumps, ops, WHO, recompute=False)
    got = _equip(pumps, "p3")
    assert {"pump", "hot", "water"} <= got and "chilled" not in got
    assert {"run", "cmd"} <= set(tagchanges._markers(tagchanges._rec(pumps, "urn:point:sql/t/P3-SS")))


def test_like_from_a_plain_pump_adds_nothing_the_source_lacks(pumps):
    ops = tagwork.like(pumps, "urn:equip:tag/main/p3", ["urn:equip:tag/main/chwp2"], None)
    assert not [o for o in ops if o["id"] == "urn:equip:tag/main/chwp2"]  # its name says chilled; the source doesn't
    if ops:
        tagchanges.apply(pumps, ops, WHO, recompute=False)
    assert _equip(pumps, "chwp2") == {"equip", "pump"}


def test_like_never_gives_a_target_a_medium_its_own_name_contradicts(pumps):
    ops = tagwork.like(pumps, "urn:equip:tag/main/hwp1", ["urn:equip:tag/main/chwp2"], None)
    tagchanges.apply(pumps, ops, WHO, recompute=False)
    got = _equip(pumps, "chwp2")
    assert "hot" not in got  # its name says chilled: the source's hot water is not copied onto it
