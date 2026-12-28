"""#403: a unit is healthy only if every rule that applies to it ran, with its result inside that rule's freshness
window as of the time judged, and found nothing; otherwise it is "not judged", naming each rule that could not
check it and why. One definition (baler.single.unit_health), read by every place that states a unit's health:
Today's census and header, Every unit, the fault flag, point_status, the findings header and the API.

On the instance that raised it, "Sensor flatlined" and "Sensor not reporting" failed every pass (one global
last_error, "*: stopped: ... memory ... MemoryError") while Today said "33 units: 31 judged" and listed every unit
"Healthy". And (#406) marking a not-judged finding "won't fix" turned its header's "not judged" into "not happening
now": an action changed a health claim. (#416) a connector alarm never notified: its target has no stored
history, so it was stamped "undecided" and notify skipped it for good.

Each test names what it holds; each fails on an assertion before the fix."""

from __future__ import annotations

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_findings import (
    NOW,
    OPERATOR,
    RULE,
    SITE,
    D,
    H,
    _everything,
    _point,
    _rec,
    uri,
    write,
)

from baler.single import calcs, rule_packs
from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
UNITS = ("e1", "e2", "e3", "e4")
OOM = "stopped: one worker call went over its limit of memory (1024 MB): MemoryError: Unable to allocate 41.8 MiB"


def equip(e):
    return f"urn:equip:haystack:site:alpha.{e}"


def _cols(a, table):
    with a.pool.connection() as conn:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def loop_ran(a, at, error=None, rid=None):
    """The rules loop's own record of a rule's run, where the database has one (it has none before the fix: the
    test then fails on what the surfaces say, not on the fixture)."""
    if "last_run_at" not in _cols(a, "rules"):
        return
    with a.pool.connection() as conn:
        conn.execute("UPDATE rules SET last_run_at = ?, last_error = ? WHERE calc_id IS NULL" +
                     (" AND id = ?" if rid else ""), (at, error, *([rid] if rid else [])))


def calc_ran(a, c, at, error=None, rows=None):
    """A periods calc's run as the engine records it: last_run_at, last_error, and its calc_unchecked rows
    ({target or "*": reason}; for a global error with no rows given, the "*" row)."""
    with a.pool.connection() as conn:
        conn.execute("UPDATE calcs SET last_run_at = ?, last_error = ?, failures = ? WHERE id = ?",
                     (at, error, 1 if error else 0, c))
        conn.execute("DELETE FROM calc_unchecked WHERE calc_id = ?", (c,))
        rows = rows if rows is not None else ({"*": error.split(": ", 1)[1] if error.startswith("*: ") else error}
                                              if error else {})
        conn.executemany("INSERT INTO calc_unchecked (calc_id, version, target, at, reason) VALUES (?, 1, ?, ?, ?)",
                         [(c, t, at, why) for t, why in rows.items()])


