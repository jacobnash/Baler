"""Today and the Findings list say what an operator needs (#489, #398, #389, #592): the data line names connections
stopped by hand and connectors that cannot run; an operator's list is the building with one System line, and every
data and connection item is named after the thing it is; plain words; the shift note lists what was done after it.
Each with a site-limited operator."""

from __future__ import annotations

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
    PW,
    SITE,
    D,
    H,
    alarm,
    app,
    rules_ran,
    write,
)

from baler.scope import EVERYTHING
from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}


def _operator(app, email, sites=None):  # noqa: F811 - fixtures
    u = app.accounts.create_user(email, PW, "operator", display_name=email.split("@")[0].title(), sites=sites)
    return {"role": "operator", "sub": u["id"], "email": email, "kind": "user"}


def _stopped(app, key, site, at, who="admin@example.com"):  # noqa: F811 - fixtures
    """A connection an admin stopped by hand (connectors' record of it), feeding equipment of `site`."""
    from baler import record_edit

    record_edit.create_record(app.store, "equip", f"urn:equip:fbf/local/{key}", {"dis": f"AHU {key}", "tags": {}}, site)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO connector_stopped (prefix, connection, ts, who) VALUES (?,?,?,?)",
                     (f"fbf/local/{key}", key, at, who))


# ------------------------------------------------------------------ #489


def test_todays_data_line_names_a_connection_stopped_by_hand_for_the_sites_the_reader_may_see(app):  # noqa: F811
    _stopped(app, "pier", SITE["alpha"], NOW - 2 * H)
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    s = m["system"]
    assert s["count"] == 0 and "nothing to look at" not in s["words"], s
    assert s["words"] == "AHU pier connection stopped by hand since 2026-12-23 10:00 EST", s
    assert s["connectors_link"] == "#connectors" and [n["state"] for n in s["notices"]] == ["stopped_by_hand"], s
    assert all(n["by"] is None for n in s["notices"])  # who stopped it is the Connectors page's
    # the other site is not fed by it: nothing there
    assert fm.morning(app, ADMIN, SITE["zulu"], NOW, record=False)["system"]["words"] == \
        "Data and connections: nothing to look at"
    # an operator limited to zulu never hears of alpha's connection; one limited to alpha does, with no link to a
    # page their account cannot open
    zulu = _operator(app, "zed@example.com", [SITE["zulu"]])
    got = fm.morning(app, zulu, None, NOW, record=False)
    assert got["site"] == SITE["zulu"] and "pier" not in str(got["system"]), got["system"]
    with pytest.raises(Exception, match="no such site"):
        fm.morning(app, zulu, SITE["alpha"], NOW, record=False)
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    s = fm.morning(app, alpha, SITE["alpha"], NOW, record=False)["system"]
    assert "AHU pier connection stopped by hand" in s["words"] and s["connectors_link"] is None, s


def test_todays_data_line_says_a_connector_that_cannot_run_and_never_nothing_when_unread(app, monkeypatch):  # noqa: F811
    from baler.single import connectors

    monkeypatch.setattr(connectors, "notices", lambda a, sites=None: [
        {"connector": "bacnet", "name": "BACnet", "sites": list(sites or []), "state": "driver_missing", "since": None,
         "by": None}])
    s = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)["system"]
    assert s["words"] == "BACnet cannot run: its driver is not installed", s

    def broken(a, sites=None):
        raise RuntimeError("no")

    monkeypatch.setattr(connectors, "notices", broken)
    s = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)["system"]
    assert "could not be read" in s["words"] and "nothing to look at" not in s["words"], s


# ------------------------------------------------------------------ #398


