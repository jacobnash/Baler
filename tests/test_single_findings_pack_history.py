"""#396: the faults a rule pack's replay finds in a site's stored history are findings, on a fresh install as on
an upgraded one: marked found in history, saying whether each is on now, each fault once however often the
history is replayed, never a notification, never "new", never reopening or overwriting what a person did. Each
test names what it holds."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from test_single_findings_history import ADMIN, FINDINGS_TABLES, _rule_findings, _target
from test_single_rule_packs import U, dataset

from baler.single import findings as fx
from baler.single import findings_morning as fm
from baler.single import notify

# the readings end at R0, the last 15-minute step before the file was loaded: never more than 15 minutes (and the
# file's run) before the live rules look, whatever the time of day (no test here depends on the wall clock)
R0 = float(int(time.time()) // 900 * 900)
H = 3600


def _series(rows, point, value_at, unit=None):
    """A point's readings every 15 minutes over the 12 hours to R0."""
    t = datetime.fromtimestamp(R0 - 12 * H, UTC)
    while t.timestamp() <= R0:
        rows.append((U + point, value_at(t), t, unit))
        t += timedelta(minutes=15)
AHU = "urn:equip:haystack:site:s1.ahu1"
SITE1 = "urn:equip:haystack:site:s1"
HC = "ahu_heat_cool"
OPERATOR = {"role": "operator", "sub": "op@example.com", "email": "op@example.com"}


def _app(path, monkeypatch, sent):
    from baler.haystack_import import import_records
    from baler.single.app import App

    monkeypatch.setattr(notify, "deliver", lambda t, ev, a: (sent.append((a["id"], t["name"], ev)), (True, None))[1])
    app = App(path, graph_in_memory=True)
    recs = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, [r for r in recs if r["id"].id == "s1" or getattr(r.get("siteRef"), "id", None) == "s1"],
                   "site")
    return app


def _fight(app, *spans):
    """Heating and cooling at once on s1's AHU-1 over each (start, end) (the readings run to the tests' hour)."""
    from baler.single import history as hist

    rows: list = []
    _series(rows, "s1.ahu1.hcv", lambda t: 40.0 if any(a <= t.timestamp() < b for a, b in spans) else 0.0, "%")
    _series(rows, "s1.ahu1.ccv", lambda t: 40.0, "%")
    _series(rows, "s1.ahu1.sfs", lambda t: True)  # its fan running: judged
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A fresh install: a site with its history, a notify target that wants everything (opens and clears), no
    rules yet. deliver() is recorded, never sent."""
    sent: list = []
    app = _app(tmp_path, monkeypatch, sent)
    _target(app, "ops hook", R0 - 3 * 86400, on_clear=True)
    yield app, sent
    app.close()


def _settle(app, at=None):
    """The rules' live pass (judged now: #403), then the next sync and notify passes."""
    from baler.single import alarms

    alarms.evaluate_all(app)
    at = at or time.time()
    for t in (at, at + 60, at + 120):
        fx.sync(app, t)
        notify.dispatch(app, t)
    return _rule_findings(app, at + 120)


def _quiet(app, sent):
    assert sent == []
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM notify_log").fetchone()[0] == 0


def _one(fs):
    assert len(fs) == 1, fs
    return next(iter(fs.values()))


def _shape(fs):
    """What a person reads of each finding: unit, when, how often, whether on now, and found in history."""
    return sorted((f["subject"], f["first_seen"], f["last_seen"], f["occurrences"], f["occurring"], f["state"],
                   f["from_history"]) for f in fs.values())


def test_a_fresh_install_shows_the_fault_its_history_holds_as_a_finding_found_in_history_silently(fresh):
    """The issue's test: history with a fault, a rule pack switched on, a finding; nobody notified."""
    from baler.single import rule_packs

    app, sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    r = rule_packs.apply(app, [HC], backfill_days=1)
    assert r["rules"][0]["stored"] == 1
    f = _one(_settle(app))
    assert f["subject"] == AHU and f["from_history"] == fx.REPLAYED
    assert not f["occurring"] and f["state"] == "new"
    # #472: when it ended (its timeline's end, in the site's clock)
    assert f["state_word"] == f"Stopped {fx.local(f['timeline']['end'], f['tz'])} ({fx.REPLAYED})", f["state_word"]
    assert f["occurrences"] == 1 and f["first_seen"] < f["last_seen"] <= R0 - 6 * H + 900
    page = fx.public(app, fx.load(app, f["id"]), ADMIN, time.time(), full=True)
    assert page["history"][0]["note"] == fx.REPLAYED and page["from_history"] == fx.REPLAYED
    _quiet(app, sent)
    # the morning view: its own line, never "new", and the unit is a fault earlier, not now (its other points
    # reporting too, so the unit is judged)
    from baler.single import history as hist

    rows: list = []
    for u, (e, _s) in fx._point_map(app).items():
        if e == AHU and not u.endswith(("hcv", "ccv", "sfs")):
            _series(rows, u.rsplit("/", 1)[-1].replace("~2F", "/").rsplit("/", 1)[-1], lambda t: 0.0)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    _settle(app)
    m = fm.morning(app, ADMIN, SITE1, time.time() + 180, record=False)
    assert [x["id"] for x in m["marks"]["found_in_history"]] == [f["id"]]
    assert m["marks"]["new"] == []
    assert all(not x["new"] for x in m["top"])
    unit = next(u for u in m["units"] if u["equip"] == AHU)
    assert unit["state"] == "fault_earlier" and unit["words"] == f"Fault earlier, not now ({fx.REPLAYED})", unit
    assert unit["from_history"]  # the census says the count grew from stored history


