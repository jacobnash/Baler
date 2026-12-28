"""Which routes run code, for whom (code doors, todo/codedoors-item8.md "Which routes run code").

Every sandboxed run execs the top level of every saved function (runner._run), so a saved function whose top level
makes a data call no program makes (`read_all('walkerMarker')`) proves that a run happened: the server answers
that call (script.Console._call) on the thread of the request that started the run, where script.STARTED_BY says
who started it. The walk calls every route the app registers, and every Haystack op, as a viewer and as an
operator, with refuse mode off (warn), and records who ran code through which route.

CLASSIFIED holds every route with the roles whose request runs code through it (an empty tuple: it doesn't). The
walk fails if a route runs code for a role it doesn't list, if a listed route no longer does, or if a route isn't
classified. Then, in refuse mode with a layer missing, every listed route runs nothing for either role.

Runs a request makes as the engine (work the engine would do anyway, e.g. a tag change's recompute) are seen too,
started by no one: they are listed in ENGINE_INLINE."""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import test_single_calcs_params as P
from test_single_doorprobe import _without_namespace
from test_single_routes import _examples

from baler import haystack_api as ha
from baler.single import script

PW = "correct-horse-9"
ROLES = ("viewer", "operator")
MARKER = "walkerMarker"
CODE = (f"try:\n    read_all('{MARKER}')\nexcept Exception:\n    pass\n\n\n"
        "def walker_marker(sites=None, equips=None, range=None):\n    return 1\n")
BOTH = ("viewer", "operator")
OP = ("operator",)

