"""A computed output's identity (Baler#322): two sources hold a site `hq` with an equip `ahu-3`, the same ids
and names in each. Every computed value (a calc's output, a KPI, a script's snapshot) is one per record, with
its own history, and every read finds the right one; an install that already holds outputs keeps them."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler import haystack_api as ha
from baler.single import calc_engine, calc_explain, calcs, kpis, script
from baler.single import history as hist

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
WHO = "admin@example.com"
SOURCES = ("east", "west")
DAT = {"east": 60.0, "west": 70.0}  # each source's discharge temp; the setpoint is 55 in both
KWH = {"east": 2.0, "west": 5.0}    # kWh each hour


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        if v is True:
            out[k] = {"_kind": "marker"}
        elif isinstance(v, str) and v.startswith("@"):
            out[k] = {"_kind": "ref", "val": v[1:]}
        else:
            out[k] = v
    return out


def _point(i, equip, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@hq", tz="UTC",
                **dict.fromkeys(markers, True))


RECS = [  # the same in both sources, ids and names
    _rec("hq", site=True, tz="UTC"),
    _rec("ahu-3", equip=True, ahu=True, siteRef="@hq"),
    _point("ahu-3.dat", "ahu-3", "°F", "discharge", "air", "temp", "sensor"),
    _point("ahu-3.sp", "ahu-3", "°F", "discharge", "air", "temp", "sp"),
    _rec("m", equip=True, meter=True, elec=True, siteRef="@hq"),
    _point("kwh", "m", "kWh", "elec", "energy"),
]
SPREAD = {"name": "Spread", "targets": "ahu and equip", "precision": 2, "expr": "dat - sp",
          "inputs": {"dat": {"filter": "discharge and air and temp and sensor"},
                     "sp": {"filter": "discharge and air and temp and sp"}}}


def equip(src, i="ahu-3"):
    return f"urn:equip:haystack:{src}:{i}"


def point(src, i):
    return f"urn:point:haystack/{src}/{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    for src in SOURCES:
        import_records(a.store, [oh.from_hayson(r) for r in RECS], src)
    rows = []
    for src in SOURCES:
        rows += [(point(src, "ahu-3.dat"), DAT[src], T0 + i * M, "°F") for i in range(10)]
        rows += [(point(src, "ahu-3.sp"), 55.0, T0 + i * M, "°F") for i in range(10)]
        rows += [(point(src, "kwh"), KWH[src], datetime(2026, 6, 1, tzinfo=timezone.utc) + timedelta(hours=h), "kWh")
                 for h in range(49)]
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield a
    a.close()


def stored(app, point_uri):
    with app.pool.connection() as conn:
        _ts, vals = hist.read_arrays(conn, point_uri)
    return [float(v) for v in vals]


def tick(app, minutes=30):
    return calc_engine.tick(app, (T0 + minutes * M).timestamp() * 1000)


def owners(app, uri):
    from baler import sparql_terms as sq
    from baler.single.tagchanges import _IS_POINT_OF

    return sorted(r["o"]["value"] for r in app.store.select(f"SELECT ?o WHERE {{ {sq.iri(uri)} {sq.iri(_IS_POINT_OF)} ?o }}"))


# ------------------------------------------------------------------ the calc engine

def test_one_calc_on_two_same_named_equips_keeps_two_outputs_with_their_own_history(app):
    cid = calcs.save(app, SPREAD, WHO)["id"]
    tick(app)
    outs = {src: calcs.output_uri(cid, equip(src)) for src in SOURCES}
    assert outs["east"] != outs["west"]
    assert set(stored(app, outs["east"])) == {5.0} and set(stored(app, outs["west"])) == {15.0}
    for src in SOURCES:  # each output's record hangs off its own equip, and only it
        assert owners(app, outs[src]) == [equip(src)]
        [p] = app.backend.read_filter(f"computed and equipRef==@{ha.uri_to_ref(equip(src))}", None)
        assert ha.ref_to_uri(p["id"].id) == outs[src]
    with app.pool.connection() as conn:  # and its own span: what is stored, per target
        assert {r[0] for r in conn.execute("SELECT target FROM calc_spans WHERE calc_id = ?", (cid,))} == {
            equip("east"), equip("west")}
    # a late reading on one equip recomputes that one only
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(point("east", "ahu-3.dat"), 61.0, T0 + 2 * M, "°F")])
    tick(app, 31)
    assert 6.0 in stored(app, outs["east"]) and set(stored(app, outs["west"])) == {15.0}


def test_a_chained_calc_reads_the_output_of_its_own_target(app):
    cid = calcs.save(app, SPREAD, WHO)["id"]
    twice = calcs.save(app, {"name": "Twice", "targets": "ahu and equip", "inputs": {"s": f"calc:{cid}"},
                             "expr": "s * 2", "precision": 2}, WHO)["id"]
    tick(app), tick(app, 31)
    assert set(stored(app, calcs.output_uri(twice, equip("east")))) == {10.0}
    assert set(stored(app, calcs.output_uri(twice, equip("west")))) == {30.0}


def test_a_target_named_by_the_last_part_of_its_id_is_refused_when_two_share_it(app):
    cid = calcs.save(app, SPREAD, WHO)["id"]
    c = calcs.get(app, cid)
    assert calcs.to_target_uri(app, c, cid, "ahu-3") is None  # never the first match
    assert calcs.to_target_uri(app, c, cid, equip("west")) == equip("west")
    assert calcs.to_target_uri(app, c, cid, calcs.output_uri(cid, equip("west"))) == equip("west")
    with pytest.raises(calcs.CalcError, match="names 2 targets"):
        calc_explain.explain(app, cid, "ahu-3", int(T0.timestamp() * 1000))


def test_a_site_and_an_equip_with_one_key_never_share_an_output(app):
    """Hand-made records urn:equip:plant and urn:site:plant: a calc's output is named by the target's id past its
    kind, so a calc over both has one output for the two. The one that already holds values keeps them; the other
    is left out with the reason. Neither computed yet: both are left out, in a preview as after the save."""
    from baler import record_edit

    d = {"name": "One", "targets": "plant", "inputs": {"x": "@" + ha.uri_to_ref(point("east", "ahu-3.dat"))},
         "expr": "x", "precision": 2}
    record_edit.create_record(app.store, "equip", "urn:equip:plant", {"dis": "Plant", "tags": {"plant": True}})
    cid = calcs.save(app, d, WHO)["id"]
    tick(app)
    d = calcs.get(app, cid)["definition"]
    out = calcs.output_uri(cid, "urn:equip:plant")
    had = stored(app, out)
    assert had and set(had) == {60.0}
    record_edit.create_record(app.store, "site", "urn:site:plant", {"dis": "Plant", "tags": {"plant": True, "tz": "UTC"}})
    assert calcs.output_uri(cid, "urn:site:plant") == out  # the one name
    bound = {r["target"]: r["problems"] for r in calcs.bind(app, d, cid)["bound"]}
    assert bound["urn:equip:plant"] == []  # it holds the output's history: it keeps it
    assert "shares its output" in " ".join(bound["urn:site:plant"])
    tick(app, 31)
    assert stored(app, out) == had and owners(app, out) == ["urn:equip:plant"]
    with app.pool.connection() as conn:
        assert [r[0] for r in conn.execute("SELECT DISTINCT target FROM calc_spans WHERE calc_id = ?", (cid,))] == [
            "urn:equip:plant"]
    # (both already computed into it, as an install before this check: test_single_calc_identity_legacy.py)
    # a preview says what a save would do: with neither computed yet, both are left out, before and after
    two = {**d, "name": "Two", "inputs": {"x": "@" + ha.uri_to_ref(point("east", "ahu-3.dat"))}}
    preview = calcs.bind(app, calcs.parse(two))
    assert preview["fits"] == 0 and all("shares its output" in " ".join(r["problems"]) for r in preview["bound"]), preview
    new = calcs.save(app, {**d, "name": "Two", "inputs": {"x": "@" + ha.uri_to_ref(point("east", "ahu-3.dat"))}}, WHO)["id"]  # neither computed yet: both refused, nothing written
    assert all("shares its output" in " ".join(r["problems"]) for r in calcs.bind(app, d, new)["bound"])
    tick(app, 32)
    assert stored(app, calcs.output_uri(new, "urn:site:plant")) == []
    # and a calc none of whose targets fits doesn't read "ok": it says it is not computing, and why
    st = calcs.get(app, new)["status"]
    assert st["state"] == "failing" and st["says"].startswith("not computing: none of its 2 targets fits (shares its output"), st
    assert calcs.get(app, cid)["status"]["state"] == "ok"  # the first calc still computes its equip


# ------------------------------------------------------------------ KPIs

KPI = {"name": "Daily kWh", "shape": "kpi", "targets": "site", "inputs": {"e": "elec and energy"}, "expr": "e",
       "fold": "sum", "unit": "kWh", "kpi": {"rollup": "sum", "better": "lower"}}
NOW = datetime(2026, 6, 3, 0, 30, tzinfo=timezone.utc)


def _by_site(k):
    return {r["site"]: r["value"] for r in k["sites"]}


def site(src):
    return ha.uri_to_ref(equip(src, "hq"))


def test_a_kpi_over_two_same_named_sites_is_a_figure_per_site(app):
    cid = calcs.save(app, KPI, WHO)["id"]
    calc_engine.tick(app, NOW.timestamp() * 1000)
    assert stored(app, calcs.output_uri(cid, equip("east", "hq"))) == [48.0, 48.0]
    assert stored(app, calcs.output_uri(cid, equip("west", "hq"))) == [120.0, 120.0]
    k = kpis.kpi(app, "Daily kWh", "2026-06-01..2026-06-02", now=NOW)
    assert _by_site(k) == {site("east"): 96.0, site("west"): 240.0}
    assert k["portfolio"]["value"] == 336.0
    one = kpis.kpi(app, "Daily kWh", "2026-06-01..2026-06-02", sites=[site("west")], now=NOW)
    assert _by_site(one) == {site("west"): 240.0}
    with pytest.raises(kpis.KpiError, match="names 2 sites"):  # "hq" is two sites: refused, not the first
        kpis.kpi(app, "Daily kWh", "2026-06-01..2026-06-02", sites=["hq"], now=NOW)


def test_a_pulled_kpi_point_never_takes_a_local_calcs_definition(app):
    """A point pulled from another server keeps its tags, calcId among them: that id is the other server's.
    Here it is a KPI point with no calc (summed), not a member governed by this install's calc of that number."""
    from baler.haystack_import import import_records

    cid = calcs.save(app, {**KPI, "name": "Peak", "kpi": {"rollup": "worst", "better": "lower"}}, WHO)["id"]
    import_records(app.store, [oh.from_hayson(_rec("k", point=True, his=True, kpi=True, kind="Number", unit="kWh",
                                                    siteRef="@hq", calcId=cid, tz="UTC") | {"dis": "Remote KPI"})], "east")
    [m] = kpis.members(app, "Remote KPI")
    assert m["calc"] is None and m["def"]["kpi"]["rollup"] == "sum"