def test_a_fault_in_history_still_on_now_is_one_finding_found_in_history_and_on_now(fresh):
    from baler.single import alarms, rule_packs

    app, sent = fresh
    _fight(app, (R0 - 3 * H, R0 + 2 * H))  # on through the last reading
    rule_packs.apply(app, [HC], backfill_days=1)
    fx.sync(app, time.time())  # the sync before the live rule has looked
    alarms.evaluate_all(app)  # the live rule: the same fault, open now
    f = _one(_settle(app))
    assert f["occurring"] and f["state_word"].startswith("Fault now")
    assert f["first_seen"] <= R0 - 2 * H  # it began where the replay found it, not when the live rule looked
    assert f["occurrences"] == 1  # one fault: the replayed stretch and the live alarm it runs into
    assert f.get("from_history") and f["from_history"] == fx.REPLAYED
    # the live alarm is today's event (notified as every live fault is); nothing for the replayed stretch
    with app.pool.connection() as conn:
        live = {a for (a,) in conn.execute("SELECT id FROM alarms WHERE backfilled = 0")}
    assert sent and {s[0] for s in sent} <= live


def test_the_live_rule_first_then_the_replayed_stretch_is_still_one_finding(fresh):
    from baler.single import alarms, rule_packs

    app, _sent = fresh
    _fight(app, (R0 - 3 * H, R0 + 2 * H))
    rule_packs.apply(app, [HC], backfill_days=1)
    alarms.evaluate_all(app)  # the live rule opens it before any sync
    f = _one(_settle(app))
    assert f["occurring"] and f["occurrences"] == 1
    assert f["first_seen"] <= R0 - 2 * H
    assert f.get("from_history") and f["from_history"] == fx.REPLAYED


def test_replaying_the_history_again_never_adds_a_finding_or_a_period_twice(fresh):
    from baler.single import alarms, rule_packs

    app, sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule_packs.apply(app, [HC], backfill_days=1)
    first = _settle(app)
    assert len(first) == 1
    rule_packs.apply(app, [HC], backfill_days=1)  # the pack switched on again
    rule_packs.apply(app, [HC], backfill_days=7 / 24)  # a window starting inside the fault: a shorter stretch
    rule = next(r for r in alarms.rules(app) if r.get("pack_rule") == HC)
    alarms.backfill(app, rule, R0 - 86400, R0, step_s=900, site="s1")  # a site's catch-up, a replay by hand
    with app.pool.connection() as conn:  # the pack switched off and on
        conn.execute("UPDATE rules SET enabled = 0 WHERE id = ?", (rule["id"],))
    fx.sync(app, time.time() + 200)
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 1 WHERE id = ?", (rule["id"],))
    rule_packs.apply(app, [HC], backfill_days=1)
    assert _shape(_settle(app)) == _shape(first)
    _quiet(app, sent)


def test_a_rule_deleted_and_switched_on_again_adds_to_the_same_finding(fresh):
    from baler.single import rule_packs

    app, _sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    r = rule_packs.apply(app, [HC], backfill_days=1)
    first = _settle(app)
    with app.pool.connection() as conn:  # what DELETE /rules/<id> does
        conn.execute("DELETE FROM rules WHERE id = ?", (r["rules"][0]["rule_id"],))
    rule_packs.apply(app, [HC], backfill_days=1)
    again = _settle(app)
    assert len(again) == 1 and _shape(again) == _shape(first)


@pytest.mark.parametrize("step", ["assign", "wontfix", "fixed"])
def test_a_replay_never_changes_what_a_person_did(fresh, step):
    from baler.single import rule_packs

    app, sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule_packs.apply(app, [HC], backfill_days=1)
    f = _one(_settle(app))
    req = {"assign": {"owner_name": "Pat", "owner_email": "pat@example.com", "note": "Pat looks Monday"},
           "wontfix": {"reason": "accepted by owner", "note": "known; replaced in spring"},
           "fixed": {"done": "valve actuator replaced", "note": "actuator"}}[step]
    t = time.time()
    fx.act(app, f["id"], step, req, fx.actor_of(app, OPERATOR), now=t + 400)
    before = fx.load(app, f["id"])
    events = fx.history(app, f["id"])
    rule_packs.apply(app, [HC], backfill_days=1)  # the same history, rewritten under new alarm ids
    fx.sync(app, t + 500)
    after = fx.load(app, f["id"])
    keep = ("state", "owner_name", "owner_email", "fixed_at", "occurrences", "silent", "recurrences", "first_seen",
            "last_seen")
    assert {k: after[k] for k in keep} == {k: before[k] for k in keep}
    assert [(e["action"], e["note"]) for e in fx.history(app, f["id"])] == [(e["action"], e["note"]) for e in events]
    assert len(_rule_findings(app, t + 500)) == 1
    _quiet(app, sent)


def test_a_period_found_in_history_after_a_fix_never_reopens_it(fresh):
    """A finding marked fixed; a later replay finds an earlier stretch the first one never saw (more history
    imported): it is held, never a recurrence, nobody told."""
    from baler.single import rule_packs

    app, sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule_packs.apply(app, [HC], backfill_days=1)
    f = _one(_settle(app))
    t, before_first = time.time(), f["first_seen"]
    fx.act(app, f["id"], "fixed", {"done": "valve replaced"}, fx.actor_of(app, OPERATOR), now=t + 400)
    _fight(app, (R0 - 11 * H, R0 - 10 * H), (R0 - 8 * H, R0 - 6 * H))  # history corrected: a stretch earlier
    rule_packs.apply(app, [HC], backfill_days=1)
    out = fx.sync(app, t + 500)
    after = fx.load(app, f["id"])
    assert out["recurred"] == 0 and after["state"] == "fixed" and after["recurrences"] == 0
    assert after["occurrences"] == 2 and after["first_seen"] < before_first  # it began earlier than thought
    said = fx.history(app, f["id"])[-1]
    assert said["action"] == "history" and "first seen moved" in said["note"], said
    _quiet(app, sent)