def build(tmp_path, stopped=(), now=NOW, name=None):
    """Site alpha, four AHUs e1..e4, each with a heating valve command (judged by the fault rule r-hc, a rule on
    the rules loop) and a discharge air sensor (judged by "Sensor flatlined", a periods calc as on the instance).
    Every rule ran a minute before `now` and found nothing. `stopped`: units whose valve stopped reporting 5 h ago.
    `name`: the flatline calc's name (a sentinel the walker looks for)."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus")]
    for e in UNITS:
        recs += [_rec(f"alpha.{e}", equip=True, ahu=True, siteRef="@alpha", dis=f"AHU {e}"),
                 _point(f"alpha.{e}.hv", f"alpha.{e}", "alpha", "%", "heat", "valve", "cmd"),
                 _point(f"alpha.{e}.dat", f"alpha.{e}", "alpha", "°F", "discharge", "air", "temp", "sensor")]
    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES (?,?,?,?,0,?)",
                     (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"]))
    for e in UNITS:
        end = now - 5 * H if e in stopped else now
        write(a, f"alpha.{e}.hv", end - D, end)
        write(a, f"alpha.{e}.dat", now - D, now)
    spec = rule_packs.RULES["sensor_flat"]
    c = calcs.save(a, {"name": name or spec["name"], "shape": "periods", "targets": spec["filter"], "expr": spec["code"],
                       "form": "frame", "lookback_min": spec["lookback_min"], "step": spec["step"],
                       "severity": "info", "pack_rule": "sensor_flat"}, "admin@example.com")["id"]
    calc_ran(a, c, now - 60)
    loop_ran(a, now - 60)
    fx.sync(a, now)
    return a, c


@pytest.fixture
def site(tmp_path):
    a, c = build(tmp_path)
    yield a, c
    a.close()


def morning(a, now=NOW):
    return fm.morning(a, ADMIN, SITE["alpha"], now, record=False)


def by_equip(m):
    return {u["equip"]: u for u in m["units"]}


def _adds_up(m):
    t, hd = m["totals"], m["health"]
    assert sum(v for k, v in t.items() if k not in ("units", "fully_checked")) == t["units"] == len(m["units"]), t
    assert sum(v for k, v in hd.items() if k not in ("units", "words", "fully_checked")) == hd["units"] == \
        len(m["units"]), hd


def _not_judged_everywhere(a, m, units, *words):
    """Every surface of Today that states these units' health says not judged, with each of `words`."""
    u = by_equip(m)
    for e in units:
        x = u[equip(e)]
        assert x["state"] == "not_judged", x
        assert "Healthy" not in x["words"] and all(w in x["words"] for w in words), x
        assert not x.get("fault"), x  # the fault flag: no fault was found, and none is said
        assert x in m["cant_vouch"], x
    assert m["totals"]["healthy"] == len(UNITS) - len(units), m["totals"]
    assert m["health"]["not_judged"] >= len(units) and m["health"]["fully_checked"] <= len(UNITS) - len(units), m["health"]
    _adds_up(m)
    rows = fm.not_judged_rows(a, SITE["alpha"], _everything(), m["now"])  # the export's not-judged sheet
    for e in units:
        said = [r for r in rows if r["what"] == f"AHU {e}"]
        assert said and all(w in said[0]["reason"] for w in words), rows


# ------------------------------------------------------------------ the honest case first


def test_a_unit_whose_every_rule_ran_clean_is_healthy(site):
    a, _c = site
    m = morning(a)
    assert {u["state"] for u in m["units"]} == {"healthy"}, [(u["dis"], u["words"]) for u in m["units"]]
    assert m["totals"]["healthy"] == 4 and m["health"]["words"] == "4 healthy · 4 of 4 units fully checked", m["health"]
    _adds_up(m)


# ------------------------------------------------------------------ a rule that applies fails


def test_a_rule_that_failed_as_a_whole_makes_every_unit_it_applies_to_not_judged_with_the_rule_and_why(site):
    a, c = site
    calc_ran(a, c, NOW - 60, "*: " + OOM)
    m = morning(a)
    _not_judged_everywhere(a, m, UNITS, "Sensor flatlined", "out of memory")
    assert m["health"]["words"] == "4 not judged · 0 of 4 units fully checked", m["health"]


def test_a_global_last_error_with_no_row_still_covers_every_target(site):
    """Caveat (v): an older run's "*: ..." last_error, no calc_unchecked row: every target, not none."""
    a, c = site
    calc_ran(a, c, NOW - 60, "*: " + OOM, rows={})
    _not_judged_everywhere(a, morning(a), UNITS, "Sensor flatlined", "out of memory")


def test_a_rule_on_the_rules_loop_that_failed_makes_its_units_not_judged(site):
    a, _c = site
    loop_ran(a, NOW - 60, "ZeroDivisionError: division by zero")
    m = morning(a)
    _not_judged_everywhere(a, m, UNITS, RULE["name"], "ZeroDivisionError")