# ------------------------------------------------------------------ the console: derive, derive_once, kpi

SERIES = "pd.Series([{v}], index=pd.to_datetime(['2026-06-01T12:00Z']))"


def run(app, code):
    res = app.console.run("import pandas as pd\n" + code, None)
    assert res["ok"], res
    return res


def derived(app, name):
    return {owners(app, ha.ref_to_uri(p["id"].id))[0]: ha.ref_to_uri(p["id"].id)
            for p in app.backend.read_filter("derived and point and dis==" + json.dumps(name), None)}


def test_a_derive_with_an_expression_is_a_calc_and_an_output_per_equip(app):
    run(app, "for _, e in read_all('ahu and equip').iterrows():\n"
             "    derive('Spread', 'dat - sp', equip=e, precision=2, inputs={'dat': 'discharge and air and temp and sensor',"
             " 'sp': 'discharge and air and temp and sp'})")
    cs = {c["definition"]["targets"]: c["id"] for c in calcs.all_calcs(app)}
    assert len(cs) == 2
    for src, want in (("east", 5.0), ("west", 15.0)):
        cid = cs[f"id==@{ha.uri_to_ref(equip(src))}"]
        assert set(stored(app, calcs.output_uri(cid, equip(src)))) == {want}


def test_a_snapshot_of_one_name_is_a_point_per_equip_with_its_own_history(app):
    run(app, "for i, (_, e) in enumerate(read_all('ahu and equip').sort_values('id').iterrows()):\n"
             f"    derive_once('Snap', {SERIES.format(v='1.0 + i')}, equip=e)")
    got = derived(app, "Snap")
    assert set(got) == {equip("east"), equip("west")}, got
    assert stored(app, got[equip("east")]) == [1.0] and stored(app, got[equip("west")]) == [2.0]
    run(app, "for i, (_, e) in enumerate(read_all('ahu and equip').sort_values('id').iterrows()):\n"
             f"    derive_once('Snap', {SERIES.format(v='7.0 + i')}, equip=e)")
    assert derived(app, "Snap") == got  # said again: the same two points
    assert stored(app, got[equip("east")]) == [7.0] and stored(app, got[equip("west")]) == [8.0]