def _drop_findings(path):
    """The database as it was before findings shipped (test_single_findings_history.arrived)."""
    c = sqlite3.connect(path / "baler.db")
    for t in FINDINGS_TABLES:
        c.execute(f"DROP TABLE IF EXISTS {t}")
    c.execute("DELETE FROM meta WHERE k LIKE 'findings_%' OR k = 'snapshot_links_from'")
    c.commit()
    c.close()


def test_a_fresh_install_and_one_that_got_findings_later_hold_the_same_findings(tmp_path, monkeypatch):
    """The same site, history and pack: (a) switched on with findings there (fresh); (b) switched on before
    findings existed, findings arriving later (db.Pool's findings_from_alarm); (c) switched on with findings
    there but by a version that passed over the replayed periods (an upgraded install)."""
    from baler.single import rule_packs

    got = {}
    for path in ("a", "b", "c"):
        sent: list = []
        app = _app(tmp_path / path, monkeypatch, sent)
        _fight(app, (R0 - 8 * H, R0 - 6 * H))
        with app.pool.connection() as conn:  # and an earlier fault on the other AHU, older than the window
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled, "
                         "inputs_valid) VALUES ('x', 'urn:point:haystack/site/s1.ahu1.hcv', 'm', 'warning', ?, ?, 0, 1)",
                         (R0 - 90 * 86400, R0 - 89 * 86400))
        rule_packs.apply(app, [HC], backfill_days=1)
        if path == "b":
            app.close()
            _drop_findings(tmp_path / path)
            app = _app(tmp_path / path, monkeypatch, sent)
            with app.pool.connection() as conn:
                assert conn.execute("SELECT 1 FROM meta WHERE k = 'findings_from_alarm'").fetchone()
        if path == "c":
            with app.pool.connection() as conn:  # a sync from before #396 read them and passed over them
                conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_alarm_seen', "
                             "(SELECT max(id) FROM alarms))")
        got[path] = _shape(_settle(app))
        assert len(got[path]) == 1
        _quiet(app, sent)
        app.close()
    assert got["a"] == got["b"] == got["c"]


# ------------------------------------------------------------------ review of 0669bab

HCV = "urn:point:haystack/site/s1.ahu1.hcv"


def _units_reporting(app):
    """Every other point of AHU-1 reporting too, so the unit is judged (the census)."""
    from baler.single import history as hist

    rows: list = []
    for u, (e, _s) in fx._point_map(app).items():
        if e == AHU and not u.endswith(("hcv", "ccv", "sfs")):
            _series(rows, u.rsplit("/", 1)[-1].replace("~2F", "/").rsplit("/", 1)[-1], lambda t: 0.0)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)


def _pack_rule(app):
    """The pack's rule, switched on without a replay (the tests write its periods themselves)."""
    from baler.single import alarms, rule_packs

    rule_packs.apply(app, [HC], backfill_days=0)
    return next(r for r in alarms.rules(app) if r.get("pack_rule") == HC)


def _period(app, rule_id, a, b, backfilled=1):
    """A period of the rule on AHU-1's heating valve, judged on valid inputs (a replay's row, or a live one)."""
    with app.pool.connection() as conn:
        return conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
                            "backfilled, inputs_valid) VALUES (?, ?, 'm', 'warning', ?, ?, ?, 1) RETURNING id",
                            (rule_id, HCV, a, b, backfilled)).fetchone()[0]


def _occurrences(app, fid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT alarm_id, opened_at, ended FROM finding_occurrences WHERE finding_id = ? "
                            "ORDER BY opened_at", (fid,)).fetchall()