# every route and Haystack op: the roles whose request runs code through it (sandboxed workers)
# (the walk's own finding, checked by hand: see todo/codedoors-item8.md)
CLASSIFIED: dict[tuple[str, str], tuple[str, ...]] = {
    ('GET', '/alarms'): (),
    ('GET', '/analysis/cycling'): (),
    ('GET', '/analysis/oscillation'): (),
    ('GET', '/api/about'): (),
    ('GET', '/api/defs'): (),
    ('GET', '/api/filetypes'): (),
    ('GET', '/api/formats'): (),
    ('GET', '/api/hisRead'): (),
    ('GET', '/api/hisWrite'): (),
    ('GET', '/api/libs'): (),
    ('GET', '/api/nav'): (),
    ('GET', '/api/ops'): (),
    ('GET', '/api/read'): (),
    ('GET', '/api/watchPoll'): (),
    ('GET', '/api/watchSub'): (),
    ('GET', '/api/watchUnsub'): (),
    ('GET', '/auth/api-keys'): (),
    ('GET', '/auth/audit'): (),
    ('GET', '/auth/changes'): (),
    ('GET', '/audit'): (),
    ('GET', '/audit.csv'): (),
    ('GET', '/audit/forwarding'): (),
    ('POST', '/audit/forwarding/test'): (),
    ('GET', '/system'): (),
    ('POST', '/system/update-check'): (),
    ('GET', '/auth/users/{id}/access'): (),
    ('POST', '/auth/users/{id}/end-access'): (),
    ('GET', '/security'): (),
    ('GET', '/security.csv'): (),
    ('GET', '/auth/sessions'): (),
    ('DELETE', '/auth/sessions/{id}'): (),
    ('GET', '/auth/me'): (),
    ('GET', '/auth/setup'): (),
    ('GET', '/docs/api'): (),
    ('GET', '/docs/api.json'): (),
    ('GET', '/auth/users'): (),
    ('GET', '/calcs'): (),
    ('GET', '/calcs/(untracked|storage|deleted|audit|capacity|hints)'): (),
    ('GET', '/calcs/library'): (),
    ('GET', '/calcs/{n}'): (),
    ('GET', '/calcs/{n}/(versions|diff|params|params/audit|explain|quality|audit|runs)'): BOTH,  # explain: recomputes a sample
    ('GET', '/calcs/{n}/versions/{n}'): (),
    ('GET', '/calendar'): (),
    ('GET', '/connectors'): (),
    ('GET', '/connectors/audit'): (),
    ('GET', '/connectors/bacnet/api/announced'): (),
    ('GET', '/connectors/bacnet/api/bacnet/network'): (),
    ('GET', '/connectors/bacnet/api/connections'): (),
    ('GET', '/connectors/bacnet/api/connections/{id}/alarms'): (),
    ('GET', '/connectors/bacnet/api/connections/{id}/schedules'): (),
    ('GET', '/connectors/bacnet/api/devices'): (),
    ('GET', '/connectors/bacnet/api/jobs'): (),
    ('GET', '/connectors/bacnet/api/jobs/{id}'): (),
    ('GET', '/connectors/bacnet/api/modbus/connections'): (),
    ('GET', '/connectors/bacnet/api/status'): (),
    ('GET', '/connectors/sources'): (),
    ('GET', '/dashboards'): (),
    ('GET', '/dashboards/_/(choices|kpis)'): (),
    ('GET', '/dashboards/{id}'): (),
    ('GET', '/dashboards/{id}/(data|report)'): BOTH,  # every tile that runs in a worker
    ('GET', '/energy'): BOTH,  # the energy program, per site
    ('GET', '/energy/(tariffs|baseline)'): BOTH,  # baseline, once its parameters are good (a bad one: 400, no code)
    ('GET', '/faults'): (),
    ('GET', '/findings'): (),
    ('GET', '/findings/{n}'): (),
    ('POST', '/findings'): (),
    ('PATCH', '/findings/{n}'): (),
    ('POST', '/findings/{n}/(ack|assign|fixed|verify|wontfix|reopen|snooze|unsnooze|recompute)'): (),
    ('POST', '/findings/{n}/send'): (),
    ('GET', '/findings/{n}/links'): (),
    ('GET', '/findings/{n}/links/{n}/message'): (),
    ('POST', '/findings/{n}/links/{n}/revoke'): (),
    ('GET', '/findings/export.xlsx'): (),
    ('GET', '/findings/export.pdf'): (),
    ('GET', '/findings/logo'): (),
    ('POST', '/findings/logo'): (),
    ('DELETE', '/findings/logo'): (),
    ('GET', '/f/{id}'): (),
    ('POST', '/f/{id}/ack'): (),
    ('POST', '/f/{id}/fixed'): (),
    ('GET', '/morning'): (),
    ('GET', '/morning/notes'): (),
    ('POST', '/morning/notes'): (),
    ('POST', '/morning/notes/{n}/dismiss'): (),
    ('GET', '/health'): (),
    ('GET', '/history/loads'): (),
    ('GET', '/points/list'): (),
    ('GET', '/ingest/history'): (),
    ('GET', '/jobs'): (),
    ('GET', '/jobs/{id}/runs'): (),
    ('GET', '/energy/shutdown'): BOTH,  # the energy program, for the sites closed between its dates
    ('GET', '/energy/measured'): (),
    ('GET', '/reports/committee'): BOTH,
    ('GET', '/energy/compare'): BOTH,  # as /energy/baseline, for many sites
    ('GET', '/energy/budget'): BOTH,
    ('POST', '/energy/budget'): (),
    ('GET', '/reports/savings'): BOTH,  # as /energy/baseline, once its parameters are good
    ('GET', '/energy/open'): (),
    ('POST', '/energy/open'): (),
    ('DELETE', '/energy/open/{n}'): (),
    ('GET', '/evidence'): (),
    ('GET', '/evidence/report'): (),
    ('POST', '/evidence/notes'): (),
    ('GET', '/export/readings.csv'): (),
    ('GET', '/export/all.zip'): (),
    ('GET', '/kpis'): BOTH,  # an energy KPI checks its sites' metered energy with the energy program (trust-fix f)
    ('GET', '/kpis/peak'): BOTH,  # energy.coincident
    ('GET', '/notify/log'): (),
    ('GET', '/notify/targets'): (),
    ('GET', '/records/edits'): (),
    ('GET', '/records/search'): (),
    ('GET', '/records/templates'): (),
    ('GET', '/records/units'): (),
    ('GET', '/records/summary'): (),
    ('GET', '/records/faults'): (),
    ('GET', '/contacts'): (),
    ('GET', '/site-groups'): (),
    ('GET', '/inspections'): (),
    ('GET', '/rules'): (),
    ('GET', '/rules/library'): (),
    ('GET', '/rules/packs'): (),
    ('GET', '/schedules'): (),
    ('GET', '/schedules/writes'): (),
    ('GET', '/script/confinement'): (),
    ('GET', '/script/functions'): (),
    ('GET', '/script/reference'): (),
    ('GET', '/settings'): (),
    ('GET', '/settings/audit'): (),
    ('GET', '/sources'): (),
    ('GET', '/sources/{id}/report'): (),
    ('GET', '/tagging/changes'): (),
    ('GET', '/tagging/csv'): (),
    ('GET', '/tagging/equip'): (),
    ('GET', '/tagging/equips'): (),
    ('GET', '/tagging/export'): (),
    ('GET', '/tagging/export-model'): (),
    ('GET', '/tagging/import-report'): (),
    ('GET', '/tagging/picklist'): (),
    ('GET', '/tagging/point'): (),
    ('GET', '/tagging/saved-templates'): (),
    ('GET', '/tagging/sites'): (),
    ('GET', '/tagging/suggestions/stats'): (),
    ('GET', '/tagging/templates'): (),
    ('GET', '/tagging/validate'): (),
    ('GET', '/tagging/workbench'): (),
    ('GET', '/tls'): (),
    ('GET', '/ui'): (),
    ('GET', '/ui/.*'): (),
    ('GET', '/weather'): (),
    ('GET', '/weather/site'): (),
    ('GET', '/writes'): (),
    ('GET', '/writes/(sites|active|audit)'): (),
    ('GET', '/writes/in-hand'): (),
    ('PATCH', '/auth/users/{id}'): (),
    ('PATCH', '/connectors/bacnet/api/connections/{id}'): (),
    ('PATCH', '/connectors/bacnet/api/connections/{id}/credential'): (),
    ('PATCH', '/connectors/bacnet/api/devices/{id}'): (),
    ('PATCH', '/connectors/bacnet/api/modbus/connections/{id}'): (),
    ('PATCH', '/connectors/bacnet/api/modbus/connections/{id}/credential'): (),
    ('PATCH', '/connectors/bacnet/api/write(/.*)?'): (),
    ('PATCH', '/records'): (),
    ('PATCH', '/settings'): (),
    ('POST', '/alarms/{n}/ack'): (),
    ('POST', '/api/about'): (),
    ('POST', '/api/defs'): (),
    ('POST', '/api/filetypes'): (),
    ('POST', '/api/formats'): (),
    ('POST', '/api/hisRead'): (),
    ('POST', '/api/hisWrite'): (),
    ('POST', '/api/libs'): (),
    ('POST', '/api/nav'): (),
    ('POST', '/api/ops'): (),
    ('POST', '/api/read'): (),
    ('POST', '/api/watchPoll'): (),
    ('POST', '/api/watchSub'): (),
    ('POST', '/api/watchUnsub'): (),
    ('POST', '/auth/api-keys'): (),
    ('POST', '/auth/login'): (),
    ('POST', '/auth/password'): (),
    ('POST', '/auth/setup'): (),
    ('POST', '/auth/users'): (),
    ('POST', '/auth/users/{id}/password'): (),
    ('POST', '/calcs'): (),
    ('POST', '/calcs/bind'): (),
    ('POST', '/calcs/test'): (),
    ('POST', '/calcs/deleted/{n}/restore'): (),
    ('POST', '/calcs/mixed/acknowledge'): (),
    ('POST', '/calcs/mixed/decide'): (),
    ('POST', '/calcs/library/{id}'): (),
    ('POST', '/calcs/{n}/(check|params|judge-again|switch)'): (),
    ('POST', '/calcs/{n}/versions/{n}/(accept|reject|rollback)'): (),
    ('POST', '/calendar'): (),
    ('POST', '/connectors/bacnet'): (),
    ('POST', '/connectors/bacnet/api/connections'): (),
    ('POST', '/connectors/bacnet/api/discover'): (),
    ('POST', '/connectors/bacnet/api/discover/routers'): (),
    ('POST', '/connectors/bacnet/api/jobs'): (),
    ('POST', '/connectors/bacnet/api/learn'): (),
    ('POST', '/connectors/bacnet/api/modbus/connections'): (),
    ('POST', '/connectors/bacnet/api/modbus/discover'): (),
    ('POST', '/connectors/bacnet/api/modbus/test-read'): (),
    ('POST', '/connectors/bacnet/api/schedules'): (),
    ('POST', '/connectors/bacnet/api/write(/.*)?'): (),
    ('POST', '/connectors/bacnet/retry/{id}'): (),
    ('POST', '/connectors/map'): (),
    ('POST', '/connectors/sources'): (),
    ('POST', '/connectors/sources/test'): (),
    ('POST', '/connectors/sources/{id}/(poll|browse|pin)'): (),
    ('POST', '/dashboards'): (),
    ('POST', '/dashboards/{id}/send'): OP,  # the report, sent now
    ('POST', '/energy/(tariffs|sites|limits)'): (),
    ('GET', '/writes/keys'): (),  # command keys (admins): list, issue, revoke; no code runs
    ('POST', '/writes/keys'): (),
    ('POST', '/writes/keys/revoke'): (),
    ('POST', '/ingest'): (),
    ('POST', '/ingest/ingest'): (),
    ('POST', '/jobs'): (),
    ('POST', '/jobs/{id}/run'): (),
    ('POST', '/notify/targets'): (),
    ('POST', '/notify/targets/{id}/test'): (),
    ('POST', '/periods/{n}/mute'): (),
    ('POST', '/records'): (),
    ('POST', '/records/bulk'): (),
    ('POST', '/records/from-template'): (),
    ('POST', '/records/copy-site'): (),
    ('POST', '/contacts'): (),
    ('POST', '/site-groups'): (),
    ('POST', '/inspections'): (),
    ('POST', '/inspections/{n}/done'): (),
    ('POST', '/records/templates'): (),
    ('POST', '/rules'): (),
    ('POST', '/rules/history-test'): (),
    ('POST', '/rules/library/{id}'): (),
    ('POST', '/rules/packs/apply'): (),
    ('POST', '/rules/to-calcs'): (),
    ('POST', '/rules/{id}/(test|run|backfill)'): (),
    ('POST', '/schedules'): (),
    ('POST', '/schedules/revert'): (),
    ('POST', '/script/axon'): (),
    ('POST', '/script/functions'): (),
    ('POST', '/script/run'): (),
    ('POST', '/sources'): (),
    ('POST', '/history/loads'): (),
    ('POST', '/points/list'): (),
    ('POST', '/points/list/match'): (),
    ('POST', '/sources/test'): (),
    ('POST', '/sources/{id}/(run|pin)'): (),
    ('POST', '/tagging/apply'): (),
    ('POST', '/tagging/csv'): (),
    ('POST', '/tagging/equips-from-pattern'): (),
    ('POST', '/tagging/like'): (),
    ('POST', '/tagging/move'): (),
    ('POST', '/tagging/pattern'): (),
    ('POST', '/tagging/preview'): (),
    ('POST', '/tagging/reapply'): (),
    ('POST', '/tagging/refs-table'): (),
    ('POST', '/tagging/saved-templates'): (),
    ('POST', '/tagging/suggestions/reject'): (),
    ('POST', '/tagging/template-apply'): (),
    ('POST', '/tagging/undo'): (),
    ('POST', '/weather/sites'): (),
    ('POST', '/weather/sync'): (),
    ('POST', '/writes'): (),
    ('POST', '/writes/default'): (),
    ('POST', '/writes/sites'): (),
    ('DELETE', '/auth/api-keys/{id}'): (),
    ('DELETE', '/auth/users/{id}'): (),
    ('DELETE', '/calcs/{n}'): (),
    ('DELETE', '/calendar/{n}'): (),
    ('DELETE', '/connectors/bacnet/api/connections/{id}'): (),
    ('DELETE', '/connectors/bacnet/api/modbus/connections/{id}'): (),
    ('DELETE', '/connectors/bacnet/api/write(/.*)?'): (),
    ('DELETE', '/connectors/sources/{id}'): (),
    ('DELETE', '/dashboards/{id}'): (),
    ('DELETE', '/energy/tariffs/{id}'): (),
    ('DELETE', '/ingest/history'): (),
    ('DELETE', '/jobs/{id}'): (),
    ('DELETE', '/notify/targets/{id}'): (),
    ('DELETE', '/records'): (),
    ('DELETE', '/records/templates/{id}'): (),
    ('DELETE', '/contacts/{n}'): (),
    ('DELETE', '/site-groups/{n}'): (),
    ('DELETE', '/inspections/{n}'): (),
    ('DELETE', '/rules/{id}'): (),
    ('DELETE', '/script/functions/{id}'): (),
    ('DELETE', '/sources/{id}'): (),
    ('DELETE', '/weather/sites/{id}'): (),
    ('POST', '/auth/logout'): (),
    ('GET', '/api/close'): (),
    ('POST', '/api/close'): (),
}


