"""#595: which passwords are refused, wherever one is set, and the stricter rules an admin can add. #598: a password an
admin set for someone else is replaced at their next sign-in."""

from __future__ import annotations

import sys
import time

import pytest

pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_users import NEW, PW, call, changes, login, srv, tok, uid  # noqa: F401

from baler.single import passwords

WEAK = [("aaaaaaaaaaaa", "5 different"), ("aabbaabbccdd", "5 different"), ("123456789012", "run of"),
        ("210987654321", "run of"), ("abcdefgh1234", "run of"), ("qwerasdfzxcv", "run of"),
        ("Passw0rd!2024", "commonly used"), ("administrator", "commonly used"), ("1234sunshine99", "commonly used"),
        ("tq7 zptq7 zp", "part repeated"), ("jane.smith-81", "name or the first part"),
        ("SMITH river 4 oak", "name or the first part"), ("janesmith##881", "name or the first part"),
        ("eleven char", "at least 12"), ("ab3$" * 80 + "xyzw", "at most 256")]


@pytest.mark.parametrize("pw,why", WEAK)
def test_a_weak_password_is_refused_with_a_reason_that_does_not_repeat_it(pw, why):
    with pytest.raises(ValueError, match=why) as exc:
        passwords.check(pw, "jane.smith@example.com", "Jane Smith")
    assert pw not in str(exc.value)


@pytest.mark.parametrize("pw", [PW, NEW, "847261950384", "river oak tin 4", "jan likes long walks", "xK9-vqTr22mLp"])
def test_an_ordinary_long_password_is_taken(pw):
    passwords.check(pw, "jane.smith@example.com", "Jane Smith")
    passwords.check(pw, "jo@example.com", None)  # a name under 4 letters is in too many words to refuse


def test_every_way_to_set_a_password_refuses_a_weak_one(srv, tmp_path, monkeypatch):  # noqa: F811
    from baler.single.__main__ import main
    from baler.single.app import App, make_server

    base, app = srv
    admin, viewer = tok(base, "admin@example.com"), tok(base, "viewer@example.com")
    v = uid(app, "viewer@example.com")
    for r in (call(base, admin, "POST", "/auth/users", {"email": "new@example.com", "role": "viewer", "password": "Passw0rd!2024"}),
              call(base, admin, "POST", f"/auth/users/{v}/password", {"password": "my viewer account"}),
              call(base, viewer, "POST", "/auth/password", {"current": PW, "new": "123456789012"})):
        assert r.status_code == 400 and r.json()["error"].startswith("password must not"), r.text
    assert login(base, "viewer@example.com").status_code == 200  # nothing changed
    with pytest.raises(ValueError, match="commonly used"):
        monkeypatch.setattr(sys, "argv", ["baler", "create-admin", "--data", str(tmp_path / "cli"), "--email", "a@example.com",
                                          "--password", "Passw0rd!2024"])
        main()
    fresh = App(tmp_path / "fresh", graph_in_memory=True)
    server = make_server(fresh, "127.0.0.1", 0)
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/auth/setup"
        r = requests.post(url, json={"email": "owner@example.com", "password": "the owner of it"}, timeout=10)
        assert r.status_code == 400 and "first part of their email" in r.json()["error"]
        assert requests.post(url, json={"email": "owner@example.com", "password": PW}, timeout=10).status_code == 201
    finally:
        server.shutdown()
        fresh.close()


def test_a_password_already_in_use_keeps_working(srv):  # noqa: F811
    from baler import auth

    base, app = srv
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE email = 'viewer@example.com'", (auth.hash_password("aaaaaaaaaaaa"),))
    assert login(base, "viewer@example.com", "aaaaaaaaaaaa").status_code == 200


