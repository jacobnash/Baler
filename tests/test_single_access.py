"""QA A2, A3, A5: failed sign-ins slow down, CORS is off unless configured,
and an unauthenticated caller is told how to authenticate."""

from __future__ import annotations

import base64
import os
import subprocess
import threading
import time
from pathlib import Path

import jwt as pyjwt
import openhay as oh
import pytest
import requests

from baler.single import throttle as th

PW = "correct horse battery staple"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def make(tmp_path, monkeypatch):
    """A fresh server per test (the throttle's counts are per process); the
    throttle's clock is ours to move."""
    from baler.single.app import App, make_server

    made = []

    def start(cors: str | None = None, proxies: str | None = None):
        for name, value in (("BALER_CORS_ORIGINS", cors), ("BALER_TRUSTED_PROXIES", proxies)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        app = App(tmp_path / f"d{len(made)}", graph_in_memory=True)
        clock = Clock()
        app.accounts.throttle._now = clock
        app.accounts.create_user("admin@example.com", PW, "admin")
        app.accounts.create_user("viewer@example.com", PW, "viewer")
        srv = make_server(app, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append((srv, app))
        return f"http://127.0.0.1:{srv.server_address[1]}", app, clock

    yield start
    for srv, app in made:
        srv.shutdown()
        app.close()


def _login(base, email, pw, via=None):
    """`via`: the client address a trusted proxy (127.0.0.1, the test itself) says it forwarded."""
    return requests.post(base + "/auth/login", json={"email": email, "password": pw}, timeout=10,
                         headers={"X-Forwarded-For": via} if via else {})


def _audit(base):
    tok = _login(base, "admin@example.com", PW).json()["token"]
    return requests.get(base + "/auth/audit", headers={"Authorization": f"Bearer {tok}"}, timeout=10).json()


# --------------------------------------------------------------------------- A2: throttle

def test_wrong_passwords_are_slowed_then_429_with_retry_after_and_audited(make):
    base, _app, clock = make()
    for _ in range(th.FREE):
        assert _login(base, "viewer@example.com", "nope").status_code == 401
    r = _login(base, "viewer@example.com", PW)  # even the right password waits: a held guess learns nothing
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) == 2
    assert "try again in 2 s" in r.json()["error"]
    clock.t += 2.1
    assert _login(base, "viewer@example.com", PW).status_code == 200
    events = [(e["event"], e["who"], e["ip"]) for e in _audit(base)]
    assert events.count(("wrong password", "viewer@example.com", "127.0.0.1")) == th.FREE
    assert ("throttled", "viewer@example.com", "127.0.0.1") in events
    assert ("signed in", "viewer@example.com", "127.0.0.1") in events


def test_the_delay_doubles_is_capped_and_is_never_permanent(make):
    base, _app, clock = make()
    waits = []
    for _ in range(th.FREE + 12):
        r = _login(base, "nobody@example.com", "nope")
        if r.status_code == 429:
            waits.append(int(r.headers["Retry-After"]))
            clock.t += waits[-1] + 0.1
            assert _login(base, "nobody@example.com", "nope").status_code == 401
    assert waits[:4] == [2, 4, 8, 16]
    assert max(waits) == th.MAX_DELAY
    # quiet for FORGET seconds: the count starts again from nothing
    clock.t += th.FORGET + 1
    for _ in range(th.FREE):
        assert _login(base, "nobody@example.com", "nope").status_code == 401


def test_guessing_from_one_address_never_locks_the_owner_out_from_another(make):
    """QA: one wrong password for admin every few minutes, from anywhere, must not keep the admin out."""
    base, _app, clock = make(proxies="127.0.0.1")
    for _ in range(20):
        clock.t += 301  # waiting out every hold: the attacker's address keeps failing
        assert _login(base, "admin@example.com", "nope", via="10.0.0.66").status_code == 401
    assert _login(base, "admin@example.com", PW, via="10.0.0.66").status_code == 429  # held: A
    r = _login(base, "admin@example.com", PW, via="10.0.0.7")
    assert r.status_code == 200, r.text  # B, at the first try
    # the attacker's hold is theirs alone: the admin's success didn't clear it
    assert _login(base, "admin@example.com", PW, via="10.0.0.66").status_code == 429


def test_one_address_spraying_many_accounts_is_held(make):
    base, _app, _clock = make(proxies="127.0.0.1")
    for i in range(th.ADDRESS_FREE):
        assert _login(base, f"user{i}@example.com", "nope", via="10.0.0.66").status_code == 401
    r = _login(base, "viewer@example.com", PW, via="10.0.0.66")
    assert r.status_code == 429 and r.headers["Retry-After"] == "2"
    # the right password too, and the answer says it's the address's wrong passwords (QA R4 was this
    # hold, from QA's own wrong-password checks, taken for the token hold)
    assert r.json()["error"] == "too many wrong passwords from this address: try again in 2 s"
    assert _login(base, "viewer@example.com", PW, via="10.0.0.7").status_code == 200


def test_a_guess_spread_over_many_addresses_is_slowed_never_refused(make, monkeypatch):
    monkeypatch.setattr(th, "ACCOUNT_SLOW", 8)  # the real 30 only makes the test slower
    base, _app, clock = make(proxies="127.0.0.1")
    for i in range(8):  # two tries each from four addresses: none of them held
        assert _login(base, "admin@example.com", "nope", via=f"10.0.1.{i // 2}").status_code == 401
    t0 = time.monotonic()
    r = _login(base, "admin@example.com", PW, via="10.0.0.7")
    took = time.monotonic() - t0
    assert r.status_code == 200, r.text  # a correct password from a clean address: never refused
    assert took >= th.SLOW_DELAY, f"not slowed: {took:.2f} s"
    clock.t += th.FORGET + 1
    t0 = time.monotonic()
    assert _login(base, "admin@example.com", PW, via="10.0.0.7").status_code == 200
    assert time.monotonic() - t0 < th.SLOW_DELAY


def test_x_forwarded_for_is_believed_only_from_a_trusted_proxy(make):
    base, app, _ = make()  # no trusted proxies: the header is ignored
    for _ in range(th.FREE):
        _login(base, "viewer@example.com", "nope", via="10.0.0.66")
    assert _login(base, "viewer@example.com", PW, via="10.0.0.7").status_code == 429  # same real address
    assert {e["ip"] for e in app.accounts.throttle.recent(50)} == {"127.0.0.1"}

    base, app, _ = make(proxies="10.9.9.9")  # a proxy is trusted, but this connection isn't from it
    _login(base, "viewer@example.com", "nope", via="10.0.0.66")
    assert app.accounts.throttle.recent(1)[0]["ip"] == "127.0.0.1"

    base, app, _clock = make(proxies="127.0.0.0/8, 192.168.0.0/16")
    for via, seen in (("10.0.0.66", "10.0.0.66"),
                      ("6.6.6.6, 10.0.0.66", "10.0.0.66"),  # the client's own claim, left of the real hop
                      ("10.0.0.66, 192.168.1.2", "10.0.0.66"),  # a second trusted proxy in the chain
                      ("192.168.1.2", "192.168.1.2")):  # all trusted: the furthest
        _login(base, "viewer@example.com", "nope", via=via)
        assert app.accounts.throttle.recent(1)[0]["ip"] == seen, via
    # and the held address is the client's, so another client behind the same proxy isn't held
    for _ in range(th.FREE):
        _login(base, "viewer@example.com", "nope", via="10.0.0.66")
    assert _login(base, "viewer@example.com", PW, via="10.0.0.66").status_code == 429
    assert _login(base, "viewer@example.com", PW, via="10.0.0.7").status_code == 200


def test_forged_tokens_and_keys_are_throttled_but_expired_ones_are_not(make):
    base, app, _clock = make()
    secret = os.environ["BALER_JWT_SECRET"]
    expired = pyjwt.encode({"sub": "x", "role": "admin", "exp": 1}, secret, algorithm="HS256")
    for _ in range(th.FREE * 3):  # a browser left open after sign-out: never held
        r = requests.get(base + "/auth/users", headers={"Authorization": f"Bearer {expired}"}, timeout=10)
        assert r.status_code == 401
    forged = pyjwt.encode({"sub": "x", "role": "admin"}, "not-our-secret-not-our-secret-not-ours", algorithm="HS256")
    for bad in [forged] * (th.FREE - 1) + ["garbage"]:
        assert requests.get(base + "/auth/users", headers={"Authorization": f"Bearer {bad}"},
                            timeout=10).status_code == 401
    r = requests.get(base + "/auth/users", headers={"Authorization": f"Bearer {forged}"}, timeout=10)
    assert r.status_code == 429 and r.headers["Retry-After"] == "2"
    assert r.json()["error"] == "too many tokens or API keys that aren't ours from this address: try again in 2 s"
    # Haystack is held too, at the same address
    r = requests.get(base + "/api/about", headers={"Authorization": f"Bearer {forged}"}, timeout=10)
    assert r.status_code == 429 and r.headers["Retry-After"] == "2"
    assert "too many tokens or API keys that aren't ours" in r.headers["X-Haystack-Error"]
    # an expired token of ours, from the held address: its plain 401, so the UI shows the sign-in form
    assert requests.get(base + "/auth/users", headers={"Authorization": f"Bearer {expired}"},
                        timeout=10).status_code == 401
    assert requests.get(base + "/auth/users", timeout=10).status_code == 401
    # a good token still works from the held address
    # bad tokens hold tokens from that address, not sign-ins (those count their own failures)
    tok = _login(base, "admin@example.com", PW)
    assert tok.status_code == 200
    good = tok.json()["token"]
    # QA R4: nor a sign-in that still carries the forged header, nor Haystack's SCRAM, from the held address
    assert requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW},
                         headers={"Authorization": f"Bearer {forged}"}, timeout=10).status_code == 200
    assert _scram_attempt(base, "viewer@example.com", PW) == 200
    assert requests.get(base + "/auth/users", headers={"Authorization": f"Bearer {good}"}, timeout=10).status_code == 200
    assert requests.get(base + "/api/about", headers={"Authorization": f"Bearer {good}", "Accept": "application/json"},
                        timeout=10).status_code == 200
    events = [e["event"] for e in app.accounts.throttle.recent(100)]
    assert events.count("bad token or API key") == th.FREE


