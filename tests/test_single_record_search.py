"""#410: the Points box finds records by the plain words in their names, in any order and case, names the site of each,
and says so when a site has no data of the kind asked for."""

from __future__ import annotations

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_site_access import _point, _rec

from baler import haystack_api as ha
from baler.single import access, edit
from baler.single import tagvocab as tv

RECS = [_rec("alpha", site=True, dis="Alpha Campus"), _rec("zulu", site=True, dis="Zulu Campus"),
        _rec("alpha.blr1", equip=True, boiler=True, siteRef="@alpha", dis="BLR1"),
        _rec("zulu.vav1", equip=True, vav=True, siteRef="@zulu", dis="Room 203 VAV"),
        _point("alpha.blr1.hwrt", "alpha.blr1", "alpha", "hot", "water", "entering", "temp", "sensor",
               dis="BLR1 Hot Water Return Temp"),
        _point("alpha.blr1.co2", "alpha.blr1", "alpha", "air", "sensor", dis="Plant CO₂"),
        _point("zulu.vav1.rp", "zulu.vav1", "zulu", "zone", "air", "pressure", "sensor", dis="RM-DP"),
        _point("zulu.vav1.fan", "zulu.vav1", "zulu", "discharge", "fan", "cmd", dis="SF-C")]


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("search") / "d", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def alpha(app):
    """The scope of a person limited to Alpha Campus."""
    sites = ("urn:equip:haystack:site:alpha",)
    return access.SiteScope(prefixes=(), sites=sites, members=access._members(app, sites))


def names(got):
    return [r["dis"] for r in got["rows"]]


@pytest.mark.parametrize("q", ["hot water", "WATER hot", "ret hot", "blr1 temp", "hot waters"])
def test_words_in_any_order_case_and_part(app, q):
    got = edit.search(app, q, ha.EVERYTHING)
    assert names(got) == ["BLR1 Hot Water Return Temp"] and got["by"] == "name" and got["none"] is None
    assert got["rows"][0]["siteRef"]["val"].endswith("alpha")


def test_equipment_rooms_and_a_subscript(app):
    assert names(edit.search(app, "room 203", ha.EVERYTHING)) == ["Room 203 VAV"]
    assert names(edit.search(app, "co2", ha.EVERYTHING)) == ["Plant CO₂"]
    assert names(edit.search(app, "campus", ha.EVERYTHING)) == ["Alpha Campus", "Zulu Campus"]


def test_a_kind_nobody_named_is_found_by_its_tags(app):
    got = edit.search(app, "room pressure", ha.EVERYTHING)
    assert (names(got), got["by"]) == (["RM-DP"], "kind")
    assert names(edit.search(app, "supply fan command", ha.EVERYTHING)) == ["SF-C"]
    assert tv.asked_kind("room 203") == tv.asked_kind("defrost") == set()  # not a kind: never a guess


def test_no_such_data_is_said_and_names_only_the_callers_site(app):
    sc = alpha(app)
    assert access.limited(sc)
    got = edit.search(app, "room pressure", sc)
    assert got["rows"] == []
    assert got["none"] == ('Nothing on Alpha Campus has "room pressure" in its name, and no point there is tagged as Zone '
                           "pressure. There is no such data here. Searched the names of 4 records (sites, equipment, "
                           "rooms and points), 2 of them points.")
    assert names(edit.search(app, "campus", sc)) == ["Alpha Campus"]
    assert edit.search(app, "203", sc)["rows"] == []
    assert "any of your 2 sites" in edit.search(app, "defrost", ha.EVERYTHING)["none"]