def test_a_pack_rule_deleted_and_switched_on_again_while_its_fault_is_on_is_judged_by_the_new_rule(fresh):
    """H1: the finding follows its pack rule. Judged by the rule now on ("Fault now", never "deleted"), says so in
    its history, and the one continuous fault is one occurrence: the deleted rule's alarm still open (it can never
    clear: nothing judges it) ends where the new rule took over."""
    from baler.single import rule_packs

    app, _sent = fresh
    _fight(app, (R0 - 3 * H, R0 + 2 * H))
    _units_reporting(app)
    r = rule_packs.apply(app, [HC], backfill_days=1)
    f = _one(_settle(app))
    assert f["state_word"].startswith("Fault now") and f["occurrences"] == 1
    old = r["rules"][0]["rule_id"]
    with app.pool.connection() as conn:  # what DELETE /rules/<id> does
        conn.execute("DELETE FROM rules WHERE id = ?", (old,))
    new = rule_packs.apply(app, [HC], backfill_days=1)["rules"][0]["rule_id"]
    g = _one(_settle(app))
    assert g["id"] == f["id"] and g["rule_id"] == new
    assert g["state_word"].startswith("Fault now"), g["state_word"]
    assert g["occurring"] and g["occurrences"] == 1 and g["first_seen"] == f["first_seen"]
    said = [e for e in fx.history(app, g["id"]) if e["action"] == "rule"]
    assert len(said) == 1 and "its rule was switched on again" in said[0]["note"], said
    with app.pool.connection() as conn:  # the deleted rule's alarm stays open (as before); its occurrence ended
        gone = conn.execute("SELECT o.ended FROM finding_occurrences o JOIN alarms a ON a.id = o.alarm_id WHERE "
                            "o.finding_id = ? AND a.rule_id = ? AND a.cleared_at IS NULL", (g["id"], old)).fetchall()
        assert gone and all(e is not None for (e,) in gone)
    # the unit census: a fault now on that unit, judged
    m = fm.morning(app, ADMIN, SITE1, time.time() + 180, record=False)
    unit = next(u for u in m["units"] if u["equip"] == AHU)
    assert unit["state"] == "fault", unit
    # its rule changes only that way: never to a rule that is not its pack rule's, never while its rule exists
    with app.pool.connection() as conn:
        for rid in (old, "r-other"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE findings SET rule_id = ? WHERE id = ?", (rid, g["id"]))
    # a sync later changes nothing more
    fx.sync(app, time.time() + 600)
    assert fx.load(app, g["id"])["occurrences"] == 1
    assert len([e for e in fx.history(app, g["id"]) if e["action"] == "rule"]) == 1


def test_raising_a_finding_by_hand_after_its_pack_rule_was_switched_on_again_gives_the_one_there(fresh):
    from baler.single import access, rule_packs

    app, _sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    r = rule_packs.apply(app, [HC], backfill_days=1)
    f = _one(_settle(app))
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rules WHERE id = ?", (r["rules"][0]["rule_id"],))
    new = rule_packs.apply(app, [HC], backfill_days=1)["rules"][0]["rule_id"]
    got, created = fx.raise_finding(app, {"rule_id": new, "equip": AHU}, fx.actor_of(app, OPERATOR),
                                    access.scope(app, ADMIN))
    assert not created and got["id"] == f["id"] and got["rule_id"] == new
    assert len(_settle(app)) == 1


def test_an_upgrade_fills_the_pack_rule_of_findings_raised_before_it_was_kept(tmp_path, monkeypatch):
    from baler.single import rule_packs

    sent: list = []
    app = _app(tmp_path, monkeypatch, sent)
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule = rule_packs.apply(app, [HC], backfill_days=1)["rules"][0]["rule_id"]
    f = _one(_settle(app))
    with app.pool.connection() as conn:  # as a release before #396 left it
        conn.execute("UPDATE findings SET pack_rule = NULL")
    app.close()
    for _ in range(2):  # opened again, and again: the same
        app = _app(tmp_path, monkeypatch, sent)
        with app.pool.connection() as conn:
            assert conn.execute("SELECT rule_id, pack_rule FROM findings WHERE id = ?", (f["id"],)).fetchone() == (
                rule, HC)
        app.close()


def test_a_later_replay_that_finds_a_period_longer_widens_the_one_held(fresh):
    """H2: a period found again reaching earlier and later (a later replay over more history, a site's catch-up
    after older readings were imported) widens the occurrence: first seen moves earlier, its history says so, its
    cost and evidence are read over the new window. One occurrence, never a recurrence, never notified."""
    from baler.single import alarms

    app, sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule = _pack_rule(app)
    alarms.backfill(app, rule, R0 - 7 * H, R0 - 6.5 * H, step_s=900)  # a replay over a part of it
    f = _one(_settle(app))
    with app.pool.connection() as conn:
        a0, e0 = conn.execute("SELECT opened_at, cleared_at FROM alarms WHERE backfilled = 1").fetchone()
    assert f["first_seen"] == a0 and f["occurrences"] == 1 and a0 > R0 - 8 * H
    alarms.backfill(app, rule, R0 - 86400, time.time(), step_s=900)  # the whole of it
    with app.pool.connection() as conn:
        a1, e1 = conn.execute("SELECT opened_at, cleared_at FROM alarms WHERE backfilled = 1").fetchone()
    assert a1 < a0 and e1 > e0
    fx.sync(app, time.time() + 300)
    g = fx.load(app, f["id"])
    assert g["first_seen"] == a1 and g["occurrences"] == 1 and g["recurrences"] == 0 and g["state"] == "new"
    assert [(o[1], o[2]) for o in _occurrences(app, g["id"])] == [(a1, e1)]
    said = fx.history(app, g["id"])[-1]
    assert said["action"] == "history" and "found longer" in said["note"] and "first seen moved" in said["note"]
    page = fx.public(app, g, ADMIN, time.time(), full=True)
    snap = next(s for s in page["snapshots"] if s["kind"] == "history")
    assert snap["window"]["start"] < a1 and page["cost"] == snap["cost"]
    # found again as it is now: nothing more
    alarms.backfill(app, rule, R0 - 86400, time.time(), step_s=900)
    fx.sync(app, time.time() + 400)
    assert fx.history(app, g["id"])[-1]["id"] == said["id"]
    _quiet(app, sent)


@pytest.mark.parametrize("gap", [900, 901])
def test_two_periods_the_same_distance_apart_are_one_fault_or_two_whether_in_one_replay_or_two(tmp_path, monkeypatch,
                                                                                             gap):
    """M3: periods of one point TOUCH_S apart are one fault, a second more are two: the same answer whether both
    came in one replay or the second in a later one (which writes the first again under a new id)."""
    assert fx.TOUCH_S == 900
    got = {}
    for way in ("one", "two"):
        sent: list = []
        app = _app(tmp_path / way, monkeypatch, sent)
        rule = _pack_rule(app)["id"]
        a, b = R0 - 10 * H, R0 - 9 * H
        if way == "two":
            first = _period(app, rule, a, b)
            fx.sync(app, time.time())
            with app.pool.connection() as conn:  # the next replay replaces its rows
                conn.execute("DELETE FROM alarms WHERE id = ?", (first,))
        _period(app, rule, a, b)
        _period(app, rule, b + gap, b + gap + H)
        fx.sync(app, time.time() + 60)
        f = _one(_rule_findings(app, time.time() + 60))
        got[way] = (f["occurrences"], f["first_seen"], f["last_seen"])
        app.close()
    assert got["one"] == got["two"]
    assert got["one"][0] == (1 if gap <= fx.TOUCH_S else 2)


def test_a_fault_on_where_a_replay_stopped_is_one_with_the_live_one_however_long_the_switch_on_took(fresh):
    """M2: rule_packs.apply fixes its end once and replays rule after rule; the live rule first looks once the
    switch-on is done. A period still on where its replay stopped joins the live fault the rule's first run opens,
    20 minutes later as one second later."""
    from baler.single import alarms

    app, _sent = fresh
    _fight(app, (R0 - 3 * H, R0 + 2 * H))
    rule = _pack_rule(app)
    end = time.time() - 1200  # a switch-on that fixed its end (the present) when it began, 20 minutes ago
    alarms.backfill(app, rule, R0 - 86400, end, step_s=900, present=True)
    alarms.replays_done(app, [rule["id"]], end)  # and is done now
    fx.sync(app, time.time())  # the sync before the live rule looked: found in history
    f = _one(_settle(app))
    assert f["occurring"] and f["occurrences"] == 1 and f["first_seen"] <= R0 - 2 * H
    assert f["from_history"] == fx.REPLAYED and f["state_word"].startswith("Fault now")
    with app.pool.connection() as conn:  # its end is the replay's, never a clear
        assert conn.execute("SELECT cleared_why FROM alarms WHERE backfilled = 1").fetchone()[0] == alarms.REPLAY_END


def test_a_live_fault_that_touches_no_period_found_in_history_is_new_not_found_in_history(fresh):
    """A replay finds an old period; the fault starts again the same minute, after the replay looked: that one is
    a new live fault, and the finding is not said to be found in history."""
    from baler.single import alarms, rule_packs

    app, _sent = fresh
    _fight(app, (R0 - 8 * H, R0 - 6 * H))
    rule_packs.apply(app, [HC], backfill_days=1)
    _fight(app, (R0 - 8 * H, R0 - 6 * H), (R0 - 0.75 * H, R0 + 2 * H))  # on again, after the replay looked
    alarms.evaluate_all(app)
    f = _one(_settle(app))
    assert f["occurring"] and f["occurrences"] == 2
    assert not f["from_history"] and f["state_word"].startswith("Fault now")


def test_a_live_fault_after_the_fix_close_to_a_period_found_in_history_is_a_recurrence(fresh):
    """However close to a period found in history it opens, a live fault that began after the fix is a recurrence."""
    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = time.time()
    _period(app, rule, t - 3 * H, t - 300)
    fx.sync(app, t)
    f = _one(_rule_findings(app, t))
    assert f["from_history"] == fx.REPLAYED
    fx.act(app, f["id"], "fixed", {"done": "valve replaced"}, fx.actor_of(app, OPERATOR), now=t - 200)
    _period(app, rule, t - 100, None, backfilled=0)  # 200 s after the period ended, after the fix
    out = fx.sync(app, t + 60)
    g = fx.load(app, f["id"])
    assert out["recurred"] == 1 and g["state"] == "recurred" and g["recurrences"] == 1 and g["occurrences"] == 2


# ------------------------------------------------------------------ review of a443a87

def _replay(app, rule_id, periods, stored):
    """A replay that finds `periods` ((start, end) pairs): written as new rows, as a replay writes them. stored: the
    rows written so far ({(start, end): id}); "again" rewrites every one of them under new ids."""
    with app.pool.connection() as conn:
        if periods == "again":
            conn.execute("DELETE FROM alarms WHERE backfilled = 1")
            periods, _ = list(stored), stored.clear()
    for p in periods:
        if p not in stored:
            stored[p] = _period(app, rule_id, *p)


def _faults(app, fid):
    """A finding's occurrences as a person reads them: each fault's span (its kept row), and the count."""
    f = fx.load(app, fid)
    with app.pool.connection() as conn:
        try:
            spans = conn.execute("SELECT opened_at, ended FROM finding_occurrences WHERE finding_id = ? AND "
                                 "folded_into IS NULL ORDER BY opened_at", (fid,)).fetchall()
        except sqlite3.OperationalError:  # a release that never folded one into another: every row its own
            spans = conn.execute("SELECT opened_at, ended FROM finding_occurrences WHERE finding_id = ? ORDER BY "
                                 "opened_at", (fid,)).fetchall()
    return f["occurrences"], spans, f["first_seen"], f["last_seen"]


def test_the_same_stored_history_gives_the_same_occurrences_however_the_replays_came(tmp_path, monkeypatch):
    """N1: A and B held apart, then C bridging both: one fault (and D, hours before, another), as a fresh install
    reading A, B, C and D at once holds them, in any order, in one replay or several, replayed again. Folding never
    notifies nor reopens a fixed finding."""
    t = R0
    A, B, C, D = (t - 6 * H, t - 5 * H), (t - 4.5 * H, t - 4 * H), (t - 6.17 * H, t - 4 * H), (t - 10 * H, t - 9.5 * H)
    ways = {"at once": [[A, B, C, D]], "AB C D": [[A, B], [C], [D]], "C AB D": [[C], [A, B], [D]],
            "A D B C": [[A], [D], [B], [C]], "B C A D again": [[B], [C], [A], [D], "again"],
            "D A B C C": [[D], [A], [B], [C], "again", [C]], "fixed, then C": [[A, B, D], "fix", [C]]}
    got = {}
    for name, steps in ways.items():
        sent: list = []
        app = _app(tmp_path / name.replace(" ", "_").replace(",", ""), monkeypatch, sent)
        rule, stored, at = _pack_rule(app)["id"], {}, t
        for step in steps:
            at += 60
            if step == "fix":
                fid = next(iter(_rule_findings(app, at).values()))["id"]
                fx.act(app, fid, "fixed", {"done": "valve replaced"}, fx.actor_of(app, OPERATOR), now=at)
                continue
            _replay(app, rule, step, stored)
            fx.sync(app, at)
            notify.dispatch(app, at)
        f = _one(_rule_findings(app, at))
        got[name] = _faults(app, f["id"])
        if name.startswith("fixed"):
            g = fx.load(app, f["id"])
            assert g["state"] == "fixed" and g["recurrences"] == 0
            said = [e for e in fx.history(app, f["id"]) if e["action"] == "history" and "counted once" in e["note"]]
            assert len(said) == 1, fx.history(app, f["id"])
        _quiet(app, sent)
        app.close()
    want = got.pop("at once")
    assert want[0] == 2 and [(round(a), round(e)) for a, e in want[1]] == [(round(D[0]), round(D[1])),
                                                                         (round(C[0]), round(C[1]))]
    assert {k: v for k, v in got.items() if v != want} == {}


def test_a_period_on_at_its_replays_end_never_reaches_past_when_that_switch_on_finished(fresh):
    """N2: one still on where its replay stopped joins only a live fault opened within 15 minutes of when that
    switch-on finished. With nothing to say when (no record: an older replay), it ends where it was stored. A live
    fault after a gap (the server stopped, the rule off) is a new one, in the same sync or a later one, whatever the
    rule's runs."""
    from baler.single import alarms

    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = time.time()
    with app.pool.connection() as conn:  # the rule's first run came long after: no bearing on it
        conn.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, 900)",
                     (rule, t - 0.5 * H, t))

    def on_to_end(a, b, done=None):
        i = _period(app, rule, a, b)
        with app.pool.connection() as conn:
            conn.execute("UPDATE alarms SET cleared_why = ? WHERE id = ?", (alarms.REPLAY_END, i))
            if done:
                conn.execute("INSERT INTO replay_runs (rule_id, site, end, done) VALUES (?, '', ?, ?)", (rule, b, done))
    # a fresh install: the period and, 2.5 hours on, a live fault, read in one sync
    on_to_end(t - 5 * H, t - 3 * H)
    _period(app, rule, t - 0.5 * H, None, backfilled=0)
    fx.sync(app, t)
    f = _one(_rule_findings(app, t))
    assert f["occurrences"] == 2 and not f["from_history"]
    m = fm.morning(app, ADMIN, SITE1, t + 60, record=False)
    assert [x["id"] for x in m["marks"]["new"]] == [f["id"]]


