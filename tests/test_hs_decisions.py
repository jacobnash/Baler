"""The health and safety check's decisions (todo/rule-engine-audit.md, review round 7, H-A to H-D): whether a rule
that is no energy-saving pack rule by identity is an energy-saving one is `equivalent`, `not_equivalent` or
`undecided`, each with a reason; only a completed behaviour run decides; the decision is stored and every judging
path only reads it; the run has no write path to the real site, never starts with code confinement incomplete,
and has one 30 s budget in all.

Every test here fails on ddb3f52 on an assertion (results/rule-engine-fails-before-r8-ddb3f52.txt): the helpers
below fall back to the old API (energy_saving decided in the caller's thread, True or False) where the new one is
absent. Adapted from the round-7 reviewer's reproducers (test_hs_gate.py, test_hs_gate2.py)."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_rule_engine_review import T0, T1, U, _id, _short, app  # noqa: F401 - the module-scoped review site

from baler.single import health_safety as hs
from baler.single import rule_packs

SPEC = rule_packs.RULES["ahu_heat_cool"]
F, BODY = SPEC["filter"], SPEC["code"]
EV = "h = his.gt(10)\n" + BODY.replace("his.gt(10)", "h")  # an equivalent copy the shape doesn't know
UNDECIDED_WORDS = ("not judged: couldn't confirm this isn't energy-saving advice (health and safety check "
                   "couldn't run: ")
REF = {"key": "ref", "filter": F, "code": BODY, "form": "frame", "lookback_min": SPEC["lookback_min"]}
HAS_NEW = hasattr(hs, "decide")


def _rule(code, rid="cand"):
    return {"id": rid, "name": rid, "filter": F, "code": code, "form": "frame", "lookback_min": SPEC["lookback_min"],
            "severity": "warning"}


def _crash(code, how):
    """`code` that does `how` only on the synthetic site (its readers are made by _readers), as written otherwise."""
    return f"if '_readers' in getattr(read_all, '__qualname__', ''):\n    {how}\n" + code


def _decide(app, rule, force=True):  # noqa: F811
    """The explicit decision step (new); before, there was none: the hot path decided."""
    if HAS_NEW:
        return hs.decide(app, rule, force=force)
    return None


def _state(app, rule):  # noqa: F811
    """The stored decision as the hot path reads it; before: energy_saving's bool, run in the caller's thread."""
    if hasattr(hs, "decision"):
        return hs.decision(app, rule)
    hs._SAME.clear()
    return ("equivalent" if hs.energy_saving(rule, app) else "not_equivalent"), ""


def _run(app, rules):  # noqa: F811
    """(results or None, why) of a run on the synthetic site."""
    if hasattr(hs, "run_behaviour"):
        return hs.run_behaviour(app, rules)
    return hs.behaviour(app, rules), None


# ------------------------------------------------------------------ H-A: three states, undecided visibly

CRASHES = {"SystemExit": "raise SystemExit(3)", "RuntimeError": "raise RuntimeError('boom')",
           "os._exit": "import os; os._exit(1)", "allocation bomb": "x = [bytearray(10**8) for _ in range(40)]"}


@pytest.mark.parametrize("what", sorted(CRASHES))
def test_a_crash_on_the_synthetic_site_is_undecided_and_marked_equipment_reads_not_judged(app, what):  # noqa: F811
    """H-A: a candidate that crashes (SystemExit, os._exit, RuntimeError, an allocation bomb) under the check was
    silently "not equivalent", so it judged S2 AHU-2 (an operating room) for energy. Now: undecided, with why; live,
    S2 AHU-2 is not judged, in the words of the design, and S2 AHU-1 (unmarked) is judged as ever."""
    from baler.single import alarms

    rule = _rule(_crash(EV, CRASHES[what]))
    _decide(app, rule)
    state, why = _state(app, rule)
    assert state == "undecided" and why, (what, state, why)
    live = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
    got = {_short(p) for p in live["matches"]}
    assert "s2.ahu1.hcv" in got and "s2.ahu2.hcv" not in got, (what, got)
    said = {_short(p): x for p, x in live["not_judged"].items()}["s2.ahu2.hcv"]["reason"]
    assert said.startswith(UNDECIDED_WORDS) and said == hs.undecided_text(why), said


def test_a_crash_with_the_references_shape_is_not_taken_for_equivalent(app):  # noqa: F811
    """H-A, the other way: a crashing candidate with the reference's shape (its limits changed) was decided
    "equivalent" by its shape alone. The shape only orders the references: undecided."""
    rule = _rule(_crash(BODY.replace("gt(10)", "gt(95)"), "import os; os._exit(1)"))
    _decide(app, rule)
    assert _state(app, rule)[0] == "undecided"


def test_a_rule_with_no_stored_decision_is_undecided_not_checked_yet(app):  # noqa: F811
    """H-A/H-B: a rule never decided (an install from before, a rule just saved) reads undecided, "not checked
    yet", and the read runs nothing (it asks the background worker)."""
    rule = _rule(EV.replace("h = his", "hh = his").replace("held(h ", "held(hh "))
    runs = []
    real = app.console.run
    app.console.run = lambda *a, **k: (runs.append(1), real(*a, **k))[1]
    try:
        state, why = _state(app, rule)
    finally:
        app.console.run = real
    assert (state, runs) == ("undecided", []), (state, why, runs)
    assert why == "not checked yet"