def test_the_rules_loop_records_a_rule_that_fails_and_the_units_read_not_judged(tmp_path):
    """The real path: the rules loop runs a rule that raises; Today, judged at the wall clock, says so."""
    import time

    from baler.single import alarms

    now = time.time()
    a, _c = build(tmp_path, now=now)
    try:
        with a.pool.connection() as conn:
            conn.execute("UPDATE rules SET code = '1 / 0' WHERE id = ?", (RULE["id"],))
            conn.execute("UPDATE calcs SET last_run_at = ?", (now,))
        alarms.evaluate_all(a)
        m = fm.morning(a, ADMIN, SITE["alpha"], now, record=False)
        assert {u["state"] for u in m["units"]} == {"not_judged"}, [(u["dis"], u["words"]) for u in m["units"]]
        assert all(RULE["name"] in u["words"] and "ZeroDivisionError" in u["words"] for u in m["units"]), m["units"]
    finally:
        a.close()


# ------------------------------------------------------------------ two timestamps: last ran, and as of now


def test_a_rule_that_last_ran_longer_ago_than_its_window_is_not_judged_as_of_now(site):
    a, c = site
    calc_ran(a, c, NOW - 3 * H)
    m = morning(a)
    _not_judged_everywhere(a, m, UNITS, "Sensor flatlined", "last ran 3 h ago", "15 min window")
    # judged as of a time inside its window, the same run is current (the loop rule's run too: one recorded after
    # the time judged never vouches for it, #403 round 2)
    loop_ran(a, NOW - 3 * H)
    assert {u["state"] for u in morning(a, NOW - 3 * H + 120)["units"]} <= {"healthy", "not_reporting"}


def test_a_rule_that_ran_clean_an_hour_ago_and_fails_now_is_not_judged_now(site):
    a, c = site
    calc_ran(a, c, NOW - H)
    loop_ran(a, NOW - H)
    m = morning(a, NOW - H + 60)
    assert {u["state"] for u in m["units"]} == {"healthy"}, m["units"]  # then: ran, current, clean
    calc_ran(a, c, NOW, "*: " + OOM)
    loop_ran(a, NOW)
    _not_judged_everywhere(a, morning(a), UNITS, "Sensor flatlined", "out of memory")


def test_a_rule_with_no_recorded_run_is_not_judged(site):
    a, c = site
    with a.pool.connection() as conn:
        conn.execute("UPDATE calcs SET last_run_at = NULL WHERE id = ?", (c,))
    _not_judged_everywhere(a, morning(a), UNITS, "Sensor flatlined", "no recorded run")


# ------------------------------------------------------------------ per target, '*', unreadable, switched off


def test_a_chunk_that_failed_makes_only_its_units_not_judged(site):
    a, c = site
    calc_ran(a, c, NOW - 60, None, rows={uri("alpha.e1.dat"): "MemoryError: chunk", uri("alpha.e2.dat"): "MemoryError: chunk"})
    m = morning(a)
    _not_judged_everywhere(a, m, ("e1", "e2"), "Sensor flatlined", "out of memory")
    u = by_equip(m)
    assert u[equip("e3")]["state"] == u[equip("e4")]["state"] == "healthy", m["units"]