def _scram_attempt(base, email, pw):
    return _scram(base, email, pw).status_code


def _scram(base, email, pw):
    """A full Haystack SCRAM login over HTTP (the client side as in
    test_haystack_api's); the last answer."""
    import hashlib
    import hmac

    import openhay as oh

    def get(auth):
        return requests.get(base + "/api/about", headers={"Authorization": auth}, timeout=10)

    r = get(f"HELLO username={oh.b64url(email.encode())}")
    if r.status_code != 401:
        return r
    token = oh.parse_auth_header(r.headers["WWW-Authenticate"])[1]["handshakeToken"]
    bare = f"n={email},r=abc123"
    r = get(f"SCRAM handshakeToken={token}, data={oh.b64url(f'n,,{bare}'.encode())}")
    sf = oh.b64url_decode(oh.parse_auth_header(r.headers["WWW-Authenticate"])[1]["data"]).decode()
    a = dict(kv.split("=", 1) for kv in sf.split(","))
    salted = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(a["s"]), int(a["i"]))
    ck = hmac.new(salted, b"Client Key", "sha256").digest()
    wp = f"c=biws,r={a['r']}"
    sig = hmac.new(hashlib.sha256(ck).digest(), f"{bare},{sf},{wp}".encode(), "sha256").digest()
    proof = base64.b64encode(bytes(x ^ y for x, y in zip(ck, sig, strict=True))).decode()
    return get(f"SCRAM handshakeToken={token}, data={oh.b64url(f'{wp},p={proof}'.encode())}")


