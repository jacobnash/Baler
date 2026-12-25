"""Alarm notifications on single-node (baler.single.notify): a signed webhook
on open and clear, an escalation only for an alarm nobody acknowledged,
email over SMTP, each sent once, and admin-only targets."""

from __future__ import annotations

import email
import hashlib
import hmac
import json
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")


class _Hook(BaseHTTPRequestHandler):
    got: ClassVar[list] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Hook.got.append((self.headers.get("X-Baler-Signature"), body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


class _Smtp(socketserver.StreamRequestHandler):
    """Just enough SMTP to take one message per connection."""
    got: ClassVar[list] = []

    def handle(self):
        w = self.wfile.write
        w(b"220 sink\r\n")
        data, in_data = [], False
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            if in_data:
                if line == ".":
                    _Smtp.got.append("\n".join(data))
                    in_data = False
                    w(b"250 ok\r\n")
                else:
                    data.append(line)
                continue
            cmd = line.split(" ")[0].upper()
            if cmd in ("EHLO", "HELO"):
                w(b"250 sink\r\n")
            elif cmd == "DATA":
                in_data = True
                w(b"354 go\r\n")
            elif cmd == "QUIT":
                w(b"221 bye\r\n")
                return
            else:
                w(b"250 ok\r\n")


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("notify"), graph_in_memory=True)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    srv = make_server(app, "127.0.0.1", 0)
    hook = ThreadingHTTPServer(("127.0.0.1", 0), _Hook)
    smtp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    for s in (srv, hook, smtp):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(email="admin@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield app, base, hdr, f"http://127.0.0.1:{hook.server_address[1]}/hook", smtp.server_address[1]
    for s in (srv, hook, smtp):
        s.shutdown()
    app.close()


def _alarm(app, point: str, severity: str = "critical", opened_at: float | None = None) -> int:
    with app.pool.connection() as conn:
        # stored as a rules pass stores one: stamped (fault_validity) at insert; an unstamped one is not notifiable
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, inputs_why) "
                     "VALUES (?,?,?,?,?,1,'its point was reporting when it began')",
                     ("r1", f"urn:point:{point}", f"{point} too warm", severity, opened_at or time.time()))
        return conn.execute("SELECT max(id) FROM alarms").fetchone()[0]


def test_webhook_on_open_and_clear_escalation_and_email(live, monkeypatch):
    from baler.single import notify

    app, base, hdr, hook_url, smtp_port = live
    monkeypatch.setenv("BALER_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("BALER_SMTP_PORT", str(smtp_port))
    monkeypatch.setenv("BALER_SMTP_FROM", "baler@example.com")
    monkeypatch.setenv("BALER_SMTP_TLS", "none")
    h = hdr()
    r = requests.post(base + "/notify/targets", headers=h, json={
        "name": "ops hook", "kind": "webhook", "target": hook_url, "min_severity": "warning"})
    assert r.status_code == 200, r.text
    hook = r.json()
    secret = hook["secret"]
    assert len(secret) > 20  # shown once
    assert requests.get(base + "/notify/targets", headers=h).json()[0]["secret"] == "set"
    esc = requests.post(base + "/notify/targets", headers=h, json={
        "name": "supervisor", "kind": "email", "target": "sup@example.com", "min_severity": "critical",
        "delay_min": 30}).json()
    # a test notification, from the target's own button
    assert requests.post(base + f"/notify/targets/{hook['id']}/test", headers=h).json() == {"ok": True, "error": None}
    _Hook.got.clear()

    time.sleep(0.01)
    a1 = _alarm(app, "ahu1-dat")
    a2 = _alarm(app, "ahu2-dat", severity="info")  # below the hook's floor
    assert notify.dispatch(app) == 1
    sig, body = _Hook.got[-1]
    assert sig == "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    msg = json.loads(body)
    assert msg["event"] == "open" and msg["alarm"]["id"] == a1 and msg["alarm"]["severity"] == "critical"
    assert notify.dispatch(app) == 0  # sent once
    # cleared: the hook hears it; no escalation for a cleared alarm
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (time.time(), a1))
    assert notify.dispatch(app, now=time.time() + 3600) == 1
    assert json.loads(_Hook.got[-1][1])["event"] == "clear"
    # escalation: still open and unacknowledged 30 min on -> the supervisor's email; an acked one isn't escalated
    a3 = _alarm(app, "ahu3-dat")
    a4 = _alarm(app, "ahu4-dat")
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET acked_at = ?, acked_by = 'op@example.com' WHERE id = ?", (time.time(), a4))
    assert notify.dispatch(app) == 2  # the hook hears both open
    _Smtp.got.clear()
    assert notify.dispatch(app, now=time.time() + 29 * 60) == 0
    assert notify.dispatch(app, now=time.time() + 31 * 60) == 1
    assert len(_Smtp.got) == 1
    mail = email.message_from_string(_Smtp.got[0])
    assert " ".join(mail["Subject"].split()).startswith("[Baler] Not acknowledged (critical): ahu3-dat too warm")
    assert mail["To"] == "sup@example.com" and "Nobody has acknowledged it yet." in mail.get_payload()
    assert notify.dispatch(app, now=time.time() + 60 * 60) == 0
    log = requests.get(base + "/notify/log", headers=h).json()
    assert {(x["alarm_id"], x["target"], x["event"], x["ok"]) for x in log} == {
        (a1, "ops hook", "open", True), (a1, "ops hook", "clear", True), (a3, "ops hook", "open", True),
        (a4, "ops hook", "open", True), (a3, "supervisor", "escalate", True)}
    assert a2 not in {x["alarm_id"] for x in log}
    assert {t["name"]: t["last_ok"] for t in requests.get(base + "/notify/targets", headers=h).json()} == {
        "ops hook": True, "supervisor": True}
    assert esc["delay_min"] == 30


def test_a_failing_target_is_logged_and_not_retried_forever(live):
    from baler.single import notify

    app, base, hdr, _, _ = live
    h = hdr()
    for t in requests.get(base + "/notify/targets", headers=h).json():
        requests.delete(base + f"/notify/targets/{t['id']}", headers=h)
    dead = requests.post(base + "/notify/targets", headers=h, json={
        "name": "dead", "kind": "webhook", "target": "http://127.0.0.1:9/nothing"}).json()
    time.sleep(0.01)
    _alarm(app, "ahu5-dat")
    t0 = time.time()
    assert notify.dispatch(app) == 1
    assert time.time() - t0 < 30
    got = requests.get(base + "/notify/targets", headers=h).json()[0]
    assert got["last_ok"] is False and got["last_error"]
    assert notify.dispatch(app) == 0
    assert requests.delete(base + f"/notify/targets/{dead['id']}", headers=h).json() == {"deleted": 1}


def test_targets_are_admin_only_and_checked(live):
    _, base, hdr, _, _ = live
    h, op = hdr(), hdr("op@example.com")
    assert requests.get(base + "/notify/targets", headers=op).status_code == 403
    assert requests.post(base + "/notify/targets", headers=op, json={}).status_code == 403
    for body in ({"name": "x", "kind": "sms", "target": "1"},
                 {"name": "x", "kind": "webhook", "target": "ftp://x"},
                 {"name": "x", "kind": "email", "target": "not-an-address"},
                 {"name": "x", "kind": "email", "target": "a@b.c", "delay_min": -1}):
        assert requests.post(base + "/notify/targets", headers=h, json=body).status_code == 400