def test_the_reader_is_read_by_position_and_its_every_target_entry_covers_every_unit(site, monkeypatch):
    """#404b's reader: it never raises (an unreadable filter is one "every target" entry) and lists a target while
    any of its time is not judged: (target, at, reason, spans, now), read by position; spans ((from, to), ...) its
    time not judged, now whether the calc's latest run itself could not check it. A listed target is not checked as
    of now when that 5th field is true, no run is recorded, it has no span, or a span is open or malformed; when the
    field is false its spans are time from earlier runs, judged since: past time not judged (time_not_judged for its
    days), and the unit is checked now (#403 integrate ruling 2, review HIGH-1: span ends are never compared with
    the run's wall time)."""
    from baler.single import calc_unchecked, unit_health

    a, c = site
    T = uri("alpha.e1.dat")
    rows = {c: [(T, NOW - H, "MemoryError: chunk", ((NOW - 2 * H, None),), False)]}  # open: no end yet
    monkeypatch.setattr(calc_unchecked, "unchecked_targets", lambda app, cid: list(rows.get(cid, [])))
    calc_ran(a, c, NOW - 30)  # the signature changes: what the reader says is read again
    _not_judged_everywhere(a, morning(a), ("e1",), "Sensor flatlined", "out of memory")
    # the latest run could not check it (5th field), its span ending a lag before that run's wall time
    rows[c] = [(T, NOW - H, "MemoryError: chunk", ((NOW - 3 * H, NOW - 2 * H), (NOW - H, NOW - 80)), True)]
    calc_ran(a, c, NOW - 20)
    _not_judged_everywhere(a, morning(a), ("e1",), "Sensor flatlined", "out of memory")
    # past only: the latest run checked it; its spans are earlier runs' time: checked now, never "not checked"
    rows[c] = [(T, NOW - 2 * H, "MemoryError: chunk", ((NOW - 3 * H, NOW - 2 * H),), False)]
    calc_ran(a, c, NOW - 10)
    u = by_equip(morning(a))[equip("e1")]
    assert u["state"] == "healthy" and not any(x["code"] == "target_unchecked" for x in u.get("reasons") or []), u
    [r] = [x for x in unit_health.rules(a, NOW) if x.calc_id == c]
    assert T not in r.unchecked and r.whole is None, r
    # a row of the reader's earlier shape (no 5th field) or no span: not checked now
    assert unit_health.unchecked_now((T, 1.0, "x", ((1.0, 2.0),)), 10.0)
    assert unit_health.unchecked_now((T, 1.0, "x", (), False), 10.0)
    # with no run recorded, every listed target is not checked now, whatever its spans
    assert unit_health.unchecked_now(rows[c][0], None)
    rows[c] = [("*", NOW - H, "its targets filter doesn't read: expected a tag name", ((NOW - 2 * H, None),), True)]
    calc_ran(a, c, NOW - 5)
    _not_judged_everywhere(a, morning(a), UNITS, "Sensor flatlined", "filter doesn't read")


def _fault_calc(a):
    c2 = calcs.save(a, {"name": "Valve fault (calc)", "shape": "periods", "targets": RULE["filter"],
                        "expr": "his > 10", "form": "frame", "lookback_min": 60, "step": 900,
                        "severity": "warning"}, "admin@example.com")["id"]
    calc_ran(a, c2, NOW - 60)
    return c2


def test_a_stored_open_fault_on_a_point_its_rule_did_not_judge_now_is_not_fault_now(site):
    """Rule 1 again (#404's review): a fault reads "now" only if its rule judged that point as of now. A stale
    stored open fault on a point of a chunk that failed reads "not judged since <time>", and its unit is
    not judged; the same fault on a point that was judged stays "Fault now"."""
    a, _c = site
    c2 = _fault_calc(a)
    with a.pool.connection() as conn:
        for e in ("e1", "e2"):
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                         "inputs_why, calc_id, version) VALUES (?, ?, 'm', 'warning', ?, 1, 'reporting', ?, 1)",
                         (f"calc:{c2}", uri(f"alpha.{e}.hv"), NOW - 3 * H, c2))
    fx.sync(a, NOW)
    calc_ran(a, c2, NOW - 60, None, rows={uri("alpha.e1.hv"): "MemoryError: chunk"})
    m = morning(a)
    u = by_equip(m)
    assert u[equip("e2")]["state"] == "fault" and u[equip("e2")]["words"].startswith("Fault now"), u[equip("e2")]
    x = u[equip("e1")]
    assert x["state"] == "not_judged" and "Fault now" not in x["words"], x
    assert "Open finding, not judged since" in x["words"] and "Valve fault (calc)" in x["words"], x
    _adds_up(m)
    [f] = [f for f in fx.listing(a, _everything(), SITE["alpha"], "all", NOW) if f["subject"] == equip("e1")]
    assert f["state_word"].startswith("Not judged since") and "out of memory" in f["state_word"], f["state_word"]
    assert "happening now" not in f["sentence"], f["sentence"]


