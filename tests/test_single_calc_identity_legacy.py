"""Baler#414 on an install the server before it left behind: built by RUNNING that server (BASE, the last main
commit before the fix) from its own source tree (tests/legacy_calc_identity_install.py, run with PYTHONPATH on
`git archive BASE`, fetched first in a shallow clone, or on BALER_LEGACY_SRC), never by adding a graph edge or a span
by hand. Then opened by this code.

What it holds: Use, one KPI point both sites' kpi('Use', series) wrote (10 was Eastfield's, 40 Westbrook's); Snap,
one point both AHUs' derive_once wrote; Works and Plant, KPI calcs over a site and an equip of one key, both
computed into one output (the engine linked only the first, so the graph shows ONE owner); Load, one equip's
snapshot (kW) and its KPI (kWh) of the same name, two points; Own and Daily kWh, which nothing is wrong with; Gas
A/B and Gas A-B, one script's two names that code wrote into one point, and Daily Energy, a name whose capitals the
script corrected (one series, the same record: both names on it); Chain, Ref, Pick and Next, calcs computed from
Plant's mixed output by the calc, by a reference, by a filter, and from Chain; UseX, a KPI snapshot both sites wrote
tagged as 49 sound meters and OtherX are, with calcs beside it that never resolve to it (OtherX, All50, First, and
Third on Westbrook from All50) and one that does (RefUse, by reference); and a new version of Plant kWh staged into
the old output, waiting to be accepted."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler import haystack_api as ha
from baler import record_edit
from baler.single import access, calc_engine, calcs, dashboards, kpis, script
from baler.single import history as hist

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "88c0446d800e950bc0602c796025c666685900fe"  # main before Baler#414
NOW = datetime(2026, 6, 3, 0, 30, tzinfo=timezone.utc)
RNG = "2026-06-01..2026-06-02"
LEFT = "shared point left out"
EAST, WEST = "urn:equip:haystack:east:hq", "urn:equip:haystack:west:hq"
WHO = "admin@example.com"
MIXED = 5  # Use, Snap, Works, Plant, UseX (Chain, Ref, Pick, Next and RefUse are computed from one: computing again)
SUSPECTED = 2  # Gas A/B with Gas A-B, Daily Energy with Daily energy: two names on one record, which only an admin can tell
PW = "correct horse battery staple"


@pytest.fixture(scope="session")
def legacy_dir(tmp_path_factory):
    src = os.environ.get("BALER_LEGACY_SRC")
    if not src:
        tree = tmp_path_factory.mktemp("baler-" + BASE)
        # one fetch at a time across xdist workers (CI runs -n auto in a depth-1 clone): they would collide on git's
        # shallow.lock and the loser would skip. The lock file is in the root every worker's temp dir is under
        import fcntl

        with open(tmp_path_factory.getbasetemp().parent / "baler-414-legacy-fetch.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ar = subprocess.run(["git", "-C", str(ROOT), "archive", BASE], capture_output=True, check=False)
            if ar.returncode:  # a shallow clone (CI's): fetch that one commit
                got = subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "--depth=1", "origin", BASE],
                                     capture_output=True, text=True, timeout=300, check=False)
                ar = subprocess.run(["git", "-C", str(ROOT), "archive", BASE], capture_output=True, check=False)
        if ar.returncode:
            why = (f"no {BASE} in this checkout to build the legacy install from, and fetching it failed: "
                   f"{(got.stderr or '')[-500:]} (or set BALER_LEGACY_SRC)")
            if os.environ.get("CI"):  # in CI the upgrade test is never skipped silently
                pytest.fail(why)
            pytest.skip(why)
        subprocess.run(["tar", "-x", "-C", str(tree)], input=ar.stdout, check=True)
        src = str(tree / "src")
    data = tmp_path_factory.mktemp("legacy") / "data"
    run = subprocess.run([sys.executable, str(ROOT / "tests" / "legacy_calc_identity_install.py"), str(data)],
                         env={**os.environ, "PYTHONPATH": src}, capture_output=True, text=True, timeout=900, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return data, json.loads(next(x for x in run.stdout.splitlines() if x.startswith("LEGACY "))[7:])


@pytest.fixture
def legacy(legacy_dir, tmp_path):
    from baler.single.app import App

    data, made = legacy_dir
    shutil.copytree(data, tmp_path / "data")
    app = App(tmp_path / "data")
    yield app, made
    app.close()


def stored(app, uri):
    with app.pool.connection() as conn:
        _ts, vals = hist.read_arrays(conn, uri)
    return [float(v) for v in vals]


def owners(app, uri):
    return calcs.point_owners(app, uri)


def figure(app, name, **kw):
    k = kpis.kpi(app, name, RNG, now=NOW, **kw)
    return k, k["portfolio"]


def derive_point(app, name, **kw):
    return ha.ref_to_uri(script.Console._call(SimpleNamespace(app=app), {"op": "derive_point", "name": name, **kw}, None))


def ref(uri):
    return ha.uri_to_ref(uri)


def tick(app):
    return calc_engine.tick(app, NOW.timestamp() * 1000)


# ------------------------------------------------------------------ H1: found from every record of who wrote

def test_the_upgrade_finds_every_mixed_point_one_graph_owner_or_two_and_writes_it_down(legacy):
    app, made = legacy
    pts, outs = made["points"], made["outputs"]
    assert made["before"]["Use"]["total"] == 50.0 and made["before"]["Plant kWh"]["total"] == 96.0  # as that code showed
    assert made["states"] == {"works": "ok", "plant": "ok", "solo": "ok"}
    # the engine linked only the first target: one owner in the graph, two in calc_spans
    assert len(owners(app, outs["works"])) == 1 and len(owners(app, outs["plant"])) == 1
    before = {u: stored(app, u) for u in (*pts.values(), *outs.values())}
    now = calcs.shared(app)
    assert set(now) == {pts["use"], pts["snap"], outs["works"], outs["plant"], pts["usex"]}, sorted(now)
    assert pts["gas"] not in now and pts["daily"] not in now  # two names on a record: suspected, not mixed
    st = calcs.state(app)
    assert set(st["suspected"]) == {pts["gas"], pts["daily"]}
    # what was computed from a mixed point is not one: it computes again (its own output, never a shared point)
    assert set(st["recomputing"]) == {*made["chain_outputs"].values(),
                                      calcs.output_uri(made["deps"]["RefUse"], EAST)}
    assert now[outs["works"]]["owners"] == ["urn:equip:works", "urn:site:works"]
    assert now[outs["plant"]]["owners"] == ["urn:equip:plant", "urn:site:plant"]
    assert now[pts["use"]]["owners"] == [EAST, WEST]
    with app.pool.connection() as conn:  # durable: a row a point, with who wrote it, as known now
        rows = dict(conn.execute("SELECT point, writers FROM mixed_points WHERE state = 'mixed'").fetchall())
    assert set(rows) == set(now) and json.loads(rows[pts["use"]]) == {EAST: "Eastfield", WEST: "Westbrook"}
    assert {u: stored(app, u) for u in before} == before  # noted, nothing rewritten
    assert owners(app, pts["use"]) == [EAST, WEST] and len(owners(app, outs["works"])) == 1


def test_the_figures_change_only_with_the_exclusion_said_and_each_target_gets_its_own_output(legacy, capsys):
    app, made = legacy
    outs = made["outputs"]
    table = {}
    for name in ("Works kWh", "Plant kWh", "Daily kWh", "Use", "Load", "Own"):
        k, p = figure(app, name)
        table[name] = {"before": made["before"][name]["total"], "after": p["value"], "says": p["says"]}
    assert table["Plant kWh"]["after"] is None and LEFT in table["Plant kWh"]["says"], table["Plant kWh"]
    assert table["Use"]["after"] is None and "2 of 2 sites not computed (2 with a shared point left out)" == table["Use"]["says"]
    for same in ("Daily kWh", "Load", "Own"):  # nothing mixed in them: the same figure, nothing said
        assert table[same]["after"] == table[same]["before"] and "shared" not in table[same]["says"], table[same]
    # the calc goes on: each target computes into a point of its own, the mixed one is never written again
    had = {u: stored(app, u) for u in outs.values()}
    for c in ("works", "plant"):
        assert calcs.get(app, made["calcs"][c])["status"]["state"] in ("ok", "waiting", "behind"), c
    tick(app)
    assert {u: stored(app, u) for u in had} == had
    bound = {r["target"]: r for r in calcs.bind(app, calcs.get(app, made["calcs"]["plant"])["definition"], made["calcs"]["plant"])["bound"]}
    assert bound["urn:site:plant"]["output"] == outs["plant"] + "/.site" and not bound["urn:site:plant"]["problems"]
    assert bound["urn:equip:plant"]["output"] == outs["plant"] + "/.equip" and not bound["urn:equip:plant"]["problems"]
    assert stored(app, outs["plant"] + "/.site") == [48.0, 48.0], "the site's own days, computed again from its inputs"
    k, p = figure(app, "Plant kWh")
    table["Plant kWh"]["after the next pass"] = p["value"]
    assert p["value"] == 96.0 and [r["points_left_out"] for r in k["sites"]] == [1] and p["points_left_out"] == 1
    # the site is computed (its own point); the mixed one is still said beside the total, in whole words
    assert p["says"].startswith("all 1 site computed; Plant: " + LEFT), p["says"]
    k, p = figure(app, "Works kWh")
    table["Works kWh"]["after the next pass"] = p["value"]
    with capsys.disabled():
        print("\nFIGURES " + json.dumps(table))


# ------------------------------------------------------------------ H2: a graph edit never forgets it

def test_deleting_an_owner_or_moving_the_point_never_puts_the_mixed_history_back(legacy):
    app, made = legacy
    use, snap = made["points"]["use"], made["points"]["snap"]
    assert set(calcs.shared(app)) >= {use, snap}
    record_edit.delete_record(app.store, WEST)  # Westbrook is deleted: the graph now shows Use as Eastfield's alone
    record_edit.delete_record(app.store, "urn:equip:haystack:west:ahu-3")
    assert owners(app, use) == [EAST] and owners(app, snap) == ["urn:equip:haystack:east:ahu-3"]
    assert set(calcs.shared(app)) >= {use, snap}, "forgotten with the edge"
    k, p = figure(app, "Use")
    assert p["value"] is None and [r for r in k["sites"] if r["value"]] == [], p  # not Eastfield 50, 40 of it Westbrook's
    assert [e["dis"] for e in p["left_out"]] == ["Eastfield"] and "Westbrook" in p["left_out"][0]["reason"]
    # and the owner's next snapshot is a point of its own: nothing more goes into the mixed one
    new = derive_point(app, "Use", site=ref(EAST), unit="kWh", tags={"kpi": True})
    again = derive_point(app, "Snap", equip=ref("urn:equip:haystack:east:ahu-3"), unit="kW")
    assert new != use and again != snap and stored(app, use) == [10.0, 40.0] and stored(app, snap) == [1.0, 2.0]
    assert derive_point(app, "Use", site=ref(EAST), unit="kWh", tags={"kpi": True}) == new  # and the same one again
    rec = app.backend.read_filter(f"id==@{ref(use)}", 1)[0]
    assert LEFT in rec["sharedBy"]


# ------------------------------------------------------------------ the one way it is cleared

def test_an_admin_can_only_acknowledge_a_mixed_point_and_it_stays_out_of_every_total(legacy):
    """No action returns a mixed history to a total (review of #414, H2: accepting the mixed output as the site's
    put 480 + 48 back as its figure and dropped the site's own recomputed point). An admin acknowledges it: it is
    no longer listed as needing attention, audited, and nothing else changes."""
    app, made = legacy
    use, out, cid = made["points"]["use"], made["outputs"]["plant"], made["calcs"]["plant"]
    calcs.shared(app)
    tick(app)  # the site computes into its own point
    _k, before = figure(app, "Plant kWh")
    assert not hasattr(calcs, "clear_mixed")
    with pytest.raises(calcs.CalcError, match="reason"):
        calcs.acknowledge_mixed(app, out, WHO, " ")
    with pytest.raises(calcs.NotFound):
        calcs.acknowledge_mixed(app, made["points"]["own"], WHO, "not mixed")
    got = calcs.acknowledge_mixed(app, out, WHO, "the boiler was added by mistake")
    assert got["in_totals"] is False and got["by"] == WHO
    calcs.acknowledge_mixed(app, use, WHO, "Westbrook's job ran twice")
    sh = calcs.shared(app)
    assert {out, use} <= set(sh) and sh[out]["acknowledged"]["reason"] == "the boiler was added by mistake"
    # still in no total, still marked; the site keeps its own point and figure
    bound = {r["target"]: r["output"] for r in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]}
    assert bound == {"urn:site:plant": out + "/.site", "urn:equip:plant": out + "/.equip"}
    _k, after = figure(app, "Plant kWh")
    assert after["value"] == before["value"] == 96.0 and LEFT in after["says"]
    _k, p = figure(app, "Use")
    assert p["value"] is None and len(p["left_out"]) == 2
    assert LEFT in app.backend.read_filter(f"id==@{ref(use)}", 1)[0]["sharedBy"]
    [u] = [u for u in calcs.untracked(app) if u["id"] == ref(use)]
    assert u["shared_acknowledged"]["by"] == WHO and u["shared_says"]
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT who, action, target, reason FROM write_audit WHERE action LIKE 'mixed-%' ORDER BY ts").fetchall()
    assert [(a[0], a[1], a[2]) for a in audit] == [(WHO, "mixed-acknowledge", out), (WHO, "mixed-acknowledge", use)]
    # a new writer seen later asks for attention again
    from rdflib import URIRef

    from baler.ingest import link_point_to_equip

    link_point_to_equip(app.store, URIRef(use), URIRef("urn:equip:haystack:east:m"))
    assert calcs.shared(app)[use]["acknowledged"] is None


@pytest.fixture
def served(legacy):
    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    app, made = legacy
    calcs.shared(app)
    board = dashboards.save(app, {"name": "Everything", "tiles": [
        {"type": "kpi", "name": "Use"}, {"type": "table", "filter": "derived", "columns": "dis, siteRef"},
        {"type": "chart", "filter": "derived", "by": "point"}]}, "admin")["id"]
    app.accounts.create_user(WHO, PW, "admin")
    app.accounts.create_user("viewer@example.com", PW, "viewer", sites=[EAST])
    app.accounts.create_user("operator@example.com", PW, "operator", sites=[EAST])
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW}, timeout=10).json()["token"]
           for r in ("admin", "viewer", "operator")}
    tok["operator key"] = requests.post(base + "/auth/api-keys", headers={"Authorization": f"Bearer {tok['admin']}"}, timeout=10,
                                        json={"name": "east key", "role": "operator", "user": "operator@example.com"}).json()["key"]

    def call(who, method, path, body=None):
        return requests.request(method, base + path, json=body, timeout=120,
                                headers={"Authorization": f"Bearer {tok[who]}", "Accept": "application/json"})

    yield {"app": app, "made": made, "call": call, "board": board}
    srv.shutdown()


OUTSIDE = ("westbrook", "haystack:west", "haystack/west", "haystack~2fwest", "urn:equip:works", "works press",
           "urn:equip:plant", "plant boiler")


def test_a_site_limited_caller_is_never_told_who_else_wrote_a_mixed_point(served):
    """Every route a viewer or operator can call (access.ROUTES, as the site walk discovers them), as a viewer and as
    an API key limited to Eastfield: no name, id or URI of anything outside Eastfield in any body or header."""
    from test_single_routes import ACCESS, _examples

    call, made, app = served["call"], served["made"], served["app"]
    use, snap = made["points"]["use"], made["points"]["snap"]
    rank = {"viewer": 0, "operator": 1, "operator key": 1}
    need = {"viewer": 0, "operator": 1}
    q = (f"?kpi=Use&range={RNG}&filter=derived&point={quote(snap[len('urn:point:'):])}&id={quote('@' + ref(use))}"
         f"&site={quote(EAST)}&sites={quote(ref(EAST))}")
    leaks, walked = [], set()
    for (m, t), _kind in sorted(access.ROUTES.items()):
        if m != "GET" or t.startswith(("/auth", "/ui")):
            continue
        paths = [p.replace("x2", served["board"]) if t.startswith("/dashboards/{id}") else p for p in _examples(t)]
        for path in paths:
            for who, level in rank.items():
                if level < need.get(ACCESS[(m, t)], 9):
                    continue
                for query in ("", q):
                    r = call(who, m, path + query)
                    walked.add(f"{m} {t}")
                    text = (r.text + " " + json.dumps(dict(r.headers))).lower()
                    got = [s for s in OUTSIDE if s in text]
                    if got:
                        leaks.append(f"{m} {path}{query[:30]} as {who}: {r.status_code} names {got}: {r.text[:300]}")
    assert not leaks, "\n".join(leaks)
    assert len(walked) > 40, sorted(walked)
    with open(os.environ.get("BALER_WALKED", os.devnull), "w") as f:
        f.write("\n".join(sorted(walked)))
    for who in rank:  # and the reason is still given, the writer of theirs named, the other only counted
        k = call(who, "GET", f"/kpis?kpi=Use&range={RNG}").json()
        [e] = k["portfolio"]["left_out"]
        assert e["dis"] == "Eastfield" and "written by Eastfield and another site into one history" in e["reason"], e
        [u] = [u for u in call(who, "GET", "/calcs/untracked").json() if u["dis"] == "Use"]
        assert u["shared_by"] == [ref(EAST)] and u["shared_count"] == 2 and "another site" in u["shared_says"], u
        his = call(who, "GET", f"/api/hisRead?id={quote('@' + ref(use))}&range=2026-06-01")
        assert "westbrook" not in (his.text + json.dumps(dict(his.headers))).lower()
        data = call(who, "GET", f"/dashboards/{served['board']}/data?range={RNG}").text
        assert "another site" in data and "westbrook" not in data.lower()
    admin = call("admin", "GET", f"/kpis?kpi=Use&range={RNG}").json()["portfolio"]["left_out"]
    assert any("written by Eastfield and Westbrook" in e["reason"] for e in admin), admin  # whoever sees both: both
    # the acknowledge route: admins only; there is no route that clears a mixed point
    body = {"point": "@" + ref(snap), "reason": "nobody can say whose"}
    assert call("operator", "POST", "/calcs/mixed/acknowledge", body).status_code == 403
    assert call("viewer", "POST", "/calcs/mixed/acknowledge", body).status_code == 403
    assert call("admin", "POST", "/calcs/mixed/acknowledge", {**body, "reason": ""}).status_code == 400
    done = call("admin", "POST", "/calcs/mixed/acknowledge", body)
    assert done.status_code == 200 and done.json()["in_totals"] is False and stored(app, snap) == [1.0, 2.0]
    assert call("admin", "POST", "/calcs/mixed/clear", {**body, "how": "accept"}).status_code in (404, 405)
    assert call("admin", "POST", "/calcs/mixed/acknowledge", {**body, "point": "@" + ref(made["points"]["own"])}).status_code == 404


def test_a_tiles_marks_are_only_those_of_points_its_viewer_may_read(legacy):
    """A chart or table tile's marks came from everything its program read, before the scope filter: a viewer limited
    to Westbrook's site saw the marks of Eastfield's points."""
    app, made = legacy
    calcs.shared(app)
    app.accounts.create_user("w@example.com", PW, "viewer", sites=["urn:site:plant"])
    with app.pool.connection() as conn:
        uid = conn.execute("SELECT id FROM users WHERE email = 'w@example.com'").fetchone()[0]
    sc = access.scope(app, {"role": "viewer", "sub": uid})
    assert access.limited(sc) and not sc.allows(made["points"]["snap"])
    d = dashboards.save(app, {"name": "T", "tiles": [{"type": "table", "filter": "derived", "columns": "dis"},
                                                     {"type": "chart", "filter": "derived", "by": "point"}]}, "admin")
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG, sc=sc)
    text = json.dumps(v["tiles"]).lower()
    assert "shared" not in text and "eastfield" not in text and "westbrook" not in text, text[:600]


# ------------------------------------------------------------------ H4: owner + name + kind

def test_a_snapshot_and_a_kpi_of_one_name_for_one_equip_are_two_points_old_or_new(legacy):
    app, made = legacy
    e = ref("urn:equip:haystack:east:ahu-3")
    load, load_kpi = made["points"]["load"], made["points"]["load_kpi"]
    # the install already holds both: each is found by its kind, nothing refused, no rename asked for
    assert derive_point(app, "Load", equip=e, unit="kW") == load
    assert derive_point(app, "Load", equip=e, unit="kWh", tags={"kpi": True}) == load_kpi
    assert stored(app, load) == [700.0] and stored(app, load_kpi) == [6.0]
    assert figure(app, "Load")[1]["value"] == made["before"]["Load"]["total"] == 6.0
    # and made new (another equip, with neither yet): two points, the KPI's figure only the KPI's
    w = ref("urn:equip:haystack:west:ahu-3")
    snap = derive_point(app, "Load", equip=w, unit="kW")
    kpi = derive_point(app, "Load", equip=w, unit="kWh", tags={"kpi": True})
    assert snap != kpi and len({snap, kpi, load, load_kpi}) == 4
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(snap, 900.0, datetime(2026, 6, 1, 12, tzinfo=timezone.utc), "kW"),
                                       (kpi, 3.0, datetime(2026, 6, 1, tzinfo=timezone.utc), "kWh")])
    k, p = figure(app, "Load")
    assert {r["dis"]: r["value"] for r in k["sites"]} == {"Eastfield": 6.0, "Westbrook": 3.0} and p["value"] == 9.0
    assert derive_point(app, "Load", equip=w, unit="kW") == snap and derive_point(app, "Load", equip=w, tags={"kpi": True}) == kpi


# ------------------------------------------------------------------ H5: function and chart tiles

def test_a_mixed_point_is_in_no_series_sum_or_figure_of_any_tile_and_the_tile_says_so(legacy):
    """Review of #414, H3: a chart by site added the mixed point's values into the site's series (Westbrook 225 beside
    its own 400) while the note said it was in no total, and a function tile showed its sum as "not trusted". Every
    tile now reads it as no values, and says which point was left out and why."""
    app, made = legacy
    calcs.shared(app)
    snap = ref(made["points"]["snap"])
    own = {}
    for s_, v in ((EAST, 100.0), (WEST, 400.0)):  # each site's own point of Use from here on
        own[s_] = derive_point(app, "Use", site=ref(s_), unit="kWh", tags={"kpi": True})
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(own[s_], v, datetime(2026, 6, 1, tzinfo=timezone.utc), "kWh")])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO functions (name, code, updated_at) VALUES ('snap_total', ?, 0)",
                     ("def snap_total(sites=None, equips=None, range=None):\n"
                      + f"    return float(his_read(['{snap}'], '2026-06-01').sum().sum())\n",))
    d = dashboards.save(app, {"name": "F", "tiles": [
        {"type": "function", "fn": "snap_total"},
        {"type": "chart", "filter": "derived and dis==\"Snap\"", "by": "point"},
        {"type": "chart", "filter": "derived and kpi and dis==\"Use\"", "by": "site", "fold": "sum"},
        {"type": "table", "filter": "derived and dis==\"Use\"", "columns": "dis, curVal"}]}, "admin")
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    fn, chart, by_site, table = (t["data"] for t in v["tiles"])
    assert fn["total"] is None and LEFT in fn["shared_by"][0] and "total_not_trusted" not in fn, fn  # no 0.00
    assert all(x is None for sr in chart["series"] for x in sr["values"]), chart
    sums = {sr["name"]: sum(x for x in sr["values"] if x is not None) for sr in by_site["series"]}
    assert sums == {"Eastfield": 100.0, "Westbrook": 400.0}, sums  # their own points, nothing of the mixed one
    assert LEFT in by_site["shared_by"][0]
    assert LEFT in " ".join(table["shared_by"])
    text, page = dashboards.render_text(v), dashboards.render_html(v)
    assert "LEFT OUT: " + LEFT in text and "NOT TRUSTED" not in text, text
    assert "LEFT OUT" in page
    js = (ROOT / "src/baler/single/static/app.js").read_text()
    for needle in ("s.shared_by", "Left out: ", "(a point left out)"):
        assert needle in js, needle
    assert "total_not_trusted" not in js


# ------------------------------------------------------------------ the upgrade itself: one transaction, run once

def _noted(app):
    with app.pool.connection() as conn:
        return (sorted(tuple(r) for r in conn.execute("SELECT point, writers, noted_at FROM mixed_points")),
                sorted(tuple(r) for r in conn.execute("SELECT calc_id, target, start_ts FROM calc_spans")))


def test_the_upgrade_is_one_transaction_all_noted_or_nothing(legacy):
    """A failure part way (here: clearing a mixed output's spans) leaves nothing noted and no span gone; the next
    reading does the whole of it."""
    app, _made = legacy
    before = _noted(app)
    assert before[0] == []
    with app.pool.connection() as conn:
        conn.execute("CREATE TRIGGER boom BEFORE DELETE ON calc_spans BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(Exception, match="boom"):
        calcs.shared(app)
    assert _noted(app) == before  # not one point noted, not one span gone
    with app.pool.connection() as conn:
        conn.execute("DROP TRIGGER boom")
    assert len(calcs.shared(app)) == MIXED


def _rows(db_path):
    import sqlite3

    c = sqlite3.connect(db_path)
    try:
        return (sorted(c.execute("SELECT point, writers, noted_at FROM mixed_points WHERE state = 'mixed'").fetchall()),
                sorted(c.execute("SELECT calc_id, target, start_ts FROM calc_spans").fetchall()))
    finally:
        c.close()


def _open(data, db_path):
    """The install opened by a server process of this code (RocksDB holds the graph for one process): the points
    it notes."""
    run = subprocess.run([sys.executable, "-c", TWO, str(data), str(db_path)], env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                         capture_output=True, text=True, timeout=600, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(next(x for x in run.stdout.splitlines() if x.startswith("NOTED "))[6:])


def test_the_upgrade_run_twice_changes_nothing_the_second_time(legacy_dir, tmp_path):
    shutil.copytree(legacy_dir[0], tmp_path / "data")
    db_path = tmp_path / "data" / "baler.db"
    import sqlite3

    c = sqlite3.connect(db_path)
    try:  # as the server before the fix left it: no such table yet
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'mixed_points'").fetchall()
        spans = sorted(c.execute("SELECT calc_id, target, start_ts FROM calc_spans").fetchall())
    finally:
        c.close()
    noted = _open(tmp_path / "data", db_path)  # read twice in that process too (TWO): the second finds nothing to do
    once = _rows(db_path)
    assert [p for p, _w, _t in once[0]] == noted and len(noted) == MIXED and once[1] != spans
    assert _open(tmp_path / "data", db_path) == noted  # a restart
    assert _rows(db_path) == once


TWO = """
import json, sys
from baler.single import app as A, db
A.Pool = lambda _path: db.Pool(sys.argv[2])  # one database, as two processes on one install share it
from baler.single import calcs
app = A.App(sys.argv[1])
first = sorted(calcs.shared(app))
app.__dict__.pop("_mixed", None)
assert sorted(calcs.shared(app)) == first
print("NOTED " + json.dumps(first))
app.close()
"""


def test_two_processes_starting_at_once_note_each_point_once(legacy_dir, tmp_path):
    """Two servers opening the upgraded install at the same moment (each with its own copy of the graph, as RocksDB
    lets one process hold one): the points are noted once, the spans cleared once, and both say the same."""
    data, made = legacy_dir
    dirs = []
    for n in ("a", "b"):
        shutil.copytree(data, tmp_path / n)
        dirs.append(tmp_path / n)
    db_path = str(dirs[0] / "baler.db")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    procs = [subprocess.Popen([sys.executable, "-c", TWO, str(d), db_path], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for d in dirs]
    said = []
    for p in procs:
        out, err = p.communicate(timeout=600)
        assert p.returncode == 0, err[-3000:]
        said.append(json.loads(next(x for x in out.splitlines() if x.startswith("NOTED "))[6:]))
    want = sorted({*made["points"].values(), *made["outputs"].values()}
                  - {made["points"][k] for k in ("load", "load_kpi", "own", "gas", "daily")})
    assert said == [want, want]
    import sqlite3

    c = sqlite3.connect(db_path)
    try:
        rows = c.execute("SELECT point, COUNT(*) FROM mixed_points WHERE state = 'mixed' GROUP BY point").fetchall()
        again = c.execute("SELECT point FROM recomputing").fetchall()
        left = {t for (t,) in c.execute("SELECT DISTINCT target FROM calc_spans")}
    finally:
        c.close()
    assert sorted(p for p, _n in rows) == want and all(n == 1 for _p, n in rows)
    assert sorted(p for (p,) in again) == sorted({*made["chain_outputs"].values(),
                                                  calcs.output_uri(made["deps"]["RefUse"], EAST)})
    assert not left & {"urn:site:works", "urn:equip:works", "urn:site:plant", "urn:equip:plant"}


@pytest.mark.parametrize("fold, rollup", [(None, None), ("sum", "sum"), ("mean", "mean"), ("last", "max"),
                                          ("max", "min")])
def test_a_kpi_tile_under_any_fold_says_a_shared_point_as_no_figure_like_the_kpi_page(legacy, fold, rollup):
    """The tile is made from the KPI page's figures (#412): a site whose only point is shared has no figure there, so
    it has none on the tile under any fold and roll-up, is named in "no figure" with the reason, and never enters a
    total. A site with a point of its own besides keeps its own figure, and the shared one is said beside it."""
    app, _made = legacy
    tick(app)  # Plant's site computes into its own point; Use has only the shared one
    for name, want in (("Use", None), ("Plant kWh", "own")):
        t = {"type": "kpi", "name": name, **({"fold": fold} if fold else {}), **({"rollup": rollup} if rollup else {})}
        d = dashboards.save(app, {"name": f"T {name} {fold}", "tiles": [t]}, WHO)
        v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
        data = v["tiles"][0]["data"]
        k = kpis.kpi(app, name, RNG)
        if want is None:
            assert data["total"] is None and not [r for r in data["rows"] if r["value"] is not None], data
            left = [x for x in data["no_figure"] if LEFT in x]  # the others in scope have no such KPI at all
            assert sorted(x.split(" (")[0] for x in left) == ["Eastfield", "Westbrook"], data["no_figure"]
            assert "no figure: " in dashboards.render_text(v) and LEFT in dashboards.render_html(v)
        else:
            [row] = data["rows"]
            page = {x["site"]: x for x in k["sites"]}[row["site"]]
            assert row["value"] is not None and data["counted"] == 1 and page["value"] is not None, data
            assert LEFT in data["rollup_says"], data["rollup_says"]


# ------------------------------------------------------------------ review of #414: staging, names, a held lock

def test_a_version_staged_before_the_upgrade_is_staged_again_never_accepted_from_part_of_its_days(legacy):
    """H1: Plant kWh had a new version (twice the figure) staged into the old shared output. Noting the output mixed
    sends each target to its own point; the version's stage went on pointing at the old one, so its accept swapped in
    one day and said both were covered (96 "good, full data" where 192 is right)."""
    from baler.single import calc_versions

    app, made = legacy
    cid, v = made["calcs"]["plant"], made["pending"]["version"]
    assert made["pending"]["state"] == "ready"
    calcs.shared(app)
    st = calc_versions.stage_row(app, cid, v)
    assert st["state"] == "staging", st  # staged again from the start, under the new outputs
    with app.pool.connection() as conn:
        assert not conn.execute("SELECT 1 FROM calc_stage_spans WHERE calc_id = ? AND version = ?", (cid, v)).fetchall()
        kept = conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND kind = 'kept'", (cid,)).fetchall()
    assert all(k[0] == "dropped" for k in kept), kept
    with pytest.raises(calc_versions.VersionError):  # not ready: never accepted from a stage that is part done
        calc_versions.accept(app, cid, v, WHO)
    tick(app)
    for _ in range(6):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v)["state"] == "ready"
    calc_versions.accept(app, cid, v, WHO)
    site = made["outputs"]["plant"] + "/.site"
    assert stored(app, site) == [96.0, 96.0], stored(app, site)
    _k, p = figure(app, "Plant kWh")
    assert p["value"] == 192.0, p


def _console(app, code):
    res = app.console.run("import pandas as pd\n" + code, None)
    assert res["ok"], res
    return res


DAY2 = "pd.Series([{v}], index=pd.to_datetime(['2026-06-02T00:00Z']))"


CAUTION = "this point was written under two names"


def _tiles(app, *tiles):
    d = dashboards.save(app, {"name": "T", "tiles": list(tiles)}, WHO)
    return [t["data"] for t in dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)["tiles"]]


def test_a_name_whose_capitals_a_script_corrected_keeps_its_figure_with_a_caution_until_an_admin_says(legacy):
    """Review 2 and 3 of #414 (HIGH-3, HIGH-A): Eastfield's script wrote 'Daily Energy' and, the next day, 'Daily
    energy': one series, renamed, which the server before the fix kept in one point with both names on its record,
    exactly as it kept two series of names that spell one id (Gas). Which it is, only a person knows: at start-up it
    is suspected. Its figure is shown, with the caution, on the KPI page, a KPI tile, a chart tile and the point; a
    run writing the one name goes on writing the same point, caution and all; an admin saying "one series" (with a
    reason, audited) clears the caution."""
    app, made = legacy
    daily = made["points"]["daily"]
    _k, p = figure(app, "Daily energy")
    assert p["value"] == 20.0 and LEFT not in p["says"], p
    assert [c["point"] for c in p.get("cautions") or []] == [ref(daily)] and CAUTION in p["cautions"][0]["caution"], p
    assert daily not in calcs.shared(app) and daily in calcs.state(app)["suspected"]
    assert "Daily Energy" in p["cautions"][0]["caution"] and "Daily energy" in p["cautions"][0]["caution"]
    kpi_tile, chart = _tiles(app, {"type": "kpi", "name": "Daily energy"},
                             {"type": "chart", "filter": "derived and kpi", "by": "point"})
    assert kpi_tile["total"] == 20.0 and any(CAUTION in w for w in kpi_tile["caution"]), kpi_tile
    assert any(CAUTION in w for w in chart["caution"]), chart
    assert ("CAUTION", kpi_tile["caution"][0]) in dashboards._tile_marks(kpi_tile)
    assert CAUTION in app.backend.read_filter(f"id==@{ref(daily)}", 1)[0]["mixedCaution"]
    _console(app, f"derive_once('Daily energy', {DAY2.format(v='12.0')}, site='{ref(EAST)}', unit='kWh', "
                  "tags={'kpi': True})")
    assert daily not in calcs.shared(app) and daily in calcs.state(app)["suspected"]
    assert stored(app, daily) == [10.0, 12.0]  # its history, and the new day, in the one point
    _k, p = figure(app, "Daily energy")
    assert p["value"] == 22.0 and LEFT not in p["says"] and p["cautions"], p
    [u] = [u for u in calcs.untracked(app) if u["id"] == ref(daily)]
    assert CAUTION in u["caution"] and u["decided"] is None
    got = calcs.decide(app, daily, WHO, "one", "renamed by the site's engineer in June")
    assert got["in_totals"] is True
    _k, p = figure(app, "Daily energy")
    assert p["value"] == 22.0 and not p["cautions"], p
    assert not _tiles(app, {"type": "kpi", "name": "Daily energy"})[0].get("caution")
    assert "mixedCaution" not in app.backend.read_filter(f"id==@{ref(daily)}", 1)[0]
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT who, action, target, reason FROM write_audit WHERE action LIKE 'mixed-%'").fetchall()
    assert audit == [(WHO, "mixed-decide-one", daily, "renamed by the site's engineer in June")]
    _console(app, f"derive_once('Daily energy', {DAY2.format(v='13.0')}, site='{ref(EAST)}', unit='kWh', "
                  "tags={'kpi': True})")  # one series: its point, as before
    assert stored(app, daily) == [10.0, 13.0] and daily not in calcs.shared(app)


def test_gas_shows_the_caution_at_start_up_with_no_run(legacy):
    """Review 3 of #414, HIGH-A: Gas A/B and Gas A-B, two series in one point by the old rule, are as suspect at
    start-up as the rename: shown with the caution before any run writes either name."""
    app, made = legacy
    gas = made["points"]["gas"]
    st = calcs.outputs_state(app)
    assert gas in st["suspected"] and CAUTION in st["suspected"][gas] and gas not in st["shared"]
    assert "Gas A-B" in st["suspected"][gas] and "Gas A/B" in st["suspected"][gas]
    name = next(n for n, rs in kpis.membership(app).items() if gas in {ha.ref_to_uri(r["id"].id) for r in rs})
    _k, p = figure(app, name)
    assert p["value"] == 101.0 and [c["point"] for c in p["cautions"]] == [ref(gas)], p
    with app.pool.connection() as conn:
        assert CAUTION in hist.output_marks(conn, [gas])[gas]["mixedCaution"]


def test_two_names_one_run_writes_into_one_old_point_are_noted_then_and_each_gets_its_own(legacy):
    """Review 2 and 3 of #414 (HIGH-3, HIGH-A): 'Gas A/B' and 'Gas A-B' were one point to the server before the fix
    (one slug). When a run writes both names into that point it is certain: noted mixed then, and each name has a
    point of its own from then on. In that run neither name's value is left only in the old point: the one written
    before it was told is written again into its own."""
    app, made = legacy
    gas = made["points"]["gas"]
    assert gas not in calcs.shared(app)
    code = "\n".join(f"derive_once('{n}', {DAY2.format(v=v)}, site='{ref(EAST)}', unit='kWh', tags={{'kpi': True}})"
                      for n, v in (("Gas A/B", "2.0"), ("Gas A-B", "200.0")))
    _console(app, code)
    sh = calcs.shared(app)
    assert gas in sh and "Gas A-B / Gas A/B" in sh[gas]["says"] and "under 2 names" in sh[gas]["says"], sh.get(gas)
    _k, p = figure(app, "Gas A-B")  # its own point, written once it was told; the old one in no KPI
    assert p["value"] == 200.0, p
    _k, p = figure(app, "Gas A/B")  # written into the old point before it was told: into its own too, in that run
    assert p["value"] == 2.0, p
    assert ref(gas) not in {str(r["id"].id) for rs in kpis.membership(app).values() for r in rs}
    _console(app, code)  # the next run: each name its own point, never the old one
    a = derive_point(app, "Gas A/B", site=ref(EAST), unit="kWh", tags={"kpi": True})
    b = derive_point(app, "Gas A-B", site=ref(EAST), unit="kWh", tags={"kpi": True})
    assert len({a, b, gas}) == 3, (a, b, gas)
    assert stored(app, b) == [200.0] and stored(app, a) == [2.0]
    _k, p = figure(app, "Gas A/B")
    assert p["value"] == 2.0, p


def test_two_names_written_by_separate_runs_into_one_old_point_are_noted_mixed(legacy):
    """Review 3 of #414, HIGH-A: the names written into an old point since the upgrade are kept, whichever run wrote
    them: a second name, written by a later run (or another script), notes it mixed at once. That run's value goes
    to the name's own point; what the earlier run wrote into the old point is in no total, and the KPI says so."""
    app, made = legacy
    gas = made["points"]["gas"]
    one = f"derive_once('Gas A/B', {DAY2.format(v='2.0')}, site='{ref(EAST)}', unit='kWh', tags={{'kpi': True}})"
    _console(app, one)
    assert gas not in calcs.shared(app) and stored(app, gas)[-1] == 2.0  # one name: still its point
    _console(app, one)  # the same name again: never trips it
    assert gas not in calcs.shared(app)
    _console(app, f"derive_once('Gas A-B', {DAY2.format(v='200.0')}, site='{ref(EAST)}', unit='kWh', tags={{'kpi': True}})")
    assert gas in calcs.shared(app), "a second name, by a later run: certain"
    assert gas not in calcs.state(app)["suspected"]
    _k, p = figure(app, "Gas A-B")
    assert p["value"] == 200.0 and not p["cautions"], p
    assert ref(gas) not in {str(r["id"].id) for rs in kpis.membership(app).values() for r in rs}
    said = []
    for n in ("Gas A/B", "Gas A-B"):
        try:
            said += figure(app, n)[1]["left_out"]
        except kpis.KpiNotFound:
            pass
    assert any(e.get("point") == ref(gas) and LEFT in e["reason"] for e in said), said  # not counted, and said


def test_an_admin_saying_two_series_leaves_it_out_and_a_viewer_or_operator_cannot_decide(served):
    """Review 3 of #414, HIGH-A: an admin's "two series" (with a reason, audited) notes the point mixed, with what
    was computed from it; viewers and operators can't decide either way."""
    call, made, app = served["call"], served["made"], served["app"]
    gas = made["points"]["gas"]
    body = {"point": "@" + ref(gas), "series": "two", "reason": "two meters, one slug"}
    for who in ("viewer", "operator", "operator key"):
        assert call(who, "POST", "/calcs/mixed/decide", body).status_code == 403
        assert call(who, "POST", "/calcs/mixed/decide", {**body, "series": "one"}).status_code == 403
    assert gas in calcs.state(app)["suspected"]
    assert call("admin", "POST", "/calcs/mixed/decide", {**body, "reason": " "}).status_code == 400
    assert call("admin", "POST", "/calcs/mixed/decide", {**body, "series": "three"}).status_code == 400
    assert call("admin", "POST", "/calcs/mixed/decide", {**body, "point": "@" + ref(made["points"]["own"])}).status_code == 404
    done = call("admin", "POST", "/calcs/mixed/decide", body)
    assert done.status_code == 200 and done.json()["in_totals"] is False
    assert gas in calcs.shared(app) and gas not in calcs.state(app)["suspected"]
    assert ref(gas) not in {str(r["id"].id) for rs in kpis.membership(app).values() for r in rs}
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT who, action, target, reason FROM write_audit WHERE action LIKE 'mixed-%'").fetchall()
    assert audit == [(WHO, "mixed-decide-two", gas, "two meters, one slug")]


def test_a_read_while_another_writer_holds_the_lock_still_leaves_every_mixed_point_out(legacy, monkeypatch):
    """L1, and review 3 of #414 HIGH-D: the noting waits briefly for the write lock; held by another writer, the read
    goes on with the mixed points AND what was computed from them (Chain, one step on: Next) left out of its totals,
    nothing noted, and nothing it computed kept by anyone (outputs_state, the KPI membership): the next read, with
    nothing changed in the graph, has the noting written and answers from that."""
    import sqlite3

    app, made = legacy
    monkeypatch.setattr(calcs, "NOTE_WAIT_MS", 50)
    holder = sqlite3.connect(str(app.pool.path), timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        got = calcs.shared(app)
        assert made["points"]["use"] in got
        _k, p = figure(app, "Use")
        assert p["value"] is None and len(p["left_out"]) == 2
        for name in ("Chain kWh", "Next kWh", "Ref kWh"):  # the closure, on this read too: never shown as right
            _k, p = figure(app, name)
            assert p["value"] is None and calcs.RECOMPUTING in p["left_out"][0]["reason"], (name, p)
        calcs.bind(app, calcs.get(app, made["calcs"]["plant"])["definition"], made["calcs"]["plant"])
        with app.pool.connection() as conn:
            assert "sharedBy" in hist.output_marks(conn, [made["points"]["use"]])[made["points"]["use"]]
        assert "_outputs_state" not in app.__dict__ and "_kpi_membership" not in app.__dict__  # none of it kept
    finally:
        holder.rollback()
        holder.close()
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM mixed_points").fetchone()[0] == 0  # not noted while held
    import time

    time.sleep(calcs.FALLBACK_S)  # a thread reuses its own fallback that long before it tries the noting again
    assert len(calcs.shared(app)) == MIXED  # no pop of any memo: nothing of the fallback was kept
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM mixed_points WHERE state = 'mixed'").fetchone()[0] == MIXED
        assert conn.execute("SELECT count(*) FROM recomputing").fetchone()[0] == 5
    _k, p = figure(app, "Chain kWh")
    assert p["value"] is None and calcs.RECOMPUTING in p["left_out"][0]["reason"], p


# ------------------------------------------------------------------ review 2 of #414: what reads the old stage, or
# the mixed point, before the noting

def _plant(made):
    return made["calcs"]["plant"], made["pending"]["version"], made["outputs"]["plant"]


def test_an_accept_that_is_the_first_read_after_the_upgrade_applies_nothing_staged_into_the_mixed_point(legacy):
    """HIGH-1: accept read the stage (ready) and only then did bind note the output, which threw that stage away;
    the swap went on with what it had read: 96 "good, full data" where 192 is right. The noting now comes first, so
    the version is found staging again, and nothing is swapped."""
    from baler.single import calc_versions

    app, made = legacy
    cid, v, out = _plant(made)
    with pytest.raises(calc_versions.VersionError, match="isn't ready"):
        calc_versions.accept(app, cid, v, WHO)
    assert calc_versions.stage_row(app, cid, v)["state"] == "staging"
    assert calcs.get(app, cid)["version"] != v and stored(app, out + "/.site") == []


def test_an_accept_while_another_writer_holds_the_lock_is_refused_never_applied_on_the_fallback(legacy, monkeypatch):
    """HIGH-1 (a): the read fallback (the lock held past the short wait) leaves points out without noting them; an
    accept on it would swap a stage the noting is about to throw away. It waits the usual timeout and refuses."""
    import sqlite3

    from baler.single import calc_versions

    app, made = legacy
    cid, v, out = _plant(made)
    monkeypatch.setattr(calcs, "NOTE_WAIT_MS", 50)
    monkeypatch.setattr(calcs, "SWAP_WAIT_MS", 100)
    holder = sqlite3.connect(str(app.pool.path), timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert made["outputs"]["plant"] in calcs.shared(app)  # left out on the fallback, not noted
        with pytest.raises(calc_versions.VersionError, match="try again"):
            calc_versions.accept(app, cid, v, WHO)
        with pytest.raises(calc_versions.VersionError, match="try again"):
            calc_versions.rollback(app, cid, 1, WHO)
    finally:
        holder.rollback()
        holder.close()
    assert calcs.get(app, cid)["version"] != v and stored(app, out + "/.site") == []


def test_a_stage_changed_after_it_was_read_is_never_swapped(legacy, monkeypatch):
    """HIGH-1 (b): the stage's state and spans are read again in the swap's own transaction; a noting between the
    first read and the swap (here, as it does it: the stage back to staging, its spans gone) refuses the swap."""
    from baler.single import calc_versions

    app, made = legacy
    cid, v, _out = _plant(made)
    calcs.shared(app)
    tick(app)
    for _ in range(6):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v)["state"] == "ready"
    real = calcs.bind

    def bind_then_noted(app_, d, c=None):  # what accept binds after reading the stage: a noting lands meanwhile
        got = real(app_, d, c)
        if c == cid:
            with app.pool.connection() as conn, conn.transaction():
                conn.execute("DELETE FROM calc_stage_spans WHERE calc_id = ? AND version = ? AND target = ?",
                             (cid, v, "urn:site:plant"))
                conn.execute("UPDATE calc_stage SET state = 'staging' WHERE calc_id = ? AND version = ?", (cid, v))
        return got

    monkeypatch.setattr(calcs, "bind", bind_then_noted)
    with pytest.raises(calc_versions.VersionError, match="changed while"):
        calc_versions.accept(app, cid, v, WHO)
    monkeypatch.setattr(calcs, "bind", real)
    assert calcs.get(app, cid)["version"] != v
    with app.pool.connection() as conn:
        assert conn.execute("SELECT version FROM calc_spans WHERE calc_id = ? AND target = 'urn:equip:plant'",
                            (cid,)).fetchone()[0] != v  # not one target swapped


def _ready(app, cid, v):
    from baler.single import calc_versions

    calcs.shared(app)
    for _ in range(6):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v)["state"] == "ready"


def _restage_on(monkeypatch, app, cid, v, target):
    """ensure_output, as accept calls it for each target before that target's transaction: for `target`, a noting
    lands right after (its stage back to staging, that target's span gone)."""
    from baler.single import calc_engine

    real = calc_engine.ensure_output

    def then_noted(app_, c, d, row, unit, tz):
        got = real(app_, c, d, row, unit, tz)
        if c == cid and row["target"] == target:
            with app.pool.connection() as conn, conn.transaction():
                conn.execute("DELETE FROM calc_stage_spans WHERE calc_id = ? AND version = ? AND target = ?", (cid, v, target))
                conn.execute("UPDATE calc_stage SET state = 'staging' WHERE calc_id = ? AND version = ?", (cid, v))
        return got

    monkeypatch.setattr(calc_engine, "ensure_output", then_noted)
    return real


def test_an_accept_stopped_part_way_is_finished_by_accepting_again_and_claims_no_day_it_did_not_swap(legacy, monkeypatch):
    """Review 3 of #414, HIGH-B: one transaction a target, as on main (writers wait no longer than one target's
    swap), each first reading that target's stage again. A noting between two targets stops the accept there: the
    target swapped stays swapped, its span says so, the other keeps the live values and its live span. The calc is
    not run live meanwhile (two versions' targets) and says why; accepting again when the stage is ready swaps the
    rest, never one twice, and the values kept for a rollback are the live ones from before."""
    from baler.single import calc_engine, calc_versions
    from baler.single.calc_engine import stage_uri

    app, made = legacy
    cid, v, out = _plant(made)
    calcs.shared(app)
    tick(app)
    cur = calcs.get(app, cid)["version"]
    eq, site = out + "/.equip", out + "/.site"
    assert stored(app, eq) == [48.0, 48.0] and stored(app, site) == [48.0, 48.0]
    _ready(app, cid, v)
    real = _restage_on(monkeypatch, app, cid, v, "urn:site:plant")  # targets in order: the equip's, then the site's
    with pytest.raises(calc_versions.VersionError, match="1 of 2 targets are swapped"):
        calc_versions.accept(app, cid, v, WHO)
    monkeypatch.setattr(calc_engine, "ensure_output", real)
    assert stored(app, eq) == [96.0, 96.0] and stored(app, site) == [48.0, 48.0]
    with app.pool.connection() as conn:
        spans = dict(conn.execute("SELECT target, version FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())
    assert spans == {"urn:equip:plant": v, "urn:site:plant": cur}  # no day claimed that wasn't swapped
    assert calcs.get(app, cid)["version"] == cur
    says = calcs.get(app, cid)["status"]["says"]
    assert "stopped part way" in says and "or reject it to undo" in says, says
    tick(app)  # not run live: the equip's days stay the new version's, the site's the old one's
    assert stored(app, eq) == [96.0, 96.0] and stored(app, site) == [48.0, 48.0]
    _ready(app, cid, v)
    done = calc_versions.accept(app, cid, v, WHO)
    assert done["version"] == v and calcs.get(app, cid)["version"] == v
    assert stored(app, eq) == [96.0, 96.0] and stored(app, site) == [96.0, 96.0]
    with app.pool.connection() as conn:
        _t, kept = hist.read_arrays(conn, stage_uri(cid, cur, eq))
        assert [float(x) for x in kept] == [48.0, 48.0]  # kept once, before its swap: never the new values
        assert not conn.execute("SELECT 1 FROM calc_accepting").fetchall()
    calc_versions.rollback(app, cid, cur, WHO)
    assert stored(app, eq) == [48.0, 48.0] and stored(app, site) == [48.0, 48.0]


def _held(legacy, monkeypatch):
    """Plant kWh's accept of its staged version stopped part way (the equip's target swapped, the site's not), as
    a noting between the two targets leaves it; with the KPI's figure before (the old version's)."""
    from baler.single import calc_engine, calc_versions

    app, made = legacy
    cid, v, out = _plant(made)
    calcs.shared(app)
    tick(app)
    old = figure(app, "Plant kWh")[1]["value"]
    _ready(app, cid, v)
    real = _restage_on(monkeypatch, app, cid, v, "urn:site:plant")
    with pytest.raises(calc_versions.VersionError, match="1 of 2 targets are swapped"):
        calc_versions.accept(app, cid, v, WHO)
    monkeypatch.setattr(calc_engine, "ensure_output", real)
    assert stored(app, out + "/.equip") == [96.0, 96.0] and stored(app, out + "/.site") == [48.0, 48.0]
    return app, made, cid, v, calcs.get(app, cid)["version"], out, old


def _computing(app, cid, version, out, want, old):
    """The calc is no longer held: its targets all of `version`, it computes, and the KPI shows the right figure."""
    with app.pool.connection() as conn:
        assert not conn.execute("SELECT 1 FROM calc_accepting WHERE calc_id = ?", (cid,)).fetchall()
        spans = dict(conn.execute("SELECT target, version FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())
    assert calcs.get(app, cid)["version"] == version
    assert set(spans.values()) <= {version}, spans
    tick(app)
    st = calcs.get(app, cid)["status"]
    assert "stopped part way" not in (st.get("says") or "") and st["state"] in ("ok", "slow"), st
    assert stored(app, out + "/.equip") == [want, want] and stored(app, out + "/.site") == [want, want]
    k = figure(app, "Plant kWh")[1]
    assert k["value"] == (old if want == 48.0 else 2 * old) and "stopped part way" not in str(k), k


@pytest.mark.parametrize("exit_", ["again", "reject", "rollback", "newver", "delete", "delete_force", "expire",
                                   "newver_again"])
def test_every_way_out_of_a_stopped_accept_ends_with_the_calc_computing_and_a_right_figure(legacy, monkeypatch,
                                                                                          exit_):
    """Review 4 of #414, HIGH-1: a stopped accept always has a way out, and it is REJECT: the targets it swapped
    are put back from the values the accept kept for a rollback, their spans the old version's, the hold gone and
    audited, the old version computing again. Finish it (accept again) or undo it (reject): a rollback, a new
    version or a delete meanwhile is refused naming exactly those two; one that expires is undone by the same
    path. None ends held."""
    from baler.single import calc_versions

    app, _made, cid, v, cur, out, old = _held(legacy, monkeypatch)
    both = f"accept version {v} again to finish it, or reject it to undo the part that was swapped"
    with app.pool.connection() as conn:
        d_old, d_new = calc_versions._definition(conn, cid, cur), calc_versions._definition(conn, cid, v)
    if exit_ == "again":
        _ready(app, cid, v)
        calc_versions.accept(app, cid, v, WHO)
        return _computing(app, cid, v, out, 96.0, old)
    if exit_ == "rollback":
        with pytest.raises(calc_versions.VersionError, match=both):
            calc_versions.rollback(app, cid, cur, WHO)
    elif exit_ in ("newver", "newver_again"):
        with pytest.raises(calcs.CalcError, match=both):
            calcs.save(app, {**d_old, "id": cid, "expr": d_new["expr"] + " * 1", "replace": True}, WHO)
    elif exit_ in ("delete", "delete_force"):
        with pytest.raises(calcs.CalcError, match=both):
            calcs.delete(app, cid, WHO, force=exit_ == "delete_force", reason="x")
    if exit_ == "expire":  # pending past PENDING_DAYS: expired, and the part swapped undone on the way
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE calc_stage SET created_at = 0 WHERE calc_id = ? AND version = ?", (cid, v))
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
        assert calc_versions.stage_row(app, cid, v)["state"] == "expired"
    else:
        got = calc_versions.reject(app, cid, v, WHO, reason="not wanted")
        assert got["undone"] is True and got["state"] == "rejected", got
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT detail FROM calc_audit WHERE calc_id = ? AND action = 'accept-undone'",
                             (cid,)).fetchall()
    assert len(audit) == 1 and json.loads(audit[0][0])["put_back"] == 1, audit
    _computing(app, cid, cur, out, 48.0, old)  # the old version's figure again
    if exit_ == "newver_again":  # then a new version saves, stages and is accepted as ever: the new figure
        v3 = calcs.save(app, {**d_new, "id": cid, "replace": True}, WHO)["version"]
        _ready(app, cid, v3)
        calc_versions.accept(app, cid, v3, WHO)
        _computing(app, cid, v3, out, 96.0, old)


def test_an_undo_that_stops_keeps_the_hold_and_is_finished_by_rejecting_again(legacy, monkeypatch):
    """Review 4 of #414, HIGH-1: the undo is one transaction a target, like the swap, and resumable the same way:
    one that stops keeps the hold (the calc not run on two versions' targets), and rejecting again finishes it."""
    from baler.single import calc_versions

    app, _made, cid, v, cur, out, old = _held(legacy, monkeypatch)
    real = hist.replace_point_range

    def fails(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(hist, "replace_point_range", fails)
    with pytest.raises(RuntimeError, match="disk full"):
        calc_versions.reject(app, cid, v, WHO, reason="x")
    monkeypatch.setattr(hist, "replace_point_range", real)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT version FROM calc_accepting WHERE calc_id = ?", (cid,)).fetchone()[0] == v
    assert stored(app, out + "/.equip") == [96.0, 96.0]  # nothing half put back
    assert "stopped part way" in calcs.get(app, cid)["status"]["says"]
    calc_versions.reject(app, cid, v, WHO, reason="x")
    _computing(app, cid, cur, out, 48.0, old)


def test_a_refused_swap_leaves_no_new_empty_output_record(legacy, monkeypatch):
    """Review 3 of #414: a target's output record is made only for its swap; one refused (its stage changed) leaves
    none behind, where every target's was made before the swap's transaction."""
    from baler.single import calc_versions

    app, made = legacy
    cid, v, out = _plant(made)
    calcs.shared(app)
    tick(app)
    _ready(app, cid, v)
    eq = out + "/.equip"
    record_edit.delete_record(app.store, eq)  # as if the target's own point had never been made
    app.__dict__.pop("_calc_outputs", None)
    _restage_on(monkeypatch, app, cid, v, "urn:equip:plant")
    with pytest.raises(calc_versions.VersionError, match="nothing was changed"):
        calc_versions.accept(app, cid, v, WHO)
    assert not record_edit.exists(app.store, eq)
    assert calcs.get(app, cid)["version"] != v


def test_the_engine_writes_no_targets_own_point_before_its_noting_is_committed(legacy, monkeypatch):
    """HIGH-1: on the read fallback output_of already gave the target's own point while its spans were not cleared,
    so the engine filled the new point from the old span's end only (one day of two). Here another writer holds the
    lock while the engine binds Plant (the fallback) and lets go before it computes: the engine waits for the
    noting, and the target's own point gets all its days."""
    import sqlite3

    app, made = legacy
    cid, out = made["calcs"]["plant"], made["outputs"]["plant"]
    monkeypatch.setattr(calcs, "NOTE_WAIT_MS", 50)
    real = calcs.bind

    def bind_while_held(app_, d, c=None):
        if c != cid:
            return real(app_, d, c)
        holder = sqlite3.connect(str(app.pool.path), timeout=0)
        holder.execute("BEGIN IMMEDIATE")
        try:
            return real(app_, d, c)
        finally:
            holder.rollback()
            holder.close()

    monkeypatch.setattr(calcs, "bind", bind_while_held)
    calc_engine.tick(app, NOW.timestamp() * 1000, only=cid)
    assert stored(app, out + "/.site") in ([], [48.0, 48.0]), "never part of its days"
    monkeypatch.setattr(calcs, "bind", real)
    tick(app)
    assert stored(app, out + "/.site") == [48.0, 48.0]  # its own days, all of them


def test_the_engine_under_a_busy_writer_says_why_and_holds_back_only_the_calcs_a_noting_touches(legacy, monkeypatch):
    """Review 3 of #414: under another writer that holds the database, the noting can't be written; the engine
    computed nothing and said "catching up" for ever. Now the calc the unwritten noting touches (Plant: its output is
    mixed) says the true reason, and a calc it doesn't touch (Daily kWh) computes as ever."""
    app, made = legacy
    monkeypatch.setattr(calcs, "NOTE_WAIT_MS", 50)
    plant, solo = made["calcs"]["plant"], made["calcs"]["solo"]
    real = getattr(calcs, "waits", None)

    def waits_while_held(app_, cid):  # another writer holds the lock while the engine asks whether to wait
        import sqlite3

        c = sqlite3.connect(str(app.pool.path), timeout=0, isolation_level=None)
        c.execute("BEGIN IMMEDIATE")
        try:
            return real(app_, cid)
        finally:
            c.execute("ROLLBACK")
            c.close()

    monkeypatch.setattr(calcs, "waits", waits_while_held, raising=False)
    r = calc_engine.tick(app, NOW.timestamp() * 1000, only=plant)
    assert r and r[0].get("behind") is True, r
    st = calcs.get(app, plant)["status"]
    assert st["says"] == calcs.WAITING_DB and "catching up" not in st["says"], st
    r = calc_engine.tick(app, NOW.timestamp() * 1000, only=solo)
    assert r and not r[0].get("behind"), r
    monkeypatch.setattr(calcs, "waits", real)
    tick(app)  # the writer gone: noted, and Plant computes into its targets' own points
    assert calcs.get(app, plant)["status"]["says"] != calcs.WAITING_DB
    assert stored(app, made["outputs"]["plant"] + "/.site") == [48.0, 48.0]


def test_a_calc_computed_from_a_mixed_point_shows_no_figure_until_computed_again_from_a_sound_one(legacy):
    """HIGH-2, and review 3 of #414 HIGH-C: calcs that read Plant's mixed output kept their figures as right (Chain 96
    "all computed, full data"). In the noting's transaction each one, by calc (Chain), by reference (Ref), by filter
    (Pick) and one step on (Next), computes again: its stale values go and no figure is shown from it, with why, the
    mixed point named. Its output is its own, never a shared point: once it has computed its days again from sound
    inputs it is shown, by itself, and the calcs reading it bind it as before. Only one with no sound input (Ref)
    stays without a figure, saying why."""
    app, made = legacy
    co = made["chain_outputs"]
    assert {n: made["chain_before"][n]["total"] for n in made["chain_before"]} == dict.fromkeys(made["chain_before"], 96.0)
    calcs.shared(app)
    for name in ("Chain kWh", "Ref kWh", "Pick kWh", "Next kWh"):  # before any pass: none shown as right
        _k, p = figure(app, name)
        assert p["value"] is None and "being computed again" in p["left_out"][0]["reason"], (name, p)
        assert "Plant kWh" in p["left_out"][0]["reason"] and "mixed history" in p["left_out"][0]["reason"], p
    for k in ("chain", "ref", "pick", "next"):
        assert co[k] not in calcs.shared(app) and stored(app, co[k]) == []  # its own point; its stale values gone
    rec = calcs.state(app)["recomputing"]
    for k in ("chain", "ref", "pick", "next"):  # Next too names the mixed point it was computed from, two steps on
        assert rec[co[k]]["source"] == made["outputs"]["plant"], rec[co[k]]
    with app.pool.connection() as conn:
        assert not conn.execute("SELECT 1 FROM calc_spans WHERE calc_id IN (?, ?, ?, ?)",
                                tuple(made["chain"].values())).fetchall()
    for _ in range(3):
        tick(app)
    # each computed as far as its inputs allow: the temporary state ends for all of them (Ref and RefUse, with no
    # sound input, too: review 4 of #414), and the ordinary status line says the rest
    assert calcs.state(app)["recomputing"] == {}
    for name in ("Chain kWh", "Pick kWh", "Next kWh"):  # each computed again from the site's own sound point: shown
        _k, p = figure(app, name)
        assert p["value"] == 96.0 and calcs.RECOMPUTING not in p["says"] and not p["left_out"], (name, p)
    b = {r["target"]: r for r in calcs.bind(app, calcs.get(app, made["chain"]["next"])["definition"],
                                            made["chain"]["next"])["bound"]}["urn:site:plant"]
    assert b["inputs"]["a"]["point"] == co["chain"] and not b["problems"], b  # Chain's own output, bound as ever
    b = {r["target"]: r for r in calcs.bind(app, calcs.get(app, made["chain"]["pick"])["definition"],
                                            made["chain"]["pick"])["bound"]}["urn:site:plant"]
    assert b["inputs"]["a"]["point"] == made["outputs"]["plant"] + "/.site" and not b["problems"], b  # the sound one
    _k, p = figure(app, "Ref kWh")  # a reference to the mixed point: nothing to compute from, for good
    says = calcs.get(app, made["chain"]["ref"])["status"]["says"]
    assert p["value"] is None and calcs.RECOMPUTING not in str(p), p
    assert "Plant kWh" in says and "mixed history" in says, says  # the ordinary status line names the mixed point
    d = dashboards.save(app, {"name": "R", "tiles": [{"type": "kpi", "name": "Ref kWh"}]}, WHO)
    data = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)["tiles"][0]["data"]
    assert data["total"] is None and calcs.RECOMPUTING not in str(data), data


def test_only_a_calc_whose_input_bind_resolves_to_the_mixed_point_is_computed_again(legacy):
    """Review 3 of #414, HIGH-C: a calc is a reader of a point only if bind, by its own rules, resolved an input to
    it. UseX (mixed) carries the tags 49 sound meters and OtherX carry, but it is no site's by siteRef: All50 ({all:
    meterx}) and First (kwhx or otherx) never read it, so their figures stand with nothing said; Third, from All50 on
    another site, stands; RefUse, a reference to it, computes again and has nothing sound to compute from: no figure,
    the reason naming UseX; OtherX is untouched."""
    app, made = legacy
    assert {n: v["total"] for n, v in made["deps_before"].items()} == {
        "OtherX": 240.0, "All50": 2352.0, "First": 240.0, "RefUse": 48000.0, "Third": 2352.0}
    deps = made["deps"]
    calcs.shared(app)
    for _ in range(3):
        tick(app)
    want = {"OtherX": 240.0, "All50": 2352.0, "First": 240.0, "Third": 2352.0}
    for name, v in want.items():
        _k, p = figure(app, name)
        assert p["value"] == v and not p["left_out"] and "mixed" not in p["says"], (name, p)
        assert not p.get("without") and not p.get("cautions"), (name, p)
        c = calcs.get(app, deps[name])
        assert c["status"]["state"] in ("ok", "slow"), (name, c["status"])
        assert not c.get("recomputing") and not c.get("without"), (name, c)
    _k, p = figure(app, "RefUse")
    says = calcs.get(app, deps["RefUse"])["status"]["says"]
    assert p["value"] is None and "UseX" in says and "mixed history" in says, (p, says)
    assert not calcs.state(app)["recomputing"]  # computed as far as it can: the temporary state ended


def test_a_function_tile_with_nothing_but_points_left_out_shows_no_figure_and_no_error(legacy):
    """Review 2 of #414: a function tile whose only point is left out showed 0.00 for a sum or count (and for a
    read_all curVal sum), and an IndexError for `last`. Nothing to compute from: no figure, the LEFT OUT note."""
    app, made = legacy
    calcs.shared(app)
    use = ref(made["points"]["use"])
    own = derive_point(app, "Own2", site=ref(EAST), unit="kWh", tags={"kpi": True})
    write_v = [(own, 5.0, datetime(2026, 6, 1, tzinfo=timezone.utc), "kWh")]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, write_v)
    fns = {"f_sum": f"float(his_read(['{use}'], '{RNG}').sum().sum())",
           "f_count": f"int(his_read(['{use}'], '{RNG}').count().sum())",
           "f_last": f"float(his_read(['{use}'], '{RNG}').iloc[-1, 0])",
           "f_rows": "float(read_all('derived and kpi and dis==\"Use\"')['curVal'].sum()) "
                     "if len(read_all('derived and kpi and dis==\"Use\"')) else 0.0",
           "f_both": f"float(his_read(['{use}', '{ref(own)}'], '{RNG}').sum().sum())"}
    with app.pool.connection() as conn:
        for n, body in fns.items():
            conn.execute("INSERT INTO functions (name, code, updated_at) VALUES (?, ?, 0)",
                         (n, f"def {n}(sites=None, equips=None, range=None):\n    return {body}\n"))
    d = dashboards.save(app, {"name": "F", "tiles": [{"type": "function", "fn": n} for n in fns]}, WHO)
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng=RNG)
    got = {t["fn"]: t["data"] for t in v["tiles"]}
    for n in ("f_sum", "f_count", "f_last", "f_rows"):
        assert got[n]["kind"] == "kpi" and got[n]["total"] is None and not got[n].get("error"), (n, got[n])
        assert LEFT in got[n]["shared_by"][0], got[n]
    assert got["f_both"]["total"] == 5.0 and LEFT in got["f_both"]["shared_by"][0]  # a sound point besides: its figure
    text = dashboards.render_text(v)
    assert "error" not in text and "0.00" not in text, text


# ------------------------------------------------------------------ review 4 of #414


def _sx(app, gas_in_live: bool, gas_in_staged: bool):
    """A KPI calc over Eastfield reading the sound site meter, or Gas A/B (suspected), in its live version and in a
    version staged beside it (ready)."""
    from baler.single import calc_versions

    gas = "urn:point:derived/hq/gas-a-b"
    k = {"shape": "kpi", "fold": "sum", "unit": "kWh", "kpi": {"rollup": "sum", "better": "lower"}, "expr": "e",
         "name": "Sx", "targets": 'site and dis=="Eastfield"', "inputs": {"e": {"ref": "urn:point:haystack~2Feast~2Fkwh"}}}
    live = {**k, "inputs": {"e": {"ref": gas}}} if gas_in_live else k
    cid = calcs.save(app, live, WHO)["id"]
    for _ in range(3):
        tick(app)
    v2 = calcs.save(app, {**k, "id": cid, "expr": "e * 1", **({"inputs": {"e": {"ref": gas}}} if gas_in_staged else {})},
                    WHO)["version"]
    for _ in range(4):
        calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v2)["state"] == "ready"
    return cid, v2, gas


def test_a_point_only_a_staged_version_reads_starts_that_stage_over_and_leaves_the_live_output_alone(legacy):
    """Review 4 of #414: _definitions took staged versions as readers, so "two series" of a point only a pending
    version read deleted the LIVE output and hid it as being computed again. Only what the live version reads makes
    the live output stale; the staged version that reads it stages those targets again, and nothing else."""
    from baler.single import calc_versions

    app, _made = legacy
    cid, v2, gas = _sx(app, gas_in_live=False, gas_in_staged=True)
    out = calcs.output_uri(cid, EAST)
    before, fig = stored(app, out), figure(app, "Sx")[1]["value"]
    assert before and fig is not None
    calcs.decide(app, gas, WHO, "two", "two series")
    assert out not in calcs.state(app)["recomputing"] and stored(app, out) == before
    assert figure(app, "Sx")[1]["value"] == fig
    assert calc_versions.stage_row(app, cid, v2)["state"] == "staging"  # its stage started over
    with app.pool.connection() as conn:
        assert not conn.execute("SELECT 1 FROM calc_audit WHERE calc_id = ? AND action = 'computing again'",
                                (cid,)).fetchall()


def test_a_dependents_history_deleted_for_a_mixed_point_is_audited(legacy):
    """Review 4 of #414: _spread deleted a dependent's history with no audit row. One per calc: its targets, the
    range deleted, and the mixed point that caused it."""
    app, made = legacy
    calcs.shared(app)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT calc_id, who, detail, reason FROM calc_audit WHERE action = 'computing again'").fetchall()
    by = {r[0]: (r[1], json.loads(r[2]), r[3]) for r in rows}
    who, d, why = by[made["chain"]["chain"]]
    assert who == "the engine" and d["point"] == made["outputs"]["plant"] and d["targets"] == ["urn:site:plant"], d
    assert d["deleted"]["from"] < d["deleted"]["to"] and "mixed history" in why, d
    assert by[made["chain"]["next"]][1]["point"] == made["outputs"]["plant"]  # two steps on: the same cause


def test_an_admins_two_series_can_be_changed_to_one_and_what_was_computed_from_it_computes_again(legacy):
    """Review 4 of #414: decide "two" could not be changed (a later "one" got NotFound). An admin may say one series
    after all (audited, reason required): the point is in totals again, and the calcs computed from it while it was
    out start over again, then show the figure they had."""
    app, _made = legacy
    _cid, _v2, gas = _sx(app, gas_in_live=True, gas_in_staged=False)
    sy = calcs.save(app, {"shape": "kpi", "unit": "kWh", "kpi": {"rollup": "sum", "better": "lower"}, "name": "Sy",
                          "targets": 'site and dis=="Eastfield"', "inputs": {"e": {"all": "kpi and derived"}},
                          "fold": "expr", "expr": "result = e.sum(axis=1).resample('1D').sum()"}, WHO)["id"]
    for _ in range(3):
        tick(app)
    sy_out = calcs.output_uri(sy, EAST)
    fig, sy_fig = figure(app, "Sx")[1]["value"], figure(app, "Sy")[1]["value"]
    assert fig is not None and sy_fig is not None
    calcs.decide(app, gas, WHO, "two", "two series")
    assert figure(app, "Sx")[1]["value"] is None and gas in calcs.shared(app)
    [u] = [u for u in calcs.untracked(app) if u["id"] == ref(gas)]
    assert u["said_two"] is True
    for _ in range(3):
        tick(app)
    with pytest.raises(calcs.CalcError, match="say why"):
        calcs.decide(app, gas, WHO, "one", " ")
    without = figure(app, "Sy")[1]["value"]
    assert sy_out not in calcs.state(app)["recomputing"] and without != sy_fig  # computed without it meanwhile
    got = calcs.decide(app, gas, WHO, "one", "one meter after all")
    assert got["in_totals"] is True and gas not in calcs.shared(app) and gas in calcs.state(app)["decided"]
    # what was computed without it starts over: its values deleted, no figure until computed again (with it)
    assert sy_out in calcs.state(app)["recomputing"] and stored(app, sy_out) == []
    assert figure(app, "Sy")[1]["value"] is None
    for _ in range(3):
        tick(app)
    assert figure(app, "Sx")[1]["value"] == fig and figure(app, "Sy")[1]["value"] == sy_fig
    assert not calcs.state(app)["recomputing"]
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT action, reason FROM write_audit WHERE action LIKE 'mixed-%' AND target = ?",
                             (gas,)).fetchall()
    assert audit == [("mixed-decide-two", "two series"), ("mixed-decide-one", "one meter after all")]
    calcs.decide(app, gas, WHO, "two", "two after all")  # and back again, as ever
    assert gas in calcs.shared(app)