# every kind of data and connection item the code can make: (point, its name, what the item is called). A point's
# connection is the start of its id (findings.connector_of)
KINDS = [
    ("calc/53/alpha", "Daily energy", "Daily energy output for Alpha Campus"),
    ("derived/alpha/zone-comfort", "Zone comfort", "Daily energy and Zone comfort output for Alpha Campus"),
    ("derived/alpha/daily-energy", "Daily energy", None),
    ("computed/d7/load", "Plant load", "Plant load output for Alpha Campus"),
    ("weather/haystack-alpha/temp", "Alpha outside air temperature", "Weather for Alpha Campus"),
    ("fbf/local/ahu-7/sat", "AHU-7 supply air", "BACnet connection"),
    ("haystack/north-tower/p1", "North tower point", "North Tower connection"),
    ("opcua/plant/p1", "Plant point", "Plant OPC server connection"),
    ("snmp/ups/p1", "UPS point", "UPS room connection"),
]
# what an item must never be called by: an internal id or counter ("computed points 53", "derived connection d1",
# "weather connection haystack-alpha", "Windrow connection local", a counter after a word, an id or a path)
INTERNAL = re.compile(r"/|\burn:|[a-z] \d+$|\bconnection [\w.-]+$|computed points|derived connection|weather connection")


def _feeds(app, end=NOW - 2 * H, pts=KINDS):  # noqa: F811 - fixtures
    """Equipment on Alpha holding one point of each kind, every one stopped at `end`."""
    from baler import record_edit
    from baler.single import history as hist

    record_edit.create_record(app.store, "equip", "urn:equip:test/alpha-feeds", {"dis": "Feeds", "tags": {}},
                              SITE["alpha"])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO haystack_sources (id, name, url, username, password, point_filter, equip_filter, "
                     "since, schedule, created_at) VALUES ('s1', 'North Tower', 'http://x', 'u', 'p', 'point', 'equip', "
                     "'2026-01-01', 'hourly', 0)")
        for cid, kind, name, key in (("c1", "opcua", "Plant OPC server", "plant"), ("c2", "snmp", "UPS room", "ups")):
            conn.execute("INSERT INTO field_connections (id, kind, name, key, settings, schedule, enabled) VALUES "
                         "(?,?,?,?,'{}','hourly',1)", (cid, kind, name, key))
    for p, dis, _ in pts:
        record_edit.create_record(app.store, "point", f"urn:point:{p}", {"dis": dis, "tags": {"sensor": True}},
                                  "urn:equip:test/alpha-feeds")
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(f"urn:point:{p}", 1.0, int(t * 1000), None)
                                           for t in range(int(end - 3 * H), int(end), 300)])


def test_every_data_and_connection_item_is_named_after_the_thing_it_is(app, monkeypatch):  # noqa: F811 - fixtures
    _feeds(app)
    alarm(app, "r-stale", "alpha.ahu2.dat", NOW - H)  # and a rule's data item: named by its equipment and rule
    fx.sync(app, NOW)
    fx.raise_finding(app, {"rule_id": "r-stale", "equip": "@" + EQ["alpha.ahu2"]}, OPERATOR, EVERYTHING, now=NOW)
    items = fx.listing(app, EVERYTHING, state="all", now=NOW, kind="data")
    got = sorted(f["title"] for f in items)
    want = sorted({f"Not reporting: {t}" for _p, _d, t in KINDS if t} | {"AHU-2: Sensor not reporting"})
    assert got == want, got
    assert not [f["title"] for f in items if INTERNAL.search(f["title"].removeprefix("Not reporting: "))], got
    assert all(f["equip_dis"] == f["title"].removeprefix("Not reporting: ") for f in items if f["rule_id"] ==
               fx.NOT_REPORTING), items


def _store_old_name(app, fid):  # noqa: F811 - fixtures
    """As main stored it before #398."""
    with app.pool.connection() as conn:
        conn.execute("UPDATE findings SET title = 'Not reporting: computed points 53', equip_dis = 'computed points 53' "
                     "WHERE id = ?", (fid,))


def test_a_data_item_stored_under_an_internal_name_takes_its_name_at_the_next_sync(app):  # noqa: F811 - fixtures
    _feeds(app, pts=KINDS[:1])
    fx.sync(app, NOW)
    (f,) = fx.listing(app, EVERYTHING, state="all", now=NOW, kind="data")
    _store_old_name(app, f["id"])
    fx.sync(app, NOW + 60)
    (got,) = fx.listing(app, EVERYTHING, state="all", now=NOW + 60, kind="data")
    assert got["title"] == "Not reporting: Daily energy output for Alpha Campus", got["title"]
    # and one that has started reporting again (not occurring) too
    from baler.single import history as hist

    with app.pool.connection() as conn:
        hist.write_point_values(conn, [("urn:point:calc/53/alpha", 1.0, int((NOW + 170) * 1000), None)])
    fx.sync(app, NOW + 180)
    _store_old_name(app, f["id"])
    fx.sync(app, NOW + 240)
    (got,) = fx.listing(app, EVERYTHING, state="all", now=NOW + 240, kind="data")
    assert not got["occurring"] and got["title"] == "Not reporting: Daily energy output for Alpha Campus", got


