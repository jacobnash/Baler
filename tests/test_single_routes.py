"""Every route answers only the full paths it names (QA step 3, severe 1).

Handlers read their ids by position, and the router once handed them any path under their prefix:
DELETE /calcs/5/versions/2 deleted calc 2, and DELETE /auth/api-keys/<key>/x would have revoked
<key>. These walk every registered route and send near-miss paths with each destructive method,
and assert each is refused with 404 or 405 and that nothing in the database changed."""

from __future__ import annotations

import hashlib
import re
import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calcs

app = P.app
DESTRUCTIVE = ("DELETE", "PUT", "PATCH", "POST")


def _examples(template: str) -> list[str]:
    """Concrete paths a route's template answers: {n} as 2, {id} as x2, each alternative of a group."""
    t = template.replace("{n}", "2").replace("{id}", "x2").replace(".*", "index.html").replace(")?", ")")
    m = re.search(r"\(([^()]*)\)", t)
    if not m:
        return [t]
    return [p for alt in m.group(1).split("|") for p in _examples(t[:m.start()] + alt + t[m.end():])]


def _near_misses(routes) -> set[str]:
    paths = set()
    every = {e for r in routes for t in (r[4] or (r[1],)) for e in _examples(t)}
    for r in routes:
        prefix = r[1]
        for e in (e for t in (r[4] or (r[1],)) for e in _examples(t)):
            paths |= {e + "/extra", e + "/2", e + "//", e.rstrip("/") + "/5/2", prefix + "5/" + e[len(prefix):]
                      if e.startswith(prefix) else e + "/5"}
        # another resource's path that ends in an id, sent under this prefix (DELETE /calcs/5/versions/2)
        paths |= {x for x in every if x.startswith(prefix) and prefix.endswith("/")}
    return paths


def _declared(a, method: str, path: str) -> bool:
    """A path some route of this method names: judged from the declarations, not the router under test."""
    return any(m == method and (any(p.fullmatch(path) for p in pats) if pats else path == prefix)
               for m, prefix, _fn, pats, _t in a.routes)


def _snapshot(a) -> str:
    h = hashlib.sha256()
    with a.pool.connection() as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        for n in names:
            # but the record of the refusal itself: a connector path Baler doesn't pass on is audited
            but = " WHERE event != 'change refused'" if n == "auth_audit" else ""
            for row in conn.execute(f'SELECT * FROM "{n}"{but}').fetchall():
                h.update(repr((n, tuple(row))).encode())
    return h.hexdigest()


