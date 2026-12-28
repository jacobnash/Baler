"""#597: a session nobody uses ends, by a limit an admin sets; the page's own refreshes are not use; an admin sees the
open sessions and can end one. Time passes here by moving the stored last use back (accounts.touch writes it)."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter

import pytest

pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_users import PW, call, changes, srv, tok, uid  # noqa: F401

from baler.single.accounts import BACKGROUND


def idle(app, minutes, email=None):
    """As if every session (or one user's) had last been used that long ago."""
    with app.pool.connection() as conn:
        conn.execute("UPDATE sessions SET seen = seen - ? WHERE ? IS NULL OR user_id = (SELECT id FROM users WHERE email = ?)",
                     (minutes * 60, email, email))


def rules(base, admin, **kw):
    r = call(base, admin, "PATCH", "/settings", {"sign_in": kw})
    assert r.status_code == 200, r.text


def test_an_admin_or_operator_session_ends_after_30_idle_minutes_and_says_so(srv):  # noqa: F811
    base, app = srv
    app.accounts.create_user("op@example.com", PW, "operator")
    for email in ("admin@example.com", "op@example.com"):
        t = tok(base, email)
        assert call(base, t, "GET", "/auth/me").status_code == 200
        idle(app, 29, email)
        assert call(base, t, "GET", "/alarms").status_code == 200  # used: the 30 minutes start again
        idle(app, 29, email)
        assert call(base, t, "GET", "/api/about").status_code == 200  # by a Haystack request too
        idle(app, 31, email)
        assert call(base, t, "GET", "/api/about").status_code == 401
        r = call(base, t, "GET", "/alarms")
        assert r.status_code == 401 and r.json()["idle_minutes"] == 30 and "without use" in r.json()["error"], r.text
        assert call(base, t, "GET", "/auth/me").status_code == 401  # asking again does not bring it back
        assert call(base, tok(base, email), "GET", "/alarms").status_code == 200


def test_a_viewer_is_not_signed_out_for_idling_unless_an_admin_says_so(srv):  # noqa: F811
    base, app = srv
    admin, viewer = tok(base, "admin@example.com"), tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/alarms").status_code == 200
    idle(app, 11 * 60, "viewer@example.com")
    assert call(base, viewer, "GET", "/alarms").status_code == 200  # a wall display
    rules(base, admin, idle_minutes_viewer=15)
    idle(app, 16, "viewer@example.com")
    assert call(base, viewer, "GET", "/alarms").json()["idle_minutes"] == 15


def test_the_pages_own_refreshes_are_answered_but_are_not_use(srv):  # noqa: F811
    base, app = srv
    t = tok(base, "admin@example.com")
    assert call(base, t, "GET", "/auth/me").status_code == 200

    def poll():
        return requests.get(base + "/alarms", timeout=10, headers={"Authorization": f"Bearer {t}", BACKGROUND: "1"}).status_code

    for _ in range(3):
        assert poll() == 200
        idle(app, 9)
    assert poll() == 200
    idle(app, 5)
    assert poll() == 401


def test_a_session_with_no_recorded_use_is_measured_from_its_sign_in(srv, monkeypatch):  # noqa: F811
    from baler import auth

    base, app = srv
    now = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: now - 31 * 60)
    old = auth.issue_session_token(app.accounts.get_user_by_email("admin@example.com"), [])
    monkeypatch.undo()
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET tokens_after = 0")
    assert call(base, old, "GET", "/alarms").json()["idle_minutes"] == 30


def test_the_limit_can_be_changed_or_turned_off_within_bounds(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    for bad in (4, 1, -1, 721, "30", 7.5, True, None):
        assert call(base, admin, "PATCH", "/settings", {"sign_in": {"idle_minutes": bad}}).status_code == 400, bad
    rules(base, admin, idle_minutes=0)
    idle(app, 11 * 60)
    assert call(base, admin, "GET", "/alarms").status_code == 200
    rules(base, admin, idle_minutes=5)
    idle(app, 6)
    assert call(base, admin, "GET", "/alarms").json()["idle_minutes"] == 5
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "PATCH", "/settings", {"sign_in": {"idle_minutes": 0}}).status_code == 403


def test_an_api_key_never_idles_out(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "k", "role": "admin"}).json()["key"]
    assert call(base, key, "GET", "/alarms").status_code == 200
    idle(app, 600)
    assert call(base, key, "GET", "/alarms").status_code == 200
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1  # the admin's; a key is not a session


def test_an_admin_sees_the_open_sessions_and_ends_one(srv):  # noqa: F811
    base, app = srv
    admin, one, two = tok(base, "admin@example.com"), tok(base, "viewer@example.com"), tok(base, "viewer@example.com")
    for t in (one, two):
        assert call(base, t, "GET", "/auth/me").status_code == 200
        assert call(base, t, "GET", "/auth/sessions").status_code == 403
    got = call(base, admin, "GET", "/auth/sessions").json()
    assert sorted(s["email"] for s in got) == ["admin@example.com", "viewer@example.com", "viewer@example.com"]
    assert [s["email"] for s in got if s["current"]] == ["admin@example.com"]
    assert all(s["ip"] == "127.0.0.1" and s["started"] <= s["seen"] + 1 for s in got)
    import jwt

    sid = jwt.decode(one, options={"verify_signature": False})["jti"]
    assert call(base, one, "DELETE", f"/auth/sessions/{sid}").status_code == 403
    assert call(base, admin, "DELETE", f"/auth/sessions/{sid}").status_code == 200
    assert call(base, one, "GET", "/auth/me").status_code == 401
    assert call(base, two, "GET", "/auth/me").status_code == 200  # only the one
    assert call(base, admin, "DELETE", f"/auth/sessions/{sid}").status_code == 404
    row = changes(base, admin)[0]
    assert (row["event"], row["actor"], row["target"]) == ("session ended", "admin@example.com", "viewer@example.com")
    assert sid not in str(row)
    # one ended another way is not listed: signed out, the account changed, idle too long
    call(base, two, "POST", "/auth/logout")
    third = tok(base, "viewer@example.com")
    assert call(base, third, "GET", "/auth/me").status_code == 200
    app.accounts.set_disabled(uid(app, "viewer@example.com"), True)
    assert [s["email"] for s in call(base, admin, "GET", "/auth/sessions").json()] == ["admin@example.com"]