def test_renaming_a_stored_data_item_is_written_in_the_findings_history_once(app):  # noqa: F811 - fixtures
    """#629: the finding's history says its data item took a new name, and from what; the next sync adds nothing."""
    _feeds(app, pts=KINDS[:1])
    fx.sync(app, NOW)
    (f,) = fx.listing(app, EVERYTHING, state="all", now=NOW, kind="data")
    _store_old_name(app, f["id"])
    fx.sync(app, NOW + 60)
    fx.sync(app, NOW + 120)
    said = [e for e in fx.history(app, f["id"]) if e["action"] == "renamed"]
    assert len(said) == 1 and said[0]["from"] == said[0]["to"] and said[0]["who_kind"] == "system"
    assert said[0]["note"] == ('the data item is now called "Daily energy output for Alpha Campus" '
                               '(it was "computed points 53")'), said[0]["note"]




def test_a_data_item_with_a_very_long_name_is_not_renamed_at_every_sync(app):  # noqa: F811 - fixtures
    """The stored title is cut at 300 characters: a longer name must not read as a new name each time."""
    long = ("Chilled water plant supply temperature reset " * 7).strip()
    _feeds(app, pts=[("calc/53/alpha", long, None)])
    for i in range(6):
        fx.sync(app, NOW + 60 * i)
    (f,) = fx.listing(app, EVERYTHING, state="all", now=NOW + 400, kind="data")
    assert len([e for e in fx.history(app, f["id"]) if e["action"] == "renamed"]) <= 1

def test_two_items_of_one_site_never_read_the_same_and_a_name_never_says_the_site_or_a_marker_twice(app):  # noqa: F811
    """The real install's case: two calculations' outputs both called "Zone comfort" (one calculation since gone),
    a point named with its site's name in front, and a script's outputs each marked "(Daily KPIs job, retired)"."""
    _feeds(app, pts=[("calc/53/alpha", "Zone comfort", None), ("calc/2/alpha", "Zone comfort", None),
                     ("calc/54/alpha", "Alpha Campus QA4 del A", None),
                     ("derived/alpha/zc", "Zone comfort (Daily KPIs job, retired)", None),
                     ("derived/alpha/de", "Daily energy (Daily KPIs job, retired)", None)])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO calcs (id, name, shape, version, enabled, created_at, created_by) VALUES "
                     "(53, 'Zone comfort', 'kpi', 1, 1, 0, 'admin@example.com')")
    fx.sync(app, NOW)
    fx.sync(app, NOW + 60)  # two of one name are told apart from the next sync
    got = sorted(f["title"].removeprefix("Not reporting: ") for f in fx.listing(app, EVERYTHING, state="all",
                                                                                now=NOW + 60, kind="data"))
    assert got == ["Daily energy and Zone comfort (Daily KPIs job, retired) output for Alpha Campus",
                   "QA4 del A output for Alpha Campus",
                   "Zone comfort output for Alpha Campus (calculation Zone comfort)",
                   "Zone comfort output for Alpha Campus (its calculation is gone)"], got
    assert not [t for t in got if INTERNAL.search(t)], got


def test_an_operators_findings_list_is_the_building_and_one_system_line_that_agrees_with_today(app):  # noqa: F811
    """The split is the page's (findings.js); what it splits: every finding of the caller's sites, kind on each, and
    the System line counts what Today counts (on now, open). An admin's list and the export keep every item."""
    from baler.single import findings_export as fe

    _feeds(app, pts=KINDS[:1])
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    fx.sync(app, NOW)
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    from baler.single import access

    rows = fx.listing(app, access.scope(app, alpha), state="open", now=NOW)
    sys_rows = [f for f in rows if f["kind"] == "data" and f["occurring"]]
    today = fm.morning(app, alpha, SITE["alpha"], NOW, record=False)["system"]
    assert len(sys_rows) == today["count"] == 1 and today["words"].startswith(SYSTEM_1), today
    assert [f["title"] for f in sys_rows] == ["Not reporting: Daily energy output for Alpha Campus"]
    assert {f["site"] for f in rows} == {SITE["alpha"]}
    zulu = _operator(app, "zed@example.com", [SITE["zulu"]])
    assert not [f for f in fx.listing(app, access.scope(app, zulu), state="open", now=NOW) if f["kind"] == "data"]
    every = [" | ".join(map(str, r["cells"])) for r in fe.model(app, ADMIN, None, "all", NOW)["rows"]]
    assert any("Daily energy output for Alpha Campus" in c for c in every), every  # never hidden from the export