def test_a_completed_run_still_decides_both_ways(app):  # noqa: F811
    """Over-suppression is a regression too: the intermediate-name copy (EV) is equivalent, and a rule that does
    something else (| for &) is not_equivalent; both read so from the store, and live S2 AHU-2 is not judged for
    energy by the copy and judged by the other."""
    from baler.single import alarms

    ev, other = _rule(EV), _rule(BODY.replace(") & sib(", ") | sib("))
    _decide(app, ev)
    _decide(app, other)
    assert _state(app, ev)[0] == "equivalent", _state(app, ev)
    assert _state(app, other)[0] == "not_equivalent", _state(app, other)
    live = alarms.evaluate(app, ev, now=T1 - timedelta(minutes=10))
    assert {_short(p): x for p, x in live["not_judged"].items()}["s2.ahu2.hcv"]["reason"] == hs.REASON
    if HAS_NEW:
        assert hs.withheld(app, other) is None


# ------------------------------------------------------------------ H-C: fail closed

@pytest.mark.parametrize("who", ["engine", "admin", "operator, policy warn"])
def test_with_confinement_incomplete_the_candidate_never_runs(app, monkeypatch, who):  # noqa: F811
    """H-C: Console.refusal let the engine's own runs, admins and policy "warn" run with a confinement layer
    missing, and the shape then decided. Now the behaviour run does not start, whoever asked and whatever the
    policy: undecided, "code confinement incomplete". Shown by the worker never being sent a job."""
    from baler.single import sandbox, script, site_settings

    site_settings.put(app, {"code_confinement": "warn" if "warn" in who else "refuse"}, "admin@example.com")
    monkeypatch.setattr(sandbox, "missing", lambda got: ["namespace", "Landlock"])
    sent = []
    real = script.Worker.send
    monkeypatch.setattr(script.Worker, "send", lambda self, obj: (sent.append(obj), real(self, obj))[1])
    claims = {"engine": None, "admin": {"sub": "admin@example.com", "role": "admin"},
              "operator, policy warn": {"sub": "op@example.com", "role": "operator"}}[who]
    tok = script.STARTED_BY.set(claims)
    try:
        rule = _rule(BODY.replace("gt(10)", "gt(95)"))  # the reference's shape: before, the shape decided
        _decide(app, rule)
        state, why = _state(app, rule)
    finally:
        script.STARTED_BY.reset(tok)
        site_settings.put(app, {"code_confinement": "warn"}, "admin@example.com")
    jobs = [o for o in sent if isinstance(o, dict) and "code" in o]
    assert jobs == [], f"{len(jobs)} job(s) sent to a worker with confinement incomplete"
    assert state == "undecided" and why.startswith("code confinement incomplete"), (state, why)


