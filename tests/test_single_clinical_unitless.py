"""#408, the hole the unit check left: a point that belongs to no unit (a siteRef, no equipRef) under a site that counts
as clinical (its building type a hospital, or the site carrying the clinical tag) takes its site's standing. The
energy-saving pack rules whose filters need no unit (hp_aux_heat_mild, rtu_compressor_cycling, vav_reheat_cooling), and
a custom rule written the same way, give it no finding, no advice and no cost; the same point on an ordinary site is
judged exactly as before. A point whose site can't be found (no unit and no site, or a unit that doesn't exist or has
no site) is withheld too, but only on an install where something is marked: with nothing marked nothing changes."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

oh = pytest.importorskip("openhay")

from baler import haystack_api as ha
from baler.single import alarms, clinical, faults, rule_packs
from baler.single import findings as fx
from baler.single import health_safety as hs
from baler.single import history as hist

SITES = ("hosp", "ward", "office")  # a hospital by building type, a site with the clinical tag, an ordinary one
PACK = ("hp_aux_heat_mild", "rtu_compressor_cycling", "vav_reheat_cooling")
CUSTOM = {"id": "r-custom", "name": "Aux heat on in mild weather (own copy)", "filter": "aux and heat and cmd",
          "code": "held(his.astype(float).ge(1) & site_oat().gt(40), 30)", "lookback_min": 60}


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i)}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _pt(i, site, **tags):
    return _rec(i, point=True, his=True, kind="Number", tz="Toronto", **({"siteRef": "@" + site} if site else {}),
                **tags)


def _site_points(s):
    """Points of `s` that belong to no unit: outside air, an auxiliary heat command, a compressor run status, a
    reheat valve with its zone's temperature and setpoint."""
    return [_pt(f"{s}.oat", s, outside=True, air=True, temp=True, sensor=True, unit="°F"),
            _pt(f"{s}.aux", s, aux=True, heat=True, cmd=True),
            _pt(f"{s}.comp", s, compressor=True, run=True, sensor=True),
            _pt(f"{s}.rh", s, reheat=True, valve=True, cmd=True, unit="%"),
            _pt(f"{s}.zat", s, zone=True, air=True, temp=True, sensor=True, unit="°F"),
            _pt(f"{s}.zsp", s, zone=True, air=True, temp=True, sp=True, unit="°F")]


RECS = [_rec("hosp", site=True, tz="Toronto", dis="General", primaryFunction="Hospital (General Medical & Surgical)"),
        _rec("ward", site=True, tz="Toronto", dis="Annex", clinical=True),
        _rec("office", site=True, tz="Toronto", dis="Harbour Offices"),
        *[p for s in SITES for p in _site_points(s)]]


def _uri(i):
    return f"urn:point:haystack/site/{i}"


def _short(p):
    return ha.ref_to_uri(str(p)).rsplit("/", 1)[-1]