# ------------------------------------------------------------------ #389

SYSTEM_1 = "1 data or connection problem (not counted in the building's faults or units)"
OLD_WORDS = ("found in history when findings started", "found in stored history when its rule pack was switched on",
             "Can't vouch for", "need a look", "needs a look", "costed before not costed")


@pytest.mark.parametrize(("old", "new"), [("found in history when findings started", fx.HISTORY),
                                          ("found in stored history when its rule pack was switched on", fx.REPLAYED)])
def test_a_finding_stored_with_the_old_history_words_reads_in_the_new_ones_everywhere(app, old, new):  # noqa: F811
    import json

    hv = "urn:point:haystack/site/alpha.ahu1.hv"
    aid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 30 * H, NOW - 29 * H, backfilled=1)
    fid = fx._create(app, site=SITE["alpha"], kind="rule", rule_id="r-hc", subject=EQ["alpha.ahu1"],
                     title="AHU-1: AHU heating and cooling at once", equip_dis="AHU-1", location="Alpha Campus",
                     cls="energy", first_seen=NOW - 30 * H, last_seen=NOW - 29 * H, occurring=False, actor=fx.SYSTEM,
                     now=NOW - 28 * H, flagged=[hv], occ=[(aid, hv, NOW - 30 * H, NOW - 30 * H, NOW - 29 * H)],
                     from_history=old)  # as main stored it
    f = fx.public(app, fx.load(app, fid), None, NOW)
    assert f["from_history"] == new and new in f["state_word"] and old not in f["state_word"], f["state_word"]
    listed = {x["id"]: x for x in fx.listing(app, EVERYTHING, state="all", now=NOW)}
    assert listed[fid]["from_history"] == new
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    m = fm.morning(app, alpha, SITE["alpha"], NOW, record=False)
    said = json.dumps({k: m[k] for k in ("top", "units", "marks", "top_of", "system")})
    assert new in said and not [w for w in OLD_WORDS if w in said], [w for w in OLD_WORDS if w in said]


def test_todays_words_are_plain(app):  # noqa: F811 - fixtures
    _feeds(app, pts=KINDS[:1])
    fx.sync(app, NOW)
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    assert m["system"]["words"] == SYSTEM_1, m["system"]
    rule = m["top_of"]["rule"]
    assert "not costed" not in rule and "never capped" not in rule and rule.startswith("safety findings first"), rule
    assert (fx.HISTORY, fx.REPLAYED) == ("found in past readings when findings were first set up",
                                         "found in past readings when its checks were switched on")


# ------------------------------------------------------------------ #592