@pytest.fixture
def served(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    ids = [calcs.save(app, {**P.OFFSET, "name": f"Offset {k}"}, P.WHO)["id"] for k in range(6)]
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    t = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"})
    s = requests.Session()
    s.headers.update({"Authorization": "Bearer " + t.json()["token"], "Content-Type": "application/json"})
    try:
        yield app, base, s, ids
    finally:
        srv.shutdown()


def test_every_prefix_route_names_its_full_paths(app):
    for m, prefix, _fn, pats, templates in app.routes:
        assert bool(pats) == prefix.endswith("/"), (m, prefix)
        assert all(app.find(m, e) is not None for t in templates for e in _examples(t)), (m, prefix)


def test_near_miss_paths_are_refused_and_change_nothing(served):
    a, base, s, _ = served
    misses = sorted(_near_misses(a.routes))
    assert len(misses) > 150
    sent = 0
    for path in misses:
        for method in DESTRUCTIVE:
            if _declared(a, method, path):
                continue  # a real route of that method (e.g. /calcs/2/params)
            before = _snapshot(a)
            r = s.request(method, base + path, data="{}")
            write = path.startswith("/connectors/bacnet/api/write")  # refused by name: "commands go through ..."
            assert r.status_code in ((403, 405) if write else (404, 405)), (method, path, r.status_code, r.text[:200])
            if r.status_code == 405:
                assert r.headers["Allow"] and method not in r.headers["Allow"]
            assert _snapshot(a) == before, (method, path)
            sent += 1
    assert sent > 600


def test_deleting_a_version_path_leaves_the_calc_its_number_names(served):
    a, base, s, ids = served
    hi, lo = ids[4], ids[1]
    r = s.delete(f"{base}/calcs/{hi}/versions/{lo}")
    assert r.status_code == 405 and "GET" in r.headers["Allow"]
    assert calcs.get(a, lo) is not None and calcs.get(a, hi) is not None


def test_revoking_a_key_needs_its_exact_path(served):
    a, base, s, _ = served
    _, key = a.accounts.create_api_key("probe", "viewer", "admin@example.com")
    for near in (f"/auth/api-keys/x/{key['id']}", f"/auth/api-keys/{key['id']}/x", f"/auth/api-keys//{key['id']}"):
        assert s.delete(base + near).status_code == 404, near
    assert next(k for k in a.accounts.list_api_keys() if k["id"] == key["id"])["revoked_at"] is None
    assert s.delete(f"{base}/auth/api-keys/{key['id']}").status_code == 200


def test_a_malformed_calc_id_is_a_404_not_the_list(served):
    _, base, s, _ = served
    for bad in ("abc", "1x", "-1", "99999999999", "1.5", "%201", "abc/versions", "1x/diff", "x/explain", "2/nope"):
        r = s.get(f"{base}/calcs/{bad}")
        assert r.status_code == 404, bad
    assert isinstance(s.get(f"{base}/calcs").json(), list)


def test_an_unknown_method_is_a_405_where_the_path_exists(served):
    _, base, s, ids = served
    r = s.put(f"{base}/calcs/{ids[0]}", data="{}")
    assert r.status_code == 405 and set(r.headers["Allow"].split(", ")) == {"GET", "DELETE"}


# ------------------------------------------------------------------ who may call what
# Every registered route and the least role it answers (QA step 3: the path audit and the access audit are one
# test now). "public": no login; "never": refused to every role (commands go through guarded writes). A new
# route fails test_every_route_is_in_the_access_table until it is added here with its role.
ACCESS = {
    ("POST", "/script/run"): "code",
    ("POST", "/script/axon"): "admin",
    ("GET", "/script/confinement"): "admin",
    ("GET", "/script/reference"): "admin",
    ("GET", "/script/functions"): "viewer",
    ("POST", "/script/functions"): "code",
    ("DELETE", "/script/functions/{id}"): "admin",
    ("GET", "/rules"): "viewer",
    ("POST", "/rules"): "code",
    ("DELETE", "/rules/{id}"): "admin",
    ("POST", "/rules/to-calcs"): "code",
    ("POST", "/rules/history-test"): "code",  # runs code not saved (#611)
    ("POST", "/rules/{id}/(test|run|backfill)"): "admin",
    ("GET", "/alarms"): "viewer",
    ("POST", "/alarms/{n}/ack"): "operator",
    ("GET", "/calcs/(untracked|storage|deleted|audit|capacity|hints)"): "viewer",
    ("GET", "/calcs/{n}"): "viewer",
    ("GET", "/calcs/{n}/(versions|diff|params|params/audit|explain|quality|audit|runs)"): "viewer",
    ("GET", "/calcs/{n}/versions/{n}"): "viewer",
    ("GET", "/calcs"): "viewer",
    ("POST", "/calcs/bind"): "admin",
    ("POST", "/calcs/test"): "code",  # runs code not saved (#611)
    ("POST", "/calcs/mixed/acknowledge"): "admin",
    ("POST", "/calcs/mixed/decide"): "admin",
    ("POST", "/periods/{n}/mute"): "operator",
    ("GET", "/findings"): "viewer",
    ("POST", "/findings"): "operator",
    ("GET", "/findings/{n}"): "viewer",
    ("PATCH", "/findings/{n}"): "operator",
    ("POST", "/findings/{n}/(ack|assign|fixed|verify|wontfix|reopen|snooze|unsnooze|recompute)"): "operator",
    ("POST", "/findings/{n}/send"): "operator",
    ("GET", "/findings/{n}/links"): "operator",
    ("GET", "/findings/{n}/links/{n}/message"): "operator",
    ("POST", "/findings/{n}/links/{n}/revoke"): "operator",
    ("GET", "/findings/export.xlsx"): "viewer",
    ("GET", "/findings/export.pdf"): "viewer",
    ("GET", "/findings/logo"): "viewer",
    ("POST", "/findings/logo"): "admin",
    ("DELETE", "/findings/logo"): "admin",
    ("GET", "/f/{id}"): "public",
    ("POST", "/f/{id}/ack"): "public",
    ("POST", "/f/{id}/fixed"): "public",
    ("GET", "/morning"): "viewer",
    ("GET", "/morning/notes"): "viewer",
    ("POST", "/morning/notes"): "operator",
    ("POST", "/morning/notes/{n}/dismiss"): "operator",
    ("POST", "/calcs/{n}/(check|params|judge-again|switch)"): "admin",
    ("GET", "/settings"): "viewer",
    ("GET", "/settings/audit"): "admin",
    ("PATCH", "/settings"): "admin",
    ("POST", "/calcs/deleted/{n}/restore"): "code",
    ("POST", "/calcs/{n}/versions/{n}/(accept|reject|rollback)"): "code",
    ("POST", "/calcs"): "code",
    ("DELETE", "/calcs/{n}"): "admin",
    ("GET", "/analysis/oscillation"): "viewer",
    ("GET", "/analysis/cycling"): "viewer",
    ("GET", "/faults"): "viewer",
    ("GET", "/energy/shutdown"): "viewer",
    ("GET", "/energy/measured"): "viewer",
    ("GET", "/reports/committee"): "viewer",
    ("GET", "/energy/compare"): "viewer",
    ("GET", "/energy/budget"): "viewer",
    ("POST", "/energy/budget"): "admin",
    ("GET", "/reports/savings"): "viewer",
    ("GET", "/energy/open"): "viewer",
    ("POST", "/energy/open"): "admin",
    ("DELETE", "/energy/open/{n}"): "admin",
    ("GET", "/evidence"): "viewer",
    ("GET", "/evidence/report"): "viewer",
    ("POST", "/evidence/notes"): "operator",
    ("GET", "/export/readings.csv"): "viewer",
    ("GET", "/export/all.zip"): "admin",
    ("GET", "/calcs/library"): "viewer",
    ("POST", "/calcs/library/{id}"): "admin",
    ("GET", "/rules/library"): "viewer",
    ("POST", "/rules/library/{id}"): "admin",
    ("GET", "/rules/packs"): "viewer",
    ("POST", "/rules/packs/apply"): "admin",
    ("GET", "/tagging/sites"): "viewer",
    ("GET", "/tagging/point"): "viewer",
    ("GET", "/tagging/picklist"): "viewer",
    ("GET", "/tagging/templates"): "viewer",
    ("POST", "/tagging/preview"): "viewer",
    ("GET", "/tagging/changes"): "viewer",
    ("GET", "/tagging/export"): "viewer",
    ("GET", "/tagging/validate"): "viewer",
    ("GET", "/tagging/import-report"): "viewer",
    ("GET", "/tagging/export-model"): "viewer",
    ("POST", "/tagging/pattern"): "operator",
    ("POST", "/tagging/like"): "operator",
    ("POST", "/tagging/apply"): "operator",
    ("POST", "/tagging/undo"): "operator",
    ("POST", "/tagging/reapply"): "operator",
    ("GET", "/tagging/equips"): "viewer",
    ("GET", "/tagging/workbench"): "viewer",
    ("GET", "/tagging/equip"): "viewer",
    ("POST", "/tagging/suggestions/reject"): "operator",
    ("GET", "/tagging/suggestions/stats"): "admin",
    ("GET", "/tagging/saved-templates"): "viewer",
    ("GET", "/tagging/csv"): "viewer",
    ("POST", "/tagging/equips-from-pattern"): "operator",
    ("POST", "/tagging/move"): "operator",
    ("POST", "/tagging/saved-templates"): "operator",
    ("POST", "/tagging/template-apply"): "operator",
    ("POST", "/tagging/refs-table"): "operator",
    ("POST", "/tagging/csv"): "operator",
    ("POST", "/records"): "operator",
    ("PATCH", "/records"): "operator",
    ("DELETE", "/records"): "admin",  # deliberate: was operator until 2026-12-24 (config delete)
    ("POST", "/records/bulk"): "operator",
    ("GET", "/records/edits"): "viewer",
    ("GET", "/records/search"): "viewer",
    ("GET", "/records/units"): "viewer",
    ("GET", "/records/summary"): "viewer",
    ("GET", "/records/faults"): "viewer",
    ("POST", "/records/copy-site"): "operator",
    ("GET", "/contacts"): "viewer",
    ("POST", "/contacts"): "operator",
    ("DELETE", "/contacts/{n}"): "operator",
    ("GET", "/site-groups"): "viewer",
    ("POST", "/site-groups"): "viewer",
    ("DELETE", "/site-groups/{n}"): "viewer",
    ("GET", "/inspections"): "viewer",
    ("POST", "/inspections"): "operator",
    ("POST", "/inspections/{n}/done"): "operator",
    ("DELETE", "/inspections/{n}"): "admin",
    ("GET", "/records/templates"): "viewer",
    ("POST", "/records/templates"): "operator",
    ("DELETE", "/records/templates/{id}"): "operator",
    ("POST", "/records/from-template"): "operator",
    ("GET", "/jobs"): "viewer",
    ("GET", "/jobs/{id}/runs"): "viewer",
    ("POST", "/jobs"): "code",
    ("POST", "/jobs/{id}/run"): "admin",
    ("DELETE", "/jobs/{id}"): "admin",
    ("GET", "/notify/targets"): "admin",
    ("POST", "/notify/targets"): "admin",
    ("POST", "/notify/targets/{id}/test"): "admin",
    ("DELETE", "/notify/targets/{id}"): "admin",
    ("GET", "/notify/log"): "admin",
    ("GET", "/weather"): "viewer",
    ("GET", "/weather/site"): "viewer",
    ("POST", "/weather/sites"): "admin",
    ("DELETE", "/weather/sites/{id}"): "admin",
    ("POST", "/weather/sync"): "admin",
    ("GET", "/sources"): "admin",
    ("POST", "/sources"): "admin",
    ("POST", "/sources/test"): "admin",
    ("GET", "/history/loads"): "viewer",
    ("GET", "/points/list"): "viewer",
    ("POST", "/points/list"): "operator",
    ("POST", "/points/list/match"): "operator",
    ("POST", "/history/loads"): "admin",
    ("POST", "/sources/{id}/(run|pin)"): "admin",
    ("GET", "/sources/{id}/report"): "admin",
    ("DELETE", "/sources/{id}"): "admin",
    ("GET", "/calendar"): "viewer",
    ("POST", "/calendar"): "operator",
    ("DELETE", "/calendar/{n}"): "operator",
    ("GET", "/energy"): "viewer",
    ("GET", "/energy/(tariffs|baseline)"): "viewer",
    ("GET", "/kpis"): "viewer",
    ("GET", "/kpis/peak"): "viewer",
    ("POST", "/energy/(tariffs|sites|limits)"): "admin",
    ("DELETE", "/energy/tariffs/{id}"): "admin",
    ("GET", "/dashboards"): "viewer",
    ("GET", "/dashboards/_/(choices|kpis)"): "viewer",
    ("GET", "/dashboards/{id}"): "viewer",
    ("GET", "/dashboards/{id}/(data|report)"): "viewer",
    ("POST", "/dashboards"): "operator",
    ("POST", "/dashboards/{id}/send"): "operator",
    ("DELETE", "/dashboards/{id}"): "operator",
    ("POST", "/writes"): "operator",
    ("POST", "/writes/default"): "admin",
    ("POST", "/writes/sites"): "admin",
    ("GET", "/writes"): "viewer",
    ("GET", "/writes/(sites|active|audit)"): "viewer",
    ("GET", "/writes/in-hand"): "viewer",
    ("GET", "/writes/keys"): "admin",  # the keys Baler signs Windrow commands with (baler.single.command_keys)
    ("POST", "/writes/keys"): "admin",
    ("POST", "/writes/keys/revoke"): "admin",
    ("GET", "/schedules"): "viewer",
    ("GET", "/schedules/writes"): "viewer",
    ("POST", "/schedules"): "operator",
    ("POST", "/schedules/revert"): "operator",
    ("GET", "/connectors"): "operator",
    ("POST", "/connectors/bacnet"): "admin",
    ("GET", "/connectors/bacnet/api/status"): "operator",
    ("GET", "/connectors/bacnet/api/bacnet/network"): "operator",
    ("GET", "/connectors/bacnet/api/connections"): "operator",
    ("GET", "/connectors/bacnet/api/connections/{id}/alarms"): "operator",
    ("GET", "/connectors/bacnet/api/connections/{id}/schedules"): "operator",
    ("GET", "/connectors/bacnet/api/devices"): "operator",
    ("GET", "/connectors/bacnet/api/jobs"): "operator",
    ("GET", "/connectors/bacnet/api/jobs/{id}"): "operator",
    ("GET", "/connectors/bacnet/api/announced"): "operator",
    ("GET", "/connectors/bacnet/api/modbus/connections"): "operator",
    ("POST", "/connectors/bacnet/api/discover"): "admin",
    ("POST", "/connectors/bacnet/api/discover/routers"): "admin",
    ("POST", "/connectors/bacnet/api/learn"): "admin",
    ("POST", "/connectors/bacnet/api/schedules"): "admin",
    ("POST", "/connectors/bacnet/api/jobs"): "admin",
    ("POST", "/connectors/bacnet/api/connections"): "admin",
    ("POST", "/connectors/bacnet/api/modbus/discover"): "admin",
    ("POST", "/connectors/bacnet/api/modbus/test-read"): "admin",
    ("POST", "/connectors/bacnet/api/modbus/connections"): "admin",
    ("POST", "/connectors/bacnet/api/write(/.*)?"): "never",
    ("PATCH", "/connectors/bacnet/api/connections/{id}"): "admin",
    ("PATCH", "/connectors/bacnet/api/connections/{id}/credential"): "admin",
    ("PATCH", "/connectors/bacnet/api/modbus/connections/{id}"): "admin",
    ("PATCH", "/connectors/bacnet/api/modbus/connections/{id}/credential"): "admin",
    ("PATCH", "/connectors/bacnet/api/devices/{id}"): "admin",
    ("PATCH", "/connectors/bacnet/api/write(/.*)?"): "never",
    ("DELETE", "/connectors/bacnet/api/connections/{id}"): "admin",
    ("DELETE", "/connectors/bacnet/api/modbus/connections/{id}"): "admin",
    ("DELETE", "/connectors/bacnet/api/write(/.*)?"): "never",
    ("POST", "/connectors/bacnet/retry/{id}"): "operator",
    ("GET", "/connectors/audit"): "operator",
    ("POST", "/connectors/map"): "operator",
    ("GET", "/connectors/sources"): "operator",
    ("POST", "/connectors/sources"): "admin",
    ("POST", "/connectors/sources/test"): "admin",
    ("POST", "/connectors/sources/{id}/(poll|browse|pin)"): "operator",
    ("DELETE", "/connectors/sources/{id}"): "admin",
    ("GET", "/ui/.*"): "public",
    ("GET", "/ui"): "public",
    ("GET", "/health"): "public",
    ("GET", "/docs/api"): "public",  # the API reference: no data, only what the source says
    ("GET", "/docs/api.json"): "public",
    ("GET", "/auth/setup"): "public",
    ("POST", "/auth/setup"): "public",
    ("POST", "/auth/login"): "public",
    ("GET", "/tls"): "admin",
    ("GET", "/auth/audit"): "admin",
    ("GET", "/auth/changes"): "admin",
    ("GET", "/audit"): "admin",
    ("GET", "/audit.csv"): "admin",
    ("GET", "/audit/forwarding"): "admin",
    ("POST", "/audit/forwarding/test"): "admin",
    ("GET", "/system"): "admin",
    ("POST", "/system/update-check"): "admin",
    ("GET", "/auth/users/{id}/access"): "admin",
    ("POST", "/auth/users/{id}/end-access"): "admin",
    ("GET", "/security"): "admin",
    ("GET", "/security.csv"): "admin",
    ("GET", "/auth/sessions"): "admin",
    ("DELETE", "/auth/sessions/{id}"): "admin",
    ("GET", "/auth/me"): "viewer",
    ("GET", "/auth/users"): "admin",
    ("POST", "/auth/users"): "admin",
    ("PATCH", "/auth/users/{id}"): "admin",
    ("DELETE", "/auth/users/{id}"): "admin",
    ("POST", "/auth/users/{id}/password"): "admin",
    ("POST", "/auth/password"): "viewer",
    ("GET", "/auth/api-keys"): "admin",
    ("POST", "/auth/api-keys"): "admin",
    ("DELETE", "/auth/api-keys/{id}"): "admin",
    ("POST", "/ingest/ingest"): "operator",
    ("GET", "/ingest/history"): "viewer",
    ("DELETE", "/ingest/history"): "admin",
    ("POST", "/ingest"): "operator",
    ("POST", "/auth/logout"): "viewer",
}
# people's names and numbers: refused to every API key, whatever its role (#565)
NO_KEYS = {("GET", "/contacts"), ("POST", "/contacts"), ("DELETE", "/contacts/{n}")}
# "code": an admin with the code grant (saving calc expressions, rule code, saved functions, jobs)
RANK = {"none": -1, "viewer": 0, "operator": 1, "admin": 2, "code": 3}
PW = "correct-horse-9"


@pytest.fixture
def everyone(app, monkeypatch):
    import requests

    from baler.single.app import make_server

    monkeypatch.setattr(app.accounts, "hold", lambda h, email=None: 0)  # thousands of refusals from one address
    monkeypatch.setattr(app.accounts, "note_bad_token", lambda h: None)
    for r in ("admin", "operator", "viewer", "device"):
        app.accounts.create_user(f"{r}@example.com", PW, r)  # the first admin has the code grant
    app.accounts.create_user("plain@example.com", PW, "admin")  # a later one hasn't
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    who = {"none": None}
    for r in ("admin", "operator", "viewer", "device"):
        got = requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW})
        who[r] = got.json().get("token")
    who["plain admin"] = requests.post(base + "/auth/login", json={"email": "plain@example.com", "password": PW}).json()["token"]
    admin = {"Authorization": "Bearer " + who["admin"]}
    keys = {f"{r} key": (r, requests.post(base + "/auth/api-keys", headers=admin, json={"name": r, "role": r}).json()["key"])
            for r in ("viewer", "operator", "admin")}  # install-wide: no user, so an admin key without the grant
    keys["code key"] = ("code", requests.post(base + "/auth/api-keys", headers=admin, json={
        "name": "code", "role": "admin", "user": "admin@example.com"}).json()["key"])
    try:
        yield app, base, who, keys
    finally:
        srv.shutdown()


