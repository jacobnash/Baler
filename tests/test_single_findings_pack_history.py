"""#396: the faults a rule pack's replay finds in a site's stored history are findings, on a fresh install as on
an upgraded one: marked found in history, saying whether each is on now, each fault once however often the
history is replayed, never a notification, never "new", never reopening or overwriting what a person did. Each
test names what it holds."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from test_single_findings_history import ADMIN, FINDINGS_TABLES, _rule_findings, _target
from test_single_rule_packs import NOW as REAL_NOW
from test_single_rule_packs import _series, dataset

from baler.single import findings as fx
from baler.single import findings_morning as fm
from baler.single import notify

R0 = REAL_NOW.timestamp()
H = 3600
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
    assert f["state_word"] == f"Fault, not now ({fx.REPLAYED})"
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
    assert f["from_history"] == fx.REPLAYED
    assert f["occurrences"] == 1  # one fault: the replayed stretch and the live alarm it runs into
    assert f["first_seen"] <= R0 - 2 * H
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
    assert f["occurring"] and f["occurrences"] == 1 and f["from_history"] == fx.REPLAYED
    assert f["first_seen"] <= R0 - 2 * H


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
