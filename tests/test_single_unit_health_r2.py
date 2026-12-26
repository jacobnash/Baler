"""#403 review round 2: what the first round left able to say "judged" when nothing judged.

1. The clear-period clock counts a day only if the finding's rule ran and judged it that day; verify refuses while
   the clear streak holds time its rule did not judge (the hourly check, checking=True, asks the rule too).
2. POST /rules/<id>/run records the run after apply, with apply's error: a failing apply never reads clean.
3. A stored open fault whose rule is switched off or deleted is "not judged since ...", never "Fault now".
4. #416 on upgrade: a system alarm that cleared before the change is never notified; one still open notifies once.
5. #416: a system target is what it is (not a point, not equipment), never "a point with no stored history".
6. A run recorded later than the time judged never vouches for it.
7. The export's cover says why from the unit_health code, and counts only open findings as open.
8. Dashboards and their reports: the alarms and faults tiles say how many units in scope are not judged, and why.
9. point_status says a rule's time in the site's zone; a not-judged source that raises makes units not judged.

Each test names what it holds and fails on an assertion before the fix."""

from __future__ import annotations

import threading
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    SITE,
    D,
    H,
    alarm,
    app,
    only,
    uri,
    write,
)
from test_single_unit_health import (
    ADMIN,
    OOM,
    UNITS,
    _everything,
    _fault_calc,
    _target,
    build,
    by_equip,
    calc_ran,
    equip,
    loop_ran,
    morning,
)

from baler.single import findings as fx

FAILING = "ZeroDivisionError: division by zero"


def _loop_state(a, at, err):
    """The rules loop's current record of its rules' last run (not the run history)."""
    with a.pool.connection() as conn:
        conn.execute("UPDATE rules SET last_run_at = ?, last_error = ? WHERE calc_id IS NULL", (at, err))


def _history(a, key, *spans):
    """Rule `key`'s run history, replaced by `spans` ((start, end, error or None), each a run every minute from start
    to end with that outcome), where the database keeps one (none before the fix: the test then fails on what is
    said, not on the fixture)."""
    with a.pool.connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rule_runs'").fetchone():
            return
        conn.execute("DELETE FROM rule_runs WHERE key = ? AND target = '*'", (key,))
        conn.executemany("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, ?, 900)",
                         [(key, s, e, err) for s, e, err in spans])


