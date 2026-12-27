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
        ar = subprocess.run(["git", "-C", str(ROOT), "archive", BASE], capture_output=True, check=False)
        if ar.returncode:  # a shallow clone (CI's): fetch that one commit
            subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "--depth=1", "origin", BASE], capture_output=True,
                           timeout=300, check=False)
            ar = subprocess.run(["git", "-C", str(ROOT), "archive", BASE], capture_output=True, check=False)
        if ar.returncode:
            pytest.skip(f"no {BASE} in this checkout to build the legacy install from (or set BALER_LEGACY_SRC)")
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
    assert set(now) == {pts["use"], pts["snap"], outs["works"], outs["plant"]}, sorted(now)
    assert now[outs["works"]]["owners"] == ["urn:equip:works", "urn:site:works"]
    assert now[outs["plant"]]["owners"] == ["urn:equip:plant", "urn:site:plant"]
    assert now[pts["use"]]["owners"] == [EAST, WEST]
    with app.pool.connection() as conn:  # durable: a row a point, with who wrote it, as known now
        rows = dict(conn.execute("SELECT point, writers FROM mixed_points WHERE cleared_at IS NULL").fetchall())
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

def test_only_an_admins_word_clears_it_accepted_as_one_owners_or_discarded(legacy):
    app, made = legacy
    use, snap = made["points"]["use"], made["points"]["snap"]
    calcs.shared(app)
    with pytest.raises(calcs.CalcError, match="reason"):
        calcs.clear_mixed(app, use, "accept", WHO, "", EAST)
    with pytest.raises(calcs.CalcError, match="owner is one of"):
        calcs.clear_mixed(app, use, "accept", WHO, "checked with the site", "urn:equip:haystack:east:ahu-3")
    with pytest.raises(calcs.CalcError, match="accept .* or discard"):
        calcs.clear_mixed(app, use, "forget", WHO, "x")
    got = calcs.clear_mixed(app, use, "accept", WHO, "Westbrook never ran the job: all of it is Eastfield's", EAST)
    assert got["cleared"] == "accept" and got["accepted"] == EAST
    assert use not in calcs.shared(app) and owners(app, use) == [EAST] and stored(app, use) == [10.0, 40.0]
    k, p = figure(app, "Use")
    assert {r["dis"]: r["value"] for r in k["sites"]} == {"Eastfield": 50.0} and p["value"] == 50.0 and p["left_out"] == []
    assert derive_point(app, "Use", site=ref(EAST), unit="kWh", tags={"kpi": True}) == use  # Eastfield's again
    assert derive_point(app, "Use", site=ref(WEST), unit="kWh", tags={"kpi": True}) != use
    assert use not in calcs.shared(app), "noted again by the writer it was cleared for"
    got = calcs.clear_mixed(app, snap, "discard", WHO, "nobody can say whose it was")
    assert stored(app, snap) == [] and snap not in calcs.shared(app)
    assert app.backend.read_filter(f"id==@{ref(snap)}", 1), "the point stays"
    with pytest.raises(calcs.NotFound):
        calcs.clear_mixed(app, snap, "discard", WHO, "again")
    with app.pool.connection() as conn:
        audit = conn.execute("SELECT who, action, target, reason FROM write_audit WHERE action LIKE 'mixed-%' ORDER BY ts").fetchall()
        rows = conn.execute("SELECT point, cleared_by, cleared_how, accepted FROM mixed_points WHERE cleared_at IS NOT NULL "
                            "ORDER BY point").fetchall()
    assert [(a[1], a[2]) for a in audit] == [("mixed-accept", use), ("mixed-discard", snap)] and all(a[0] == WHO and a[3] for a in audit)
    assert sorted(tuple(r) for r in rows) == sorted([(use, WHO, "accept", EAST), (snap, WHO, "discard", None)])


