"""Findings arriving on a database that already has alarms (OP-1): the recent cleared faults judged on valid
inputs become findings once, with their real dates, "found in past readings when findings were first set up"
(fx.HISTORY), and silently. Each test names what it holds."""

from __future__ import annotations

import sqlite3

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_findings import NOW, RECS, RULE, SITE, D, H, rules_ran, uri, write

from baler.single import findings as fx
from baler.single import findings_morning as fm
from baler.single import notify

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
AHU1, AHU2 = "urn:equip:haystack:site:alpha.ahu1", "urn:equip:haystack:site:alpha.ahu2"
FINDINGS_TABLES = ("finding_snapshots", "finding_links", "finding_events", "finding_occurrences", "findings",
                   "shift_notes", "morning_visits", "report_logo")


def _open(path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(path, graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    return a


def _period(conn, rule, point, opened, cleared, valid=1, backfilled=0):
    return conn.execute(
        "INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled, inputs_valid, "
        "inputs_why) VALUES (?,?,?,?,?,?,?,?,?) RETURNING id",
        (rule, uri(point), "m", "warning", opened, cleared, backfilled, valid,
         "its point was reporting when it began" if valid else "its point was not reporting when it began")
    ).fetchone()[0]


def _target(app, name, created, **kw):
    t = notify.save(app, {"name": name, "kind": "webhook", "target": "http://127.0.0.1:18479/never", **kw})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = ? WHERE id = ?", (created, t["id"]))
    return t["id"]


@pytest.fixture
def arrived(tmp_path, monkeypatch):
    """A database with alarms and notify targets from before findings, opened again by a Baler that has findings
    (db.Pool marks the boundary then: findings_from_alarm). deliver() is recorded, never sent."""
    sent = []
    monkeypatch.setattr(notify, "deliver", lambda t, ev, a: (sent.append((a["id"], t["name"], ev)), (True, None))[1])
    a = _open(tmp_path / "data")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, cost_per_hour) VALUES "
                     "(?,?,?,?,0,?,?)", (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"],
                                         RULE["cost_per_hour"]))
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES "
                     "('r-two', 'Discharge air too warm', 'discharge and air and temp', 'his.gt(70)', 0)")
    rules_ran(a)
    for p in ("alpha.ahu1.dat", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(a, p, NOW - 3 * D, NOW)
    old = _target(a, "ops hook", NOW - 3 * D)  # notified each period live, when it happened
    esc = _target(a, "supervisor", NOW - 3 * D, delay_min=30)
    with a.pool.connection() as conn:
        ids = {
            "ahu1_a": _period(conn, "r-hc", "alpha.ahu1.hv", NOW - 30 * H, NOW - 28 * H),
            "ahu1_b": _period(conn, "r-hc", "alpha.ahu1.cv", NOW - 20 * H, NOW - 19 * H),
            "ahu2": _period(conn, "r-hc", "alpha.ahu2.dat", NOW - 10 * H, NOW - 9 * H),
            "stale": _period(conn, "r-hc", "zulu.ahu1.dat", NOW - 6 * H, NOW - 5 * H, valid=0),
            "too_old": _period(conn, "r-hc", "zulu.ahu1.dat", NOW - 41 * D, NOW - 40 * D),
            "backfilled": _period(conn, "r-hc", "zulu.ahu1.dat", NOW - 8 * H, NOW - 7 * H, backfilled=1),
            # open when findings arrive: the normal path holds it, and it was never notified yet
            "open": _period(conn, "r-two", "alpha.ahu1.dat", NOW - 2 * H, None),
        }
        for k in ("ahu1_a", "ahu1_b", "ahu2", "too_old", "backfilled"):
            for ev in ("open", "clear"):
                conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?,?,?,?,1)",
                             (ids[k], old, ev, NOW - 5 * H))
    a.close()
    c = sqlite3.connect(tmp_path / "data" / "baler.db")  # as the database was before findings shipped
    for t in FINDINGS_TABLES:
        c.execute(f"DROP TABLE IF EXISTS {t}")
    c.execute("DELETE FROM meta WHERE k LIKE 'findings_%' OR k = 'snapshot_links_from'")
    c.commit()
    c.close()
    a = _open(tmp_path / "data")
    new = _target(a, "new hook", NOW)  # made when findings arrived
    yield a, ids, sent, {"old": old, "esc": esc, "new": new}
    a.close()


