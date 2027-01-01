"""What a finding records about the steps people take on it, and what its dialogs say.

#484: Assign says an email or a phone number is needed before anything is sent; a refused entry keeps the dialog open
with everything typed, and every refusal is in the form's labels, never the API's field names (owner_email). The same
for Send, Report fixed, Snooze, Won't fix and Reopen.

#483: a repair's two texts, what was found and what was done, show on the finding and in its history, each labelled,
whether reported from the finding's dialog or the repair page; typed markup is printed as text.

#482: the reason picked for Won't fix shows on the finding, in its history, in the Closed list (which filters by it)
and in both exports; one closed without a stored reason says "reason not recorded".

#406: "duplicate" names the finding it duplicates (the same site), and that one says it has a duplicate; "needs
vendor" and "controller offline" are reasons; closing never changes what the header says about the fault.

#479: a hand-off says "emailed" only when the mail layer accepted the message; otherwise "link made, not emailed",
with the mail layer's reason for a failed delivery; one stored before says "delivery not recorded". The link and its
text are shown again from the finding to whoever could send it (an operator of its site), until withdrawn; they are
held in the server's memory only, so the token is still never at rest (H3).

Each test names what it holds; each fails on an assertion before its fix."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    _everything,
    alarm,
    app,
    only,
    served,
)
from test_single_findings_operator import live  # noqa: F401 - fixture

from baler.single import findings as fx

INTERNAL = ("owner_name", "owner_email", "owner_phone", ": note")  # and no refusal starts with a field's name
FIELDS = ("done ", "until ", "reason ", "due ", "name ", "email ", "note ")
PUBLIC = "https://baler.example.org"


@pytest.fixture(autouse=True)
def _public_address(monkeypatch):
    """What a link's address is made from (#579), whatever the shell has set."""
    monkeypatch.setenv("BALER_PUBLIC_URL", PUBLIC)


def _open(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * 3600)
    fx.sync(app, NOW)
    return only(app, subject=EQ["alpha.ahu1"])


# ------------------------------------------------------------------ #484: refusals in the form's words


@pytest.mark.parametrize("action,req,says", [
    ("assign", {"owner_name": "Controls shop", "due": "2027-01-15"}, "Email or Phone is required"),
    ("assign", {"owner_email": "a@example.com"}, "Who is required"),
    ("assign", {"owner_name": "Pat", "owner_phone": "1", "due": "soon"}, "Due is a date"),
    ("fixed", {"found": "switch in Hand", "done": "  "}, "What was done is required"),
    ("reopen", {"note": " "}, "Why is required"),
    ("wontfix", {"reason": "because"}, "Reason is one of"),
    ("snooze", {"until": "next week"}, "The day is a date"),
], ids=["assign-reach", "assign-who", "assign-due", "fixed", "reopen", "wontfix", "snooze"])
def test_a_refusal_names_the_fields_as_the_form_labels_them(app, action, req, says):  # noqa: F811 - fixtures
    f = _open(app)
    if action == "reopen":
        fx.act(app, f["id"], "wontfix", {"reason": fx.WONTFIX_REASONS[0]}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError) as exc:
        fx.act(app, f["id"], action, req, OPERATOR, now=NOW + 60)
    msg = str(exc.value)
    assert msg.startswith(says) and not any(x in msg for x in INTERNAL) and not msg.startswith(FIELDS), msg


def test_send_refuses_in_the_forms_words(app):  # noqa: F811 - fixtures
    from baler.single import findings_handoff as fh

    f = _open(app)
    for req, says in (({"email": "a@example.com"}, "Name is required"), ({"name": "Ann"}, "Email is required"),
                      ({"name": "Ann", "email": "not an address"}, "Email is one address")):
        with pytest.raises(fx.FindingError, match=f"^{says}"):
            fh.send(app, f["id"], req, OPERATOR, fh.public_address(), now=NOW)
    assert fx.load(app, f["id"])["state"] == "new"  # nothing was assigned or sent


DIALOGS = {"assign": 8, "fixed": 8, "send": 10, "snooze": 3, "wontfix": 7, "duplicate": 6, "reopen": 3}
# the state after its run; the rest: nothing done
AFTER = {"assign": "assigned", "fixed": "fixed", "reopen": "wontfix", "wontfix": "wontfix", "duplicate": "wontfix",
         "send": "assigned"}


