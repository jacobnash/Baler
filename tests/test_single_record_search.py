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
    assert got["none"] == ('Nothing on Alpha Campus has "room pressure" in its name, or is tagged as that (Zone '
                           "pressure). Searched 4 records (sites, equipment and points), 2 of them points.")
    assert names(edit.search(app, "campus", sc)) == ["Alpha Campus"]
    assert edit.search(app, "203", sc)["rows"] == []
    assert "any of your 2 sites" in edit.search(app, "defrost", ha.EVERYTHING)["none"]


# each tagged as a person asks for it, under a name that holds none of the words
TAGGED = {"fan status": "point fan run sensor", "static pressure": "point discharge air pressure sensor",
          "hot water supply temp": "point hot water leaving temp sensor",
          "chilled water return temp": "point chilled water entering temp sensor",
          "condenser water supply temp": "point condenser water entering temp sensor",
          "hot water pump": "equip pump hot water", "pumps": "equip pump", "supply air temp": "point discharge air temp"}


class _Backend:
    def __init__(self, recs):
        self.recs = recs

    def read_filter(self, _text, _limit):
        return self.recs

    def read_ids(self, refs, _scope):
        by = {r["id"].id: r for r in self.recs}
        return [by[x.id] for x in refs]


def _search(q, *recs):
    """edit.search over records given as {dis, tags}, without a graph."""
    from types import SimpleNamespace

    from baler.single.records import CachedRec

    made = [CachedRec({"id": oh.Ref(f"r{i}"), "dis": d, **dict.fromkeys(tags.split(), True)}) for i, (d, tags) in enumerate(recs)]
    return edit.search(SimpleNamespace(backend=_Backend(made)), q, ha.EVERYTHING)


@pytest.mark.parametrize("q", TAGGED)
def test_data_that_is_there_is_never_said_to_be_missing(q):
    got = _search(q, ("Q-1", TAGGED[q]), ("Q-2", "site"))
    assert (names(got), got["by"], got["none"]) == (["Q-1"], "kind", None)
    none = _search(q, ("Q-2", "site"))["none"]
    assert "@" not in none and "no such data" not in none and none.startswith(f'Nothing on Q-2 has "{q}" in its name, or is tagged')


def test_no_raw_token_is_ever_a_kind():
    for w in tv.LEXICON:
        for q in (w, w + " water", w + " temp"):
            assert not any(c.startswith("@") for c in tv.asked_kind(q)), q


def test_words_are_read_once_and_at_most_eight_of_them():
    from unittest import mock

    looked = []

    class Name(str):
        def __contains__(self, x):
            looked.append(x)
            return True

    real = edit._fold
    with mock.patch.object(edit, "_fold", lambda t: Name(real(t)) if str(t).startswith("Q-1") else real(t)):
        assert names(_search("a " * 100, ("Q-1", "equip"))) == ["Q-1"]
        assert looked == ["a"]
        looked.clear()
        _search(" ".join(f"w{i}" for i in range(50)), ("Q-1", "equip"))
        assert looked == [f"w{i}" for i in range(8)]
    assert tv.asked_kind("temp " * 100) == {"temp"}
    assert tv.asked_kind(" ".join(list(tv.LEXICON)[:9])) == tv.asked_kind("hwhhw" * 40) == set()


def test_the_empty_answer_says_rooms_only_when_there_are_some_and_has_words_for_no_site():
    assert "(sites, equipment and points)" in _search("defrost", ("Q", "site"))["none"]
    assert "(sites, equipment, rooms and points)" in _search("defrost", ("Q", "site"), ("R", "space"))["none"]
    assert _search("defrost")["none"].startswith('Nothing on any site you can see has "defrost" in its name.')
