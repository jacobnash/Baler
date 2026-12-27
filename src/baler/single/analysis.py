"""Evidence for hunting and short cycling, for one point, for the UI's evidence view.

    GET /analysis/oscillation?id=@point&range=..&deadband=&method=fft|ls&episode=0     anyone logged in
    GET /analysis/cycling?id=@point&range=..&min_on=600&min_off=300&per_hour=3

`range` is a span word or dates the console's his_read takes, or give start= and end= in epoch seconds ("pastWeek", "2026-12-02", "2026-12-02..2026-12-04").
The answer carries the verdict, each episode in plain words, the trend (thinned to what a chart
can draw, keeping each bucket's lowest and highest so a swing is never smoothed away), and for
oscillation the spectrum of the chosen episode's clearest window with its peak, so an engineer
can see the period, the size and the span at once and agree or not.

The same analysis is in the console: `hunting(point, start, end)` and `short_cycling(...)`.
"""

from __future__ import annotations

import itertools

import numpy as np

from baler import haystack_api as ha

MAX_POINTS = 4000  # trend samples sent to the chart


def _thin(t: np.ndarray, x: np.ndarray, n: int = MAX_POINTS) -> tuple[list, list]:
    """At most ~n samples, each bucket's first, lowest and highest (in time order)."""
    if len(t) <= n:
        return t.tolist(), x.tolist()
    edges = np.linspace(0, len(t), n // 3 + 1).astype(int)
    keep = []
    for a, b in itertools.pairwise(edges):
        if b <= a:
            continue
        seg = x[a:b]
        keep.extend(sorted({a, a + int(np.nanargmin(seg)), a + int(np.nanargmax(seg))}))
    k = np.array(keep)
    return t[k].tolist(), x[k].tolist()


def _read(app, uri: str, rng: str):
    from baler.single import history, ranges

    if isinstance(rng, tuple):  # (start, end) epoch seconds
        start, end = rng
    else:
        r = ranges.resolve(app, rng, point=uri)
        start, end = r["start"], r["end"]
    with app.pool.connection() as conn:
        ts, vals = history.read_arrays(conn, uri, int(start * 1000), int(end * 1000))
        row = conn.execute("SELECT unit, label FROM points WHERE uri = ?", (uri,)).fetchone()
        marks = history.output_marks(conn, [uri]).get(uri, {})  # a calc output's figures, marked as everywhere
    return start, end, ts / 1000.0, vals, (row[0] if row else None), (row[1] if row else None), marks


def oscillation(app, uri: str, rng: str = "pastWeek", deadband: float | None = None, method: str = "fft",
                episode: int = 0) -> dict:
    from baler.single import cycling, ranges

    start, end, t, vals, unit, label, marks = _read(app, uri, rng)
    x = np.asarray(vals, float) if not isinstance(vals, list) else np.array(
        [v if isinstance(v, (int, float)) else np.nan for v in vals], float)
    ok = np.isfinite(x)
    t, x = t[ok], x[ok]
    db = deadband if deadband is not None else cycling.default_deadband(unit, x)
    res = cycling.hunting(t, x, db, method) if len(t) >= 8 else {
        "verdict": "too_coarse", "reason": "too few samples in this range to judge", "sampling": None, "episodes": []}
    eps = [{**e, "words": cycling.words_hunting(e, unit or "")} for e in res["episodes"]]
    out = {"id": ha.uri_to_ref(uri), "dis": label, "unit": unit, "start": start, "end": end, "deadband": db,
           "tz": ranges.zone_of(app, point=uri),
           "method": method, "verdict": res["verdict"], "reason": res.get("reason"),
           "sampling": res.get("sampling"), "episodes": eps, "trend": dict(zip(("t", "v"), _thin(t, x))), **marks}
    if eps:
        k = min(max(int(episode), 0), len(eps) - 1)
        out["episode"] = k
        out["spectrum"] = cycling.evidence(t, x, res["episodes"][k], method)
        # the clearest window up close, unthinned: the cycles an engineer counts
        a, b = res["episodes"][k]["best_window"]
        m = (t >= a) & (t <= b)
        out["window"] = {"t": t[m].tolist(), "v": x[m].tolist(), "start": a, "end": b}
    return out


def short_cycling(app, uri: str, rng: str = "pastWeek", min_on: float = 600, min_off: float = 300,
                  per_hour: int = 3) -> dict:
    from baler.single import cycling, ranges

    start, end, t, vals, unit, label, marks = _read(app, uri, rng)
    if isinstance(vals, list):
        vals = np.array([float(v) if isinstance(v, (bool, int, float)) else np.nan for v in vals])
    v = np.asarray(vals).astype(float)
    ok = np.isfinite(v)
    t, v = t[ok], v[ok]
    analog = len(v) > 0 and not set(np.unique(v).tolist()) <= {0.0, 1.0}
    on = cycling.on_from_analog(t, v) if analog else v > 0.5
    res = cycling.cycling(t, on, min_on, min_off, per_hour)
    eps = [{**e, "words": cycling.words_cycling(e)} for e in res["episodes"]]
    # the on/off trend as changes only (a step chart), plus the first and last sample
    ch = np.concatenate(([0], np.flatnonzero(on[1:] != on[:-1]) + 1, [len(on) - 1])) if len(on) else np.array([], int)
    ch = np.unique(ch)
    return {"id": ha.uri_to_ref(uri), "dis": label, "unit": unit, "start": start, "end": end,
            "tz": ranges.zone_of(app, point=uri),
            "from": "power or speed" if analog else "run status", "min_on_s": min_on, "min_off_s": min_off,
            "verdict": res["verdict"], "reason": res.get("reason"), "starts": res.get("starts"), "episodes": eps,
            "trend": {"t": t[ch].tolist(), "on": on[ch].astype(int).tolist()},
            "value": dict(zip(("t", "v"), _thin(t, v))) if analog else None, **marks}


def register(app) -> None:
    from baler.single import access
    from baler.single.app import require, send_json

    def _args(h, query):
        def one(k, default=None):
            return (query.get(k) or [default])[0]
        ref = one("id")
        if not isinstance(ref, str) or not ref.lstrip("@").startswith("urn:"):
            send_json(h, 400, {"error": "id: a point id"})
            return None
        return one, ha.ref_to_uri(ref)

    def _num(x, default):
        return float(x) if x not in (None, "") else default

    def _rng(one):
        # start=&end= (epoch seconds) for a fault's own span, else a range word or dates
        if one("start") and one("end"):
            return (float(one("start")), float(one("end")))
        return one("range", "pastWeek")

    @app.route("GET", "/analysis/oscillation")
    def osc(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        got = _args(h, query)
        if got is None:
            return
        one, uri = got
        if not access.scope(app, claims).allows(uri):
            send_json(h, 404, {"error": "no such point"})
            return
        method = one("method", "fft")
        if method not in ("fft", "ls"):
            raise ValueError("method: fft or ls")
        send_json(h, 200, oscillation(app, uri, _rng(one), _num(one("deadband"), None), method,
                                      int(_num(one("episode"), 0))))

    @app.route("GET", "/analysis/cycling")
    def cyc(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        got = _args(h, query)
        if got is None:
            return
        one, uri = got
        if not access.scope(app, claims).allows(uri):
            send_json(h, 404, {"error": "no such point"})
            return
        send_json(h, 200, short_cycling(app, uri, _rng(one), _num(one("min_on"), 600),
                                        _num(one("min_off"), 300), int(_num(one("per_hour"), 3))))
