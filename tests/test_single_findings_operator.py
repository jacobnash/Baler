"""The operator cold run on b66f3f9 (results/accept/operator-b66f3f9/report.md), reproduced in our own test apps:
a fixed fault still on is one sentence (PERSISTS), a cleared one that returns RECURRED (item 1); every open rule
fault is held by a finding on Today, also on a database that had alarms before findings (item 2, OP-1); a dead
sensor or a finding raised by hand never makes a unit a fault (item 3, OP-6); Today is the building, the software
is one System line (item 4); snoozed findings marked in the list (item 5); the Fault history button never raises
a finding silently (item 6); finding numbers carry the site where a view spans sites (item 7); every time in
building time with its zone (item 8).

Written so that what is missing fails on an assertion, not on an import or a KeyError."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    OTHER,
    PW,
    SITE,
    D,
    H,
    _everything,
    alarm,
    app,
    only,
    rules_ran,
    uri,
    write,
)
from test_single_findings_judgeable import ADMIN, AHU1, _surface_texts
from test_single_findings_reading import _cells, _sheets

from baler.single import findings as fx
from baler.single import findings_morning as fm

SENTENCE = "Marked fixed 2026-12-23 12:00 EST; fault still showing on AHU-1 heating valve, not yet cleared"


def _fixed_still_on(app):  # noqa: F811 - fixtures
    """AHU-1's heating-and-cooling fault, open since NOW - 2 h, marked fixed at NOW (noon EST) while still on."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW)
    for p in AHU1:
        write(app, p, NOW, NOW + 6 * H)
    return fid


# ------------------------------------------------------------------ item 1: persists, recurred


def test_a_fault_on_from_before_the_fix_to_now_persists_in_one_sentence_everywhere(app):  # noqa: F811 - fixtures
    fid = _fixed_still_on(app)
    for t in (NOW + H, NOW + 2 * H, NOW + 3 * H):  # hourly checks: the fault never clears
        fx.sync(app, t)
    at = NOW + 3 * H + 60
    f = fx.load(app, fid)
    assert f["state"] == "fixed", f["state"]  # never reopened: the fault never cleared
    assert not [e for e in fx.history(app, fid) if e["action"] == "recurred"]
    p = fx.public(app, f, ADMIN, at, full=True)
    assert p["state_word"] == SENTENCE, p["state_word"]  # one sentence, no "Fault now" badge beside it
    assert (p["check_state"] or {}).get("days_clear", 0) == 0, p["check_state"]  # the clock never advanced
    assert not p["can_verify"]
    texts = _surface_texts(app, fid, at)
    bad = [k for k in ("list", "finding page", "today", "hand-off email", "hand-off link page", "export rows", "xlsx",
                       "pdf") if SENTENCE not in texts[k]]
    assert not bad, {k: texts[k][:400] for k in bad}
    today = json.loads(texts["today"])
    assert [(x.get("kind"), x.get("words")) for x in today["came_back"]] == [("still_on", SENTENCE)], today
    assert today["unit"][0]["words"] == SENTENCE, today["unit"]
    assert today["came_back"][0]["state_word"] == SENTENCE, today["came_back"]  # no "Fault now" or "Recurred" beside it