def _route_keys(app) -> set[tuple[str, str]]:
    keys = {(m, t) for m, prefix, _fn, _p, templates in app.routes for t in (templates or (prefix,))}
    for name, _doc in ha.OPS:
        keys |= {("GET", f"/api/{name}"), ("POST", f"/api/{name}")}
    return keys


@pytest.fixture(scope="module")
def walk(tmp_path_factory):
    from baler import mailer
    from baler.haystack_import import import_records
    from baler.single import calcs, compare, dashboards, energy
    from baler.single.app import App, make_server

    mp = pytest.MonkeyPatch()
    _without_namespace(mp)  # a layer missing, so refuse mode refuses
    sent = []
    mp.setattr(mailer, "send", lambda *a, **k: sent.append(a))  # a dashboard's report: nothing leaves
    app = App(tmp_path_factory.mktemp("walker") / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in P.RECS], "site")
    cid = P.offset(app)
    site, point = "urn:equip:haystack:site:s1", P.uri("s1.ahu1.dat")
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES ('r1', 'too warm', 'point', "
                     "'False', 0)")
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                     ("r1", point, "too warm", "warning", time.time() - 3600))
        alarm = conn.execute("SELECT id FROM alarms").fetchone()[0]
    t = energy.save_tariff(app, {"name": "Flat"})
    energy.assign(app, site, t["id"])
    compare.set_budget(app, {"site": site, "year": int(time.strftime("%Y")), "kwh": 1}, None)
    for email, role in (("admin@example.com", "admin"), ("viewer@example.com", "viewer"),
                        ("operator@example.com", "operator")):
        app.accounts.create_user(email, PW, role)  # the first admin has the code grant
    mp.setattr(app.accounts, "hold", lambda h, email=None: 0)  # many refusals from one address
    mp.setattr(app.accounts, "note_bad_token", lambda h: None)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": PW}, timeout=30).json()["token"]
        return {"Authorization": f"Bearer {tok}"}

    admin = login("admin@example.com")
    r = requests.post(base + "/script/run", headers=admin, timeout=120, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='UTC').floor('h'), periods=3, freq='h')\n"
        "for _, s in read_all('site').iterrows():\n"
        "    kpi('Energy use', pd.Series([1.0, 2.0, 3.0], index=idx), site=s, unit='kWh')\n")})
    assert r.json().get("ok"), r.text
    job = requests.post(base + "/jobs", headers=admin, timeout=60,
                        json={"name": "j", "schedule": "every 1day", "code": "result = 1"}).json()["id"]
    # the marker: a saved function whose top level makes a data call only it makes (saved last: setup ran none)
    r = requests.post(base + "/script/functions", headers=admin, timeout=60,
                      json={"name": "walker_marker", "code": CODE})
    assert r.status_code == 200, r.text
    tiles = [{"type": "function", "fn": "walker_marker"},
             {"type": "table", "title": "AHUs", "filter": "ahu", "columns": ["dis"]},
             {"type": "kpi", "title": "E", "name": "Energy use", "fold": "last", "rollup": "sum"},
             {"type": "alarms", "title": "A"}, {"type": "energy", "title": "kWh"}]
    did = dashboards.save(app, {"name": "Walk", "tiles": tiles, "report_to": "nobody@example.invalid"},
                          "admin")["id"]
    assert calcs.get(app, cid)

    today = time.strftime("%Y-%m-%d")  # a closure, for the shutdown check to read
    assert requests.post(base + "/calendar", headers=admin, timeout=30, json=[{"site": site, "from": today, "to": today, "kind": "closed"}]).ok
    seen: list = []
    real = script.Console._call

    def spy(self, req, claims):
        if MARKER in json.dumps(req, default=str):
            who = script.STARTED_BY.get()
            seen.append("engine" if who is None else who.get("role") or "anonymous")
        return real(self, req, claims)

    mp.setattr(script.Console, "_call", spy)
    yield {"app": app, "base": base, "login": login, "admin": admin, "seen": seen, "cid": cid, "did": did,
           "job": job, "alarm": alarm, "site": site, "point": point, "tariff": t["id"]}
    srv.shutdown()
    app.close()
    mp.undo()


