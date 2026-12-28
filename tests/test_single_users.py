"""Item 8a, part 1: user administration (admins only). Listing, creating with a role, changing a role,
disabling and enabling, resetting a password (one-time or set), deleting; every change ends that user's earlier
sessions; the install is never left without an enabled admin."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

PW = "correct horse battery staple"
NEW = "another long password 2"


@pytest.fixture
def srv(tmp_path):
    from baler.single.app import App, make_server

    app = App(tmp_path / "d", graph_in_memory=True)
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, app
    finally:
        server.shutdown()
        app.close()


def login(base, email, pw=PW):
    return requests.post(base + "/auth/login", json={"email": email, "password": pw}, timeout=10)


def tok(base, email, pw=PW):
    r = login(base, email, pw)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def call(base, token, method, path, body=None):
    return requests.request(method, base + path, json=body, timeout=10,
                            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})


def uid(app, email):
    return app.accounts.get_user_by_email(email)["id"]


def test_an_admin_lists_and_creates_users_with_a_role(srv):
    base, _app = srv
    admin = tok(base, "admin@example.com")
    r = call(base, admin, "POST", "/auth/users", {"email": "Op@Example.com", "password": PW, "role": "operator",
                                                  "display_name": "  An   Operator "})
    assert r.status_code == 201, r.text
    assert r.json()["email"] == "op@example.com" and r.json()["role"] == "operator"
    assert r.json()["display_name"] == "An Operator" and "password_hash" not in r.json()
    assert "one_time_password" not in r.json()
    users = call(base, admin, "GET", "/auth/users").json()
    assert [u["email"] for u in users] == ["admin@example.com", "op@example.com", "viewer@example.com"]
    assert all("password_hash" not in u for u in users)
    assert login(base, "op@example.com").json()["user"]["role"] == "operator"
    # refused: a taken email, a role that doesn't exist, a short password, a name that isn't text
    for body in ({"email": "op@example.com", "password": PW}, {"email": "x@example.com", "password": PW, "role": "root"},
                 {"email": "y@example.com", "password": "short"}, {"email": "z@example.com", "password": PW, "display_name": 7},
                 {"email": "not-an-email", "password": PW}, {"email": ["a@b"], "password": PW}):
        assert call(base, admin, "POST", "/auth/users", body).status_code == 400, body


def test_every_user_route_is_refused_below_admin(srv):
    base, app = srv
    app.accounts.create_user("op@example.com", PW, "operator")
    admin = tok(base, "admin@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "ops", "role": "operator"}).json()["key"]
    target = uid(app, "viewer@example.com")
    routes = [("GET", "/auth/users", None), ("POST", "/auth/users", {"email": "n@example.com", "password": PW}),
              ("PATCH", f"/auth/users/{target}", {"role": "admin"}), ("DELETE", f"/auth/users/{target}", None),
              ("POST", f"/auth/users/{target}/password", {"password": NEW})]
    for who in (tok(base, "viewer@example.com"), tok(base, "op@example.com"), key):
        for m, p, b in routes:
            assert call(base, who, m, p, b).status_code == 403, (m, p)
    assert app.accounts.get_user(target)["role"] == "viewer" and login(base, "viewer@example.com").status_code == 200
    assert app.accounts.get_user_by_email("n@example.com") is None


@pytest.mark.parametrize("change", [{"role": "operator"}, {"disabled": True}, {"display_name": "V"}])
def test_each_change_ends_the_users_earlier_sessions(srv, change):
    base, app = srv
    admin = tok(base, "admin@example.com")
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/auth/me").status_code == 200
    r = call(base, admin, "PATCH", f"/auth/users/{uid(app, 'viewer@example.com')}", change)
    assert r.status_code == 200, r.text
    assert {k: r.json()[k] for k in change} == change
    assert call(base, viewer, "GET", "/auth/me").status_code == 401
    assert call(base, viewer, "GET", "/api/about").status_code == 401
    assert call(base, admin, "GET", "/auth/me").status_code == 200  # the admin's own session is untouched


def test_disable_then_enable(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    v = uid(app, "viewer@example.com")
    assert call(base, admin, "PATCH", f"/auth/users/{v}", {"disabled": True}).status_code == 200
    assert login(base, "viewer@example.com").status_code == 401
    assert call(base, admin, "PATCH", f"/auth/users/{v}", {"disabled": False}).status_code == 200
    assert login(base, "viewer@example.com").status_code == 200


def test_a_bad_change_changes_nothing(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    v = uid(app, "viewer@example.com")
    viewer = tok(base, "viewer@example.com")
    for body in ({}, {"role": "root"}, {"disabled": "yes"}, {"role": "operator", "email": "x@example.com"},
                 {"password_hash": "x"}, {"role": "operator", "disabled": 1}):
        assert call(base, admin, "PATCH", f"/auth/users/{v}", body).status_code == 400, body
    assert app.accounts.get_user(v)["role"] == "viewer"
    assert call(base, viewer, "GET", "/auth/me").status_code == 200  # nothing changed: the session stands
    for m, p in (("PATCH", "/auth/users/nobody"), ("DELETE", "/auth/users/nobody"), ("POST", "/auth/users/nobody/password")):
        assert call(base, admin, m, p, {"role": "viewer"} if m == "PATCH" else {}).status_code == 404


def test_a_set_password_replaces_the_old_and_ends_sessions(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    viewer = tok(base, "viewer@example.com")
    r = call(base, admin, "POST", f"/auth/users/{uid(app, 'viewer@example.com')}/password", {"password": NEW})
    assert r.status_code == 200 and "one_time_password" not in r.json()
    assert call(base, viewer, "GET", "/auth/me").status_code == 401
    assert login(base, "viewer@example.com").status_code == 401
    assert login(base, "viewer@example.com", NEW).json()["user"]["must_change"] is True  # an admin knows it (#598)
    assert call(base, admin, "POST", f"/auth/users/{uid(app, 'viewer@example.com')}/password",
                {"password": "short"}).status_code == 400


def test_a_one_time_password_must_be_replaced_before_anything_else(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    viewer = tok(base, "viewer@example.com")
    r = call(base, admin, "POST", f"/auth/users/{uid(app, 'viewer@example.com')}/password", {})
    assert r.status_code == 200
    once = r.json()["one_time_password"]
    assert len(once) >= 12 and call(base, viewer, "GET", "/auth/me").status_code == 401
    got = login(base, "viewer@example.com", once)
    assert got.status_code == 200 and got.json()["user"]["must_change"] is True
    t = got.json()["token"]
    # only the password change, who am I and sign out: the rest is refused, Haystack included
    assert call(base, t, "GET", "/auth/me").status_code == 200
    for m, p in (("GET", "/alarms"), ("GET", "/rules"), ("GET", "/calcs"), ("GET", "/dashboards")):
        r = call(base, t, m, p)
        assert r.status_code == 403 and r.json().get("must_change") is True, p
    assert call(base, t, "GET", "/api/about").status_code == 401
    assert app.accounts.lookup("viewer@example.com")[0]["must_change"] is True  # so no Haystack SCRAM sign-in either
    # the change itself: the one-time password, then a new one
    assert call(base, t, "POST", "/auth/password", {"current": "wrong one", "new": NEW}).status_code == 403
    assert call(base, t, "POST", "/auth/password", {"current": once, "new": "short"}).status_code == 400
    assert call(base, t, "POST", "/auth/password", {"new": NEW}).status_code == 400
    r = call(base, t, "POST", "/auth/password", {"current": once, "new": NEW})
    assert r.status_code == 200 and r.json()["user"]["must_change"] is False
    fresh = r.json()["token"]
    assert call(base, fresh, "GET", "/alarms").status_code == 200
    assert call(base, t, "GET", "/auth/me").status_code == 401  # the one-time session ended with it
    assert login(base, "viewer@example.com", once).status_code == 401
    assert login(base, "viewer@example.com", NEW).status_code == 200


def test_a_user_created_without_a_password_gets_a_one_time_one(srv):
    base, _app = srv
    admin = tok(base, "admin@example.com")
    r = call(base, admin, "POST", "/auth/users", {"email": "new@example.com", "role": "operator"})
    assert r.status_code == 201 and r.json()["must_change"] is True
    once = r.json()["one_time_password"]
    t = login(base, "new@example.com", once).json()["token"]
    assert call(base, t, "GET", "/alarms").status_code == 403
    assert call(base, t, "POST", "/auth/password", {"current": once, "new": NEW}).status_code == 200


def test_own_password_change_ends_the_other_sessions(srv):
    base, _app = srv
    other = tok(base, "viewer@example.com")
    this = tok(base, "viewer@example.com")
    r = call(base, this, "POST", "/auth/password", {"current": PW, "new": NEW})
    assert r.status_code == 200
    assert call(base, other, "GET", "/auth/me").status_code == 401
    assert call(base, r.json()["token"], "GET", "/auth/me").status_code == 200
    assert call(base, r.json()["token"], "POST", "/auth/password", {"current": NEW, "new": NEW}).status_code == 400


def test_delete_ends_sessions_and_sign_in(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    viewer = tok(base, "viewer@example.com")
    assert call(base, admin, "DELETE", f"/auth/users/{uid(app, 'viewer@example.com')}").status_code == 200
    assert call(base, viewer, "GET", "/auth/me").status_code == 401
    assert login(base, "viewer@example.com").status_code == 401
    assert [u["email"] for u in call(base, admin, "GET", "/auth/users").json()] == ["admin@example.com"]


def test_the_last_enabled_admin_cant_be_removed_demoted_or_disabled(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    me = uid(app, "admin@example.com")
    for m, p, b in (("PATCH", f"/auth/users/{me}", {"role": "operator"}), ("PATCH", f"/auth/users/{me}", {"disabled": True}),
                    ("DELETE", f"/auth/users/{me}", None)):
        r = call(base, admin, m, p, b)
        assert r.status_code == 409 and "last enabled admin" in r.json()["error"], (m, b)
    assert app.accounts.get_user(me)["role"] == "admin" and not app.accounts.get_user(me)["disabled"]
    assert call(base, admin, "GET", "/auth/me").status_code == 200  # refused: the session stands
    # a disabled admin doesn't count as one
    app.accounts.create_user("admin2@example.com", PW, "admin")
    a2 = uid(app, "admin2@example.com")
    assert call(base, admin, "PATCH", f"/auth/users/{a2}", {"disabled": True}).status_code == 200
    assert call(base, admin, "PATCH", f"/auth/users/{me}", {"role": "viewer"}).status_code == 409
    # with another enabled admin, an admin may step down (and is signed out by it)
    assert call(base, admin, "PATCH", f"/auth/users/{a2}", {"disabled": False, "code": True}).status_code == 200
    assert call(base, admin, "PATCH", f"/auth/users/{me}", {"role": "viewer", "sites": "all"}).status_code == 200
    assert call(base, admin, "GET", "/auth/me").status_code == 401
    second = tok(base, "admin2@example.com")
    assert call(base, second, "DELETE", f"/auth/users/{a2}").status_code == 409
    # the primitives the CLI and tests use hold the same line
    from baler.single.accounts import LastAdmin

    for f in (lambda: app.accounts.set_role(a2, "viewer"), lambda: app.accounts.set_disabled(a2, True),
              lambda: app.accounts.delete_user(a2)):
        with pytest.raises(LastAdmin):
            f()


def test_two_admins_demoting_each_other_at_once_leave_one(srv):
    _, app = srv
    app.accounts.create_user("admin2@example.com", PW, "admin")
    ids = [uid(app, "admin@example.com"), uid(app, "admin2@example.com")]
    def demote(i, go, results):
        go.wait()
        try:
            results.append(app.accounts.update_user(i, {"role": "viewer", "sites": None}) is not None)
        except ValueError:
            results.append(False)

    for _ in range(10):
        for i in ids:
            if app.accounts.get_user(i)["role"] != "admin":
                app.accounts.set_role(i, "admin")
            app.accounts.update_user(i, {"code": True})  # so the last holder of the code grant isn't what stops one
        go, results = threading.Barrier(2), []
        ts = [threading.Thread(target=demote, args=(i, go, results)) for i in ids]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert sorted(results) == [False, True]
        assert sum(app.accounts.get_user(i)["role"] == "admin" for i in ids) == 1


def test_external_sign_in_maps_to_an_existing_enabled_user_only(srv):
    """The SSO hook: an identity a provider vouches for opens a session as the matching user, never a new one."""
    base, app = srv
    got = app.accounts.login_external("Viewer@Example.com", "10.0.0.5", "test provider")
    assert got is not None and got[1]["role"] == "viewer"
    assert call(base, got[0], "GET", "/auth/me").json()["email"] == "viewer@example.com"
    assert app.accounts.login_external("nobody@example.com", "10.0.0.5", "test provider") is None
    app.accounts.set_disabled(uid(app, "viewer@example.com"), True)
    assert app.accounts.login_external("viewer@example.com", "10.0.0.5", "test provider") is None
    assert app.accounts.get_user_by_email("nobody@example.com") is None


# ------------------------------------------------------------------ part 3: the audit of administration and auth

def changes(base, token):
    r = call(base, token, "GET", "/auth/changes")
    assert r.status_code == 200, r.text
    return r.json()


def signins(base, token):
    return call(base, token, "GET", "/auth/audit").json()


def test_sign_ins_failures_and_sign_outs_are_audited_with_who_and_where(srv):
    base, _app = srv
    assert login(base, "viewer@example.com", "not the password at all").status_code == 401
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "POST", "/auth/logout").status_code == 200
    admin = tok(base, "admin@example.com")
    rows = signins(base, admin)
    got = [(a["event"], a["who"], a["ip"]) for a in rows if a["who"] == "viewer@example.com"]
    assert got[:3] == [("signed out", "viewer@example.com", "127.0.0.1"),
                       ("signed in", "viewer@example.com", "127.0.0.1"),
                       ("wrong password", "viewer@example.com", "127.0.0.1")]


def test_user_changes_are_audited_with_before_and_after_and_no_secrets(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    made = call(base, admin, "POST", "/auth/users", {"email": "new@example.com", "role": "viewer"}).json()
    one_time = made["one_time_password"]
    vid = uid(app, "new@example.com")
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"role": "operator", "display_name": "Ned"}).status_code == 200
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"disabled": True}).status_code == 200
    assert call(base, admin, "POST", f"/auth/users/{vid}/password", {"password": NEW}).status_code == 200
    assert call(base, admin, "DELETE", f"/auth/users/{vid}").status_code == 200
    rows = [c for c in changes(base, admin) if c["target"] == "new@example.com"][::-1]
    assert [c["event"] for c in rows] == ["user created", "user changed", "user changed", "password reset",
                                          "user deleted"]
    assert all(c["actor"] == "admin@example.com" and c["ip"] == "127.0.0.1" for c in rows)
    assert rows[0]["before"] is None and rows[0]["after"]["role"] == "viewer"
    assert rows[0]["after"]["one_time_password"] is True
    assert rows[1]["before"] == {"role": "viewer", "display_name": None}
    assert rows[1]["after"] == {"role": "operator", "display_name": "Ned"}
    assert rows[2]["before"] == {"disabled": False} and rows[2]["after"] == {"disabled": True}
    assert rows[3]["after"] == {"one_time_password": False, "must_change": True}
    assert rows[4]["before"]["email"] == "new@example.com" and rows[4]["after"] is None
    raw = call(base, admin, "GET", "/auth/changes").text
    assert one_time not in raw and NEW not in raw and "password_hash" not in raw and "pbkdf2" not in raw.lower()


def test_a_refused_change_is_not_audited_as_made(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    before = len(changes(base, admin))
    assert call(base, admin, "PATCH", f"/auth/users/{uid(app, 'admin@example.com')}",
                {"role": "viewer"}).status_code == 409
    assert call(base, admin, "PATCH", f"/auth/users/{uid(app, 'viewer@example.com')}",
                {"role": "nobody"}).status_code == 400
    assert len(changes(base, admin)) == before


def test_api_key_creation_and_revocation_are_audited(srv):
    base, _app = srv
    admin = tok(base, "admin@example.com")
    made = call(base, admin, "POST", "/auth/api-keys", {"name": "grafana", "role": "viewer",
                                                        "user": "viewer@example.com"})
    assert made.status_code == 201, made.text
    key = made.json()
    assert call(base, admin, "DELETE", f"/auth/api-keys/{key['id']}").status_code == 200
    assert call(base, admin, "DELETE", f"/auth/api-keys/{key['id']}").status_code == 200  # again: no second row
    rows = [c for c in changes(base, admin) if c["target"] == "grafana"][::-1]
    assert [c["event"] for c in rows] == ["API key created", "API key revoked"]
    assert rows[0]["after"]["user"] == "viewer@example.com" and rows[0]["after"]["role"] == "viewer"
    assert rows[1]["before"]["revoked_at"] is None and rows[1]["after"]["revoked_at"] is not None
    assert key["key"] not in call(base, admin, "GET", "/auth/changes").text


def test_the_change_audit_is_admin_only_and_bounded(srv, monkeypatch):
    from baler.single import accounts as acc

    base, app = srv
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/auth/changes").status_code == 403
    monkeypatch.setattr(acc, "KEEP", 5)
    for i in range(12):
        app.accounts.record("test", None, "user changed", f"u{i}@example.com")
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM access_audit").fetchone()[0] <= 6
    admin = tok(base, "admin@example.com")
    assert changes(base, admin)[0]["target"] == "u11@example.com"
    assert len(call(base, admin, "GET", "/auth/changes?limit=2").json()) == 2


# ------------------------------------------------------------------ part 4: saving code is its own grant

FN = {"name": "f_grant", "code": "def f_grant():\n    return 1\n"}


def test_saving_code_needs_admin_and_the_grant_which_is_audited(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")  # the install's first admin: it has the grant
    assert app.accounts.create_user("second@example.com", PW, "admin")["code"] is False
    sid = uid(app, "second@example.com")
    second = tok(base, "second@example.com")
    r = call(base, second, "POST", "/script/functions", FN)
    me = call(base, second, "GET", "/auth/me").json()  # said before they type, and in the refusal, with who can allow it
    assert me["may_save_code"] is False and me["code_refused"] == r.json()["error"]
    assert call(base, admin, "GET", "/auth/me").json()["may_save_code"] is True
    assert "code_refused" not in call(base, tok(base, "viewer@example.com"), "GET", "/auth/me").json()
    given = call(base, second, "PATCH", f"/auth/users/{sid}", {"code": True})
    assert given.status_code == 403 and "ask admin@example.com" in given.json()["error"]
    assert r.status_code == 403 and "may save code" in r.json()["error"] and "admin@example.com" in r.json()["error"]
    ran = call(base, second, "POST", "/script/run", {"code": "1"})  # the Console runs any code: the same grant (#611)
    assert ran.status_code == 403 and ran.json()["error"] == me["code_refused"] and "Console" in me["code_refused"]
    assert not [r for r in call(base, admin, "GET", "/auth/audit").json() if r["event"] == "Console run"]
    assert call(base, admin, "PATCH", f"/auth/users/{sid}", {"code": True}).json()["code"] is True
    second = tok(base, "second@example.com")  # the change ended their session
    assert call(base, second, "POST", "/script/functions", FN).status_code == 200
    assert call(base, second, "POST", "/script/run", {"code": "1 + 1"}).json()["value"] == 2
    assert call(base, admin, "PATCH", f"/auth/users/{sid}", {"code": False}).status_code == 200
    second = tok(base, "second@example.com")
    assert call(base, second, "POST", "/script/functions", FN).status_code == 403
    rows = [c for c in changes(base, admin) if c["target"] == "second@example.com"][::-1]
    assert [c["event"] for c in rows] == ["code granted", "code taken away"]
    assert rows[0]["before"] == {"code": False} and rows[0]["after"] == {"code": True}


def test_the_grant_is_for_admins_and_goes_with_a_demotion(srv):
    base, app = srv
    admin = tok(base, "admin@example.com")
    vid = uid(app, "viewer@example.com")
    r = call(base, admin, "PATCH", f"/auth/users/{vid}", {"code": True})
    assert r.status_code == 400 and not app.accounts.get_user(vid)["code"]
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"code": "yes"}).status_code == 400
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"role": "admin", "code": True}).json()["code"] is True
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"role": "operator", "sites": "all"}).json()["code"] is False
    assert call(base, admin, "PATCH", f"/auth/users/{vid}", {"role": "admin"}).json()["code"] is False  # not back


def test_a_key_saves_code_only_for_an_admin_with_the_grant(srv):
    base, _app = srv
    admin = tok(base, "admin@example.com")
    mine = call(base, admin, "POST", "/auth/api-keys", {"name": "mine", "role": "admin",
                                                        "user": "admin@example.com"}).json()["key"]
    wide = call(base, admin, "POST", "/auth/api-keys", {"name": "wide", "role": "admin"}).json()["key"]
    assert call(base, mine, "POST", "/script/functions", FN).status_code == 200
    r = call(base, wide, "POST", "/script/functions", FN)
    assert r.status_code == 403 and "may save code" in r.json()["error"] and "admin@example.com" in r.json()["error"]
    assert call(base, wide, "GET", "/auth/users").status_code == 200  # still an admin key otherwise


def test_the_first_admin_of_a_new_install_has_the_grant(tmp_path):
    from baler.single.accounts import SingleAccounts
    from baler.single.db import Pool

    pool = Pool(tmp_path / "baler.db")
    try:
        acc = SingleAccounts(pool)
        assert acc.create_user("dev@site1", PW, "device")["code"] is False  # a device made first changes nothing
        assert acc.create_user("first@example.com", PW, "admin")["code"] is True
        assert acc.create_user("later@example.com", PW, "admin")["code"] is False
    finally:
        pool.close()


def test_an_upgrade_gives_existing_admins_the_grant_once_and_says_so(tmp_path):
    import sqlite3

    from baler.single.accounts import SingleAccounts
    from baler.single.db import Pool

    path = tmp_path / "baler.db"
    old = sqlite3.connect(path)  # users as they were before the grant
    old.execute("CREATE TABLE users (id TEXT PRIMARY KEY, org_id TEXT NOT NULL, email TEXT NOT NULL UNIQUE,"
                " password_hash TEXT NOT NULL, role TEXT NOT NULL, display_name TEXT, created_at REAL NOT NULL,"
                " disabled INTEGER NOT NULL DEFAULT 0)")
    for i, (email, role) in enumerate((("a1@example.com", "admin"), ("a2@example.com", "admin"),
                                       ("op@example.com", "operator"))):
        old.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?,0)", (f"u{i}", "single", email, "x$y", role, None, 0.0))
    old.commit()
    old.close()
    for _ in range(2):  # opened twice: granted once
        pool = Pool(path)
        try:
            acc = SingleAccounts(pool)
            assert {u["email"]: u["code"] for u in acc.list_users()} == {
                "a1@example.com": True, "a2@example.com": True, "op@example.com": False}
            got = [(c["actor"], c["event"], c["target"]) for c in acc.changes()]
            assert sorted(got) == [("upgrade", "code granted", "a1@example.com"),
                                   ("upgrade", "code granted", "a2@example.com")]
        finally:
            pool.close()


def test_only_an_admin_holding_the_grant_may_give_it(srv):
    """Review finding: any admin could give themself the grant. Now only one who holds it may give it; any admin
    may take it away (the safe direction)."""
    base, app = srv
    admin = tok(base, "admin@example.com")
    app.accounts.create_user("plain@example.com", PW, "admin")
    pid = uid(app, "plain@example.com")
    plain = tok(base, "plain@example.com")
    r = call(base, plain, "PATCH", f"/auth/users/{pid}", {"code": True})
    assert r.status_code == 403 and not app.accounts.get_user(pid)["code"]
    assert call(base, admin, "PATCH", f"/auth/users/{pid}", {"code": True}).status_code == 200  # a holder may
    plain = tok(base, "plain@example.com")
    assert call(base, plain, "PATCH", f"/auth/users/{uid(app, 'admin@example.com')}", {"code": False}).status_code == 200


def test_the_code_grant_is_not_taken_from_its_last_holder(srv):
    """#611: only a holder can give it, so with the last one gone nobody could save code or use the Console again."""
    from baler.single.accounts import LastAdmin

    base, app = srv
    acc = app.accounts
    acc.create_user("plain@example.com", PW, "admin")
    hid, pid = uid(app, "admin@example.com"), uid(app, "plain@example.com")
    plain = tok(base, "plain@example.com")
    own = call(base, plain, "POST", "/auth/api-keys", {"name": "own", "role": "admin", "user": pid}).json()["key"]
    path = f"/auth/users/{hid}"

    def refused():
        for method, body in (("PATCH", {"code": False}), ("PATCH", {"role": "operator", "sites": "all"}), ("DELETE", None)):
            r = call(base, plain, method, path, body)
            assert r.status_code == 409 and "may save code" in r.json()["error"], (method, body, r.text)
        with pytest.raises(LastAdmin):
            acc.set_role(hid, "viewer")
        assert acc.get_user(hid)["code"] and acc.get_user(hid)["role"] == "admin"

    refused()
    # an account that must be locked out now still can be; it keeps the grant, and any admin can enable it again
    assert call(base, plain, "PATCH", path, {"disabled": True}).status_code == 200
    refused()
    assert call(base, plain, "PATCH", path, {"disabled": False}).json()["code"] is True
    # a second holder who is disabled doesn't count; an enabled one does
    acc.update_user(pid, {"code": True})
    acc.create_user("third@example.com", PW, "admin")
    acc.set_disabled(pid, True)
    plain = tok(base, "third@example.com")
    refused()
    acc.set_disabled(pid, False)
    assert call(base, own, "POST", "/script/functions", FN).status_code == 200  # a key made before the grant has it too
    assert call(base, plain, "PATCH", path, {"code": False}).status_code == 200
    assert acc.code_givers() == ["plain@example.com"]