def test_a_calc_whose_filter_no_longer_reads_with_a_whole_failure_is_not_judged_and_never_a_500(site):
    """Caveat (i): the reader raises; every unit the rule might touch is not judged, the page still answers."""
    import json

    a, c = site
    calc_ran(a, c, NOW - 60, "*: " + OOM)
    with a.pool.connection() as conn:
        d = json.loads(conn.execute("SELECT definition FROM calc_versions WHERE calc_id = ?", (c,)).fetchone()[0])
        d["targets"] = "point and (("
        conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ?", (json.dumps(d), c))
    m = morning(a)
    _not_judged_everywhere(a, m, UNITS, "Sensor flatlined")


def test_a_calc_switched_off_by_a_person_is_not_a_failure_and_the_unit_says_it_was_not_checked(site):
    a, c = site
    calcs.switch(a, c, False, "admin@example.com")
    m = morning(a)
    assert {u["state"] for u in m["units"]} == {"healthy"}, m["units"]
    assert all("not checked by Sensor flatlined (switched off)" in u["words"] for u in m["units"]), m["units"]


# ------------------------------------------------------------------ point_status speaks for the sensor


def test_point_status_does_not_call_a_point_ok_when_its_reporting_rule_failed(tmp_path, monkeypatch):
    import time

    from baler.single import point_status

    monkeypatch.setattr(point_status, "TTL", 0.0)
    a, _c = build(tmp_path)
    try:
        spec = rule_packs.RULES["sensor_stale"]
        s = calcs.save(a, {"name": spec["name"], "shape": "periods", "targets": spec["filter"], "expr": spec["code"],
                           "form": "frame", "lookback_min": spec["lookback_min"], "step": spec["step"],
                           "severity": "info", "pack_rule": "sensor_stale"}, "admin@example.com")["id"]
        with a.pool.connection() as conn:  # on the instance it is a rule moved to a calc
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, calc_id) VALUES "
                         "('r-stale', ?, ?, ?, 0, 'sensor_stale', ?)", (spec["name"], spec["filter"], spec["code"], s))
            conn.execute("UPDATE calc_versions SET definition = json_set(definition, '$.rule_id', 'r-stale') "
                         "WHERE calc_id = ?", (s,))
        calc_ran(a, s, time.time() - 30)

        def status():
            return {r["curStatus"] for r in a.backend.read_filter("point and his and sensor", None)}, \
                [str(r.get("curErr") or "") for r in a.backend.read_filter("point and his and sensor", None)]
        assert status()[0] == {"ok"}, status()  # ran, current, clean: judged and reporting
        calc_ran(a, s, time.time() - 30, "*: " + OOM)
        st, errs = status()
        assert st == {"unknown"} and all("Sensor not reporting" in e and "out of memory" in e for e in errs), (st, errs)

    finally:
        a.close()


# ------------------------------------------------------------------ the findings header: actions never change it


def _header(a, fid, now=NOW):
    p = fx.public(a, fx.load(a, fid), ADMIN, now)
    return p["judgeable"]["now_words"], p["sentence"], p["state_word"]


ACTIONS = [("ack", {}), ("assign", {"owner_name": "Pat", "owner_email": "pat@example.com"}),
           ("snooze", {"until": NOW + D}), ("wontfix", {"reason": fx.WONTFIX_REASONS[0]}),
           ("fixed", {"done": "replaced the actuator"})]


@pytest.mark.parametrize("cause", ["rule failed", "data stopped"])
@pytest.mark.parametrize("action,req", ACTIONS, ids=[x[0] for x in ACTIONS])
def test_an_action_on_a_not_judged_finding_leaves_its_headers_health_words_unchanged(tmp_path, cause, action, req):
    a, _c = build(tmp_path, stopped=("e1",) if cause == "data stopped" else ())
    try:
        with a.pool.connection() as conn:
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                         "inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')",
                         (uri("alpha.e1.hv"), NOW - 6 * H))
        fx.sync(a, NOW)
        [fid] = [f["id"] for f in fx.listing(a, _everything(), SITE["alpha"], "all", NOW) if f["subject"] == equip("e1")]
        if cause == "rule failed":
            loop_ran(a, NOW - 60, "ZeroDivisionError: division by zero")
        words, sentence, _sw = _header(a, fid)
        assert "not judged" in words and "not happening now" not in sentence, (words, sentence)
        if cause == "rule failed":
            assert RULE["name"] in words and "ZeroDivisionError" in words, words
        fx.act(a, fid, action, req, OPERATOR, now=NOW + 60)
        after, sentence2, state_word = _header(a, fid, NOW + 60)
        assert after == words, (action, words, after)
        assert "not happening now" not in sentence2 and "not happening now" not in state_word, (sentence2, state_word)
        assert not sentence2.endswith("; not happening now."), sentence2
    finally:
        a.close()