def _write(app, pids, now):
    with app.pool.connection() as conn:
        rows = []
        for p in pids:
            kind = p.rsplit(".", 1)[-1]
            if kind == "comp":  # on two minutes, off two minutes: short cycling, up to now
                rows += [(_uri(p), float((t // 120) % 2 == 0), int(t * 1000), None)
                         for t in range(int(now - 4 * 3600) // 120 * 120, int(now), 120)]
            else:
                v = {"oat": 60.0, "aux": 1.0, "rh": 80.0, "zat": 78.0, "zsp": 70.0}[kind]
                rows += [(_uri(p), v, int(t * 1000), None) for t in range(int(now - 6 * 3600), int(now), 300)]
        hist.write_point_values(conn, rows)


def _app(tmp_path, recs):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    _write(a, [r["id"]["val"] for r in recs if r.get("point")], time.time())
    with a.pool.connection() as conn:
        for k in PACK:
            r = rule_packs.RULES[k]
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                         "pack_rule, cost_per_hour) VALUES (?,?,?,?,'warning',1,0,'frame',?,?,1.0)",
                         (f"r-{k}", r["name"], r["filter"], r["code"], r["lookback_min"], k))
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "cost_per_hour) VALUES (?,?,?,?,'warning',1,0,'frame',?,1.0)",
                     (CUSTOM["id"], CUSTOM["name"], CUSTOM["filter"], CUSTOM["code"], CUSTOM["lookback_min"]))
    return a


@pytest.fixture
def app(tmp_path):
    a = _app(tmp_path, RECS)
    yield a
    a.close()


def _rules(app):
    return {r["id"]: r for r in alarms.rules(app) if r["id"].startswith("r-")}


def _live(app, rule):
    res = alarms.evaluate(app, rule, now=datetime.now(timezone.utc))
    assert res["ok"], res
    return ({_short(p) for p in res["matches"]}, {_short(p): x["reason"] for p, x in (res.get("not_judged") or {}).items()})


def _replayed(app, rule):
    now = time.time()
    res = alarms.replay(app, rule, now - 3 * 3600, now, step_s=900)
    assert res["ok"], res
    return {_short(x[0]) for x in res["intervals"]}, {_short(p): x["reason"] for p, x in
                                                      (res.get("not_judged_points") or {}).items()}


def test_every_rule_here_is_withheld_on_clinical_units():
    """The precondition: each of the rules is one the engine withholds where a unit serves clinical rooms."""
    for k in PACK:
        assert hs.withheld(None, {**rule_packs.RULES[k], "pack_rule": k}) == hs.REASON


def test_a_point_with_no_unit_under_a_clinical_site_gets_no_energy_advice(app):
    """Live and over stored history (replay, the calculations engine's and "test over a period"'s path): the unit-less
    points of the hospital and of the site with the clinical tag are not judged by an energy-saving rule, said why;
    the office's same points are judged as before."""
    rules = _rules(app)
    assert hs.withheld(app, rules["r-custom"]) is not None  # undecided until checked: withheld there meanwhile
    found = {}
    for rid, rule in rules.items():
        for run in (_live, _replayed):
            got, nj = run(app, rule)
            for s in ("hosp", "ward"):
                assert not {p for p in got if p.startswith(s + ".")}, (rid, run.__name__, got)
            found.setdefault(rid, set()).update(p for p in got if p.startswith("office."))
            target = {"r-hp_aux_heat_mild": "aux", "r-rtu_compressor_cycling": "comp", "r-custom": "aux",
                      "r-vav_reheat_cooling": "rh"}[rid]
            for s in ("hosp", "ward"):
                if rid == "r-vav_reheat_cooling":  # never judged with no unit (no fan of its own): said why, with both
                    assert nj[f"{s}.rh"] == f"no run status; {hs.REASON}", (run.__name__, nj)
                else:
                    assert nj.get(f"{s}.{target}") == hs.withheld(app, rule), (rid, run.__name__, nj)
            if rid == "r-vav_reheat_cooling":
                assert nj["office.rh"] == "no run status", nj  # as before
    # the ordinary site is judged exactly as before: the same points, the same findings
    assert found["r-hp_aux_heat_mild"] == {"office.aux"}, found
    assert found["r-rtu_compressor_cycling"] == {"office.comp"}, found
    assert found["r-custom"] == {"office.aux"}, found


def test_a_stored_finding_on_a_unitless_point_of_a_clinical_site_is_no_advice_and_no_cost(app, monkeypatch):
    """What a unit-less point raised before its site counted as clinical (stored history): left out of the fault
    summary's costed rows (faults.summarize), of the findings list, and costs nothing, as a marked unit's are; the
    office's is listed and costed as before. Its own page says why."""
    from baler.scope import EVERYTHING

    now = time.time()
    rules = _rules(app)
    with app.pool.connection() as conn:
        for s in SITES:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                         "('r-hp_aux_heat_mild', ?, 'm', 'warning', ?, 1)", (_uri(f"{s}.aux"), now - 5 * 3600))
    rows = [("r-hp_aux_heat_mild", _uri(f"{s}.aux"), now - 5 * 3600, None, 0) for s in SITES]
    with monkeypatch.context() as m:  # raised before the sites counted as clinical: each one a finding
        m.setattr(faults, "_protected", lambda _app: set(), raising=False)
        fx.sync(app, now)
    got = faults.summarize(app, rows, now - 86400, now, rules)
    assert [_short(p) for r in got["rows"] for p in r["point_ids"]] == ["office.aux"], got["rows"]
    assert got["totals"]["energy_withheld_for_safety"] == 2, got["totals"]
    fx.sync(app, now)
    listed = fx.listing(app, EVERYTHING, None, "all", now)
    assert [_short(f["subject"]) for f in listed] == ["office.aux"], [f["subject"] for f in listed]
    assert listed[0]["withheld"] is None and "withheld" not in str(listed[0]["cost"].get("why")), listed[0]["cost"]
    gate = clinical.withheld_gate(app)
    with app.pool.connection() as conn:
        stored = {_short(r[1]): r[0] for r in conn.execute("SELECT id, subject FROM findings")}
    for s, held in (("hosp", True), ("ward", True), ("office", False)):
        f = fx.public(app, fx.load(app, stored[f"{s}.aux"]), None)
        assert bool(gate(f["rule_id"], f["subject"], f["site"])) is held, s
        assert bool(f["withheld"]) is held, (s, f["withheld"])
        if held:
            assert fx.costs(app, [f], now)[0] == {"costed": False,
                                                  "why": "withheld: its unit is marked as serving clinical rooms"}


def test_a_point_whose_site_cant_be_found_is_withheld_only_where_something_is_marked(tmp_path):
    """No unit and no site, a unit that doesn't exist, or a unit with no site and no site of its own: withheld (the
    safe side) on an install that has clinical subjects; on an install with nothing marked, judged exactly as before.
    A point with a site of its own whose unit has none takes its own site's standing (an ordinary one here)."""
    orphan = [_pt("lost.aux", None, aux=True, heat=True, cmd=True),
              _pt("gone.aux", None, aux=True, heat=True, cmd=True, equipRef="@no.such.unit"),
              _rec("nosite.unit", equip=True, dis="A unit with no site"),
              _pt("nosite.aux", None, aux=True, heat=True, cmd=True, equipRef="@nosite.unit"),
              _pt("sited.aux", "office", aux=True, heat=True, cmd=True, equipRef="@nosite.unit")]
    plain = [r for r in RECS if r["id"]["val"] != "hosp" and not r["id"]["val"].startswith(("hosp.", "ward"))]
    for recs, held in ((RECS + orphan, True), (plain + orphan, False)):
        a = _app(tmp_path / ("held" if held else "plain"), recs)
        try:
            got, nj = _live(a, _rules(a)["r-hp_aux_heat_mild"])
            assert {"office.aux", "sited.aux"} <= got, got  # a unit with no site: its point's own site stands
            for p in ("lost.aux", "gone.aux", "nosite.aux"):
                if held:
                    assert p not in got and nj.get(p) == hs.REASON, (p, got, nj)
                else:
                    assert p not in nj or nj[p] != hs.REASON, (p, nj)
        finally:
            a.close()


def test_every_way_the_engine_runs_a_rule_withholds_on_a_point_of_no_unit(app):
    """The paths test_single_clinical's discovery test finds, each run here on the unit-less points: the rules loop's
    live pass (evaluate), a replay (the calculations engine's periods, backfill, a rule's dry run), a replay of
    several in one worker (replay_many, the calculations engine's batch), "test over a period" (replay_for_test), and
    the window form's filter (_hs_window, live and replayed)."""
    rule = _rules(app)["r-hp_aux_heat_mild"]
    now = time.time()
    (many,) = alarms.replay_many(app, [(rule, now - 3 * 3600, now, 900)])
    tested = alarms.replay_for_test(app, rule, now - 3 * 3600, now, 900)
    for res in (many, tested):
        assert res["ok"], res
        assert {_short(x[0]) for x in res["intervals"]} == {"office.aux"}, res["intervals"]
    ids = {s: "@" + ha.uri_to_ref(_uri(f"{s}.aux")) for s in SITES}
    live = alarms._hs_window(app, rule, {"ok": True, "matches": {i: True for i in ids.values()}}, "matches")
    assert set(live["matches"]) == {ids["office"]} and set(live["not_judged"]) == {ids["hosp"], ids["ward"]}, live
    past = alarms._hs_window(app, rule, {"ok": True, "intervals": [[i, now - 60, now, "m"] for i in ids.values()]},
                             "intervals")
    assert [x[0] for x in past["intervals"]] == [ids["office"]], past