def test_a_device_account_name_says_one_plain_site(srv):
    base, _app = srv
    admin = tok(base, "admin@example.com")
    for name in ("x@+", "x@#", "windrow@", "w@site-a/sub"):
        r = call(base, admin, "POST", "/auth/users", {"email": name, "password": PW, "role": "device"})
        assert r.status_code == 400, (name, r.text)
    assert call(base, admin, "POST", "/auth/users", {"email": "w@site-a.b_c", "password": PW,
                                                     "role": "device"}).status_code == 201


def test_only_a_holder_of_the_code_grant_can_act_as_one(srv):
    """An admin without the grant can't take it through another admin's key or password; a holder can do both."""
    base, app = srv
    acc = app.accounts
    acc.create_user("plain@example.com", PW, "admin")
    acc.create_user("later@example.com", PW, "admin")
    holder, plain = tok(base, "admin@example.com"), tok(base, "plain@example.com")
    hid, pid = uid(app, "admin@example.com"), uid(app, "plain@example.com")
    assert acc.get_user(hid)["code"] and not acc.get_user(pid)["code"]
    mine = call(base, plain, "POST", "/auth/api-keys", {"name": "own", "role": "admin", "user": pid})
    wide = call(base, plain, "POST", "/auth/api-keys", {"name": "wide", "role": "admin"})
    assert mine.status_code == wide.status_code == 201
    for who in (plain, mine.json()["key"], wide.json()["key"]):
        before = acc.get_user(hid)["password_hash"]
        for owner in (hid, "admin@example.com", "later@example.com"):  # nor one who may be given the grant later
            r = call(base, who, "POST", "/auth/api-keys", {"name": "borrowed", "role": "admin", "user": owner})
            assert r.status_code == 403 and "may save code" in r.json()["error"] and "admin@example.com" in r.json()["error"], (owner, r.text)
        for body in ({}, {"password": "another long password 1"}):
            r = call(base, who, "POST", f"/auth/users/{hid}/password", body)
            assert r.status_code == 403 and "may save code" in r.json()["error"] and "admin@example.com" in r.json()["error"], r.text
        assert acc.get_user(hid)["password_hash"] == before
        assert call(base, who, "PATCH", f"/auth/users/{pid}", {"code": True}).status_code == 403
        assert call(base, who, "POST", "/script/functions", FN).status_code == 403
    for role in (" admin", "admin\n", "\tadmin ", "ADMIN", "Admin", ["admin"]):  # however it is spelt: refused, or no such role
        r = call(base, plain, "POST", "/auth/api-keys", {"name": "borrowed", "role": role, "user": hid})
        assert r.status_code == (403 if isinstance(role, str) and role.strip() == "admin" else 400), (role, r.text)
    for who in (f"%20{hid}", f"{hid}%20", hid.upper(), f"{hid}/"):  # the reset reads the person from the path only
        assert call(base, plain, "POST", f"/auth/users/{who}/password", {}).status_code in (403, 404), who
    assert acc.get_user(hid)["password_hash"] == before
    assert "borrowed" not in {k["name"] for k in acc.list_api_keys()}
    # what an admin without it could do and still can: a lesser key, and a password of someone without the grant
    assert call(base, plain, "POST", "/auth/api-keys", {"name": "read", "role": "viewer", "user": hid}).status_code == 201
    assert call(base, plain, "POST", f"/auth/users/{uid(app, 'viewer@example.com')}/password", {}).status_code == 200
    # nor is the grant left behind by a demotion, a removal or being disabled: no way round through those
    assert call(base, holder, "POST", "/auth/api-keys", {"name": "ok", "role": "admin", "user": pid}).status_code == 201
    assert call(base, holder, "PATCH", f"/auth/users/{pid}", {"code": True}).status_code == 200
    other = uid(app, "later@example.com")
    later = tok(base, "later@example.com")
    assert call(base, later, "PATCH", f"/auth/users/{pid}", {"disabled": True}).status_code == 200
    assert call(base, later, "POST", f"/auth/users/{pid}/password", {}).status_code == 403  # disabled, still a holder
    assert call(base, later, "PATCH", f"/auth/users/{pid}", {"role": "viewer", "sites": "all"}).status_code == 200
    assert call(base, later, "PATCH", f"/auth/users/{pid}", {"role": "admin", "disabled": False}).json()["code"] is False
    assert not acc.get_user(other)["code"]
    assert call(base, holder, "POST", f"/auth/users/{hid}/password", {"password": PW}).status_code == 200