@pytest.mark.parametrize("path", ["/auth/me", "/api/about"])
def test_a_read_is_answered_at_once_while_another_writer_holds_the_database(srv, path):  # noqa: F811
    base, app = srv
    t = tok(base, "admin@example.com")
    assert call(base, t, "GET", path).status_code == 200
    idle(app, 2)  # the last use is due to be written again
    other = sqlite3.connect(app.pool.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert call(base, t, "GET", path).status_code == 200
        assert time.monotonic() - start < 5
        idle_since = other.execute("SELECT seen FROM sessions").fetchone()[0]
        assert time.time() - idle_since > 100  # that use was not recorded
        # nor does the end of an idle session wait: refused all the same
        other.execute("UPDATE sessions SET seen = seen - 3600")
        other.execute("COMMIT")
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert call(base, t, "GET", path).status_code == 401
        assert time.monotonic() - start < 5
    finally:
        other.close()
    with app.pool.connection() as conn:  # every other write still waits its turn
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    assert call(base, tok(base, "admin@example.com"), "GET", path).status_code == 200


def test_a_session_that_only_refreshes_is_listed_can_be_ended_and_still_idles_out(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")

    def poll(t):
        return requests.get(base + "/alarms", timeout=10, headers={"Authorization": f"Bearer {t}", BACKGROUND: "1"}).status_code

    def listed():
        return [s for s in call(base, admin, "GET", "/auth/sessions").json() if s["email"] == "op@example.com"]

    app.accounts.create_user("op@example.com", PW, "operator")
    t = tok(base, "op@example.com")
    assert poll(t) == 200
    (s,) = listed()
    assert s["seen"] == s["started"]  # as last used when it signed in
    assert call(base, admin, "DELETE", f"/auth/sessions/{s['id']}").status_code == 200
    assert poll(t) == 401 and listed() == []
    t = tok(base, "op@example.com")
    assert poll(t) == 200
    idle(app, 29, "op@example.com")
    assert poll(t) == 200
    idle(app, 2, "op@example.com")
    assert poll(t) == 401


def test_a_session_ended_for_idling_stays_ended_when_the_limit_is_raised(srv):  # noqa: F811
    base, app = srv
    app.accounts.create_user("op@example.com", PW, "operator")
    admin, t = tok(base, "admin@example.com"), tok(base, "op@example.com")
    assert call(base, t, "GET", "/auth/me").status_code == 200
    idle(app, 31, "op@example.com")
    for _ in range(2):  # each request that finds it ended says why
        assert call(base, t, "GET", "/alarms").json()["idle_minutes"] == 30
    rules(base, admin, idle_minutes=0)
    assert call(base, t, "GET", "/alarms").status_code == 401
    assert call(base, t, "GET", "/api/about").status_code == 401
    assert [s["email"] for s in call(base, admin, "GET", "/auth/sessions").json()] == ["admin@example.com"]


def test_a_persons_key_works_while_their_own_sign_in_is_idle_or_must_change(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "k", "role": "viewer", "user": "viewer@example.com"}).json()["key"]
    rules(base, admin, idle_minutes_viewer=5, password_days=30)
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/alarms").status_code == 200
    idle(app, 10, "viewer@example.com")
    assert call(base, viewer, "GET", "/alarms").status_code == 401
    r = call(base, admin, "POST", f"/auth/users/{uid(app, 'viewer@example.com')}/password", {})
    assert r.status_code == 200 and app.accounts.get_user_by_email("viewer@example.com")["must_change"]
    for path in ("/alarms", "/api/about"):
        assert call(base, key, "GET", path).status_code == 200


def test_a_refusal_with_a_last_use_due_is_quick_and_both_writes_get_through(srv, monkeypatch):  # noqa: F811
    """The last use waits 0.2 s and the refusal's audit entry 0.1 s for another writer, one after the other. Many
    callers at once are all answered, and what they counted is all there."""
    from concurrent.futures import ThreadPoolExecutor

    from baler.single import accounts

    base, app = srv
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/auth/me").status_code == 200
    monkeypatch.setattr(accounts, "TOUCH_S", 0)  # every request writes its use
    other = sqlite3.connect(app.pool.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert call(base, viewer, "GET", "/auth/api-keys").status_code == 403
        assert time.monotonic() - start < 3
    finally:
        other.close()
    with ThreadPoolExecutor(8) as ex:
        start = time.monotonic()
        got = list(ex.map(lambda i: call(base, viewer, "GET", "/auth/api-keys" if i % 2 else "/auth/me").status_code, range(200)))
        assert time.monotonic() - start < 60
    assert Counter(got) == {403: 100, 200: 100}
    end = time.monotonic() + 35
    while not app.accounts.throttle.recent(5, "view refused") and time.monotonic() < end:
        time.sleep(0.05)
    assert [e["detail"] for e in app.accounts.throttle.recent(5, "view refused")] == [
        "GET /auth/api-keys, as viewer (101 times within 10 minutes)"]
    with app.pool.connection() as conn:
        assert time.time() - conn.execute("SELECT max(seen) FROM sessions").fetchone()[0] < 60
    for conn in app.pool._idle:  # each connection has its own wait back
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