@pytest.mark.parametrize("dialog", list(DIALOGS))
def test_a_refused_dialog_stays_open_with_what_was_typed_in_a_browser(live, dialog):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_findings_actions.js, one dialog a run"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base, _ = live  # noqa: F811 - fixtures
    rows = [g for g in fx.listing(app, _everything(), state="all", now=time.time()) if g["kind"] != "data"]
    f = next(g for g in rows if g["subject"] == EQ["zulu.ahu1"])
    a1, a2 = (next(g for g in rows if g["subject"] == EQ[e]) for e in ("alpha.ahu1", "alpha.ahu2"))
    if dialog == "reopen":
        fx.act(app, f["id"], "wontfix", {"reason": fx.WONTFIX_REASONS[0]}, OPERATOR)
    if dialog == "wontfix":  # another closed for another reason: the Closed list's filter has two to tell apart
        fx.act(app, a2["id"], "wontfix", {"reason": "accepted by owner"}, OPERATOR)
    if dialog == "duplicate":  # AHU-2's finding duplicates AHU-1's, at the same site
        f = a2
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_findings_actions.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "FID": str(f["id"]),
                                                   "DIALOG": dialog, "OTHER": a1["ref"],
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == DIALOGS[dialog], r.stdout
    g = fx.load(app, f["id"])
    assert g["state"] == AFTER.get(dialog, "new"), g["state"]
    if dialog == "assign":
        assert (g["owner_name"], g["owner_phone"]) == ("Controls shop", "555-0100")
    if dialog == "duplicate":
        assert (g["wontfix_reason"], g["duplicate_of"]) == ("duplicate", a1["id"])


# ------------------------------------------------------------------ #483: both repair texts, labelled

XSS = '<img src=x onerror="alert(1)">'


def _texts(p):
    return {label: text for label, text in p["repair"]["says"]}, \
        next(e for e in p["history"] if e["action"] == "reported fixed")


def test_both_repair_texts_show_on_the_finding_and_in_its_history_labelled(app):  # noqa: F811 - fixtures
    f = _open(app)
    fx.act(app, f["id"], "fixed", {"found": "fan switch left in Hand " + XSS, "done": "set to Auto"}, OPERATOR, now=NOW)
    p = fx.public(app, fx.load(app, f["id"]), None, NOW + 60, full=True)
    card, ev = _texts(p)
    assert card == {fx.FOUND: "fan switch left in Hand " + XSS, fx.DONE: "set to Auto"}, card
    assert ev["says"] == [[fx.FOUND, "fan switch left in Hand " + XSS], [fx.DONE, "set to Auto"]], ev
    assert fx.says_text(ev) == f"What was found: fan switch left in Hand {XSS}; What was done: set to Auto"


def test_a_repair_reported_from_the_repair_page_shows_both_texts_escaped(app):  # noqa: F811 - fixtures
    import threading

    import requests

    from baler.single import findings_export as fe
    from baler.single import findings_handoff as fh
    from baler.single.app import make_server

    f = _open(app)
    token, _link = fh.issue(app, f["id"], "Tom Tech", None, "x")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = requests.post(f"http://127.0.0.1:{srv.server_address[1]}/f/{token}/fixed", timeout=30,
                          data={"found": "the fan switch was left in Hand " + XSS, "done": "set it to Auto"})
    finally:
        srv.shutdown()
    assert r.status_code == 200, r.text
    assert "<b>What was found:</b> the fan switch was left in Hand &lt;img" in r.text and XSS not in r.text, r.text
    assert "<b>What was done:</b> set it to Auto" in r.text
    p = fx.public(app, fx.load(app, f["id"]), None, NOW + 60, full=True)
    card, ev = _texts(p)
    assert (card[fx.FOUND], card[fx.DONE], p["repair"]["by"]) == ("the fan switch was left in Hand " + XSS,
                                                                   "set it to Auto", "Tom Tech")
    assert [label for label, _t in ev["says"]] == [fx.FOUND, fx.DONE]
    # the spreadsheet's log and History: both, labelled
    m = fe.model(app, {"sub": "x", "role": "admin", "kind": "user"}, None, "all", NOW + 60)
    row = next(r for r in m["rows"] if r["full"]["id"] == f["id"])
    cell = row["cells"][fe._COL["What was found and done"]]
    assert cell == f"What was found: the fan switch was left in Hand {XSS}; What was done: set it to Auto", cell


