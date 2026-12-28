"""Today's header (review, round 10): "N units: a fault, b healthy, c not judged, ..." has parts that always add up to N,
whatever the mix of units judged, not judged, not reporting, never reported, data-only (no fault rule checks it)
and out of service. Each test names what it holds."""

from __future__ import annotations

import random

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_findings import (
    NOW,
    RULE,
    SITE,
    D,
    H,
    _point,
    _rec,
    rules_ran,
    uri,
    write,
)

from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
# each kind of unit, and the header part it belongs to (#466: its state; how many were fully checked is apart)
KINDS = {"healthy": "healthy", "fault": "fault", "partial": "not_judged", "data_only": "not_judged",
         "no_points": "not_judged", "quiet": "not_reporting", "never": "never_reported", "oos": "out_of_service"}


def _build(tmp_path, counts: dict[str, int]):
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus")]
    points = {}
    for kind, n in counts.items():
        for i in range(n):
            e = f"alpha.{kind}{i}"
            recs.append(_rec(e, equip=True, ahu=True, siteRef="@alpha", dis=f"{kind} {i}",
                             **({"outOfService": True} if kind == "oos" else {})))
            if kind == "no_points":
                continue
            if kind == "data_only":  # only a data-health rule looks at it: no fault rule judges the unit
                recs.append(_point(f"{e}.dat", e, "alpha", "°F", "discharge", "air", "temp", "sensor"))
                points[f"{e}.dat"] = kind
                continue
            recs.append(_point(f"{e}.hv", e, "alpha", "%", "heat", "valve", "cmd"))
            points[f"{e}.hv"] = kind
            if kind == "partial":  # a second point of it stopped long ago
                recs.append(_point(f"{e}.cv", e, "alpha", "%", "heat", "valve", "cmd"))
                points[f"{e}.cv"] = "stopped"
    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES (?,?,?,?,0,?)",
                     (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"]))
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                     "('r-stale', 'Sensor not reporting', 'point', 'stale(60)', 0, 'sensor_stale')")
    rules_ran(a)
    for p, kind in points.items():
        if kind == "never":
            continue
        end = NOW - 5 * H if kind in ("quiet", "stopped") else NOW
        write(a, p, end - D, end)
        if kind == "fault":
            with a.pool.connection() as conn:
                conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                             "inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')", (uri(p), NOW - H))
    fx.sync(a, NOW)
    return a


def _check(m, counts):
    hd, units = m["health"], m["units"]
    # every count the header gives beside the total is a part of it, and they add up
    assert sum(v for k, v in hd.items() if k not in ("units", "words", "fully_checked")) == hd["units"], hd
    parts = [k for k, _w in fm.HEALTH_PARTS]
    assert hd["units"] == len(units) == sum(counts.values())
    assert sum(hd[k] for k in parts) == hd["units"]  # the parts add up to the total, always
    want = dict.fromkeys(parts, 0)
    for kind, n in counts.items():
        want[KINDS[kind]] += n
    assert {k: hd[k] for k in parts} == want, [(u["dis"], u["state"], u["words"]) for u in units]
    parts_said, full = hd["words"].split(" · ")
    said = [w.split(" ", 1) for w in parts_said.split(", ")]
    assert sum(int(n) for n, _w in said) == hd["units"]  # and so do the words
    assert [w for _n, w in said] == [w for k, w in fm.HEALTH_PARTS if want[k]]
    # apart from the parts: how many were fully checked (#466: the only thing "judged" means in a total)
    n = hd["units"]
    assert full == f"{hd['fully_checked']} of {n} unit{'s' if n != 1 else ''} fully checked", hd["words"]
    assert hd["fully_checked"] == sum(1 for u in units if u["fully_checked"]) == counts.get("healthy", 0) + \
        counts.get("fault", 0), hd


@pytest.mark.parametrize("seed", range(8))
def test_the_header_parts_add_up_to_the_unit_count_for_any_mix(tmp_path, seed):
    rnd = random.Random(seed)
    counts = {k: rnd.randint(0, 2) for k in KINDS}
    counts[rnd.choice(list(KINDS))] += 1  # never an empty site
    a = _build(tmp_path, counts)
    try:
        _check(fm.morning(a, ADMIN, SITE["alpha"], NOW, record=False), counts)
    finally:
        a.close()


def test_the_operators_33_units_say_where_the_third_one_is(tmp_path):
    # the operator saw "31 judged, 1 not judged" for 33 units: the 33rd had never sent a reading
    counts = {"healthy": 30, "fault": 1, "data_only": 1, "never": 1}
    a = _build(tmp_path, counts)
    try:
        m = fm.morning(a, ADMIN, SITE["alpha"], NOW, record=False)
        _check(m, counts)
        assert m["health"]["words"] == ("1 fault, 30 healthy, 1 not judged, 1 never reported · 31 of 33 units fully "
                                        "checked")
    finally:
        a.close()