def test_a_live_fault_long_after_a_replay_finished_is_a_new_occurrence_of_the_finding_there(fresh):
    from baler.single import alarms

    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = time.time()
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rule_runs")
    h = _period(app, rule, t - 30 * H, t - 26 * H)
    with app.pool.connection() as conn:  # still on where its replay stopped (a replay that left no record of when
        # its switch-on finished: it ends where it was stored)
        conn.execute("UPDATE alarms SET cleared_why = ? WHERE id = ?", (alarms.REPLAY_END, h))
    fx.sync(app, t - 25 * H)
    _period(app, rule, t - 10 * H, t - 8 * H, backfilled=0)  # the rule first ran 16 hours later: a fault then
    fx.sync(app, t - 7 * H)
    _period(app, rule, t - 2 * H, None, backfilled=0)  # and another, on now
    fx.sync(app, t)
    f = _one(_rule_findings(app, t))
    assert f["occurrences"] == 3 and f["occurring"]
    # the record says when: a live fault opened within 15 minutes of it is the same fault
    h2 = _period(app, rule, t - 50 * H, t - 48 * H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_why = ? WHERE id = ?", (alarms.REPLAY_END, h2))
        conn.execute("INSERT INTO replay_runs (rule_id, site, end, done, took) VALUES (?, '', ?, ?, ?)",
                     (rule, t - 48 * H, t - 47.8 * H, 0.2 * H))  # a switch-on that took 12 minutes
    _period(app, rule, t - 47.7 * H, t - 47 * H, backfilled=0)
    fx.sync(app, t + 60)
    assert fx.load(app, f["id"])["occurrences"] == 4


def test_history_showing_the_fault_on_after_the_fix_says_so_and_holds_the_clock_back(fresh):
    """A held period that a later replay shows went on after the finding was marked fixed: an old event, so it
    neither reopens nor notifies, but the page says so plainly and the clear-period clock counts only from where
    that period ended (a day it shows was faulty is never a clear day)."""
    app, sent = fresh
    rule = _pack_rule(app)["id"]
    t = R0
    first = _period(app, rule, t - 30 * H, t - 29 * H)
    fx.sync(app, t - 28 * H)
    f = _one(_rule_findings(app, t - 28 * H))
    fx.act(app, f["id"], "fixed", {"done": "valve replaced"}, fx.actor_of(app, OPERATOR), now=t - 27 * H)
    with app.pool.connection() as conn:  # a later replay: the same fault, on until 2 hours after the fix
        conn.execute("DELETE FROM alarms WHERE id = ?", (first,))
    _period(app, rule, t - 30 * H - 60, t - 25 * H)
    out = fx.sync(app, t)
    g = fx.load(app, f["id"])
    assert out["recurred"] == 0 and g["state"] == "fixed" and g["recurrences"] == 0 and g["occurrences"] == 1
    page = fx.public(app, g, ADMIN, t + 60, full=True)
    assert page["history_after_fix"] == "still on for 2 hours after it was marked fixed, found in stored history"
    check = fx.clear_check(app, g, fx.reporting(app, t + 60), t + 60)
    assert check["history_after_fix"]["until"] == t - 25 * H and check["status"] != "ready"
    _quiet(app, sent)


# ------------------------------------------------------------------ review of b667f0b

def _counted(app, fid):
    """(occurrences, silent, recurrences) as the finding says them, and as its unfolded rows give them."""
    f = fx.load(app, fid)
    said = (f["occurrences"], f["silent"], f["recurrences"])
    with app.pool.connection() as conn:
        try:
            rows = dict(conn.execute("SELECT counted, count(*) FROM finding_occurrences WHERE finding_id = ? AND "
                                     "folded_into IS NULL GROUP BY counted", (fid,)).fetchall())
            rec = conn.execute("SELECT count(*) FROM finding_occurrences WHERE finding_id = ? AND counted = "
                               "'recurrence'", (fid,)).fetchone()[0]  # every fix that did not hold, folded or not
        except sqlite3.OperationalError:  # rows that never said how they were counted
            return said, None
    return said, (max(1, rows.get("counted", 0) + rows.get("recurrence", 0)), rows.get("silent", 0), rec)


def test_a_fold_on_a_wont_fix_finding_takes_the_silent_one_off_silent(fresh):
    """Counted at -10 h and -6 h, then won't fix; -4.5 h found later is counted silently; a replay bridges -6 h and
    -4.5 h: one fault, counted (2 times), nothing silent."""
    app, sent = fresh
    rule = _pack_rule(app)["id"]
    t = R0
    _period(app, rule, t - 10 * H, t - 9 * H)
    _period(app, rule, t - 6 * H, t - 5 * H)
    fx.sync(app, t)
    f = _one(_rule_findings(app, t))
    fx.act(app, f["id"], "wontfix", {"reason": "accepted by owner", "note": "x"}, fx.actor_of(app, OPERATOR),
           now=t + 10)
    _period(app, rule, t - 4.5 * H, t - 4 * H)
    fx.sync(app, t + 60)
    g = fx.load(app, f["id"])
    assert (g["occurrences"], g["silent"]) == (2, 1)
    _period(app, rule, t - 6.1 * H, t - 3.9 * H)
    fx.sync(app, t + 120)
    g = fx.load(app, f["id"])
    assert (g["occurrences"], g["silent"], g["state"]) == (2, 0, "wontfix")
    page = fx.public(app, g, ADMIN, t + 180)
    assert "2 times" in page["sentence"], page["sentence"]
    _quiet(app, sent)


def test_a_findings_counts_are_what_its_rows_give_after_every_step(fresh):
    """History, live, won't fix, silent, fold, fix, recurrence, replayed again under new ids: after each step the
    three counts are what the unfolded rows give, and what a person would count."""
    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = R0
    stored: dict = {}
    A, B, C, D = (t - 10 * H, t - 9 * H), (t - 6 * H, t - 5 * H), (t - 4.5 * H, t - 4 * H), (t - 6.1 * H, t - 3.9 * H)
    actor = fx.actor_of(app, OPERATOR)
    fid = None

    def step(at, want):
        nonlocal fid
        fx.sync(app, at)
        fid = fid or _one(_rule_findings(app, at))["id"]
        said, rows = _counted(app, fid)
        assert said == want, (said, want)
        assert rows == said or rows is None and fx.__dict__.get("_recount") is None, (rows, said)
    _replay(app, rule, [A, B], stored)
    step(t, (2, 0, 0))  # found in history
    _period(app, rule, t - 1 * H, t - 0.5 * H, backfilled=0)
    step(t + 60, (3, 0, 0))  # a live fault
    fx.act(app, fid, "wontfix", {"reason": "accepted by owner", "note": "x"}, actor, now=t + 70)
    _replay(app, rule, [C], stored)
    step(t + 120, (3, 1, 0))  # found later, while won't-fix: silent
    _replay(app, rule, [D], stored)
    step(t + 180, (3, 0, 0))  # D bridges B and C: one fault, the silent one folded into a counted one
    fx.act(app, fid, "reopen", {"note": "back on the list"}, actor, now=t + 190)
    fx.act(app, fid, "fixed", {"done": "valve replaced"}, actor, now=t + 200)
    _period(app, rule, t + 300, None, backfilled=0)
    step(t + 360, (4, 0, 1))  # on again after the fix: a recurrence
    assert fx.load(app, fid)["state"] == "recurred"
    _replay(app, rule, "again", stored)
    step(t + 420, (4, 0, 1))  # the same history under new ids: nothing changes
    _replay(app, rule, [(t - 3.9 * H, t - 3 * H)], stored)
    step(t + 480, (4, 0, 1))  # D found longer: widened, nothing more


def test_each_site_of_a_catch_up_records_its_own_finish(fresh):
    """A site's catch-up replays site after site: the first site's period still on at the replay's end reaches only
    15 minutes past that site's own finish, not the last site's."""
    from baler.single import alarms, rule_packs

    app, _sent = fresh
    rule = _pack_rule(app)
    clock = [time.time()]
    start = clock[0]

    def backfill(app, r, a, end, step_s=900, site=None, present=None):  # an hour a site; s1's fault on where it stopped
        if site == "s1":
            i = _period(app, r["id"], end - 2 * H, end)
            with app.pool.connection() as conn:
                conn.execute("UPDATE alarms SET cleared_why = ? WHERE id = ?", (alarms.REPLAY_END, i))
        clock[0] += H
        return {"ok": True, "stored": 1}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(time, "time", lambda: clock[0])
        mp.setattr(rule_packs, "_his_points", lambda app: {"s1": 5, "s2": 5})
        mp.setattr(rule_packs, "_mark", lambda app, counts: None)
        mp.setattr(alarms, "backfill", backfill)
        rule_packs.catch_up(app)
    # s1 finished an hour in, s2 two: a fault on s1 opened 90 minutes in is a new one
    _period(app, rule["id"], start + 1.5 * H, None, backfilled=0)
    fx.sync(app, start + 3 * H)
    f = _one(_rule_findings(app, start + 3 * H))
    assert f["occurrences"] == 2 and not f["from_history"]


def test_rows_from_before_their_count_was_kept_get_it_on_upgrade_and_keep_every_findings_counts(tmp_path,
                                                                                                 monkeypatch):
    """A database whose rows never said how each was counted (every release before this): on opening, each gets
    its flag from its finding's counts (the newest silent ones silent, the newest of the rest its recurrences, the
    rest counted), so recounting changes no finding's counts. Opened again: the same."""
    sent: list = []
    app = _app(tmp_path, monkeypatch, sent)
    rule = _pack_rule(app)["id"]
    t = R0
    actor = fx.actor_of(app, OPERATOR)
    for a in (10, 8, 6):
        _period(app, rule, t - a * H, t - a * H + 1800, backfilled=0)
    fx.sync(app, t)
    fid = _one(_rule_findings(app, t))["id"]
    fx.act(app, fid, "fixed", {"done": "valve replaced"}, actor, now=t + 10)
    _period(app, rule, t + 100, t + 200, backfilled=0)
    fx.sync(app, t + 300)  # a recurrence
    fx.act(app, fid, "wontfix", {"reason": "accepted by owner", "note": "x"}, actor, now=t + 310)
    _period(app, rule, t + 400, t + 500, backfilled=0)
    fx.sync(app, t + 600)  # silent
    before = {r[0]: r[1:] for r in _all_counts(app)}
    assert before[fid] == (4, 1, 1)
    with app.pool.connection() as conn:  # as a release before this left it
        conn.execute("ALTER TABLE finding_occurrences DROP COLUMN counted")
    app.close()
    for _ in range(2):
        app = _app(tmp_path, monkeypatch, sent)
        with app.pool.connection() as conn, conn.transaction():
            for (f,) in conn.execute("SELECT id FROM findings").fetchall():
                fx._recount(conn, f)
        assert {r[0]: r[1:] for r in _all_counts(app)} == before
        app.close()


def _all_counts(app):
    with app.pool.connection() as conn:
        return conn.execute("SELECT id, occurrences, silent, recurrences FROM findings ORDER BY id").fetchall()



# ------------------------------------------------------------------ review of 870c72d

def test_a_replay_by_hand_that_ends_in_the_past_joins_nothing(fresh):
    """A replay by hand over a stretch in the past whose fault is on where it was asked to stop: that period ends
    there, and says so. The live fault the finding holds, which began later, stays its own: two occurrences, the
    live one's start unchanged, the finding not said to be found in history."""
    from baler.single import alarms

    app, _sent = fresh
    _fight(app, (R0 - 10 * H, R0 - 6 * H), (R0 - 1.5 * H, R0 + 2 * H))  # on, off for hours, on again
    rule = _pack_rule(app)
    live = _period(app, rule["id"], R0 - 1.5 * H, None, backfilled=0)
    fx.sync(app, R0)
    f = _one(_rule_findings(app, R0))
    end = R0 - 7 * H
    alarms.backfill(app, rule, R0 - 11 * H, end, step_s=900)  # by hand: {start, end}, the end in the past
    fx.sync(app, R0 + 60)
    g = fx.load(app, f["id"])
    assert g["occurrences"] == 2
    with app.pool.connection() as conn:
        assert conn.execute("SELECT opened_at FROM finding_occurrences WHERE finding_id = ? AND alarm_id = ?",
                            (f["id"], live)).fetchone()[0] == R0 - 1.5 * H
    assert not fx.public(app, g, ADMIN, R0 + 120)["from_history"]
    with app.pool.connection() as conn:  # its last period ends where the replay stopped, says so, and records no finish
        why = conn.execute("SELECT cleared_at, cleared_why FROM alarms WHERE backfilled = 1").fetchall()
        runs = conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0]
    assert why == [(end, getattr(alarms, "REPLAY_PAST", None))] and runs == 0