def test_a_persisting_fault_says_partial_detail_inside_its_one_sentence(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.dat", NOW - 2 * H)
    fid = _fixed_still_on(app)
    write(app, "alpha.ahu1.dat", NOW - 3 * D, NOW)  # DAT stops at NOW; the heating valve keeps reporting
    with app.pool.connection() as conn:
        from baler.single import history as hist

        hist.delete_point_range(conn, uri("alpha.ahu1.dat"), int(NOW * 1000), int((NOW + 7 * H) * 1000))
    fx.sync(app, NOW + 3 * H)
    p = fx.public(app, fx.load(app, fid), ADMIN, NOW + 3 * H)
    assert p["state_word"] == (SENTENCE + " (1 of 2 points; AHU-1 DAT not reporting since 2026-12-23 11:55 EST)"), \
        p["state_word"]
    assert fx.load(app, fid)["state"] == "fixed"


def test_a_fault_that_clears_for_a_check_after_the_fix_and_returns_is_recurred_never_partial_on(app):  # noqa: F811
    fid = _fixed_still_on(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE rule_id = 'r-hc'", (NOW + 30 * 60,))
    fx.sync(app, NOW + H)  # a check sees it clear
    fx.sync(app, NOW + 2 * H)
    assert fx.load(app, fid)["state"] == "fixed"
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 2.5 * H)  # and it returns
    fx.sync(app, NOW + 3 * H)
    f = fx.load(app, fid)
    p = fx.public(app, f, ADMIN, NOW + 3 * H)
    assert f["state"] == "recurred" and "Marked fixed" not in p["state_word"], (f["state"], p["state_word"])
    assert not p["judgeable"].get("persists") and not p["judgeable"].get("partial"), p["judgeable"]
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW + 3 * H, record=False)
    assert [(x["kind"], x["words"][:9]) for x in m["came_back"] if x["id"] == fid] == [("recurred", "Recurred:")], \
        m["came_back"]


# ------------------------------------------------------------------ item 2 (OP-1): alarms before findings


def _before_findings(app):  # noqa: F811 - fixtures
    """The database as it was before findings: its alarms, no findings tables, no findings meta."""
    from baler.single.db import Pool

    open_now = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)  # an open fault on a reporting unit
    open_bf = alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 3 * H, backfilled=1)  # open, from the rule replayed
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 10 * D, NOW - 9 * D)  # history
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 20 * D, NOW - 19 * D, backfilled=1)  # history, replayed
    with app.pool.connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'finding%'"
                                    ).fetchall():
            conn.execute(f"DROP TABLE {name}")
        conn.execute("DELETE FROM meta WHERE k LIKE 'findings%'")
    Pool(app.pool.path).close()  # the upgrade: the schema adds the findings tables
    return open_now, open_bf


def test_a_database_with_open_alarms_before_findings_gets_a_finding_for_each_open_fault(app):  # noqa: F811
    _before_findings(app)
    fx.sync(app, NOW)
    got = sorted((f["subject"], f["occurring"]) for f in fx.listing(app, _everything(), state="all", now=NOW))
    assert got == [(EQ["alpha.ahu1"], True), (EQ["alpha.ahu2"], True)], got  # history before is not back-filled
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    assert sorted(x["equip_dis"] for x in m["top"]) == ["AHU-1", "AHU-2"], m["top"]  # never "0 of 0"
    # and a fault after findings arrived, cleared before the next sync, is a finding as before
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW + 10 * 60, NOW + 20 * 60)
    write(app, "zulu.ahu1.dat", NOW, NOW + H)
    fx.sync(app, NOW + 30 * 60)
    assert [f["subject"] for f in fx.listing(app, _everything(), state="all", now=NOW + 30 * 60)
            if f["site"] == SITE["zulu"]] == [EQ["zulu.ahu1"]]


def test_every_open_rule_fault_on_a_reporting_unit_is_held_by_a_finding(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 3 * H, backfilled=1)  # open, from the rule replayed over history
    fx.sync(app, NOW)
    assert [f["subject"] for f in fx.listing(app, _everything(), state="open", now=NOW)] == [EQ["alpha.ahu2"]]


# ------------------------------------------------------------------ item 3 (OP-6): a dead sensor, a finding by hand


def _ahu1(app, at):  # noqa: F811 - fixtures
    return next(u for u in fm.morning(app, ADMIN, SITE["alpha"], at, record=False)["units"]
                if u["equip"] == EQ["alpha.ahu1"])


