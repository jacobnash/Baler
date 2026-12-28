"""#555: what one person still holds, on one page, and one step that ends all of it. It never takes the last admin, nor
the last admin who may save code, and it is all or nothing."""

from __future__ import annotations

import json
import time

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import PW, app, served  # noqa: F401 - fixtures
from test_single_findings_reading import _two_sites

from baler.single import findings_handoff as fh


def req(base, head, method, path, body=None):
    return requests.request(method, base + path, headers=head, json=body, timeout=20)


def sign_in(base, email):
    r = requests.post(base + "/auth/login", json={"email": email, "password": PW}, timeout=10)
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture
def leaver(app, served):  # noqa: F811
    """An operator with a display name, two sessions, a key, a link they sent and one sent to them; and a namesake."""
    base, h = served
    boss = app.accounts.create_user("boss@example.com", PW, "admin")
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET code = 1 WHERE id = ?", (boss["id"],))
    me = app.accounts.create_user("leaver@example.com", PW, "operator", "Pat Smith")
    app.accounts.create_user("other@example.com", PW, "operator", "Pat Smith")
    admin = sign_in(base, "boss@example.com")
    mine, theirs = sign_in(base, "leaver@example.com"), sign_in(base, "other@example.com")
    req(base, mine, "GET", "/auth/me")
    key = req(base, admin, "POST", "/auth/api-keys", {"name": "script", "role": "viewer", "sites": "all", "user": me["id"]}).json()
    alpha, zulu = _two_sites(app)
    sent = req(base, mine, "POST", f"/findings/{alpha['id']}/send", {"name": "Tom", "email": "tom@acme.example"}).json()
    kept = req(base, theirs, "POST", f"/findings/{zulu['id']}/send", {"name": "Ann", "email": "ann@acme.example"}).json()
    token, _ = fh.issue(app, zulu["id"], "Pat Smith", "Leaver@example.com", "other@example.com")
    return {"base": base, "h": h, "admin": admin, "id": me["id"], "mine": mine, "theirs": theirs, "key": key, "sent": sent,
            "kept": kept, "token": token}


def test_the_page_lists_all_four_and_no_secret(leaver):
    x = leaver
    r = req(x["base"], x["admin"], "GET", f"/auth/users/{x['id']}/access")
    got = r.json()
    assert got["last_sign_in"]["ts"] > time.time() - 600 and [k["name"] for k in got["keys"]] == ["script"]
    assert len(got["sessions"]) == 1 and "id" not in got["sessions"][0]
    # theirs by the account that sent it, never by a name another person has too
    assert sorted((y["to"], y["sent_to_them"]) for y in got["links"]) == [("Pat Smith", True), ("Tom", False)]
    assert all(y["expires_at"] > time.time() for y in got["links"])
    for secret in (x["key"]["key"], x["token"], x["sent"]["path"].rsplit("/", 1)[1], "password_hash", "token_hash", "jti"):
        assert secret not in r.text
    assert req(x["base"], x["theirs"], "GET", f"/auth/users/{x['id']}/access").status_code == 403
    assert req(x["base"], x["theirs"], "POST", f"/auth/users/{x['id']}/end-access").status_code == 403
    assert req(x["base"], x["admin"], "GET", "/auth/users/nobody/access").status_code == 404


def test_one_step_ends_all_of_it_and_is_one_row_of_the_audit(app, leaver):  # noqa: F811
    x, key = leaver, {"Authorization": "Bearer " + leaver["key"]["key"]}
    assert req(x["base"], key, "GET", "/auth/me").status_code == 200
    r = req(x["base"], x["admin"], "POST", f"/auth/users/{x['id']}/end-access")
    assert r.status_code == 200 and r.json()["api_keys"] == ["script"] and len(r.json()["repair_links"]) == 2, r.text
    assert req(x["base"], x["mine"], "GET", "/auth/me").status_code == 401
    assert req(x["base"], key, "GET", "/auth/me").status_code == 401
    for path in ("/f/" + x["token"], x["sent"]["path"]):
        assert requests.get(x["base"] + path, timeout=10).status_code in (404, 410)
    assert requests.get(x["base"] + x["kept"]["path"], timeout=10).status_code == 200  # the namesake's stands
    assert requests.post(x["base"] + "/auth/login", json={"email": "leaver@example.com", "password": PW}, timeout=10).status_code == 401
    rows = [c for c in app.accounts.changes() if c["target"] == "leaver@example.com" and c["event"] == "all access ended"]
    assert len(rows) == 1 and rows[0]["actor"] == "boss@example.com" and rows[0]["before"]["api_keys"] == ["script"]
    # enabled again later, nothing comes back
    req(x["base"], x["admin"], "PATCH", f"/auth/users/{x['id']}", {"disabled": False})
    assert req(x["base"], key, "GET", "/auth/me").status_code == 401 and req(x["base"], x["mine"], "GET", "/auth/me").status_code == 401


def test_it_never_takes_the_last_admin_or_the_last_who_may_save_code(app, leaver):  # noqa: F811
    x = leaver
    with app.pool.connection() as conn:  # boss alone may save code; another admin is enabled
        conn.execute("UPDATE users SET code = 0 WHERE email != 'boss@example.com'")
        if not conn.execute("SELECT 1 FROM users WHERE role = 'admin' AND email != 'boss@example.com'").fetchone():
            conn.execute("UPDATE users SET role = 'admin' WHERE email = 'other@example.com'")
        boss = conn.execute("SELECT id FROM users WHERE email = 'boss@example.com'").fetchone()[0]
    r = req(x["base"], x["admin"], "POST", f"/auth/users/{boss}/end-access")
    assert r.status_code == 409 and "save code" in r.json()["error"], r.text
    with app.pool.connection() as conn:  # and the last admin, who may not save code
        conn.execute("UPDATE users SET code = 0")
        conn.execute("UPDATE users SET disabled = 1 WHERE role = 'admin' AND email != 'boss@example.com'")
    r = req(x["base"], x["admin"], "POST", f"/auth/users/{boss}/end-access")
    assert r.status_code == 409 and "last enabled admin" in r.json()["error"], r.text
    assert req(x["base"], x["admin"], "GET", "/auth/me").status_code == 200  # nothing was ended


def test_a_step_that_fails_ends_nothing(app, leaver, monkeypatch):  # noqa: F811
    x = leaver
    monkeypatch.setattr(app.accounts, "record", lambda *a, **k: 1 / 0)
    assert req(x["base"], x["admin"], "POST", f"/auth/users/{x['id']}/end-access").status_code == 500
    monkeypatch.undo()
    got = req(x["base"], x["admin"], "GET", f"/auth/users/{x['id']}/access").json()
    assert not got["user"]["disabled"] and len(got["keys"]) == 1 and len(got["links"]) == 2, json.dumps(got)