def test_a_snapshot_kpi_of_one_name_is_a_point_per_same_named_site(app):
    run(app, "for i, (_, s) in enumerate(read_all('site').sort_values('id').iterrows()):\n"
             f"    kpi('Use', {SERIES.format(v='10.0 * (i + 1)').replace('T12:00Z', 'T00:00Z')}, site=s, unit='kWh')")
    got = derived(app, "Use")
    assert set(got) == {equip("east", "hq"), equip("west", "hq")}, got
    assert stored(app, got[equip("east", "hq")]) == [10.0] and stored(app, got[equip("west", "hq")]) == [20.0]
    k = kpis.kpi(app, "Use", "2026-06-01..2026-06-01", now=NOW)
    assert _by_site(k) == {site("east"): 10.0, site("west"): 20.0}


def test_names_that_differ_only_in_punctuation_are_two_points(app):
    run(app, "e = read_all('ahu and equip').sort_values('id').iloc[0]\n"
             f"derive_once('Fan A/B', {SERIES.format(v='1.0')}, equip=e)\n"
             f"derive_once('Fan A-B', {SERIES.format(v='2.0')}, equip=e)\n"
             f"derive_once('Plain', {SERIES.format(v='3.0')})\n"
             f"derive_once('plain', {SERIES.format(v='4.0')})\n"
             f"derive_once('Plain', {SERIES.format(v='5.0')})")
    assert stored(app, derived(app, "Fan A/B")[equip("east")]) == [1.0]
    assert stored(app, derived(app, "Fan A-B")[equip("east")]) == [2.0]
    plain = {str(p["dis"]): stored(app, ha.ref_to_uri(p["id"].id))
             for p in app.backend.read_filter("derived and point and not equipRef and not siteRef", None)}
    assert plain == {"Plain": [5.0], "plain": [4.0]}  # with no owner: one point a name, as before