def test_a_reset_by_a_holder_of_the_grant_must_still_be_replaced(srv):
    base, app = srv
    app.accounts.create_user("two@example.com", PW, "admin")
    app.accounts.create_user("plain@example.com", PW, "admin")
    two = uid(app, "two@example.com")
    holder, plain = tok(base, "admin@example.com"), tok(base, "plain@example.com")
    assert call(base, holder, "PATCH", f"/auth/users/{two}", {"code": True}).status_code == 200
    typed = {"password": "a typed long password 1"}
    assert call(base, plain, "POST", f"/auth/users/{two}/password", typed).status_code == 403
    assert not app.accounts.get_user(two)["must_change"]
    assert call(base, holder, "POST", f"/auth/users/{two}/password", typed).status_code == 200
    assert app.accounts.get_user(two)["must_change"]


def test_the_command_line_gets_back_in_when_the_only_holder_of_the_grant_lost_their_password(srv):
    """The recovery step in single-node-sign-in.mdx: `api-key create --role admin --user <them>`, beside the server."""
    import os
    import subprocess
    import sys

    base, app = srv
    app.accounts.create_user("plain@example.com", PW, "admin")
    hid = uid(app, "admin@example.com")
    assert call(base, tok(base, "plain@example.com"), "POST", f"/auth/users/{hid}/password", {}).status_code == 403
    r = subprocess.run([sys.executable, "-m", "baler.single", "api-key", "create", "--data", os.path.dirname(app.pool.path),
                        "--name", "recovery", "--role", "admin", "--user", "admin@example.com", "--expires-days", "1"],
                       capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
    key = r.stdout.strip().splitlines()[-1]
    assert next(u for u in call(base, key, "GET", "/auth/users").json() if u["email"] == "admin@example.com")["id"] == hid
    r = call(base, key, "POST", f"/auth/users/{hid}/password", {})
    assert r.status_code == 200, r.text
    once = r.json()["one_time_password"]
    r = login(base, "admin@example.com", once)
    assert r.status_code == 200 and r.json()["user"]["must_change"] is True
    r = call(base, r.json()["token"], "POST", "/auth/password", {"current": once, "new": NEW})
    assert r.status_code == 200 and call(base, r.json()["token"], "POST", "/script/functions", FN).status_code < 300
