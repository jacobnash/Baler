"""#551: the audit in one place, filtered by date, person and kind, as CSV, and sent to a log server."""

from __future__ import annotations

import csv
import io
import json
import socket
import threading
import time

import pytest

pytest.importorskip("pyoxigraph")
pytest.importorskip("requests")

from test_single_users import PW, call, srv, tok  # noqa: F401

from baler.single import audit_log


def test_one_page_holds_every_history_filtered_by_person_kind_and_date(srv):  # noqa: F811
    base, _app = srv
    admin = tok(base, "admin@example.com")
    key = call(base, admin, "POST", "/auth/api-keys", {"name": "grafana", "expires_in_days": 90}).json()
    call(base, admin, "PATCH", "/settings", {"display_units": "SI"})
    tok(base, "viewer@example.com")
    got = call(base, admin, "GET", "/audit").json()
    assert {"accounts", "settings", "sign-ins"} <= {r["kind"] for r in got["rows"]}
    assert {"records", "mutes", "settings", "connectors"} <= set(got["kinds"])
    made = next(r for r in got["rows"] if r["event"] == "API key created")
    assert str(int(key["expires_at"])) not in made["after"] and "expires_at: 20" in made["after"]  # a date, not a number
    assert key["key"] not in json.dumps(got)
    assert {r["who"] for r in call(base, admin, "GET", "/audit?who=VIEWER@").json()["rows"]} == {"viewer@example.com"}
    assert {r["kind"] for r in call(base, admin, "GET", "/audit?kind=settings").json()["rows"]} == {"settings"}
    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert call(base, admin, "GET", f"/audit?from={today}&to={today}").json()["rows"]
    assert not call(base, admin, "GET", "/audit?to=2020-01-01").json()["rows"]
    for bad in ("kind=nope", "from=yesterday"):
        assert call(base, admin, "GET", "/audit?" + bad).status_code == 400
    assert call(base, tok(base, "viewer@example.com"), "GET", "/audit.csv").status_code == 403


def test_every_history_can_be_read(srv):  # noqa: F811
    _base, app = srv
    now = time.time()
    with app.pool.connection() as conn:
        for via in ("ui", "mute"):
            conn.execute("INSERT INTO write_audit (ts, who, action, target, level, value, ok, via) VALUES (?,'a@b.c','write','urn:point:x',8,'1',1,?)", (now, via))
        conn.execute("INSERT INTO connector_audit (ts, who, action, target, ok, error) VALUES (?,'a@b.c','source save','sql:m',0,'no')", (now,))
        conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES (?,'urn:point:x','update','u1','{\"by\": \"a@b.c\"}')", (now,))
        conn.execute("INSERT INTO calc_audit (ts, calc_id, action, who) VALUES (?,3,'edit','a@b.c')", (now,))
    for kind in ("commands", "mutes", "connectors", "records", "calculations"):
        got = audit_log.entries(app, kind, "a@b.c")
        assert len(got) == 1 and got[0]["who"] == "a@b.c" and got[0]["about"], kind


def test_a_record_change_kept_as_plain_words_is_read_and_sent_on(srv):  # noqa: F811
    """Bringing a pack rule up to date keeps words, not JSON: it broke the whole audit, and forwarding from there on."""
    base, app = srv
    admin = tok(base, "admin@example.com")
    s, got = _listener()
    assert audit_log.tick(app) == 0
    with app.pool.connection() as conn:
        for uri, detail in (("rule:r1", "pack rule k: code brought up to the pack's"), ("urn:point:after", '{"by": "a@b.c"}'),
                            ("urn:point:none", None)):
            conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES (?, ?, 'rule-upgrade', 'system', ?)",
                         (time.time(), uri, detail))
    for path in ("/audit", "/audit?kind=records", "/audit?who=system", "/audit.csv"):
        r = call(base, admin, "GET", path)
        assert r.status_code == 200 and "brought up to the pack" in r.text, path
    assert call(base, admin, "PATCH", "/settings", {"syslog": {"host": "127.0.0.1", "port": s.getsockname()[1], "protocol": "tcp"}}).status_code == 200
    assert audit_log.tick(app) == 4 and audit_log.tick(app) == 0 and app.syslog_status["error"] is None
    for _ in range(100):  # the listener's thread reads each connection to its end: wait for it, however busy the machine
        if b'"about": "after"' in b"".join(got):
            break
        time.sleep(0.05)
    s.shutdown(socket.SHUT_RDWR)
    s.close()
    sent = b"".join(got)
    assert b"brought up to the pack" in sent and b'"about": "after"' in sent