# ------------------------------------------------------------------ an install that already has outputs

def _old(app, topic, name, owner_uris, value, **tags):
    """A snapshot point as the server before this fix wrote it."""
    from rdflib import URIRef

    from baler.ingest import ingest_tags, link_point_to_equip

    uri = ingest_tags(app.store, topic, {"dis": name, "point": True, "his": True, "derived": True, "kind": "Number",
                                         "tz": "UTC", "snapshot": True, **tags})
    for o in owner_uris:
        link_point_to_equip(app.store, uri, URIRef(o))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(str(uri), value, T0 - timedelta(days=1), None)])
    return str(uri)


def _derive_point(app, name, **kw):
    return ha.ref_to_uri(script.Console._call(SimpleNamespace(app=app), {"op": "derive_point", "name": name, **kw}, None))


def test_an_old_snapshot_keeps_its_point_and_history_and_the_other_equip_gets_its_own(app):
    old = _old(app, "derived/snap", "Snap", [equip("east")], 9.0)
    kold = _old(app, "derived/hq/use", "Use", [equip("east", "hq")], 9.0, kpi=True)
    assert _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("east"))) == old
    assert _derive_point(app, "Use", site=ha.uri_to_ref(equip("east", "hq")), tags={"kpi": True}) == kold
    west = _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("west")))
    kwest = _derive_point(app, "Use", site=ha.uri_to_ref(equip("west", "hq")), tags={"kpi": True})
    assert west != old and kwest != kold
    assert owners(app, old) == [equip("east")] and owners(app, kold) == [equip("east", "hq")]  # not taken over
    assert stored(app, old) == [9.0] and stored(app, kold) == [9.0] and stored(app, west) == []
    assert _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("west"))) == west  # and again: the same
    assert not any(u.get("shared_by") for u in calcs.untracked(app))