def test_a_finding_raised_on_a_dead_sensor_keeps_the_unit_not_judged(app):  # noqa: F811 - fixtures
    from baler.single import history as hist

    with app.pool.connection() as conn:  # AHU-1 DAT dies three hours before NOW; the rest report on
        hist.delete_point_range(conn, uri("alpha.ahu1.dat"), int((NOW - 3 * H) * 1000), int((NOW + 1) * 1000))
    alarm(app, "r-stale", "alpha.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    before = _ahu1(app, NOW)
    assert before["state"] == "not_judged", before
    f, created = fx.raise_finding(app, {"rule_id": "r-stale", "equip": "@" + EQ["alpha.ahu1"]}, OPERATOR,
                                  _everything(), now=NOW)
    assert created
    after = _ahu1(app, NOW)
    assert (after["state"], after["words"]) == (before["state"], before["words"]), (before, after)
    assert fx.load(app, f["id"])["kind"] == "data"  # a data-health fault is a data item: the System line's
    p = fx.public(app, fx.load(app, f["id"]), ADMIN, NOW)
    assert "Fault now" not in p["state_word"], p["state_word"]


def test_a_finding_raised_by_hand_is_never_healthy_and_never_a_rules_fault(app):  # noqa: F811 - fixtures
    # #403 rule 6: an open human complaint is not "healthy": the unit reads with that finding. It is no rule's
    # fault either (OP-6): its own part of the census, "open finding, raised by hand"
    fx.sync(app, NOW)
    before = _ahu1(app, NOW)
    assert before["state"] == "healthy", before
    totals = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)["totals"]
    f, _ = fx.raise_finding(app, {"equip": "@" + EQ["alpha.ahu1"], "title": "Belt squeals"}, OPERATOR, _everything(),
                            now=NOW)
    after = _ahu1(app, NOW)
    assert after["state"] == "open_finding", after
    assert after["words"] == f"Open finding F-{f['number']}, raised by hand (new; no rule judges it)", after
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    assert m["totals"] == {**totals, "healthy": totals["healthy"] - 1, "open_finding": totals["open_finding"] + 1}, (
        totals, m["totals"])
    assert m["totals"]["fault"] == 0, m["totals"]
    assert [x["id"] for x in m["top"]] == [f["id"]], m["top"]  # Today lists it among the findings, by hand


# ------------------------------------------------------------------ item 4: one System line


def test_today_is_the_building_and_the_software_is_one_system_line(app):  # noqa: F811 - fixtures
    from baler.single import history as hist

    with app.pool.connection() as conn:  # zulu's only point stops: a data item, as A6
        hist.delete_point_range(conn, uri("zulu.ahu1.dat"), int((NOW - 3 * H) * 1000), int((NOW + 1) * 1000))
    alarm(app, "r-stale", "alpha.ahu2.dat", NOW - H)
    fx.sync(app, NOW)
    data, _ = fx.raise_finding(app, {"rule_id": "r-stale", "equip": "@" + EQ["alpha.ahu2"]}, OPERATOR, _everything(),
                               now=NOW)
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    s = m.get("system") or {}
    assert s.get("count") == 1 and s.get("link") == "#findings/system?site=urn%3Aequip%3Ahaystack%3Asite%3Aalpha", s
    assert s.get("words", "").startswith("1 data or connection problem (not counted in the building's faults"), s
    assert [x["id"] for x in s.get("items", [])] == [data["id"]], s
    assert data["id"] not in [x["id"] for k in ("top", "action_now", "came_back") for x in m[k]]
    assert m["totals"]["fault"] == 0 and m["totals"]["units"] == 2, m["totals"]
    assert all(u.get("equip") for u in m["cant_vouch"]), m["cant_vouch"]  # units only
    listed = fx.listing(app, _everything(), state="open", now=NOW, kind="data")
    assert data["id"] in [f["id"] for f in listed] and all(f["kind"] == "data" for f in listed)


# ------------------------------------------------------------------ items 6, 7, 8 on the API and the exports