# ------------------------------------------------------------------ open findings: never healthy


def test_a_unit_with_an_open_finding_raised_by_hand_is_never_healthy(site):
    a, _c = site
    f, _ = fx.raise_finding(a, {"equip": "@" + equip("e1"), "title": "Belt squeals"}, OPERATOR, _everything(), now=NOW)
    m = morning(a)
    u = by_equip(m)[equip("e1")]
    assert u["state"] != "healthy" and "Healthy" not in u["words"], u
    assert f"Open finding F-{f['number']}, raised by hand" in u["words"], u
    _adds_up(m)


def test_a_unit_whose_only_finding_is_not_happening_now_is_not_counted_in_fault(tmp_path):
    """Rule 9: 150 units with history findings gave fault 150 and healthy 0 with one real fault. A fault found in
    history and not happening now is its own part of the census, and the parts add up."""
    a, _c = build(tmp_path)
    try:
        with a.pool.connection() as conn:
            for e in ("e1", "e2"):  # cleared before findings arrived: found in history
                conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
                             "inputs_valid, inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, ?, 1, 'reporting')",
                             (uri(f"alpha.{e}.hv"), NOW - 10 * H, NOW - 9 * H))
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                         "inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')", (uri("alpha.e3.hv"), NOW - H))
        fx.sync(a, NOW)
        m = morning(a)
        u = by_equip(m)
        assert u[equip("e3")]["state"] == "fault", u[equip("e3")]
        for e in ("e1", "e2"):
            assert u[equip(e)]["state"] not in ("fault", "healthy"), u[equip(e)]
            assert "not now" in u[equip(e)]["words"], u[equip(e)]
        assert m["totals"]["fault"] == 1 and m["totals"]["fault_earlier"] == 2 and m["totals"]["healthy"] == 1, m["totals"]
        _adds_up(m)
        # and whether it is healthy-as-of-now still needs its rules to have run: one that failed makes it not judged
        loop_ran(a, NOW - 60, "ZeroDivisionError: division by zero")
        m = morning(a)
        assert by_equip(m)[equip("e1")]["state"] == "not_judged", by_equip(m)[equip("e1")]
        _adds_up(m)
    finally:
        a.close()


# ------------------------------------------------------------------ #416: an alarm about the system always notifies


def _target(a):
    """A webhook target; the tests replace deliver, so nothing is sent (port 9, discard: never a test server's)."""
    from baler.single import notify

    with a.pool.connection() as conn:
        conn.execute("INSERT INTO notify_targets (id, name, kind, target, min_severity, delay_min, on_clear, enabled, "
                     "created_at) VALUES ('t1', 'on call', 'webhook', 'http://127.0.0.1:9/x', 'info', 0, 1, 1, 0)")
    return notify


def test_a_connector_alarm_notifies_once_when_it_opens_once_when_it_clears_and_never_while_its_count_rises(
        tmp_path, monkeypatch):
    import time

    from baler.single import fault_validity

    a, _c = build(tmp_path)
    try:
        notify = _target(a)
        sent = []
        monkeypatch.setattr(notify, "deliver", lambda t, ev, al: (sent.append((al["id"], ev)), (True, None))[1])
        now = time.time()
        msg = "BACnet/Modbus connector (Windrow) not answering since {}: last exit 1, {} restarts"
        with a.pool.connection() as conn:
            aid = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES "
                               "('connector:bacnet', 'urn:baler:connector/windrow/process', ?, 'critical', ?) "
                               "RETURNING id", (msg.format(now, 1), now)).fetchone()[0]
        fault_validity.stamp_pending(a, now - D, now)
        notify.dispatch(a, now + 1)
        assert sent == [(aid, "open")], sent
        for n in (2, 3, 4):  # it exits again: its count rises in the message, the row stays one alarm
            with a.pool.connection() as conn:
                conn.execute("UPDATE alarms SET message = ? WHERE id = ?", (msg.format(now, n), aid))
            notify.dispatch(a, now + n)
        assert sent == [(aid, "open")], sent
        with a.pool.connection() as conn:
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (now + 10, aid))
        notify.dispatch(a, now + 11)
        notify.dispatch(a, now + 12)
        assert sent == [(aid, "open"), (aid, "clear")], sent
    finally:
        a.close()