def _paths(env, t: str) -> list[str]:
    """Concrete paths for a template, with real ids where it takes one."""
    first = {"/calcs": env["cid"], "/alarms": env["alarm"], "/periods": env["alarm"], "/dashboards": env["did"],
             "/jobs": env["job"], "/rules": "r1", "/energy/tariffs": env["tariff"],
             "/script/functions": "walker_marker"}
    key = next((k for k in sorted(first, key=len, reverse=True) if t.startswith(k + "/")), None)
    if key is not None:
        t = t.replace("{n}" if "{n}" in t else "{id}", str(first[key]), 1)
    return _examples(t.replace("{n}", "1"))


def _query(env) -> str:
    ref = quote("@" + ha.uri_to_ref(env["point"]))
    return (f"?target=s1.ahu1&at={P.ms(2)}&range=pastWeek&site={quote(env['site'])}&point={quote(env['point'])}"
            f"&id={ref}&filter=point&calc={env['cid']}&version=1")


def _bodies(env, m: str, t: str) -> list:
    """{} and, where one is known, a valid body (the routes' own tests')."""
    point = env["point"]
    known = {
        ("POST", "/tagging/apply"): {"ops": [{"op": "move", "id": point, "equip": "urn:equip:haystack:site:s1.ahu2"}]},
        ("POST", "/tagging/preview"): {"ops": [{"op": "tags", "id": point, "set": {"walkTest": True}}]},
        ("POST", "/dashboards"): {"name": "w2", "tiles": [{"type": "table", "filter": "ahu", "columns": ["dis"]}]},
        ("POST", "/periods/{n}/mute"): {"reason": "x", "until": "2099-01-01T00:00:00Z"},
        ("PATCH", "/records"): {"id": point, "set": {"walkTest": True}},
        ("POST", "/ingest"): [{"point": point, "value": 61.0}],
        ("POST", "/jobs/{id}/run"): {},
    }
    return [{}] + ([known[(m, t)]] if (m, t) in known else [])