def test_a_mixed_point_from_the_graph_cannot_be_called_one_series(legacy):
    """Only an admin's own "two series" can be changed: a point two records wrote stays mixed."""
    app, made = legacy
    with pytest.raises(calcs.NotFound):
        calcs.decide(app, made["outputs"]["plant"], WHO, "one", "no")


# ------------------------------------------------------------------ who writes (round 5 of #414)


@pytest.mark.parametrize("path", ["page", "kpi", "tick", "decide", "note_written"])
def test_values_deleted_for_a_mixed_point_are_written_as_the_calcs_on_every_path(legacy, monkeypatch, path):
    """_spread deletes a dependent's stale values. On every path that can note a point (a page read under a viewer's
    request, a KPI read and an engine tick under no writer at all, an admin's decide, a script run's note_written)
    the delete is the calc's own: written under the writer "calc <id>", never the reader's and never nobody's, so
    it is never refused (Unattributed) and is marked for the recompute. _rehome's write (a run's values moved into a
    name's own point) is the script run's: its starter's writer."""
    app, made = legacy
    seen = []
    real_del, real_write = hist.delete_point_history, hist.write_point_values

    def deleting(conn, uri, *a, **k):
        seen.append(("delete", uri, dict(hist.WRITER.get() or {})))
        return real_del(conn, uri, *a, **k)

    def writing(conn, rows, *a, **k):
        seen.append(("write", sorted({r[0] for r in rows}), dict(hist.WRITER.get() or {})))
        return real_write(conn, rows, *a, **k)

    if path in ("decide", "note_written"):
        calcs.shared(app)  # the upgrade's noting, under the test's setup writer
        cid, _v2, gas = _sx(app, gas_in_live=True, gas_in_staged=False)
    monkeypatch.setattr(hist, "delete_point_history", deleting)
    monkeypatch.setattr(hist, "write_point_values", writing)
    tok = hist.WRITER.set(None)  # as in production: a loop's thread starts with no writer
    try:
        if path == "page":
            with hist.writer("human", "viewer@example.com"):
                calcs.shared(app)
        elif path == "kpi":
            figure(app, "Chain kWh")
        elif path == "tick":
            tick(app)
        elif path == "decide":
            with hist.writer("human", WHO):
                calcs.decide(app, gas, WHO, "two", "two series")
        else:
            code = "\n".join(f"derive_once('{n}', {DAY2.format(v=v)}, site='{ref(EAST)}', unit='kWh', "
                             "tags={'kpi': True})" for n, v in (("Gas A/B", "2.0"), ("Gas A-B", "200.0")))
            with hist.writer("machine", "job gas"):
                _console(app, code)
    finally:
        hist.WRITER.reset(tok)
    deletes = [(u, w) for kind, u, w in seen if kind == "delete"]
    want = ({made["chain_outputs"][k] for k in ("chain", "ref", "pick", "next")} if path in ("page", "kpi", "tick")
            else {calcs.output_uri(cid, EAST)})
    assert want <= {u for u, _w in deletes}, deletes
    for u, w in deletes:
        assert w.get("kind") == "machine" and w.get("actor") == f"calc {calcs.calc_of(u)}", (u, w)
    if path == "note_written":  # the values rehomed into Gas A/B's own point: the script run's
        moved = [w for kind, us, w in seen if kind == "write" and us and all(u.startswith("urn:point:derived/") for u in us)]
        assert moved and all(w.get("actor") == "job gas" for w in moved), seen