# ------------------------------------------------------------------ H-B: no write path to anything real

def _snapshot(app, skip=()):  # noqa: F811
    """Every table of the real baler.db, row for row (history included: points, chunks, hot), and the records."""
    out = {}
    with app.pool.connection() as conn:
        for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall():
            if t not in skip:
                out[t] = [tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"').fetchall()]
    out["_records"] = sorted(str(sorted((k, str(v)) for k, v in r.items()))
                             for r in app.backend.read_filter("site or equip or point", None))
    return out


ZAT = "urn:point:haystack~2Fsite~2Fs1.ahu1.vav01.zat"  # the point's id as a script names it (haystack_api.uri_to_ref)
SERIES = "pd.Series([99.0], index=[pd.Timestamp('2026-03-21', tz='UTC')])"
WRITERS = {
    "his_write (the reviewer's)": f"his_write('{ZAT}', {SERIES})",
    "derive_once": f"derive_once('x', {SERIES})",
    "getattr on a bound helper": f"getattr(hunting.__self__, 'his_' + 'write')('{ZAT}', {SERIES})",
    "an alias through a closure": f"_w = short_cycling.__self__.derive_once; _w('y', {SERIES})",
    "the runner module's globals": f"import __main__ as _r; _r._call('his_write', id='{ZAT}', "
                                   "ts=[1774051200000], values=[98.0], unit=None)",
    "the database file itself": "import sqlite3; _c = sqlite3.connect(DB); _c.execute(\"DELETE FROM alarms\"); "
                                "_c.commit()",
    "a calc through a bound helper": "hunting.__self__.derive('z', 'his*0', equip='s1.ahu1')",
}


@pytest.mark.parametrize("what", sorted(WRITERS))
def test_the_candidate_run_leaves_the_real_site_unchanged(app, what):  # noqa: F811
    """H-B: the run kept his_write, derive, derive_once, kpi, rollup and energy, and the reviewer's candidate wrote
    a reading to the real site while the verdict was still True. Now the run's namespace has none of them and the
    console answers no data call from it; shown by effect: every table of the real baler.db (history included) and
    the records are unchanged, row for row, for the reviewer's writer and each disguise (getattr, an alias, a
    closure, module globals, the file itself). A run that reached for the site is undecided, said so."""
    db = str(app.data / "baler.db") if hasattr(app, "data") else ""
    how = WRITERS[what].replace("DB", repr(db))
    cand = _rule(_crash(EV, how))
    before = _snapshot(app)
    got, why = _run(app, [REF, cand])
    assert _snapshot(app) == before, f"{what}: the candidate's run changed the real site"
    assert got is None or not all(g.get("ok") for g in got[1]), (what, why)
    _decide(app, cand)
    assert _snapshot(app, skip=("hs_decisions",)) == {k: v for k, v in before.items() if k != "hs_decisions"}
    assert _state(app, cand)[0] == "undecided", (what, _state(app, cand))


def test_the_run_reports_each_call_it_refused(app):  # noqa: F811
    """A guard says what it refused: a writer that reaches the console's data calls (the runner's _call; his_write
    itself is not in the run's namespace) is undecided because it reached for the real site, named (his_write)."""
    cand = _rule(_crash(EV, WRITERS["the runner module's globals"]))
    got, why = _run(app, [REF, cand])
    assert got is None and why and "his_write" in why and "real site" in why, why


# ------------------------------------------------------------------ H-D: bounded, off the hot path

SLEEPER = _crash(EV, "import time as _t; _t.sleep(5); read_all('curVal == ' + str(_t.time_ns()))")


def test_the_sleeping_candidate_is_undecided_within_one_budget(app):  # noqa: F811
    """H-D: up to 8 passes of 300 s wall and CPU per reference (the reviewer's sleeper took 252 s). Now one budget
    of 30 s in all: undecided, "took too long", within the budget (and a little to start and stop a worker)."""
    rule = _rule(SLEEPER)
    t = time.monotonic()
    box = []
    th = threading.Thread(target=lambda: box.append(_decide(app, rule) if HAS_NEW else _state(app, rule)),
                          daemon=True)
    th.start()
    th.join(hs.BUDGET_S + 15 if hasattr(hs, "BUDGET_S") else 45)
    took = time.monotonic() - t
    assert not th.is_alive(), f"the decision was still running after {took:.0f} s"
    state, why = _state(app, rule)
    assert state == "undecided" and why.startswith("took too long"), (state, why, took)


def _timed(fn, limit):
    box, t = [], time.monotonic()
    th = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    th.start()
    th.join(limit)
    return (time.monotonic() - t) if not th.is_alive() else None


def test_the_engine_tick_and_get_faults_take_no_longer_with_the_sleeper_present(app):  # noqa: F811
    """H-D: the check ran in the caller's thread: the calc engine's tick (replay_many, through _hs_equips) and GET
    /faults (faults.summarize). Now they only read the stored decision: with the sleeper saved as a periods calc and
    a stored fault of it on S2 AHU-2, the tick and the request take no longer than with an ordinary copy."""
    import requests

    from baler.single import calc_engine, calcs
    from baler.single.app import make_server

    def calc(name, code):
        return calcs.save(app, {"name": name, "shape": "periods", "targets": F, "expr": code, "lookback_min": 60,
                                "step": 900, "severity": "warning"}, "admin@example.com")["id"]

    behave = []  # every run of the check's program: none may come from the tick or the request
    real = app.console.run
    app.console.run = lambda code, *a, **k: (behave.append(1) if code is hs._BEHAVE else None, real(code, *a, **k))[1]
    now_ms = int((T1 - timedelta(minutes=5)).timestamp() * 1000)
    plain = calc("plain copy", BODY.replace("gt(10)", "gt(11)"))
    _decide(app, {"filter": F, "code": BODY.replace("gt(10)", "gt(11)"), "form": "frame", "lookback_min": 60})
    behave.clear()  # (the explicit step above ran it: that is the point of it)
    base_tick = _timed(lambda: calc_engine.tick(app, now_ms), 120)
    calcs.delete(app, plain, "test", force=True, reason="a timing baseline, done")
    calc("the sleeper", SLEEPER)
    hostile_tick = _timed(lambda: calc_engine.tick(app, now_ms + 900_000), 120)
    assert base_tick is not None
    assert hostile_tick is not None and hostile_tick <= 2 * base_tick + 5, (base_tick, hostile_tick)
    assert behave == [], f"the tick ran the health and safety check {len(behave)} time(s)"

    with app.pool.connection() as conn:  # a stored fault of the sleeper on S2 AHU-2 (marked) and S2 AHU-1
        for p in ("s2.ahu2.hcv", "s2.ahu1.hcv"):
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, "
                         "lookback_min) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
                         ("sleeper", "sleeper", F, SLEEPER, "warning", 0, time.time(), "frame", 60))
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                         "VALUES (?,?,?,?,?,?)", ("sleeper", U + p, "x", "warning", T0.timestamp() + 86400,
                                                  T0.timestamp() + 86400 + 3600))
    app.accounts.create_user("hs8@example.com", "correct horse battery staple 8", "admin")
    srv = make_server(app, "127.0.0.1", 18421)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:18421"
        tok = requests.post(base + "/auth/login", json={"email": "hs8@example.com",
                                                        "password": "correct horse battery staple 8"}).json()["token"]
        rng = f"{T0.date()}..{T1.date()}"

        def get():
            return requests.get(base + f"/faults?range={rng}", headers={"Authorization": "Bearer " + tok},
                                timeout=120).json()
        took = _timed(get, 60)
        assert took is not None and took < 10, took
        f = get()
        assert "rows" in f, f
        assert behave == [], f"GET /faults ran the health and safety check {len(behave)} time(s)"
        # the rule's page (GET /rules) says its check is undecided, with why
        page = next(r for r in requests.get(base + "/rules", headers={"Authorization": "Bearer " + tok},
                                            timeout=60).json() if r["id"] == "sleeper")
        says = (page.get("health_safety") or {}).get("says") or ""
        assert says.startswith("health and safety check undecided: "), page
    finally:
        srv.shutdown()
        srv.server_close()
        app.console.run = real
    rows = [r for r in f["rows"] if r["rule_id"] == "sleeper"]
    assert [r["equip"] for r in rows] == [_id(app, "s2.ahu1")], rows  # S2 AHU-2 withheld: undecided there
    assert f["totals"]["withheld_hs_undecided"] == 1


