"""#403 review round 3: a calc's steps that raised are time its rule did not judge, and the clear clock says so.

HIGH-1: when some of a periods calc's steps raise, calc_periods.run records the time in calc_failed and the run
itself carries no error; the run history read a clean run, so a day the calc raised for 12 hours counted as clear
and the fix was verified. LOW-1: a verify refused because the clock restarted on unjudged rule time said no code.
LOW-2: record_run's read-then-write of the run history is one transaction.

The first test is the reviewer's probe (round 2, at 71e2105), kept as written with its code check added."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    RULE,
    D,
    H,
    _everything,
    app,
    uri,
    write,
)

from baler.single import calc_engine, calcs, unit_health
from baler.single import findings as fx

TOUCHY = "(1 / 0) if (latest > 90).any() else latest > 75"  # raises on a step that reads over 90


def _all(a, now):
    return fx.listing(a, _everything(), state="all", now=now)


def _calc_fixed(a, history_err=None, expr="his > 10", form="frame", runs=True):
    """A fault calc (periods) on alpha.ahu1.hv; its fault cleared three days before NOW; reported fixed; clean data
    NOW..NOW+9d; its run history clean throughout (or failed for 12 h on NOW+3d with history_err). From the probe."""
    c = calcs.save(a, {"name": "Valve fault (calc)", "shape": "periods", "targets": RULE["filter"],
                       "expr": expr, "form": form, "lookback_min": 60, "step": 900,
                       "severity": "warning"}, "admin@example.com")["id"]
    key = f"calc:{c}"
    with a.pool.connection() as conn:
        conn.execute("UPDATE rules SET enabled = 0 WHERE id = 'r-hc'")
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, inputs_valid, "
                     "inputs_why, calc_id, version) VALUES (?, ?, 'm', 'warning', ?, ?, 1, 'reporting', ?, 1)",
                     (key, uri("alpha.ahu1.hv"), NOW - 3 * D + H, NOW - 3 * D + 2 * H, c))
        conn.execute("UPDATE calcs SET last_run_at = ?, last_error = NULL, failures = 0 WHERE id = ?",
                     (NOW - 3 * D + 3 * H - 60, c))
    fx.sync(a, NOW - 3 * D + 3 * H)
    [f] = [g for g in _all(a, NOW - 3 * D + 3 * H) if g["rule_id"] == key]
    fx.act(a, f["id"], "fixed", {"done": "replaced the valve actuator"}, OPERATOR, now=NOW - 3 * D + 4 * H)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv"):
        write(a, p, NOW, NOW + 9 * D)
    if runs:
        with a.pool.connection() as conn:
            spans = [(NOW - 60 * D, NOW + 30 * D, None)] if not history_err else [
                (NOW - 60 * D, NOW + 3 * D, None), (NOW + 3 * D, NOW + 3 * D + 12 * H, history_err),
                (NOW + 3 * D + 12 * H + 60, NOW + 30 * D, None)]
            conn.executemany("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, ?, "
                             "900)", [(key, s, e, err) for s, e, err in spans])
            conn.execute("UPDATE calcs SET last_run_at = ? WHERE id = ?", (NOW + 9 * D - 120, c))
    return c, f


def _verify(a, fid, now):
    try:
        fx.act(a, fid, "verify", {}, OPERATOR, now=now)
        return None
    except fx.FindingError as exc:
        return exc


@pytest.mark.parametrize("how", ["control_history_failed", "steps_raised_calc_failed"])
def test_a_day_the_calc_raised_for_12_hours_is_not_a_clear_day(app, how):  # noqa: F811
    c, f = _calc_fixed(app, "ZeroDivisionError: x" if how == "control_history_failed" else None)
    if how == "steps_raised_calc_failed":
        # what calc_periods.run records when some steps of a pass raised (not every one): calc_failed '*' kind
        # error for the time not judged; the run itself has no error (a row written before the engine recorded
        # such time in the run history: the clear check reads calc_failed too)
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO calc_failed (calc_id, version, stage, target, kind, from_ts, to_ts, steps, error, "
                         "first_at, last_at, tries) VALUES (?, 1, 0, '*', 'error', ?, ?, 48, "
                         "'ZeroDivisionError: x', ?, ?, 3)", (c, NOW + 3 * D, NOW + 3 * D + 12 * H, NOW + 3 * D,
                                                              NOW + 3 * D + 12 * H))
    fx.sync(app, NOW + 9 * D - 60)
    cs = fx.load(app, f["id"])["check_state"]
    refused = _verify(app, f["id"], NOW + 9 * D)
    assert refused is not None, f"{how}: verified although its rule did not judge 12 h of NOW+3d: {cs}"
    want = "rule_failed" if how == "control_history_failed" else "time_not_judged"
    assert cs["status"] == "waiting" and (cs.get("restarted") or {}).get("code") == want, cs
    assert refused.code == want, (refused, refused.code)  # LOW-1: the restart's own code


def test_a_calc_step_that_raises_in_the_engine_restarts_the_clear_clock_and_verify_is_refused(app):  # noqa: F811
    """The engine itself: a pass whose steps raise for 12 h of NOW+3d (some steps, not every one) records that time
    in the calc's run history; the clear clock restarts after it and verify is refused with its code."""
    c, f = _calc_fixed(app, expr=TOUCHY, form="window", runs=False)
    key = f"calc:{c}"
    write(app, "alpha.ahu1.hv", NOW + 3 * D, NOW + 3 * D + 12 * H, value=lambda t: 95.0)  # the steps that raise
    with app.pool.connection() as conn:  # the calc ran clean throughout before this pass judged the history
        conn.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, 900)",
                     (key, NOW - 60 * D, NOW + 9 * D - 300))
        conn.execute("DELETE FROM calc_spans WHERE calc_id = ?", (c,))
    for _ in range(40):  # catch up through the history, as the engine does
        [r] = [x for x in calc_engine.tick(app, int((NOW + 9 * D - 240) * 1000)) if x["id"] == c]
        if not r.get("behind"):
            break
    assert r.get("error") is None, r  # some steps raised, not every one: the run itself carries no error
    with app.pool.connection() as conn:
        raised = conn.execute("SELECT from_ts, to_ts FROM calc_failed WHERE calc_id = ? AND kind = 'error'",
                              (c,)).fetchall()
    assert raised and any(a <= NOW + 3 * D + 6 * H <= b for a, b in raised), raised
    with app.pool.connection() as conn:  # the run history holds that time itself: read with calc_failed gone (its
        conn.execute("DELETE FROM calc_failed WHERE calc_id = ?", (c,))  # records stop counting at a new version)
    fx.sync(app, NOW + 9 * D - 60)
    cs = fx.load(app, f["id"])["check_state"]
    assert cs["status"] == "waiting" and (cs.get("restarted") or {}).get("code") == "time_not_judged", cs
    assert cs["days_clear"] <= 5, cs  # the clock restarted after NOW+3d+12h: never 7 clear days
    refused = _verify(app, f["id"], NOW + 9 * D)
    assert refused is not None and refused.code == "time_not_judged", refused