def test_a_snapshot_two_owners_already_share_is_flagged_and_written_by_neither(app):
    """Before the fix both equips wrote derived/snap: one history, not separable. It stays as it is, listed as
    shared; each equip's next snapshot goes to a point of its own."""
    old = _old(app, "derived/snap", "Snap", [equip("east"), equip("west")], 9.0)
    east = _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("east")))
    west = _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("west")))
    assert len({old, east, west}) == 3
    assert stored(app, old) == [9.0] and owners(app, old) == [equip("east"), equip("west")]
    flagged = {u["id"]: u["shared_by"] for u in calcs.untracked(app) if u.get("shared_by")}
    assert flagged == {ha.uri_to_ref(old): sorted(ha.uri_to_ref(equip(s)) for s in SOURCES)}
    assert _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("east"))) == east  # idempotent


# ------------------------------------------------------------------ renaming and re-tagging

def _names(app, uri):
    from baler import sparql_terms as sq

    return sorted(r["o"]["value"] for r in app.store.select(
        f"SELECT ?o WHERE {{ {sq.iri(uri)} <urn:baler:haystack#dis> ?o }}"))


def test_a_renamed_or_retagged_equip_keeps_its_one_output_and_history(app):
    """An output is named by its calc and its target's id, never by a name: renaming the equip, or tagging it
    out of the calc's targets and back in, neither forks the output nor loses what it holds; the other equip's
    is untouched throughout."""
    from baler import record_edit

    cid = calcs.save(app, SPREAD, WHO)["id"]
    tick(app)
    east, west = (calcs.output_uri(cid, equip(s)) for s in SOURCES)
    had = stored(app, east)
    record_edit.apply_edit(app.store, equip("east"), {"dis": "RTU-9"})
    tick(app, 31)
    assert [r["output"] for r in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]] == [east, west]
    assert stored(app, east) == had and owners(app, east) == [equip("east")]
    record_edit.apply_edit(app.store, equip("east"), {"remove": ["ahu"]})  # no longer a target
    tick(app, 32)
    assert stored(app, east) == had and set(stored(app, west)) == {15.0}
    record_edit.apply_edit(app.store, equip("east"), {"set": {"ahu": True}})  # and one again: the same point
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(point("east", "ahu-3.dat"), 62.0, T0 + 10 * M, "°F")])
    tick(app, 33)
    assert stored(app, east)[:len(had)] == had and stored(app, east)[-1] == 7.0
    assert len(app.backend.read_filter("computed and point", None)) == 2


RNG = "2026-05-31..2026-06-02"


def _write(app, uri, value, day=1):
    """A day's figure, as a KPI has them: at the day's start."""
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri, value, datetime(2026, 6, day, tzinfo=timezone.utc), None)])


def _tile(app, name="Use"):
    """A KPI tile over RNG: (its data, the report's text, the report's page)."""
    from baler.single import dashboards

    d = dashboards.save(app, {"name": "D " + name, "tiles": [{"type": "kpi", "name": name, "fold": "sum",
                                                             "rollup": "sum"}]}, WHO)
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    return v["tiles"][0]["data"], dashboards.render_text(v), dashboards.render_html(v)


def test_an_ingested_point_is_never_called_computed_by_the_start_of_its_name(app):
    """urn:point:calciner/temp starts like a calc's output and is not one: with two owners it is a point two records
    share, not a mixed computed history."""
    from rdflib import URIRef

    from baler.ingest import ingest_tags, link_point_to_equip

    uri = ingest_tags(app.store, "calciner/temp", {"dis": "Calciner temp", "point": True, "his": True, "kind": "Number"})
    for s in SOURCES:
        link_point_to_equip(app.store, uri, URIRef(equip(s)))
    assert str(uri) == "urn:point:calciner/temp" and not ha.is_computed(uri) and calcs.calc_of(str(uri)) is None
    assert ha.is_computed("urn:point:calc/7/x") and ha.is_computed("urn:point:calc~2F7~2Fx") and ha.is_computed("urn:point:derived/x")
    assert not ha.is_computed("urn:point:calc/x/y") and not ha.is_computed("urn:point:derivedly/x")
    assert calcs.shared(app) == {}
    assert "sharedBy" not in app.backend.read_filter(f"id==@{ha.uri_to_ref(str(uri))}", 1)[0]


# ------------------------------------------------------------------ after a rename: never the first of a name

