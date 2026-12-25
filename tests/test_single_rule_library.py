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
    for e, dat, sp, heat, cool in (("s1.ahu1", 70.0, 55.0, 60.0, 40.0), ("s1.ahu2", 55.5, 55.0, 0.0, 30.0)):
        for b in ids(e, "discharge", "temp", "sensor"):
            rows += [(u + b, dat, t) for t in ts]
        for b in ids(e, "discharge", "temp", "sp"):
            rows += [(u + b, sp, t) for t in ts]
        for b in ids(e, "heat", "valve"):
            rows += [(u + b, heat, t) for t in ts]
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
    stale = fired("stale")
    assert stale and all(v == "no data in the last hour" for v in stale.values())
    assert not any("ahu1.dat" == k.split("~2F")[-1] for k in stale)  # it has data
