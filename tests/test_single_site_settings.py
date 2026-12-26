"""QA B3: "reason required" is a site setting, on by default for accepting, rolling back and deleting a calc,
off for rejecting and for overrides. Changed by an admin only, each change audited."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

import test_single_calcs_params as P

from baler.single import calcs, site_settings


@pytest.fixture
def srv(tmp_path):
    from baler.single.app import make_server

    gen = P.app.__wrapped__(tmp_path)
    app = next(gen)
    for email, role in (("admin@example.com", "admin"), ("op@example.com", "operator")):
        app.accounts.create_user(email, "correct-horse-9", role)
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        t = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {t}"}
    yield app, base, login("admin@example.com"), login("op@example.com")
    s.shutdown()
    next(gen, None)


def test_the_defaults_and_what_each_route_then_needs(srv):
    app, base, a, _ = srv
    assert site_settings.get(app, "reason_required") == {"accept": True, "rollback": True, "delete": True,
                                                         "reject": False, "override": False, "restore": False,
                                                         "switch": False}
    cid = calcs.save(app, P.OFFSET, P.WHO)["id"]
    ov = {"param": "gain", "scope": "site", "ref": "s1", "value": 2}
    assert requests.post(f"{base}/calcs/{cid}/params", headers=a, json=ov).status_code == 200  # optional
    r = requests.delete(f"{base}/calcs/{cid}", headers=a)
    assert r.status_code == 400 and "requires a reason to delete" in r.json()["error"]
    assert requests.delete(f"{base}/calcs/{cid}", headers=a, params={"reason": "   "}).status_code == 400
    assert requests.delete(f"{base}/calcs/{cid}", headers=a, params={"reason": "duplicate"}).status_code == 200


def test_an_admin_turns_it_on_for_overrides_audited_and_an_operator_cannot(srv):
    app, base, a, op = srv
    assert requests.patch(f"{base}/settings", headers=op, json={"reason_required": {"override": True}}).status_code == 403
    r = requests.patch(f"{base}/settings", headers=a, json={"reason_required": {"override": True}, "reason": "policy"})
    assert r.status_code == 200
    assert next(x for x in r.json() if x["key"] == "reason_required")["value"]["override"] is True
    cid = calcs.save(app, P.OFFSET, P.WHO)["id"]
    ov = {"param": "gain", "scope": "site", "ref": "s1", "value": 2}
    assert requests.post(f"{base}/calcs/{cid}/params", headers=a, json=ov).status_code == 400
    assert requests.post(f"{base}/calcs/{cid}/params", headers=a, json={**ov, "reason": "calibrated"}).status_code == 200
    [row] = requests.get(f"{base}/settings/audit", headers=a).json()
    assert row["key"] == "reason_required" and row["who"] == "admin@example.com" and row["reason"] == "policy"
    assert row["before"] is None and row["after"]["override"] is True and row["after"]["accept"] is True
    for bad in ({"reason_required": {"accept": "yes"}}, {"reason_required": {"nosuch": True}}, {"nosuch": 1}):
        assert requests.patch(f"{base}/settings", headers=a, json=bad).status_code == 400
    assert requests.get(f"{base}/settings/audit", headers=op).status_code == 403
