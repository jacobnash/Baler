"""#412: no surface shows a bounded percentage KPI's figure outside 0 to 100, found by walking the surfaces rather
than listing them (test_single_output_marks_walk's walk: every GET route the app registers with the probe's ids,
the Haystack ops, the console, and a dashboard with a tile of every type in dashboards.TILE_TYPES, its data, its
report and its email).

The probe: "Zone comfort", a % KPI whose zone Z1 computes 4,140.2 % a day (the issue's figure), saved bounded, and
saved before the bound existed (no Bounded at all: bounded all the same, #412 review of fc6ca17, H2). The figures
that must not be shown: Z1's own, and every figure a roll-up makes with it in (S1's mean, the portfolio's, their
sums over the four days), anywhere, not even inside the sentence that says why there is no figure.

A route that serves what is STORED (a point's history and current value, as hisRead and the record have them) is
not a KPI figure made by a roll-up: those are named in RAW, each with why. A new route or tile type that shows one of
the figures fails here until it applies the bound or is added to RAW with its reason."""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import test_single_kpi_rollup as R
import test_single_kpis as K
import test_single_output_marks_walk as W

from baler import haystack_api as ha
from baler.single import dashboards, kpi_rollup, kpis

Z1 = 4140.2
S1 = (Z1 + 80) / 2
WRONG = (Z1, S1, (S1 + 80) / 2, Z1 * 4, S1 * 4, (Z1 + 80) * 4, Z1 + 80)
# what serves a point's stored history and record as stored, not a KPI figure (each marked elsewhere when its calc
# is not trusted, retired or switched off: history.output_marks)
RAW = {
    "/api/read": "Haystack read: the point's record, curVal as stored",
    "/api/hisRead": "Haystack hisRead: the point's stored history",
    "/api/nav": "Haystack nav: records",
    "/ingest/history": "the point's stored history",
    "/script/run": "the console: an admin's own code over stored history",
    "/calcs/{n}/explain": "Explain: how one day's stored value was computed, input by input",
    "/tagging/point": "the tagging page's point: its record and latest stored value",
    "/api/watchSub": "Haystack watch: the point's record, curVal as stored",
    "/analysis/cycling": "an analysis of one point's stored history",
    "/analysis/oscillation": "an analysis of one point's stored history",
}


@pytest.fixture(params=["saved bounded", "saved before the bound"])
def probe(tmp_path, monkeypatch, request):
    from baler.haystack_import import import_records
    from baler.single.app import App

    monkeypatch.setattr(K._kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in K.RECS], "site")
    K.write_history(app)
    cid = (R.comfort(app, {"z1": Z1}, kpi={"rollup": "mean"}) if request.param == "saved bounded"  # saved new: bounded
           else R.comfort(app, {"z1": Z1}))  # as saved before the bound: summed, nothing said about the bound
    by = {m["target"].rsplit(":", 1)[-1].rsplit("/", 1)[-1]: m["uri"] for m in kpis.members(app, "Zone comfort")}
    yield app, {"cid": cid, "ref": ha.uri_to_ref(by["z1"]), "other": ha.uri_to_ref(by["z2"]), "rng": K.RNG,
                "filter": 'kpi and dis=="Zone comfort"', "kpi": "Zone comfort", "topic": by["z1"][len("urn:point:"):],
                "site": "s1", "site_uri": "urn:equip:haystack:site:s1",
                "at": int((K.D0 + timedelta(days=1, hours=12)).timestamp() * 1000)}
    app.close()


FNS = {"comfort_his": "def comfort_his(sites=None, equips=None, range=None):\n"
                      "    return his_read(list(read_all('kpi and dis==\"Zone comfort\"')['id']), range)\n",
       "comfort_top": "def comfort_top(sites=None, equips=None, range=None):\n"
                      "    return float(his_read(list(read_all('kpi and dis==\"Zone comfort\"')['id']), range).max().max())\n"}


def _shown(text: str) -> bool:
    return W._shows(text, set().union(*map(W._figures, WRONG)))


def _route(k: str) -> str:
    return re.sub(r"/\d+(?=/|$)", "/{n}", k.split(" ")[1].split("?")[0]) if " " in k else k