def test_an_accepted_calc_output_is_its_one_targets_again(legacy):
    app, made = legacy
    cid, out = made["calcs"]["plant"], made["outputs"]["plant"]
    calcs.shared(app)
    calcs.clear_mixed(app, out, "accept", WHO, "the boiler was added by mistake", "urn:site:plant")
    bound = {r["target"]: r["output"] for r in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]}
    assert bound == {"urn:site:plant": out, "urn:equip:plant": out + "/.equip"}
    assert owners(app, out) == ["urn:site:plant"]
    _k, p = figure(app, "Plant kWh")
    assert p["value"] == 96.0 and p["left_out"] == []


# ------------------------------------------------------------------ H3: what a site-limited caller is told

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
    # the clear route: admins only
    body = {"point": "@" + ref(snap), "how": "discard", "reason": "nobody can say whose"}
    assert call("operator", "POST", "/calcs/mixed/clear", body).status_code == 403
    assert call("viewer", "POST", "/calcs/mixed/clear", body).status_code == 403
    assert stored(app, snap) == [1.0, 2.0]
    assert call("admin", "POST", "/calcs/mixed/clear", {**body, "reason": ""}).status_code == 400
    done = call("admin", "POST", "/calcs/mixed/clear", body)
    assert done.status_code == 200 and done.json()["cleared"] == "discard" and stored(app, snap) == []
    assert call("admin", "POST", "/calcs/mixed/clear", body).status_code == 404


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

def test_a_function_or_chart_tile_over_a_mixed_point_says_so_beside_the_figure(legacy):
    app, made = legacy
    calcs.shared(app)
    snap = ref(made["points"]["snap"])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO functions (name, code, updated_at) VALUES ('snap_total', ?, 0)",
                     ("def snap_total(sites=None, equips=None, range=None):\n"
                      + f"    return float(his_read(['{snap}'], '2026-06-01').sum().sum())\n",))
    d = dashboards.save(app, {"name": "F", "tiles": [{"type": "function", "fn": "snap_total"},
                                                     {"type": "chart", "filter": "derived and dis==\"Snap\"", "by": "point"}]}, "admin")
    v = dashboards.view(app, dashboards.get(app, d["id"]), rng="2026-06-01")
    fn, chart = (t["data"] for t in v["tiles"])
    assert fn["total"] == 3.0 and fn["total_not_trusted"] == fn["shared_by"] and LEFT in fn["shared_by"][0], fn
    [s] = chart["series"]
    assert LEFT in s["shared_by"] and chart["shared_by"] == [s["shared_by"]], chart
    text, page = dashboards.render_text(v), dashboards.render_html(v)
    assert "3.00 NOT TRUSTED" in text and "NOT TRUSTED (mixed history): " + LEFT in text and "MIXED HISTORY: " + LEFT in text, text
    assert "not trusted" in page and "NOT TRUSTED (mixed history)" in page and "MIXED HISTORY" in page
    js = (ROOT / "src/baler/single/static/app.js").read_text()  # the screen: the same marks, beside the figure and the series
    for needle in ("d.total_not_trusted", "s.shared_by", "Not trusted (mixed history): ", "(mixed history)"):
        assert needle in js, needle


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
    assert len(calcs.shared(app)) == 4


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
    assert [p for p, _w, _t in once[0]] == noted and len(noted) == 4 and once[1] != spans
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
            assert sorted(x.split(" (")[0] for x in data["no_figure"]) == ["Eastfield", "Westbrook"], data["no_figure"]
            assert all(LEFT in x for x in data["no_figure"]), data["no_figure"]
            assert "no figure: " in dashboards.render_text(v) and LEFT in dashboards.render_html(v)
        else:
            [row] = data["rows"]
            page = {x["site"]: x for x in k["sites"]}[row["site"]]
            assert row["value"] is not None and data["counted"] == 1 and page["value"] is not None, data
            assert LEFT in data["rollup_says"], data["rollup_says"]
