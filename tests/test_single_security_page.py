"""#553: one page of every control, port, destination and place data is stored, with what is listening now, and no
secret in it."""

from __future__ import annotations

import csv
import io
import json

import pytest

pytest.importorskip("pyoxigraph")
pytest.importorskip("requests")

from test_single_users import PW, call, srv, tok  # noqa: F401

from baler.single import notify, security_page, sources


def test_the_page_names_what_is_listening_and_every_destination_and_no_secret(srv, monkeypatch):  # noqa: F811
    base, app = srv
    monkeypatch.setenv("BALER_SMTP_HOST", "mail.example.com")
    monkeypatch.setenv("BALER_SMTP_FROM", "baler@example.com")
    monkeypatch.setenv("BALER_SMTP_PASSWORD", "smtp-secret-1")
    notify.save(app, {"name": "chat", "kind": "webhook", "target": "https://u:hook-secret-2@hooks.example.com/T0/hook-secret-3?token=hook-secret-4"})
    sources.save(app, {"name": "plant", "url": "http://10.1.2.3:8080/api/sys", "username": "reader", "password": "pull-secret-5",
                       "since": "2026-01-01"})
    admin = tok(base, "admin@example.com")
    r = call(base, admin, "GET", "/security")
    got = r.json()
    port = int(base.rsplit(":", 1)[1])
    web = got["ports"][0]
    assert web["port"] == port and web["direction"] == "in" and web["now"] in (True, None)
    if got["live"] is not None:
        assert any(x["state"] == "listening" and x["port"] == port for x in got["live"])
    out = {d["name"]: d for d in got["destinations"]}
    assert out["Webhook: chat"]["host"] == "hooks.example.com" and out["Webhook: chat"]["on"]
    assert (out["Haystack source: plant"]["host"], out["Haystack source: plant"]["port"]) == ("10.1.2.3", 8080)
    assert out["Email"]["on"] and not out["Weather"]["on"] and all(d["for"] and d["sends"] for d in got["destinations"])
    assert "no supplier login" in got["remote_access"] and {c["name"] for c in got["controls"]} >= {"Encryption (HTTPS)", "API keys"}
    sheet = call(base, admin, "GET", "/security.csv")
    rows = list(csv.reader(io.StringIO(sheet.content.decode("utf-8-sig"))))
    assert {"Control", "Port", "Destination", "Storage"} <= {x[0] for x in rows}
    with app.pool.connection() as conn:
        jwt = conn.execute("SELECT v FROM meta WHERE k = 'jwt_secret'").fetchone()
    for secret in ("secret-", *(jwt or ())):
        assert secret not in r.text and secret not in sheet.text, secret


def test_only_an_admin_reads_it(srv):  # noqa: F811
    base, _app = srv
    viewer = tok(base, "viewer@example.com")
    assert [call(base, viewer, "GET", p).status_code for p in ("/security", "/security.csv")] == [403, 403]


def test_a_system_that_will_not_say_what_is_open_is_not_read_as_nothing_open(srv, monkeypatch):  # noqa: F811
    import psutil

    _base, app = srv

    def no(*a, **k):
        raise psutil.AccessDenied

    monkeypatch.setattr(psutil.Process, "net_connections", no)
    got = security_page.state(app)
    assert got["live"] is None and got["ports"][0]["now"] is None, json.dumps(got["ports"])