def _rule_findings(app, at):
    from baler.scope import EVERYTHING

    return {(f["rule_id"], f["subject"]): f for f in fx.listing(app, EVERYTHING, state="all", now=at) if f["kind"] == "rule"}


def _alarms(app):
    with app.pool.connection() as conn:
        return conn.execute("SELECT * FROM alarms ORDER BY id").fetchall()


def test_findings_arriving_take_the_recent_cleared_valid_faults_with_their_real_dates_once(arrived):
    app, ids, _sent, _t = arrived
    with app.pool.connection() as conn:
        assert conn.execute("SELECT v FROM meta WHERE k = 'findings_from_alarm'").fetchone()[0] == str(max(ids.values()))
    out = fx.sync(app, NOW)
    fs = _rule_findings(app, NOW)
    # AHU-1 (2 periods), AHU-2, the open one on AHU-1, and (#396) the rule pack's replayed period on Zulu AHU-1
    assert out["created"] == 4 and len(fs) == 4, fs.keys()
    a1, a2 = fs[("r-hc", AHU1)], fs[("r-hc", AHU2)]
    for f, first, last, n in ((a1, NOW - 30 * H, NOW - 19 * H, 2), (a2, NOW - 10 * H, NOW - 9 * H, 1)):
        # its true end state: the fault cleared then, so a recently cleared finding, never one open now
        assert (f["first_seen"], f["last_seen"], f["occurring"], f["occurrences"]) == (first, last, False, n)
        assert f["from_history"] == fx.HISTORY == "found in past readings when findings were first set up"  # #389
        # #472: it stopped, and says when (its end, in the site's clock)
        assert f["state_word"] == f"Stopped {f['last_seen_local']} ({fx.HISTORY})" and "Fault now" not in f["state_word"]
        created = fx.history(app, f["id"])[0]
        assert (created["action"], created["note"], created["detail"]["from_history"]) == ("created", fx.HISTORY, True)
        page = fx.public(app, fx.load(app, f["id"]), ADMIN, NOW, full=True)
        assert fx.HISTORY in page["state_word"] and page["history"][0]["note"] == fx.HISTORY
    with app.pool.connection() as conn:
        held = {r[0] for r in conn.execute("SELECT alarm_id FROM finding_occurrences")}
    # stale-judged, older than new_since_days: never taken. A rule pack's replayed period (backfilled) that cleared
    # within it is found in history too (#396), as on a fresh install
    assert held == {ids["ahu1_a"], ids["ahu1_b"], ids["ahu2"], ids["open"], ids["backfilled"]}
    zulu = fs[("r-hc", "urn:equip:haystack:site:zulu.ahu1")]
    assert zulu["from_history"] == fx.REPLAYED and not zulu["occurring"]
    assert (zulu["first_seen"], zulu["last_seen"]) == (NOW - 8 * H, NOW - 7 * H)
    on = fs[("r-two", AHU1)]
    assert on["occurring"] and on["from_history"] is None and "found in history" not in on["state_word"]

    # Today and since last shift: found in history, not "Fault now"
    m = fm.morning(app, ADMIN, SITE["alpha"], NOW, record=False)
    unit = next(u for u in m["units"] if u["equip"] == AHU2)
    # #403 rule 9: a fault not happening now is its own part of the census, in its own words, never "fault"
    assert unit["state"] == "fault_earlier" and unit["words"] == f"Fault earlier, not now ({fx.HISTORY})", unit
    # one statement for the period (#386): found in history is its own line (#396: never "new"), said as not now;
    # nobody saw it clear
    found = {r["id"]: r for r in m["marks"]["found_in_history"]}
    for f in (a1, a2):
        assert found[f["id"]]["from_history"] == fx.HISTORY and "Fault now" not in found[f["id"]]["state_word"]
    assert not {r["id"] for r in m["marks"]["new"]} & {a1["id"], a2["id"]}, m["marks"]["new"]
    assert not {r["id"] for r in m["marks"]["cleared"]} & {a1["id"], a2["id"]}, m["marks"]["cleared"]
    assert [found[f["id"]]["cleared_local"] for f in (a1, a2)] == [None, None]  # it had cleared before the record

    # a second run, and a third, create nothing and add nothing
    for at in (NOW + 60, NOW + 3600):
        again = fx.sync(app, at)
        assert (again["created"], again["occurrences"], again["recurred"]) == (0, 0, 0)
    assert {k: (f["last_seen"], f["occurrences"]) for k, f in _rule_findings(app, NOW + 3600).items()
            if k[0] == "r-hc"} == {("r-hc", AHU1): (NOW - 19 * H, 2), ("r-hc", AHU2): (NOW - 9 * H, 1),
                                   ("r-hc", "urn:equip:haystack:site:zulu.ahu1"): (NOW - 7 * H, 1)}


