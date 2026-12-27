"""Every surface, found by walking them, shows a calc output's marks and a KPI's members as the one function says
(review 6 of 3e44df3, HIGH-1 and HIGH-2).

The walk calls every GET route the app registers and every Haystack op (as the code-route walker finds them:
test_single_code_route_walker._route_keys), with each query a route may take filled with the probe's ids, plus the
writes that show data (a Haystack read, nav and hisRead posted as grids, single and batch; the console; a
dashboard's report by email). The probe dashboard has a tile of every type (dashboards.TILE_TYPES: a new type
fails here until it is added).

  - untrusted (HIGH-2): a legacy calc that folds °F by sum (1680 °F a day, saved before the never-sum check).
    Every response that shows 1680 carries the mark (notTrusted, "not trusted").
  - membership (HIGH-1): a 5eb0259 "Meter kWh a day" install after its library upgrade. No response gives the
    KPI's total or a day's figure with the dropped meter's output added, and every response naming that output
    says it is retired.

Each walk also checks it reached the surfaces it is about, so a walk that sees nothing passes nothing."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import timedelta
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import test_single_calc_library_upgrade as UPG
import test_single_kpis as K
from test_single_code_route_walker import _route_keys
from test_single_routes import _examples

from baler import haystack_api as ha
from baler.single import calcs, dashboards

PW = "correct-horse-9"


def _serve(app, mp):
    from baler import mailer
    from baler.single.app import make_server

    mails: list = []
    mp.setattr(mailer, "send", lambda *a, **k: mails.append(a))
    app.accounts.create_user("admin@example.com", PW, "admin")
    mp.setattr(app.accounts, "hold", lambda h, email=None: 0)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}, timeout=30)
    return srv, base, {"Authorization": "Bearer " + tok.json()["token"]}, mails


def _dashboard(app, kpi: str, flt: str, extra: tuple = (), rng: str = "pastWeek") -> int:
    tiles = [*extra, {"type": "kpi", "title": "k sum", "name": kpi, "fold": "sum", "rollup": "sum"},
             {"type": "kpi", "title": "k last", "name": kpi},
             {"type": "chart", "title": "c point", "filter": flt, "interval": "1day", "by": "point"},
             {"type": "chart", "title": "c site", "filter": flt, "interval": "1day"},
             {"type": "table", "title": "t", "filter": flt, "columns": ["dis", "curVal"]},
             {"type": "function", "title": "f", "fn": "probe_table"},
             {"type": "alarms", "title": "a"}, {"type": "faults", "title": "fa"}, {"type": "energy", "title": "e"}]
    assert {t["type"] for t in tiles} == set(dashboards.TILE_TYPES), "a tile type the walk doesn't show"
    return dashboards.save(app, {"name": "Probe", "tiles": tiles, "report_to": "nobody@example.invalid",
                                 "range": rng}, "admin@example.com")["id"]


def _walk(app, base, h, mails, env) -> list[tuple[str, str]]:
    """(what was called, what came back: status, headers and body) for every surface."""
    ref, rng = "@" + env["ref"], env["rng"]
    queries = ["", f"?range={rng}", f"?id={quote(ref)}", f"?id={quote(ref)}&range={rng}",
               f"?filter={quote(env['filter'])}", f"?kpi={quote(env['kpi'])}&range={rng}",
               f"?point={quote(env['topic'])}", f"?point={quote(env['topic'])}&start=0",
               f"?navId={quote('@' + env['site'])}", f"?calc={env['cid']}", f"?site={quote(env['site_uri'])}&range={rng}",
               f"?target={quote(env['site_uri'])}&at={env['at']}",
               f"?target={quote(env['site_uri'])}&start={env['at'] - 2 * 86_400_000}&end={env['at'] + 86_400_000}"]
    first = {"/calcs": env["cid"], "/dashboards": env["did"], "/script/functions": "probe_table"}
    out = []

    def call(m, path, **kw):
        heads = {**h, "Accept": kw.pop("accept", "application/json"), **kw.pop("headers", {})}
        r = requests.request(m, base + path, headers=heads, timeout=180, **kw)
        out.append((f"{m} {path}", f"{r.status_code} {json.dumps(dict(r.headers))} {r.text}"))

    for m, t in sorted(k for k in _route_keys(app) if k[0] == "GET" and k != ("GET", "/api/close")):  # not the session's end
        key = next((k for k in sorted(first, key=len, reverse=True) if t.startswith(k + "/")), None)
        tt = t.replace("{n}" if "{n}" in t else "{id}", str(first[key]), 1) if key else t
        for path in _examples(tt.replace("{n}", "1")):
            for q in queries:
                call("GET", path + q)
    grid = lambda rows: {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": k} for k in rows[0]],
                         "rows": rows}
    hj = {"Content-Type": "application/json"}
    call("POST", "/api/read", headers=hj, data=json.dumps(grid([{"filter": env["filter"]}])))
    call("POST", "/api/read", headers=hj, data=json.dumps(grid([{"id": {"_kind": "ref", "val": env["ref"]}}])))
    call("POST", "/api/nav", headers=hj, data=json.dumps(grid([{"navId": {"_kind": "ref", "val": env["site"]}}])))
    call("POST", "/api/hisRead", headers=hj, data=json.dumps(grid([{"id": {"_kind": "ref", "val": env["ref"]},
                                                                     "range": rng}])))
    batch = {**grid([{"id": {"_kind": "ref", "val": i}} for i in (env["ref"], env["other"])]),
             "meta": {"ver": "3.0", "range": rng}}  # batch: the range in the meta, one id row per point
    call("POST", "/api/hisRead", headers=hj, data=json.dumps(batch))
    out[-1] = ("POST /api/hisRead batch", out[-1][1])
    call("GET", f"/api/read?filter={quote(env['filter'])}", accept="text/zinc")
    for code in (f"read_all({env['filter']!r})", f"his_read(read_all({env['filter']!r}), {rng!r})"):
        call("POST", "/script/run", json={"code": code})
    call("POST", f"/dashboards/{env['did']}/send", json={})
    out += [("email", json.dumps(m, default=str)) for m in mails]
    if os.environ.get("BALER_WALK_DUMP"):  # what each call answered, to read when the walk fails
        with open(os.environ["BALER_WALK_DUMP"] + "." + env["kpi"].split()[0], "w") as f:
            f.write("\n".join(f"{k} :: {t[:3000]}" for k, t in out))
    return out


# ------------------------------------------------------------------ HIGH-2: untrusted, marked at the source

@pytest.fixture
def untrusted_probe(tmp_path, monkeypatch):
    from baler.haystack_import import import_records
    from baler.single.app import App

    monkeypatch.setattr(K._kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in K.RECS], "site")
    K.write_history(app)
    with monkeypatch.context() as m:
        m.setattr(calcs, "no_sum", lambda *a, **k: None)  # as saved before the check
        cid = calcs.save(app, K.kpi_calc("Legacy pct", unit="°F", inputs={"e": "zone and temp"}, targets="site"),
                         K.WHO)["id"]
        K.run(app)
    out = calcs.output_uri(cid, "urn:equip:haystack:site:s4")
    other = "urn:point:haystack/site/s4.t"
    yield app, {"cid": cid, "ref": ha.uri_to_ref(out), "other": ha.uri_to_ref(other), "rng": K.RNG,
                "filter": 'kpi and dis=="Legacy pct"', "kpi": "Legacy pct", "topic": out[len("urn:point:"):],
                "site": "s4", "site_uri": "urn:equip:haystack:site:s4",
                "at": int((K.D0 + timedelta(days=1, hours=12)).timestamp() * 1000)}
    app.close()


TOTAL_FN = ("def legacy_total(sites=None, equips=None, range=None):\n"
            "    pts = read_all('kpi and dis==\"Legacy pct\"')\n"
            "    return float(his_read(list(pts['id']), range).sum().sum())\n")


def _probe_fn(base, h):
    code = ("def probe_table(sites=None, equips=None, range=None):\n"
            "    return read_all('kpi and point')[['id', 'dis', 'curVal']]\n")
    for name, c in (("probe_table", code), ("legacy_total", TOTAL_FN)):
        r = requests.post(base + "/script/functions", headers=h, json={"name": name, "code": c}, timeout=60)
        assert r.status_code == 200, r.text


def test_every_surface_that_shows_an_untrusted_figure_carries_the_mark(untrusted_probe, monkeypatch):
    app, env = untrusted_probe
    srv, base, h, mails = _serve(app, monkeypatch)
    try:
        _probe_fn(base, h)
        # a function tile's bare total over the output (6720: four days of 1680), as an admin's code may make one
        env["did"] = _dashboard(app, env["kpi"], env["filter"], ({"type": "function", "title": "total",
                                                                  "fn": "legacy_total"},), env["rng"])
        seen = _walk(app, base, h, mails, env)
    finally:
        srv.shutdown()
    shows = [(k, t) for k, t in seen if _shows(t, {"1680", "1,680", "6720", "6,720", "1680.0", "6720.0"})]
    unmarked = sorted({k for k, t in shows if "not trusted" not in t.lower() and "notTrusted" not in t})
    assert not unmarked, unmarked
    where = {k.split("?")[0] for k, _t in shows}
    reached = {"GET /api/read", "POST /api/read", "POST /api/hisRead", "POST /api/hisRead batch", "GET /api/hisRead",
               "GET /ingest/history",
               f"GET /dashboards/{env['did']}/data", f"GET /dashboards/{env['did']}/report", "POST /script/run",
               "email", "GET /calcs/1/explain", "GET /tagging/point"}
    assert reached <= where, sorted(reached - where)


# ------------------------------------------------------------------ HIGH-1: one membership, from the binding

@pytest.fixture
def membership_probe(tmp_path, monkeypatch):
    from test_single_kpi_membership import upgraded_install

    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp_path / "a", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in UPG.RECS], "site")
    with app.pool.connection() as conn:
        for uri, step in (("urn:point:haystack/site/m1.kwh", 1.0), ("urn:point:haystack/site/m1.tkwh", 0.5)):
            hist.write_point_values(conn, [(uri, v, t, "kWh") for t, v in UPG._reg(step)])
    cid, orphan = upgraded_install(app)
    with app.pool.connection() as conn:
        tt, vv = hist.read_arrays(conn, orphan)
    days = {}
    for t, v in zip(tt.tolist(), vv.tolist()):
        d = UPG.datetime.fromtimestamp(t / 1000, UPG.Z).date().isoformat()
        if d in UPG.WHOLE:
            days[d] = days.get(d, 0) + v
    assert days and all(v > 0 for v in days.values()), days  # its history stays
    view = UPG._view(app)
    rng = f"{UPG.D0.date().isoformat()}..{(UPG.D0 + timedelta(days=UPG.DAYS - 1)).date().isoformat()}"
    yield app, {"cid": cid, "ref": ha.uri_to_ref(orphan), "other": ha.uri_to_ref(calcs.output_uri(
                cid, "urn:equip:haystack:site:m1.m")), "rng": rng, "filter": "kpi and point", "kpi": "Meter kWh a day", "topic": orphan[len("urn:point:"):], "site": "m1",
                "site_uri": "urn:equip:haystack:site:m1", "at": int((UPG.D0 + timedelta(days=1, hours=12)).timestamp() * 1000),
                "right": (sum(view.values()), max(view.values())),
                # with the orphan added: the range's total, its rate a day, the last day's figure
                "wrong": (sum(view.values()) + sum(days.values()), (sum(view.values()) + sum(days.values())) / len(view),
                          view[max(view)] + days[max(days)])}
    app.close()


def _figures(x: float) -> set[str]:
    return {f"{x:g}", f"{x:.1f}", f"{x:,.1f}", f"{x:,.0f}", f"{x:,g}", f"{x:.2f}"}


def _shows(text: str, figures: set[str]) -> bool:
    """A figure as a number of its own: not inside an epoch or another number, a random id (a watchId's hex token,
    a dashboard's UUID) or a response's byte count."""
    text = re.sub(r"(?<![0-9A-Za-z])(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|(?=[0-9a-f]*[a-f])[0-9a-f]{12,})"
                  r'(?![0-9A-Za-z])|"Content-Length": "\d+"', " ", text)
    return any(re.search(r"(?<![\d.,])" + re.escape(f) + r"(?![\d]|[.,]\d)", text) for f in figures)


def test_every_kpi_surface_counts_the_binding_and_names_the_orphan_retired(membership_probe, monkeypatch):
    app, env = membership_probe
    srv, base, h, mails = _serve(app, monkeypatch)
    try:
        _probe_fn(base, h)
        env["did"] = _dashboard(app, env["kpi"], env["filter"], rng=env["rng"])
        seen = _walk(app, base, h, mails, env)
    finally:
        srv.shutdown()
    bad = set().union(*map(_figures, env["wrong"]))
    # the console's summary adds up whatever cells a script returned (here every kpi point's history, the orphan's
    # with it): no KPI total. It names the orphan retired, as checked below.
    added = sorted({k for k, t in seen if _shows(t, bad) and k != "POST /script/run"})
    assert not added, (added, bad)
    named = [(k, t) for k, t in seen if env["ref"] in t or quote(env["ref"]) in t]
    # the tagging CSV is the model's round-trip file (types, markers, units: what the import reads back), no
    # figures or members: its columns stay those the import takes
    unsaid = sorted({k for k, t in named if "retired" not in t and not k.startswith("GET /tagging/csv")})
    assert not unsaid, unsaid
    right = set().union(*map(_figures, env["right"]))
    totals = {k.split("?")[0] for k, t in seen if env["kpi"] in t and _shows(t, right)}
    reached = {"GET /kpis", f"GET /dashboards/{env['did']}/data", f"GET /dashboards/{env['did']}/report", "email"}
    assert reached <= totals, sorted(reached - totals)
    assert {k.split("?")[0] for k, _t in named} >= {"GET /api/read", "POST /api/read", "POST /script/run"}, named


# ------------------------------------------------------------------ HIGH-B: a console result carries its marks

def test_every_console_tile_kind_and_report_channel_carries_the_marks(untrusted_probe, monkeypatch):
    """Each tile kind the dashboard program runs (dashboards.TILE_TYPES less the server's own tiles), alone on a
    dashboard over the untrusted output, through each report channel that runs it: the view's data, the report's
    HTML (the page printed to PDF), its text, and the email (review 7 of 12b4e6d, HIGH-B)."""
    import time

    from baler import mailer

    app, env = untrusted_probe
    with app.pool.connection() as conn:
        conn.execute("INSERT OR REPLACE INTO functions (name, code, doc, updated_at, updated_by) VALUES (?,?,?,?,?)",
                     ("legacy_total", TOTAL_FN, None, time.time(), K.WHO))
    kinds = {"kpi": {"name": env["kpi"], "fold": "sum"},
             "chart": {"filter": env["filter"], "interval": "1day", "fold": "sum"},
             "table": {"filter": env["filter"], "columns": ["dis", "curVal"]},
             "function": {"fn": "legacy_total"}}
    assert set(kinds) == set(dashboards.TILE_TYPES) - set(dashboards.SERVER_TILES), "a console tile kind not walked"
    mails: list = []
    monkeypatch.setattr(mailer, "send", lambda *a, **k: mails.append(a))
    missing = []
    for kind, extra in kinds.items():
        d = dashboards.save(app, {"name": kind, "report_to": "nobody@example.invalid", "range": env["rng"],
                                  "tiles": [{"type": kind, "title": kind, **extra}]}, K.WHO)
        v = dashboards.view(app, dashboards.get(app, d["id"]), rng=env["rng"])
        mails.clear()
        dashboards.send_report(app, dashboards.get(app, d["id"]))
        channels = {"data": json.dumps(v["tiles"][0]["data"], default=str), "html": dashboards.render_html(v),
                    "text": dashboards.render_text(v), "email": json.dumps(mails, default=str)}
        for ch, text in channels.items():
            if kind == "kpi":  # a KPI tile shows the KPI page's figure: none, with the mark that says why (#412)
                if _shows(text, {"1680", "1,680", "6720", "6,720", "1680.0", "6720.0"}):
                    missing.append((kind, ch, "a figure the KPI page refuses is shown"))
                elif "not trusted" not in text.lower():
                    missing.append((kind, ch, "unmarked"))
            elif not _shows(text, {"1680", "1,680", "6720", "6,720", "1680.0", "6720.0"}):
                if ch in ("data", "html"):  # every other kind shows its figure there (the text has no chart's points)
                    missing.append((kind, ch, "the figure isn't there"))
            elif "not trusted" not in text.lower():
                missing.append((kind, ch, "unmarked"))
    assert not missing, missing


# ------------------------------------------------------------------ HIGH-A: switched off, and deleted

@pytest.fixture
def shared_probe(tmp_path, monkeypatch):
    """Calc A covers S1 and S2, calc B S3, both of "Shared"; B ran four days, then the others two more."""
    from test_single_kpi_switched_off import LATER, RNG6, _shared, _two_more_days

    from baler.haystack_import import import_records
    from baler.single import kpis
    from baler.single.app import App

    monkeypatch.setattr(K._kpis, "_doubtful_energy", lambda *a, **k: None, raising=False)
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in K.RECS], "site")
    K.write_history(app)
    a, b = _shared(app)

    def env_for(rng):
        out = calcs.output_uri(b, "urn:equip:haystack:site:s3")
        return {"cid": b, "ref": ha.uri_to_ref(out), "other": ha.uri_to_ref(calcs.output_uri(
                a, "urn:equip:haystack:site:s1")), "rng": rng, "filter": 'kpi and dis=="Shared"', "kpi": "Shared",
                "topic": out[len("urn:point:"):], "site": "s3", "site_uri": "urn:equip:haystack:site:s3",
                "at": int((K.D0 + timedelta(days=1, hours=12)).timestamp() * 1000)}

    yield app, a, b, env_for, (LATER, RNG6, _two_more_days, kpis)
    app.close()


def _kpi_walk(app, env, monkeypatch, wrong: set, says: str, mark: str, mark_where: set):
    srv, base, h, mails = _serve(app, monkeypatch)
    try:
        _probe_fn(base, h)
        env["did"] = _dashboard(app, env["kpi"], env["filter"], rng=env["rng"])
        seen = _walk(app, base, h, mails, env)
    finally:
        srv.shutdown()
    # no KPI surface totals what it must not (the console's summary adds a script's cells: no KPI total)
    bad = set().union(*map(_figures, wrong))
    added = sorted({k for k, t in seen if env["kpi"] in t and _shows(t, bad) and k != "POST /script/run"})
    assert not added, (added, bad)
    # and none reads "all N sites computed" over a site it left out
    clean = sorted({k for k, t in seen if env["kpi"] in t and re.search(r"all \d+ sites? computed", t)})
    assert not clean, clean
    # every total says why a site is out of it: the page, every(), the tile, the report and the email
    totals = {k.split("?")[0] for k, t in seen if env["kpi"] in t and says in t}
    reached = {"GET /kpis", f"GET /dashboards/{env['did']}/data", f"GET /dashboards/{env['did']}/report", "email"}
    assert reached <= totals, sorted(reached - totals)
    # the output's own figures carry its mark wherever they are named
    named = [(k, t) for k, t in seen if env["ref"] in t or quote(env["ref"]) in t]
    unsaid = sorted({k for k, t in named if mark not in t and not k.startswith("GET /tagging/csv")})
    assert not unsaid, unsaid
    assert {k.split("?")[0] for k, _t in named} >= mark_where, sorted(mark_where - {k.split("?")[0] for k, _ in named})


def test_every_kpi_surface_leaves_a_stale_switched_off_figure_out_and_says_so(shared_probe, monkeypatch):
    app, _a, b, env_for, (later, rng6, two_more, kpis) = shared_probe
    calcs.switch(app, b, False, K.WHO, reason="probe")
    two_more(app)
    k = kpis.kpi(app, "Shared", rng6, now=later)
    with_s3 = sum(s["value"] for s in k["sites"])
    assert k["portfolio"]["value"] < with_s3, k["portfolio"]  # S3 is shown, not totalled
    _kpi_walk(app, env_for(rng6), monkeypatch, {with_s3}, "switched off (stale)", "switched off (stale)",
              {"GET /api/read", "POST /api/read", "POST /api/hisRead", "POST /script/run"})


def test_every_kpi_surface_names_a_deleted_calcs_site(shared_probe, monkeypatch):
    app, _a, b, env_for, _rest = shared_probe
    calcs.delete(app, b, K.WHO, force=True, reason="probe")
    _kpi_walk(app, env_for(K.RNG), monkeypatch, set(), "calc deleted", "retired",
              {"GET /api/read", "POST /api/read", "POST /script/run"})


def test_a_random_id_is_not_read_as_a_figure(shared_probe, monkeypatch):
    """The walk's responses carry random ids: a watchSub's watchId (24 hex digits) beside the output it names, and
    the probe dashboard's UUID beside the KPI. One that holds "672" between letters or dashes (about 1 in 700 a
    watchSub, 1 in 1000 a UUID) is not the stale total 672. Pinned here: a watchId failed the full suite at random
    (suite-trio-02d6074), and a UUID can fail the membership walk the same way (its 144 and 432)."""
    from types import SimpleNamespace

    import openhay

    monkeypatch.setattr(openhay, "random_token", lambda n: "c12986efa672f90f9be42b90"[:2 * n])
    monkeypatch.setattr(dashboards, "uuid", SimpleNamespace(uuid4=lambda: "ffccce71-a672-454d-b144-6b19590d98af"))
    test_every_kpi_surface_leaves_a_stale_switched_off_figure_out_and_says_so(shared_probe, monkeypatch)
    assert _shows('"val": 672.0', {"672.0"}) and _shows("672kWh", {"672"}) and _shows("t 6,720 ", {"6,720"})
    for text in ('"watchId": "w-c12986efa672f90f9be42b90"', '"watchId": "w-672af90f9be42b90c12986ef"',
                 '"/dashboards/ffccce71-a672-454d-b144-6b19590d98af/data"', '"Content-Length": "672"'):
        assert not _shows(text, _figures(672.0) | _figures(144)), text