# ------------------------------------------------------------------ #482: the won't-fix reason, everywhere

ADMIN = {"sub": "x", "role": "admin", "kind": "user"}


def _closed(app, reason="required operation or by design", note=None):  # noqa: F811 - fixtures
    f = _open(app)
    fx.act(app, f["id"], "wontfix", {"reason": reason, **({"note": note} if note else {})}, OPERATOR, now=NOW)
    return f["id"]


def test_the_wontfix_reason_shows_on_the_finding_its_history_the_closed_list_and_both_exports(app):  # noqa: F811
    from test_single_findings_pdf import _flat, _pdf
    from test_single_findings_reading import _cells, _sheets

    from baler.single import findings_export as fe
    from baler.single import findings_pdf as fp

    fid = _closed(app)  # no note: before, nothing on screen said why
    p = fx.public(app, fx.load(app, fid), None, NOW + 60, full=True)
    assert p["wontfix_words"] == "required operation or by design"
    ev = next(e for e in p["history"] if e["action"] == "won't fix")
    assert ev["says"] == [["Reason", "required operation or by design"]] and fx.says_text(ev) == \
        "Reason: required operation or by design"
    (row,) = [r for r in fx.listing(app, _everything(), state="closed", now=NOW + 60)]
    assert row["wontfix_words"] == "required operation or by design"
    m = fe.model(app, ADMIN, None, "closed", NOW + 60)
    (r,) = m["rows"]
    assert r["cells"][fe._COL["Won't fix reason"]] == "required operation or by design"
    xs = _sheets(fe.xlsx(m))
    log = dict(zip(*_cells(xs["Findings log"])[:2]))
    assert log["Won't fix reason"] == "required operation or by design", log
    assert any("Reason: required operation or by design" in c for c in _cells(xs["History"])[-1]), _cells(xs["History"])
    texts, _b = _pdf(fp.render(app, m))
    assert _flat("Won't fix reason") in _flat(" ".join(texts)) and \
        _flat("Reason: required operation or by design") in _flat(" ".join(texts))


def test_the_closed_list_by_reason_is_every_one_closed_for_it_not_a_page(app):  # noqa: F811 - fixtures
    """#626: the reason is asked of the server, so one past the first page is still found."""
    a1, a2, z = _two(app)
    fx.act(app, a1["id"], "wontfix", {"reason": "needs vendor"}, OPERATOR, now=NOW)
    fx.act(app, z["id"], "wontfix", {"reason": "needs vendor"}, OPERATOR, now=NOW)
    fx.act(app, a2["id"], "wontfix", {"reason": "controller offline"}, OPERATOR, now=NOW)
    page = fx.listing(app, _everything(), state="closed", now=NOW + 60, limit=1)
    assert [f["wontfix_words"] for f in page] == ["needs vendor"]  # the first page holds no "controller offline"
    got = fx.listing(app, _everything(), state="closed", now=NOW + 60, limit=1, reason="controller offline")
    assert [f["id"] for f in got] == [a2["id"]]
    assert {f["id"] for f in fx.listing(app, _everything(), state="all", now=NOW + 60, reason="needs vendor")} == \
        {a1["id"], z["id"]}
    with app.pool.connection() as conn:
        conn.execute("UPDATE findings SET wontfix_reason = NULL WHERE id = ?", (a2["id"],))
    assert [f["id"] for f in fx.listing(app, _everything(), state="closed", now=NOW + 60, reason=fx.NO_REASON)] == [a2["id"]]


