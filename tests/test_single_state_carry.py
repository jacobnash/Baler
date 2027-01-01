"""#469: one action on a finding or its alarm reads the same on Today, Findings, Alarms and dashboards: acknowledge
(either side, the same who and when), snooze, won't fix (never "Healthy"; not an open warning; left out of a
dashboard's hours and cost unless asked, and said) and an alarm's mute. Each action is taken from the page it lives
on (the API that page calls), then all four are read. A reader limited to another site learns of none of it."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    ADMIN,
    EQ,
    NOW,
    OPERATOR,
    PW,
    SITE,
    _everything,
    alarm,
    app,
    only,
    rules_ran,
    write,
)

from baler.single import dashboards
from baler.single import findings as fx

requests = pytest.importorskip("requests")
H, D = 3600, 86400
WONTFIX = "required operation or by design"
SAYS = "Faults closed as won't fix (accepted, or set aside as false findings) are"


@pytest.fixture
def four(app):  # noqa: F811 - fixtures
    """A served app on real time: a fault on now on AHU-1, AHU-2 and Zulu AHU-1, each with its finding; a dashboard
    with a faults and an alarms tile; an operator, an admin and a viewer limited to Zulu."""
    from baler.single.app import make_server

    t = time.time()
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, t - 2 * D, t + 120)
    rules_ran(app)
    ids = {e: alarm(app, "r-hc", p, t - 3 * H) for e, p in (("alpha.ahu1", "alpha.ahu1.hv"),
                                                              ("alpha.ahu2", "alpha.ahu2.dat"),
                                                              ("zulu.ahu1", "zulu.ahu1.dat"))}
    fx.sync(app, t)
    got = {f["subject"]: f["id"] for f in fx.listing(app, _everything(), state="all", now=t)}
    dash = dashboards.save(app, {"name": "Faults", "range": "pastWeek", "tiles": [{"type": "faults"}, {"type": "alarms"}]},
                           "admin@example.com")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("operator@example.com", PW, "operator")
    app.accounts.create_user("viewer@example.com", PW, "viewer", sites=[SITE["zulu"]])
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW},
                            timeout=10).json()["token"] for r in ("admin", "operator", "viewer")}
    yield {"app": app, "base": base, "h": {r: {"Authorization": f"Bearer {x}"} for r, x in tok.items()},
           "alarm": ids, "finding": {e: got[EQ[e]] for e in ids}, "dash": dash["id"]}
    srv.shutdown()


def _read(env, who="operator", accepted=False):
    """All four pages, as the operator's browser reads them."""
    base, h = env["base"], env["h"][who]

    def get(path):
        r = requests.get(base + path, headers=h, timeout=60)
        assert r.ok, (path, r.status_code, r.text)
        return r.json()
    return {"morning": get(f"/morning?site={SITE['alpha']}"), "findings": get("/findings?state=all"),
            "alarms": {a["id"]: a for a in get("/alarms?state=all")},
            "dash": get(f"/dashboards/{env['dash']}/data" + ("?accepted=include" if accepted else ""))}


def _post(env, path, body=None, who="operator"):
    r = requests.post(env["base"] + path, headers=env["h"][who], json=body or {}, timeout=60)
    assert r.ok, (path, r.status_code, r.text)
    return r.json()


def _unit(pages, dis):
    return next(u for u in pages["morning"]["units"] if u["dis"] == dis)


def _finding(pages, fid):
    return next(f for f in pages["findings"] if f["id"] == fid)


def _tile(pages, kind):
    return next(t["data"] for t in pages["dash"]["tiles"] if t["data"].get("kind") == kind)


def _history(env, fid, action):
    return [e for e in fx.history(env["app"], fid) if e["action"] == action]


def test_acknowledging_a_finding_acknowledges_its_alarm_by_the_same_person_at_the_same_time(four):
    fid, aid = four["finding"]["alpha.ahu1"], four["alarm"]["alpha.ahu1"]
    _post(four, f"/findings/{fid}/ack")  # the finding's page
    p = _read(four)
    (ev,) = _history(four, fid, "acknowledged")
    a = p["alarms"][aid]
    assert (a["acked_by"], a["acked_at"]) == (ev["who"], ev["at"])
    assert _finding(p, fid)["state"] == "acknowledged"
    assert next(x for x in p["morning"]["top"] if x["id"] == fid)["state"] == "acknowledged"
    assert [r["acked"] for r in _tile(p, "alarms")["rows"] if r["point"] == "AHU-1 heating valve"] == [True]
    assert p["alarms"][four["alarm"]["alpha.ahu2"]]["acked_at"] is None  # only its own alarms


