"""Findings, slice 2 (research file 15 §7): reading the record. The hand-off (an email complete on its own, a
scoped expiring on-network link to one finding with its Fixed form), the morning view (§5 blocks 0-8, ranking,
state words, since last shift, the shift note) and the spreadsheet findings log (cover, core columns, charts,
not judged). Each test names what it holds."""

from __future__ import annotations

import email
import email.policy
import io
import json
import re
import socketserver
import threading
import time
import zipfile
from typing import ClassVar

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    SITE,
    D,
    H,
    alarm,
    app,
    only,
    rules_ran,
    served,
    uri,
    write,
)

from baler.single import findings as fx
from baler.single import findings_handoff as fh
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin-1"}


@pytest.fixture(autouse=True)
def _no_mail_server(monkeypatch):
    """Whatever the shell has set, no test here reaches a real mail server: only the local sink below."""
    for k in ("BALER_SMTP_HOST", "BALER_SMTP_PORT", "BALER_SMTP_FROM", "BALER_SMTP_TLS", "BALER_SMTP_USER",
              "BALER_SMTP_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("BALER_PUBLIC_URL", "https://baler.example.org")  # what a link's address is made from


class _Smtp(socketserver.StreamRequestHandler):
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
                    data.append(line[1:] if line.startswith("..") else line)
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


@pytest.fixture
def sink(monkeypatch):
    """A local SMTP server that keeps what it is sent: no mail leaves the machine."""
    smtp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    threading.Thread(target=smtp.serve_forever, daemon=True).start()
    for k, v in {"BALER_SMTP_HOST": "127.0.0.1", "BALER_SMTP_PORT": str(smtp.server_address[1]),
                 "BALER_SMTP_FROM": "baler@example.com", "BALER_SMTP_TLS": "none"}.items():
        monkeypatch.setenv(k, v)
    _Smtp.got.clear()
    yield _Smtp.got
    smtp.shutdown()
    smtp.server_close()


def _wait(got, n=1):
    for _ in range(100):
        if len(got) >= n:
            return
        time.sleep(0.05)


def _two_sites(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 5 * H)
    fx.sync(app, NOW)
    return only(app, subject=EQ["alpha.ahu1"]), only(app, subject=EQ["zulu.ahu1"])


def charted_lately(app):  # noqa: F811 - fixtures
    """A fault still on is charted over the week up to the server's real clock (#470), not the tests' fixed NOW:
    its flagged point gets one reading in that week, taken from the clock when the test runs."""
    t = time.time() - 3 * 3600
    write(app, "alpha.ahu1.hv", t, t + 1)


def reporting_to_now(app):  # noqa: F811 - fixtures
    """The served routes judge at the clock's time: keep the units reporting up to it, so a finding reads as
    judged (one whose data stopped reads "not judged since", tested in test_single_findings)."""
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "zulu.ahu1.dat"):
        write(app, p, NOW, time.time() + 600)


# ------------------------------------------------------------------ the hand-off (§3)

def test_send_assigns_and_emails_a_message_complete_on_its_own_with_the_chart_and_the_link(app, served, sink):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    reporting_to_now(app)
    fx.edit(app, alpha["id"], {"action": "Check the heating valve actuator linkage"}, OPERATOR, now=NOW)
    r = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                      json={"name": "Tom Tech", "email": "tom@acme.example", "due": "2027-01-08"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["emailed"] and out["finding"]["state"] == "assigned" and out["finding"]["owner_name"] == "Tom Tech"
    assert out["url"].startswith("https://baler.example.org/f/") and "Tom Tech" not in out["url"]
    _wait(sink)
    msg = email.message_from_string(sink[0], policy=email.policy.default)
    assert msg["To"] == "tom@acme.example" and "AHU-1" in msg["Subject"] and "2027-01-08" in msg["Subject"]
    text = msg.get_body(("plain",)).get_content()
    for want in ("AHU-1", "Alpha Campus, room Mech 2.14", "Since 2026-12-23", "happening now",
                 "What to check first: Check the heating valve actuator linkage", "Sent by operator@example.com",
                 "Due: 2027-01-08 23:59", out["url"], "on the building network only"):
        assert want in text, want
    html = msg.get_body(("html",)).get_content()
    assert 'src="cid:chart"' in html
    png = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(png) == 1 and png[0]["Content-ID"] == "<chart>" and png[0].get_content()[:8] == b"\x89PNG\r\n\x1a\n"
    # H4: the same text comes back to paste; the history says who sent it to whom
    assert out["text"] == text.rstrip("\n")
    sent = [e for e in fx.history(app, alpha["id"]) if e["action"] == "sent"][-1]
    assert sent["who"] == "operator@example.com" and sent["detail"]["email"] == "tom@acme.example"


def test_who_sent_it_is_named_as_every_audit_names_them_never_by_an_api_keys_id(app, served):  # noqa: F811
    """Round 2 (L4's rule): a finding sent by an API key records the sender as 'API key "<name>"' (edit._who), and
    no address to tell them later: never the key's subject id as an email. A person's own address is kept."""
    base, h = served
    alpha, _z = _two_sites(app)
    r = requests.post(base + "/auth/api-keys", headers=h["admin"], json={"name": "Dispatch bot", "role": "operator"})
    assert r.status_code in (200, 201), r.text
    key = r.json()
    r = requests.post(f"{base}/findings/{alpha['id']}/send", headers={"Authorization": f"Bearer {key['key']}"},
                      json={"name": "Tom Tech", "email": "tom@acme.example"})
    assert r.status_code == 200, r.text
    sent = [e for e in fx.history(app, alpha["id"]) if e["action"] == "sent"][-1]
    assert sent["detail"].get("sender") == 'API key "Dispatch bot"' and sent["detail"].get("sender_email") is None, sent
    assert key["id"] not in json.dumps(sent["detail"]), sent
    assert sent["who_kind"] == "key", sent  # an API key is a key in the finding's history, never a "user"
    r = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                      json={"name": "Tom Tech", "email": "tom@acme.example"})
    sent = [e for e in fx.history(app, alpha["id"]) if e["action"] == "sent"][-1]
    assert sent["detail"]["sender_email"] == "operator@example.com", sent


def test_a_link_an_api_key_withdraws_is_recorded_as_the_keys_in_the_findings_history(app, served):  # noqa: F811
    """Strict review (LOW): withdrawing links wrote {"kind": "user"} whoever did it. A re-send by an API key
    withdraws the earlier link (revoke_all), and an API key's revoke (one link): each is the key's ("key"), named
    as every audit names it; a person's stays "user"."""
    base, h = served
    alpha, _z = _two_sites(app)
    r = requests.post(base + "/auth/api-keys", headers=h["admin"], json={"name": "Dispatch bot", "role": "operator"})
    assert r.status_code in (200, 201), r.text
    key = {"Authorization": f"Bearer {r.json()['key']}"}
    for _ in range(2):  # the second send withdraws the first link (revoke_all)
        r = requests.post(f"{base}/findings/{alpha['id']}/send", headers=key, json={"name": "Tom", "email": "t@acme.example"})
        assert r.status_code == 200, r.text
    live = [x for x in fh.links(app, alpha["id"]) if x["revoked_at"] is None]
    r = requests.post(f"{base}/findings/{alpha['id']}/links/{live[0]['id']}/revoke", headers=key, json={})
    assert r.status_code == 200, r.text
    withdrawn = [(e["who"], e["who_kind"]) for e in fx.history(app, alpha["id"]) if e["action"] == "link withdrawn"]
    assert withdrawn == [('API key "Dispatch bot"', "key")] * 2, withdrawn
    requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"], json={"name": "Tom", "email": "t@acme.example"})
    requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"], json={"name": "Tom", "email": "t@acme.example"})
    last = [e for e in fx.history(app, alpha["id"]) if e["action"] == "link withdrawn"][-1]
    assert last["who_kind"] == "user", last