def test_a_finding_closed_without_its_reason_stored_says_reason_not_recorded(app):  # noqa: F811 - fixtures
    fid = _closed(app)
    with app.pool.connection() as conn:  # as a record closed by a release that kept no reason would be
        conn.execute("UPDATE findings SET wontfix_reason = NULL WHERE id = ?", (fid,))
        conn.execute("INSERT INTO finding_events (finding_id, at, who, who_kind, action, from_state, to_state) VALUES "
                     "(?, ?, 'someone', 'user', 'won''t fix', 'new', 'wontfix')", (fid, NOW + 30))
    p = fx.public(app, fx.load(app, fid), None, NOW + 60, full=True)
    assert p["wontfix_words"] == fx.NO_REASON == "reason not recorded"
    assert [e["says"] for e in p["history"] if e["action"] == "won't fix"] == [
        [["Reason", "required operation or by design"]], [["Reason", "reason not recorded"]]]


# ------------------------------------------------------------------ #406: duplicate, the new reasons, the header


def _two(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * 3600)
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 2 * 3600)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 2 * 3600)
    fx.sync(app, NOW)
    return (only(app, subject=EQ[e]) for e in ("alpha.ahu1", "alpha.ahu2", "zulu.ahu1"))


def test_duplicate_names_the_other_finding_and_both_say_so(app):  # noqa: F811 - fixtures
    a1, a2, z = _two(app)
    for bad, says in ((None, "Duplicate of is required"), ("", "Duplicate of is required"),
                      ("F-99", "Duplicate of: there is no finding F-99 at this site"),
                      (a2["ref"], "Duplicate of names another finding, not this one")):
        with pytest.raises(fx.FindingError, match=f"^{says}"):
            fx.act(app, a2["id"], "wontfix", {"reason": "duplicate", "duplicate_of": bad}, OPERATOR, now=NOW)
    assert z["ref"] == "F-1" and a1["ref"] == "F-1"  # numbered per site: Zulu's F-1 is never Alpha's
    fx.act(app, a2["id"], "wontfix", {"reason": "duplicate", "duplicate_of": "f-1"}, OPERATOR, now=NOW)
    p = fx.public(app, fx.load(app, a2["id"]), None, NOW + 60, full=True)
    assert (p["wontfix_words"], p["duplicate_of"]["id"], p["duplicate_of"]["ref"]) == ("duplicate", a1["id"], "F-1")
    assert fx.wontfix_line(p) == "duplicate of F-1"
    ev = next(e for e in p["history"] if e["action"] == "won't fix")
    assert ev["says"] == [["Reason", "duplicate"], ["Duplicate of", "F-1"]], ev
    other = fx.public(app, fx.load(app, a1["id"]), None, NOW + 60, full=True)
    assert [(d["id"], d["ref"]) for d in other["duplicates"]] == [(a2["id"], a2["ref"])]
    fx.act(app, a2["id"], "reopen", {"note": "not the same fault after all"}, OPERATOR, now=NOW + 120)
    assert fx.load(app, a2["id"])["duplicate_of"] is None
    assert fx.public(app, fx.load(app, a1["id"]), None, NOW + 180, full=True)["duplicates"] == []


def test_a_duplicate_names_no_closed_finding_so_no_loop(app):  # noqa: F811 - fixtures
    """#626: B duplicating A, A is not then closed as a duplicate of B; nor is anything a duplicate of a closed one."""
    a1, a2, _z = _two(app)
    fx.act(app, a2["id"], "wontfix", {"reason": "duplicate", "duplicate_of": a1["ref"]}, OPERATOR, now=NOW)
    with pytest.raises(fx.FindingError, match=f"^Duplicate of: {a2['ref']} is won't fix; name a finding that is not"):
        fx.act(app, a1["id"], "wontfix", {"reason": "duplicate", "duplicate_of": a2["ref"]}, OPERATOR, now=NOW + 60)
    assert fx.load(app, a1["id"])["state"] != "wontfix"


@pytest.mark.parametrize("typed", [" f-1 ", "F-1", "f-1", " 1 ", 1])
def test_duplicate_of_is_read_with_spaces_and_either_case(app, typed):  # noqa: F811 - fixtures
    """Spaces are trimmed before the "F-" is taken off: " f-1 " is F-1, never F--1."""
    a1, a2, _z = _two(app)
    fx.act(app, a2["id"], "wontfix", {"reason": "duplicate", "duplicate_of": typed}, OPERATOR, now=NOW)
    assert fx.load(app, a2["id"])["duplicate_of"] == a1["id"]