def test_haystack_says_a_password_must_be_changed_only_to_who_has_it(make):
    """#610: past the proof, not before; a wrong one is answered as any wrong password or unknown name is."""
    base, app, _clock = make()
    app.accounts.set_password(app.accounts.get_user_by_email("viewer@example.com")["id"], PW, must_change=True)

    def seen(r):
        return r.status_code, r.content, {k: v for k, v in r.headers.items() if k != "Date"}

    wrong = seen(_scram(base, "viewer@example.com", "nope"))
    assert wrong == seen(_scram(base, "nobody@example.com", "nope")) == seen(_scram(base, "admin@example.com", "nope"))
    assert wrong[0] == 403 and "X-Haystack-Error" not in wrong[2]
    r = _scram(base, "viewer@example.com", PW)
    assert r.status_code == 403 and "must be changed" in r.headers["X-Haystack-Error"] and "must be changed" in r.text
    assert "Authentication-Info" not in r.headers
    events = [e["event"] for e in app.accounts.throttle.recent(100) if e["who"] == "viewer@example.com"]
    assert events == ["password must be changed", "wrong password"]
    assert _scram_attempt(base, "admin@example.com", PW) == 200


def test_haystack_scram_failures_count_and_hold_at_hello(make):
    base, app, clock = make()
    assert _scram_attempt(base, "viewer@example.com", PW) == 200
    for _ in range(th.FREE):
        assert _scram_attempt(base, "viewer@example.com", "nope") == 403
    hello = requests.get(base + "/api/about", timeout=10, headers={
        "Authorization": "HELLO username=" + base64.urlsafe_b64encode(b"viewer@example.com").decode().rstrip("=")})
    assert hello.status_code == 429 and hello.headers["Retry-After"] == "2"
    events = [(e["event"], e["detail"]) for e in app.accounts.throttle.recent(100)]
    assert events.count(("wrong password", "Haystack SCRAM")) == th.FREE
    assert ("signed in", "Haystack SCRAM") in events
    clock.t += 2.1
    assert _scram_attempt(base, "viewer@example.com", PW) == 200


def test_the_audit_is_admins_only_and_bounded(make):
    base, app, _clock = make()
    tok = _login(base, "viewer@example.com", PW).json()["token"]
    assert requests.get(base + "/auth/audit", headers={"Authorization": f"Bearer {tok}"}, timeout=10).status_code == 403
    for i in range(th.KEEP + 50):
        app.accounts.throttle.audit("wrong password", f"u{i}", "10.0.0.1")
    with app.pool.connection() as conn:
        kept = dict(conn.execute("SELECT event, count(*) FROM auth_audit GROUP BY event").fetchall())
    assert kept["wrong password"] == th.KEEP and kept["signed in"] == 1  # of each event: a flood pushes no other out


# --------------------------------------------------------------------------- A3: CORS

def test_cors_is_off_by_default(make):
    base, _app, _ = make()
    r = requests.get(base + "/health", headers={"Origin": "https://evil.example"}, timeout=10)
    assert "Access-Control-Allow-Origin" not in r.headers
    r = requests.options(base + "/auth/login", headers={"Origin": "https://evil.example",
                                                         "Access-Control-Request-Method": "POST"}, timeout=10)
    assert r.status_code == 204
    assert "Access-Control-Allow-Origin" not in r.headers and "Access-Control-Allow-Methods" not in r.headers