def test_verify_refused_on_a_restart_for_unjudged_rule_time_says_the_restarts_code(app):  # noqa: F811
    """LOW-1: refused while the clock is waiting after a restart for time the rule did not judge: its code."""
    _c, f = _calc_fixed(app, "MemoryError: chunk")
    fx.sync(app, NOW + 9 * D - 60)
    cs = fx.load(app, f["id"])["check_state"]
    assert cs["status"] == "waiting" and cs["restarted"]["code"] == "rule_failed", cs
    refused = _verify(app, f["id"], NOW + 9 * D)
    assert refused is not None and refused.code == "rule_failed", (refused, getattr(refused, "code", None))


def test_record_run_never_bridges_a_failure_in_order_or_out_of_order(app):  # noqa: F811
    """The reviewer's second probe (it held at 71e2105): kept as a guard."""
    from baler.single import alarms

    t0 = NOW
    for at, err in [(t0, None), (t0 + 60, None), (t0 + 120, "boom"), (t0 + 180, None), (t0 + 240, None)]:
        alarms.record_run(app, "r-x", at, err)
    g = unit_health.unjudged(app, "r-x", [], t0, t0 + 240)
    assert any(x["start"] <= t0 + 120 < x["end"] for x in g), g
    for at, err in [(t0 + 1000, None), (t0 + 1060, None), (t0 + 1030, "late fail"), (t0 + 1120, None)]:
        alarms.record_run(app, "r-y", at, err)
    g = unit_health.unjudged(app, "r-y", [], t0 + 1000, t0 + 1120)
    assert any(x["start"] <= t0 + 1030 < x["end"] for x in g), g
    for at, un in [(t0, {}), (t0 + 60, {"urn:t": "x"}), (t0 + 120, {}), (t0 + 180, {"urn:t": "y"})]:
        with app.pool.connection() as conn:
            unit_health.record_run(conn, "r-z", at, None, 60, un)
    g = unit_health.unjudged(app, "r-z", ["urn:t"], t0, t0 + 240)
    assert any(x["code"] == "target_unchecked" and x["start"] <= t0 + 60 for x in g), g


class _Spy:
    """A connection that notes, for every statement, whether it ran inside a transaction."""

    def __init__(self, conn):
        self.conn, self.seen = conn, []

    def execute(self, q, *args):
        self.seen.append((" ".join(q.split()[:3]), self.conn.sql.in_transaction))
        return self.conn.execute(q, *args)

    @contextmanager
    def transaction(self):
        with self.conn.transaction():
            yield self

    def __getattr__(self, name):
        return getattr(self.conn, name)


def test_record_runs_read_then_write_of_the_run_history_is_one_transaction(app):  # noqa: F811
    """LOW-2: the loop and POST /rules/<id>/run can't interleave between reading a rule's latest span and writing
    it: every statement record_run makes on rule_runs runs inside one transaction (BEGIN IMMEDIATE takes the write
    lock before the read). Deterministic: no threads, the statements are watched."""
    with app.pool.connection() as conn:
        spy = _Spy(conn)
        unit_health.record_run(spy, "r-hc", NOW, None)
        unit_health.record_run(spy, "r-hc", NOW + 60, "boom", unchecked={"urn:t": "x"})
    runs = [(q, inside) for q, inside in spy.seen if "rule_runs" in q or q.startswith("SELECT rowid")]
    assert runs and all(inside for _q, inside in runs), spy.seen
