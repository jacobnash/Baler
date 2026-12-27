"""Baler#414 on an install the server before it left behind: built by RUNNING that server (BASE, the last main
commit before the fix) from its own source tree (tests/legacy_calc_identity_install.py, run with PYTHONPATH on
`git archive BASE`, fetched first in a shallow clone, or on BALER_LEGACY_SRC), never by adding a graph edge or a span
by hand. Then opened by this code.

What it holds: Use, one KPI point both sites' kpi('Use', series) wrote (10 was Eastfield's, 40 Westbrook's); Snap,
one point both AHUs' derive_once wrote; Works and Plant, KPI calcs over a site and an equip of one key, both
computed into one output (the engine linked only the first, so the graph shows ONE owner); Load, one equip's
snapshot (kW) and its KPI (kWh) of the same name, two points; Own and Daily kWh, which nothing is wrong with."""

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
    assert set(now) == {pts["use"], pts["snap"], pts["gas"], outs["works"], outs["plant"]}, sorted(now)
    assert now[outs["works"]]["owners"] == ["urn:equip:works", "urn:site:works"]
    assert now[outs["plant"]]["owners"] == ["urn:equip:plant", "urn:site:plant"]
    assert now[pts["use"]]["owners"] == [EAST, WEST]
    with app.pool.connection() as conn:  # durable: a row a point, with who wrote it, as known now
        rows = dict(conn.execute("SELECT point, writers FROM mixed_points").fetchall())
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
    assert fn["total"] == 0.0 and LEFT in fn["shared_by"][0] and "total_not_trusted" not in fn, fn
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
    assert len(calcs.shared(app)) == 5


def _rows(db_path):
    import sqlite3

    c = sqlite3.connect(db_path)
    try:
        return (sorted(c.execute("SELECT point, writers, noted_at FROM mixed_points").fetchall()),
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
    assert [p for p, _w, _t in once[0]] == noted and len(noted) == 5 and once[1] != spans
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
    want = sorted({*made["points"].values(), *made["outputs"].values()} - {made["points"][k] for k in ("load", "load_kpi", "own")})
    assert said == [want, want]
    import sqlite3

    c = sqlite3.connect(db_path)
    try:
        rows = c.execute("SELECT point, COUNT(*) FROM mixed_points GROUP BY point").fetchall()
        left = {t for (t,) in c.execute("SELECT DISTINCT target FROM calc_spans")}
    finally:
        c.close()
    assert sorted(p for p, _n in rows) == want and all(n == 1 for _p, n in rows)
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


def test_two_names_one_script_wrote_into_one_point_are_found_and_left_out(legacy):
    """H4a: 'Gas A/B' and 'Gas A-B' were one point to the server before the fix (one slug). The record holds both
    names (each write added its dis), the evidence the upgrade reads: the point is in no total, and each name writes
    its own point from here on."""
    app, made = legacy
    gas = made["points"]["gas"]
    sh = calcs.shared(app)
    assert gas in sh and "Gas A-B / Gas A/B" in sh[gas]["says"] and "under 2 names" in sh[gas]["says"], sh.get(gas)
    _k, p = figure(app, "Gas A/B")  # it was 101 a day of two different things
    assert p["value"] is None and LEFT in p["left_out"][0]["reason"], p
    a = derive_point(app, "Gas A/B", site=ref(EAST), unit="kWh", tags={"kpi": True})
    b = derive_point(app, "Gas A-B", site=ref(EAST), unit="kWh", tags={"kpi": True})
    assert len({a, b, gas}) == 3 and stored(app, gas) == [1.0, 100.0]


def test_a_read_while_another_writer_holds_the_lock_still_leaves_every_mixed_point_out(legacy, monkeypatch):
    """L1: the noting waits briefly for the write lock; held by another writer, the read goes on with the mixed points
    left out of its totals (nothing noted, nothing memoised) and notes them on a later read."""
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
        calcs.bind(app, calcs.get(app, made["calcs"]["plant"])["definition"], made["calcs"]["plant"])
        with app.pool.connection() as conn:
            assert "sharedBy" in hist.output_marks(conn, [made["points"]["use"]])[made["points"]["use"]]
    finally:
        holder.rollback()
        holder.close()
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM mixed_points").fetchone()[0] == 0  # not noted while held
    app.__dict__.pop("_outputs_state", None)
    assert len(calcs.shared(app)) == 5
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM mixed_points").fetchone()[0] == 5
