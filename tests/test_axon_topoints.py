"""toPoints (baler/axon/lib/data.py): inferred from its documentation only
(the toPoints doc comment in hx PointFuncs.fan and the toRecList doc in
HxFuncs.fan, both AFL 3.0), not compared with Haxall.  Every expected value
here is worked out by hand from that doc and the database below."""

from __future__ import annotations

import pytest
from test_axon_runtime import ev

from baler.axon import rt
from baler.axon.lib import data
from baler.axon.values import MARKER, Ref


def _db():
    # database order: s1 sp1 e1 d1 p1 p2 e2 p3 n1 s2
    recs = [
        {"id": Ref("s1"), "site": MARKER},
        {"id": Ref("sp1"), "space": MARKER, "siteRef": Ref("s1")},
        {"id": Ref("e1"), "equip": MARKER, "siteRef": Ref("s1"), "spaceRef": Ref("sp1")},
        {"id": Ref("d1"), "device": MARKER, "equipRef": Ref("e1")},
        {"id": Ref("p1"), "dis": "P1", "point": MARKER, "siteRef": Ref("s1"), "spaceRef": Ref("sp1"),
         "equipRef": Ref("e1"), "deviceRef": Ref("d1")},
        {"id": Ref("p2"), "dis": "P2", "point": MARKER, "siteRef": Ref("s1"), "equipRef": Ref("e1")},
        {"id": Ref("e2"), "equip": MARKER, "siteRef": Ref("s1")},
        {"id": Ref("p3"), "dis": "P3", "point": MARKER, "siteRef": Ref("s1"), "equipRef": Ref("e2")},
        {"id": Ref("n1"), "dis": "note"},
        {"id": Ref("s2"), "site": MARKER},
    ]
    return data.MemoryData([rt.Dict(r) for r in recs])


def ids(g):
    assert isinstance(g, rt.Grid)
    return [r.get("id").id for r in g.rows]


# --- the documented mappings -------------------------------------------------------------------


@pytest.mark.parametrize("src, want", [
    ("readById(@p2).toPoints", ["p2"]),            # point: mapped as itself
    ("readById(@s1).toPoints", ["p1", "p2", "p3"]),  # site: points with siteRef @s1
    ("readById(@sp1).toPoints", ["p1"]),           # space: points with spaceRef @sp1
    ("readById(@e1).toPoints", ["p1", "p2"]),      # equip: points with equipRef @e1
    ("readById(@e2).toPoints", ["p3"]),
    ("readById(@d1).toPoints", ["p1"]),            # device: points with deviceRef @d1 (not the device's equipRef)
])
def test_mappings(src, want):
    assert ids(ev(src, _db())) == want


def test_point_maps_to_the_given_rec_itself():
    g = ev('{id: @zz, point, dis: "lit"}.toPoints', _db())
    assert ids(g) == ["zz"] and g.rows[0].get("dis") == "lit"


def test_grid_shape_as_readall():
    # inferred: Etc.makeDictsGrid columns (id first, the rest sorted), as readAll here
    g = ev("readById(@e1).toPoints", _db())
    assert g.col_names() == ["id", "deviceRef", "dis", "equipRef", "point", "siteRef", "spaceRef"]
    assert g.meta.is_empty()


# --- toRecList coercions ------------------------------------------------------------------------


@pytest.mark.parametrize("src, want", [
    ("toPoints(@e1)", ["p1", "p2"]),                         # Ref (read from the database)
    ("[@e1].toPoints", ["p1", "p2"]),                        # Ref[]
    ("[@p1, @e2].toPoints", ["p1", "p3"]),                   # Ref[], input order = database order
    ("readById(@e1).toPoints", ["p1", "p2"]),                # Dict
    ("[readById(@p1), readById(@p3)].toPoints", ["p1", "p3"]),  # Dict[]
    ("readAll(id == @e1).toPoints", ["p1", "p2"]),           # Grid: its rows
    ("readAll(point and equipRef == @e1).toPoints", ["p1", "p2"]),
])
def test_coercions(src, want):
    assert ids(ev(src, _db())) == want


# --- empty grid: "Return empty grid if no mapping is found" -------------------------------------


@pytest.mark.parametrize("src", [
    "null.toPoints",
    "[].toPoints",
    "readById(@s2).toPoints",          # a site with no points
    "readById(@n1).toPoints",          # a rec with none of the tags
    "[@n1, @n1].toPoints",
    "readAll(id == @nope).toPoints",   # an empty grid
])
def test_empty(src):
    g = ev(src, _db())
    assert isinstance(g, rt.Grid) and g.rows == []


# --- refusals: what the doc does not settle ----------------------------------------------------