def test_a_stale_record_of_when_a_replay_finished_glues_nothing(fresh):
    """A record saying the switch-on finished ten days after the replay's end (wrong, or stale): a period on at
    that end reaches no further than the end and the time its replay took."""
    from baler.single import alarms

    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = R0
    i = _period(app, rule, t - 5 * H, t - 3 * H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_why = ? WHERE id = ?", (alarms.REPLAY_END, i))
        conn.execute("INSERT INTO replay_runs (rule_id, site, end, done) VALUES (?, '', ?, ?)",
                     (rule, t - 3 * H, t - 3 * H + 10 * 86400))
    _period(app, rule, t - 1 * H, None, backfilled=0)
    fx.sync(app, t)
    f = _one(_rule_findings(app, t))
    assert f["occurrences"] == 2 and not f["from_history"]


def test_history_folding_two_recurrences_keeps_both_fixes_that_did_not_hold(fresh):
    """Fixed, on again (a recurrence), fixed, on again (another); then history shows the fault never stopped
    between the two: one occurrence where there were two, but still two fixes that did not hold."""
    app, _sent = fresh
    rule = _pack_rule(app)["id"]
    t = R0
    actor = fx.actor_of(app, OPERATOR)
    _period(app, rule, t - 10 * H, t - 9 * H)
    fx.sync(app, t - 8.9 * H)
    fid = _one(_rule_findings(app, t - 8.9 * H))["id"]
    fx.act(app, fid, "fixed", {"done": "valve replaced"}, actor, now=t - 8.5 * H)
    _period(app, rule, t - 8 * H, t - 7 * H, backfilled=0)
    fx.sync(app, t - 6.9 * H)
    fx.act(app, fid, "fixed", {"done": "actuator replaced"}, actor, now=t - 6.5 * H)
    _period(app, rule, t - 6 * H, t - 5 * H, backfilled=0)
    fx.sync(app, t - 4.9 * H)
    g = fx.load(app, fid)
    assert (g["occurrences"], g["recurrences"], g["state"]) == (3, 2, "recurred")
    _period(app, rule, t - 8.1 * H, t - 4.9 * H)  # stored history: on from before the first recurrence to past both
    fx.sync(app, t - 4 * H)
    g = fx.load(app, fid)
    assert (g["occurrences"], g["recurrences"], g["state"]) == (2, 2, "recurred")
    said, rows = _counted(app, fid)
    assert rows == said