def test_the_link_token_is_random_and_only_its_hash_is_stored(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    out = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                        json={"name": "Tom Tech", "email": "tom@acme.example"}).json()
    token = out["url"].rsplit("/", 1)[1]
    assert len(token) >= 43  # 256 bits
    with app.pool.connection() as conn:
        dump = "\n".join(str(r) for t in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                         for r in conn.execute(f'SELECT * FROM "{t}"'))
    assert token not in dump
    import hashlib

    assert hashlib.sha256(token.encode()).hexdigest() in dump
    listed = requests.get(f"{base}/findings/{alpha['id']}/links", headers=h["operator"]).json()
    assert listed[0]["name"] == "Tom Tech" and token not in json.dumps(listed) and "token_hash" not in listed[0]
    assert "error" not in out or out.get("email_error")  # email not set up here: the link and text come back
    assert out["email_error"] and not out["emailed"]


def test_the_link_shows_one_finding_and_its_only_write_is_the_fixed_form(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, zulu = _two_sites(app)
    charted_lately(app)
    fx.act(app, zulu["id"], "ack", {}, OPERATOR, now=NOW)
    out = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                        json={"name": "Tom Tech", "email": "tom@acme.example"}).json()
    page = requests.get(base + out["path"])
    assert page.status_code == 200
    for k, v in (("Content-Security-Policy", "default-src 'none'"), ("Referrer-Policy", "no-referrer"),
                 ("X-Frame-Options", "DENY"), ("Cache-Control", "no-store")):
        assert v in page.headers[k]
    t = page.text
    assert "AHU-1" in t and "Mech 2.14" in t and "<svg" in t and 'action="/f/' in t
    for never in ("Zulu", "AHU-2", "held(his", "per day", "cost", "<script", "r-hc"):
        assert never not in t, never
    g = fx.load(app, alpha["id"])
    assert g["state"] == "assigned"  # sent made it assigned; opening is "seen", not a step back
    # the form: only found and done count; nothing else of the record is reachable
    r = requests.post(base + out["path"] + "/fixed", data={"found": "linkage slipped", "done": "re-clamped the linkage",
                                                   "state": "verified", "class": "safety", "owner_name": "Mallory",
                                                   "by": "Mallory"})
    assert r.status_code == 200 and "recorded as fixed" in r.text
    g = fx.load(app, alpha["id"])
    assert (g["state"], g["fixed_by"], g["class"], g["owner_name"]) == ("fixed", "Tom Tech", "energy", "Tom Tech")
    assert g["correction"]["done"] == "re-clamped the linkage"
    ev = fx.history(app, alpha["id"])[-1]
    assert (ev["action"], ev["who"], ev["who_kind"]) == ("reported fixed", "Tom Tech", "link")
    again = requests.post(base + out["path"] + "/fixed", data={"done": "again"})
    assert again.status_code == 409 and fx.load(app, alpha["id"])["state"] == "fixed"
    assert fx.load(app, zulu["id"])["state"] == "acknowledged"  # the other site untouched


def test_saying_a_new_findings_link_was_seen_counts_as_seen(app):  # noqa: F811 - fixtures
    alpha, _z = _two_sites(app)
    token, _link = fh.issue(app, alpha["id"], "Tom Tech", None, "operator@example.com")
    from baler.single.app import make_server

    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = requests.post(f"http://127.0.0.1:{srv.server_address[1]}/f/{token}/ack")
    finally:
        srv.shutdown()
    assert r.status_code == 200
    g = fx.load(app, alpha["id"])
    ev = fx.history(app, alpha["id"])[-1]
    assert g["state"] == "acknowledged" and (ev["who"], ev["note"]) == ("Tom Tech", "from the link")


def test_a_link_stops_working_once_withdrawn_or_expired_and_a_guess_finds_nothing(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    out = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                        json={"name": "Tom Tech", "email": "tom@acme.example"}).json()
    assert requests.get(base + out["path"]).status_code == 200
    lid = out["link"]["id"]
    # expired
    with app.pool.connection() as conn:
        conn.execute("UPDATE finding_links SET expires_at = ? WHERE id = ?", (time.time() - 1, lid))
    r = requests.get(base + out["path"])
    assert r.status_code == 410 and "doesn't work here" in r.text and "AHU-1" not in r.text
    assert requests.post(base + out["path"] + "/fixed", data={"done": "x"}).status_code == 410
    with app.pool.connection() as conn:
        conn.execute("UPDATE finding_links SET expires_at = ? WHERE id = ?", (time.time() + D, lid))
    # withdrawn
    r = requests.post(f"{base}/findings/{alpha['id']}/links/{lid}/revoke", headers=h["operator"], json={})
    assert r.status_code == 200 and r.json()["revoked_by"] == "operator@example.com"
    r = requests.get(base + out["path"])
    assert r.status_code == 410 and "doesn't work here" in r.text
    assert requests.post(base + out["path"] + "/fixed", data={"done": "x"}).status_code == 410
    assert fx.load(app, alpha["id"])["state"] == "assigned"
    assert fx.history(app, alpha["id"])[-1]["action"] == "link withdrawn"
    # a guess
    assert requests.get(base + "/f/" + "A" * 43).status_code == 410
    assert requests.get(base + "/f/x").status_code == 410