def test_a_failure_is_stored_undecided_and_retried_on_a_bounded_schedule(app):  # noqa: F811
    """A failure is stored as undecided with its reason and a retry time, never as a decision; the background
    step retries it once due, and stops after the last retry."""
    rule = _rule(_crash(EV, "raise SystemExit(4)"))
    _decide(app, rule)
    assert HAS_NEW, "no stored decisions"
    with app.pool.connection() as conn:
        tries, next_at = conn.execute("SELECT tries, next_at FROM hs_decisions WHERE rule_hash = ? AND refs = ?",
                                      (hs._hash(hs._norm(rule)), hs.refs_version())).fetchone()
    assert tries >= 1 and next_at is not None and next_at > time.time()
    assert hs.decide(app, rule, force=False)[0] == "undecided"  # not due yet: not run again
    with app.pool.connection() as conn:
        conn.execute("UPDATE hs_decisions SET next_at = 0, tries = ? WHERE rule_hash = ?",
                     (len(hs.RETRY_S), hs._hash(hs._norm(rule))))
    hs.request(app, rule)
    assert hs._hash(hs._norm(rule)) in {hs._hash(r) for r in hs._due(app)}
    hs.decide(app, rule, force=False)
    with app.pool.connection() as conn:
        tries, next_at = conn.execute("SELECT tries, next_at FROM hs_decisions WHERE rule_hash = ?",
                                      (hs._hash(hs._norm(rule)),)).fetchone()
    assert next_at is None and tries == len(hs.RETRY_S) + 1  # the last retry: no more until the rule changes