def test_every_route_is_in_the_access_table(everyone):
    app = everyone[0]  # the server's own routes (login, users, keys) are added with it
    have = {(m, t) for m, prefix, _fn, _p, templates in app.routes for t in (templates or (prefix,))}
    assert sorted(have - set(ACCESS)) == [], "add these to ACCESS with their least role"
    assert sorted(set(ACCESS) - have) == [], "no longer registered: take them out of ACCESS"


def test_every_route_answers_each_role_as_the_table_says(everyone):
    import requests

    app, base, who, keys = everyone
    assert who["device"] is None  # a device account connects to MQTT only: over HTTP it is no one
    callers = [(r, r, who[r]) for r in ("none", "viewer", "operator")] + [("admin", "code", who["admin"]),
                                                                           ("plain admin", "admin", who["plain admin"])]
    callers += [(k, r, t) for k, (r, t) in keys.items()]
    wrong = []
    for (m, t), least in sorted(ACCESS.items(), key=lambda x: x[0] == ("POST", "/auth/logout")):  # logout last
        path = _examples(t)[0]
        for label, role, token in callers:
            if t == "/auth/logout" and token is not None and label not in ("none", "admin key"):
                continue  # one logout is enough to see it answers; the rest keep their sessions
            h = {"Accept": "application/json", "Content-Type": "application/json"}
            if token:
                h["Authorization"] = "Bearer " + token
            code = requests.request(m, base + path, headers=h, data="{}", timeout=30, allow_redirects=False).status_code
            if least == "never" or ((m, t) in NO_KEYS and label in keys):
                ok = code == 403
            elif least == "public":
                ok = code != 403
            elif role == "none":
                ok = code == 401
            elif RANK[role] < RANK[least]:
                ok = code == 403
            else:
                ok = code not in (401, 403)
            if not ok:
                wrong.append(f"{m} {path} as {label}: {code} (least {least})")
            # and every method this path doesn't declare: 404 or 405, whoever asks
            if label in ("none", "admin") and m == "GET":
                for other in ("POST", "PATCH", "DELETE", "PUT"):
                    if not _declared(app, other, path):
                        c = requests.request(other, base + path, headers=h, data="{}", timeout=30).status_code
                        if c not in (404, 405) and not (path.startswith("/connectors/bacnet/api/write") and c == 403):
                            wrong.append(f"{other} {path} as {label}: {c} (undeclared)")
    assert not wrong, "\n".join(wrong)