def test_the_link_answers_only_on_the_building_network(app, served, monkeypatch):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    out = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                        json={"name": "Tom Tech", "email": "tom@acme.example"}).json()
    monkeypatch.setenv("BALER_TRUSTED_PROXIES", "127.0.0.1")  # as behind the site's own proxy
    r = requests.get(base + out["path"], headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 410 and "building network" in r.text and "AHU-1" not in r.text
    assert requests.post(base + out["path"] + "/fixed", data={"done": "x"}, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 410
    assert requests.get(base + out["path"], headers={"X-Forwarded-For": "10.1.2.3"}).status_code == 200
    assert fx.load(app, alpha["id"])["state"] == "assigned"
    # a proxy forwarded it, and no proxy is trusted: the connecting address says nothing; refused
    monkeypatch.delenv("BALER_TRUSTED_PROXIES")
    r = requests.get(base + out["path"], headers={"X-Forwarded-For": "10.1.2.3"})
    assert r.status_code == 410 and "AHU-1" not in r.text
    for ip, ok in (("2001::1", False), ("198.18.0.1", False), ("10.0.0.1", True), ("192.168.1.9", True), ("172.16.4.4", True), ("127.0.0.1", True),
                   ("fe80::1", True), ("::ffff:192.168.0.2", True), ("fd00::1", True), ("8.8.8.8", False),
                   ("2001:4860::8888", False), ("::ffff:8.8.8.8", False), ("?", False), ("", False)):
        assert fh.on_network(ip) is ok, ip


def test_a_site_limited_operator_sends_and_withdraws_on_their_sites_only(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, zulu = _two_sites(app)
    _t, zlink = fh.issue(app, zulu["id"], "Zed", None, "admin")
    for m, p, body in (("POST", f"/findings/{zulu['id']}/send", {"name": "x", "email": "x@y.example"}),
                       ("GET", f"/findings/{zulu['id']}/links", None),
                       ("POST", f"/findings/{zulu['id']}/links/{zlink['id']}/revoke", {}),
                       ("POST", f"/findings/{alpha['id']}/links/{zlink['id']}/revoke", {})):
        r = requests.request(m, base + p, headers=h["operator"], json=body)
        assert r.status_code == 404 and "zed" not in r.text.lower(), (p, r.text)
    assert fh.links(app, zulu["id"])[0]["revoked_at"] is None
    assert requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["viewer"],
                         json={"name": "x", "email": "x@y.example"}).status_code == 403
    r = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                      json={"name": "x", "email": "x@y.example\r\nBcc: all@example.com"})
    assert r.status_code == 400


def test_the_sender_hears_once_when_it_is_verified_or_comes_back(app, sink):  # noqa: F811 - fixtures
    alpha, _z = _two_sites(app)
    with app.pool.connection() as conn:
        fx.event(conn, alpha["id"], OPERATOR, "sent", "new", "assigned", detail={"sender_email": "op@example.com"})
    fh.tell_sender(app, alpha["id"], "recurred")
    _wait(sink)
    msg = email.message_from_string(sink[0], policy=email.policy.default)
    assert msg["To"] == "op@example.com" and "came back" in msg["Subject"]
    assert fx.history(app, alpha["id"])[-1]["action"] == "sender told"


def test_when_the_last_sender_was_an_api_key_nobody_earlier_is_told(app, sink):  # noqa: F811 - fixtures
    """The last sender is told; an API key has no mailbox, so nobody is: never an earlier sender who no longer
    holds the finding."""
    alpha, _z = _two_sites(app)
    with app.pool.connection() as conn:
        fx.event(conn, alpha["id"], OPERATOR, "sent", "new", "assigned", detail={"sender_email": "op@example.com"})
        fx.event(conn, alpha["id"], OPERATOR, "sent", "assigned", "assigned",
                 detail={"sender": 'API key "Dispatch bot"', "sender_email": None})
    fh.tell_sender(app, alpha["id"], "recurred")
    time.sleep(0.5)
    assert sink == [] and fx.history(app, alpha["id"])[-1]["action"] == "sent"


# ------------------------------------------------------------------ the morning view (§5)

def _manual(app, equip, title, cls="equipment", since=NOW - 2 * H, at=NOW - H):  # noqa: F811 - fixtures
    from baler.scope import EVERYTHING

    f, _ = fx.raise_finding(app, {"equip": "@" + EQ[equip], "title": title, "class": cls, "since": since},
                            OPERATOR, EVERYTHING, now=at)
    return f


def test_the_top_list_is_five_safety_never_capped_ranked_with_the_reason(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)  # costed, and happening now
    fx.sync(app, NOW)
    for k in range(6):
        _manual(app, "alpha.ahu2", f"loose panel {k}")
    s1 = _manual(app, "alpha.ahu2", "smoke damper stuck", "safety")
    s2 = _manual(app, "alpha.ahu1", "belt guard missing", "safety")
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    # safety raised by hand is open until a person closes it: action now, never capped
    assert {x["id"] for x in m["action_now"]} == {s1["id"], s2["id"]} and {x["chip"] for x in m["action_now"]} == {"SAFETY"}
    top = m["top"]
    assert len(top) == 5 and m["top_of"]["of"] == 7
    # the fault happening now leads (#387); the six raised by hand follow, and the two the cap holds back are counted
    # (#476 review H4: the chip is the past week's cost a day, and says so)
    assert top[0]["equip_dis"] == "AHU-1" and top[0]["chip"].endswith(("/day, past week", "/day, past week est"))
    assert top[0]["state_word"] == "Fault now" and {x["chip"] for x in top[1:]} == {"no tariff"}
    assert m["top_of"]["left_out"] == {"now": 0, "by_hand": 2, "not_judged": 0, "not_now": 0}
    assert "safety findings first" in m["top_of"]["rule"]  # #389: in plain words
    # a safety finding not happening now ranks first in the list, above the cap
    from baler.single import site_settings

    site_settings.put(app, {"finding_rules": {"r-hc": {"class": "safety"}}}, "admin")
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW + 60)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW + 60, record=False)
    assert m["top"][0]["chip"] == "SAFETY" and len(m["top"]) == 1 + 5 and m["top_of"]["safety"] == 1


def _faults(app, rows, at, classes=None):  # noqa: F811 - fixtures
    """rows: (rule id, point, opened, cleared or None). Each rule is its own, so each (rule, unit) is one finding;
    classes: {rule id: class}. Synced at `at`. Returns {(rule id, unit): the finding}."""
    from baler.scope import EVERYTHING
    from baler.single import site_settings

    with app.pool.connection() as conn:
        for rid in {r[0] for r in rows}:
            conn.execute("INSERT OR IGNORE INTO rules (id, name, filter, code, created_at) VALUES (?,?,?,?,0)",
                         (rid, f"Rule {rid}", "point", "his.gt(70)"))
    # each rule's run history, as the rules loop leaves it (#403: a finding is judged only by a rule that ran)
    rules_ran(app)
    if classes:
        site_settings.put(app, {"finding_rules": {k: {"class": v} for k, v in classes.items()}}, "admin")
    for rid, point, opened, cleared in rows:
        alarm(app, rid, point, opened, cleared)
    fx.sync(app, at)
    return {(f["rule_id"], f["subject"]): f for f in fx.listing(app, EVERYTHING, state="all", now=at)
            if f["kind"] == "rule"}


AHU1_DAT, AHU2_DAT = "alpha.ahu1.dat", "alpha.ahu2.dat"
ON5 = [("e-1", AHU1_DAT), ("e-1", AHU2_DAT), ("e-2", AHU1_DAT), ("e-2", AHU2_DAT), ("e-3", AHU1_DAT)]
NONE_LEFT = {"now": 0, "by_hand": 0, "not_judged": 0, "not_now": 0}


def _not_shown(app, m, at):  # noqa: F811 - fixtures
    """What Today's list holds back, counted from the findings themselves by fm.attention."""
    from baler.scope import EVERYTHING

    seen = {x["id"] for x in m["top"]} | {x["id"] for x in m["action_now"]}
    out = dict(NONE_LEFT)
    for f in fx.listing(app, EVERYTHING, SITE["alpha"], "open", at):
        if f["kind"] != "data" and not f["snoozed"] and f["state"] != "fixed" and f["id"] not in seen:
            out[fm.attention(f)] += 1
    return out


@pytest.mark.parametrize("kind", ["rule", "by_hand"])
def test_what_is_happening_now_ranks_above_what_is_not_whatever_its_class(app, kind):  # noqa: F811 - fixtures
    """#387: one equipment fault on now and two comfort findings that are not (two faults that cleared, or two
    raised by hand): the one on now is FIRST."""
    rows = [("r-hc", "alpha.ahu1.hv", NOW - 5 * H, None)]  # open: happening now
    if kind == "rule":
        rows += [("c-1", AHU2_DAT, NOW - 9 * H, NOW - 8 * H), ("c-2", AHU1_DAT, NOW - 7 * H, NOW - 6 * H)]
    fs = _faults(app, rows, NOW, {"c-1": "comfort", "c-2": "comfort"})
    on = fs[("r-hc", EQ["alpha.ahu1"])]
    if kind == "rule":
        c1, c2 = fs[("c-1", EQ["alpha.ahu2"])], fs[("c-2", EQ["alpha.ahu1"])]
        # #472: when each ended
        words = [f"Stopped {fx.local(NOW - 8 * H, c1['tz'])}", f"Stopped {fx.local(NOW - 6 * H, c2['tz'])}"]
    else:
        c1 = _manual(app, "alpha.ahu2", "too warm by the window", "comfort", since=NOW - 9 * H)
        c2 = _manual(app, "alpha.ahu2", "draught at the door", "comfort", since=NOW - 7 * H)
        words = ["Open (new)"] * 2
    assert on["class"] not in ("safety", "comfort") and not c1["occurring"] and not c2["occurring"]
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    assert [x["id"] for x in m["top"]] == [on["id"], c1["id"], c2["id"]], [(x["ref"], x["chip"]) for x in m["top"]]
    assert [x["state_word"] for x in m["top"]] == ["Fault now", *words]
    assert [x["chip"] for x in m["top"]][1:] == ["COMFORT"] * 2
    assert m["top_of"]["left_out"] == NONE_LEFT
    # the sentence the page prints is the order it sorts by, word for word (fm.RANKED); CAP is its "five"
    assert fm.CAP == 5 and m["top_of"]["cap"] == 5
    assert m["top_of"]["rule"] == fm.RANKED == (  # #389: in plain words, the same order
        "safety findings first, all of them (those here cannot be judged now or are not on now, in that order, oldest "
        "first; the others are under Action now); then up to five more: faults on now, then findings raised by hand "
        "and still open (at most two of the five while other findings wait), then findings that cannot be judged now, "
        "then faults not on now; within each: comfort first, then the highest cost a day (one with a cost before one "
        "without), then the oldest")
    assert list(fm.GROUP) == ["now", "by_hand", "not_judged", "not_now"] and list(fm.GROUP.values()) == [0, 1, 2, 3]