def test_an_undo_leaves_no_output_record_for_a_target_only_the_new_version_had(legacy, monkeypatch):
    """Round 5 of #414: a target only the new version has (Westbrook, here) got an output record for its swap; an
    undo put its values back to none and left the empty record. It goes, as for a refused swap; a target the old
    version has keeps its record and its values."""
    from baler.single import calc_engine, calc_versions

    app, _made = legacy
    calcs.shared(app)
    cid, _v, _gas = _sx(app, gas_in_live=False, gas_in_staged=False)
    d = calcs.get(app, cid)["definition"]
    v3 = calcs.save(app, {**d, "id": cid, "targets": "site", "replace": True}, WHO)["version"]
    _ready(app, cid, v3)
    east, west = calcs.output_uri(cid, EAST), calcs.output_uri(cid, WEST)
    before = stored(app, east)
    assert before and not record_edit.exists(app.store, west)
    real = _restage_on(monkeypatch, app, cid, v3, "urn:site:plant")  # Eastfield and Westbrook swapped, then stopped
    with pytest.raises(calc_versions.VersionError, match="2 of 4 targets are swapped"):
        calc_versions.accept(app, cid, v3, WHO)
    monkeypatch.setattr(calc_engine, "ensure_output", real)
    assert record_edit.exists(app.store, west) and stored(app, west)
    calc_versions.reject(app, cid, v3, WHO, reason="x")
    assert not record_edit.exists(app.store, west) and stored(app, west) == []
    assert record_edit.exists(app.store, east) and stored(app, east) == before