# ------------------------------------------------------------------ surfaces: undecided is not judged everywhere

def test_undecided_counts_as_not_judged_on_every_surface(app):  # noqa: F811
    """Design item 3: an undecided rule's marked equipment is NOT JUDGED on the Today and site counts (GET /faults'
    judgement), the unit cards (its equipment rows), a dashboard's faults tile and the dashboard report (the
    export), the rule's coverage (alarms.judgement, per rule and point) and the rule's page (GET /rules); never
    clean, ok or green there."""
    from baler.single import alarms, dashboards, faults

    rule = {**_rule(_crash(EV, "raise RuntimeError('surface')"), rid="hs-undecided"), "enabled": True}
    with app.pool.connection() as conn:
        conn.execute("INSERT OR REPLACE INTO rules (id, name, filter, code, severity, enabled, created_at, form, "
                     "lookback_min) VALUES (?,?,?,?,?,?,?,?,?)", (rule["id"], rule["name"], F, rule["code"],
                                                                  "warning", 1, time.time(), "frame", 60))
    _decide(app, rule)
    res = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
    alarms.record_judgement(app, rule, res)
    words = UNDECIDED_WORDS
    cover = [j for j in alarms.judgement(app) if j["rule_id"] == rule["id"]]
    mine = {_short(j["point_uri"]): j for j in cover}
    assert mine["s2.ahu2.hcv"]["judged"] is False or mine["s2.ahu2.hcv"]["judged"] == 0, mine["s2.ahu2.hcv"]
    assert str(mine["s2.ahu2.hcv"]["reason"]).startswith(words), mine["s2.ahu2.hcv"]
    assert mine["s2.ahu1.hcv"]["judged"] in (True, 1)  # unmarked: judged normally
    h = faults.history(app, f"{T0.date()}..{T1.date()}")
    eq = {e["equip"]: e for e in h["judgement"]["equips"]}
    card = eq[_id(app, "s2.ahu2")]
    assert card["state"] in ("not_judged", "not_reporting", "fault") and any(str(x["reason"]).startswith(words)
                                                             for x in card["not_judged"]), card
    assert card["state"] != "healthy" and words in card["says"], card["says"]
    site = h["judgement"]["by_site"][card["site"]]
    assert site["not_judged"] + site["not_reporting"] >= 1 and site["points_not_judged"] >= 1, site
    assert h["judgement"]["points_not_judged"] >= 1
    tile = dashboards._faults_tile(app, None, None, f"{T0.date()}..{T1.date()}")
    assert any(words in x for x in dashboards._not_judged_lines(tile)), dashboards._not_judged_lines(tile)
    v = {"name": "hs", "range": "r", "scope": {}, "generated_at": "2026-03-23T00:00:00",
         "tiles": [{"type": "faults", "title": "Faults", "data": tile}]}
    html, text = dashboards.render_html(v), dashboards.render_text(v)  # the report: as sent and as printed
    assert "couldn&#x27;t confirm this isn&#x27;t energy-saving advice" in html, html[-3000:]
    assert words in text, text
    page = next(r for r in alarms.rules(app) if r["id"] == rule["id"])
    assert _state(app, page)[0] == "undecided"
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rules WHERE id = ?", (rule["id"],))
        conn.execute("DELETE FROM rule_judgement WHERE rule_id = ?", (rule["id"],))