@pytest.mark.parametrize(("cls", "n", "live"), [
    ("equipment", 6, "costed"), ("comfort", 6, "costed"), ("comfort", 5, "costed"), ("equipment", 6, "plain"),
    ("equipment", 5, "plain"), ("energy", 6, "plain"), ("comfort", 6, "comfort")])
def test_old_findings_raised_by_hand_never_cap_a_fault_happening_now_out_of_the_top(app, cls, n, live):  # noqa: F811
    """#387 (review 2): raised by hand, 40 days old and untouched, whatever their class: a rule fault happening now
    outranks every one of them, so the cap never drops it. What the cap does drop is counted."""
    for k in range(n):
        _manual(app, "alpha.ahu2", f"old complaint {k}", cls, since=NOW - (40 + k) * D, at=NOW - (40 + k) * D)
    rid, point = ("r-hc", "alpha.ahu1.hv") if live == "costed" else ("r-live", AHU1_DAT)
    fs = _faults(app, [(rid, point, NOW - 2 * H, None)], NOW, {"r-live": "comfort"} if live == "comfort" else None)
    (fault,) = fs.values()
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    assert m["top"][0]["id"] == fault["id"] and m["top"][0]["state_word"] == "Fault now", [
        (x["ref"], x["chip"], x["state_word"], x["age"]) for x in m["top"]]
    assert (m["top_of"]["shown"], m["top_of"]["of"]) == (5, n + 1)
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "by_hand": n - 4} == _not_shown(app, m, NOW)


def test_a_finding_raised_by_hand_that_the_cap_leaves_out_is_counted_as_raised_by_hand(app):  # noqa: F811 - fixtures
    """#387 (review): nothing judges a finding raised by hand, so it is never "happening now" or "not now": its
    own group, under the faults happening now and above everything else. Capped out, it is counted, by name."""
    fs = _faults(app, [(r, p, NOW - (9 - k) * H, None) for k, (r, p) in enumerate(ON5[:4])] + [
        ("c-nn", AHU2_DAT, NOW - 20 * H, NOW - 19 * H)], NOW, {"c-nn": "comfort"})
    assert len(fs) == 5 and sum(f["occurring"] for f in fs.values()) == 4
    complaint = _manual(app, "alpha.ahu2", "OR 3 too warm, staff complaint", "comfort")
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    # four live faults, then the complaint: above the comfort fault that cleared, older as that one is
    assert [x["state_word"] for x in m["top"]] == ["Fault now"] * 4 + ["Open (new)"] and m["top"][4]["id"] == complaint["id"]
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "not_now": 1} == _not_shown(app, m, NOW)
    _faults(app, [ON5[4] + (NOW - 5 * H, None)], NOW + 30)  # a fifth live fault: the cap now holds the complaint back
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW + 40, record=False)
    assert complaint["id"] not in [x["id"] for x in m["top"]] and (m["top_of"]["shown"], m["top_of"]["of"]) == (5, 7)
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "by_hand": 1, "not_now": 1} == _not_shown(app, m, NOW + 40)
    # acknowledged, it is still counted; snoozed, it leaves the list and the count, as before
    fx.act(app, complaint["id"], "ack", {}, OPERATOR, now=NOW + 60)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW + 120, record=False)
    assert m["top_of"]["left_out"]["by_hand"] == 1
    fx.act(app, complaint["id"], "snooze", {"until": NOW + 3 * D}, OPERATOR, now=NOW + 180)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW + 240, record=False)
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "not_now": 1} and m["top_of"]["of"] == 6


def test_the_page_says_in_one_line_what_the_cap_left_out(tmp_path):
    """findings.js: under the list, "Not shown: 1 happening now, 2 raised by hand." and the link to Findings, from
    top_of.left_out, the empty groups left out; nothing when nothing is left out. The function is run in node."""
    import shutil
    import subprocess
    from pathlib import Path

    js = (Path(fm.__file__).parent / "static" / "findings.js").read_text()
    top = js[js.index("  function topBlock(m) {"):js.index("  function cameBack(m) {")]
    # #420: the "Not shown" link is top_of.link (exactly the findings held back); "All findings" is the list
    assert "notShown(t)" in top and top.count('href: "#findings"') == 1 and "href: t.link" in top, top
    assert "innerHTML" not in top, top
    got = re.search(r"  function notShown\(t\) \{\n.*?\n  \}\n", js, re.DOTALL)
    assert got and "left_out" in got.group(0), "the page does not read top_of.left_out"
    assert all(f"{k}:" in got.group(0) or f'"{k}"' in got.group(0) for k in fm.GROUP), "a group the page cannot say"
    if not shutil.which("node"):
        pytest.skip("needs node to run the page's function")
    cases = [{"left_out": {"now": 1, "by_hand": 2, "not_judged": 0, "not_now": 3},
              "left_out_not_now": {"stopped": 1, "rule_changed": 2}},
             {"left_out": {"now": 0, "by_hand": 0, "not_judged": 1, "not_now": 0}, "left_out_not_now": {}},
             {"left_out": {"now": 2, "by_hand": 1, "not_judged": 4, "not_now": 5},
              "left_out_not_now": {"stopped": 1, "unit_off": 1, "cannot_check": 1, "rule_changed": 2}},
             {"left_out": {"now": 0, "by_hand": 0, "not_judged": 0, "not_now": 0}}, {},
             {"left_out": {"now": 0, "by_hand": 0, "not_judged": 0, "not_now": 2}}]  # no split: said, never dropped
    src = tmp_path / "not_shown.js"
    src.write_text(got.group(0) + f"console.log(JSON.stringify({json.dumps(cases)}.map(notShown)));\n")
    out = subprocess.run(["node", str(src)], capture_output=True, text=True, check=True).stdout
    # #472: each state not on now by its own short word, never one phrase for all four
    assert json.loads(out) == ["Not shown: 1 happening now, 2 raised by hand, 1 stopped, 2 rule changed. ",
                               "Not shown: 1 not judged. ",
                               ("Not shown: 2 happening now, 1 raised by hand, 4 not judged, 1 stopped, 1 unit off, "
                                "1 can't check, 2 rule changed. "), "", "", "Not shown: 2 not on now. "]


def test_attention_answers_for_any_finding_and_what_it_cannot_read_is_not_judged():
    """One of GROUP whatever it is given: a finding with no verdict (missing, None, empty or partial judgeable) or
    no kind is "not_judged", never an error and never "not happening now"."""
    for f in ({}, {"kind": "rule"}, {"kind": "rule", "judgeable": None}, {"kind": "rule", "judgeable": {}},
              {"kind": "rule", "judgeable": {"on": None, "ok": None}}, {"kind": "rule", "judgeable": {"on": False}},
              {"judgeable": {"on": True, "ok": True}}, {"kind": None, "judgeable": {"on": False, "ok": True}}):
        assert fm.attention(f) == "not_judged", f
    assert fm.attention({"kind": "rule", "judgeable": {"on": True}}) == "now"
    assert fm.attention({"kind": "rule", "judgeable": {"ok": True}}) == "not_now"
    assert fm.attention({"kind": "manual"}) == fm.attention({"kind": "manual", "judgeable": None}) == "by_hand"