def _fixed(a):
    """A fault on alpha.ahu1 three days before NOW, reported fixed; its points report from NOW to NOW + 9 d."""
    alarm(a, "r-hc", "alpha.ahu1.hv", NOW - 3 * D + H, NOW - 3 * D + 2 * H)
    fx.sync(a, NOW - 3 * D + 3 * H)
    f = only(a, subject=EQ["alpha.ahu1"])
    fx.act(a, f["id"], "fixed", {"done": "replaced the valve actuator"}, OPERATOR, now=NOW - 3 * D + 4 * H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp"):
        write(a, p, NOW, NOW + 9 * D)
    return f


def _verify(a, fid, now):
    try:
        return fx.act(a, fid, "verify", {}, OPERATOR, now=now), None
    except fx.FindingError as exc:
        return None, exc


# ------------------------------------------------------------------ 1. the clear-period clock


def test_the_clear_clock_stops_while_its_rule_fails_and_verify_refuses_with_the_reason_and_code(app):  # noqa: F811
    f = _fixed(app)
    for t in (NOW + 4 * D, NOW + 9 * D - 60):
        _loop_state(app, t - 30, FAILING)  # the rule fails at every pass
        fx.sync(app, t)
        g = fx.load(app, f["id"])
        assert not fx.judgeable(app, g, t, checking=True).ok  # the hourly check asks the rule too
    cs = fx.load(app, f["id"])["check_state"]
    assert cs["status"] == "not_judged" and cs.get("code") == "rule_failed", cs
    assert "AHU heating and cooling at once" in cs["reason"] and "clock is stopped" in cs["reason"], cs
    _loop_state(app, NOW + 9 * D - 10, None)  # one clean pass
    done, refused = _verify(app, f["id"], NOW + 9 * D)
    assert done is None and refused is not None and refused.status == 409, done
    assert getattr(refused, "code", None) == "rule_failed" and "division by zero" in str(refused), str(refused)
    assert fx.load(app, f["id"])["state"] == "fixed"


@pytest.mark.parametrize(("how", "code"), [("failed", "rule_failed"), ("did not run", "rule_stale")])
def test_a_day_its_rule_did_not_judge_restarts_the_clear_clock(app, how, code):  # noqa: F811
    """Every pass now is clean; on Dec 25 the rule failed (or did not run) for an hour. Without that hour the fix
    would be ready (8 clear days); with it, the clock restarts from that day: 6 of 7, waiting."""
    f = _fixed(app)
    gap = (NOW + 2 * D, NOW + 2 * D + H)
    _history(app, "r-hc", (NOW - 60 * D, gap[0], None), *([(gap[0], gap[1], FAILING)] if how == "failed" else []),
             (gap[1] + 60, NOW + 30 * D, None))
    fx.sync(app, NOW + 9 * D - 60)
    cs = fx.load(app, f["id"])["check_state"]
    assert cs["status"] == "waiting" and cs["days_clear"] == 6, cs
    r = cs.get("restarted") or {}
    assert r.get("code") == code and "AHU heating and cooling at once" in (r.get("why") or ""), cs
    notes = [e["note"] or "" for e in fx.history(app, f["id"])]
    assert any("clock restarted" in n and "its rule did not judge it" in n for n in notes), notes


def test_verify_refuses_when_the_clear_streak_holds_time_its_rule_did_not_judge(app):  # noqa: F811
    f = _fixed(app)
    fx.sync(app, NOW + 9 * D - 120)
    assert fx.load(app, f["id"])["check_state"]["status"] == "ready"
    # after the check said ready: the rule failed for a minute; it runs clean again before the person confirms
    _history(app, "r-hc", (NOW - 60 * D, NOW + 9 * D - 100, None), (NOW + 9 * D - 100, NOW + 9 * D - 90, FAILING),
             (NOW + 9 * D - 30, NOW + 30 * D, None))
    done, refused = _verify(app, f["id"], NOW + 9 * D)
    assert done is None and refused is not None, done
    assert getattr(refused, "code", None) == "rule_failed" and "did not judge" in str(refused), str(refused)


# ------------------------------------------------------------------ 2. POST /rules/<id>/run


def test_a_rule_run_from_its_page_whose_apply_fails_is_recorded_failed_never_clean(tmp_path, monkeypatch):
    from baler.single import alarms
    from baler.single.app import make_server

    a, _c = build(tmp_path, now=time.time())
    try:
        loop_ran(a, time.time() - 30, FAILING)
        a.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
        monkeypatch.setattr(a.accounts, "hold", lambda h, email=None: 0)
        monkeypatch.setattr(alarms, "evaluate", lambda app, rule, now=None: {"ok": True, "matches": {}})

        def boom(*_a, **_k):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(alarms, "apply", boom)
        srv = make_server(a, "127.0.0.1", 0)  # a free port: never one another run holds
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"},
                                timeout=30).json()["token"]
            r = requests.post(base + "/rules/r-hc/run", headers={"Authorization": f"Bearer {tok}"}, timeout=60)
            assert r.status_code >= 500 or "error" in r.json(), r.text
            with a.pool.connection() as conn:
                _at, err = conn.execute("SELECT last_run_at, last_error FROM rules WHERE id = 'r-hc'").fetchone()
            assert err and "database is locked" in err, err  # recorded with apply's error, never clean
            m = morning(a, time.time())
            assert {u["state"] for u in m["units"]} == {"not_judged"}, [(u["dis"], u["words"]) for u in m["units"]]
            assert all("database is locked" in u["words"] for u in m["units"]), [u["words"] for u in m["units"]]
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        a.close()


# ------------------------------------------------------------------ 3. a stored open fault, its rule switched off or gone


@pytest.mark.parametrize(("how", "code", "said"), [("switched off", "rule_switched_off", "switched off"),
                                                   ("deleted", "rule_deleted", "deleted")])
def test_a_stored_open_fault_whose_rule_is_switched_off_or_deleted_is_not_fault_now(tmp_path, how, code, said):
    a, _c = build(tmp_path)
    try:
        with a.pool.connection() as conn:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, inputs_why) "
                         "VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')", (uri("alpha.e1.hv"), NOW - 3 * H))
        fx.sync(a, NOW)
        with a.pool.connection() as conn:
            conn.execute("UPDATE rules SET enabled = 0 WHERE id = 'r-hc'" if how == "switched off"
                         else "DELETE FROM rules WHERE id = 'r-hc'")
        x = by_equip(morning(a))[equip("e1")]
        assert x["state"] == "not_judged" and "Fault now" not in x["words"] and said in x["words"], x
        assert not x["fault"], x
        [f] = [f for f in fx.listing(a, _everything(), SITE["alpha"], "all", NOW) if f["subject"] == equip("e1")]
        j = f["judgeable"]
        assert not j["on"] and not j["ok"] and j["code"] == code, j
        assert j["words"].startswith("not judged since") and said in j["words"], j
        assert f["state_word"] != "Fault now", f["state_word"]
    finally:
        a.close()