def test_a_failure_that_is_not_the_network_is_said_too(srv, monkeypatch):  # noqa: F811
    _base, app = srv
    monkeypatch.setattr(audit_log, "tick", lambda app: 1 / 0)
    audit_log.start(app)
    for _ in range(50):
        if app.syslog_status["error"]:
            break
        time.sleep(0.05)
    assert "division" in app.syslog_status["error"] and app.syslog_status["error_at"]


def test_the_csv_has_readable_dates_and_no_live_formula(srv):  # noqa: F811
    base, app = srv
    app.accounts.login_failed('=HYPERLINK("http://x")', "10.0.0.9")
    r = call(base, tok(base, "admin@example.com"), "GET", "/audit.csv?kind=sign-ins")
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert "attachment" in r.headers["Content-Disposition"] and rows[0]["When (UTC)"].endswith(" UTC")
    assert "'=hyperlink" in {x["Who"][:11].lower() for x in rows}


def _listener():
    s = socket.create_server(("127.0.0.1", 0))
    got = []

    def run():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            with c:
                got.append(b"".join(iter(lambda c=c: c.recv(65536), b"")))

    threading.Thread(target=run, daemon=True).start()
    return s, got


def test_new_entries_go_to_the_log_server_and_wait_while_it_is_away(srv):  # noqa: F811
    base, app = srv
    admin = tok(base, "admin@example.com")
    assert audit_log.tick(app) == 0  # off
    assert call(base, admin, "POST", "/audit/forwarding/test").status_code == 400
    s, got = _listener()
    port = s.getsockname()[1]
    assert call(base, admin, "PATCH", "/settings", {"syslog": {"host": "127.0.0.1", "port": port, "protocol": "tcp"}}).status_code == 200
    app.accounts.record("eve\n<109>1 forged", None, "user changed", "x@example.com")
    assert audit_log.tick(app) == 2  # that, and the change of the setting; nothing from before
    assert audit_log.tick(app) == 0
    assert call(base, admin, "POST", "/audit/forwarding/test").status_code == 200
    s.shutdown(socket.SHUT_RDWR)  # or the thread waiting in accept() takes one more
    s.close()
    time.sleep(0.1)
    sent = b"".join(got)
    assert b"<109>1 20" in sent and b"x@example.com" in sent and b"\n" not in sent and b"signed in" not in sent
    app.accounts.record("admin@example.com", None, "user changed", "later@example.com")
    assert audit_log.tick(app) == 0 and app.syslog_status["error"]
    s = socket.create_server(("127.0.0.1", port))
    assert audit_log.tick(app) == 1
    s.close()
    # where it goes is for admins: not in the settings a viewer reads
    assert "syslog" not in call(base, tok(base, "viewer@example.com"), "GET", "/settings").text
    for bad in ({"host": "a b"}, {"host": "a..b"}, {"host": ".a"}, {"host": "x" * 64 + ".example"}, {"port": 0},
                {"protocol": "tls"}):
        assert call(base, admin, "PATCH", "/settings", {"syslog": bad}).status_code == 400
    for good in ("logs.example.com.", "::1", "10.0.0.5", ""):
        assert call(base, admin, "PATCH", "/settings", {"syslog": {"host": good}}).status_code == 200, good