def _one_not_judged(app, n_on):  # noqa: F811 - fixtures
    """n_on equipment faults on now; a comfort fault (c-nj) whose only point stopped reporting at NOW; an older
    comfort fault (c-nn) and an equipment one (e-nn) that cleared. Read six hours on."""
    later = NOW + 6 * H
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, NOW, later)  # every point but AHU-1's heating valve goes on reporting
    fs = _faults(app, [(r, p, NOW - (9 - k) * H, None) for k, (r, p) in enumerate(ON5[:n_on])] + [
        ("c-nj", "alpha.ahu1.hv", NOW - 3 * H, None), ("c-nn", AHU2_DAT, NOW - 20 * H, NOW - 19 * H),
        ("e-nn", AHU2_DAT, NOW - 22 * H, NOW - 21 * H)], later, {"c-nj": "comfort", "c-nn": "comfort"})
    nj, nn = fs[("c-nj", EQ["alpha.ahu1"])], fs[("c-nn", EQ["alpha.ahu2"])]
    assert not nj["judgeable"]["ok"] and not nj["judgeable"].get("on") and nj["state_word"].startswith("Not judged")
    return later, nj, nn


def test_a_finding_whose_data_stopped_is_not_judged_never_ranked_as_not_happening(app):  # noqa: F811 - fixtures
    """#387 (review): not known is not "not happening": it ranks under what needs attention now and above what
    is not happening now, whatever the ages."""
    later, nj, nn = _one_not_judged(app, 4)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=later, record=False)
    ids = [x["id"] for x in m["top"]]
    assert [x["state_word"] for x in m["top"]][:4] == ["Fault now"] * 4 and ids[4] == nj["id"], [
        (x["ref"], x["chip"], x["state_word"]) for x in m["top"]]
    assert nn["id"] not in ids and nn["first_seen"] < nj["first_seen"]  # older and comfort too, and still below
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "not_now": 2}


def test_a_not_judged_finding_the_cap_leaves_out_is_counted_as_not_judged(app):  # noqa: F811 - fixtures
    later, nj, _nn = _one_not_judged(app, 5)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=later, record=False)
    assert [x["state_word"] for x in m["top"]] == ["Fault now"] * 5 and nj["id"] not in [x["id"] for x in m["top"]]
    assert m["top_of"]["left_out"] == {**NONE_LEFT, "not_judged": 1, "not_now": 2}


def test_every_finding_the_list_does_not_show_is_counted_in_left_out(app):  # noqa: F811 - fixtures
    later, _nj, _nn = _one_not_judged(app, 5)
    for k in range(3):
        _manual(app, "alpha.ahu2", f"loose panel {k}")
    m = fm.morning(app, ADMIN, SITE["alpha"], now=later, record=False)
    t = m["top_of"]
    assert t["left_out"] == _not_shown(app, m, later) == {"now": 0, "by_hand": 3, "not_judged": 1, "not_now": 2}
    assert t["shown"] == len(m["top"]) == 5 and t["shown"] + sum(t["left_out"].values()) == t["of"] == 11
    assert set(t["left_out"]) == set(fm.GROUP)  # one helper names the groups, for the order and for the counts


@pytest.mark.parametrize("n", [0, 1, 6, 20])
def test_no_safety_finding_is_ever_capped_out_and_the_counts_are_exact(app, n):  # noqa: F811 - fixtures
    rows = [(f"s-{k // 2}", (AHU1_DAT, AHU2_DAT)[k % 2], NOW - (30 - k) * H, NOW - (29.5 - k) * H) for k in range(n)]
    fs = _faults(app, rows, NOW, {r[0]: "safety" for r in rows})
    assert len(fs) == n and all(f["class"] == "safety" and not f["occurring"] for f in fs.values())
    for k in range(7):
        _manual(app, "alpha.ahu2", f"loose panel {k}")
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    t = m["top_of"]
    assert [x["chip"] for x in m["top"]] == ["SAFETY"] * n + ["no tariff"] * 5
    assert {x["id"] for x in m["top"][:n]} == {f["id"] for f in fs.values()}
    assert [x["id"] for x in m["top"][:n]] == [f["id"] for f in sorted(fs.values(), key=lambda f: f["first_seen"])]
    assert (t["shown"], t["of"], t["safety"], t["cap"]) == (n + 5, n + 7, n, 5)
    assert t["left_out"] == {**NONE_LEFT, "by_hand": 2} == _not_shown(app, m, NOW)


def test_a_safety_finding_not_happening_now_still_outranks_a_comfort_one_that_is(app):  # noqa: F811 - fixtures
    fs = _faults(app, [("r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H),  # safety, cleared: not happening now
                       ("r-two", AHU2_DAT, NOW - 3 * H, None)],  # comfort, open: happening now
                 NOW, {"r-hc": "safety", "r-two": "comfort"})
    assert len(fs) == 2
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    hc = next(f for f in fs.values() if f["rule_id"] == "r-hc")  # #472: it stopped, and says when
    assert [(x["chip"], x["state_word"]) for x in m["top"]] == [("SAFETY", f"Stopped {fx.local(NOW - 4 * H, hc['tz'])}"),
                                                                ("COMFORT", "Fault now")]
    assert m["action_now"] == [] and m["top_of"]["safety"] == 1


def test_the_sort_key_is_safety_then_the_group_then_the_order_inside_it():
    """rank()'s key, with no app: safety before all; then fm.attention's group (now, by hand, not judged, not
    now); inside a group comfort, cost per day, oldest first, and the finding's number last."""
    def key(cls, group, per_day=None, first=0.0, number=1):
        f = {"class": cls, "subject": "s", "first_seen": first, "number": number,
             "kind": "manual" if group == "by_hand" else "rule",
             "judgeable": {"on": group == "now", "ok": group != "not_judged"},
             "cost": {"costed": True, "per_day": per_day, "currency": "CAD"} if per_day else {}}
        assert fm.attention(f) == group
        return fm.rank(f, set())[0]

    want = [key("safety", "now", first=9.0), key("safety", "not_judged", first=5.0), key("safety", "not_now"),
            key("comfort", "now", first=9.0), key("energy", "now", per_day=9.0), key("energy", "now", per_day=2.0),
            key("equipment", "now"), key("equipment", "now", number=2), key("equipment", "now", first=5.0),
            key("comfort", "by_hand"), key("energy", "by_hand", per_day=50.0), key("equipment", "by_hand"),
            key("equipment", "by_hand", first=5.0), key("comfort", "not_judged", first=9.0),
            key("equipment", "not_judged"), key("comfort", "not_now"), key("energy", "not_now", per_day=99.0),
            key("equipment", "not_now")]
    assert sorted(want) == want and len(set(want)) == len(want)  # a strict order: no two keys tie
    # a fault on now with one of its points stopped is still "now" (judgeable's positive verdict wins)
    assert fm.attention({"kind": "rule", "judgeable": {"on": True, "ok": False}}) == "now"


def test_every_unit_has_one_state_in_words_and_the_totals_add_up(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    fm.NOT_JUDGED.append(lambda app, site, now: [{"equip": EQ["alpha.ahu1"], "reason": "trend audit: 3 gaps"}]
                         if site == SITE["alpha"] else [])
    try:
        m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    finally:
        fm.NOT_JUDGED.clear()
    words = {u["dis"]: u["words"] for u in m["units"]}
    assert words == {"AHU-1": "Fault now", "AHU-2": "Not judged: no rule checks it"}
    t = m["totals"]
    assert t["units"] == 2 == sum(t[k] for k in ("fault", "healthy", "not_judged", "not_reporting", "out_of_service"))
    # the header's parts add up to the units (the review, round 10): "reporting" overlapped them and is gone
    # #466: one part a state; how many were fully checked is apart (the only "judged" in a total)
    assert t["healthy"] == 0 and m["health"] == {"units": 2, "fault": 1, "fault_earlier": 0, "open_finding": 0,
                                                 "healthy": 0, "partly_checked": 0, "accepted": 0, "not_judged": 1,
                                                 "not_reporting": 0, "never_reported": 0, "out_of_service": 0,
                                                 # AHU-1's trend audit could not judge it: never fully checked
                                                 "fully_checked": 0,
                                                 "words": "1 fault, 1 not judged · 0 of 2 units fully checked"}
    assert [u["dis"] for u in m["cant_vouch"]] == ["AHU-2"]
    # once its data stops, a unit is "not reporting", never healthy
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW + 5 * H, record=False)
    assert {u["state"] for u in m["units"]} == {"not_reporting"} and m["totals"]["healthy"] == 0
    assert m["units"][0]["words"].startswith("Not reporting since 2026-12-23")
    assert [x["title"] for x in m["data_items"]] == ["Not reporting: Haystack source site"] or m["data_items"] == []


def test_a_not_judged_source_is_shown_and_the_unit_is_never_healthy(app):  # noqa: F811 - fixtures
    fm.NOT_JUDGED.append(lambda app, site, now: [{"equip": EQ["alpha.ahu1"], "reason": "trend audit: 3 gaps"}])
    try:
        m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    finally:
        fm.NOT_JUDGED.clear()
    ahu1 = next(u for u in m["units"] if u["dis"] == "AHU-1")
    assert ahu1["state"] == "not_judged" and ahu1["words"] == "Not judged: trend audit: 3 gaps"


def test_what_an_api_key_did_since_the_last_shift_is_still_listed_now_it_is_a_key(app):  # noqa: F811 - fixtures
    """A key's actions are kind "key" (findings.actor_of): the "done by the last shift" list still shows them, as
    it did when a key was recorded as a "user"; a shift's boundary is still a person's visit."""
    a = {"role": "operator", "sub": "op-a"}
    b = {"role": "operator", "sub": "op-b"}
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 12 * H)  # #415: the last shift already had it, so the key's
    fx.sync(app, NOW - 11 * H)  # action is its line, under Done by the last shift (one new in the shift is under New)
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)
    f = only(app, subject=EQ["alpha.ahu1"])
    bot = {"who": 'API key "Dispatch bot"', "email": None, "kind": "key", "role": "operator", "sub": "k1"}
    fx.act(app, f["id"], "ack", {}, bot, now=NOW - 3 * H)
    m = fm.morning(app, b, SITE["alpha"], now=NOW)
    assert [(x["who"], x["action"]) for x in m["marks"]["done_by_last_shift"]] == [('API key "Dispatch bot"', "acknowledged")]
    assert m["marks"]["done_by_last_shift"][0]["words"] == 'acknowledged 09:00 EST by API key "Dispatch bot"'