# ------------------------------------------------------------------ 4 and 5. #416: which alarms are the system's, from when


def test_on_upgrade_system_alarms_that_cleared_before_are_never_notified_and_an_open_one_notifies_once(
        tmp_path, monkeypatch):
    from baler.single import fault_validity

    a, _c = build(tmp_path)
    try:
        notify = _target(a)
        sent = []
        monkeypatch.setattr(notify, "deliver", lambda t, ev, al: (sent.append((al["id"], ev)), (True, None))[1])
        now = time.time()
        with a.pool.connection() as conn:
            conn.execute("UPDATE notify_targets SET created_at = ?", (now - 60 * D,))
            old = [conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                                "VALUES ('connector:bacnet', 'urn:baler:connector/windrow/process', 'm', 'critical', ?, ?) "
                                "RETURNING id", (now - k * D, now - k * D + H)).fetchone()[0] for k in range(5, 50, 5)]
            still = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES "
                                 "('connector:bacnet', 'urn:baler:connector/windrow/process', 'm', 'critical', ?) "
                                 "RETURNING id", (now - 2 * D,)).fetchone()[0]
        fault_validity.stamp_pending(a, now - 61 * D, now)
        notify.dispatch(a, now)
        notify.dispatch(a, now + 1)
        assert sent == [(still, "open")], (sent, old)
        with a.pool.connection() as conn:
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (now + 5, still))
        notify.dispatch(a, now + 6)
        notify.dispatch(a, now + 7)
        assert sent == [(still, "open"), (still, "clear")], sent
    finally:
        a.close()


def test_a_fault_on_equipment_or_on_a_point_whose_history_was_deleted_keeps_the_validity_check(tmp_path, monkeypatch):
    from baler.single import fault_validity

    a, _c = build(tmp_path)
    try:
        c = _fault_calc(a)
        notify = _target(a)
        sent = []
        monkeypatch.setattr(notify, "deliver", lambda t, ev, al: (sent.append((al["id"], ev)), (True, None))[1])
        now = time.time()
        with a.pool.connection() as conn:
            on_equip = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, calc_id, "
                                    "version) VALUES (?, ?, 'AHU fault', 'warning', ?, ?, 1) RETURNING id",
                                    (f"calc:{c}", equip("e1"), now - 60, c)).fetchone()[0]
            conn.execute("UPDATE points SET first_ts = NULL WHERE uri = ?", (uri("alpha.e2.hv"),))  # its history gone
            on_point = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES "
                                    "('r-hc', ?, 'm', 'warning', ?) RETURNING id", (uri("alpha.e2.hv"), now - 60)
                                    ).fetchone()[0]
        fault_validity.stamp_pending(a, now - D, now)
        with a.pool.connection() as conn:
            valid = dict(conn.execute("SELECT id, inputs_valid FROM alarms").fetchall())
        assert valid[on_equip] != 1 and valid[on_point] != 1, valid
        notify.dispatch(a, now)
        assert (on_equip, "open") not in sent and (on_point, "open") not in sent, sent
    finally:
        a.close()


# ------------------------------------------------------------------ 6. a run recorded later than the time judged


def test_a_run_recorded_after_the_time_judged_never_vouches_for_it(tmp_path):
    a, c = build(tmp_path)
    try:
        calc_ran(a, c, NOW + 30 * D)
        loop_ran(a, NOW + 30 * D)
        m = morning(a)
        assert {u["state"] for u in m["units"]} == {"not_judged"}, [(u["dis"], u["words"]) for u in m["units"]]
        assert all("rule_never_ran" in [r["code"] for r in u["reasons"]] for u in m["units"]), m["units"]
        assert all("no recorded run as of" in u["words"] for u in m["units"]), [u["words"] for u in m["units"]]
    finally:
        a.close()


# ------------------------------------------------------------------ 7. the export's cover


def test_the_export_cover_says_the_rule_could_not_check_and_counts_only_open_findings(tmp_path):
    from baler.single import findings_export

    a, _c = build(tmp_path)
    try:
        with a.pool.connection() as conn:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, inputs_why) "
                         "VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')", (uri("alpha.e1.hv"), NOW - 3 * H))
        fx.sync(a, NOW)
        loop_ran(a, NOW - 60, FAILING)  # every point reports; the rule failed
        m = findings_export.model(a, ADMIN, SITE["alpha"], "all", NOW)
        why = " | ".join(m["provisional"])
        assert "points stopped reporting" not in why, why
        assert "1 open finding is not judged now: its rule could not check it" in why, why
        [f] = [f for f in fx.listing(a, _everything(), SITE["alpha"], "all", NOW) if f["subject"] == equip("e1")]
        fx.act(a, f["id"], "wontfix", {"reason": fx.WONTFIX_REASONS[0]}, {**OPERATOR, "role": "admin"}, now=NOW)
        m = findings_export.model(a, ADMIN, SITE["alpha"], "all", NOW)
        why = " | ".join(m["provisional"])
        assert "open finding" not in why, why  # closed: not counted as open (still on the Not judged sheet)
        assert any(f["ref"] in x[1] for x in m["not_judged"]), m["not_judged"]
    finally:
        a.close()