def test_a_fault_a_finding_holds_names_it_in_fault_history_and_raising_needs_a_call(app):  # noqa: F811 - fixtures
    from baler.single import faults

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    with app.pool.connection() as conn:  # a rule of a person's own (a rule pack's replay is found in history: #396)
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES ('r-own', 'Own rule', 'point', "
                     "'his.gt(0)', 0)")
    alarm(app, "r-own", "alpha.ahu2.dat", NOW - 30 * H, NOW - 29 * H, backfilled=1)  # history: no finding
    fx.sync(app, NOW)
    held = only(app, subject=EQ["alpha.ahu1"])
    rows = faults.public(faults.history(app, f"{time.strftime('%Y-%m-%d', time.gmtime(NOW - 3 * D))}.."
                                             f"{time.strftime('%Y-%m-%d', time.gmtime(NOW + D))}"))["rows"]
    mark = getattr(fx, "mark_held", None)
    assert mark is not None, "findings.mark_held() does not exist"
    mark(app, rows)
    by = {r["equip"].rsplit(":", 1)[-1]: r.get("finding") for r in rows}
    keys = ("id", "ref", "site_ref")
    assert {k: {x: v[x] for x in keys} if v else v for k, v in by.items()} == {
        "alpha.ahu1": {"id": held["id"], "ref": "F-1", "site_ref": "Alpha F-1"}, "alpha.ahu2": None}, by
    # #472: with the finding's own state words beside it, as the finding says them
    assert by["alpha.ahu1"]["state_word"] == fx.public(app, fx.load(app, held["id"]), None)["state_word"], by
    assert len(fx.listing(app, _everything(), state="all", now=NOW)) == 1  # nothing raised by looking


def test_findings_numbers_carry_the_site_where_a_view_spans_sites(app):  # noqa: F811 - fixtures
    from baler.single import findings_export as fe

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    got = sorted((f["ref"], f.get("site_ref")) for f in fx.listing(app, _everything(), state="all", now=NOW))
    assert got == [("F-1", "Alpha F-1"), ("F-1", "Zulu F-1")], got
    every = [r["cells"][0] for r in fe.model(app, ADMIN, None, "all", NOW)["rows"]]
    assert sorted(every) == ["Alpha F-1", "Zulu F-1"], every
    one = [r["cells"][0] for r in fe.model(app, ADMIN, SITE["alpha"], "all", NOW)["rows"]]
    assert one == ["F-1"], one  # a single-site view keeps F-1


TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?![\d:])(?!\s?(?:EST|EDT)\b)")
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def test_every_time_on_today_findings_the_hand_off_and_exports_is_building_time_with_its_zone(app):  # noqa: F811
    from baler.single import findings_export as fe

    fid = _fixed_still_on(app)
    fx.sync(app, NOW + H)
    at = NOW + H + 60
    texts = _surface_texts(app, fid, at)
    xlsx = _sheets(fe.build(app, ADMIN, SITE["alpha"], "all", at)[0])
    texts["xlsx evidence"] = "\n".join(" | ".join(r) for r in _cells(xlsx.get("Evidence data", "")))
    texts["xlsx history"] = "\n".join(" | ".join(r) for r in _cells(xlsx.get("History", "")))
    texts["today page"] = json.dumps(fm.morning(app, ADMIN, SITE["alpha"], at, record=False))
    assert "EST" in texts["xlsx evidence"], texts["xlsx evidence"][:400]
    bad = {k: (TIME.findall(v)[:3], ISO.findall(v)[:3]) for k, v in texts.items()
           if k not in ("xlsx", "xlsx not judged") and (TIME.search(v) or ISO.search(v))}
    assert not bad, bad


# ------------------------------------------------------------------ items 4 to 8 in a real browser