def test_cors_answers_only_the_listed_origins(make):
    base, _app, _ = make("https://grafana.example:3000, https://ops.example/")
    r = requests.get(base + "/health", headers={"Origin": "https://ops.example"}, timeout=10)
    assert r.headers["Access-Control-Allow-Origin"] == "https://ops.example"
    assert "Origin" in r.headers["Vary"]
    assert "Retry-After" in r.headers["Access-Control-Expose-Headers"]
    r = requests.options(base + "/api/read", headers={"Origin": "https://grafana.example:3000",
                                                      "Access-Control-Request-Method": "POST"}, timeout=10)
    assert r.headers["Access-Control-Allow-Origin"] == "https://grafana.example:3000"
    assert "Authorization" in r.headers["Access-Control-Allow-Headers"]
    r = requests.get(base + "/health", headers={"Origin": "https://evil.example"}, timeout=10)
    assert "Access-Control-Allow-Origin" not in r.headers


# --------------------------------------------------------------------------- A5: how to authenticate

def test_unauthenticated_haystack_says_how_to_sign_in(make):
    base, _app, _ = make()
    r = requests.get(base + "/api/about", timeout=10)
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "HELLO, Bearer"
    # an error grid in the format asked for (QA C9), zinc by default; plain text for CSV
    assert r.headers["Content-Type"].startswith("text/zinc")
    assert oh.decode_grid(r.text).meta["dis"].startswith("sign in or send an API key")
    r = requests.get(base + "/api/about", headers={"Accept": "text/csv"}, timeout=10)
    assert r.headers["Content-Type"].startswith("text/plain") and r.text.startswith("sign in or send an API key")


def test_the_sign_in_form_says_to_wait(make):
    """tests/e2e/single_ui_access.js: the held message, in the browser, and signing in after the wait
    (real time here: the delay after FREE failures is 2 s)."""
    base, app, _ = make()
    app.accounts.throttle._now = time.monotonic
    _browser("single_ui_access.js", base, {"FREE": str(th.FREE)}, th.FREE + 4)