def test_two_snapshots_of_one_name_for_one_owner_are_refused_never_the_first_taken(app):
    """A snapshot's point is found by its name and owner. Renamed away, the owner's next snapshot of the name is a
    new point; renamed back, the owner has two of one name: which one is meant can't be told, so it is refused."""
    from baler import record_edit

    e = ha.uri_to_ref(equip("east"))
    a = _derive_point(app, "Snap", equip=e)
    _write(app, a, 1.0)
    record_edit.apply_edit(app.store, a, {"dis": "Snap before"})
    assert _names(app, a) == ["Snap before"]
    b = _derive_point(app, "Snap", equip=e)
    assert b != a and _derive_point(app, "Snap before", equip=e) == a  # each found by its own name
    _write(app, b, 2.0)
    record_edit.apply_edit(app.store, a, {"dis": "Snap"})
    with pytest.raises(ValueError, match="2 points named 'Snap'") as said:
        _derive_point(app, "Snap", equip=e)
    assert all("@" + ha.uri_to_ref(u) in str(said.value) for u in (a, b)), said.value  # which two
    res = app.console.run("import pandas as pd\ne = read_all('ahu and equip').sort_values('id').iloc[0]\n\n"
                          f"derive_once('Snap', {SERIES.format(v='3.0')}, equip=e)", None)
    assert not res["ok"] and "line 4: " in res["error"] and ha.uri_to_ref(b) in res["error"], res  # and which line
    assert stored(app, a) == [1.0] and stored(app, b) == [2.0]  # neither written into
    assert _derive_point(app, "Snap", equip=ha.uri_to_ref(equip("west"))) not in (a, b)  # the other equip: its own


def test_a_renamed_kpi_calc_takes_its_outputs_with_it_and_the_old_name_is_free(app):
    """A calc's outputs are its KPI's members by the calc, not by the name their records still carry: renamed (its
    points keep the old name until it next computes; a switched-off calc's for good), they are the new KPI's at
    once, and another calc that takes the old name doesn't get them added to its own."""
    cid = calcs.save(app, KPI, WHO)["id"]
    calc_engine.tick(app, NOW.timestamp() * 1000)
    mine = sorted(calcs.output_uri(cid, equip(s, "hq")) for s in SOURCES)
    with app.pool.connection() as conn:  # renamed, as a save does it, with nothing computed since
        d = {**calcs.get(app, cid)["definition"], "name": "Energy a day"}
        conn.execute("UPDATE calcs SET name = ? WHERE id = ?", ("Energy a day", cid))
        conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ?", (json.dumps(d), cid))
    app.__dict__.pop("_outputs_state", None)
    assert {str(r["dis"]) for r in app.backend.read_filter("kpi and point", None)} == {"Daily kWh"}  # not yet retagged
    assert kpis.names(app) == ["Energy a day"], kpis.names(app)
    assert sorted(m["uri"] for m in kpis.members(app, "Energy a day")) == mine
    k = kpis.kpi(app, "Energy a day", "2026-06-01..2026-06-02", now=NOW)
    assert k["portfolio"]["value"] == 336.0
    other = calcs.save(app, {**KPI, "targets": "id==@" + site("east")}, WHO)["id"]  # the old name, taken by another
    calc_engine.tick(app, NOW.timestamp() * 1000, only=other)
    assert [m["calc"] for m in kpis.members(app, "Daily kWh")] == [other]
    assert kpis.kpi(app, "Daily kWh", "2026-06-01..2026-06-02", now=NOW)["portfolio"]["value"] == 96.0  # not 432
    t, _text, _page = _tile(app, "Daily kWh")
    assert t["total"] == 96.0, t