@pytest.fixture
def live(app):  # noqa: F811 - fixtures
    """A served app on real time: AHU-1 fixed while its fault is still on (PERSISTS), AHU-2 snoozed, a data item
    on AHU-2, a fault on Zulu (a second site's F-1), a past fault no finding holds."""
    from baler.single.app import make_server

    t = time.time()
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, t - 2 * D, t + 60)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                     "('r-cold', 'Discharge too cold', 'discharge', 'held(his.lt(50), 30)', 0, NULL)")
    rules_ran(app)
    alarm(app, "r-hc", "alpha.ahu1.hv", t - 3 * H)
    alarm(app, "r-hc", "alpha.ahu2.dat", t - 2 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", t - 2 * H)
    alarm(app, "r-cold", "alpha.ahu1.dat", t - 30 * H, t - 29 * H, backfilled=1)
    alarm(app, "r-stale", "alpha.ahu2.dat", t - H)
    fx.sync(app, t - 1.5 * H)  # raised before the fix is reported (an hour ago)
    got = {f["subject"]: f for f in fx.listing(app, _everything(), state="all", now=t)}
    a1, a2 = got[EQ["alpha.ahu1"]], got[EQ["alpha.ahu2"]]
    fx.act(app, a1["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=t - H)
    fx.sync(app, t)
    fx.act(app, a2["id"], "snooze", {"until": time.strftime("%Y-%m-%d", time.gmtime(t + 5 * D))}, OPERATOR, now=t)
    fx.raise_finding(app, {"rule_id": "r-stale", "equip": "@" + EQ["alpha.ahu2"]}, OPERATOR, _everything(), now=t)
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}", a1["id"]
    srv.shutdown()


def test_today_findings_and_fault_history_in_a_browser(live):
    """tests/e2e/single_ui_findings_operator.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base, persists = live  # noqa: F811 - fixtures
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_findings_operator.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "PERSISTS": str(persists),
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 26, r.stdout
    raised = [f for f in fx.listing(app, _everything(), state="all") if f["rule_id"] == "r-cold"]
    assert len(raised) == 1, raised  # one, after the confirm; none from the cancel


# ------------------------------------------------------------------ the review of 9571a65


def test_a_fault_replayed_over_history_that_began_after_the_fix_and_is_on_now_is_recurred(app):  # noqa: F811
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * H, NOW - 2 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW)
    for p in AHU1:
        write(app, p, NOW, NOW + 6 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 1.5 * H, backfilled=1)  # the rule replayed: on since after the fix
    fx.sync(app, NOW + 2 * H)
    assert fx.load(app, fid)["state"] == "recurred"
    p = fx.public(app, fx.load(app, fid), ADMIN, NOW + 2 * H)
    assert "Marked fixed" not in p["state_word"] and not p["judgeable"].get("persists"), p["state_word"]


def test_a_replayed_fault_after_the_fix_that_has_cleared_is_an_occurrence_not_a_recurrence(app):  # noqa: F811
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * H, NOW - 2 * H)
    fx.sync(app, NOW)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW)
    for p in AHU1:
        write(app, p, NOW, NOW + 6 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW + 1.5 * H, NOW + 1.7 * H, backfilled=1)  # replayed, cleared: history
    fx.sync(app, NOW + 2 * H)
    f = fx.load(app, fid)
    assert f["state"] == "fixed", f["state"]


def test_a_persisting_fault_whose_check_is_late_says_so_inside_its_sentence(app):  # noqa: F811 - fixtures
    fid = _fixed_still_on(app)
    fx.sync(app, NOW + H)
    p = fx.public(app, fx.load(app, fid), ADMIN, NOW + 6 * H)  # no hourly check since NOW + 1 h
    assert p["state_word"] == SENTENCE + " (not judged: not checked since 2026-12-23 13:00 EST)", p["state_word"]
    assert not p["can_verify"]


def test_the_persists_sentence_is_said_once_and_never_reworded(app):  # noqa: F811 - fixtures
    from baler.single import findings_export as fe
    from baler.single import findings_handoff as fh

    alarm(app, "r-hc", "alpha.ahu1.dat", NOW - 2 * H)
    fid = _fixed_still_on(app)
    from baler.single import history as hist

    with app.pool.connection() as conn:
        hist.delete_point_range(conn, uri("alpha.ahu1.dat"), int(NOW * 1000), int((NOW + 7 * H) * 1000))
    fx.sync(app, NOW + 3 * H)
    at = NOW + 3 * H + 60
    p = fx.public(app, fx.load(app, fid), ADMIN, at)
    assert p["state_word"].startswith(SENTENCE) and "still showing" not in p["sentence"], p["sentence"]
    page = fh.page(app, {"name": "Pat", "expires_at": at + D}, p, "t")
    assert page.count("fault still showing") == 1 and "since it was marked fixed" not in page, page
    mail = fh.text(app, fx.load(app, fid), None, "x", at + D, at)
    assert mail.count("fault still showing") == 1, mail
    cover = " ".join(fe.model(app, ADMIN, None, "all", at)["provisional"])
    assert "judged on part of" not in cover, cover  # its partial detail is inside its own sentence


def test_since_last_shift_is_the_building_too(app):  # noqa: F811 - fixtures
    alarm(app, "r-stale", "alpha.ahu2.dat", NOW - H)
    fx.sync(app, NOW)
    data, _ = fx.raise_finding(app, {"rule_id": "r-stale", "equip": "@" + EQ["alpha.ahu2"]}, OPERATOR, _everything(),
                               now=NOW)
    fx.act(app, data["id"], "ack", {}, OTHER, now=NOW + 60)
    fx.act(app, data["id"], "fixed", {"done": "rebooted the gateway"}, OTHER, now=NOW + 120)
    marks = fm.morning(app, ADMIN, SITE["alpha"], NOW + 180, record=False)["marks"]
    named = [x["id"] for k in ("came_back", "reported_fixed", "done_by_last_shift") for x in marks[k]]
    assert data["id"] not in named, marks


def test_site_short_names_tell_every_site_apart_and_a_failed_read_is_not_kept(app, monkeypatch):  # noqa: F811
    from test_single_findings import _rec, oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_rec("east", site=True, tz="Toronto", dis="Alpha Campus East"))], "site")
    names = {s: fx.site_short(app, f"urn:equip:haystack:site:{s}") for s in ("alpha", "zulu", "east")}
    assert names == {"alpha": "Alpha Campus", "zulu": "Zulu", "east": "Alpha Campus East"}, names
    app._site_short = None
    real = app.backend.read_filter

    def broken(*a, **k):
        raise RuntimeError("graph busy")
    monkeypatch.setattr(app.backend, "read_filter", broken)
    assert fx.site_short(app, SITE["alpha"]) == ""
    monkeypatch.setattr(app.backend, "read_filter", real)
    assert fx.site_short(app, SITE["alpha"]) == "Alpha Campus"  # the failure was not kept


def test_two_sites_of_one_name_have_short_names_apart(app):  # noqa: F811
    """The review's test_T4: a second "Alpha Campus" (and a shortName tag that says the same as another's)."""
    from test_single_findings import _rec, oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(_rec("alpha2", site=True, tz="Toronto", dis="Alpha Campus")),
                               oh.from_hayson(_rec("west", site=True, tz="Toronto", dis="West", shortName="Zulu"))],
                   "site")
    names = {s: fx.site_short(app, f"urn:equip:haystack:site:{s}") for s in ("alpha", "alpha2", "zulu", "west")}
    assert len({n.lower() for n in names.values()}) == 4, names
    assert names == {"alpha": "Alpha Campus (alpha)", "alpha2": "Alpha Campus (alpha2)", "zulu": "Zulu (zulu)",
                     "west": "Zulu (west)"}, names
    assert names == {s: fx.site_short(app, f"urn:equip:haystack:site:{s}") for s in names}  # the same every read