def test_acknowledging_an_alarm_marks_its_finding_acknowledged_by_the_same_person_at_the_same_time(four):
    fid, aid = four["finding"]["alpha.ahu2"], four["alarm"]["alpha.ahu2"]
    _post(four, f"/alarms/{aid}/ack")  # the Alarms page
    p = _read(four)
    (ev,) = _history(four, fid, "acknowledged")
    a = p["alarms"][aid]
    assert (ev["who"], ev["at"]) == (a["acked_by"], a["acked_at"]) == ("operator@example.com", ev["at"])
    assert _finding(p, fid)["state"] == "acknowledged"
    assert next(x for x in p["morning"]["top"] if x["id"] == fid)["state"] == "acknowledged"
    assert fx.load(four["app"], four["finding"]["alpha.ahu1"])["state"] == "new"  # no other finding


def test_an_alarm_acknowledged_is_said_so_even_if_its_finding_step_fails_unexpectedly(four, monkeypatch):
    """#630: the alarm is acknowledged; the request says so, not an error, and the finding keeps its state."""
    fid, aid = four["finding"]["alpha.ahu2"], four["alarm"]["alpha.ahu2"]

    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(fx, "act", boom)
    assert _post(four, f"/alarms/{aid}/ack") == {"ok": True}
    assert _read(four)["alarms"][aid]["acked_by"] == "operator@example.com"
    assert fx.load(four["app"], fid)["state"] == "new"


def test_a_snooze_is_said_on_today_alarms_and_the_dashboard_row(four):
    fid, aid = four["finding"]["alpha.ahu2"], four["alarm"]["alpha.ahu2"]
    tz = fx.site_tz(four["app"], SITE["alpha"])
    day = (datetime.now(ZoneInfo(tz)).date() + timedelta(days=3)).isoformat()
    _post(four, f"/findings/{fid}/snooze", {"until": day})  # the finding's page
    p = _read(four)
    f = _finding(p, fid)
    words = f"snoozed until {f['snooze_local']}"
    assert f["snoozed"] and f["snooze_local"].startswith(day)
    assert words in _unit(p, "AHU-2")["words"]  # Today: its unit row (a snoozed finding leaves the top list)
    assert words in p["alarms"][aid]["decided"]["words"] and not p["alarms"][aid]["muted"]  # not a mute
    rows = [r for r in _tile(p, "faults")["rows"] if r["equip_dis"] == "AHU-2"]
    assert rows and all(words in r["decided"] for r in rows), rows
    assert "snoozed" not in _unit(p, "AHU-1")["words"]


def test_a_mute_on_an_alarm_is_said_on_its_finding_and_is_not_a_snooze(four):
    fid, aid = four["finding"]["alpha.ahu1"], four["alarm"]["alpha.ahu1"]
    until = datetime.fromtimestamp(time.time() + 4 * H).astimezone().isoformat()
    _post(four, f"/periods/{aid}/mute", {"reason": "contractor on site", "until": until})  # the Alarms page
    p = _read(four)
    assert p["alarms"][aid]["muted"]["reason"] == "contractor on site"
    one = requests.get(f"{four['base']}/findings/{fid}", headers=four["h"]["operator"], timeout=60).json()
    (m,) = one["alarm_mutes"]
    assert (m["alarm_id"], m["who"], m["reason"]) == (aid, "operator@example.com", "contractor on site")
    assert not one["snoozed"] and not _finding(p, fid)["snoozed"]