def test_a_hand_off_done_by_the_last_shift_and_in_a_shift_note_says_what_its_email_did(app):  # noqa: F811 - fixtures
    """#626: never "sent": "emailed" when the mail layer took it, else "link made"."""
    a = {"role": "operator", "sub": "op-a"}
    b = {"role": "operator", "sub": "op-b"}
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 12 * H)
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 12 * H)
    fx.sync(app, NOW - 11 * H)
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)
    f1, f2 = only(app, subject=EQ["alpha.ahu1"]), only(app, subject=EQ["alpha.ahu2"])
    me = fx.actor_of(app, a)
    with app.pool.connection() as conn:
        fx.event(conn, f1["id"], me, "sent", "new", "new", detail={"emailed": True}, now=NOW - 3 * H)
        fx.event(conn, f2["id"], me, "sent", "new", "new", detail={"emailed": False, "error": fx.NO_MAIL}, now=NOW - 3 * H)
    done = {x["ref"]: x for x in fm.morning(app, b, SITE["alpha"], now=NOW)["marks"]["done_by_last_shift"]}
    assert {r: (x["action"], x["words"].split(" ")[0]) for r, x in done.items()} == {
        f1["ref"]: ("emailed", "emailed"), f2["ref"]: ("link made", "link")}, done
    note = fm.add_note(app, a, SITE["alpha"], "handed over", now=NOW - 2 * H)
    assert sorted(d["action"] for d in note["done"]) == ["emailed", "link made"], note


def test_action_now_holds_safety_happening_now_and_the_rest_waits_in_the_list(app):  # noqa: F811 - fixtures
    from baler.single import site_settings

    site_settings.put(app, {"finding_rules": {"r-hc": {"class": "safety"}}}, "admin")
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    assert [x["equip_dis"] for x in m["action_now"]] == ["AHU-1"] and m["action_now"][0]["chip"] == "SAFETY"
    assert m["top"] == []


def test_since_last_shift_is_the_previous_operators_visit_and_lists_what_changed(app):  # noqa: F811 - fixtures
    a = {"role": "operator", "sub": "op-a"}
    b = {"role": "operator", "sub": "op-b"}
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)  # operator A's shift starts
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW - 4 * H)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "ack", {}, {**OPERATOR, "who": "op-a", "sub": "op-a"}, now=NOW - 3 * H)
    m = fm.morning(app, b, SITE["alpha"], now=NOW)
    assert m["since"]["why"] == "the last shift" and m["since"]["at"] == NOW - 10 * H
    assert [x["ref"] for x in m["marks"]["new"]] == ["F-1"]  # #415: one line, saying who acknowledged it
    assert m["marks"]["new"][0]["words"] == "new 07:00 EST · acknowledged 09:00 EST by op-a", m["marks"]["new"]
    assert m["marks"]["done_by_last_shift"] == []
    # nobody before: 24 hours
    m = fm.morning(app, a, SITE["zulu"], now=NOW)
    assert m["since"]["why"] == "24 hours"


def test_since_last_shift_names_each_finding_in_one_group_and_keeps_a_real_clear(app):  # noqa: F811 - fixtures
    """#386: first recorded in the period is New (its words say whether it is on now, and when it cleared);
    Cleared is for a finding the last shift already had. Never both."""
    a = {"role": "operator", "sub": "op-a"}
    b = {"role": "operator", "sub": "op-b"}
    known = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 30 * H)  # the last shift already had this one
    fx.sync(app, NOW - 29 * H)
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)  # operator A's shift starts
    fresh = alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 5 * H)  # appears in the shift ...
    fx.sync(app, NOW - 4 * H)
    with app.pool.connection() as conn:  # ... and both clear in it
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id IN (?, ?)", (NOW - 2 * H, known, fresh))
    fx.sync(app, NOW - 1 * H)
    old, new = only(app, subject=EQ["alpha.ahu1"]), only(app, subject=EQ["alpha.ahu2"])
    assert not old["occurring"] and not new["occurring"]
    marks = fm.morning(app, b, SITE["alpha"], now=NOW)["marks"]
    # #415: one line each, under the heading that matters most now: both cleared; the new one's line says so
    assert marks["new"] == [] and [x["id"] for x in marks["cleared"]] == [old["id"], new["id"]], marks
    row = marks["cleared"][1]
    assert row["state_word"] == f"Stopped {fx.local(NOW - 2 * H, new['tz'])}", row  # #472: when it ended
    assert row["words"] == "new 07:00 EST · cleared 10:00 EST", row
    # #415: the real clear (the alarm's), never the last sync that saw it on
    assert row["cleared_local"] == fx.local(NOW - 2 * H, new["tz"]) != new["last_seen_local"], row