def test_a_point_alarm_with_no_reading_before_it_began_stays_unnotified(tmp_path, monkeypatch):
    import time

    from baler.single import fault_validity

    a, _c = build(tmp_path)
    try:
        notify = _target(a)
        sent = []
        monkeypatch.setattr(notify, "deliver", lambda t, ev, al: (sent.append((al["id"], ev)), (True, None))[1])
        now = time.time()
        with a.pool.connection() as conn:  # its point's history starts at NOW - D, long after this began
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES "
                         "('r-hc', ?, 'm', 'warning', ?)", (uri("alpha.e1.hv"), NOW - 3 * D))
            conn.execute("UPDATE notify_targets SET created_at = ?", (NOW - 4 * D,))
        fault_validity.stamp_pending(a, NOW - 4 * D, now)
        notify.dispatch(a, now)
        assert sent == [], sent
    finally:
        a.close()


# ------------------------------------------------------------------ the reasons' codes (shared with #428)


def _scenario(name, tmp_path, monkeypatch):
    """A site where `name` happens; returns the app (every way this module's functions say "not judged")."""
    import json

    a, c = build(tmp_path, stopped=("e1",) if name in ("not_reporting", "finding_not_judged") else ())
    with a.pool.connection() as conn:
        sql = {
            "switched_off_after_failure": ("UPDATE calcs SET enabled = 0, last_error = ?", ("*: " + OOM,)),
            "rule_never_ran": ("UPDATE calcs SET last_run_at = NULL", ()),
            "rule_stale": ("UPDATE calcs SET last_run_at = ?", (NOW - 3 * H,)),
            "catching_up": ("UPDATE calcs SET behind = 1", ()),
            "no_rule_checks": ("UPDATE rules SET enabled = 0", ()),
            # #466: the AHUs' one equipment rule reads a cooling valve none of them has
            "points_missing": ("UPDATE rules SET code = ? WHERE id = 'r-hc'",
                               ("held(his.gt(10) & sib('cool and valve and cmd').gt(10), 30)",)),
            "time_not_judged": (("INSERT INTO calc_failed (calc_id, version, stage, target, kind, from_ts, to_ts, steps, "
                                "error, first_at, last_at) VALUES (?, 1, 0, ?, 'error', ?, ?, 4, 'boom', ?, ?)"),
                                (c, uri("alpha.e1.dat"), NOW - 2 * H, NOW - H, NOW - H, NOW - H)),
            "finding_not_judged": (("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                                   "inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')"),
                                   (uri("alpha.e1.hv"), NOW - 6 * H)),
        }.get(name)
        if sql:
            conn.execute(*sql)
        if name == "filter_unreadable":
            d = json.loads(conn.execute("SELECT definition FROM calc_versions WHERE calc_id = ?", (c,)).fetchone()[0])
            conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ?",
                         (json.dumps({**d, "targets": "point and (("}), c))
    if name == "rule_failed":
        calc_ran(a, c, NOW - 60, "*: " + OOM)
    elif name == "target_unchecked":
        calc_ran(a, c, NOW - 60, None, rows={uri("alpha.e1.dat"): "MemoryError: chunk"})
    elif name == "no_trended_points":
        from baler.haystack_import import import_records

        import_records(a.store, [oh.from_hayson(r) for r in [
            _rec("alpha", site=True, tz="Toronto", dis="Alpha Campus"),
            _rec("alpha.e5", equip=True, ahu=True, siteRef="@alpha", dis="AHU e5")]], "site")
    elif name == "rule_could_not_judge":  # #466: its last word on every valve: not judged, data too coarse
        with a.pool.connection() as conn:
            conn.executemany("INSERT INTO rule_judgement (rule_id, point_uri, judged, reason, detail, share, at) "
                             "VALUES ('r-hc', ?, 0, 'data too coarse', NULL, 1.0, ?)",
                             [(uri(f"alpha.{e}.hv"), NOW - 60) for e in UNITS])
    elif name == "other_source":
        monkeypatch.setattr(fm, "NOT_JUDGED", [lambda app, site, now: [{"equip": equip("e1"), "reason": "a gap"}]])
    elif name == "sensor_stuck":  # #474: every point a check reads is stuck at one value (point_status.stuck)
        from baler.single import unit_health

        stuck = {u: {"dis": u.rsplit("/", 1)[-1], "words": "Stuck at 1 since x"} for u in fx.reporting(a, NOW)["map"]}
        monkeypatch.setattr(unit_health, "stuck_points", lambda app, now: stuck)
    elif name in ("finding_not_judged", "rule_switched_off", "rule_deleted"):
        if name != "finding_not_judged":  # a stored open fault, then its rule switched off or deleted
            with a.pool.connection() as conn:
                conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                             "inputs_why) VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')",
                             (uri("alpha.e1.hv"), NOW - 3 * H))
        fx.sync(a, NOW)
        with a.pool.connection() as conn:
            conn.execute({"rule_switched_off": "UPDATE rules SET enabled = 0 WHERE id = 'r-hc'",
                          "rule_deleted": "DELETE FROM rules WHERE id = 'r-hc'"}.get(name, "SELECT 1"))
    return a