# ------------------------------------------------------------------ 8. dashboards and scheduled reports


def _dash():
    return {"id": 1, "name": "AHUs", "range": "today", "report_to": "ops@example.com",
            "scope": {"sites": [SITE["alpha"]], "equips": [equip(e) for e in UNITS]},
            "tiles": [{"type": "alarms", "title": "Open alarms"}, {"type": "faults", "title": "Faults"}]}


def test_dashboard_alarm_and_fault_tiles_say_how_many_units_are_not_judged_on_screen_in_the_report_and_email(
        tmp_path, monkeypatch):
    import html
    from pathlib import Path

    from baler import mailer
    from baler.single import dashboards

    a, c = build(tmp_path, now=time.time())
    try:
        v = dashboards.view(a, _dash())  # every rule ran clean: nothing to caveat
        assert not any((t["data"].get("units_not_judged")) for t in v["tiles"]), v["tiles"]
        assert "NOT JUDGED" not in dashboards.render_text(v)
        now = time.time()
        calc_ran(a, c, now - 60, "*: " + OOM)
        loop_ran(a, now - 60, FAILING)
        v = dashboards.view(a, _dash())
        words = [t["data"].get("units_not_judged", {}).get("words") for t in v["tiles"]]
        assert all(w and w.startswith("4 of 4 units in scope not judged") for w in words), words
        txt, page = dashboards.render_text(v), dashboards.render_html(v)
        assert "No open alarms in scope" in txt and "0 fault hours" in txt
        assert txt.count(f"NOT JUDGED: {words[0]}") == 2, txt
        assert page.count(html.escape(words[0])) >= 2, page
        assert any("not judged" in w for w in v["provisional"]), v["provisional"]
        sent = []
        monkeypatch.setattr(mailer, "send", lambda to, subject, body, html=None: sent.append((subject, body, html)))
        dashboards.send_report(a, _dash())
        assert sent and sent[0][0].startswith("PROVISIONAL") and f"NOT JUDGED: {words[0]}" in sent[0][1], sent
        js = (Path(dashboards.__file__).parent / "static" / "app.js").read_text()
        assert "d.units_not_judged.words" in js and '"NOT JUDGED"' in js  # the page says it in the same words
    finally:
        a.close()


# ------------------------------------------------------------------ 9. point_status's zone; a source that raises


def test_point_status_says_a_rules_time_in_the_sites_zone(tmp_path, monkeypatch):
    from baler.single import calcs, point_status, rule_packs

    monkeypatch.setattr(point_status, "TTL", 0.0)
    a, _c = build(tmp_path)
    try:
        spec = rule_packs.RULES["sensor_stale"]
        s = calcs.save(a, {"name": spec["name"], "shape": "periods", "targets": spec["filter"], "expr": spec["code"],
                           "form": "frame", "lookback_min": spec["lookback_min"], "step": spec["step"],
                           "severity": "info", "pack_rule": "sensor_stale"}, "admin@example.com")["id"]
        calc_ran(a, s, time.time() - 30, "*: " + OOM)
        errs = [str(r.get("curErr") or "") for r in a.backend.read_filter("point and his and sensor", None)]
        assert errs and all("out of memory" in e and "since" in e for e in errs), errs
        assert all("UTC" not in e and ("EST" in e or "EDT" in e) for e in errs), errs  # alpha is in Toronto
    finally:
        a.close()


def test_a_not_judged_source_that_raises_makes_every_unit_of_its_site_not_judged(site, monkeypatch):
    from baler.single import findings_morning as fm

    def broken(app_, site_uri, now):
        raise RuntimeError("device registry unreadable")

    a, _c = site
    monkeypatch.setattr(fm, "NOT_JUDGED", [broken])
    m = morning(a)
    assert {u["state"] for u in m["units"]} == {"not_judged"}, [(u["dis"], u["words"]) for u in m["units"]]
    assert all("other_source" in [r["code"] for r in u["reasons"]] and "device registry unreadable" in u["words"]
               for u in m["units"]), m["units"]


@pytest.fixture
def site(tmp_path):
    a, c = build(tmp_path)
    yield a, c
    a.close()
