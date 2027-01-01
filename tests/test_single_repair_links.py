"""#579: where a sent finding's link opens is an admin's setting (repair_links): on the building network only,
elsewhere after signing in, or elsewhere for whoever holds it. The app is asked as through a trusted proxy on this
machine: X-Forwarded-For says where the client is."""

from __future__ import annotations

import email
import email.policy
import html
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import (  # noqa: F401 - fixtures
    PW,
    app,
    served,
    write,
)
from test_single_findings_reading import (  # noqa: F401 - fixtures
    _no_mail_server,
    _two_sites,
    _wait,
    charted_lately,
    reporting_to_now,
    sink,
)

from baler.single import findings as fx
from baler.single import findings_handoff as fh
from baler.single import site_settings
from baler.single import throttle as th

PUBLIC = "https://baler.example.org"
INSIDE, OUTSIDE = {"X-Forwarded-For": "10.1.2.3"}, {"X-Forwarded-For": "8.8.8.8"}
# tables a request may write whoever makes it: sign-ins and refusals
AUDIT = {"auth_audit"}


@pytest.fixture(autouse=True)
def _behind_a_proxy(monkeypatch):
    monkeypatch.setenv("BALER_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("BALER_PUBLIC_URL", PUBLIC)


def _mode(base, h, mode):
    r = requests.patch(base + "/settings", headers=h["admin"], json={"repair_links": mode}, timeout=30)
    assert r.status_code == 200, r.text


def _send(base, h, fid, **headers):
    r = requests.post(f"{base}/findings/{fid}/send", headers={**h["operator"], **headers}, timeout=60,
                      json={"name": "Tom Tech", "email": "tom@acme.example"})
    assert r.status_code == 200, r.text
    return r.json()


def _get(url, where, **kw):
    return requests.get(url, headers=where, timeout=60, allow_redirects=False, **kw)


def _post(url, where, **kw):
    return requests.post(url, headers=where, timeout=60, allow_redirects=False, **kw)


def _dump(app) -> dict:  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {n: [tuple(r) for r in conn.execute('SELECT * FROM "' + n + '"')] for n in names if n not in AUDIT}


def _answer(r):
    return r.status_code, r.text, {k: v for k, v in r.headers.items() if k != "Date"}


# what each choice answers off the network: (status, whether the finding is shown, where it leads)
@pytest.mark.parametrize("mode, status, shown", [("network", 410, False), ("sign_in", 303, False), ("link", 200, True)])
def test_each_choice_on_and_off_the_network(app, served, mode, status, shown):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    if mode != "network":  # the default
        _mode(base, h, mode)
    link = base + _send(base, h, alpha["id"])["path"]
    r = _get(link, INSIDE)
    assert r.status_code == 200 and "AHU-1" in r.text  # on the network: the page, whatever the choice
    r = _get(link, OUTSIDE)
    assert (r.status_code, "AHU-1" in r.text) == (status, shown), r.text
    assert r.headers.get("Location") == (f"/ui/#findings/{alpha['id']}" if mode == "sign_in" else None)
    for what in ("ack", "fixed"):
        r = _post(f"{link}/{what}", OUTSIDE, data={"done": "re-clamped it"})
        assert r.status_code == status, (what, r.text)
    assert fx.load(app, alpha["id"])["state"] == ("fixed" if mode == "link" else "assigned")
    assert _post(link + "/fixed", INSIDE, data={"done": "re-clamped it"}).status_code == (409 if mode == "link" else 200)


def test_the_choice_is_an_admins_and_who_changed_it_and_when_is_kept(app, served):  # noqa: F811 - fixtures
    base, h = served
    assert site_settings.get(app, "repair_links") == "network"
    for role in ("operator", "viewer"):
        assert requests.patch(base + "/settings", headers=h[role], json={"repair_links": "link"}, timeout=30).status_code == 403
    for bad in ("everyone", True, None, ["link"]):
        r = requests.patch(base + "/settings", headers=h["admin"], json={"repair_links": bad}, timeout=30)
        assert r.status_code == 400 and "repair_links is network, sign_in or link" in r.text, r.text
    assert site_settings.get(app, "repair_links") == "network"
    _mode(base, h, "link")
    got = site_settings.audit(app)[0]
    assert (got["key"], got["before"], got["after"], got["who"]) == ("repair_links", None, "link", "admin@example.com")
    assert got["ts"] > 0


def test_a_choice_that_is_not_one_of_the_three_opens_nothing(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    with app.pool.connection() as conn:
        site_settings.ensure(conn)
        conn.execute("INSERT INTO site_settings (k, v, who, at) VALUES ('repair_links', ?, 'x', 0)", (json.dumps("open"),))
    assert _get(link, OUTSIDE).status_code == 410


def test_signing_in_shows_the_finding_only_to_someone_who_reaches_its_site(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, zulu = _two_sites(app)
    _mode(base, h, "sign_in")
    for f, status in ((alpha, 200), (zulu, 404)):  # the operator is limited to alpha
        token, _l = fh.issue(app, f["id"], "Tom Tech", None, "admin@example.com")
        # nothing in the request chooses where it leads
        r = _get(f"{base}/f/{token}?next=https://evil.example/&return=//evil.example", {**OUTSIDE, "Host": "evil.example"})
        assert r.status_code == 303 and r.headers["Location"] == f"/ui/#findings/{f['id']}" and not r.text
        assert "evil" not in str(r.headers)
        fid = r.headers["Location"].rsplit("/", 1)[1]
        assert requests.get(f"{base}/findings/{fid}", headers=OUTSIDE, timeout=30).status_code == 401
        assert requests.get(f"{base}/findings/{fid}", headers={**OUTSIDE, **h["operator"]}, timeout=30).status_code == status


@pytest.mark.parametrize("mode", ["network", "sign_in", "link"])
def test_every_refusal_is_the_same(app, served, monkeypatch, mode):  # noqa: F811 - fixtures
    base, h = served
    alpha, zulu = _two_sites(app)
    if mode != "network":
        _mode(base, h, mode)
    live, expired, withdrawn = (fh.issue(app, i, "Tom Tech", None, "admin@example.com") for i in (alpha["id"], alpha["id"], zulu["id"]))
    with app.pool.connection() as conn:
        conn.execute("UPDATE finding_links SET expires_at = 1 WHERE id = ?", (expired[1]["id"],))
        conn.execute("UPDATE finding_links SET revoked_at = 1 WHERE id = ?", (withdrawn[1]["id"],))
    tokens = {"unknown": "A" * 43, "short": "x", "expired": expired[0], "withdrawn": withdrawn[0]}
    compared = []
    real = fh.hmac.compare_digest
    monkeypatch.setattr(fh.hmac, "compare_digest", lambda a, b: compared.append(a) or real(a, b))
    looked = []
    find = fh.by_token
    monkeypatch.setattr(fh, "by_token", lambda *a, **k: looked.append(1) or find(*a, **k))
    want = None
    for where in (INSIDE, OUTSIDE):
        off = where is OUTSIDE and mode == "network"
        for name, token in {**tokens, **({"switched off": live[0]} if off else {})}.items():
            compared.clear()
            looked.clear()
            for r in (_get(f"{base}/f/{token}", where), _post(f"{base}/f/{token}/ack", where),
                      _post(f"{base}/f/{token}/fixed", where, data={"done": "x"})):
                want = want or _answer(r)
                assert _answer(r) == want and r.status_code == 410, (name, where, r.text)
            # the same work for each, and none of it once links are switched off
            assert (len(looked), len(compared)) == ((0, 0) if off else (3, 3)), (name, where)


@pytest.mark.parametrize("mode", ["network", "sign_in", "link"])
def test_opening_a_link_changes_nothing_and_a_button_acknowledges(app, served, mode):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    if mode != "network":
        _mode(base, h, mode)
    token, link = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    url = f"{base}/f/{token}"
    _get(url, INSIDE)  # whatever the first read of a finding caches
    before = _dump(app)
    for where in (INSIDE, OUTSIDE):
        page = _get(url, where)
        requests.head(url, headers=where, timeout=30)
        _get(url + "/ack", where)
        _get(url + "/fixed", where)
    after = _dump(app)
    assert [t for t in before if before[t] != after[t]] == []
    assert fx.load(app, alpha["id"])["state"] == "new"
    page = _get(url, INSIDE).text
    assert f'<form method="post" action="/f/{token}/ack"' in page and "I've seen this" in page
    r = _post(url + "/ack", INSIDE)
    assert r.status_code == 200 and "recorded as seen" in r.text and "/ack" not in r.text
    assert fx.load(app, alpha["id"])["state"] == "acknowledged"
    ev = fx.history(app, alpha["id"])[-1]
    assert (ev["action"], ev["who"], ev["who_kind"]) == ("acknowledged", "Tom Tech", "link")
    assert _post(url + "/ack", INSIDE).status_code == 200  # again: said once
    assert [e["action"] for e in fx.history(app, alpha["id"])].count("acknowledged") == 1
    assert fh.links(app, alpha["id"], link["id"])[0]["last_used_at"]


def test_the_emailed_address_is_the_configured_one_never_the_requests(app, served, sink):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    out = _send(base, h, alpha["id"], Host="evil.example", **{"X-Forwarded-Host": "evil.example"})
    assert out["url"] == PUBLIC + out["path"] and out["link_error"] is None
    _wait(sink)
    text = email.message_from_string(sink[0], policy=email.policy.default).get_body(("plain",)).get_content()
    assert out["url"] in text and "evil" not in sink[0] + json.dumps(out)


@pytest.mark.parametrize("url, want", [
    ("https://baler.example.org", "https://baler.example.org"), ("https://baler.example.org:8443/", "https://baler.example.org:8443"),
    ("", None), ("http://baler.example.org", None), ("https://me@baler.example.org", None), ("https://me:pw@baler.example.org", None),
    ("https://baler.example.org?x=1", None), ("https://baler.example.org/?", None), ("https://baler.example.org#a", None),
    ("https://baler.example.org/x", None), ("https://", None), ("baler.example.org", None), ("https://[::1", None),
    ("javascript:alert(1)", None), ("https://a b", None),
    ("https://baler.example.org:99999", None), ("https://baler.example.org:0", None), ("https://-", None),
    ("https://-baler.example.org", None), ("https://baler..example.org", None), ("https://baler-.example.org", None),
    ("https://10.0.0.5:8443", "https://10.0.0.5:8443"), ("https://[::1]:8443", "https://[::1]:8443")])
def test_what_counts_as_a_public_address(monkeypatch, url, want):
    monkeypatch.setenv("BALER_PUBLIC_URL", url)
    assert fh.public_address() == want


def test_with_no_public_address_the_admin_is_told_and_no_link_is_emailed(app, served, sink, monkeypatch):  # noqa: F811
    base, h = served
    alpha, _z = _two_sites(app)
    _mode(base, h, "link")
    monkeypatch.setenv("BALER_PUBLIC_URL", "http://10.0.0.5:8080")  # not https
    out = _send(base, h, alpha["id"], Host="evil.example")
    assert out["url"] is None and out["link_error"] == fh.NO_ADDRESS and "BALER_PUBLIC_URL" in fh.NO_ADDRESS
    _wait(sink)
    assert "/f/" not in sink[0] and "evil" not in sink[0] and "10.0.0.5" not in sink[0]
    assert _get(base + out["path"], INSIDE).status_code == 200  # the link itself is made, for the sender to pass on
    for mode in ("sign_in", "link"):
        monkeypatch.delenv("BALER_PUBLIC_URL", raising=False)
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM site_settings WHERE k = 'repair_links'")
        r = requests.patch(base + "/settings", headers=h["admin"], json={"repair_links": mode}, timeout=30)
        assert r.status_code == 400 and "BALER_PUBLIC_URL" in r.json()["error"], r.text
        assert site_settings.get(app, "repair_links") == "network"
    row = next(s for s in requests.get(base + "/settings", headers=h["admin"], timeout=30).json() if s["key"] == "repair_links")
    assert row["note"] == fh.NO_ADDRESS


def test_the_email_says_where_the_link_opens(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    said = {}
    for mode in ("network", "sign_in", "link"):
        _mode(base, h, mode)
        said[mode] = next(x for x in _send(base, h, alpha["id"])["text"].splitlines() if "/f/" in x)
    assert "on the building network only" in said["network"]
    assert "asks you to sign in to Baler" in said["sign_in"] and "only" not in said["sign_in"]
    assert "network" not in said["link"] and "sign in" not in said["link"]


def test_the_page_names_no_site_person_or_other_finding(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    reporting_to_now(app)
    _mode(base, h, "link")
    link = base + _send(base, h, alpha["id"])["path"]
    seen = [_get(link, OUTSIDE), _post(link + "/ack", OUTSIDE), _post(link + "/fixed", OUTSIDE, data={"done": "x"}), _get(link, OUTSIDE)]
    for r in seen:
        assert r.status_code == 200 and "AHU-1" in r.text and "room Mech 2.14" in r.text
        for never in ("Alpha", "Campus", "Zulu", "AHU-2", "Tom", "acme", "operator", "example.com", "cost", "r-hc", "<script"):
            assert never not in r.text, never
        # the link's own token is random and may itself read like a finding's number
        assert set(re.findall(r"F-\d+", r.text.replace(link.rsplit("/", 1)[-1], ""))) == {f"F-{alpha['number']}"}


@pytest.mark.parametrize("trusted, headers, on", [
    ("", {}, True),                                                      # straight from this machine
    ("", {"X-Forwarded-For": "10.1.2.3"}, False),                        # no proxy trusted: the header is anyone's
    ("", {"Forwarded": "for=10.1.2.3"}, False),
    ("172.16.0.9", {"X-Forwarded-For": "10.1.2.3"}, False),              # another is trusted: this peer isn't it
    ("172.16.0.9", {"Forwarded": "for=10.1.2.3"}, False),
    ("172.16.0.9", {"X-Forwarded-For": ""}, False),
    ("127.0.0.1", {"X-Forwarded-For": "10.1.2.3"}, True),
    ("127.0.0.1", {"X-Forwarded-For": "8.8.8.8"}, False),
    ("127.0.0.1", {"X-Forwarded-For": "10.1.2.3, 8.8.8.8"}, False),      # what the client sent, then what the proxy saw
    ("127.0.0.1", {"X-Forwarded-For": "10.1.2.3, 8.8.8.8, 127.0.0.1"}, False),
    ("127.0.0.1", {"X-Forwarded-For": "nonsense"}, False),
    ("127.0.0.1", {}, False),                                            # the proxy doesn't say who asked
    ("127.0.0.1", {"Forwarded": "for=10.1.2.3"}, False)])
def test_a_forwarded_address_is_believed_from_a_trusted_proxy_only(app, served, monkeypatch, trusted, headers, on):  # noqa: F811
    base, _h = served
    alpha, _z = _two_sites(app)
    token, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    monkeypatch.setenv("BALER_TRUSTED_PROXIES", trusted)
    assert _get(f"{base}/f/{token}", headers).status_code == (200 if on else 410)


def test_links_are_rate_limited_by_address_and_by_what_they_begin_with(app, served, monkeypatch):  # noqa: F811
    base, h = served
    del app.accounts.throttle.wait_why  # the fixture's: never held
    now = [1000.0]
    app.accounts.throttle._now = lambda: now[0]
    alpha, zulu = _two_sites(app)
    good, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    other, _l = fh.issue(app, zulu["id"], "Ann", None, "admin@example.com")
    _mode(base, h, "link")
    # an address that tries links that don't work
    for n in range(th.LINK_FREE):
        assert _get(f"{base}/f/{n:043d}", OUTSIDE).status_code == 410
    held = _get(f"{base}/f/{'B' * 43}", OUTSIDE)
    assert held.status_code == 429 and int(held.headers["Retry-After"]) == 2
    assert _answer(_get(f"{base}/f/{good}", OUTSIDE)) == _answer(held)  # a good one from there learns nothing either
    assert _get(f"{base}/f/{good}", INSIDE).status_code == 200  # another address isn't held
    # one link, from many addresses: held whatever the address; another link isn't
    for n in range(th.LINK_USES):
        r = _get(f"{base}/f/{good}", {"X-Forwarded-For": f"9.9.{n}.1"})
    assert r.status_code == 429
    assert _post(f"{base}/f/{good}/fixed", {"X-Forwarded-For": "9.8.7.6"}, data={"done": "x"}).status_code == 429
    assert _get(f"{base}/f/{good[:8]}{'C' * 35}", {"X-Forwarded-For": "9.8.7.6"}).status_code == 429
    assert _get(f"{base}/f/{other}", {"X-Forwarded-For": "9.8.7.6"}).status_code == 200
    now[0] += th.FORGET + 1
    assert _get(f"{base}/f/{good}", OUTSIDE).status_code == 200
    # the audit says who was refused, never the link
    with app.pool.connection() as conn:
        rows = [tuple(r) for r in conn.execute("SELECT event, ip, detail FROM auth_audit WHERE event = 'link refused'")]
    assert [r[1] for r in rows] == ["8.8.8.8"] and good[:8] not in str(rows)


@pytest.mark.parametrize("state", ["assigned", "fixed", "cleared"])
def test_a_failing_rule_says_nothing_of_itself_outside(app, served, state):  # noqa: F811 - fixtures
    """A rule's error can name another site's points: the page and the email say since when, never why."""
    base, h = served
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET description = 'Heating and cooling run together' WHERE id = 'r-hc'")
    alpha, _z = _two_sites(app)
    _mode(base, h, "link")
    path = _send(base, h, alpha["id"])["path"]
    if state == "fixed":
        assert _post(base + path + "/fixed", OUTSIDE, data={"done": "x"}).status_code == 200
    with app.pool.connection() as conn:
        conn.execute("UPDATE rule_runs SET error = ? WHERE key = 'r-hc'", ("KeyError: '@zulu.ahu1.oat'",))
        if state == "cleared":
            conn.execute("UPDATE alarms SET cleared_at = opened_at + 60")
            conn.execute("UPDATE findings SET occurring = 0")
    f = fx.public(app, fx.load(app, alpha["id"]), None)
    assert "zulu.ahu1.oat" in f["judgeable"]["words"] and "Error" in f["judgeable"]["words"]  # signed in: why
    page = _get(base + path, OUTSIDE)
    assert page.status_code == 200
    mail = fh.text(app, fx.load(app, alpha["id"]), PUBLIC + path, "operator@example.com", None)
    for said in (page.text, mail, fh._html_email(app, f, mail, None)):
        assert "not judged" in said.lower(), said
        for never in ("zulu", "Error", "failed", "AHU heating and cooling at once"):
            assert never not in said, (never, said)


def test_a_fault_still_on_after_the_fix_says_nothing_of_why_it_is_not_judged():
    j = {"ok": False, "on": True, "since_local": None, "words": "not judged: R: failed: KeyError: '@zulu.x'",
         "persists": "Marked fixed 2026-12-23 07:00 EST; fault still showing on AHU-1 valve, not yet cleared (not judged: R: failed: KeyError: '@zulu.x')"}
    assert fh._now_words({"judgeable": j}) == ("Marked fixed 2026-12-23 07:00 EST; fault still showing on AHU-1 valve, "
                                               "not yet cleared (not judged right now)")


def test_the_setting_the_send_box_and_the_sign_in_in_a_browser(app, served):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_repair_links.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    alpha, _z = _two_sites(app)
    token, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_repair_links.js"
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=240, check=False,
                       env={**os.environ, "BASE": base, "PASS": PW, "FID": str(alpha["id"]), "TOKEN": token,
                            "SHOTS": os.environ.get("BALER_UI_SHOTS", "")})
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 7, r.stdout


# ------------------------------------------------------------------ #531: answers other than "fixed"

def _claims(base, h, fid):
    r = requests.get(f"{base}/findings/{fid}", headers=h["operator"], timeout=60)
    assert r.status_code == 200, r.text
    return r.json()["link_claims"]


def test_the_link_answers_by_design_and_someone_at_the_site_confirms_it(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    page = _get(link, INSIDE).text
    assert f'action="/f/{link.rsplit("/", 1)[1]}/claim"' in page
    for words in ("Not a fault", "By design / required operation", "Bad sensor or data"):
        assert words in page, words
    # a note is needed, and an answer that is one of the three
    assert _post(link + "/claim", INSIDE, data={"answer": "by_design"}).status_code == 400
    r = _post(link + "/claim", INSIDE, data={"answer": "gone home", "note": "x"})
    assert r.status_code == 400 and "Choose one answer" in r.text
    assert [e["action"] for e in fx.history(app, alpha["id"])].count("proposed") == 0
    r = _post(link + "/claim", INSIDE, data={"answer": "by_design", "note": "Freeze protection runs it on purpose"})
    said = html.unescape(r.text)
    assert r.status_code == 200 and "awaits the site's confirmation" in said
    assert "You answered: by design / required operation." in said and "/claim\"" not in said
    assert "Report it fixed" in said  # a fixed report can still replace it
    assert fx.load(app, alpha["id"])["state"] == "assigned"  # never closed by the answer alone
    ev = fx.history(app, alpha["id"])[-1]
    assert (ev["action"], ev["who"], ev["who_kind"], ev["note"]) == ("proposed", "Tom Tech", "link",
                                                                     "Freeze protection runs it on purpose")
    assert ev["says"] == [["Answer", "by design / required operation"]]
    # one at a time
    assert _post(link + "/claim", INSIDE, data={"answer": "not_fault", "note": "x"}).status_code == 409
    assert "Awaiting the site's confirmation" in _get(link, INSIDE).text
    got = _claims(base, h, alpha["id"])
    assert [(c["by"], c["words"], c["reason"], c["note"]) for c in got] == [
        ("Tom Tech", "by design / required operation", "required operation or by design",
         "Freeze protection runs it on purpose")]
    url = f"{base}/findings/{alpha['id']}/claims/{got[0]['link']}/confirm"
    assert requests.post(url, headers=h["viewer"], json={}, timeout=30).status_code == 403
    r = requests.post(url, headers=h["operator"], json={}, timeout=60)
    assert r.status_code == 200, r.text
    f = fx.load(app, alpha["id"])
    assert (f["state"], f["wontfix_reason"]) == ("wontfix", "required operation or by design")
    ev = [e for e in fx.history(app, alpha["id"]) if e["action"] == "won't fix"][-1]
    assert ev["who"] == "operator@example.com" and "Tom Tech" in ev["note"] and "Freeze protection" in ev["note"]
    assert _claims(base, h, alpha["id"]) == []
    assert _get(link, INSIDE).status_code == 410  # closed: its links stop with it
    assert requests.post(url, headers=h["operator"], json={}, timeout=30).status_code == 409


def test_a_confirmed_answer_keeps_a_note_at_the_length_limit_whole(app):  # noqa: F811 - fixtures
    """#636: the won't-fix line written on Confirm holds the technician's note to its last character."""
    alpha, _z = _two_sites(app)
    token, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    link, _f = fh.by_token(app, token)
    note = "x" * (fh.SAID_MAX - 3) + "END"
    fh.claim(app, link, {"answer": "by_design", "note": note})
    fh.decide(app, alpha["id"], link["id"], "confirm", {}, fx.actor_of(app, {"role": "admin", "sub": "admin@example.com"}))
    ev = [e for e in fx.history(app, alpha["id"]) if e["action"] == "won't fix"][-1]
    assert ev["note"].endswith(note) and ev["note"].startswith("confirmed Tom Tech's answer"), ev["note"][:80]


def test_reporting_it_fixed_twice_says_so_plainly(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    assert _post(link + "/fixed", INSIDE, data={"done": "Re-clamped the actuator"}).status_code == 200
    r = _post(link + "/fixed", INSIDE, data={"done": "Re-clamped it again"})
    said = html.unescape(r.text)
    assert r.status_code == 409 and "Not recorded: it is already reported fixed and awaits verification" in said, said[-800:]
    assert "awaiting verification finding" not in said


def test_only_the_link_that_reported_it_fixed_adds_later_notes(app, served):  # noqa: F811 - fixtures
    """#636: another link on the same finding has reported nothing, so takes no later note."""
    base, _h = served
    alpha, _z = _two_sites(app)
    mine, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    theirs, _l = fh.issue(app, alpha["id"], "Ann Other", None, "admin@example.com")
    assert _post(f"{base}/f/{mine}/fixed", INSIDE, data={"done": "Re-clamped the actuator"}).status_code == 200
    r = _post(f"{base}/f/{theirs}/note", INSIDE, data={"note": "not mine to say"})
    assert r.status_code == 409 and "once you have reported it fixed" in html.unescape(r.text)
    assert 'id="notes"' not in _get(f"{base}/f/{theirs}", INSIDE).text
    assert _post(f"{base}/f/{mine}/note", INSIDE, data={"note": "also tightened it"}).status_code == 200
    assert [e["who"] for e in fx.history(app, alpha["id"]) if e["action"] == "note added"] == ["Tom Tech"]


def test_a_rejected_answer_goes_back_to_the_link_with_its_note_and_a_fixed_report_replaces_one(app, served):  # noqa: F811
    base, h = served
    alpha, zulu = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    assert _post(link + "/claim", INSIDE, data={"answer": "bad_data", "note": "The <b>sensor</b> reads 0"}).status_code == 200
    lid = _claims(base, h, alpha["id"])[0]["link"]
    url = f"{base}/findings/{alpha['id']}/claims/{lid}/reject"
    r = requests.post(url, headers=h["operator"], json={}, timeout=30)
    assert r.status_code == 400 and "Why (a note for them) is required" in r.text
    r = requests.post(url, headers=h["operator"], json={"note": "Checked it last week: it reads right"}, timeout=60)
    assert r.status_code == 200 and r.json()["state"] == "assigned" and _claims(base, h, alpha["id"]) == []
    ev = fx.history(app, alpha["id"])[-1]
    assert (ev["action"], ev["who"], ev["note"]) == ("proposal rejected", "operator@example.com",
                                                     "Checked it last week: it reads right")
    page = _get(link, INSIDE).text
    assert "The site did not agree that it is bad sensor or data:</b> Checked it last week: it reads right" in page
    assert "operator@example.com" not in page and "/claim\"" in page  # who rejected it isn't said; asked again
    assert "<b>sensor</b>" not in page
    # answered again, then reported fixed: the fix replaces the answer
    assert _post(link + "/claim", INSIDE, data={"answer": "not_fault", "note": "Again"}).status_code == 200
    assert _post(link + "/fixed", INSIDE, data={"done": "Re-clamped it"}).status_code == 200
    assert fx.load(app, alpha["id"])["state"] == "fixed"
    with app.pool.connection() as conn:
        assert conn.execute("SELECT claim FROM finding_links WHERE id = ?", (lid,)).fetchone()[0] is None
    assert requests.post(f"{base}/findings/{alpha['id']}/claims/{lid}/confirm", headers=h["operator"], json={},
                         timeout=30).status_code == 409
    # another site's answer: the operator limited to alpha never reaches it
    ztoken, zl = fh.issue(app, zulu["id"], "Ann", None, "admin@example.com")
    assert _post(f"{base}/f/{ztoken}/claim", INSIDE, data={"answer": "not_fault", "note": "x"}).status_code == 200
    r = requests.post(f"{base}/findings/{zulu['id']}/claims/{zl['id']}/confirm", headers=h["operator"], json={}, timeout=30)
    assert r.status_code == 404 and fx.load(app, zulu["id"])["state"] == "new"


def test_what_a_link_sends_is_capped_in_length_and_count(app, served, monkeypatch):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    r = _post(link + "/claim", INSIDE, data={"answer": "not_fault", "note": "x" * (fh.SAID_MAX + 1)})
    assert r.status_code == 400 and f"at most {fh.SAID_MAX} characters" in r.text
    for answer in (["by_design"], {"a": 1}, 7, None):  # an answer that is no text is refused in words, never an error
        r = _post(link + "/claim", INSIDE, json={"answer": answer, "note": "x"})
        assert r.status_code == 400 and "Choose one answer" in r.text, (answer, r.status_code)
    monkeypatch.setattr(fh, "CLAIMS_PER_LINK", 1)
    assert _post(link + "/claim", INSIDE, data={"answer": "not_fault", "note": "x"}).status_code == 200
    lid = _claims(base, h, alpha["id"])[0]["link"]
    assert requests.post(f"{base}/findings/{alpha['id']}/claims/{lid}/reject", headers=h["operator"],
                         json={"note": "no"}, timeout=30).status_code == 200
    r = _post(link + "/claim", INSIDE, data={"answer": "not_fault", "note": "x"})
    assert r.status_code == 409 and "ask whoever sent it" in r.text


def test_an_answer_from_the_link_rejected_then_confirmed_in_a_browser(app, served):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_repair_answers.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    alpha, _z = _two_sites(app)
    token, _l = fh.issue(app, alpha["id"], "Tom Tech", None, "admin@example.com")
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_repair_answers.js"
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=240, check=False,
                       env={**os.environ, "BASE": base, "PASS": PW, "FID": str(alpha["id"]), "TOKEN": token,
                            "SHOTS": os.environ.get("BALER_UI_SHOTS", "")})
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 4, r.stdout
    assert (fx.load(app, alpha["id"])["state"], fx.load(app, alpha["id"])["wontfix_reason"]) == (
        "wontfix", "required operation or by design")


# ------------------------------------------------------------------ #566: readings, later notes, what to bring

def test_the_link_shows_the_charted_points_readings_now_and_no_other_point(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    now = time.time()  # the readings' age is the server's clock against this
    write(app, "alpha.ahu1.dat", now - 240, now - 239, value=lambda t: 61.456)
    write(app, "alpha.ahu1.datsp", now - 2 * 3600, now - 2 * 3600 + 1)  # stale
    charted_lately(app)  # the page charts the week up to now: the flagged point has a reading in it
    for p in ("alpha.ahu2.dat", "zulu.ahu1.dat"):  # fresh, but not this finding's
        write(app, p, now - 60, now - 59, value=lambda t: 77.0)
    link = base + _send(base, h, alpha["id"])["path"]
    page = html.unescape(_get(link, INSIDE).text)
    said = re.search(r'<div class="card" id="readings"><b>Readings now</b><ul>(.*?)</ul></div>', page)
    assert said, page[-3000:]
    rows = re.findall(r"<li>(.*?)</li>", said.group(1))
    names = sorted(r.split(": ", 1)[0] for r in rows)
    assert names == ["AHU-1 DAT", "AHU-1 DAT SP", "AHU-1 cooling valve", "AHU-1 heating valve"], rows
    assert any(re.fullmatch(r"AHU-1 DAT: 61\.46 °F, \d+ min ago \(\d{4}-\d\d-\d\d \d\d:\d\d E[SD]T\)", r) for r in rows), rows
    assert "AHU-1 DAT SP: no reading in the last hour" in rows
    assert "77" not in said.group(1) and "AHU-2" not in page and "Zulu" not in page


def test_a_reading_dated_in_the_future_is_said_to_be_ahead_never_just_now(app, monkeypatch):  # noqa: F811 - fixtures
    """#636: a reading stamped ahead of the server's clock is said so, never "just now"."""
    import datetime

    from baler.single import history

    alpha, _z = _two_sites(app)
    now = time.time()
    at = {"p/ahead": now + 2 * 3600, "p/fresh": now - 30}
    monkeypatch.setattr(history, "read_latest_many", lambda conn, uris: {
        u: (datetime.datetime.fromtimestamp(at[u], datetime.timezone.utc), 61.0) for u in uris})
    snap = {"series": [{"point": "p/ahead", "dis": "Ahead", "unit": "°F"}, {"point": "p/fresh", "dis": "Fresh", "unit": "°F"}]}
    got = dict(fh._readings(app, alpha, snap, "America/Toronto", now))
    assert got["Ahead"].startswith("61 °F, dated ahead of this server's clock (") and "just now" not in got["Ahead"], got
    assert got["Fresh"].startswith("61 °F, just now ("), got


def test_a_note_is_added_after_reporting_until_it_closes_capped_and_text_only(app, served, monkeypatch):  # noqa: F811
    base, h = served
    alpha, zulu = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    assert 'id="notes"' not in _get(link, INSIDE).text  # nothing reported yet
    r = _post(link + "/note", INSIDE, data={"note": "early"})
    assert r.status_code == 409 and "once you have reported it" in html.unescape(r.text)
    assert _post(link + "/fixed", INSIDE, data={"done": "Re-clamped the actuator"}).status_code == 200
    assert _post(link + "/note", INSIDE, data={"note": "x" * (fh.SAID_MAX + 1)}).status_code == 400
    assert _post(link + "/note", INSIDE, data={"note": "  "}).status_code == 400
    r = _post(link + "/note", INSIDE, data={"note": "Also tightened the <b>linkage</b>"})
    assert r.status_code == 200 and "Also tightened the &lt;b&gt;linkage&lt;/b&gt;" in r.text and "<b>linkage" not in r.text
    ev = fx.history(app, alpha["id"])[-1]
    assert (ev["action"], ev["who"], ev["who_kind"], ev["note"]) == ("note added", "Tom Tech", "link",
                                                                     "Also tightened the <b>linkage</b>")
    assert fx.load(app, alpha["id"])["state"] == "fixed"  # a note changes nothing else
    monkeypatch.setattr(fh, "NOTES_PER_LINK", 2)
    assert _post(link + "/note", INSIDE, data={"note": "second"}).status_code == 200
    r = _post(link + "/note", INSIDE, data={"note": "third"})
    assert r.status_code == 409 and "has added 2 notes" in r.text and 'action="/f/' + link.rsplit("/", 1)[1] + '/note"' not in r.text
    assert [e["action"] for e in fx.history(app, alpha["id"])].count("note added") == 2
    # after an answer other than "fixed" too
    t2, _l = fh.issue(app, zulu["id"], "Ann", None, "admin@example.com")
    assert _post(f"{base}/f/{t2}/claim", INSIDE, data={"answer": "bad_data", "note": "reads 0"}).status_code == 200
    assert _post(f"{base}/f/{t2}/note", INSIDE, data={"note": "swapped it"}).status_code == 200


def test_what_to_bring_shows_only_where_the_rule_records_it(app, served, monkeypatch):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    link = base + _send(base, h, alpha["id"])["path"]
    assert "What to bring" not in _get(link, INSIDE).text  # the fixture's rule records nothing
    key = fx.snapshots(app, alpha["id"], with_series=False)[0]["rule"]["pack_rule"]
    monkeypatch.setitem(fx.BRING, key, "A 10 mm spanner & <a torque driver>")
    page = _get(link, INSIDE).text
    assert '<div class="card" id="bring"><b>What to bring:</b> A 10 mm spanner &amp; &lt;a torque driver&gt;</div>' in page