def test_wont_fix_is_never_healthy_never_an_open_warning_and_left_out_of_dashboard_hours_unless_asked(four):
    fid, aid = four["finding"]["alpha.ahu1"], four["alarm"]["alpha.ahu1"]
    before = _tile(_read(four), "faults")
    assert {r["equip_dis"] for r in before["rows"]} >= {"AHU-1", "AHU-2"}
    _post(four, f"/findings/{fid}/wontfix", {"reason": WONTFIX, "note": "runs 24 hours by design"})
    p = _read(four)
    u = _unit(p, "AHU-1")
    assert not u["words"].startswith("Healthy") and f"F-1 won't fix: {WONTFIX}" in u["words"], u
    assert u["accepted"] == ["F-1"] and "won't fix" in p["morning"]["health"]["words"]
    assert _finding(p, fid)["wontfix_words"] == WONTFIX
    a = p["alarms"][aid]
    assert a["accepted"] and a["decided"]["words"] == f"won't fix: {WONTFIX}"
    al = _tile(p, "alarms")
    assert al["open"] == 2 and al["accepted"] == 1  # AHU-2's and Zulu's are still open; AHU-1's is accepted
    ft = _tile(p, "faults")
    assert "AHU-1" not in {r["equip_dis"] for r in ft["rows"]}
    assert ft["accepted"]["included"] is False and ft["accepted"]["faults"] == 1
    assert ft["accepted"]["words"].startswith(SAYS + " left out of these hours")
    assert ft["totals"]["hours"] < before["totals"]["hours"]
    inc = _tile(_read(four, accepted=True), "faults")  # the tile's control
    assert inc["accepted"]["included"] and abs(inc["totals"]["hours"] - before["totals"]["hours"]) < 0.1
    (row,) = [r for r in inc["rows"] if r["equip_dis"] == "AHU-1"]
    assert row["accepted"] and row["decided"] == f"F-1 won't fix: {WONTFIX}"
    report = requests.get(f"{four['base']}/dashboards/{four['dash']}/report?range=pastYear",
                          headers=four["h"]["operator"], timeout=60).text
    assert SAYS.replace("'", "&#x27;") + " left out of these hours and cost: 1 fault" in report


def test_a_reader_of_another_site_learns_of_none_of_it(four):
    for fid in (four["finding"]["alpha.ahu1"], four["finding"]["alpha.ahu2"]):
        _post(four, f"/findings/{fid}/wontfix", {"reason": WONTFIX})
    aid = four["alarm"]["alpha.ahu1"]
    _post(four, f"/periods/{aid}/mute", {"reason": "secret alpha works",
                                         "until": datetime.fromtimestamp(time.time() + H).astimezone().isoformat()})
    h = four["h"]["viewer"]
    seen = requests.get(f"{four['base']}/alarms?state=all", headers=h, timeout=60)
    assert seen.ok and {a["id"] for a in seen.json()} == {four["alarm"]["zulu.ahu1"]}
    assert "Alpha" not in seen.text and "secret" not in seen.text and "won't fix" not in seen.text
    z = requests.get(f"{four['base']}/findings/{four['finding']['zulu.ahu1']}", headers=h, timeout=60).json()
    assert z["alarm_mutes"] == []
    assert requests.get(f"{four['base']}/morning?site={SITE['alpha']}", headers=h, timeout=60).status_code == 404
    m = requests.get(f"{four['base']}/morning", headers=h, timeout=60)
    assert m.ok and "won't fix" not in m.text and "AHU-1" not in m.text.replace("Zulu AHU-1", "")
    d = requests.get(f"{four['base']}/dashboards/{four['dash']}/data", headers=h, timeout=60).json()
    tiles = {t["data"]["kind"]: t["data"] for t in d["tiles"]}
    assert tiles["faults"]["accepted"]["faults"] == 0 and tiles["alarms"]["accepted"] == 0  # not even counted
    assert [r["equip_dis"] for r in tiles["faults"]["rows"]] == ["Zulu AHU-1"]


def test_wont_fix_and_snooze_read_the_same_in_a_browser(four):
    """tests/e2e/single_ui_state_carry.js: the words a person sees on Today, Alarms and the dashboard."""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    tz = fx.site_tz(four["app"], SITE["alpha"])
    day = (datetime.now(ZoneInfo(tz)).date() + timedelta(days=3)).isoformat()
    _post(four, f"/findings/{four['finding']['alpha.ahu1']}/wontfix", {"reason": WONTFIX})
    _post(four, f"/findings/{four['finding']['alpha.ahu2']}/snooze", {"until": day})
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_state_carry.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": four["base"], "PASS": PW, "DASH": four["dash"],
                                                   "WONTFIX": WONTFIX, "DAY": day,
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 7, r.stdout