def test_the_back_fill_is_silent_now_and_after_the_next_sync_and_notify_pass(arrived):
    app, ids, sent, t = arrived
    history = {ids["ahu1_a"], ids["ahu1_b"], ids["ahu2"], ids["backfilled"]}
    before = _alarms(app)
    owed = {(a["id"], tg["id"], ev) for tg, ev, a in notify.owed(app, NOW)}
    # the open period is owed by the normal path (once to each target that wants it); no history period is
    assert owed == {(ids["open"], t["old"], "open"), (ids["open"], t["esc"], "escalate")}
    assert fx.sync(app, NOW)["created"] == 4
    assert _alarms(app) == before  # the back-fill reads the alarms; it writes none
    # nothing new owed by the back-fill: neither its periods nor anything else
    assert {(a["id"], tg["id"], ev) for tg, ev, a in notify.owed(app, NOW)} == owed
    notify.dispatch(app, NOW)
    for at in (NOW + 60, NOW + 120, NOW + 2 * H):  # the next sync and notify passes
        fx.sync(app, at)
        notify.dispatch(app, at)
        assert notify.owed(app, at) == []
    assert not [s for s in sent if s[0] in history]
    # the open one: notified once, on the normal path, never twice because of the back-fill
    assert sorted(sent) == sorted([(ids["open"], "ops hook", "open"), (ids["open"], "supervisor", "escalate")])
    with app.pool.connection() as conn:
        logged = conn.execute("SELECT alarm_id, target_id, event FROM notify_log WHERE alarm_id IN "
                              f"({','.join('?' * len(history))})", tuple(history)).fetchall()
    assert sorted(logged) == sorted((i, t["old"], ev) for i in history for ev in ("open", "clear"))


def test_a_database_findings_arrived_on_empty_takes_no_history(tmp_path):
    a = _open(tmp_path / "data")
    try:
        with a.pool.connection() as conn:
            assert conn.execute("SELECT 1 FROM meta WHERE k = 'findings_from_alarm'").fetchone() is None
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                         "(?,?,?,?,0,?)", (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"]))
            _period(conn, "r-hc", "alpha.ahu2.dat", NOW - 10 * H, NOW - 9 * H)
        rules_ran(a)  # (#403: judged only by a rule that ran)
        write(a, "alpha.ahu2.dat", NOW - D, NOW)
        fx.sync(a, NOW)
        f = _rule_findings(a, NOW)[("r-hc", AHU2)]  # stored after findings arrived: the normal path, not the back-fill
        assert f["from_history"] is None and f["last_seen"] == NOW
        with a.pool.connection() as conn:
            assert conn.execute("SELECT 1 FROM meta WHERE k = 'findings_history_taken'").fetchone() is None
    finally:
        a.close()