def test_a_duplicate_names_another_finding_only_to_who_may_open_it(app, monkeypatch):  # noqa: F811 - fixtures
    """A caller limited to some of the site's equipment sees "a finding you cannot open", never its number or id."""
    from baler.single import access

    a1, a2, _z = _two(app)
    fx.act(app, a2["id"], "wontfix", {"reason": "duplicate", "duplicate_of": "F-1"}, OPERATOR, now=NOW)
    some = access.SiteScope(prefixes=(), sites=(a2["site"],), members=frozenset({a2["subject"]}))
    monkeypatch.setattr(access, "scope", lambda app_, claims: some if claims else access.EVERYTHING)
    p = fx.public(app, fx.load(app, a2["id"]), {"sub": "limited"}, NOW + 60, full=True)
    assert p["duplicate_of"] == {"id": None, "ref": fx.HIDDEN_REF, "site_ref": fx.HIDDEN_REF}
    assert fx.wontfix_line(p) == "duplicate of a finding you cannot open"
    ev = next(e for e in p["history"] if e["action"] == "won't fix")  # #626: nor its history line
    assert ev["says"] == [["Reason", "duplicate"], ["Duplicate of", fx.HIDDEN_REF]], ev
    assert ev["detail"]["duplicate_of"] == {"id": None, "ref": fx.HIDDEN_REF}
    assert "F-1" not in json.dumps(p["history"]) and str(a1["id"]) not in json.dumps(ev["detail"])
    assert fx.public(app, fx.load(app, a2["id"]), None, NOW + 60)["duplicate_of"]["id"] == a1["id"]


def test_needs_vendor_and_controller_offline_are_reasons(app):  # noqa: F811 - fixtures
    a1, a2, _z = _two(app)
    for f, reason in ((a1, "needs vendor"), (a2, "controller offline")):
        fx.act(app, f["id"], "wontfix", {"reason": reason}, OPERATOR, now=NOW)
        assert fx.public(app, fx.load(app, f["id"]), None, NOW + 60)["wontfix_words"] == reason
    assert {"needs vendor", "controller offline"} <= set(fx.public(app, fx.load(app, a1["id"]), None, NOW + 60,
                                                                   full=True)["wontfix_reasons"])