def test_a_zone_off_setpoint_while_occupied_is_shown_with_the_unit_serving_it(app):  # noqa: F811 - fixtures
    from test_single_findings import _point, _rec, oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in [
        _rec("alpha.vav1", equip=True, vav=True, siteRef="@alpha", ahuRef="@alpha.ahu1", dis="VAV 2-14"),
        _point("alpha.vav1.zat", "alpha.vav1", "alpha", "°F", "zone", "air", "temp", "sensor", dis="VAV 2-14 ZAT"),
        _point("alpha.vav1.zatsp", "alpha.vav1", "alpha", "°F", "zone", "air", "temp", "sp", dis="VAV 2-14 ZAT SP")]],
        "site")
    write(app, "alpha.vav1.zat", NOW - 3 * H, NOW, value=lambda t: 75.4 if t > NOW - 50 * 60 else 70.5)
    write(app, "alpha.vav1.zatsp", NOW - 3 * H, NOW, value=lambda t: 70.0)
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    (z,) = m["zones"]
    assert (z["zone"], z["ahu_dis"], z["temp"], z["setpoint"], z["off_by"]) == ("VAV 2-14", "AHU-1", 75.4, 70.0, 5.4)
    assert z["occupancy"] == "occupancy not trended: taken as occupied" and "our thresholds" in z["rule"]
    # less than 30 minutes off: not yet (a minute later: the list is worked out once a minute)
    fm._ZONES.clear()
    write(app, "alpha.vav1.zat", NOW - 50 * 60, NOW, value=lambda t: 75.4 if t > NOW - 20 * 60 else 70.5)
    assert fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)["zones"] == []


def test_overrides_list_what_baler_holds_new_ones_first(app):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO point_write_levels (point_uri, level, value, who, written_at, expires_at) VALUES "
                     "(?, 8, '55.0', 'op@example.com', ?, NULL)", (uri("alpha.ahu1.datsp"), NOW - H))
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    (o,) = m["overrides"]
    assert (o["dis"], o["level"], o["value"], o["who"], o["new"]) == ("AHU-1 DAT SP", 8, 55.0, "op@example.com", True)
    assert fm.morning(app, ADMIN, SITE["zulu"], now=NOW, record=False)["overrides"] == []


def test_op8_a_note_one_operator_leaves_the_next_one_sees_and_a_viewer_reads_only(app, served):  # noqa: F811 - fixtures
    base, h = served
    app.accounts.create_user("op2@example.com", PW, "operator")
    h2 = {"Authorization": "Bearer " + requests.post(base + "/auth/login", json={
        "email": "op2@example.com", "password": PW}).json()["token"]}
    alpha, _z = _two_sites(app)
    requests.post(f"{base}/findings/{alpha['id']}/ack", headers=h["operator"], json={})
    r = requests.post(base + "/morning/notes", headers=h["operator"],
                      json={"site": SITE["alpha"], "text": "AHU-1 valve: Acme coming at 10"})
    assert r.status_code == 201 and [d["action"] for d in r.json()["done"]] == ["acknowledged"]
    m = requests.get(base + "/morning?site=" + SITE["alpha"], headers=h2).json()
    assert [(n["text"], n["who"]) for n in m["notes"]] == [("AHU-1 valve: Acme coming at 10", "operator@example.com")]
    assert m["can_act"] and m["since"]["who"] is None or m["since"]["who"] == "operator@example.com"
    nid = m["notes"][0]["id"]
    assert requests.post(f"{base}/morning/notes/{nid}/dismiss", headers=h["viewer"], json={}).status_code == 403
    assert requests.post(f"{base}/morning/notes/{nid}/dismiss", headers=h2, json={}).status_code == 200
    assert requests.get(base + "/morning?site=" + SITE["alpha"], headers=h2).json()["notes"] == []
    kept = requests.get(base + "/morning/notes?site=" + SITE["alpha"], headers=h["viewer"]).json()
    assert kept[0]["dismissed_by"] == "op2@example.com"  # it stays in the site's history
    v = requests.get(base + "/morning?site=" + SITE["alpha"], headers=h["viewer"]).json()
    assert not v["can_act"] and "operator or admin" in v["who_can_act"]
    assert requests.post(base + "/morning/notes", headers=h["viewer"],
                         json={"site": SITE["alpha"], "text": "x"}).status_code == 403


def test_a_site_limited_user_gets_their_own_sites_morning_only(app, served):  # noqa: F811 - fixtures
    base, h = served
    _two_sites(app)
    m = requests.get(base + "/morning", headers=h["operator"]).json()
    assert m["site"] == SITE["alpha"] and [s["dis"] for s in m["sites"]] == ["Alpha Campus"]
    assert "zulu" not in json.dumps(m).lower()
    for p in ("/morning?site=" + SITE["zulu"], "/morning/notes?site=" + SITE["zulu"]):
        assert requests.get(base + p, headers=h["operator"]).status_code == 404
    assert requests.post(base + "/morning/notes", headers=h["operator"],
                         json={"site": SITE["zulu"], "text": "x"}).status_code == 404


# ------------------------------------------------------------------ the findings log (§4.1, CX-9)

def _sheets(data: bytes) -> dict[str, str]:
    z = zipfile.ZipFile(io.BytesIO(data))
    wb = z.read("xl/workbook.xml").decode()
    names = re.findall(r'<sheet name="([^"]+)"', wb)
    return {n: z.read(f"xl/worksheets/sheet{i}.xml").decode() for i, n in enumerate(names, 1)} | {
        "_files": "\n".join(z.namelist()), "_all": "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist()
                                                              if n.endswith(".xml"))}


