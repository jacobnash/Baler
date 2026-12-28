"""Explain (design D): why a computed sample, a KPI day or a fault period has the value it has.

`explain(app, cid, target, at_ms)` (a series or KPI calc) recomputes the bucket holding `at_ms` (a pointwise
series: the hour up to it) in the worker, as the engine computed it, and returns:
- the calc, version and expression; the effective parameters and where each comes from;
- which points were bound to which input name;
- each input's readings over the span (as read, with masked ones absent) and the values the expression saw
  (after resampling and conversion);
- each named step of a multi-line expression; the result, and what is stored for that moment;
- coverage: each input's, the members' (who reported, who didn't, and the sensor fault that silenced one),
  the masked spans with the fault that masked them, and whether the sample is partial.

`explain_period(app, cid, period_id)` (a periods calc: a rule) gives the period, the calc, version, code and
parameters for its point, the point's readings from the lookback before it to its end, and the sensor faults
on that point meanwhile. A rule's code runs over a frame of points, so named steps are not shown for it.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import calc_params, calc_quality, calcs
from baler.single.calcs import CalcError

MAX_SPAN_MS = 7 * 86_400_000


def _iso(ms: int, tz: str | None = None) -> str:
    z = ZoneInfo(tz) if tz else timezone.utc
    return datetime.fromtimestamp(ms / 1000, z).isoformat(timespec="seconds")


def _row(app, cid: int, d: dict, target: str | None) -> dict:
    bound = [r for r in calcs.bind(app, d, cid)["bound"]]
    if not bound:
        raise CalcError("the calc has no targets")
    if not target:
        if len(bound) > 1:
            raise CalcError(f"target=: one of its {len(bound)} targets (its uri, its output's, or the last part of its id)")
        return bound[0]
    t = target.lstrip("@").strip()
    got = [r for r in bound if t in (r["target"], r["output"])] or [
        r for r in bound if r["target"].endswith(("/" + t, ":" + t))]
    if len(got) != 1:
        if not got:
            raise calcs.NotFound(f"no target {target!r}")
        raise CalcError(f"{target!r} names {len(got)} targets: give its uri")
    return got[0]


def _effective(app, cid: int, target: str) -> dict:
    tab = calc_params.table(app, cid)
    row = next((r for r in tab["rows"] if r["target"] == target), None)
    return {k: {"value": v["value"], "source": v["source"]} for k, v in (row or {}).get("values", {}).items()}


def _names(app, refs) -> dict[str, str]:
    out = {}
    for r in refs:
        got = app.backend.read_filter(f"id=={_hq.ref(r)}", 1)
        out[r] = (got[0].get("dis") if got else None) or r
    return out


def zone(app, cid: int, target: str | None) -> dict:
    """The target explain() would explain, and its zone: {"target", "dis", "tz"}."""
    from baler.single import calc_engine

    c = calcs.get(app, cid)
    if c is None:
        raise CalcError(f"no calc {cid}")
    row = _row(app, cid, c["definition"], target)
    return {"target": row["target"], "dis": row["dis"], "tz": calc_engine._site_tz(app, row["target"], row)}


def explain(app, cid: int, target: str | None, at_ms: int, now_ms: int | None = None) -> dict:
    from baler.single import calc_engine, history

    c = calcs.get(app, cid)
    if c is None:
        raise CalcError(f"no calc {cid}")
    d = c["definition"]
    if d["shape"] == "periods":
        raise CalcError("a periods calc is explained by its period: explain?period=<id>")
    now_ms = now_ms or int(time.time() * 1000)
    row = _row(app, cid, d, target)
    if row["problems"]:
        return {"calc": _calc(c), "target": row["target"], "problems": row["problems"]}
    tz = calc_engine._site_tz(app, row["target"], row)
    if d.get("interval"):
        a = calc_engine._floor(at_ms, d, tz)
        b = calc_engine._ceil(at_ms, d, tz)
    else:
        a, b = at_ms - 3_600_000, at_ms + 1
    if b - a > MAX_SPAN_MS:
        raise CalcError("that bucket is longer than a week: explain a shorter one")
    s = calc_quality.settings(d)
    pv = calc_params.values(app, cid, d).get(row["target"]) or {}
    reach = calc_engine.reach_of(d)
    start = calc_engine._lookback(d, reach, tz, a, a)
    if reach.get("unbounded") or reach.get("whole"):
        start = a - min(a - start, 30 * 86_400_000)  # explained over a month before at most
    job = {**calc_engine._job(app, d, row, tz, a, b, start, now_ms), "P": pv, "EXPLAIN": {"at": at_ms}}
    got = calc_engine.compute_many(app, d, [job])[0]
    out = {"calc": _calc(c), "target": row["target"], "dis": row["dis"], "tz": tz,
           "span": {"start": _iso(a, tz), "end": _iso(b, tz), "start_ms": a, "end_ms": b},
           "read_from": _iso(start, tz), "params": _effective(app, cid, row["target"]),
           "bound": {n: (b_.get("point") or b_.get("points") or ("energy" if b_.get("energy") else None))
                     for n, b_ in row["inputs"].items()}}
    if "error" in got:
        out["error"] = got["error"]
        return out
    out["inputs"] = got.get("raw", {})
    out["used"] = got.get("used", {})
    out["steps"] = got.get("steps", {})
    pts = list(zip(got["t"], got["v"]))
    mine = [p for p in pts if p[0] <= at_ms] or pts[:1]
    out["result"] = {"at": _iso(mine[-1][0], tz), "at_ms": mine[-1][0], "value": mine[-1][1]} if mine else None
    with app.pool.connection() as conn:
        if row["output"]:
            st = [p for p in zip(*history.read_arrays(conn, row["output"], a, b))]
            out["stored"] = [{"at": _iso(t, tz), "value": v} for t, v in st[-50:]]
            out.update(history.output_marks(conn, [row["output"]]).get(row["output"], {}))  # its marks, as everywhere
        fl = calc_quality.faults(conn, calcs.points_of(row), start, b, now_ms)
        q = calc_quality.rows(conn, row["output"], a, b) if row["output"] else []
    out["masked"] = [{"point": u, "start": _iso(f["start"], tz), "end": None if f["open"] else _iso(f["end"], tz),
                      "fault": f["fault"], "period": f["id"], "applied": s["mask_faulted"]}
                     for u, fs in fl.items() for f in fs]
    if d.get("interval"):
        out["quality"] = _quality(app, got, q, fl, s, at_ms, tz)
    return out


def _calc(c: dict) -> dict:
    d = c["definition"]
    return {"id": c["id"], "name": c["name"], "version": c["version"], "shape": d["shape"], "expr": d["expr"],
            "interval": d.get("interval"), "quality": calc_quality.settings(d)}


def _quality(app, got: dict, q: list, fl: dict, s: dict, at_ms: int, tz: str) -> dict:
    from baler import haystack_api as ha

    ts = got["t"]
    i = max([k for k, t in enumerate(ts) if t <= at_ms] or [0]) if ts else None
    cov = {k: v[i] for k, v in (got.get("coverage") or {}).items()} if i is not None and ts else {}
    mem = {k: v[i] for k, v in (got.get("members") or {}).items() if v[i] is not None} if i is not None and ts else {}
    worst = min(cov.values()) if cov else None
    ok = sum(1 for v in mem.values() if v >= s["min_coverage"]) if mem else None
    n = len(mem) or None
    short = sorted(k for k, v in mem.items() if v < s["min_coverage"])
    names = _names(app, short)
    by_ref = {ha.uri_to_ref(u): fs for u, fs in fl.items()}
    t0 = ts[i] if ts and i is not None else at_ms
    silent = []
    for r in short:
        why = [f for f in by_ref.get(r, []) if f["start"] < t0 + 86_400_000 and f["end"] > t0]
        silent.append({"member": r, "dis": names[r], "covered": mem[r],
                       "fault": ({"name": why[0]["fault"], "since": _iso(why[0]["start"], tz), "period": why[0]["id"]}
                                 if why else None),
                       "says": f"{names[r]}: " + (f"{why[0]['fault']} since {_iso(why[0]['start'], tz)}" if why
                                                  else f"covered {mem[r] * 100:.0f} %, no sensor fault on it")})
    stored = next(((c, o, nn) for t, c, o, nn in q if t == t0), None)
    return {"inputs": cov, "coverage": worst, "members": ok, "of": n, "short": silent,
            "partial": calc_quality.is_partial(worst, ok, n, s),
            "says": calc_quality.says(worst, ok, n, s),
            "stored": None if stored is None else {"coverage": stored[0], "members": stored[1], "of": stored[2]},
            "rule": {"min_coverage": s["min_coverage"], "min_members": s["min_members"], "partial": s["partial"]}}


def explain_period(app, cid: int, period_id: int, now_ms: int | None = None) -> dict:
    from baler.single import calc_engine, history

    c = calcs.get(app, cid)
    if c is None:
        raise CalcError(f"no calc {cid}")
    d = c["definition"]
    if d["shape"] != "periods":
        raise CalcError("only a periods calc has periods: explain?target=&at=")
    now_ms = now_ms or int(time.time() * 1000)
    with app.pool.connection() as conn:
        r = conn.execute("SELECT point_uri, opened_at, cleared_at, message, version, backfilled FROM alarms "
                         "WHERE id = ? AND calc_id = ?", (period_id, cid)).fetchone()
    if r is None:
        raise calcs.NotFound(f"no period {period_id} of calc {cid}")
    uri, opened, cleared, msg, version, bf = r
    tz = calc_engine._site_tz(app, uri)
    look = int(d.get("lookback_min") or 60) * 60_000
    a = int(opened * 1000) - look
    b = int(cleared * 1000) + 1 if cleared is not None else now_ms  # the reading it cleared on, too
    b = min(b, a + MAX_SPAN_MS)
    with app.pool.connection() as conn:
        t, v = history.read_arrays(conn, uri, a, b)
        fl = calc_quality.faults(conn, [uri], a, b, now_ms).get(uri, [])
    step = max(1, len(t) // 2000)
    return {"calc": {**_calc(c), "form": d.get("form"), "lookback_min": d.get("lookback_min"),
                     "step": d.get("step"), "pack_rule": d.get("pack_rule")},
            "period": {"id": period_id, "point": uri, "start": _iso(int(opened * 1000), tz),
                       "end": None if cleared is None else _iso(int(cleared * 1000), tz),
                       "hours": round(((cleared or now_ms / 1000) - opened) / 3600, 3),
                       "message": msg, "version": version, "backfilled": bool(bf)},
            "tz": tz, "params": _effective(app, cid, uri),
            "readings": {"from": _iso(a, tz), "to": _iso(b, tz), "count": len(t), "every": step,
                         "values": [[x, y] for x, y in list(zip(t, v))[::step]]},
            "faults": [{"fault": f["fault"], "start": _iso(f["start"], tz),
                        "end": None if f["open"] else _iso(f["end"], tz), "period": f["id"]} for f in fl],
            "note": "a rule's code runs over a frame of points, so its named steps are not shown"}


def quality(app, cid: int, target: str | None, a_ms: int, b_ms: int) -> dict:
    """The imperfect samples of a calc's outputs in [a_ms, b_ms): each with its coverage, members and whether it
    is partial; and per target, how many."""
    c = calcs.get(app, cid)
    if c is None:
        raise CalcError(f"no calc {cid}")
    d = c["definition"]
    if target:
        _row(app, cid, d, target)  # one it computes, or a 404 (QA A11: any text was an empty answer)
    from baler.single import calc_failed

    with app.pool.connection() as conn:  # time not judged (a step raised, or had no data): unknown, not clear
        unknown = [x for x in calc_failed.spans(conn, cid, c["version"], False, a_ms / 1000, b_ms / 1000)
                   if target is None or x["target"] in (target, "*")]
    if not d.get("interval"):
        return {"id": cid, "note": "no buckets, so no coverage" if d["shape"] == "periods" else
                "a pointwise series has no buckets, so no coverage", "targets": [], "not_judged": unknown,
                "health": c["health"]}
    s = calc_quality.settings(d)
    rows = [r for r in calcs.bind(app, d, cid)["bound"] if r["output"]]
    if target:
        rows = [_row(app, cid, d, target)]
    out = []
    with app.pool.connection() as conn:
        for r in rows:
            q = calc_quality.rows(conn, r["output"], a_ms, b_ms)
            items = [{"at": _iso(t), "at_ms": t, "coverage": cv, "members": ok, "of": n,
                      "partial": calc_quality.is_partial(cv, ok, n, s), "says": calc_quality.says(cv, ok, n, s)}
                     for t, cv, ok, n in q]
            out.append({"target": r["target"], "dis": r["dis"], "imperfect": len(items),
                        "partial": sum(1 for x in items if x["partial"]),
                        "samples": items if target else items[:50]})
    return {"id": cid, "name": c["name"], "rule": s, "targets": out, "not_judged": unknown, "health": c["health"]}