@pytest.mark.parametrize("case", ["fault now", "stopped", "not judged"])
def test_wont_fix_never_changes_what_the_header_says_about_the_fault(app, case):  # noqa: F811 - fixtures
    """The #472 state word before and after is the same fact: after won't fix the header reads "Won't fix; " and
    then the words it said open ("Won't fix; fault now", "Won't fix; stopped <time>", "Won't fix; not judged
    since <time>: ...")."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * 3600, NOW - 3600 if case == "stopped" else None)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    at = NOW + (86400 if case == "not judged" else 60)  # a day on, its data (written to NOW) has stopped

    def header():
        p = fx.public(app, fx.load(app, fid), None, at)
        return p["state_word"], p["judgeable"]["now_words"], p["sentence"]
    word, now_words, sentence = header()
    assert {"fault now": word == "Fault now", "stopped": word.startswith("Stopped "),
            "not judged": word.startswith("Not judged")}[case], word
    fx.act(app, fid, "wontfix", {"reason": "accepted by owner"}, OPERATOR, now=at - 30)
    after = header()
    assert after == (f"Won't fix; {word[0].lower()}{word[1:]}", now_words, sentence), (word, after)


def test_a_site_limited_operator_closes_a_duplicate_at_their_site_and_reaches_no_other(app, served):  # noqa: F811
    import requests

    base, h = served  # the operator is limited to Alpha
    a1, a2, z = _two(app)
    r = requests.post(f"{base}/findings/{z['id']}/wontfix", headers=h["operator"],
                      json={"reason": "duplicate", "duplicate_of": "F-1"})
    assert r.status_code == 404 and "zulu" not in r.text.lower() and fx.load(app, z["id"])["state"] == "new"
    r = requests.post(f"{base}/findings/{a2['id']}/wontfix", headers=h["operator"],
                      json={"reason": "duplicate", "duplicate_of": "F-1"})
    assert r.status_code == 200, r.text
    assert r.json()["duplicate_of"]["id"] == a1["id"]  # Alpha's F-1, never Zulu's
    got = requests.get(f"{base}/findings/{a1['id']}", headers=h["operator"]).json()
    assert [d["id"] for d in got["duplicates"]] == [a2["id"]]
    r = requests.post(f"{base}/findings/{a1['id']}/wontfix", headers=h["viewer"], json={"reason": "needs vendor"})
    assert r.status_code == 403 and fx.load(app, a1["id"])["state"] == "new"  # a viewer still can't close one


# ------------------------------------------------------------------ #479: what the email did, and the link again


def _send(app, f, note=None):  # noqa: F811 - fixtures
    from baler.single import findings_handoff as fh

    return fh.send(app, f["id"], {"name": "Ann A", "email": "ann@example.com", **({"note": note} if note else {})},
                   OPERATOR, fh.public_address(), now=NOW)  # as the route gives it (#579)


def _said(app, fid):  # noqa: F811 - fixtures
    p = fx.public(app, fx.load(app, fid), None, NOW + 60, full=True)
    (ev,) = [e for e in p["history"] if e["action"] == "sent"]
    return p["handoff"], ev


def test_with_no_mail_server_the_finding_says_link_made_not_emailed(app):  # noqa: F811 - fixtures
    from baler import mailer

    assert not mailer.configured()
    out = _send(app, _open(app))
    assert not out["emailed"] and out["delivery"]["state"] == "not_set_up"
    handoff, ev = _said(app, out["finding"]["id"])
    assert handoff["words"] == "link made, not emailed (email is not set up on this server), for Ann A <ann@example.com>"
    assert ev["what"] == "link made, not emailed (email is not set up on this server)" and ev["note"] == \
        "to Ann A <ann@example.com>"


def test_the_hand_off_line_says_when_its_link_was_withdrawn_or_the_finding_assigned_again(app):  # noqa: F811
    """#626: the last send is no longer shown as if it still stood."""
    from baler.single import findings_handoff as fh

    out = _send(app, _open(app))
    fid = out["finding"]["id"]
    assert _said(app, fid)[0]["since"] is None
    fh.revoke(app, fid, out["link"]["id"], OPERATOR, now=NOW + 10)
    assert _said(app, fid)[0]["since"].startswith("its link was withdrawn (")
    fx.act(app, fid, "assign", {"owner_name": "Bob", "owner_phone": "555-0100"}, OPERATOR, now=NOW + 20)
    assert _said(app, fid)[0]["since"].startswith("assigned again (")


def test_a_failed_delivery_says_so_with_the_mail_layers_reason(app, monkeypatch):  # noqa: F811 - fixtures
    from baler import mailer

    def refuse(*a, **k):
        raise mailer.MailError("SMTPRecipientsRefused: {'ann@example.com': (550, b'no such user')}")
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", refuse)
    out = _send(app, _open(app))
    handoff, ev = _said(app, out["finding"]["id"])
    assert handoff["state"] == "failed" and ev["what"] == (
        "link made, not emailed: the email failed (SMTPRecipientsRefused: {'ann@example.com': (550, b'no such user')})")
    assert "emailed to" not in handoff["words"]


def test_emailed_only_when_the_mail_layer_accepted_it_and_the_note_is_escaped_in_the_email(app, monkeypatch):  # noqa: F811
    from baler import mailer

    got = {}
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, html=None, images=None: got.update(html=html, body=body))
    out = _send(app, _open(app), note="call first " + XSS)
    handoff, ev = _said(app, out["finding"]["id"])
    assert (handoff["words"], ev["what"]) == ("emailed to Ann A <ann@example.com>", "emailed")
    assert XSS not in got["html"] and "call first &lt;img src=x onerror=" in got["html"]


