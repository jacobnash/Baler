"""Every write the server offers, refused to the roles that may not make it: a
viewer is refused all of them, an operator the admin-only ones. The UI hides
these controls by role, but the server is what holds the line, for a browser,
an API key or a script alike."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

sys.path.insert(0, str(Path(__file__).resolve().parent))
import niagara_standins as S

PW = "correct-horse-9"
X = "no-such-id"
GRID = {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": "id"}], "rows": [{"id": {"_kind": "ref", "val": X}}]}

# (method, path, body, the least role that may): every write route, and Haystack's own writes
WRITES = [
    ("POST", "/auth/users", {"email": "x@example.com", "password": PW, "role": "viewer"}, "admin"),
    ("PATCH", f"/auth/users/{X}", {"role": "admin"}, "admin"),
    ("DELETE", f"/auth/users/{X}", None, "admin"),
    ("POST", f"/auth/users/{X}/password", {}, "admin"),
    ("POST", "/auth/api-keys", {"name": "k", "role": "viewer"}, "admin"),
    ("DELETE", f"/auth/api-keys/{X}", None, "admin"),
    ("POST", "/rules", {"name": "r", "filter": "point", "code": "False"}, "code"),
    ("DELETE", f"/rules/{X}", None, "admin"),
    ("POST", f"/rules/{X}/run", None, "admin"),
    ("POST", f"/rules/{X}/test", None, "admin"),
    ("POST", f"/rules/{X}/backfill", {"days": 1}, "admin"),
    ("POST", "/rules/history-test", {"filter": "point", "code": "False", "days": 1}, "admin"),
    ("POST", "/rules/packs/apply", {"keys": []}, "admin"),
    ("POST", f"/rules/library/{X}", None, "admin"),
    ("POST", f"/calcs/library/{X}", None, "admin"),
    ("POST", "/calcs", {"name": "c", "targets": "equip", "inputs": {"x": "temp"}, "expr": "x"}, "code"),
    ("POST", "/calcs/bind", {"name": "c", "targets": "equip", "inputs": {"x": "temp"}, "expr": "x"}, "admin"),
    ("DELETE", "/calcs/1", None, "admin"),
    ("POST", "/calcs/1/check", {}, "admin"),
    ("POST", "/calcs/test", {"name": "c", "targets": "equip", "inputs": {"x": "temp"}, "expr": "x", "days": 1}, "admin"),
    ("POST", "/rules/to-calcs", {"ids": []}, "code"),
    ("POST", "/calcs/1/versions/1/accept", {"reason": "x"}, "code"),
    ("POST", "/calcs/1/versions/1/rollback", {"reason": "x"}, "code"),
    ("POST", "/calcs/deleted/1/restore", {"reason": "x"}, "code"),
    ("POST", "/notify/targets", {"name": "n", "kind": "webhook", "target": "http://127.0.0.1:9/"}, "admin"),
    ("POST", f"/notify/targets/{X}/test", None, "admin"),
    ("DELETE", f"/notify/targets/{X}", None, "admin"),
    ("POST", "/energy/tariffs", {"name": "t"}, "admin"),
    ("POST", "/energy/sites", {"site": X, "tariff_id": None}, "admin"),
    ("DELETE", f"/energy/tariffs/{X}", None, "admin"),
    ("POST", "/calendar", {"site": "x", "from": "2026-01-01", "kind": "closed"}, "operator"),
    ("DELETE", "/calendar/1", None, "operator"),
    ("POST", "/jobs", {"name": "j", "schedule": "every 1h", "code": "1"}, "code"),
    ("POST", f"/jobs/{X}/run", None, "admin"),
    ("DELETE", f"/jobs/{X}", None, "admin"),
    ("POST", "/script/run", {"code": "1"}, "code"),
    ("POST", "/script/axon", {"code": "1"}, "admin"),
    ("POST", "/script/functions", {"name": "f", "code": "def f():\n    return 1\n"}, "code"),
    ("DELETE", f"/script/functions/{X}", None, "admin"),
    ("POST", "/sources", {"name": "s"}, "admin"),
    ("POST", "/sources/test", {"name": "s"}, "admin"),
    ("POST", "/history/loads", {"file": "x", "csv": "ts,a"}, "admin"),
    ("POST", f"/sources/{X}/run", None, "admin"),
    ("DELETE", f"/sources/{X}", None, "admin"),
    ("POST", "/weather/sites", {"site": X}, "admin"),
    ("POST", "/weather/sync", None, "admin"),
    ("DELETE", f"/weather/sites/{X}", None, "admin"),
    ("POST", "/dashboards", {"name": "d", "tiles": []}, "operator"),
    ("POST", f"/dashboards/{X}/send", None, "operator"),
    ("DELETE", f"/dashboards/{X}", None, "operator"),
    ("POST", "/records", {"kind": "site", "dis": "x"}, "operator"),
    ("PATCH", "/records", {"id": "@" + X, "set": {"x": True}}, "operator"),
    ("DELETE", f"/records?id=@{X}", None, "admin"),  # deliberate: was operator until 2026-12-24 (config delete)
    ("POST", "/records/bulk", {"filter": "site", "set": "x", "dry_run": True}, "operator"),
    ("POST", "/records/templates", {"name": "t"}, "operator"),
    ("DELETE", f"/records/templates/{X}", None, "operator"),
    ("POST", "/records/from-template", {"template": X}, "operator"),
    ("POST", "/writes", {"point": "@" + X, "value": 1, "reason": "x"}, "operator"),
    ("POST", "/schedules", {"equip": "@" + X, "object": "schedule,1", "reason": "x"}, "operator"),
    ("POST", "/schedules/revert", {"id": X}, "operator"),
    ("POST", "/writes/sites", {"site": "nowhere", "enabled": False, "reason": "x"}, "admin"),
    ("POST", "/writes/default", {"point": "@" + X, "value": 1, "reason": "x"}, "admin"),
    ("POST", "/connectors/bacnet", {"enabled": False}, "admin"),
    ("POST", "/connectors/map", {"equip": "@" + X, "site": "@" + X}, "operator"),
    ("POST", f"/connectors/bacnet/retry/{X}", None, "operator"),
    # polled field connections (baler.single.fieldconn): admins change and test, operators poll now
    ("POST", "/connectors/sources", {"kind": "sql", "name": "x"}, "admin"),
    ("POST", "/connectors/sources/test", {"kind": "sql", "name": "x"}, "admin"),
    ("POST", f"/connectors/sources/{X}/poll", None, "operator"),
    ("POST", f"/connectors/sources/{X}/browse", None, "admin"),
    ("DELETE", f"/connectors/sources/{X}", None, "admin"),
    ("POST", f"/connectors/sources/{X}/pin", {"fingerprint": "AB" * 32}, "admin"),
    ("POST", f"/sources/{X}/pin", {"fingerprint": "AB" * 32}, "admin"),
    # through to Windrow: an integrator's job (discovery broadcasts on the building's network)
    ("POST", "/connectors/bacnet/api/discover", {}, "admin"),
    ("POST", "/connectors/bacnet/api/discover/routers", {}, "admin"),
    ("POST", "/connectors/bacnet/api/learn", {}, "admin"),
    ("POST", "/connectors/bacnet/api/connections", {}, "admin"),
    ("PATCH", f"/connectors/bacnet/api/connections/{X}", {}, "admin"),
    ("DELETE", f"/connectors/bacnet/api/connections/{X}", None, "admin"),
    ("POST", "/alarms/999999/ack", None, "operator"),
    ("POST", "/periods/999999/mute", {"reason": "x", "until": "2099-01-01T00:00:00Z"}, "operator"),
    ("POST", "/ingest", [], "operator"),
    ("POST", "/ingest/ingest", [], "operator"),
    ("DELETE", f"/ingest/history?point=@{X}&ts=2026-01-01T00:00:00Z&reason=x", None, "admin"),
    ("POST", "/api/hisWrite", GRID, "operator"),
    ("POST", "/api/pointWrite", GRID, "operator"),
]
# "code": an admin with the code grant, for saving calc expressions, rule code, saved functions and jobs
RANK = {"viewer": 0, "operator": 1, "admin": 2, "code": 3}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("roles"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    for role in ("viewer", "operator", "admin"):  # admin@ is the first admin: it has the code grant
        app.accounts.create_user(f"{role}@example.com", PW, role)
    app.accounts.create_user("plain@example.com", PW, "admin")  # a later admin: no code grant
    srv = S.bind(lambda port: make_server(app, "127.0.0.1", port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tokens = {role: requests.post(base + "/auth/login", json={"email": f"{role}@example.com", "password": PW}).json()["token"]
              for role in ("viewer", "operator", "admin", "plain")}
    # and an API key per role: a key is refused what its role is refused
    admin = {"Authorization": f"Bearer {tokens['admin']}"}
    keys = {role: requests.post(base + "/auth/api-keys", headers=admin, json={"name": f"{role} key", "role": role}).json()["key"]
            for role in ("viewer", "operator")}
    keys["admin"] = requests.post(base + "/auth/api-keys", headers=admin, json={"name": "admin key", "role": "admin"}).json()["key"]
    yield base, tokens, keys
    srv.shutdown()
    app.close()


def _call(base, token, method, path, body):
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    return requests.request(method, base + path, headers=hdr, json=body, timeout=30).status_code


@pytest.mark.parametrize(("method", "path", "body", "least"), WRITES, ids=[f"{m} {p}" for m, p, _, _ in WRITES])
def test_refused_below_its_role(server, method, path, body, least):
    base, tokens, keys = server
    for role in ("viewer", "operator"):
        if RANK[role] >= RANK[least]:
            continue
        for how, tok in (("login", tokens[role]), ("API key", keys[role])):
            code = _call(base, tok, method, path, body)
            assert code == 403, f"{method} {path} as a {role} ({how}) gave {code}, not 403"
    if least == "code":  # an admin without the grant, and an install-wide admin key, are refused too
        for how, tok in (("admin without the grant", tokens["plain"]), ("install-wide admin key", keys["admin"])):
            hdr = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
            r = requests.request(method, base + path, headers=hdr, json=body, timeout=30)
            assert r.status_code == 403 and "may save code" in r.json()["error"], f"{method} {path} as {how}: {r.text[:200]}"


def test_allowed_at_its_role(server):
    """The other side, on writes that change nothing lasting: the role named may make them."""
    base, tokens, _ = server
    assert _call(base, tokens["operator"], "POST", "/records/bulk", {"filter": "site", "set": "x", "dry_run": True}) not in (401, 403)
    assert _call(base, tokens["operator"], "POST", "/alarms/999999/ack", None) not in (401, 403)
    assert _call(base, tokens["admin"], "POST", "/rules/history-test", {"filter": "point", "code": "False", "days": 1}) == 200


# Completeness (every route has a stated role) is test_single_routes.test_every_route_is_in_the_access_table,
# which reads the registered routes themselves: the regex this file used stopped seeing prefix routes once
# they named their full paths.


OPERATOR_ROUTES = [w for w in WRITES if w[3] == "operator"]


@pytest.mark.parametrize(("method", "path", "body", "least"), OPERATOR_ROUTES,
                         ids=[f"{m} {p}" for m, p, _, _ in OPERATOR_ROUTES])
def test_an_operator_is_let_through_every_operator_route(server, method, path, body, least):
    """The other side of test_refused_below_its_role, route by route: an operator, by login and by key,
    gets past the role check. What happens next (a 404 for the made-up id, writes off) is the route's own
    answer, not a refusal for the role."""
    base, tokens, keys = server
    for how, tok in (("login", tokens["operator"]), ("API key", keys["operator"])):
        hdr = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
        r = requests.request(method, base + path, headers=hdr, json=body, timeout=30)
        said = r.text[:300]
        assert r.status_code != 401, f"{method} {path} ({how}): {said}"
        assert not (r.status_code == 403 and ("admins only" in said or "operators and admins" in said)), \
            f"{method} {path} as an operator ({how}) was refused for its role: {said}"


def test_an_operator_cant_delete_an_equip_through_tagging(server):
    """Deleting a site, equip or point is admin-only (DELETE /records). The tagging change sets were a way
    round it: a drop op, re-applying a session file with one, or undoing the change that made an equip.
    Each is refused for an operator (403, the whole request: nothing applied) and still works for an admin."""
    base, tokens, _ = server
    op, adm = ({"Authorization": f"Bearer {tokens[r]}"} for r in ("operator", "admin"))
    site = requests.get(base + "/tagging/sites", headers=adm, timeout=30).json()[0]["uri"]
    eqs = requests.get(base + "/tagging/equips", headers=adm, params={"site": site}, timeout=30).json()["equips"]
    old = next(e for e in eqs if e.get("points"))  # an equip from the import, with points on it

    def there(uri):
        got = requests.get(base + "/tagging/equips", headers=adm, params={"site": site}, timeout=30).json()["equips"]
        return any(e["uri"] == uri for e in got)

    # an operator still makes equips
    new = "urn:equip:roles-drop-1"
    r = requests.post(base + "/tagging/apply", headers=op, timeout=60,
                      json={"ops": [{"op": "equip", "id": new, "dis": "Drop me", "site": site}], "title": "make"})
    assert r.status_code == 200, r.text
    made = r.json()["id"]
    # the reviewer's case: take the points off an imported equip, then drop it, in one change set
    ops = [{"op": "unassign", "id": p["uri"]} for p in old["points"]] + [{"op": "drop", "id": old["uri"]}]
    r = requests.post(base + "/tagging/apply", headers=op, json={"ops": ops, "title": "x"}, timeout=60)
    assert r.status_code == 403 and r.json()["error"].startswith("removing equipment is for an admin: ask one"), r.text
    after = next(e for e in requests.get(base + "/tagging/equips", headers=adm, params={"site": site},
                                         timeout=30).json()["equips"] if e["uri"] == old["uri"])
    assert len(after["points"]) == len(old["points"]), "the unassigns before the drop were applied"
    # a lone drop of the equip it just made
    r = requests.post(base + "/tagging/apply", headers=op, json={"ops": [{"op": "drop", "id": new}]}, timeout=60)
    assert r.status_code == 403, r.text
    # a session file with a drop in it
    doc = {"format": "baler-tagging-session", "changes": [{"title": "d", "ops": [{"op": "drop", "id": new}]}]}
    r = requests.post(base + "/tagging/reapply", headers=op, json={"doc": doc, "dry_run": False}, timeout=60)
    assert r.status_code == 403, r.text
    # undoing the change that made it deletes it too
    r = requests.post(base + "/tagging/undo", headers=op, json={"id": made}, timeout=60)
    assert r.status_code == 403, r.text
    assert r.json()["error"].startswith("removing equipment is for an admin: ask one to undo this"), r.text
    assert there(new) and there(old["uri"])
    # an admin may: a drop (the undo of the make still works for an admin, tested in test_single_tagbase)
    r = requests.post(base + "/tagging/apply", headers=adm, json={"ops": [{"op": "drop", "id": new}]}, timeout=60)
    assert r.status_code == 200, r.text
    assert not there(new)