def test_a_site_left_out_never_takes_a_same_named_sites_place_in_the_tile(app):
    """Three sites called HQ: one has the KPI, one lost it with a deleted calc, one never had it. The tile names
    both that have no figure, each on its own: the one left out is not found by its name among the others."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in RECS], "north")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(point("north", "kwh"), 1.0, datetime(2026, 6, 1, tzinfo=timezone.utc)
                                        + timedelta(hours=h), "kWh") for h in range(49)])
    gone = calcs.save(app, {**KPI, "targets": "id==@" + site("east")}, WHO)["id"]
    calcs.save(app, {**KPI, "targets": "id==@" + ha.uri_to_ref(equip("north", "hq"))}, WHO)
    calc_engine.tick(app, NOW.timestamp() * 1000)
    calcs.delete(app, gone, WHO, force=True, reason="no longer wanted")
    t, _text, _page = _tile(app, "Daily kWh")
    assert t["total"] == 48.0 and len(t["rows"]) == 1, t
    assert len(t["no_figure"]) == 2 and t["no_figure"].count("HQ") == 1, t["no_figure"]
    assert sum("calc deleted" in x for x in t["no_figure"]) == 1, t["no_figure"]


def test_a_kpi_tile_names_each_site_left_out_once_and_never_hides_a_same_named_site(app):
    """Review of #414, L3: a site with two shared points of one KPI was taken off the tile program's "no figure"
    twice, which with three sites called HQ hid the one that has no such KPI at all; and was said twice."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in RECS], "north")  # a third HQ, with no Use
    for v in (1.0, 2.0):  # two points of Use, each written by both sites before the fix
        _old(app, f"derived/hq/use-{int(v)}", "Use", [equip("east", "hq"), equip("west", "hq")], v, kpi=True)
    assert len(calcs.shared(app)) == 2
    t, _text, _page = _tile(app, "Use")
    left = [x for x in t["no_figure"] if x.startswith("HQ (")]
    assert t["no_figure"].count("HQ") == 1, t["no_figure"]  # the north site, with no such KPI, still said
    assert len(left) == 2 and all(calcs.SHARED in x for x in left), t["no_figure"]  # east and west, once each


def test_a_snapshot_renamed_by_adding_a_name_is_not_called_mixed(app):
    """Two names on a snapshot's record are two writers only where both spell its id as the server before #414 made
    it: a record renamed by a write that added the new name beside the old (as the demo's retired KPI job's points
    are: "Daily energy" and "Daily energy (Daily KPIs job, retired)") is one writer's."""
    from baler.ingest import ingest_tags

    old = _old(app, "derived/hq/daily-energy", "Daily energy", [equip("east", "hq")], 5.0, kpi=True)
    ingest_tags(app.store, "derived/hq/daily-energy", {"dis": "Daily energy (Daily KPIs job, retired)"})
    two = _old(app, "derived/hq/gas-a-b", "Gas A/B", [equip("east", "hq")], 1.0, kpi=True)
    ingest_tags(app.store, "derived/hq/gas-a-b", {"dis": "Gas A-B"})
    assert calcs.shared(app) == {}, calcs.shared(app)  # two names on a record are no evidence (review 2, HIGH-3)
    hq = ha.uri_to_ref(equip("east", "hq"))
    run(app, "\n".join(f"derive_once({n!r}, {SERIES.format(v='3.0')}, site={hq!r}, unit='kWh', tags={{'kpi': True}})"
                       for n in ("Daily energy", "Daily energy (Daily KPIs job, retired)")))
    assert old not in calcs.shared(app)  # both names in one run, but only one is that point's own
    run(app, "\n".join(f"derive_once({n!r}, {SERIES.format(v='3.0')}, site={hq!r}, unit='kWh', tags={{'kpi': True}})"
                       for n in ("Gas A/B", "Gas A-B")))
    assert set(calcs.shared(app)) == {two}, calcs.shared(app)


