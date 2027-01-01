"""#413: AHU return air dry, the low-humidity rule beside the high one in the air handler pack: in fault below its
limit for 2 hours, not in fault above it, and not judged (never "no fault") with no reading."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
KEY = "ahu_humidity_low"


def _ref(v):
    return {"_kind": "ref", "val": v}


def _app(tmp_path, readings: dict[str, float | None], now: datetime):
    """One site, an air handler per entry, each with a return air humidity point read every 15 minutes for the 4
    hours to now (None: the point has no reading at all)."""
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    recs = [{"id": _ref("g"), "dis": "G", "site": dataset.M, "tz": "New_York", "geoCountry": "US"}]
    rows = []
    for e, v in readings.items():
        recs.append({"id": _ref(e), "dis": e, "equip": dataset.M, "ahu": dataset.M, "siteRef": _ref("g")})
        recs.append({"id": _ref(f"{e}.rh"), "dis": f"{e}.rh", "point": dataset.M, "his": dataset.M, "kind": "Number",
                     "tz": "New_York", "unit": "%RH", "equipRef": _ref(e), "siteRef": _ref("g"),
                     **dataset._markers("return air humidity sensor")})
        if v is not None:
            rows += [(U + f"{e}.rh", v, now - timedelta(minutes=15 * i), "%RH") for i in range(17)]
    a = App(tmp_path, graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    return a


def test_dry_return_air_is_in_fault_moist_is_not_and_no_reading_is_not_judged(tmp_path):
    from baler.single import alarms, rule_packs

    spec = rule_packs.RULES[KEY]
    assert KEY in [r["key"] for r in next(p for p in rule_packs.PACKS if p["key"] == "ahu")["rules"]]
    assert spec["filter"] == rule_packs.RULES["ahu_humidity"]["filter"]  # the same points as the high-humidity rule
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    a = _app(tmp_path, {"dry": 22.0, "ok": 45.0, "none": None}, now)
    try:
        res = alarms.evaluate(a, {"id": KEY, "form": "frame", "pack_rule": KEY, **spec}, now=now)
        assert res["ok"], res
        hit = {p.split("~2F")[-1] for p, m in res["matches"].items() if m}
        assert hit == {"dry.rh"}, res["matches"]
        judged_out = {p.split("~2F")[-1] for p in res["not_judged"]}
        assert "none.rh" in judged_out and "ok.rh" not in judged_out and "dry.rh" not in judged_out, res["not_judged"]
    finally:
        a.close()


def test_the_rule_reads_in_plain_words_and_has_advice_and_no_cost():
    from baler.single import fault_cost, findings, rule_packs

    spec = rule_packs.RULES[KEY]
    assert spec["name"] == "AHU return air dry" and "below 30%" in spec["description"]
    assert spec["severity"] == rule_packs.RULES["ahu_humidity"]["severity"]
    assert fault_cost.MODELS[KEY][0] == []  # comfort, not energy: not costed
    assert "humidifier" in findings.action_for(KEY, {"ahu": oh.MARKER})