def _call(env, h, m: str, path: str, body):
    data = json.dumps(body)
    return requests.request(m, env["base"] + path, headers={**h, "Content-Type": "application/json",
                                                          "Accept": "application/json"}, data=data, timeout=180)


def _walk_one(env, tokens, m, t) -> tuple[set, set]:
    """Who ran code through (m, t): the roles, and whether the engine ran inline."""
    from baler.single import energy

    energy._MEMO.clear()  # figures another route has just worked out would be reused, and this one look as if it ran nothing
    roles, engine = set(), False
    for role in ROLES:
        for path in _paths(env, t):
            queries = ("", "?range=pastWeek", _query(env)) if m == "GET" else ("",)  # routes refuse unknown params
            if m == "GET" and path in ("/energy/baseline", "/energy/compare", "/reports/savings"):  # runs code only once its parameters are good
                queries += (f"?site={quote(env['site'])}&baseline=pastWeek",)
            if path == "/energy/shutdown":
                queries += (time.strftime("?from=%Y-%m-%d&to=%Y-%m-%d"),)
            for q, body in ((q, b) for q in queries for b in _bodies(env, m, t)):
                env["seen"].clear()
                _call(env, tokens[role], m, path + q, body)
                roles |= {role for x in env["seen"] if x == role}
                if any(x not in ("engine", role) for x in env["seen"]):
                    roles.add("other: " + ",".join(sorted(set(env["seen"]))))
                engine |= "engine" in env["seen"]
    return roles, engine