def test_a_hand_off_stored_before_this_says_delivery_not_recorded_and_cannot_be_shown_again(app):  # noqa: F811
    from baler.single import findings_handoff as fh

    f = _open(app)
    _token, link = fh.issue(app, f["id"], "Old Hand", "old@example.com", "x", now=NOW)
    with app.pool.connection() as conn:  # as a release before this stored it: no delivery, no link kept
        fx.event(conn, f["id"], OPERATOR, "sent", "new", "new", note="to Old Hand <old@example.com>",
                 detail={"to": "Old Hand", "email": "old@example.com", "link": link["id"]}, now=NOW)
    handoff, ev = _said(app, f["id"])
    assert ev["what"] == "link made, delivery not recorded" and handoff["words"] == \
        "link made, delivery not recorded, for Old Hand <old@example.com>"
    with pytest.raises(fx.FindingError, match="Baler has restarted since it was made") as exc:
        fh.message(app, f["id"], link["id"], now=NOW + 60)
    assert exc.value.status == 410


def test_a_link_shown_again_is_held_in_memory_only_never_stored(app, monkeypatch):  # noqa: F811 - fixtures
    """H3 stands: only the token's hash is at rest. A server started again holds nothing to show."""
    from baler.single import findings_handoff as fh

    out = _send(app, _open(app))
    token = out["url"].rsplit("/", 1)[1]
    with app.pool.connection() as conn:
        dump = "\n".join(str(r) for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                         for r in conn.execute(f'SELECT * FROM "{t}"'))
    assert token not in dump
    fid, lid = out["finding"]["id"], out["link"]["id"]
    assert out["url"].startswith(PUBLIC + "/f/") and fh.message(app, fid, lid, now=NOW + 60)["url"] == out["url"]
    # the address shown again is built as the email's was, from the public one (#579), never stored with it
    monkeypatch.setenv("BALER_PUBLIC_URL", "https://other.example.org")
    assert fh.message(app, fid, lid, now=NOW + 60)["url"] == "https://other.example.org" + out["path"]
    monkeypatch.delenv("BALER_PUBLIC_URL")
    gone = fh.message(app, fid, lid, now=NOW + 60)
    assert gone["url"] is None and gone["link_error"] == fh.NO_ADDRESS and gone["path"] == out["path"]
    app._handoff_held = None  # as after a restart
    with pytest.raises(fx.FindingError, match="restarted"):
        fh.message(app, fid, lid, now=NOW + 60)


def test_the_link_and_text_are_shown_again_to_who_could_send_it_until_withdrawn(app, served):  # noqa: F811
    import requests

    base, h = served  # the operator is limited to Alpha
    alpha = _open(app)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 2 * 3600)
    fx.sync(app, NOW)
    zulu = only(app, subject=EQ["zulu.ahu1"])
    out = requests.post(f"{base}/findings/{alpha['id']}/send", headers=h["operator"],
                        json={"name": "Ann A", "email": "ann@example.com"}).json()
    (link,) = requests.get(f"{base}/findings/{alpha['id']}/links", headers=h["operator"]).json()
    assert link["can_show"] and link["delivery"]["state"] == "not_set_up" and "url" not in link
    path = f"{base}/findings/{alpha['id']}/links/{link['id']}/message"
    again = requests.get(path, headers=h["operator"])
    assert again.status_code == 200 and (again.json()["url"], again.json()["text"]) == (out["url"], out["text"])
    assert requests.get(path, headers=h["viewer"]).status_code == 403  # a viewer can't send, so never sees it
    zout = requests.post(f"{base}/findings/{zulu['id']}/send", headers=h["admin"],
                         json={"name": "Zed", "email": "zed@example.com"}).json()
    zpath = f"{base}/findings/{zulu['id']}/links/{zout['link']['id']}/message"
    r = requests.get(zpath, headers=h["operator"])  # another site's: missing to them
    assert r.status_code == 404 and "zed" not in r.text.lower() and requests.get(zpath, headers=h["admin"]).ok
    r = requests.get(f"{base}/findings/{alpha['id']}/links/{zout['link']['id']}/message", headers=h["operator"])
    assert r.status_code == 404  # a link of another finding, asked for under this one
    requests.post(f"{base}/findings/{alpha['id']}/links/{link['id']}/revoke", headers=h["operator"], json={})
    r = requests.get(path, headers=h["operator"])
    assert r.status_code == 410 and "withdrawn" in r.json()["error"]