@pytest.mark.parametrize("src, msg", [
    ("{id: @zz, point, equip}.toPoints", "more than one of point/site/space/equip/device"),
    ("readById(@e1).set(\"site\", marker()).toPoints", "more than one"),
    ("[@n1, @e1].toPoints", "none of point/site/space/equip/device alongside"),
    ("[@e1, @p1].toPoints", "same point more than once"),
    ("[@p1, @p1].toPoints", "same point more than once"),
    ("[@s1, @e1].toPoints", "same point more than once"),
    ("[@e2, @e1].toPoints", "row order across several recs"),
    ("[@p3, @p1].toPoints", "row order across several recs"),
    ("[{point}, {point}].toPoints", "one without an id Ref"),
    ("{equip}.toPoints", "equip rec without an id Ref"),
])
def test_refused(src, msg):
    with pytest.raises(rt.Unsupported, match=msg):
        ev(src, _db())


def test_refused_ref_tag_not_a_ref():
    db = data.MemoryData([rt.Dict({"id": Ref("e1"), "equip": MARKER}),
                          rt.Dict({"id": Ref("p1"), "point": MARKER, "equipRef": "e1"})])
    with pytest.raises(rt.Unsupported, match="equipRef is not a Ref"):
        ev("readById(@e1).toPoints", db)


def test_refused_navfilter_grid():
    g = rt.Grid([rt.Col("id")], [rt.Dict({"id": Ref("e1")})], rt.Dict({"navFilter": "equip"}))
    with data.use(_db()), pytest.raises(rt.Unsupported, match="navFilter"):
        data.toPoints(g)


def test_needs_a_database_for_children():
    with pytest.raises(rt.Unsupported, match="no database"):
        ev("{id: @e1, equip}.toPoints")


def test_bad_argument():
    with pytest.raises(rt.CoerceErr):
        ev("1.toPoints", _db())


# --- the corpus shapes, hand-worked ------------------------------------------------------------


def test_corpus_read_equip_to_points():
    # read(equip) is the first equip in database order, @e1.  The points whose
    # equipRef is @e1 are @p1 and @p2, in database order.
    g = ev("read(equip).toPoints", _db())
    assert ids(g) == ["p1", "p2"]
    assert [r.get("dis") for r in g.rows] == ["P1", "P2"]


def _corpus_db():
    # points carry equipRef only, so a site maps to no point and no point is reached twice
    recs = [
        {"id": Ref("s1"), "site": MARKER},
        {"id": Ref("e1"), "equip": MARKER, "siteRef": Ref("s1")},
        {"id": Ref("p1"), "point": MARKER, "equipRef": Ref("e1")},
        {"id": Ref("p2"), "point": MARKER, "equipRef": Ref("e1")},
        {"id": Ref("e2"), "equip": MARKER, "siteRef": Ref("s1")},
        {"id": Ref("p3"), "point": MARKER, "equipRef": Ref("e2")},
    ]
    return data.MemoryData([rt.Dict(r) for r in recs])


def test_corpus_readall_equip_or_site_to_points_size():
    # readAll(equip or site) = @s1, @e1, @e2.  @s1 -> no point has siteRef @s1;
    # @e1 -> @p1, @p2; @e2 -> @p3.  Concatenated: @p1 @p2 @p3, no repeats, and in
    # database order, so no refusal: size 3.
    assert ev("readAll(equip or site).toPoints.size", _corpus_db()) == rt.Number(3.0)


def test_corpus_readall_equip_or_site_refused_when_points_also_have_siteRef():
    # In _db() the points carry siteRef too: @s1 -> @p1 @p2 @p3 and @e1 -> @p1 @p2,
    # so @p1 is reached twice; whether it then counts once or twice the doc does not say.
    with pytest.raises(rt.Unsupported, match="same point more than once"):
        ev("readAll(equip or site).toPoints.size", _db())


# --- cost ---------------------------------------------------------------------------------------


def test_many_equips_read_the_database_once_per_kind():
    """Not documented behaviour, only cost: the points under many equips come from one pass over the
    database (plus one for the order check), not one pass per equip."""
    recs = [rt.Dict({"id": Ref("s1"), "site": MARKER})]
    for k in range(20):
        recs.append(rt.Dict({"id": Ref(f"e{k}"), "equip": MARKER}))
    for k in range(20):
        recs.append(rt.Dict({"id": Ref(f"p{k}"), "point": MARKER, "equipRef": Ref(f"e{k}")}))

    class Counting(data.MemoryData):
        calls = 0

        def records(self):
            Counting.calls += 1
            return super().records()

    db = Counting(recs)
    assert ids(ev("readAll(equip).toPoints", db)) == [f"p{k}" for k in range(20)]
    assert Counting.calls <= 3  # readAll, the equip index, the order check
