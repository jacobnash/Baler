"""#572: several findings acknowledged, snoozed, assigned or closed as won't fix in one request, and a finding's link
to where its rule is tuned for its site.

POST /findings/bulk takes each finding as its own route takes it (the same role, the same site scope per finding,
the same checks), each with its own history line, and answers per finding: done, or refused with the reason in
words. One the caller can't see reads as not found, as on its own route. Not all-or-nothing: what was done stays
done. "fixed" and "duplicate of" are one finding's own and are not taken in bulk.

Each test names what it holds; each fails on an assertion before its fix."""

from __future__ import annotations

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
    SITE,
    _everything,
    alarm,
    app,
    only,
    served,
)
from test_single_findings_operator import live  # noqa: F401 - fixture

requests = pytest.importorskip("requests")

from baler.single import access
from baler.single import findings as fx

H = 3600


def _three(app):  # noqa: F811 - fixtures
    """AHU-1 and AHU-2 at Alpha, AHU-1 at Zulu: one new finding each."""
    for p in ("alpha.ahu1.hv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        alarm(app, "r-hc", p, NOW - 5 * H)
    fx.sync(app, NOW)
    return [only(app, subject=EQ[e]) for e in ("alpha.ahu1", "alpha.ahu2", "zulu.ahu1")]


def _actions(app, fid):  # noqa: F811 - fixtures
    return [e["action"] for e in fx.history(app, fid)]


def test_many_findings_are_acknowledged_in_one_request_each_with_its_own_history_line(app, served):  # noqa: F811
    base, h = served
    a1, a2, z1 = _three(app)
    r = requests.post(base + "/findings/bulk", headers=h["admin"], json={"ids": [a1["id"], a2["id"], z1["id"]],
                                                                        "action": "ack", "note": "first week"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["says"] == "3 done, 0 refused" and {d["id"] for d in out["done"]} == {a1["id"], a2["id"], z1["id"]}
    for f in (a1, a2, z1):
        assert fx.load(app, f["id"])["state"] == "acknowledged"
        hist = fx.history(app, f["id"])
        assert [e["action"] for e in hist].count("acknowledged") == 1 and hist[-1]["note"] == "first week"


def test_another_sites_finding_is_refused_as_not_found_and_never_named(app, served):  # noqa: F811 - fixtures
    base, h = served
    a1, _a2, z1 = _three(app)
    gone = z1["id"] + 1000
    r = requests.post(base + "/findings/bulk", headers=h["operator"],  # the operator reaches Alpha only
                      json={"ids": [a1["id"], z1["id"], gone], "action": "ack"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert [d["id"] for d in out["done"]] == [a1["id"]] and out["says"] == "1 done, 2 refused"
    # Zulu's reads exactly as an id that is no finding at all: the same words, no ref, nothing of Zulu
    assert out["refused"] == [{"id": z1["id"], "error": fx.NOT_FOUND}, {"id": gone, "error": fx.NOT_FOUND}]
    assert "zulu" not in r.text.lower()
    assert fx.load(app, z1["id"])["state"] == "new" and _actions(app, z1["id"]) == ["created"]


def test_a_refusal_is_per_finding_and_the_done_ones_stay_done(app, served):  # noqa: F811 - fixtures
    base, h = served
    a1, a2, z1 = _three(app)
    fx.act(app, a1["id"], "ack", {}, OPERATOR, now=NOW)  # already acknowledged: a second one is refused
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
    r = requests.post(base + "/findings/bulk", headers=h["admin"], json={"ids": [a1["id"], a2["id"]], "action": "ack"})
    out = r.json()
    assert [d["id"] for d in out["done"]] == [a2["id"]], out
    with pytest.raises(fx.FindingError) as alone:  # the same words its own route gives
        fx.act(app, a1["id"], "ack", {}, OPERATOR)
    assert out["refused"] == [{"id": a1["id"], "ref": a1["site_ref"], "error": str(alone.value)}], out
    # a health and safety finding is never snoozed: refused, the other snoozed
    fx.edit(app, a2["id"], {"class": "safety"}, OPERATOR, now=NOW)
    r = requests.post(base + "/findings/bulk", headers=h["admin"], json={"ids": [a2["id"], z1["id"]], "action": "snooze",
                                                                        "until": day})
    out = r.json()
    assert [d["id"] for d in out["done"]] == [z1["id"]] and fx.load(app, z1["id"])["snooze_until"], out
    assert len(out["refused"]) == 1 and "never snoozed" in out["refused"][0]["error"]
    assert fx.load(app, a2["id"])["snooze_until"] is None


def test_assign_and_wont_fix_check_each_finding_as_alone(app, served):  # noqa: F811 - fixtures
    base, h = served
    a1, a2, z1 = _three(app)
    r = requests.post(base + "/findings/bulk", headers=h["admin"],
                      json={"ids": [a1["id"], a2["id"]], "action": "assign", "owner_name": "Controls shop"})
    out = r.json()  # no email or phone: each refused in the form's words, nothing assigned
    assert not out["done"] and {x["error"] for x in out["refused"]} == {fx.REACH}, out
    r = requests.post(base + "/findings/bulk", headers=h["admin"],
                      json={"ids": [a1["id"], a2["id"]], "action": "assign", "owner_name": "Controls shop",
                            "owner_email": "shop@example.com"})
    assert r.json()["says"] == "2 done, 0 refused"
    assert {fx.load(app, f["id"])["owner_name"] for f in (a1, a2)} == {"Controls shop"}
    r = requests.post(base + "/findings/bulk", headers=h["admin"],
                      json={"ids": [a1["id"], z1["id"]], "action": "wontfix", "reason": "accepted by owner",
                            "note": "commissioning"})
    assert r.json()["says"] == "2 done, 0 refused"
    for f in (a1, z1):
        g = fx.load(app, f["id"])
        assert g["state"] == "wontfix" and g["wontfix_reason"] == "accepted by owner"
        assert fx.history(app, f["id"])[-1]["note"] == "commissioning"


@pytest.mark.parametrize("body,says", [
    ({"action": "fixed", "done": "x"}, "one of Acknowledge"),
    ({"action": "verify"}, "one of Acknowledge"),
    ({"action": "wontfix", "reason": "duplicate", "duplicate_of": "F-1"}, "a duplicate names"),
    ({"action": "ack", "ids": "1,2"}, "ids is a list"),
    ({"action": "ack", "ids": []}, "ids is a list"),
    ({"action": "ack", "ids": list(range(1, 202))}, "at most 200 findings at once: 201 were chosen"),
], ids=["fixed", "verify", "duplicate", "ids-text", "ids-none", "too-many"])
def test_what_is_not_taken_in_bulk_is_refused_as_a_whole_and_nothing_changes(app, served, body, says):  # noqa: F811
    base, h = served
    a1, a2, _z1 = _three(app)
    r = requests.post(base + "/findings/bulk", headers=h["admin"], json={"ids": [a1["id"], a2["id"]], **body})
    assert r.status_code == 400 and r.json()["error"].startswith(says), r.text
    assert all(_actions(app, f["id"]) == ["created"] for f in (a1, a2))


def test_a_viewer_cannot_act_in_bulk_and_the_route_is_scoped(app, served):  # noqa: F811 - fixtures
    base, h = served
    a1, *_ = _three(app)
    r = requests.post(base + "/findings/bulk", headers=h["viewer"], json={"ids": [a1["id"]], "action": "ack"})
    assert r.status_code == 403 and fx.load(app, a1["id"])["state"] == "new"
    assert access.ROUTES[("POST", "/findings/bulk")] == access.SCOPED


# ------------------------------------------------------------------ the tuning link


def test_an_admin_is_linked_to_the_rule_and_no_one_else_is(app, served):  # noqa: F811 - fixtures
    base, h = served
    a1, *_ = _three(app)
    tune = requests.get(f"{base}/findings/{a1['id']}", headers=h["admin"]).json()["tune"]
    # a rule on Alarms has no per-site settings yet (#528): the link opens the rule and says so
    assert tune["href"] == "#alarms/rule?id=r-hc" and not tune["per_site"] and "every site" in tune["missing"]
    for who in ("operator", "viewer"):
        assert requests.get(f"{base}/findings/{a1['id']}", headers=h[who]).json()["tune"] is None, who


def test_a_rule_moved_to_a_calc_is_tuned_on_its_calcs_parameters_for_the_findings_site(app, monkeypatch):  # noqa: F811
    from urllib.parse import urlencode

    from baler import haystack_api as ha
    from baler.single import faults

    a1, *_ = _three(app)
    monkeypatch.setattr(faults, "rules_and_calcs", lambda _app, only=None: {"r-hc": {"id": "r-hc", "calc_id": 7}})
    tune = fx.tune_link(app, fx.load(app, a1["id"]), {"role": "admin"})
    # the site as the calc's parameters form names it (calc_params.table: its record's id)
    assert tune["href"] == "#calcs/periods?" + urlencode({"calc": 7, "site": ha.uri_to_ref(SITE["alpha"])})
    assert tune["per_site"] and tune["words"] == "Tune this rule for Alpha Campus"
    assert fx.tune_link(app, fx.load(app, a1["id"]), {"role": "operator"}) is None
    assert fx.tune_link(app, {**fx.load(app, a1["id"]), "kind": "manual"}, {"role": "admin"}) is None


def test_an_admins_export_looks_up_no_tuning_link(app, monkeypatch):  # noqa: F811 - fixtures
    """#636: the export never shows one, so it never reads the rules for one (two queries a row)."""
    from baler.single import findings_export as fe

    _three(app)
    asked = []
    monkeypatch.setattr(fx, "tune_link", lambda *a, **k: asked.append(a) or None)
    m = fe.model(app, {"sub": "x", "role": "admin", "kind": "user"}, None, "all", time.time())
    assert m["rows"] and asked == []


def test_rows_are_selected_and_acknowledged_together_in_a_browser(live):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_findings_bulk.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base, fixed = live  # noqa: F811 - fixtures
    rows = fx.listing(app, _everything(), state="open", now=time.time())
    z1 = next(g for g in rows if g["subject"] == EQ["zulu.ahu1"])
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_findings_bulk.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "FID": str(z1["id"]),
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 11, r.stdout
    assert fx.load(app, z1["id"])["state"] == "acknowledged"
    assert fx.load(app, fixed)["state"] == "fixed"  # refused: a fixed finding is not acknowledged
