"""#404 (redone on single-node as sn-issue-404b): a rule over a whole estate, judged in chunks of its points.

"Sensor flatlined" and "Sensor not reporting" read every sensor into one frame, time by point: a cell for every
stamp of any point. Sites report at their own seconds, so the frame grew with the points squared, and at 600
points no pass finished inside the worker's memory. A rule judged a point at a time (rule_packs.each) is judged a
chunk of its points at a time (what a point's periods are, whatever the chunks: test_single_calcs_each). Here:
which rules are judged that way (an edited copy too, while it still judges a point on its own readings); a chunk
that fails leaves only its points not judged, what is stored for them as it was, and the calc degraded, not
failed; a worker that dies is halved down to the point; the targets a calc could not check are recorded
(calc_unchecked) and read by one reader that never raises and lists a target while any of its time is not judged.
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import alarms, calc_engine, calcs, rule_packs
from baler.single import history as hist

END = datetime(2026, 6, 3, 0, 0, tzinfo=timezone.utc)
Q = timedelta(minutes=15)
WHO = "admin@example.com"
PER_SITE = 4
EACH = ["sensor_stale", "sensor_flat", "sensor_temp_range", "sensor_humidity_range"]


def _unchecked_module():
    try:
        return importlib.import_module("baler.single.calc_unchecked")
    except ImportError:
        return None


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def uri(i, per_site=PER_SITE):
    return f"urn:point:haystack/site/s{i // per_site}.e.p{i}"


def build(tmp_path, n, per_site=PER_SITE):
    """`n` numeric sensors, `per_site` to a site, no history yet."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    recs = []
    for s in range((n + per_site - 1) // per_site):
        recs += [_rec(f"s{s}", site=True, tz="UTC"), _rec(f"s{s}.e", equip=True, ahu=True, siteRef=f"@s{s}")]
    for i in range(n):
        s = i // per_site
        recs.append(_rec(f"s{s}.e.p{i}", point=True, his=True, kind="Number", unit="°F", equipRef=f"@s{s}.e",
                         siteRef=f"@s{s}", tz="UTC", sensor=True, temp=True, humidity=True, zone=True, air=True))
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    return app


def write(app, u, rows):
    with hist.writer("engine", "test"), app.pool.connection() as conn:
        hist.write_point_values(conn, [(u, v, t, None) for t, v in rows])


def noisy(k, i=0):
    return 70.0 + ((k * 7 + i) % 13) * 0.1


def seed(app, n, days, per_site=PER_SITE, flat=lambda i: False, quiet=lambda i: False, never=()):
    """Every 15 minutes for `days` up to END, each site at its own second of the quarter hour (as live feeds are).
    A `flat` point holds 70.0 for the last 12 hours; a `quiet` one stops 8 hours before END; `never`: no reading."""
    steps = int(days * 96)
    t0 = END - steps * Q
    for i in range(n):
        if i in never:
            continue
        off = timedelta(seconds=(i // per_site) * 7)
        write(app, uri(i, per_site), [(t0 + k * Q + off, 70.0 if (flat(i) and k >= steps - 48) else noisy(k, i))
                                      for k in range(steps) if not (quiet(i) and k >= steps - 32)])


def write_pass(app, k, values, per_site=PER_SITE):
    """One reading of each point in `values` ({index: value}) 3 minutes before END + k quarter hours (its site's
    second): the moment a pass at ms(k) judges."""
    for i, v in values.items():
        write(app, uri(i, per_site), [(END + k * Q - timedelta(minutes=3, seconds=-(i // per_site) * 7), v)])


def ms(k):
    return int((END + k * Q).timestamp() * 1000) + 120_000


@pytest.fixture
def app(tmp_path):
    a = build(tmp_path, 12)
    yield a
    a.close()


def rule_of(key, pack=True, **more):
    spec = rule_packs.RULES[key]
    return {"id": key, "form": "frame", **({"pack_rule": key} if pack else {}),
            **{k: spec[k] for k in ("name", "filter", "code", "severity", "lookback_min")}, **more}


def _calc(app, key, **more):
    spec = rule_packs.RULES[key]
    return calcs.save(app, {"name": spec["name"], "shape": "periods", "targets": spec["filter"], "expr": spec["code"],
                            "form": "frame", "lookback_min": spec["lookback_min"], "step": spec["step"],
                            "severity": "info", "pack_rule": key, **more}, WHO)["id"]


def _faults(app, c):
    with app.pool.connection() as conn:
        return sorted(conn.execute("SELECT point_uri, opened_at, cleared_at FROM alarms WHERE calc_id = ?",
                                   (c,)).fetchall())


def _frames_seen(app, monkeypatch):
    """The EACH each worker call of the rule's frame was sent (None: all its points in one frame)."""
    seen = []
    real = app.console.run
    monkeypatch.setattr(app.console, "run",
                        lambda *x, **k: (seen.append((k.get("variables") or {}).get("EACH", "absent")), real(*x, **k))[1])
    return seen


# --------------------------------------------------------------------------------------------- which rules

def test_the_sensor_health_rules_and_their_per_point_edits_are_chunked_and_a_rule_that_reads_siblings_never_is(
        app, monkeypatch):
    """review H4: an edited copy of a marked pack rule (6 h -> 4 h) fell back to one frame, and at 600 points no
    pass of it finished. A copy that still judges a point on its own readings is judged in chunks too; one that
    reads a sibling, rows of the frame (diff, shift, a window of N rows) or every column at once is not."""
    flat = rule_of("sensor_flat")
    edited = {**flat, "code": flat["code"].replace("6h", "4h")}
    for r in (rule_of(k) for k in EACH):
        assert rule_packs.each(r) if hasattr(rule_packs, "each") else False, r["id"]
    assert rule_packs.each(edited), "an edited copy that still judges a point alone is judged in chunks"
    for code in ("w = raw.rolling(12)\n(w.max() - w.min()).lt(1e-6)", "his.diff().abs().gt(5)", "his.shift(1).gt(5)",
                 "his.gt(sib('sp'))", "his.gt(site_oat())", "his.gt(his.mean(axis=1), axis=0)",
                 "held(his.gt(250), 60)", "his.gt(250) & occupied()", "import os\nhis.gt(250)", "his.T.gt(250)",
                 "his.gt(his.max())"):
        assert not rule_packs.each({**flat, "code": code}), code
    assert not rule_packs.each(rule_of("sensor_flat", pack=False)), "not a pack rule: not known to be per point"
    sibs = rule_of("ahu_dat_sp")
    assert "sib(" in sibs["code"] and not rule_packs.each(sibs)
    monkeypatch.setattr(alarms, "EACH_POINTS", 1, raising=False)
    seed(app, 12, 1)
    a, b = (END - timedelta(hours=6)).timestamp(), END.timestamp()
    seen = _frames_seen(app, monkeypatch)
    res = alarms.replay(app, edited, a, b, step_s=900)
    assert res["ok"] and res.get("frames") == 12, res.get("frames")  # one point a frame, as asked
    seen.clear()
    res = alarms.replay(app, {**sibs, "filter": "point and his and sensor"}, a, b, step_s=900)
    assert res["ok"] and seen == [None] and res.get("frames") == 1, (seen, res.get("frames"))


# --------------------------------------------------------------------------------------------- failures

BREAKS = ("if __import__('os').path.exists({flag!r}) and any(str(c).endswith('p5') for c in raw.columns):\n"
          "    raise ValueError('bad reading')\n"
          "his.gt(75)")


def _breaking_rule(monkeypatch, tmp_path, code=BREAKS, key="t_each"):
    """A marked rule (like sensor_temp_range, a fault above 75) whose chunk holding p5 raises while a flag file is
    there, judged a point at a time."""
    flag = tmp_path / "broken"
    # about the AHUs (kinds): #466, only a rule about a unit's kind of equipment makes the unit judged
    monkeypatch.setitem(rule_packs.RULES, key, {**rule_packs.RULES["sensor_temp_range"], "key": key, "was": [],
                                               "code": code.format(flag=str(flag)), "lookback_min": 60,
                                               "kinds": ("ahu",)})
    # (its `if` is not something per_point lets through: taken as judged a point at a time, which it is)
    real = getattr(rule_packs, "each", lambda r: False)
    monkeypatch.setattr(rule_packs, "each", lambda r: r.get("pack_rule") == key or real(r), raising=False)
    return flag


def test_a_chunk_that_fails_leaves_only_its_points_not_judged_and_listed_until_a_later_run_checks_them(
        app, tmp_path, monkeypatch):
    """review H3: a failed chunk's points read not judged (never healthy, never cleared), the others judged."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path)
    seed(app, 12, 1)
    write_pass(app, 0, {i: (76.0 if i in (1, 5) else 72.0) for i in range(12)})
    c = _calc(app, "t_each")
    [r] = calc_engine.tick(app, ms(0))
    assert r["error"] is None
    assert [u for u, _a, e in _faults(app, c) if e is None] == [uri(1), uri(5)]
    flag.touch()
    for k in (1, 2):  # p5 cools (its chunk is broken), p6 warms (same chunk), p9 warms (another chunk), p1 cools
        write_pass(app, k, {**{i: 72.0 for i in range(12)}, 6: 76.0, 9: 76.0})
        [r] = calc_engine.tick(app, ms(k))
        assert r["error"] is None, r["error"]  # a part not judged is not the run's failure
    g = calcs.get(app, c)
    assert g["enabled"] is True and g["health"]["state"] == "degraded", g["health"]
    still = {u: e for u, _a, e in _faults(app, c)}
    assert still[uri(5)] is None, "p5 was not judged: its stored fault stays open, not cleared"
    assert uri(6) not in still, "p6 was not judged: nothing opened for it"
    assert still[uri(9)] is None and still[uri(1)] is not None, "the other chunks were judged"
    cu = _unchecked_module()
    assert cu is not None, "baler.single.calc_unchecked: the targets a calc could not check"
    got = cu.unchecked_targets(app, c)
    assert [row[0] for row in got] == sorted(uri(i) for i in (4, 5, 6, 7)), got  # p4-p7: the chunk that failed
    for row in got:  # read by position (#403's unit_health): target, at, reason, the time not judged, then whether
        # the latest run itself could not check it
        assert isinstance(row[1], float) and "bad reading" in row[2] and row[3] and row[3][0][1] > row[3][0][0]
        assert row[4] is True, row
    flag.unlink()
    for k in (3, 4):
        write_pass(app, k, {**{i: 72.0 for i in range(12)}, 6: 76.0, 9: 76.0})
        [r] = calc_engine.tick(app, ms(k))
    assert cu.unchecked_targets(app, c) == [], "judged again once it can be: nothing left unchecked"
    assert calcs.get(app, c)["health"]["state"] == "ok"
    still = {u: e for u, _a, e in _faults(app, c)}
    assert still[uri(5)] is not None and still[uri(6)] is None, "p5's and p6's time judged again: as it was"


def test_a_chunk_that_fails_fails_the_whole_answer_for_a_caller_that_takes_no_part_answers(app, tmp_path, monkeypatch):
    """The rules loop and a plain replay don't take part answers: points never judged can't pass for no fault."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path)
    seed(app, 12, 1)
    flag.touch()
    rule = rule_of("t_each")
    res = alarms.replay(app, rule, (END - timedelta(hours=6)).timestamp(), END.timestamp(), step_s=900)
    assert not res["ok"] and "bad reading" in res["error"] and "4 of its points" in res["error"], res
    res = alarms.evaluate(app, rule, now=END)
    assert not res["ok"] and "bad reading" in res["error"], res


DIES = ("if __import__('os').path.exists({flag!r}) and any(str(c).endswith('p5') for c in raw.columns):\n"
        "    __import__('os')._exit(7)\n"
        "his.gt(75)")


def test_a_worker_that_dies_on_one_point_leaves_that_point_not_judged_and_the_rule_running(app, tmp_path, monkeypatch):
    """review H3: a worker call that ended (its process died) failed the whole run, the calc was switched off and
    every stored fault read "Fault now". The call is halved down to the point: only p5 is not judged."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, DIES)
    seed(app, 12, 1)
    write_pass(app, 0, {i: (76.0 if i in (1, 5) else 72.0) for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    write_pass(app, 1, {**{i: 72.0 for i in range(12)}, 6: 76.0, 9: 76.0})
    [r] = calc_engine.tick(app, ms(1))
    g = calcs.get(app, c)
    assert r["error"] is None and g["enabled"] is True and g["health"]["state"] == "degraded", (r["error"], g["health"])
    cu = _unchecked_module()
    assert cu is not None
    [(target, _at, why, _spans, now)] = cu.unchecked_targets(app, c)
    assert target == uri(5) and "ended" in why and now is True, why
    still = {u: e for u, _a, e in _faults(app, c)}
    assert still[uri(5)] is None and still[uri(6)] is None and still[uri(9)] is None and still[uri(1)] is not None


def _judged_views(app):
    import time

    from baler.single import faults

    js = {j["point_uri"]: (j["judged"], j["reason"]) for j in alarms.judgement(app)}
    # faults.judgement reads unit_health's rules as of the wall clock (#403: a stale rule judges nothing): these
    # passes run at the test's own times, so their runs are made current there while it reads, then put back
    # and (#466: it reads unit_health's whole answer) the points report as of the wall clock too
    from baler.single import findings as fx

    real = fx.reporting
    with app.pool.connection() as conn:
        was = conn.execute("SELECT id, last_run_at FROM calcs").fetchall()
        conn.execute("UPDATE calcs SET last_run_at = ? WHERE last_run_at IS NOT NULL", (time.time() - 30,))
    fx.reporting = lambda app, now: {**real(app, now), "stale": {}}
    try:
        eqs = {e["equip"].rsplit(":", 1)[-1]: e for e in faults.judgement(app, []
                                                                           )["equips"] if e["equip"]}  # by "s1.e"
    finally:
        fx.reporting = real
        with app.pool.connection() as conn:
            conn.executemany("UPDATE calcs SET last_run_at = ? WHERE id = ?", [(t, i) for i, t in was])
    return js, eqs


@pytest.mark.parametrize("how", ["dies", "raises"])
def test_a_point_that_could_not_be_judged_reads_not_judged_with_why_and_its_equipment_never_clean(
        app, tmp_path, monkeypatch, how):
    """review r2 H2: a point whose worker died, or whose chunk raised, left "ids", so rule_judgement lost it and its
    equipment read "clean, judged, no fault". Now its last word is "not judged" naming why, and the equipment reads
    not judged. (The reviewer's two cases: a worker that dies, 4 points a chunk; a chunk that raises, 2 a chunk.)"""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4 if how == "dies" else 2, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, DIES if how == "dies" else BREAKS)
    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    js, eqs = _judged_views(app)
    assert js[uri(5)] == (1, None) and eqs.get("s1.e", {}).get("state") == "healthy", (js.get(uri(5)), list(eqs))
    flag.touch()
    write_pass(app, 1, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(1))
    assert r["error"] is None and calcs.get(app, c)["health"]["state"] == "degraded"
    js, eqs = _judged_views(app)
    bad = {uri(5)} if how == "dies" else {uri(4), uri(5)}  # (2 a chunk: p4 and p5 together)
    for i in range(12):
        if uri(i) in bad:
            judged, why = js.get(uri(i), (None, None))
            assert judged == 0 and why and "could not be judged" in why and (
                "ended" in why if how == "dies" else "bad reading" in why), (i, judged, why)
        else:
            assert js.get(uri(i)) == (1, None), (i, js.get(uri(i)))
    e = eqs["s1.e"]
    assert e["state"] == "not_judged" and any("could not be judged" in x["reason"] for x in e["not_judged"]), e
    assert all(eqs[f"s{s}.e"]["state"] == "healthy" for s in (0, 2)), eqs
    flag.unlink()
    write_pass(app, 2, {i: 72.0 for i in range(12)})
    calc_engine.tick(app, ms(2))
    js, eqs = _judged_views(app)
    assert js[uri(5)] == (1, None) and eqs["s1.e"]["state"] == "healthy", "judged again: clean again"


def test_a_point_that_keeps_killing_its_worker_is_tried_less_and_less_on_the_live_pass(app, tmp_path, monkeypatch):
    """review r2 M1: a point whose worker dies was halved down to again on every live pass (9 worker calls a pass,
    forever). Now it waits for its retry time, as _retry_points does: a step after it failed, then twice as long
    after each try that fails (up to a day). Meanwhile it reads not judged, saying why and until when, and stays
    listed as unchecked; the others are judged in one call."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, DIES)
    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    n = [0]
    real = app.console.run
    monkeypatch.setattr(app.console, "run", lambda *a, **k: (n.__setitem__(0, n[0] + 1), real(*a, **k))[1])
    per = []
    for k in range(1, 12):
        write_pass(app, k, {i: 72.0 for i in range(12)})
        n[0] = 0
        [r] = calc_engine.tick(app, ms(k))
        assert r["error"] is None, r["error"]
        per.append(n[0])
        js, eqs = _judged_views(app)
        judged, why = js[uri(5)]
        assert judged == 0 and "could not be judged" in why and "ended" in why, (k, why)
        assert eqs["s1.e"]["state"] == "not_judged"
        assert [row[0] for row in _unchecked_module().unchecked_targets(app, c)] == [uri(5)]
        assert all(js[uri(i)] == (1, None) for i in range(12) if i != 5)
    # the step is the pass (15 minutes): tried at passes 1 and 2, then after 2, 4 and 8 steps
    tried = [k for k, x in enumerate(per, 1) if x > 1]
    assert tried == [1, 2, 4, 8], per
    assert all(x == 1 for k, x in enumerate(per, 1) if k not in tried), per
    assert "tried again" in js[uri(5)][1], js[uri(5)]
    flag.unlink()  # its cause gone: judged again at its next try, within the wait
    for k in range(12, 12 + 9):
        write_pass(app, k, {i: 72.0 for i in range(12)})
        calc_engine.tick(app, ms(k))
        if _judged_views(app)[0][uri(5)] == (1, None):
            break
    assert k == 16 and _judged_views(app)[0][uri(5)] == (1, None), k


def test_a_point_tagged_out_while_held_back_is_no_longer_the_calcs(app, tmp_path, monkeypatch):
    """review r3 LOW: a point held back (its retry time not come) and then tagged out of the calc still had a
    not-judged row written for it every pass, and its not-judged span stretched, until its retry time. A point
    no longer among the calc's targets is not held: nothing is said or recorded for it."""
    from baler.single import calc_periods

    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, DIES)
    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    for k in (1, 2):  # failed, then tried again and failed: held at pass 3
        write_pass(app, k, {i: 72.0 for i in range(12)})
        calc_engine.tick(app, ms(k))

    def span():
        with app.pool.connection() as conn:
            return conn.execute("SELECT max(to_ts) FROM calc_failed WHERE calc_id = ? AND target = ?",
                                (c, uri(5))).fetchone()[0]
    before = span()
    real = calc_periods.points
    monkeypatch.setattr(calc_periods, "points", lambda app_, d: [u for u in real(app_, d) if u != uri(5)])
    write_pass(app, 3, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(3))
    assert r["error"] is None
    js, _eqs = _judged_views(app)
    assert uri(5) not in js, ("tagged out: no word on it from this calc", js.get(uri(5)))
    assert span() == before, ("tagged out: its not-judged time is not stretched", before, span())
    assert all(js[uri(i)] == (1, None) for i in range(12) if i != 5)


def test_a_point_held_back_is_not_tried_in_a_batch_either(app, tmp_path, monkeypatch):
    """review r2 M1, the batch: calcs due together are judged in one worker call (prepare), and a calc whose point
    kills its worker took the batch down with it on every pass, the others then judged alone. A calc with a point
    held back is judged alone, so a pass that does not try the point costs one call a calc."""
    monkeypatch.setattr(alarms, "EACH_POINTS", 4, raising=False)
    flag = _breaking_rule(monkeypatch, tmp_path, DIES)
    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    _calc(app, "t_each")
    _calc(app, "sensor_temp_range")
    calc_engine.tick(app, ms(0))
    flag.touch()
    n = [0]
    real = app.console.run
    monkeypatch.setattr(app.console, "run", lambda *a, **k: (n.__setitem__(0, n[0] + 1), real(*a, **k))[1])
    per = []
    for k in range(1, 8):
        write_pass(app, k, {i: 72.0 for i in range(12)})
        n[0] = 0
        assert all(r["error"] is None for r in calc_engine.tick(app, ms(k)))
        per.append(n[0])
    held = [x for k, x in enumerate(per, 1) if k not in (1, 2, 4)]  # the passes that do not try p5 (above)
    assert held and all(x == 2 for x in held), per


def test_a_pass_clears_only_the_records_it_judges_again(app):
    """review r2 L2: a pass cleared every target's records in the span it judged, "absent" ones too, and recorded
    again only the calc's own ("*"): a point's own record went with nothing put back. Now a pass clears "*" (and
    records it again), and a point's own "error" record only where that point was judged now."""
    from baler.single import calc_failed

    seed(app, 12, 1)
    write_pass(app, 0, {i: 72.0 for i in range(12)})
    c = _calc(app, "sensor_temp_range")
    calc_engine.tick(app, ms(0))
    a, b = (END - Q).timestamp(), (END + 2 * Q).timestamp()
    with app.pool.connection() as conn, conn.transaction():
        v = conn.execute("SELECT version FROM calcs WHERE id = ?", (c,)).fetchone()[0]
        calc_failed.record(conn, c, v, False, uri(3), calc_failed.ABSENT, a, b, 3, "no reading of p3's input")
        calc_failed.record(conn, c, v, False, uri(7), calc_failed.ERROR, a, b, 3, "p7's chunk failed",
                           now=ms(0) / 1000 - 3600)  # (its wait over: tried at the pass)
    write_pass(app, 1, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(1))
    assert r["error"] is None
    with app.pool.connection() as conn:
        left = {(t, k) for t, k, x, y in conn.execute(
            "SELECT target, kind, from_ts, to_ts FROM calc_failed WHERE calc_id = ?", (c,)).fetchall()}
        p7 = conn.execute("SELECT from_ts, to_ts FROM calc_failed WHERE calc_id = ? AND target = ?",
                          (c, uri(7))).fetchall()
        p3 = conn.execute("SELECT from_ts, to_ts FROM calc_failed WHERE calc_id = ? AND target = ?",
                          (c, uri(3))).fetchall()
    assert p3 == [(a, b)], ("p3's own absent record stays as it was: nothing records it again", left)
    assert sum(y - x for x, y in p7) < b - a, ("p7 was judged over the pass's span: its error record there goes", p7)


def test_a_run_that_fails_as_a_whole_lists_every_target_until_a_run_succeeds(app, tmp_path, monkeypatch):
    flag = _breaking_rule(monkeypatch, tmp_path, "if __import__('os').path.exists({flag!r}):\n"
                                                 "    raise ValueError('bad reading')\nhis.gt(75)")
    seed(app, 12, 1)
    c = _calc(app, "t_each")
    calc_engine.tick(app, ms(0))
    flag.touch()
    write_pass(app, 1, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(1))
    assert r["error"] and "bad reading" in r["error"]
    cu = _unchecked_module()
    assert cu is not None
    got = cu.unchecked_targets(app, c)
    assert [row[0] for row in got] == sorted(uri(i) for i in range(12)) and all("bad reading" in row[2] for row in got)
    flag.unlink()
    write_pass(app, 2, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(2))
    assert r["error"] is None and cu.unchecked_targets(app, c) == []
    # a run that fails before it judges any time (no span recorded): every target listed all the same
    from baler.single import calc_periods

    real = calc_periods.run
    monkeypatch.setattr(calc_periods, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no span at all")))
    write_pass(app, 3, {i: 72.0 for i in range(12)})
    [r] = calc_engine.tick(app, ms(3))
    got = cu.unchecked_targets(app, c)
    assert r["error"] and len(got) == 12 and all("no span at all" in row[2] and row[3] == () for row in got), got
    monkeypatch.setattr(calc_periods, "run", real)
    [r] = calc_engine.tick(app, ms(3))
    assert r["error"] is None and cu.unchecked_targets(app, c) == []


# --------------------------------------------------------------------------------------------- the reader

def test_the_reader_never_raises_and_lists_by_position(app, tmp_path, monkeypatch):
    """#403's unit_health reads (target, at, reason, spans, now) by position, and the reader must never raise: a
    calc whose targets filter no longer parses gives one entry for every target ("*"); a calc switched off, or
    rows of an older version, say nothing."""
    cu = _unchecked_module()
    assert cu is not None
    seed(app, 12, 1)
    c = _calc(app, "sensor_temp_range")
    calc_engine.tick(app, ms(0))
    with app.pool.connection() as conn, conn.transaction():
        cu.settle(conn, c, 1, {uri(5): "boom"})
    [(t, at, why, spans, now)] = cu.unchecked_targets(app, c)
    assert (t, why, spans, now) == (uri(5), "boom", (), True) and isinstance(at, float)
    # time of another target an earlier run could not judge, which the latest run did check: listed, not "now"
    from baler.single import calc_failed

    with app.pool.connection() as conn, conn.transaction():
        calc_failed.record(conn, c, 1, False, uri(3), calc_failed.ERROR, 100.0, 200.0, 1, "earlier boom")
    got = {row[0]: row for row in cu.unchecked_targets(app, c)}
    assert got[uri(3)][3] == ((100.0, 200.0),) and got[uri(3)][4] is False, got
    assert got[uri(5)][4] is True, got
    with app.pool.connection() as conn, conn.transaction():
        cu.settle(conn, c, 1, {cu.ALL: "whole boom"})
    assert [row[0] for row in cu.unchecked_targets(app, c)] == sorted(uri(i) for i in range(12))
    assert all(row[4] is True for row in cu.unchecked_targets(app, c))  # the "*" row: the latest run, every target
    # the calc's targets filter broken under it: one entry for every target, not an exception
    import json

    with app.pool.connection() as conn:
        v, d = conn.execute("SELECT c.version, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                            "AND v.version = c.version WHERE c.id = ?", (c,)).fetchone()
        conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ? AND version = ?",
                     (json.dumps({**json.loads(d), "targets": "temp and and )("}), c, v))
    [(t, _at, why, _spans, now)] = cu.unchecked_targets(app, c)
    assert t == cu.ALL and "can't be read" in why and now is True, why
    with app.pool.connection() as conn:
        conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ? AND version = ?", (d, c, v))
        conn.execute("UPDATE calcs SET enabled = 0 WHERE id = ?", (c,))
    assert cu.unchecked_targets(app, c) == []  # switched off: it checks nothing (unit_health reads `enabled`)
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET enabled = 1, version = version + 1 WHERE id = ?", (c,))
    assert cu.unchecked_targets(app, c) == []  # rows of a version no longer live say nothing
    assert cu.unchecked_targets(app, 9999) == []


def test_the_table_arrives_on_a_database_made_before_it(tmp_path):
    import sqlite3

    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    a.close()
    with sqlite3.connect(tmp_path / "data" / "baler.db") as conn:
        conn.execute("DROP TABLE IF EXISTS calc_unchecked")
    a = App(tmp_path / "data", graph_in_memory=True)
    try:
        with a.pool.connection() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(calc_unchecked)")]
        assert cols == ["calc_id", "version", "target", "at", "reason"]
    finally:
        a.close()


# --------------------------------------------------------------------------------------------- memory

def test_both_rules_finish_at_3000_points_inside_the_workers_memory(tmp_path):
    """Ten times the demo's points: 3,000 sensors in 75 sites, each site at its own second, 3 days of history. On
    single-node before this, one frame of them was 3,000 columns by 75 sites' stamps: MemoryError at 1,024 MB
    ("Unable to allocate 295. MiB for an array with shape (3000, 12900)"). In chunks each rule's first pass
    finishes under the same limit, finds what was planted, and leaves no point unchecked."""
    from baler.single import script

    assert script.MEM_MB == 1024  # the limit as shipped: nothing here raises it
    n, per = 3000, 40
    app = build(tmp_path, n, per)
    try:
        seed(app, n, 3, per, flat=lambda i: i % 10 == 1, quiet=lambda i: i % 25 == 3)
        cu = _unchecked_module()
        assert cu is not None
        for key, planted in (("sensor_flat", {uri(i, per) for i in range(n) if i % 10 == 1 and i % 25 != 3}),
                             ("sensor_stale", {uri(i, per) for i in range(n) if i % 25 == 3})):
            c = _calc(app, key)
            [r] = calc_engine.tick(app, ms(0), only=c)
            assert r["error"] is None and not r.get("partial"), (key, r["error"], r.get("partial"))
            open_now = {u for u, _a, e in _faults(app, c) if e is None}
            assert open_now == planted, (key, len(open_now), len(planted))
            assert cu.unchecked_targets(app, c) == []
    finally:
        app.close()