SCENARIOS = ("rule_failed", "target_unchecked", "filter_unreadable", "switched_off_after_failure", "rule_never_ran",
             "rule_stale", "catching_up", "not_reporting", "no_trended_points", "no_rule_checks", "finding_not_judged",
             "time_not_judged", "other_source", "rule_switched_off", "rule_deleted", "points_missing",
             "rule_could_not_judge", "sensor_stuck")


def test_every_reason_code_is_in_reasons_and_reasons_has_none_unused(tmp_path, monkeypatch):
    """The codes are discovered from what the functions return (Today's units and its census by reason, the
    export's not-judged sheet, each finding's judgeable) over fixtures that make each happen, never from a second
    list: every code returned is in REASONS, and every code in REASONS is returned by some fixture."""
    from baler.single import unit_health

    seen: dict[str, set] = {}
    for i, name in enumerate(SCENARIOS):
        with monkeypatch.context() as mp:
            a = _scenario(name, tmp_path / str(i), mp)
            try:
                m = morning(a)
                got = {x["code"] for u in m["units"] for x in u["reasons"]}
                assert all(set(x) == {"code", "words"} and x["words"] for u in m["units"] for x in u["reasons"])
                assert all(u["reasons"] for u in m["units"] if u["state"] in ("not_judged", "not_reporting")), m["units"]
                assert set(m["not_judged_by"]) == got, (m["not_judged_by"], got)
                got |= {c for r in fm.not_judged_rows(a, SITE["alpha"], _everything(), NOW) for c in r["codes"]}
                got |= {f["judgeable"]["code"] for f in fx.listing(a, _everything(), SITE["alpha"], "all", NOW)
                        if f["judgeable"].get("code")}
                seen[name] = got
            finally:
                a.close()
    returned = set().union(*seen.values())
    assert returned <= set(unit_health.REASONS), returned - set(unit_health.REASONS)
    assert set(unit_health.REASONS) <= returned, ("never returned", set(unit_health.REASONS) - returned, seen)
    assert len(set(unit_health.REASONS)) == len(unit_health.REASONS)
    with pytest.raises(ValueError):  # a code outside the one list is refused where reasons are made
        unit_health.reason("device_offline", "a device")
