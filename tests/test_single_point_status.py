"""A point's curStatus says whether it is reporting, by the "Sensor not reporting" rule's own judgement
(integrator acceptance A9: a controller dead for six hours still read "curStatus ok", with no age)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset  # noqa: E402

UTC = timezone.utc


@pytest.fixture
def app(tmp_path, monkeypatch):
    from baler import haystack_api as ha
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    try:
        from baler.single import point_status
    except ImportError:  # before the fix: the test then fails on what the record says, not on the import
        point_status = None
    if point_status is not None:
        monkeypatch.setattr(point_status, "TTL", 0.0)  # each read sees the rule's latest alarms
    a = App(tmp_path, graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    sensors = [ha.ref_to_uri(r["id"].id) for r in a.backend.read_filter("point and sensor and temp", None)][:2]
    cmd = next(ha.ref_to_uri(r["id"].id) for r in a.backend.read_filter("point and not sensor", None))
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    rows = []
    for i in range(4 * 24):
        t = now - timedelta(hours=24) + timedelta(minutes=15 * i)
        if t <= now - timedelta(hours=6):
            rows.append((sensors[0], 70.0 + (i % 3), t, "°F"))   # the dead controller's point: quiet for 6 h
        rows += [(sensors[1], 70.0 + (i % 3), t, "°F"), (cmd, float(i % 2), t, None)]
    rows += [(sensors[1], 71.0, now, "°F"), (cmd, 1.0, now, None)]
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield a, sensors[0], sensors[1], cmd
    a.close()


def _read(app, uri):
    from baler import haystack_api as ha

    return next(r for r in app.backend.read_filter("point and his", None) if ha.ref_to_uri(r["id"].id) == uri)


def test_a_point_not_reporting_reads_stale_with_its_age_never_ok(app):
    from baler.single import alarms, rule_packs

    a, dead, alive, cmd = app
    # no reporting check yet: nothing is called healthy
    for u in (dead, alive, cmd):
        r = _read(a, u)
        assert r["curStatus"] == "unknown" and "the Sensor not reporting rule is off" in r["curErr"], r
    rule_packs.apply(a, ["sensor_stale"], backfill_days=1)
    alarms.evaluate_all(a)
    d, ok, c = _read(a, dead), _read(a, alive), _read(a, cmd)
    assert d["curStatus"] == "stale" and d["curErr"].startswith("not reporting since 20"), d
    assert d["curErr"].endswith(("EST", "EDT", "CST", "CDT", "PST", "PDT", "MST", "MDT", "UTC", "GMT", "BST")), d
    assert ok["curStatus"] == "ok" and "curErr" not in ok, ok
    assert c["curStatus"] == "unknown" and "doesn't cover this point" in c["curErr"] and "last reading" in c["curErr"], c
    # the cached record is untouched: the next read still says stale, and a reading clears it with the alarm
    assert _read(a, dead)["curStatus"] == "stale"


def test_a_filter_on_curstatus_reads_the_status_as_read_not_as_cached(app):
    from baler import haystack_api as ha
    from baler.single import alarms, rule_packs

    a, dead, alive, cmd = app
    rule_packs.apply(a, ["sensor_stale"], backfill_days=1)
    alarms.evaluate_all(a)
    uris = lambda f: {ha.ref_to_uri(r["id"].id) for r in a.backend.read_filter(f, None)}  # noqa: E731
    assert dead not in uris('point and curStatus=="ok"') and alive in uris('point and curStatus=="ok"')
    assert dead in uris('point and curStatus=="stale"') and cmd in uris('point and curStatus=="unknown"')
    assert dead in uris("point and curErr") and alive not in uris("point and curErr")


def _rule_on(app):
    from baler.single import alarms, rule_packs

    rule_packs.apply(app, ["sensor_stale"], backfill_days=1)
    alarms.evaluate_all(app)


def test_a_reporting_rule_whose_filter_names_curstatus_never_hangs_a_read(app):
    import threading

    a, dead, _alive, _cmd = app
    _rule_on(a)
    with a.pool.connection() as conn:  # an editor narrows the rule to points that report a status
        conn.execute("UPDATE rules SET filter = 'point and his and sensor and curStatus' WHERE pack_rule = 'sensor_stale'")
    done = []
    t = threading.Thread(target=lambda: done.append(len(a.backend.read_filter("point", None))), daemon=True)
    t.start()
    t.join(20)
    assert done, "a record read waited forever on the reporting check's own lock"


def test_a_site_limited_filter_on_curstatus_answers_as_the_record_reads(app):
    from baler import haystack_api as ha
    from baler.single import access

    a, dead, alive, _cmd = app
    _rule_on(a)
    rec = a.backend.read_ids([oh.Ref(ha.uri_to_ref(dead))])[0]
    assert rec["curStatus"] == "stale"
    site = ha.ref_to_uri(rec["siteRef"].id)
    sc = access.SiteScope(prefixes=(), sites=(site,), members=access._members(a, (site,)))

    def ids(f):
        return {ha.ref_to_uri(r["id"].id): r for r in a.backend.read_filter(f, None, sc)}

    ok, stale, every = ids('point and curStatus=="ok"'), ids('point and curStatus=="stale"'), ids("point and his")
    assert dead not in ok and dead in stale, (dead in ok, dead in stale)
    assert every[dead]["curStatus"] == "stale"  # a plain read shows the same status as the record by id
    assert all(sc.allows(u) for u in (*ok, *stale, *every))  # and only what the caller may see
    assert len(every) < len(a.backend.read_filter("point and his", None))  # the scope did limit it
    with pytest.raises(ha.OpError, match="-> path"):
        a.backend.read_filter('point and equipRef->siteRef and curStatus=="ok"', None, sc)


def test_every_enabled_copy_of_the_reporting_rule_counts(app):
    from baler.single import point_status

    a, dead, alive, _cmd = app
    _rule_on(a)
    with a.pool.connection() as conn:  # a second, narrower copy that covers nothing, listed first
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, enabled) "
                     "VALUES ('0-narrow', 'Sensor not reporting (narrow)', 'point and nothingHasThis', 'stale(60)', 0, "
                     "?, 1)", (point_status.RULE,))
    assert _read(a, alive)["curStatus"] == "ok"
    assert _read(a, dead)["curStatus"] == "stale"


def test_a_point_the_rule_could_not_judge_reads_unknown_with_why_never_ok(app):
    """#404 review r2 H2: a point whose chunk or worker failed is "not judged" in rule_judgement; its curStatus
    is not "ok" (judged, and reporting) but "unknown", saying why."""
    from baler.single import alarms

    a, _dead, alive, _cmd = app
    _rule_on(a)
    assert _read(a, alive)["curStatus"] == "ok"
    with a.pool.connection() as conn:
        rid = conn.execute("SELECT id FROM rules WHERE pack_rule = 'sensor_stale'").fetchone()[0]
    from baler import haystack_api as ha

    alarms.record_judgement(a, {"id": rid}, {"ids": [ha.uri_to_ref(alive)], "not_judged": {ha.uri_to_ref(alive): {
        "reason": "could not be judged: ValueError: bad reading", "share": 1.0, "now": True}}})
    r = _read(a, alive)
    assert r["curStatus"] == "unknown" and "bad reading" in r["curErr"], r