def test_no_surface_shows_a_bounded_percentage_outside_0_to_100(probe, monkeypatch):
    app, env = probe
    srv, base, h, mails = W._serve(app, monkeypatch)
    try:
        W._probe_fn(base, h)
        for name, code in FNS.items():
            assert requests.post(base + "/script/functions", headers=h, json={"name": name, "code": code}, timeout=60).status_code == 200
        env["did"] = W._dashboard(app, env["kpi"], env["filter"], tuple({"type": "function", "title": n, "fn": n} for n in FNS), env["rng"])
        seen = W._walk(app, base, h, mails, env)
        tiles = requests.get(f"{base}/dashboards/{env['did']}/data", headers=h, timeout=180).json()["tiles"]
    finally:
        srv.shutdown()
    # the walk saw the figure where it is stored, so it looked where the figure is
    assert any(W._shows(t, W._figures(Z1)) for k, t in seen if _route(k) in RAW)
    shows = sorted({k.split("?")[0] for k, t in seen if _shown(t) and _route(k) not in RAW})
    assert not shows, shows
    # each tile on its own: a tile's reason never covers for its neighbour's figure
    assert {t["type"] for t in tiles} == set(dashboards.TILE_TYPES)
    bad = [(t["type"], t.get("title")) for t in tiles if _shown(json.dumps(t["data"]))]
    assert not bad, bad
    for t in tiles:  # and every tile that reads the KPI's points says why a figure is missing
        if t["type"] in ("kpi", "chart", "table", "function"):
            assert "not trusted" in json.dumps(t["data"]).lower(), (t["type"], t.get("title"), t["data"])
    # the KPI's own surfaces were reached, and say why in words
    said = {k.split("?")[0] for k, t in seen if "Z1 on 2026-06-01 is above 100 %" in t}
    reached = {"GET /kpis", f"GET /dashboards/{env['did']}/data", f"GET /dashboards/{env['did']}/report", "email"}
    assert reached <= said, sorted(reached - said)


def test_every_kpi_tile_is_made_from_the_kpi_pages_figures_for_calc_script_and_legacy_kpis(tmp_path, monkeypatch):
    """Every KPI there is (found from kpis.every, not listed), whoever makes it (a calc, a script with no calc, a
    calc saved before the never-sum check), on a KPI tile under each stored tile setting: a site has a figure on the
    tile only where it has one on the page, a site with no figure carries the page's reason, and where the tile's
    setting isn't honoured (kpi_rollup.tile_setting) its rows and total are the page's."""
    from baler.haystack_import import import_records
    from baler.single import calcs
    from baler.single.app import App

    monkeypatch.setattr(K._kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in K.RECS], "site")
    K.write_history(app)
    R.comfort(app, kpi={"rollup": "worst", "better": "higher"})          # a calc's KPI
    R.script_points(app, "Scripted pct", "%", {"s1": 85.0, "s2": 130.0})  # a script's, one over 100
    monkeypatch.setattr(calcs, "no_sum", lambda *a, **k: None)           # a legacy calc, as saved before the check
    calcs.save(app, K.kpi_calc("Legacy", unit="°F", inputs={"e": "zone and temp"}, targets="site"), K.WHO)
    K.run(app)
    monkeypatch.undo()
    monkeypatch.setattr(K._kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)
    names = [x["kpi"] for x in kpis.every(app, K.RNG)["kpis"]]
    assert {"Zone comfort", "Scripted pct", "Legacy"} <= set(names), names
    sets = ({}, {"fold": "last", "rollup": "sum"}, {"fold": "sum", "rollup": "mean"}, {"fold": "max", "rollup": "max"})
    d = dashboards.save(app, {"name": "Every KPI", "range": K.RNG, "tiles": [
        {"type": "kpi", "name": n, **s} for n in names for s in sets]}, K.WHO)
    tiles = dashboards.view(app, d)["tiles"]
    assert len(tiles) == len(names) * len(sets)
    blank = 0
    for t in tiles:
        k, td = kpis.kpi(app, t["name"], K.RNG), t["data"]
        page = {x["site"]: x for x in k["sites"]}
        assert {r["site"] for r in td["rows"] if r["value"] is None} == {s for s, x in page.items() if x["value"] is None}
        st = kpi_rollup.tile_setting(t, {"kpi": {x: k[x] for x in ("rollup", "better", "weight")}}, k["unit"])
        if not st["use"]:
            assert ({r["site"]: r["value"] for r in td["rows"]}, td["total"]) == \
                ({s: x["value"] for s, x in page.items()}, k["portfolio"]["value"]), (t, td)
        else:
            assert td["total"] == kpis._r(kpi_rollup.fold_sites([r["value"] for r in td["rows"] if r["value"] is not None],
                                                                st["rollup"])), (t, td)
        for r in td["rows"]:
            if r["value"] is None:
                blank += 1
                assert r["data_says"] and r["data_says"] == page[r["site"]]["data_says"], (t["name"], r)
    assert blank, "the probe has no site without a figure"
    app.close()