def test_a_duplicate_is_no_decision_about_the_fault_it_stays_open_and_counted(four):
    """Review 1: closed as a duplicate, the finding it duplicates holds the fault: nothing is left out or set apart."""
    f1, f2, aid = four["finding"]["alpha.ahu1"], four["finding"]["alpha.ahu2"], four["alarm"]["alpha.ahu2"]
    before = _tile(_read(four), "faults")
    _post(four, f"/findings/{f2}/wontfix", {"reason": "duplicate", "duplicate_of": f"F-{fx.load(four['app'], f1)['number']}"})
    p = _read(four)
    ft = _tile(p, "faults")
    assert ft["accepted"]["faults"] == 0 and abs(ft["totals"]["hours"] - before["totals"]["hours"]) < 0.1
    assert [r["decided"] for r in ft["rows"] if r["equip_dis"] == "AHU-2"] == [None]
    a = p["alarms"][aid]
    assert not a["accepted"] and not a["set_aside"] and a["decided"] is None and a["severity"] == "warning"
    assert _tile(p, "alarms")["open"] == 3 and _tile(p, "alarms")["accepted"] == 0
    assert _unit(p, "AHU-2")["state"] != "accepted" and "won't fix" not in _unit(p, "AHU-2")["words"]


def test_a_unit_closed_as_wont_fix_is_counted_apart_and_every_count_adds_up(four):
    """Review 2: never counted healthy (or partly checked) where its words say what was decided."""
    from baler.single import findings_morning as fm
    from baler.single import unit_health

    _post(four, f"/findings/{four['finding']['alpha.ahu1']}/wontfix", {"reason": WONTFIX})
    p = _read(four)
    assert _unit(p, "AHU-1")["state"] == "accepted"
    hd = p["morning"]["health"]
    assert hd["accepted"] == 1 and sum(hd[k] for k, _w in fm.HEALTH_PARTS) == hd["units"]
    assert "1 closed as won't fix" in hd["words"]
    t = p["morning"]["totals"]
    assert t["accepted"] == 1 and sum(t[k] for k in unit_health.STATES) == t["units"]
    ft = _tile(p, "faults")
    assert ft["units"]["accepted"] == 1 and ft["judged_clean"] == ft["units"].get("healthy", 0)
    assert "1 closed as won't fix" in ft["units_words"]
    got = requests.get(f"{four['base']}/faults?range=pastWeek", headers=four["h"]["operator"], timeout=60).json()
    (alpha,) = [s for s in got["by_site"] if s["site_dis"] == "Alpha Campus"]
    assert alpha["units_accepted"] == 1 and alpha["judged_clean"] == alpha["units_healthy"]


def test_a_false_finding_is_set_aside_never_called_an_accepted_fault(four):
    """Review 3: its hours are left out, as an accepted fault's are, but it is said as what it is."""
    fid, aid = four["finding"]["alpha.ahu1"], four["alarm"]["alpha.ahu1"]
    _post(four, f"/findings/{fid}/wontfix", {"reason": fx.FALSE_FINDING})
    p = _read(four)
    words = "F-1 closed as a false finding (sensor or data); the rule still flags it"
    u = _unit(p, "AHU-1")
    assert u["words"].startswith(words) and "fault on now" not in u["words"] and "accepted" not in u["words"]
    a = p["alarms"][aid]
    assert a["set_aside"] and not a["accepted"] and a["decided"]["line"] == words
    ft = _tile(p, "faults")
    assert ft["accepted"]["faults"] == 1 and ft["accepted"]["words"].startswith(SAYS + " left out of")
    al = _tile(p, "alarms")
    assert (al["open"], al["accepted"], al["set_aside"]) == (2, 0, 1)


@pytest.mark.parametrize("reason", [WONTFIX, fx.FALSE_FINDING])
def test_a_wont_fix_unit_says_its_fault_is_on_only_while_judgeable_says_so(app, reason):  # noqa: F811 - fixtures
    """judgeable() (test_single_findings_judgeable): a day on, its data stopped, the unit never says the fault is on
    and is never Healthy: it is not judged, and says why."""
    from baler.single import findings_morning as fm

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "wontfix", {"reason": reason}, OPERATOR, now=NOW + 30)

    def unit(at):
        return next(u for u in fm.morning(app, ADMIN, SITE["alpha"], now=at, record=False)["units"]
                    if u["dis"] == "AHU-1")
    u = unit(NOW + 60)
    assert u["state"] == "accepted" and ("its fault on now" in u["words"] or "still flags it" in u["words"]), u
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):  # the unit reports; its flagged point stopped
        write(app, p, NOW, NOW + D + H)
    later = unit(NOW + D)
    assert later["state"] == "not_judged" and "not judged" in later["words"].lower(), later
    assert "on now" not in later["words"] and "still flags" not in later["words"] and "Healthy" not in later["words"]
