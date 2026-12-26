"""The starter rule library (baler.single.rule_library): every template runs
cleanly on the test buildings, and the AHU ones fire on the faults they
describe and stay quiet otherwise."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

UTC = timezone.utc


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("library"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    now = datetime.now(UTC)
    ts = [now - timedelta(minutes=55 - 5 * i) for i in range(12)]
    u = "urn:point:haystack/site/"
    # AHU1: discharge 70 against a 55 setpoint, heating and cooling both open, a hunting damper.
    # AHU2: all well.
    ahu = {r["bid"]: r for r in dataset.point_records(dataset.SMALL)}
    def ids(equip, *markers):
        return [b for b, r in ahu.items() if r["equipRef"]["val"].endswith(equip)
                and all(m in r for m in markers)]
    rows = []
    # rule-engine audit: S2 AHU-1's valves both open at the last reading only (one sample, not a fault); S2 AHU-2
    # 15° off setpoint all hour with its fan off (not judged). Supply fans on, except S2 AHU-2's.
    spike = lambda t: 50.0 if t == ts[-1] else 0.0
    cases = (("s1.ahu1", 70.0, 55.0, 60.0, 40.0, 1.0), ("s1.ahu2", 55.5, 55.0, 0.0, 30.0, 1.0),
             ("s2.ahu1", 55.0, 55.0, spike, 40.0, 1.0), ("s2.ahu2", 70.0, 55.0, 0.0, 40.0, 0.0))
    for e, dat, sp, heat, cool, fan in cases:
        for b in ids(e, "discharge", "fan", "run", "sensor"):
            rows += [(u + b, fan, t) for t in ts]
        for b in ids(e, "discharge", "temp", "sensor"):
            rows += [(u + b, dat, t) for t in ts]
        for b in ids(e, "discharge", "temp", "sp"):
            rows += [(u + b, sp, t) for t in ts]
        for b in ids(e, "heat", "valve"):
            rows += [(u + b, heat(t) if callable(heat) else heat, t) for t in ts]
        for b in ids(e, "cool", "valve"):
            rows += [(u + b, cool, t) for t in ts]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield app
    app.close()


def test_every_template_runs(app):
    from baler.single import alarms, rule_library

    for t in rule_library.library():
        res = alarms.evaluate(app, {"id": t["key"], **t})
        assert res["ok"], (t["key"], res)


def test_the_ahu_templates_find_the_faults(app):
    from baler.single import alarms, rule_library

    def fired(key):
        t = rule_library.TEMPLATES[key]
        res = alarms.evaluate(app, {"id": key, **t})
        assert res["ok"], res
        return {k.rsplit("/", 1)[-1].split(":")[-1]: v for k, v in res["matches"].items()}

    dat = fired("dat_deviation")
    assert len(dat) == 1 and next(iter(dat.values())) == "discharge air +15.0° from setpoint 55.0"
    hc = fired("heat_cool")
    assert len(hc) == 1 and next(iter(hc.values())) == "heating 60% and cooling 40% at once"
    # silent(), the pack's stale-sensor rule (round 7, L3: one definition of stale): every point read reports every
    # 5 minutes, so none is silent; one never read is not judged ("no readings"), not "no data in the last hour"
    assert fired("stale") == {}
    res = alarms.evaluate(app, {"id": "stale", **rule_library.TEMPLATES["stale"]})
    nj = res["not_judged"]
    assert nj and all("no readings" in str(v) for v in nj.values()), nj
    assert not any(k.endswith("ahu1.dat") for k in nj)  # it has data


def test_the_templates_need_the_whole_hour_and_a_running_fan(app):
    """Rule-engine audit: a template judged one reading (S2 AHU-1's valves both open at the last sample only) and
    ignored the fan (S2 AHU-2 15° off setpoint with its fan off). Neither is a fault now; S1 AHU-1 still is."""
    from baler.single import alarms, rule_library

    def fired(key):
        res = alarms.evaluate(app, {"id": key, **rule_library.TEMPLATES[key]})
        assert res["ok"], res
        return sorted(k.split("~2F")[-1].rsplit(".", 1)[0] for k in res["matches"])

    assert fired("heat_cool") == ["s1.ahu1"]
    assert fired("dat_deviation") == ["s1.ahu1"]