def test_an_undo_that_fails_in_the_expiry_pass_leaves_it_held_and_the_pass_goes_on(legacy, monkeypatch):
    """Round 5 of #414: an exception from undo inside stage_tick stopped that pass for every other calc. Now the
    held calc says so in the pass's result and stays held (tried again next pass); the others are expired as ever."""
    from baler.single import calc_versions

    app, _made, cid, v, cur, out, old = _held(legacy, monkeypatch)
    sx, v2, _gas = _sx(app, gas_in_live=False, gas_in_staged=False)
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE calc_stage SET created_at = 0 WHERE kind = 'pending' AND calc_id IN (?, ?)", (cid, sx))
    real = calc_versions.undo

    def fails(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(calc_versions, "undo", fails)
    got = {(r["id"], r["version"]): r for r in calc_versions.stage_tick(app, NOW.timestamp() * 1000)}
    assert got[(cid, v)]["state"] == "held" and "disk full" in got[(cid, v)]["error"], got
    assert got[(sx, v2)]["state"] == "expired", got
    with app.pool.connection() as conn:
        assert conn.execute("SELECT version FROM calc_accepting WHERE calc_id = ?", (cid,)).fetchone()[0] == v
    monkeypatch.setattr(calc_versions, "undo", real)
    calc_versions.stage_tick(app, NOW.timestamp() * 1000)
    assert calc_versions.stage_row(app, cid, v)["state"] == "expired"
    _computing(app, cid, cur, out, 48.0, old)