def _browser(script, base, env, oks):
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    path = Path(__file__).resolve().parent / "e2e" / script
    r = subprocess.run(["node", str(path)], env={**os.environ, "BASE": base, "PASS": PW, **env,
                                                 "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=120, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == oks, r.stdout


# --------------------------------------------------------------------------- A4: what a viewer sees

def test_a_viewer_sees_jobs_and_rules_without_code_author_or_error_text(make):
    base, app, _ = make()
    app.accounts.create_user("operator@example.com", PW, "operator")
    tok = {r: _login(base, f"{r}@example.com", PW).json()["token"] for r in ("admin", "operator", "viewer")}
    admin = {"Authorization": f"Bearer {tok['admin']}"}
    secret = "API_TOKEN = 'abc123'"
    job = requests.post(base + "/jobs", headers=admin, json={"name": "nightly", "schedule": "daily 02:00",
                                                             "code": f"{secret}\nprint(1)"}, timeout=10)
    assert job.status_code == 200, job.text
    jid = job.json()["id"]
    with app.pool.connection() as conn:
        conn.execute("UPDATE jobs SET last_ok = 0, last_error = ? WHERE id = ?", (f"NameError near {secret}", jid))
        conn.execute("INSERT INTO job_runs (job_id, started_at, seconds, ok, error, summary) VALUES (?,?,?,?,?,?)",
                     (jid, 1.0, 0.1, 0, f"Traceback ... {secret}", None))
    rule = requests.post(base + "/rules", headers=admin, json={"name": "too warm", "filter": "point and temp",
                                                               "code": f"# {secret}\n{{}}", "severity": "warning"},
                         timeout=10)
    assert rule.status_code in (200, 201), rule.text
    key = requests.post(base + "/auth/api-keys", headers=admin, json={"name": "kiosk", "role": "viewer"},
                        timeout=10).json()["key"]

    def get(who, path):
        r = requests.get(base + path, headers={"Authorization": f"Bearer {who}"}, timeout=10)
        assert r.status_code == 200, r.text
        return r.json()

    for viewer in (tok["viewer"], key):
        jobs = get(viewer, "/jobs")
        assert jobs[0]["name"] == "nightly" and jobs[0]["last_ok"] is False  # that it failed, not why
        assert not {"code", "created_by", "last_error"} & set(jobs[0])
        runs = get(viewer, f"/jobs/{jid}/runs")
        assert runs[0]["ok"] is False and "error" not in runs[0]
        rules = get(viewer, "/rules")
        assert rules[0]["name"] == "too warm" and rules[0]["filter"] == "point and temp" and "code" not in rules[0]
        for path in ("/jobs", f"/jobs/{jid}/runs", "/rules"):
            assert secret not in requests.get(base + path, headers={"Authorization": f"Bearer {viewer}"}, timeout=10).text
    _browser("single_ui_viewer_redaction.js", base, {"SECRET": secret}, 6)
    for who in ("operator", "admin"):
        assert secret in get(tok[who], "/jobs")[0]["code"]
        assert secret in get(tok[who], "/jobs")[0]["last_error"]
        assert secret in get(tok[who], f"/jobs/{jid}/runs")[0]["error"]
        assert secret in get(tok[who], "/rules")[0]["code"]


# --------------------------------------------------------------------------- sessions, keys, secrets

def test_a_password_role_or_disabled_change_ends_earlier_sessions_at_once(make):
    base, app, _ = make()

    def ok(tok, path="/auth/me"):
        return requests.get(base + path, headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
                            timeout=10).status_code

    uid = app.accounts.get_user_by_email("viewer@example.com")["id"]
    new_pw = "a new long password 1"
    for pw, change in ((PW, lambda: app.accounts.set_password(uid, new_pw)),
                       (new_pw, lambda: app.accounts.set_role(uid, "operator")),
                       (new_pw, lambda: app.accounts.set_disabled(uid, True))):
        tok = _login(base, "viewer@example.com", pw).json()["token"]
        assert ok(tok) == 200 and ok(tok, "/api/about") == 200
        assert change()
        assert ok(tok) == 401 and ok(tok, "/api/about") == 401, "the session outlived the change"
    # disabled: no new session either; enabled again, a new one carries the new role
    assert _login(base, "viewer@example.com", "a new long password 1").status_code == 401
    app.accounts.set_disabled(uid, False)
    r = _login(base, "viewer@example.com", "a new long password 1")
    assert r.status_code == 200 and r.json()["user"]["role"] == "operator"
    assert ok(r.json()["token"]) == 200
    # an expired session isn't a failure that holds anyone (test_forged_tokens... covers the throttle)


def test_api_keys_keep_their_role_expire_and_revoke_at_once(make):
    base, app, _clock = make()
    admin = {"Authorization": f"Bearer {_login(base, 'admin@example.com', PW).json()['token']}"}

    def status(key, path, method="GET", body=None):
        return requests.request(method, base + path, json=body, timeout=10,
                                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}).status_code

    viewer = requests.post(base + "/auth/api-keys", headers=admin, json={"name": "kiosk", "role": "viewer"},
                           timeout=10).json()
    assert status(viewer["key"], "/rules") == 200 and status(viewer["key"], "/api/about") == 200
    assert status(viewer["key"], "/auth/users") == 403  # its role, not more
    assert status(viewer["key"], "/rules", "POST", {"name": "x", "filter": "point", "code": "{}"}) == 403
    # no key can be made with more than admin, or as a device
    assert requests.post(base + "/auth/api-keys", headers=admin, json={"name": "d", "role": "device"},
                         timeout=10).status_code == 400
    # revoked: refused at once, on the UI API and on Haystack; and it isn't counted as a forged key
    assert requests.delete(base + f"/auth/api-keys/{viewer['id']}", headers=admin, timeout=10).status_code == 200
    for _ in range(th.FREE + 2):
        assert status(viewer["key"], "/rules") == 401 and status(viewer["key"], "/api/about") == 401
    # expiry: a key with a lifetime stops at its end
    short, meta = app.accounts.create_api_key("short", "viewer", "test", expires_in_days=2 / 86400)
    assert status(short, "/rules") == 200 and meta["expires_at"]
    time.sleep(3.1)
    assert status(short, "/rules") == 401 and status(short, "/api/about") == 401
    auth = {"Authorization": f"Bearer {short}"}
    assert "this API key has expired" in requests.get(base + "/rules", headers=auth, timeout=10).json()["error"]
    assert "this API key has expired" in requests.get(base + "/api/about", headers=auth, timeout=10).headers["X-Haystack-Error"]
    assert "expired" not in requests.get(base + "/rules", headers={"Authorization": f"Bearer {viewer['key']}"}, timeout=10).text
    states = {k["name"]: k["state"] for k in requests.get(base + "/auth/api-keys", headers=admin, timeout=10).json()}
    assert states == {"kiosk": "revoked", "short": "expired"}
    assert app.accounts.throttle.wait(th.Throttle.token_keys("127.0.0.1")) == 0


def test_notification_targets_never_show_a_webhook_url_or_its_secret_again(make, monkeypatch):
    from baler import webhooks

    base, app, _ = make()
    admin = {"Authorization": f"Bearer {_login(base, 'admin@example.com', PW).json()['token']}"}
    url = "https://alice:hunter2pw@hooks.example.com/services/T000/B000/XXXXsecretXXXX?token=abcdef123456"
    made = requests.post(base + "/notify/targets", headers=admin, json={"name": "chat", "kind": "webhook",
                                                                        "target": url}, timeout=10).json()
    assert made["target"] == url and len(made["secret"]) > 10  # shown once, to the admin who made it
    secret = made["secret"]

    def leaked(text):
        return [s for s in ("hunter2pw", "XXXXsecretXXXX", "abcdef123456", "alice", secret) if s in text]

    monkeypatch.setattr(webhooks, "deliver", lambda u, *a, **k: (
        False, (f"HTTPSConnectionPool(host='hooks.example.com', port=443): Max retries exceeded with url: "
               f"{u.split('hooks.example.com', 1)[1]} (Caused by {u})")))
    r = requests.post(base + f"/notify/targets/{made['id']}/test", headers=admin, timeout=10)
    assert r.status_code == 200 and r.json()["ok"] is False
    assert not leaked(r.text), r.text
    listed = requests.get(base + "/notify/targets", headers=admin, timeout=10)
    t = listed.json()[0]
    assert t["target"] == "https://hooks.example.com/…3456" and t["secret"] == "set"
    assert "Max retries" in t["last_error"] and not leaked(listed.text), listed.text
    # an edit that sends the masked URL back keeps the real one
    again = requests.post(base + "/notify/targets", headers=admin, timeout=10,
                          json={"id": made["id"], "name": "chat 2", "kind": "webhook", "target": t["target"]}).json()
    assert again["name"] == "chat 2" and not leaked(json_text(again))
    from baler.single import notify
    assert notify.targets(app, with_secret=True)[0]["target"] == url


def json_text(obj):
    import json

    return json.dumps(obj)


def test_deleting_a_reading_takes_iso_times_and_says_what_a_bad_one_is(make):
    base, _app, _ = make()
    op = {"Authorization": f"Bearer {_login(base, 'admin@example.com', PW).json()['token']}"}
    assert requests.post(base + "/ingest", headers=op, timeout=10,
                         json=[{"point": "t/one", "value": 1.5, "ts": 1767225600}]).json()["written"] == 1

    def delete(ts):
        return requests.delete(base + "/ingest/history", headers=op, params={"point": "t/one", "ts": ts, "reason": "a mistyped reading"}, timeout=10)

    for bad in ("2026-01-01T00:00:00", "yesterday", "nan"):
        r = delete(bad)
        assert r.status_code == 400 and ("ISO 8601" in r.json()["error"] or "finite" in r.json()["error"]), (bad, r.text)
    assert delete("2026-01-01T00:00:00Z").status_code == 204
    assert delete("1767225600").status_code == 404  # gone


def test_deleting_a_reading_is_an_admins_and_goes_in_the_audit(make):
    """Review of 65a6f5f: DELETE /ingest/history removes stored data, so it is admin-only like deleting a record,
    and each delete is in the administration audit (GET /auth/changes) with who, the point, the time range
    removed, the value it had, and the reason given (required)."""
    base, app, _ = make()
    admin = {"Authorization": f"Bearer {_login(base, 'admin@example.com', PW).json()['token']}"}
    app.accounts.create_user("op@example.com", PW, "operator")
    op = {"Authorization": f"Bearer {_login(base, 'op@example.com', PW).json()['token']}"}
    assert requests.post(base + "/ingest", headers=admin, timeout=10,
                         json=[{"point": "t/two", "value": 7.25, "ts": 1767225600}]).json()["written"] == 1
    at = {"point": "t/two", "ts": "2026-01-01T00:00:00Z"}

    def delete(h, **extra):
        return requests.delete(base + "/ingest/history", headers=h, params={**at, **extra}, timeout=10)

    r = delete(op, reason="typo")
    assert r.status_code == 403, r.text
    r = delete(admin)
    assert r.status_code == 400 and "reason" in r.json()["error"], r.text
    assert requests.get(base + "/ingest/history", headers=admin, params={"point": "t/two"}, timeout=10).json() \
        == [{"ts": 1767225600, "value": 7.25}]  # neither took it
    assert delete(admin, reason="meter swapped, reading was the old meter's").status_code == 204
    changes = requests.get(base + "/auth/changes", headers=admin, timeout=10).json()
    gone = [c for c in changes if c["event"] == "reading deleted"]
    assert len(gone) == 1, changes
    c = gone[0]
    assert c["actor"] == "admin@example.com" and c["target"] == "t/two", c
    assert c["before"] == {"value": 7.25}, c
    assert c["after"] == {"point": "t/two", "from": 1767225600, "to": 1767225600,
                          "reason": "meter swapped, reading was the old meter's"}, c


# --------------------------------------------------------------------------- #599: what the audit records

def _req(base, tok, method, path, body=None):
    return requests.request(method, base + path, json=body, timeout=60, headers={"Authorization": f"Bearer {tok}"})


def test_a_sign_in_to_a_disabled_account_is_audited_as_that(make):
    base, app, _clock = make()
    app.accounts.set_disabled(app.accounts.get_user_by_email("viewer@example.com")["id"], True)
    r = _login(base, "viewer@example.com", PW)
    assert r.status_code == 401 and r.json() == _login(base, "viewer@example.com", "nope").json()  # they aren't told which
    assert _scram_attempt(base, "viewer@example.com", PW) != 200
    assert _login(base, "admin@example.com", "nope").status_code == 401
    rows = [(e["event"], e["who"], e["detail"]) for e in _audit(base)]
    assert rows.count(("account disabled", "viewer@example.com", "UI sign-in")) == 2
    assert ("account disabled", "viewer@example.com", "Haystack SCRAM") in rows
    assert [r for r in rows if r[0] == "wrong password"] == [("wrong password", "admin@example.com", "UI sign-in")]


def test_console_runs_are_audited_without_their_text(make):
    import hashlib

    base, _app, _clock = make()
    tok = _login(base, "admin@example.com", PW).json()["token"]
    code = "password = 'hunter2-hunter2'\n1 + 1"
    assert _req(base, tok, "POST", "/script/run", {"code": code}).status_code == 200
    text = requests.get(base + "/auth/audit", headers={"Authorization": f"Bearer {tok}"}, timeout=10)
    row = next(e for e in text.json() if e["event"] == "Console run")
    assert row["who"] == "admin@example.com" and row["ip"] == "127.0.0.1" and row["ts"] > 0
    assert row["detail"] == f"{len(code)} characters, SHA-256 {hashlib.sha256(code.encode()).hexdigest()[:16]}"
    assert "hunter2" not in text.text


def test_refused_changes_and_admin_pages_are_audited_and_ordinary_reads_are_not(make):
    base, app, _clock = make()
    tok = _login(base, "viewer@example.com", PW).json()["token"]
    asked = (("POST", "/script/functions", {"name": "f", "code": "secret-in-code"}), ("PATCH", "/auth/users/abc", {"role": "admin"}),
             ("GET", "/auth/api-keys", None), ("GET", "/script/reference", None), ("POST", "/api/hisWrite", {}))
    for m, path, body in asked:
        assert _req(base, tok, m, path, body).status_code == 403, path
    assert _req(base, tok, "GET", "/calcs/audit").status_code in (200, 403)  # a page's own read: not in the audit
    assert _req(base, tok, "GET", "/findings/12345").status_code == 404
    assert _req(base, tok, "POST", "/auth/password", {"current": "nope", "new": "a new long password 1"}).status_code == 403
    got = [(e["event"], e["who"], e["detail"]) for e in _audit(base) if "refused" in e["event"]][::-1]
    v = "viewer@example.com"
    assert got == [("change refused", v, "POST /script/functions, as viewer"), ("change refused", v, "PATCH /auth/users/{id}, as viewer"),
                   ("view refused", v, "GET /auth/api-keys, as viewer"), ("view refused", v, "GET /script/reference, as viewer"),
                   ("change refused", v, "POST /api/hisWrite, as viewer")]
    assert "secret-in-code" not in str(app.accounts.throttle.recent(1000))


def test_a_refused_read_of_the_audit_system_or_security_page_is_audited(make):
    """#628: the admin pages that show the audit and the install were refused without a row."""
    base, _app, _clock = make()
    tok = _login(base, "viewer@example.com", PW).json()["token"]
    for path in ("/audit", "/audit.csv", "/system", "/security"):
        assert _req(base, tok, "GET", path).status_code == 403, path
    got = {e["detail"] for e in _audit(base) if e["event"] == "view refused"}
    assert {f"GET {p}, as viewer" for p in ("/audit", "/audit.csv", "/system", "/security")} <= got, got


def test_a_key_that_no_longer_works_is_audited_by_name_and_reason(make):
    base, app, _clock = make()
    uid = app.accounts.get_user_by_email("viewer@example.com")["id"]
    key, _meta = app.accounts.create_api_key("kiosk", "viewer", "test", user_id=uid)
    assert _req(base, key, "GET", "/rules").status_code == 200
    app.accounts.set_disabled(uid, True)
    for path in ("/rules", "/api/about", "/faults"):
        assert _req(base, key, "GET", path).status_code == 401
    rows = [e for e in _audit(base) if e["event"] == "API key refused"]
    assert [(e["who"], e["detail"]) for e in rows] == [
        ('API key "kiosk" (viewer@example.com)', "not usable: owner disabled (3 times within 10 minutes)")]
    assert key not in str(app.accounts.throttle.recent(1000))


def test_a_loop_of_refusals_is_one_row_and_pushes_nothing_else_out(make, monkeypatch):
    base, app, clock = make()
    monkeypatch.setattr(th, "KEEP", 5)
    tok = _login(base, "viewer@example.com", PW).json()["token"]
    for i in range(12):  # ids vary: still the same thing refused
        assert _req(base, tok, "DELETE", f"/auth/users/u{i}").status_code == 403
    rows = [e for e in app.accounts.throttle.recent(100) if e["event"] == "change refused"]
    assert [e["detail"] for e in rows] == ["DELETE /auth/users/{id}, as viewer (12 times within 10 minutes)"]
    clock.t += th.REPEAT_S + 1
    assert _req(base, tok, "DELETE", "/auth/users/u1").status_code == 403  # later: a row of its own
    assert len([e for e in app.accounts.throttle.recent(100) if e["event"] == "change refused"]) == 2
    for i in range(20):  # what differs each time is kept to the newest KEEP of its own kind; Console runs all stay
        app.accounts.throttle.audit_repeats("change refused", "x", None, str(i))
        app.accounts.throttle.audit_repeats("Console run", "x", None, str(i))
    events = [e["event"] for e in app.accounts.throttle.recent(100)]
    assert events.count("change refused") == 5 and events.count("signed in") == 1 and events.count("Console run") == 20


def test_a_burst_of_held_sign_ins_is_one_row_for_the_address_and_hides_nothing(make):
    """Anyone can send these. Bound: one row in 10 minutes for a held address, and one for each account held there,
    whatever names and waits differ; what else was recorded is still answered."""
    base, app, clock = make()
    admin = _login(base, "admin@example.com", PW).json()["token"]
    for i in range(th.ADDRESS_FREE):
        assert _login(base, f"u{i}@example.com", "nope").status_code == 401
    for i in range(300):
        clock.t += 0.001
        r = _login(base, f"name{i}@example.com" + "x" * 5000, "nope")
        assert r.status_code == 429, r.text
    rows = [e for e in app.accounts.throttle.recent(1000) if e["event"] == "throttled"]
    assert [(e["who"], e["detail"]) for e in rows] == [
        (None, "told to wait: too many wrong passwords from this address (300 times within 10 minutes)")]
    got = _req(base, admin, "GET", "/auth/audit?limit=5&event=signed%20in").json()
    assert [(e["event"], e["who"]) for e in got] == [("signed in", "admin@example.com")]
    assert _req(base, admin, "GET", f"/auth/audit?event=signed%20in&before={got[0]['ts']}").json() == []
    assert _req(base, admin, "GET", "/auth/audit?before=soon").status_code == 400


def test_a_held_accounts_spellings_are_one_row(make):
    base, app, _clock = make()
    for _ in range(th.FREE):
        _login(base, "viewer@example.com", "nope")
    for name in ("viewer@example.com", "VIEWER@example.com", " Viewer@Example.com "):
        assert _login(base, name, PW).status_code == 429
    rows = [(e["who"], e["detail"][-28:]) for e in app.accounts.throttle.recent(100) if e["event"] == "throttled"]
    assert rows == [("viewer@example.com", " (3 times within 10 minutes)")]


def test_a_name_in_the_audit_is_cut(make):
    base, app, _clock = make()
    assert _login(base, "a" * 9000 + "@example.com", "nope").status_code == 401
    app.accounts.record("b" * 9000, None, "x", None)
    assert len(app.accounts.throttle.recent(1)[0]["who"]) == 254 and len(app.accounts.changes(1)[0]["actor"]) == 254


def test_a_refusal_is_not_held_up_by_another_writer_and_a_loop_writes_little(make):
    import sqlite3

    base, app, _clock = make()
    tok = _login(base, "viewer@example.com", PW).json()["token"]
    ask = lambda: _req(base, tok, "GET", "/auth/api-keys")
    other = sqlite3.connect(app.pool.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        assert ask().status_code == 403
        assert time.monotonic() - t0 < 2
        for _ in range(9):
            assert ask().status_code == 403
        assert time.monotonic() - t0 < 5
    finally:
        other.execute("ROLLBACK")

    def rows():
        return [e["detail"] for e in app.accounts.throttle.recent(100, "view refused")]

    end = time.monotonic() + 20
    while not rows() and time.monotonic() < end:
        time.sleep(0.05)
    assert rows() == ["GET /auth/api-keys, as viewer (10 times within 10 minutes)"]  # written once it could be
    writes = lambda: other.execute("PRAGMA data_version").fetchone()[0]  # moves when another commits
    seen = {writes()}
    for _ in range(90):
        assert ask().status_code == 403
        seen.add(writes())
    assert len(seen) <= 5 and rows() == ["GET /auth/api-keys, as viewer (100 times within 10 minutes)"]  # at 16, 32, 64
    other.close()


def test_the_failure_counts_stay_small_whatever_is_sent(make, monkeypatch):
    _base, app, clock = make()
    t = app.accounts.throttle
    long = "a" * 15_000 + "@example.com"
    t.failed(th.Throttle.login_keys("10.0.0.1", long), "wrong password", long, "10.0.0.1")
    assert max(len(part) for key in t._fails for part in key) == 254
    monkeypatch.setattr(th, "FAILS", 50)
    t._sweep_at = 50
    monkeypatch.setattr(t, "audit", lambda *a, **k: 0)

    def fail(n, name):
        for i in range(n):
            t.failed(th.Throttle.login_keys(f"10.1.{name}.{i}", f"{name}-{i}@example.com"), "wrong password",
                     f"{name}-{i}@example.com", None)

    fail(100, 1)
    assert len(t._fails) == 303  # none is older than FORGET: a count that still holds someone is never dropped
    clock.t += th.FORGET + 1
    fail(200, 2)
    assert len(t._fails) == 600  # the first hundred's are gone
    clock.t += th.FORGET + 1
    fail(250, 3)
    assert len(t._fails) < 1250