def test_an_admin_sees_the_policy_and_can_ask_for_more_kinds_of_character(srv):  # noqa: F811
    from baler.single.app import _one_time_password

    base, app = srv
    admin = tok(base, "admin@example.com")
    row = next(s for s in call(base, admin, "GET", "/settings").json() if s["key"] == "sign_in")
    assert row["value"]["password_kinds"] == 1 and row["value"]["password_days"] == 0
    assert "12 characters" in row["rules"][0] and "5 wrong passwords" in row["rules"][1]
    for bad in ({"password_kinds": 5}, {"password_kinds": "2"}, {"password_days": -1}, {"password_days": True}, {"nope": 1}, 3):
        assert call(base, admin, "PATCH", "/settings", {"sign_in": bad}).status_code == 400, bad
    assert call(base, admin, "PATCH", "/settings", {"sign_in": {"password_kinds": 4}}).status_code == 200
    v = uid(app, "viewer@example.com")
    r = call(base, admin, "POST", f"/auth/users/{v}/password", {"password": NEW})
    assert r.status_code == 400 and "at least 4 of" in r.json()["error"]
    assert call(base, admin, "POST", f"/auth/users/{v}/password", {"password": "Another long one, 2"}).status_code == 200
    for _ in range(50):
        passwords.check(_one_time_password(), kinds=4)  # the server's own meet any rule
    app.accounts.create_user("windrow@site-a", "tq7zpwm4kd9xhs", "device")  # a machine's password: the rule is for people


def test_an_expired_password_must_be_replaced_before_anything_else(srv):  # noqa: F811
    base, app = srv
    admin, viewer = tok(base, "admin@example.com"), tok(base, "viewer@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "k", "role": "viewer", "user": "viewer@example.com"}).json()["key"]
    with app.pool.connection() as conn:  # set 31 days ago
        conn.execute("UPDATE users SET password_at = ? WHERE email = 'viewer@example.com'", (time.time() - 31 * 86400,))
    assert call(base, viewer, "GET", "/alarms").status_code == 200  # no expiry unless an admin asks for it
    assert call(base, admin, "PATCH", "/settings", {"sign_in": {"password_days": 30}}).status_code == 200
    assert call(base, admin, "GET", "/alarms").status_code == 200  # the admin's is new
    assert call(base, viewer, "GET", "/alarms").json()["must_change"] is True  # an open session too
    assert call(base, viewer, "GET", "/api/about").status_code == 401
    assert call(base, viewer, "GET", "/auth/me").json()["must_change"] is True
    assert app.accounts.lookup("viewer@example.com")[0]["must_change"] is True  # refused by ScramLogin
    assert call(base, key, "GET", "/alarms").status_code == 200  # an API key has no password
    r = login(base, "viewer@example.com")
    assert r.status_code == 200 and r.json()["user"]["must_change"] is True
    r = call(base, r.json()["token"], "POST", "/auth/password", {"current": PW, "new": NEW})
    assert r.status_code == 200 and r.json()["user"]["must_change"] is False
    assert call(base, r.json()["token"], "GET", "/alarms").status_code == 200


# ------------------------------------------------------------------ #598: a password an admin set for someone else

def test_a_password_an_admin_types_for_someone_else_must_be_replaced(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "k", "role": "viewer", "user": "viewer@example.com"}).json()["key"]
    v = uid(app, "viewer@example.com")
    assert call(base, admin, "POST", f"/auth/users/{v}/password", {"password": NEW}).status_code == 200
    r = call(base, admin, "POST", "/auth/users", {"email": "typed@example.com", "role": "operator", "password": NEW})
    assert r.status_code == 201 and r.json()["must_change"] is True and "one_time_password" not in r.json()
    for email in ("viewer@example.com", "typed@example.com"):
        t = tok(base, email, NEW)
        for m, p in (("GET", "/alarms"), ("GET", "/dashboards"), ("POST", "/writes"), ("GET", "/auth/users")):
            r = call(base, t, m, p, {} if m == "POST" else None)
            assert r.status_code == 403 and r.json().get("must_change") is True, (m, p)
        assert call(base, t, "GET", "/api/about").status_code == 401
        assert app.accounts.lookup(email)[0]["must_change"] is True  # refused by ScramLogin
        assert call(base, t, "POST", "/auth/password", {"current": NEW, "new": NEW}).status_code == 400  # not kept as it is
        r = call(base, t, "POST", "/auth/password", {"current": NEW, "new": PW})
        assert r.status_code == 200 and call(base, r.json()["token"], "GET", "/alarms").status_code == 200
    assert call(base, key, "GET", "/alarms").status_code == 200  # an API key is not affected
    row = next(c for c in changes(base, admin) if c["event"] == "password reset")
    assert row["target"] == "viewer@example.com" and row["after"] == {"one_time_password": False, "must_change": True}
    # an admin who has yet to choose a password isn't told who may save code (#494): the names come after it
    call(base, admin, "POST", "/auth/users", {"email": "new-admin@example.com", "role": "admin", "password": NEW})
    t = tok(base, "new-admin@example.com", NEW)
    me = call(base, t, "GET", "/auth/me")
    assert me.json()["must_change"] is True and "code_refused" not in me.json()
    t = call(base, t, "POST", "/auth/password", {"current": NEW, "new": PW}).json()["token"]
    assert "admin@example.com" in call(base, t, "GET", "/auth/me").json()["code_refused"]