# ------------------------------------------------------------------ deleting is admin-only, by every way in
# A delete of config (a site, an equip, a point; a rule, a calc, a user ...) is admin-only. Three operator ways
# round it were found one at a time (DELETE /records, a tagging drop op, undoing the change that made an
# equip), so the rule is checked over the whole table, not per route: every DELETE route is admin (or refused
# to all) unless it is listed here with why an operator may make it.
DELETE_BY_OPERATOR = {
    ("DELETE", "/calendar/{n}"): "a closed day on a site they reach, in the administration audit with what it was (#560)",
    ("DELETE", "/contacts/{n}"): "who to call at a site they reach, in the administration audit (#565)",
    ("DELETE", "/site-groups/{n}"): "a saved choice of sites, removed by whoever made it, or an admin (#559)",
    ("DELETE", "/dashboards/{id}"): "a dashboard is a saved view of the data, deleted by the people who keep it",
    ("DELETE", "/records/templates/{id}"): "a template is a saved shape for making records, not a record",
}
# Each op a multi-op endpoint takes, with its least role. A new op fails until it is added here; a delete-like
# op (one that removes a record) must be admin.
TAGGING_OPS = {"tags": "operator", "equip": "operator", "move": "operator", "unassign": "operator",
               "site": "operator", "drop": "admin"}