# a session's end (logout, Haystack's close): walked last, each with fresh sessions
ENDS_SESSION = (("POST", "/auth/logout"), ("GET", "/api/close"), ("POST", "/api/close"))


def _order(keys) -> list:
    """Reads and writes, then deletes, then what ends a session."""
    rest = [k for k in keys if k not in ENDS_SESSION]
    return sorted(k for k in rest if k[0] != "DELETE") + sorted(k for k in rest if k[0] == "DELETE") + [
        k for k in ENDS_SESSION if k in keys]


# routes whose request may run code as the engine (script.as_engine): a tag change's recompute (tagchanges.refresh)
ENGINE_INLINE = {("POST", f"/tagging/{r}") for r in ("apply", "undo", "reapply", "move", "template-apply", "csv",
                                                     "equips-from-pattern", "refs-table", "pattern", "like")}


def test_refuse_runs_nothing_through_a_listed_route_for_either_role(walk):
    env = walk
    r = requests.patch(env["base"] + "/settings", headers=env["admin"], json={"code_confinement": "refuse"},
                       timeout=30)
    assert r.status_code == 200, r.text
    try:
        tokens = {r: env["login"](f"{r}@example.com") for r in ROLES}
        listed = sorted(k for k, roles in CLASSIFIED.items() if roles and k[0] != "DELETE")
        assert listed
        ran = []
        for m, t in listed:
            got, _ = _walk_one(env, tokens, m, t)
            if got:
                ran.append(f"{m} {t}: ran for {sorted(got)}")
        assert not ran, "\n".join(ran)
    finally:
        requests.patch(env["base"] + "/settings", headers=env["admin"], json={"code_confinement": "warn"},
                       timeout=30)