def test_an_admins_own_reset_and_a_devices_password_are_not_forced(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    r = call(base, admin, "POST", "/auth/users", {"email": "windrow@site-a", "role": "device", "password": NEW})
    assert r.status_code == 201 and r.json()["must_change"] is False  # it never signs in, so it could never change it
    assert call(base, admin, "POST", f"/auth/users/{r.json()['id']}/password", {}).status_code == 200
    assert app.accounts.get_user_by_email("windrow@site-a")["must_change"] is False
    me = uid(app, "admin@example.com")
    assert call(base, admin, "POST", f"/auth/users/{me}/password", {"password": NEW}).status_code == 200
    assert login(base, "admin@example.com", NEW).json()["user"]["must_change"] is False


@pytest.mark.parametrize("how", ["route", "set_role"])
def test_a_device_account_made_a_persons_must_choose_a_new_password(srv, how):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    app.accounts.create_user("windrow@site-a", NEW, "device")
    d = uid(app, "windrow@site-a")
    if how == "route":
        assert call(base, admin, "PATCH", f"/auth/users/{d}", {"display_name": "Gateway"}).json()["must_change"] is False
        r = call(base, admin, "PATCH", f"/auth/users/{d}", {"role": "viewer", "sites": "all"})
        assert r.status_code == 200 and r.json()["must_change"] is True, r.text
    else:
        assert app.accounts.set_role(d, "admin")
    t = tok(base, "windrow@site-a", NEW)
    assert call(base, t, "GET", "/alarms").json()["must_change"] is True
    r = call(base, t, "POST", "/auth/password", {"current": NEW, "new": PW})
    assert r.status_code == 200 and call(base, r.json()["token"], "GET", "/alarms").status_code == 200


def test_only_an_admin_sets_the_message_before_sign_in_and_anyone_may_read_it(srv):  # noqa: F811
    """#552."""
    base, _app = srv
    admin, viewer = tok(base, "admin@example.com"), tok(base, "viewer@example.com")
    assert requests.get(base + "/auth/setup").json() == {"needsSetup": False}
    assert call(base, viewer, "PATCH", "/settings", {"login_banner": "mine"}).status_code == 403
    for bad in (7, None, "x" * 2001):
        assert call(base, admin, "PATCH", "/settings", {"login_banner": bad}).status_code == 400
    assert call(base, admin, "PATCH", "/settings", {"login_banner": " Authorized use only. "}).status_code == 200
    assert requests.get(base + "/auth/setup").json() == {"needsSetup": False, "banner": "Authorized use only."}
    assert call(base, admin, "PATCH", "/settings", {"login_banner": ""}).status_code == 200
    assert requests.get(base + "/auth/setup").json() == {"needsSetup": False}
    rows = [r for r in call(base, admin, "GET", "/settings/audit").json() if r["key"] == "login_banner"]
    assert [(r["before"], r["after"]) for r in rows] == [("Authorized use only.", ""), (None, "Authorized use only.")]