DELETE_LIKE_OPS = {"drop"}


def test_every_delete_route_is_admin_only_or_says_why_not():
    loose = sorted(k for k, least in ACCESS.items() if k[0] == "DELETE" and least not in ("admin", "code", "never"))
    assert [k for k in loose if k not in DELETE_BY_OPERATOR] == [], \
        "a DELETE route an operator may call: make it admin-only, or list it in DELETE_BY_OPERATOR with why"
    assert sorted(set(DELETE_BY_OPERATOR) - set(loose)) == [], "no longer an operator delete: take it out"


def test_every_tagging_op_is_in_the_table_and_deletes_are_admin():
    from baler.single import tagchanges

    assert sorted(set(tagchanges.OPS) ^ set(TAGGING_OPS)) == [], "add each tagging op to TAGGING_OPS with its role"
    assert {o: TAGGING_OPS[o] for o in DELETE_LIKE_OPS} == {o: "admin" for o in DELETE_LIKE_OPS}


def test_every_tagging_op_answers_each_role_as_the_table_says(everyone):
    """Each op, through each route that takes caller-written ops: refused (403) below its role, the whole
    request; at or above it, the role check passes (the made-up record is then the route's 400)."""
    import requests

    from baler.single import tagchanges

    _app, base, who, _keys = everyone
    ways = {
        "apply": lambda o: ("/tagging/apply", {"ops": [o], "title": "t"}),
        "reapply": lambda o: ("/tagging/reapply", {"dry_run": False, "doc": {
            "format": "baler-tagging-session", "changes": [{"title": "t", "ops": [o]}]}}),
    }
    wrong = []
    for name in tagchanges.OPS:
        op = {"op": name, "id": "urn:equip:no-such-equip", "dis": "x", "set": {"x": "y"},
              "equip": "urn:equip:no-such-equip-2", "site": "urn:site:no-such-site"}
        for way, make in ways.items():
            path, body = make(op)
            for role in ("viewer", "operator", "admin"):
                r = requests.post(base + path, json=body, timeout=30,
                                  headers={"Authorization": "Bearer " + who[role]})
                below = RANK[role] < RANK[TAGGING_OPS.get(name, "admin")]
                if (r.status_code == 403) != below:
                    wrong.append(f"{name} via {way} as {role}: {r.status_code} {r.text[:120]}")
    assert not wrong, "\n".join(wrong)