def _cells(sheet_xml: str) -> list[list[str]]:
    rows = []
    for row in re.findall(r"<row [^>]*>(.*?)</row>", sheet_xml):
        rows.append([re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<c [^>]*>(.*?)</c>", row)])
    return rows


def test_cx9_the_export_has_a_cover_the_core_columns_charts_and_a_not_judged_sheet(app, served):  # noqa: F811 - fixtures
    from baler.single import findings_export as fe

    base, h = served
    alpha, _z = _two_sites(app)
    fx.edit(app, alpha["id"], {"owner_name": "Acme Controls", "measure": {"description": "Re-clamp valve linkage",
            "annual_cost": 1200, "implementation_cost": 300}}, OPERATOR, now=NOW)
    r = requests.get(base + "/findings/export.xlsx?site=" + SITE["alpha"], headers=h["operator"])
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in r.headers["Content-Disposition"] and "Alpha-Campus" in r.headers["Content-Disposition"]
    assert "zulu" not in _sheets(r.content)["_all"].lower()
    op = {"role": "operator", "sub": app.accounts.get_user_by_email("operator@example.com")["id"]}
    data, name = fe.build(app, op, SITE["alpha"], "all", now=NOW)  # as of the fixture's own time
    assert name == "findings-Alpha Campus-2026-12-23.xlsx"
    s = _sheets(data)
    assert [k for k in s if not k.startswith("_")] == ["Cover", "Findings log", "Charts", "Not judged", "Evidence data",
                                                       "History"]
    cover = dict(row[:2] for row in _cells(s["Cover"])[1:])
    assert cover["Site"] == "Alpha Campus" and cover["Tariff"] == "no tariff" and cover["Exported by"] == "operator@example.com"
    assert cover["Time zone"].startswith("America/Toronto") and "enabled rules" in cover["Rule library version"]
    log = _cells(s["Findings log"])
    head = log[0]
    assert head == [n for n, _w in fe.COLUMNS]
    for core in ("Number", "Date raised", "Equipment (as in the BAS)", "Location", "Severity class", "Evidence window",
                 "Rule and version", "Assumptions, each with its source", "Data sufficiency", "Recommended correction",
                 "Annual cost savings", "Tariff used", "Simple payback (years)", "Responsible party", "Status",
                 "Due date", "Verification result", "Verification method", "Cost formula"):
        assert core in head, core
    (row,) = log[1:]
    got = dict(zip(head, row))
    assert got["Number"] == "F-1" and got["Equipment (as in the BAS)"] == "AHU-1"
    assert got["Location"] == "Alpha Campus, room Mech 2.14" and got["Responsible party"] == "Acme Controls"
    assert got["Simple payback (years)"] == "0.25" and got["Tariff used"] == "no tariff"
    assert "(EST)" in got["Evidence window"] or "EST" in got["Evidence window"]
    assert got["Data sufficiency"] == "judged" and got["Evidence checksum (SHA-256)"] == fx.snapshots(app, alpha["id"])[0]["checksum"]
    assert all(c != "" for c in row), [h for h, c in zip(head, row) if c == ""]
    assert "xl/media/image1.png" in s["_files"] and "Before: " in s["Charts"]
    nj = _cells(s["Not judged"])
    assert ["Alpha Campus", "AHU-2", "Not judged: no rule checks it"] == nj[1][:3]
    assert len(_cells(s["Evidence data"])) > 50 and "F-1" in s["History"]
    assert "zulu" not in s["_all"].lower()
    # all sites for an unlimited user; another site's for a limited one is missing
    every = _sheets(requests.get(base + "/findings/export.xlsx", headers=h["viewer"]).content)
    assert "Zulu" in every["Findings log"]
    assert requests.get(base + "/findings/export.xlsx?site=" + SITE["zulu"], headers=h["operator"]).status_code == 404
    assert "zulu" not in _sheets(requests.get(base + "/findings/export.xlsx", headers=h["operator"]).content)["_all"].lower()


def test_the_export_never_writes_a_formula(app):  # noqa: F811 - fixtures
    from baler.single import findings_export as fe

    sheet = fe.Sheet("x")
    sheet.row("=HYPERLINK(\"http://evil\")", "-5 °F offset", float("nan"), 3, "&" * 40000)
    xml = sheet.xml(False)
    # every text cell is an inline string (never evaluated), kept as typed; a number is a number
    assert "<f>" not in xml and 't="inlineStr"' in xml and "=HYPERLINK" in xml and ">-5 °F offset<" in xml
    assert "<v>3</v>" in xml and "nan" in xml.lower()
    from xml.dom import minidom

    minidom.parseString(xml)  # cut before escaping: still well-formed


def test_a_link_stops_when_the_finding_is_sent_again_or_closed_and_a_head_is_not_seen(app, served):  # noqa: F811
    base, h = served
    alpha, _z = _two_sites(app)
    first = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                          json={"name": "Ann A", "email": "ann@a.example"}).json()
    assert requests.head(base + first["path"]).status_code == 200 and fx.load(app, alpha["id"])["state"] == "assigned"
    second = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                           json={"name": "Bob B", "email": "bob@b.example"}).json()
    assert requests.get(base + first["path"]).status_code == 410 and requests.get(base + second["path"]).status_code == 200
    fx.act(app, alpha["id"], "wontfix", {"reason": "accepted by owner"}, OPERATOR)  # #406: duplicate names another
    assert requests.get(base + second["path"]).status_code == 410
    assert [x["revoked_by"] for x in fh.links(app, alpha["id"])] == ["operator@example.com", OPERATOR["who"]]


def test_a_new_finding_seen_twice_at_once_is_seen_once(app, monkeypatch):  # noqa: F811 - fixtures
    """Both requests read the finding as new before either writes: the interleaving is forced, not hoped for."""
    alpha, _z = _two_sites(app)
    token, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "x")
    from baler.single.app import make_server

    both_read = threading.Barrier(2, timeout=20)
    real = fh.by_token

    def read_then_wait(*a, **k):
        got = real(*a, **k)
        both_read.wait()  # neither request goes on to write until both have read the state
        return got

    monkeypatch.setattr(fh, "by_token", read_then_wait)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/f/{token}/ack"
    codes = []
    try:
        ts = [threading.Thread(target=lambda: codes.append(requests.post(url, timeout=30).status_code)) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    finally:
        srv.shutdown()
    assert codes == [200, 200] and not both_read.broken
    assert fx.load(app, alpha["id"])["state"] == "acknowledged"
    assert [e["action"] for e in fx.history(app, alpha["id"])].count("acknowledged") == 1


def test_the_export_of_a_site_named_outside_latin_1_downloads(app, served):  # noqa: F811 - fixtures
    base, h = served
    _two_sites(app)
    from baler.single import findings_export as fe

    real = fe.build
    fe_name = "findings-Łódź 東京-2026-12-23.xlsx"
    try:
        fe.build = lambda *a, **k: (real(*a, **k)[0], fe_name)
        r = requests.get(base + "/findings/export.xlsx?site=" + SITE["alpha"], headers=h["operator"])
    finally:
        fe.build = real
    cd = r.headers["Content-Disposition"]
    assert r.status_code == 200 and 'filename="findings---d-----2026-12-23.xlsx"' in cd and "filename*=UTF-8''findings-%C5%81" in cd
    assert zipfile.ZipFile(io.BytesIO(r.content)).testzip() is None


def test_an_api_key_reading_the_morning_view_never_moves_the_shift_boundary(app):  # noqa: F811 - fixtures
    """A service or monitor with an operator-role API key polls /morning between two people's visits. The next
    person's "since last shift" still starts at the previous PERSON's visit: no change in between is hidden."""
    a = {"role": "operator", "sub": "op-a"}
    b = {"role": "operator", "sub": "op-b"}
    key = {"role": "operator", "sub": "key-1", "kind": "api_key"}
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)  # operator A's shift starts
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    fx.sync(app, NOW - 4 * H)
    fm.morning(app, key, SITE["alpha"], now=NOW - 2 * H)  # a monitor reads the view
    m = fm.morning(app, b, SITE["alpha"], now=NOW)
    with app.pool.connection() as conn:
        whos = {r[0] for r in conn.execute("SELECT who FROM morning_visits")}
    assert whos == {"op-a", "op-b"}, whos  # the key left no visit
    assert m["since"]["at"] == NOW - 10 * H, m["since"]  # B's window starts at A's visit, not the key's read


def test_a_stored_open_fault_whose_rule_has_no_recorded_run_reads_not_judged_on_today(app):  # noqa: F811 - fixtures
    """#403 integration: one wording for a stored fault its rule can't judge now, whatever the cause (data
    stopped, or the rule failed, never ran or is stale): it starts "Not judged", is never on, and ranks with the
    not judged, as Today's ranking and census key on it."""
    _faults(app, [(r, p, NOW - (9 - k) * H, None) for k, (r, p) in enumerate(ON5[:2])] + [
        ("c-nr", "alpha.ahu1.hv", NOW - 3 * H, None)], NOW, {"c-nr": "comfort"})
    with app.pool.connection() as conn:  # this one rule never ran (its run history gone)
        conn.execute("DELETE FROM rule_runs WHERE key = 'c-nr'")
    fx.sync(app, NOW)
    from baler.scope import EVERYTHING

    [f] = [g for g in fx.listing(app, EVERYTHING, state="all", now=NOW) if g["rule_id"] == "c-nr"]
    j = f["judgeable"]
    assert f["occurring"] and not j["ok"] and not j.get("on"), j
    assert f["state_word"].startswith("Not judged") and "Rule c-nr" in f["state_word"], f["state_word"]
    assert fm.attention(f) == "not_judged"
    m = fm.morning(app, ADMIN, SITE["alpha"], now=NOW, record=False)
    row = next(x for x in m["top"] if x["id"] == f["id"])
    assert row["state_word"].startswith("Not judged"), row
    assert [x["state_word"] for x in m["top"]][:2] == ["Fault now"] * 2 and m["top"][2]["id"] == f["id"]