def test_a_mixed_output_stages_again_only_its_own_targets_and_the_calcs_other_targets_keep_theirs(app):
    """Review 2 of #414: noting one target's output mixed threw away the whole pending version, every target. Only
    the targets whose output was noted are staged again; the others keep what they staged, which stays sound, and
    the version is ready (can be accepted) only once the noted ones are staged again."""
    from rdflib import URIRef

    from baler.ingest import link_point_to_equip
    from baler.single import calc_versions

    cid = calcs.save(app, KPI, WHO)["id"]
    calc_engine.tick(app, NOW.timestamp() * 1000)
    v = calcs.save(app, {**KPI, "id": cid, "expr": "e * 2"}, WHO)["version"]
    for _ in range(4):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    east, west = equip("east", "hq"), equip("west", "hq")
    with app.pool.connection() as conn:
        before = {t: (a, b) for t, a, b in conn.execute(
            "SELECT target, start_ts, end_ts FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, v))}
    assert set(before) == {east, west} and calc_versions.stage_row(app, cid, v)["state"] == "ready"
    out = calcs.output_uri(cid, east)  # a second owner on east's output: two writers in its history
    link_point_to_equip(app.store, URIRef(out), URIRef(equip("east")))
    assert out in calcs.shared(app)
    with app.pool.connection() as conn:
        after = {t: (a, b) for t, a, b in conn.execute(
            "SELECT target, start_ts, end_ts FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, v))}
        live = {t for (t,) in conn.execute("SELECT target FROM calc_spans WHERE calc_id = ?", (cid,))}
    assert after == {west: before[west]}, after  # west's stage kept as it was; east's gone
    assert live == {west}
    assert calc_versions.stage_row(app, cid, v)["state"] == "staging"
    calc_engine.tick(app, NOW.timestamp() * 1000)
    for _ in range(4):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v)["state"] == "ready"
    calc_versions.accept(app, cid, v, WHO)
    assert stored(app, calcs.output_of(app, cid, east)) and stored(app, calcs.output_uri(cid, west))


# ------------------------------------------------------------------ review 4 of #414: one noting, each scan once

def _noting_counts(tmp_path, n, monkeypatch, held=False):
    """An install with `n` AHUs at East, a calc over all of them reading an old KPI point by reference, and that
    point then found written by both sites (mixed): what the first read after it does, counted."""
    import sqlite3
    import time

    from rdflib import URIRef

    from baler.haystack_import import import_records
    from baler.ingest import link_point_to_equip
    from baler.single.app import App

    a = App(tmp_path / f"n{n}{'held' if held else ''}", graph_in_memory=True)
    try:
        for src in SOURCES:
            import_records(a.store, [oh.from_hayson(r) for r in RECS], src)
        more = []
        for i in range(n):
            more += [_rec(f"x{i}", equip=True, ahu=True, siteRef="@hq"),
                     _point(f"x{i}.dat", f"x{i}", "°F", "discharge", "air", "temp", "sensor")]
        import_records(a.store, [oh.from_hayson(r) for r in more], "east")
        use = _old(a, "derived/hq/use", "Use", [equip("east", "hq")], 9.0, kpi=True)
        calcs.save(a, {"name": "Big", "targets": "ahu and equip", "expr": "x + u",
                       "inputs": {"x": {"filter": "discharge and air and temp and sensor"}, "u": {"ref": use}}}, WHO)
        assert use not in calcs.state(a)["mixed"]
        link_point_to_equip(a.store, URIRef(use), URIRef(equip("west", "hq")))  # now two sites' records wrote it
        n_calls = {"evidence": 0, "suspect": 0, "bind": 0, "read_filter": 0}

        def count(name, f):
            def wrapped(*args, **kw):
                n_calls[name] += 1
                return f(*args, **kw)
            return wrapped

        monkeypatch.setattr(calcs, "_mixed_evidence", count("evidence", calcs._mixed_evidence))
        monkeypatch.setattr(calcs, "_suspect_evidence", count("suspect", calcs._suspect_evidence))
        monkeypatch.setattr(calcs, "bind", count("bind", calcs.bind))
        monkeypatch.setattr(a.backend, "read_filter", count("read_filter", a.backend.read_filter))
        if held:  # the first attempt loses the lock wait: what it prepared is kept for the next
            monkeypatch.setattr(calcs, "NOTE_WAIT_MS", 20)
            holder = sqlite3.connect(str(a.pool.path), timeout=0)
            holder.execute("BEGIN IMMEDIATE")
            try:
                assert calcs.state(a)["committed"] is False
            finally:
                holder.rollback()
                holder.close()
            time.sleep(calcs.FALLBACK_S)
        st = calcs.state(a)
        assert use in st["mixed"] and st["committed"], st
        return n_calls
    finally:
        monkeypatch.undo()
        a.close()


def test_one_noting_does_each_graph_scan_once_however_many_targets_read_the_point(tmp_path, monkeypatch):
    """Review 4 of #414, HIGH-2: the first read after a point was newly noted took minutes (200 equips: 40,601
    mixed() calls, 41,205 evidence scans): every graph read inside the noting asked what is mixed again, and every
    step of the closure bound every calc again. One noting now scans for each kind of evidence once, binds each
    definition once, and the number of graph reads does not grow with the targets; one that loses the lock wait
    keeps what it prepared, and the next attempt scans nothing again."""
    few, many = _noting_counts(tmp_path, 1, monkeypatch), _noting_counts(tmp_path, 25, monkeypatch)
    assert few["evidence"] == 1 and few["suspect"] == 1, few
    assert few == many, (few, many)
    assert few["bind"] <= 2, few  # each definition once (the closure), however many targets
    held = _noting_counts(tmp_path, 25, monkeypatch, held=True)
    assert held["evidence"] == 1 and held["suspect"] == 1, held