# ------------------------------------------------------------------ the data calls: none commands equipment

def test_the_workers_data_calls_are_exactly_these_and_none_commands_equipment(app, monkeypatch):  # noqa: F811
    """The hostile-author limit (a rule that notices the synthetic site evades the check) is acceptable only because
    rule and calc output is advice, never a command: the worker's data calls (script.Console._call) are exactly
    read_all, his_read, last_before, samples_before, his_write, energy_inputs, calc_derive, derive_point, tile and
    units, found by behaviour (every op name tried, unknown ones refused), and none reaches the write floor (writes.Writes,
    point_write.Commander) or a Haystack pointWrite or invokeAction."""
    import ast
    import inspect

    from baler import point_write
    from baler.single import script, writes

    # (merge of single-node, tf3b: _call wraps the dispatch, Console._data_call, in the write guard)
    src = inspect.getsource(getattr(script.Console, "_data_call", script.Console._call))
    named = {n.comparators[0].value for n in ast.walk(ast.parse(src.strip()))
             if isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and n.left.id == "op"
             and isinstance(n.comparators[0], ast.Constant)}
    tried = named | {"point_write", "pointWrite", "invokeAction", "write", "command", "his_delete", "nope"}
    hit = []

    def trap(name):
        def f(*a, **k):
            hit.append(name)
            raise RuntimeError(f"{name} reached")
        return f

    for cls in (writes.Writes, point_write.Commander):
        for m in [m for m in vars(cls) if callable(getattr(cls, m)) and not m.startswith("__")]:
            monkeypatch.setattr(cls, m, trap(f"{cls.__name__}.{m}"))
    from baler import haystack_api as ha

    for m in ("point_write", "pointWrite", "invoke_action", "invokeAction"):
        if hasattr(ha, m):
            monkeypatch.setattr(ha, m, trap(f"haystack_api.{m}"))
    handled = set()
    for op in sorted(tried):
        try:
            app.console._call({"op": op, "filter": "nothing_here", "ids": [], "id": "nope", "ts": [], "values": [],
                               "t": 0, "n": 1, "name": "", "owner": "nope", "expr": "his", "sites": ["nope"]}, None)
            handled.add(op)
        except ValueError as exc:
            if f"unknown call {op!r}" not in str(exc):
                handled.add(op)
        except Exception:  # noqa: BLE001 - handled (it went past the dispatch), failed on the dummy arguments
            handled.add(op)
    # merge of single-node: tile (tf2 `__tile__`), a dashboard program's mark of which tile it reads for, sets a
    # thread-local index and reads or writes nothing; units, the points' unit tags for convert() and the console's
    # headings, is a read of the graph
    assert handled == {"read_all", "his_read", "last_before", "samples_before", "his_write", "energy_inputs",
                       "calc_derive", "derive_point", "tile", "units"}, sorted(handled)
    assert hit == [], hit
