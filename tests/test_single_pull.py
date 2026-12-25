"""The migration check (baler.single.pull) must notice what didn't survive."""

from datetime import datetime
from zoneinfo import ZoneInfo

import openhay as oh

from baler.single import pull


def _src():
    return [
        {"id": oh.Ref("s1"), "site": oh.MARKER, "dis": "Site"},
        {"id": oh.Ref("p1"), "point": oh.MARKER, "his": oh.MARKER, "siteRef": oh.Ref("s1"),
         "unit": "°F", "maxVal": oh.Number(90.0, "°F"), "mod": datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")),
         "installed": datetime(2025, 5, 1, 9, tzinfo=ZoneInfo("America/New_York"))},
    ]


def _target(**changes):
    site, point = pull.equip_uri("hx", "s1"), pull.point_uri("hx", "p1")
    from baler.haystack_api import uri_to_ref

    t = {
        site: {"id": oh.Ref(uri_to_ref(site)), "site": oh.MARKER, "dis": "Site", "brickClass": "x"},
        point: {"id": oh.Ref(uri_to_ref(point)), "point": oh.MARKER, "his": oh.MARKER,
                "siteRef": oh.Ref(uri_to_ref(site)), "unit": "°F", "maxVal": oh.Number(90.0, "°F"),
                "installed": datetime(2025, 5, 1, 9, tzinfo=ZoneInfo("America/New_York"))},
    }
    t[point].update(changes)
    return t


def test_a_faithful_copy_passes_and_tags_baler_adds_are_not_differences():
    r = pull.compare_records(_src(), _target(), "hx")
    assert r["missing"] == [] and r["differences"] == 0, r


def test_lost_units_timezones_refs_and_records_are_each_reported():
    r = pull.compare_records(_src(), _target(maxVal=oh.Number(90.0), siteRef=oh.Ref("elsewhere"),
                                             installed=datetime(2025, 5, 1, 13, tzinfo=ZoneInfo("UTC"))), "hx")
    kinds = set(r["by_kind"])
    assert {"maxVal: unit", "siteRef: ref", "installed: dateTime"} <= kinds, kinds
    t = _target()
    del t[pull.point_uri("hx", "p1")]
    assert pull.compare_records(_src(), t, "hx")["missing"] == ["p1"]


def test_a_tag_that_vanished_is_a_difference():
    t = _target()
    del t[pull.point_uri("hx", "p1")]["unit"]
    assert pull.compare_records(_src(), t, "hx")["by_kind"]["unit: missing"]["n"] == 1


def test_digest_sees_one_changed_value_or_timestamp():
    def d(rows):
        x = pull.Digest()
        for ms, v in rows:
            x.add(ms, v)
        return x.row()

    base = [(1000, 1.5), (2000, 2.5), (3000, None)]
    assert d(base) == d(list(base))
    assert d(base) != d([(1000, 1.5), (2000, 2.5000001), (3000, None)])
    assert d(base) != d([(1000, 1.5), (2001, 2.5), (3000, None)])
    assert d(base) != d(base[:2])
