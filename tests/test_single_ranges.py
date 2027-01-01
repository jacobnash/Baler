"""QA B5 and B7: one range resolver, in the sites' time zone, for every figure;
the named ranges defined once (as Haxall's DateSpan); the resolved dates shown;
and a future range empty, never a negative interval."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 22, 3, 44, tzinfo=timezone.utc)  # 22:44 on the 21st in New York: the days differ


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("ranges"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    a.sites = [r["id"].id for r in a.backend.read_filter("site", None)]
    yield a
    a.close()


@pytest.mark.parametrize(("rng", "first", "last"), [
    ("today", "2026-12-21", "2026-12-21"),          # the sites' day, not UTC's 22nd
    ("yesterday", "2026-12-20", "2026-12-20"),
    ("pastWeek", "2026-12-14", "2026-12-21"),       # Haxall: today - 7 days .. today
    ("pastMonth", "2026-11-21", "2026-12-21"),      # Haxall: today - 30 days .. today
    ("lastMonth", "2026-11-01", "2026-11-30"),
    ("thisMonth", "2026-12-01", "2026-12-31"),
    ("pastYear", "2025-12-21", "2026-12-21"),       # Haxall: this date a year ago
    ("2026-02", "2026-02-01", "2026-02-28"),
])
def test_each_named_range_resolves_once_in_the_sites_zone(app, rng, first, last):
    from baler.single import ranges

    r = ranges.resolve(app, rng, app.sites, now=NOW)
    assert (r["first"], r["last"], r["tz"]) == (first, last, "America/New_York")
    assert r["start"] == datetime.fromisoformat(first).replace(tzinfo=NY).timestamp()
    assert r["end"] <= NOW.timestamp()


def test_the_last_seven_days_are_the_points_own_whatever_zone_the_page_shows(monkeypatch):
    """#407 review: the Points page asks by the word. At 19:30 on Dec 23 in New York it is Dec 24 in UTC, the zone a
    page over mixed sites shows: dates counted there dropped New York's Dec 17 for an empty Dec 24."""
    from baler import haystack_api as ha

    class Evening(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 0, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(ha, "datetime", Evening)
    for tz, first, end in (("New_York", "2026-12-17", "2026-12-24"), ("UTC", "2026-12-18", "2026-12-25")):
        s = ha._resolve_range("last7Days", tz)
        assert (s.start.date().isoformat(), s.end.date().isoformat()) == (first, end), tz  # the end is exclusive


def test_pastyear_on_29_february_starts_on_the_28th():
    from baler import hisquery

    s = hisquery.resolve_span("pastYear", datetime(2028, 2, 29, 12, tzinfo=timezone.utc), "UTC")
    assert s.start.date().isoformat() == "2027-02-28"


def test_a_future_range_is_empty_and_no_fault_has_negative_hours(app):
    """QA B7: /faults?range=2027-01 gave an open fault of -239.851 h, starting after it ended."""
    from baler.single import faults, ranges

    future = f"{datetime.now(timezone.utc) + timedelta(days=40):%Y-%m}"  # a month after today's, on the real clock
    r = ranges.resolve(app, future, app.sites, now=NOW)
    assert r["start"] == r["end"] and r["partial"] is True
    point = "urn:point:haystack/site/s1.ahu1.sat"
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                     "VALUES ('r1', ?, 'Sensor not reporting', 'warning', ?, NULL)", (point, NOW.timestamp() - 3600))
    try:
        f = faults.history(app, future)
        assert f["rows"] == [] and f["totals"]["hours"] == 0
        now_ish = faults.history(app, "today")  # the open fault does count in a range that holds it
        assert now_ish["rows"] and all(x["hours"] > 0 for x in now_ish["rows"])
        assert all(b > a for x in now_ish["rows"] for a, b in x["intervals"])
    finally:
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM alarms WHERE rule_id = 'r1'")


def test_the_faults_and_energy_tiles_cover_the_same_hours(app):
    """QA B5: fault periods were resolved at UTC midnight and energy at the site's, five hours apart."""
    from baler.single import dashboards

    d = {"id": "d", "name": "Side by side", "range": "yesterday", "scope": {},
         "tiles": [{"type": "faults", "title": "f"}, {"type": "energy", "title": "e"}]}
    v = dashboards.view(app, d)
    f, e = (t["data"] for t in v["tiles"])
    assert "error" not in f and "error" not in e, (f, e)
    assert v["resolved"]["tz"] == "America/New_York"
    assert f["resolved"]["start"] == e["resolved"]["start"] == v["resolved"]["start"]
    assert f["resolved"]["end"] == e["resolved"]["end"] == v["resolved"]["end"]
    start = datetime.fromtimestamp(v["resolved"]["start"], NY)
    assert (start.hour, start.minute) == (0, 0)  # local midnight


def test_the_report_says_which_dates_the_word_meant(app):
    from baler.single import dashboards

    d = {"id": "d", "name": "Weekly", "range": "pastWeek", "scope": {}, "tiles": [{"type": "alarms", "title": "a"}]}
    v = dashboards.view(app, d)
    r = v["resolved"]
    now = ", to now: the last day in progress" if r.get("partial") else ""  # a range that runs to now says so
    want = f"pastWeek ({r['first']} to {r['last']}, America/New_York{now})"
    assert want in dashboards.render_text(v) and want in dashboards.render_html(v)
