"""#442: a window rule (the starter templates flatline, hunting, damper_pinned, short_cycling, filter_dp, and any rule a
person writes in that form) calls a point "not judged" only where its last reading is not valid at the run's end, by
the engine's one definition (baler.single.validity, as a frame rule reads its target): a change-of-value point while
it or its equipment reports, a polled point for its own cadence. Before, a point silent for hours read as judged."""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
COV = ("s1.ahu1.oat", "s1.ahu2.oat", "s2.ahu2.oat")  # trended on change of value


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    for r in recs:
        if r["bid"] in COV:
            r["hisMode"] = "cov"
    app = App(tmp_path_factory.mktemp("w442"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    now = datetime.now(UTC)
    rnd = random.Random(442)
    rows = []
    # an hourly trend with jitter, its last reading 50 minutes ago
    rows += [(U + "s1.ahu1.dat", 55.0 + k % 3, now - timedelta(minutes=50 + 60 * k + rnd.uniform(-8, 8)), None)
             for k in range(48)]
    # every 15 minutes for two days, then silent for 10 hours
    rows += [(U + "s1.ahu1.rat", 70.0 + k % 2, now - timedelta(hours=10, minutes=15 * k), None) for k in range(192)]
    # change of value: unchanged for 6 hours
    rows += [(U + "s1.ahu1.oat", 40.0 + k, now - timedelta(hours=6 + 3 * k), None) for k in range(5)]
    # change of value: unchanged for 30 hours, its equipment reporting every 15 minutes
    rows += [(U + "s1.ahu2.oat", 41.0 + k, now - timedelta(hours=30 + 3 * k), None) for k in range(5)]
    rows += [(U + "s1.ahu2.dat", 55.0 + k % 2, now - timedelta(minutes=5 + 15 * k), None) for k in range(200)]
    # change of value: unchanged for 30 hours, nothing else of its equipment reporting
    rows += [(U + "s2.ahu2.oat", 42.0 + k, now - timedelta(hours=30 + 3 * k), None) for k in range(5)]
    # a point read over its own 24 hours, every 20 minutes up to now
    rows += [(U + "s2.ahu1.dat", 56.0 + k % 4, now - timedelta(minutes=3 + 20 * k), None) for k in range(80)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield app
    app.close()


def _judgement(app, rule_id: str) -> dict:
    with app.pool.connection() as conn:
        return {u.removeprefix(U): (j, why) for u, j, why in conn.execute(
            "SELECT point_uri, judged, reason FROM rule_judgement WHERE rule_id = ?", (rule_id,))}


def test_a_window_rule_judges_a_point_only_where_its_last_reading_is_valid(app):
    from baler.single import alarms, rule_library

    rule = {"id": "flatline", **rule_library.TEMPLATES["flatline"]}
    res = alarms.evaluate(app, rule)
    assert res["ok"], res
    alarms.record_judgement(app, rule, res)
    got = _judgement(app, "flatline")
    assert got["s1.ahu1.dat"] == (1, None)  # an hourly trend with jitter, last read 50 minutes ago
    assert got["s1.ahu1.oat"] == (1, None)  # change of value, unchanged for 6 hours
    assert got["s1.ahu2.oat"] == (1, None)  # change of value, unchanged for 30 hours, its equipment reporting
    j, why = got["s1.ahu1.rat"]  # polled every 15 minutes, silent for 10 hours: not judged, and why
    assert j == 0 and why.startswith("no reading for 2 h (site default; change it in Settings)"), why
    assert "hisMode" in why  # how to say it is trended on change of value, as a frame rule says it
    j, why = got["s2.ahu2.oat"]  # change of value, 30 hours, its equipment quiet
    assert j == 0 and why.endswith("its equipment quiet"), why
    assert got["s1.blr1.hwst"] == (0, "no readings")  # nothing stored: the rule's test says the same (rule_verdict)


def test_an_hourly_trend_with_jitter_does_not_flap(app):
    from baler import haystack_api as ha
    from baler.single import alarms

    ref = ha.uri_to_ref(U + "s1.ahu1.dat")
    now = time.time()
    for minutes in range(0, 91, 10):  # its last reading 50 to 140 minutes old: within three of its usual gaps
        assert alarms.window_quiet(app, {ref: U + "s1.ahu1.dat"}, now + minutes * 60) == {}, minutes
    late = alarms.window_quiet(app, {ref: U + "s1.ahu1.dat"}, now + 4 * 3600)  # over 4 hours: gone quiet
    assert late[ref].startswith("no reading for ") and " h (site default" in late[ref], late


def test_a_rule_reading_its_own_day_of_history_judges_a_reporting_point(app):
    from baler.single import alarms

    rule = {"id": "day", "name": "Day", "filter": "point and his and sensor and temp",
            "code": "h = his_read(list(points['id']), str(window_start - pd.Timedelta(hours=23)), "
                    "str(window_start + pd.Timedelta(hours=1)))\n"
                    "{p: bool(h[p].max() > 99) for p in h.columns}"}
    res = alarms.evaluate(app, rule)
    assert res["ok"], res
    alarms.record_judgement(app, rule, res)
    got = _judgement(app, "day")
    assert got["s2.ahu1.dat"] == (1, None) and got["s1.ahu1.rat"][0] == 0


def test_a_point_in_fault_stays_judged_however_quiet(app):
    from baler.single import alarms

    rule = {"id": "all", "name": "All", "filter": "point and his and sensor and temp",
            "code": "{p: 'on' for p in points['id']}"}
    res = alarms.evaluate(app, rule)
    assert res["ok"], res
    alarms.record_judgement(app, rule, res)
    assert _judgement(app, "all")["s1.ahu1.rat"] == (1, None)


def test_a_frame_rule_is_left_to_its_own_reading(app):
    from baler import haystack_api as ha
    from baler.single import alarms

    ref = ha.uri_to_ref(U + "s1.ahu1.rat")
    alarms.record_judgement(app, {"id": "fr", "form": "frame"}, {"ids": [ref], "not_judged": {}, "matches": {}})
    assert _judgement(app, "fr")["s1.ahu1.rat"] == (1, None)