def test_a_shift_note_lists_actions_taken_before_it_and_after_it_until_the_next_note(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H)
    alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 5 * H)
    fx.sync(app, NOW - 4 * H)
    a1 = next(f for f in fx.listing(app, EVERYTHING, state="all", now=NOW) if f["subject"] == EQ["alpha.ahu1"])
    a2 = next(f for f in fx.listing(app, EVERYTHING, state="all", now=NOW) if f["subject"] == EQ["alpha.ahu2"])
    olive = _operator(app, "olive@example.com", [SITE["alpha"]])
    me = fx.actor_of(app, olive)
    # action, then note: listed with it, as before
    fx.act(app, a1["id"], "ack", {}, me, now=NOW - 3 * H)
    first = fm.add_note(app, olive, SITE["alpha"], "AHU-1 acked, Acme at 10", now=NOW - 2.5 * H)
    assert [(d["ref"], d["action"]) for d in first["done"]] == [("F-1", "acknowledged")] and first["after"] == []
    # note, then action: the next shift still sees it, under the note, with its time on the site's clock
    fx.act(app, a2["id"], "snooze", {"until": "2026-12-30"}, me, now=NOW - 2 * H)
    oscar = _operator(app, "oscar@example.com", [SITE["alpha"]])  # the next shift, limited to the same site
    (n,) = fm.morning(app, oscar, SITE["alpha"], NOW, record=False)["notes"]
    assert [(d["ref"], d["action"]) for d in n["done"]] == [("F-1", "acknowledged")], n
    assert [(d["ref"], d["action"], d["at_local"]) for d in n["after"]] == [("F-2", "snoozed", "2026-12-23 10:00 EST")], n
    assert [x["after"] for x in fm.notes(app, SITE["alpha"], "America/Toronto", NOW)] == [n["after"]]
    # it goes on until the next note left here (the next shift's); what she did after that is not this note's
    fm.add_note(app, oscar, SITE["alpha"], "taking over", now=NOW - H)
    fx.act(app, a1["id"], "assign", {"owner_name": "Acme", "owner_email": "acme@example.com"}, me, now=NOW - 0.5 * H)
    got = {x["text"]: x for x in fm.morning(app, oscar, SITE["alpha"], NOW, record=False)["notes"]}
    assert [d["action"] for d in got["AHU-1 acked, Acme at 10"]["after"]] == ["snoozed"], got
    assert got["taking over"]["after"] == []  # Oscar's own: he did nothing after it
    # and never more than 16 hours after it
    fx.act(app, a1["id"], "fixed", {"done": "x"}, fx.actor_of(app, oscar), now=NOW + 17 * H)
    assert fm.morning(app, oscar, SITE["alpha"], NOW + 18 * H, record=False)["notes"][0]["after"] == []
    # notes stay per site: an operator of another site sees none of these
    zed = _operator(app, "zed@example.com", [SITE["zulu"]])
    assert fm.morning(app, zed, None, NOW, record=False)["notes"] == []


# ------------------------------------------------------------------ in a real browser, as an operator


@pytest.fixture
def live(app):  # noqa: F811 - fixtures
    """A served app on real time, Alpha first: a connection stopped by hand on Alpha; an operator of every site."""
    from baler.single.app import make_server

    t = time.time()
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, t - 2 * D, t + 60)
    rules_ran(app, t - 3 * D, t + D)
    _stopped(app, "pier", SITE["alpha"], t - 2 * H)
    _feeds(app, end=t - 2 * H, pts=KINDS[:1])  # a calc's output on Alpha stopped: one data item
    alarm(app, "r-hc", "alpha.ahu1.hv", t - 3 * H)  # and a building fault
    fx.sync(app, t)
    dat = "urn:point:haystack/site/alpha.ahu2.dat"  # and a fault on AHU-2 a rule pack's replay found in the past
    aid = alarm(app, "r-hc", "alpha.ahu2.dat", t - 30 * H, t - 29 * H, backfilled=1)
    app.past_id = fx._create(app, site=SITE["alpha"], kind="rule", rule_id="r-hc", subject=EQ["alpha.ahu2"],
                             title="AHU-2: AHU heating and cooling at once", equip_dis="AHU-2", location="Alpha Campus",
                             cls="energy", first_seen=t - 30 * H, last_seen=t - 29 * H, occurring=False,
                             actor=fx.SYSTEM, now=t - 28 * H, flagged=[dat],
                             occ=[(aid, dat, t - 30 * H, t - 30 * H, t - 29 * H)], from_history=fx.REPLAYED)
    _operator(app, "operator@example.com")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_today_and_the_findings_list_as_an_operator_in_a_browser(live):
    """tests/e2e/single_ui_today_lists.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base = live  # noqa: F811 - fixtures
    ahu1 = next(f for f in fx.listing(app, EVERYTHING, state="all") if f["subject"] == EQ["alpha.ahu1"])
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_today_lists.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "SYSTEM_1": SYSTEM_1,
                                                   "FINDING": str(ahu1["id"]), "PAST": str(app.past_id),
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 21, r.stdout
    (note,) = fm.notes(app, SITE["alpha"], "America/Toronto")
    assert note["text"] == "<b>Acme</b> due at 10" and [d["action"] for d in note["after"]] == ["acknowledged"], note