def test_every_route_is_classified_and_runs_code_only_for_whom_it_says(walk):
    env, app = walk, walk["app"]
    keys = _route_keys(app)
    assert sorted(keys - set(CLASSIFIED)) == [], "classify these in CLASSIFIED: who runs code through them"
    assert sorted(set(CLASSIFIED) - keys) == [], "no longer routes: take them out of CLASSIFIED"
    tokens = {r: env["login"](f"{r}@example.com") for r in ROLES}
    wrong, engine = [], set()
    for m, t in _order(keys):
        if (m, t) in ENDS_SESSION:  # each ends the caller's session: a fresh one first
            tokens = {r: env["login"](f"{r}@example.com") for r in ROLES}
        got, inline = _walk_one(env, tokens, m, t)
        if inline:
            engine.add((m, t))
        if got != set(CLASSIFIED[(m, t)]):
            wrong.append(f"{m} {t}: runs code for {sorted(got)}, classified {sorted(CLASSIFIED[(m, t)])}")
    assert not wrong, "\n".join(wrong)
    assert engine <= ENGINE_INLINE, sorted(engine - ENGINE_INLINE)


def test_a_malformed_baseline_request_is_refused_before_any_code_runs(walk):
    """The walker found GET /energy/baseline ran the energy job, then answered 400 about its parameters."""
    from urllib.parse import quote

    viewer = walk["login"]("viewer@example.com")
    site = quote(walk["site"], safe="")
    bad = ["", f"?site={site}", "?baseline=2026-01-01..2026-06-30",
           "?site=urn%3Aequip%3Ahaystack%3Asite%3Anowhere&baseline=2026-01-01..2026-06-30",
           f"?site={site}&baseline=2026-06-30..2026-01-01"]
    for q in bad:
        walk["seen"].clear()
        r = _call(walk, viewer, "GET", "/energy/baseline" + q, None)
        assert r.status_code in (400, 404), (q, r.status_code, r.text)
        assert walk["seen"] == [], (q, walk["seen"])
    walk["seen"].clear()
    _call(walk, viewer, "GET", f"/energy/baseline?site={site}&baseline=pastWeek", None)
    assert walk["seen"], "a well-formed request runs the energy job (the control)"
