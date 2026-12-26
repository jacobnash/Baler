"""#403 integration: a faults tile carries both "not_judged" keys' meanings at once. Single-node's list of the
equipment its rules could not judge keeps the name "not_judged" (released, on the demo); #403's caveat for figures
that count only what rules found ({not_judged, of, by, words}: unit_health.caveat) is "units_not_judged". Both
reach the JSON, the HTML report and the text report, and neither is read as the other."""

from __future__ import annotations

import html
import time

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_unit_health import OOM, UNITS, build, calc_ran, loop_ran
from test_single_unit_health_r2 import FAILING, _dash


def test_a_faults_tile_with_equipment_not_judged_and_the_units_caveat_says_both(tmp_path):
    from baler.single import dashboards

    a, c = build(tmp_path, now=time.time())
    try:
        now = time.time()
        calc_ran(a, c, now - 60, "*: " + OOM)
        loop_ran(a, now - 60, FAILING)
        dash = {**_dash(), "tiles": [{"type": "faults", "title": "Faults"}]}
        v = dashboards.view(a, dash)
        [t] = v["tiles"]
        d = t["data"]
        assert d["kind"] == "faults", d
        # single-node's list: the equipment no rule could judge, each with its reasons
        assert isinstance(d.get("not_judged"), list) and len(d["not_judged"]) == len(UNITS), d.get("not_judged")
        assert all(e["not_judged"] and e["equip_dis"] for e in d["not_judged"]), d["not_judged"]
        # #403's caveat: how many units in scope are not judged, in words
        cav = d.get("units_not_judged")
        assert isinstance(cav, dict) and cav["words"].startswith(f"{len(UNITS)} of {len(UNITS)} units in scope not judged"), cav
        page, txt = dashboards.render_html(v), dashboards.render_text(v)  # neither raises on the two shapes
        assert html.escape(cav["words"]) in page and f"NOT JUDGED: {cav['words']}" in txt
        for e in d["not_judged"]:
            assert html.escape(e["equip_dis"]) in page and e["equip_dis"] in txt, e
        assert any(cav["words"] in w for w in v["provisional"]), v["provisional"]
    finally:
        a.close()
