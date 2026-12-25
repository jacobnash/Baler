"""
Rules and the alarm list for single-node Baler.

A rule is a Haystack filter plus a little Python, run every minute in the
console's worker (same limits, baler.single.runner):

    filter:  discharge and air and temp and sensor
    code:    latest > 65                       # a Series of bools, by point id
    or:      (his.mean() > 65).map({True: "running hot", False: None})   # message per point

The code sees `points` (read_all(filter)), `his` (their history over the
last `window`, default the last hour, one column per point id), `latest`
(each point's newest value in that window) and the whole console API. Its
last expression (or `result`) is a Series or dict keyed by point id: truthy
opens an alarm for that point (a string is its message), falsy clears it.
An alarm stays in the list once cleared, until acknowledged.

    GET  /rules            POST /rules {name, filter, code, severity, enabled, cost_per_hour[, id]}
    DELETE /rules/<id>     POST /rules/<id>/test     POST /rules/<id>/run
    POST /rules/history-test {filter, code, days}     an unsaved rule over past history
    POST /rules/<id>/backfill {days | start, end}     its past faults stored (backfilled)
    GET  /alarms?state=open|all       POST /alarms/<id>/ack

A rule also replays over stored history (`replay`): its window steps
through the past every hour (step_min), the code runs on each window as it
does live, and each point's fault becomes an interval. A test over the last
30 days stores nothing; a backfill stores them as alarms marked backfilled,
which count in fault history and cost but are never notified and never in
the alarm list.

A controller's own alarms (BACnet, forwarded by Windrow over MQTT) land in
the same list with `source: "controller"` (controller_alarm).
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from baler.single import fault_validity

SEVERITIES = ("info", "warning", "critical")
_WRAP = """
points = read_all({filter!r})
if len(points):
    his = his_read(list(points['id']), {start!r}, {end!r})
else:
    his = pd.DataFrame()
latest = his.ffill().iloc[-1] if len(his) else pd.Series(dtype=float)
{code}
"""
_TAIL = """
_r = {result_expr}
if isinstance(_r, pd.DataFrame):
    _r = _r.iloc[:, 0]
_r = dict(_r) if not isinstance(_r, dict) else _r
{{str(k): (v if isinstance(v, str) else bool(v) if v is not None and v == v else False) for k, v in _r.items()}}
"""


def _rule_code(rule: dict, now: datetime, window_s: int = 3600) -> str:
    import ast

    body = rule["code"]
    tree = ast.parse(body)
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = ast.get_source_segment(body, tree.body[-1]) or "result"
        head = "\n".join(body.splitlines()[: tree.body[-1].lineno - 1])
        result_expr = f"({last})"
    else:
        head, result_expr = body, "result"
    start = (now - timedelta(seconds=window_s)).isoformat()
    return _WRAP.format(filter=rule["filter"], start=start, end=now.isoformat(), code=head) + \
        _TAIL.format(result_expr=result_expr)


# Replay: the rule over stored history, in one console run. History is read a
# month at a time; the rule's window steps through it every `STEP_S`, and its
# code runs on each window exactly as it does live (points, his, latest, and
# his_read/read_all answered from the month already loaded). A point's fault
# is an interval from the first step it matched to the first step it didn't.
_REPLAY = r"""
import ast, time as _time
_t0 = _time.perf_counter()
_tree = ast.parse(CODE)
_last = None
if _tree.body and isinstance(_tree.body[-1], ast.Expr):
    _last = compile(ast.Expression(_tree.body.pop().value), "<rule>", "eval")
_head = compile(_tree, "<rule>", "exec")
globals().update(globals().get("PARAMS") or {})  # a calc's parameters, by name (defaults: window form)
_real_read_all, _real_his_read = read_all, his_read
_ra = {}
def read_all(f):
    if f not in _ra:
        _ra[f] = _real_read_all(f)
    return _ra[f]
_CH = {"start": None, "end": None, "frames": {}}
def _frame(ids):
    key = tuple(ids)
    if key not in _CH["frames"]:
        df = _real_his_read(list(ids), _CH["start"].isoformat(), _CH["end"].isoformat()) if ids else pd.DataFrame()
        for i in ids:
            if i not in df:
                df[i] = np.nan
        df = df[list(ids)] if ids else df
        _CH["frames"][key] = df
    return _CH["frames"][key]
def _ts(x):
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t
def _slice(ids, a, b):
    df = _frame(ids)
    if not len(df):
        return df
    return df.iloc[df.index.searchsorted(_ts(a), "left"):df.index.searchsorted(_ts(b), "left")]
def his_read(pts, start, end=None, tz=None):
    if isinstance(pts, pd.DataFrame):
        ids = list(pts["id"])
    elif isinstance(pts, (str, dict)):
        ids = [pts["id"] if isinstance(pts, dict) else pts]
    else:
        ids = [p["id"] if isinstance(p, dict) else p for p in pts]
    return _slice(ids, start, end if end is not None else _CH["end"])
def _norm(r):
    if isinstance(r, pd.DataFrame):
        r = r.iloc[:, 0]
    r = dict(r) if not isinstance(r, dict) else r
    return {str(k): v for k, v in r.items() if v is not None and v == v and v is not False and v != 0}

points = read_all(FILTER)
_ids = list(points["id"]) if len(points) else []
_start, _end = _ts(START), _ts(END)
_step, _win = pd.Timedelta(seconds=STEP_S), pd.Timedelta(seconds=WINDOW_S)
_open, _out, _errors, _steps = {}, [], 0, 0
_first_error = None
_bad = []  # [kind, from s, to s, message, steps]: steps not judged; "error" raised, "absent" had nothing to judge
_known = {str(i).lstrip("@") for i in _ids}
def _absent(exc, his):
    # nothing to judge, not a fault in the rule: no reading of any point in the window, or a point read by name
    # (latest["@p"]) that has no reading in it yet
    if not len(his) or not his.notna().to_numpy().any():
        return "no reading of any point in the window"
    if isinstance(exc, KeyError) and exc.args and str(exc.args[0]).lstrip("@") in _known:
        k = exc.args[0]
        if k not in his.columns or not his[k].notna().any():
            return f"no reading of {k} in the window"
    return None
_m = _start
while _m < _end:
    _m2 = min(_end, (_m.tz_convert("UTC").tz_localize(None).to_period("M") + 1).to_timestamp().tz_localize("UTC"))
    _CH.update(start=_m - _win, end=_m2, frames={})
    _t = _m
    while _t < _m2:
        _steps += 1
        his = _slice(_ids, _t - _win, _t)
        latest = his.ffill().iloc[-1] if len(his) else pd.Series(dtype=float)
        try:
            exec(_head, globals())
            _r = _norm(eval(_last, globals()) if _last is not None else globals().get("result"))
        except Exception as _exc:
            _why = _absent(_exc, his)
            _kind, _msg = ("absent", _why) if _why else ("error", f"{type(_exc).__name__}: {_exc}")
            if _kind == "error":
                _errors += 1
                _first_error = _first_error or f"{_t.isoformat()}: {_msg}"
            _a, _b = _t.timestamp(), min(_t + _step, _end).timestamp()
            if _bad and _bad[-1][0] == _kind and _bad[-1][2] >= _a:
                _bad[-1][2] = _b
                _bad[-1][4] += 1
            else:
                _bad.append([_kind, _a, _b, _msg, 1])
            _t += _step
            continue
        _now = _t.timestamp()
        for _p, _v in _r.items():
            if _p not in _open:
                _open[_p] = (_now, _v if isinstance(_v, str) else None)
        for _p in [p for p in _open if p not in _r]:
            _a, _msg = _open.pop(_p)
            _out.append([_p, _a, _now, _msg])
        _t += _step
    _m = _m2
for _p, (_a, _msg) in _open.items():
    _out.append([_p, _a, _end.timestamp(), _msg])
{"intervals": _out, "still_matching": sorted(_open), "steps": _steps, "points": len(_ids), "errors": _errors,
 "first_error": _first_error, "not_judged": _bad, "seconds": round(_time.perf_counter() - _t0, 2)}
"""


# Frame rules: the rule's code is one expression over a whole period, a
# time-by-point frame (True or a message where a point is in fault), so a
# year backfills in one pass and the live check is its last row. The code
# sees `points`, `his` (values carried forward), `raw` (as stored) and the
# helpers below; FRAME_HELPERS is documented in rule_packs.py.
FRAME_HELPERS = r"""
import math
_ra = {}
def _read(f):
    if f not in _ra:
        _ra[f] = read_all(f)
    return _ra[f]
def _num(df):
    return df.apply(pd.to_numeric, errors="coerce") if len(df.columns) else df
def _his(ids, a, b, seed=False):
    if not ids:
        return pd.DataFrame()
    df = _num(his_read(list(ids), a.isoformat(), b.isoformat()))
    for i in ids:
        if i not in df:
            df[i] = np.nan
    return _seed(df[list(ids)], a) if seed else df[list(ids)]
def _carry(df, limit):
    # each reading held forward no longer than `limit`: as the rules loop's own frame (lookback and an
    # hour) always held it, so a dead point's last value doesn't stay judged while other points report,
    # and a moment gets the same value whichever frame it is judged in
    f = df.ffill()
    if not len(df.index) or not len(df.columns) or not isinstance(df.index, pd.DatetimeIndex):
        return f
    t = df.index.asi8.astype(float)
    last = pd.DataFrame(np.where(df.notna().values, t[:, None], np.nan), index=df.index, columns=df.columns).ffill()
    return f.where((t[:, None] - last.values) <= pd.Timedelta(limit).value)
def _seed(df, a):
    # a point with no reading in the hour after `a` starts from its last reading before it, so a value carried
    # forward is the same whichever moment a frame starts at (a frame from earlier would have carried it)
    if not len(df.columns) or "value_before" not in globals():
        return df
    a = pd.Timestamp(a)
    soon = df[df.index < a + pd.Timedelta(hours=1)] if len(df.index) else df.iloc[:0]
    need = [c for c in df.columns if not soon[c].notna().any()]
    prior = value_before(need, a) if need else {}
    vals = {}
    for c in need:
        if prior.get(c) is not None:
            try:
                vals[c] = float(prior[c][1])
            except (TypeError, ValueError):
                pass
    if not vals:
        return df
    if not len(df.index):
        df = pd.DataFrame(np.nan, index=pd.DatetimeIndex([a]), columns=df.columns)
    at = a.tz_convert(df.index.tz) if df.index.tz is not None else a
    df = df.reindex(df.index.union(pd.DatetimeIndex([at])))
    for c, v in vals.items():
        if pd.isna(df.at[at, c]):
            df.at[at, c] = v
    return df
def _empty():
    return pd.DataFrame(np.nan, index=his.index, columns=his.columns)
def _align(src, key, owner_col):
    # src: a frame of series by id; key: {owner: id}; each of our points gets its owner's series
    out = _empty()
    if not len(src.columns) or not len(his.index):
        return out
    src = src.reindex(src.index.union(his.index)).ffill().reindex(his.index)
    if owner_col not in points:
        return out
    for p, o in zip(points["id"], points[owner_col]):
        i = key.get(o)
        if i is not None and i in src:
            out[p] = src[i].values
    return out
def sib(flt):
    "the same equip's point matching `flt`, as a frame lined up with `his` (NaN where there's none)"
    s = _read(flt)
    if not len(s) or "equipRef" not in s:
        return _empty()
    key = {}
    for i, e in zip(s["id"], s["equipRef"]):
        key.setdefault(e, i)
    return _align(_his(list(key.values()), A, B, seed=True), key, "equipRef")
def site_oat():
    "outside air temperature for each point's site: an outside air sensor, else the site's weather"
    s = _read("(outside or weather) and air and temp and sensor and point")
    if not len(s) or "siteRef" not in s:
        return _empty()
    key = {}
    for i, site, w in zip(s["id"], s["siteRef"], s["weather"] if "weather" in s else [None] * len(s)):
        if site not in key or w is not True:  # a building's own sensor first
            key[site] = i
    return _align(_his(list(key.values()), A, B, seed=True), key, "siteRef")
def held(cond, minutes):
    "true where `cond` has been true without a break for at least `minutes` (unknown counts as false)"
    c = cond.fillna(False).astype(bool)
    if not len(c.index) or not len(c.columns):
        return c
    v = c.values
    tt = np.array([x.timestamp() for x in c.index])
    prev = np.vstack([np.zeros((1, v.shape[1]), bool), v[:-1]])
    began = pd.DataFrame(np.where(v & ~prev, tt[:, None], np.nan), index=c.index, columns=c.columns).ffill().values
    return pd.DataFrame(v & ((tt[:, None] - began) >= minutes * 60), index=c.index, columns=c.columns)
def stale(minutes):
    "true where a point has no stored sample in the last `minutes`"
    if not len(raw.index):
        return raw.astype(bool)
    return raw.notna().astype(float).rolling(f"{int(minutes)}min").max().lt(1)
def silent(minutes=60, factor=3, q=0.95):
    "true where a point has stored nothing for longer than it normally goes quiet: `minutes`, or `factor` times its own usual longest gap (the q quantile of its gaps over the lookback before), whichever is more. A change-of-value point holding steady is quiet, not dead; and it is measured up to the frame's end, so a whole site going quiet shows too"
    if not len(raw.columns):
        return raw.astype(bool)
    idx = raw.index.union(pd.DatetimeIndex([B]))
    step = globals().get("STEP_S")
    if globals().get("MODE") != "live" and step:  # silence has no readings to judge at: judge every step too
        idx = idx.union(pd.date_range(pd.Timestamp(A).ceil(f"{int(step)}s"), B, freq=f"{int(step)}s"))
    r = raw.reindex(idx)
    sec = np.asarray((idx - pd.Timestamp(0, tz="UTC")) / pd.Timedelta(seconds=1), float)
    # each moment judged on what came before it alone, so a moment gets one answer whichever span it is
    # judged in: the usual gap over the lookback before it, and the last reading before the frame, if any
    win = f"{int(globals().get('LOOKBACK') or 60)}min"
    prior = last_before(list(r.columns), A) if "last_before" in globals() else {}
    before = pd.Series({c: (prior[c].timestamp() if prior.get(c) is not None else np.nan) for c in r.columns})

    look = pd.Timedelta(win)
    early_seen = r[sec < (A + look).timestamp()].notna().any()
    quiet = [c for c in r.columns if not np.isnan(before[c]) and not early_seen[c]]
    # a point quiet since before the frame: its rhythm is the one it had when it went quiet, read from then
    early = None
    if quiet:  # from the reading before the window too: the gap that ends at its first reading in it
        lb = pd.Timestamp(before[quiet].min(), unit="s", tz="UTC") - look
        pp = last_before(quiet, lb) if "last_before" in globals() else {}
        early = _his(quiet, min([lb, *[v for v in pp.values() if v is not None]]), A)
    ef = None
    if early is not None and len(early.columns):
        e = early.notna()
        e.index = pd.DatetimeIndex(early.index).tz_convert("UTC")
        e = e[~e.index.duplicated(keep="last")]
        es = (e.index - pd.Timestamp(0, tz="UTC")) / pd.Timedelta(seconds=1)
        ef = pd.DataFrame(np.repeat(np.asarray(es, float)[:, None], len(e.columns), axis=1), index=e.index,
                          columns=e.columns).where(e)
    live = globals().get("MODE") == "live"
    out = []
    for i in range(0, len(r.columns), 64):  # points together, in blocks: memory stays a block wide
        rb = r.iloc[:, i:i + 64]
        ts = pd.DataFrame(np.repeat(sec[:, None], len(rb.columns), axis=1), index=idx, columns=rb.columns)
        seen = ts.where(rb.notna())
        # each point's gaps, q quantile over the lookback, as of each of its readings: a gap is a reading's
        # time less the point's reading before; the window skips the other points' rows
        at = seen
        if ef is not None and len(ef.columns.intersection(at.columns)):
            u = at.index.union(ef.index)
            at = at.reindex(u).combine_first(ef.reindex(u, columns=at.columns))
        gaps = (at - at.ffill().shift(1)).where(at.notna())
        usual = gaps.rolling(win).quantile(q).where(at.notna()).ffill().reindex(idx)
        del at, gaps
        # no rhythm known yet (its very first gap): not judged, rather than called dead by a rule it can't know
        lim = np.maximum(minutes * 60.0, factor * usual).where(usual.notna(), np.inf)
        last = seen.ffill()
        last = pd.DataFrame(np.where(last.isna().values, before.reindex(last.columns).values[None, :], last.values),
                            index=idx, columns=rb.columns)
        # nothing at all, in the frame or before it: live, that is a point not reporting; replayed, it may not
        # have existed yet
        out.append((ts - last).gt(lim) | (last.isna() & live))
        del ts, seen, usual, lim, last
    return pd.concat(out, axis=1)
def reversals(minutes, deadband=1.0):
    "direction changes of `his` bigger than `deadband`, counted over the last `minutes`"
    d = raw.diff()
    sgn = np.sign(d.where(d.abs() > deadband))
    f = sgn.ffill()
    flips = (sgn.notna() & f.shift().notna() & sgn.ne(f.shift())).astype(float)
    return flips.rolling(f"{int(minutes)}min").sum()
def changes(minutes):
    "state changes of `his` (on/off), counted over the last `minutes`"
    v = raw.astype(float)
    f = v.ffill()
    ch = (v.notna() & f.shift().notna() & v.ne(f.shift())).astype(float)
    return ch.rolling(f"{int(minutes)}min").sum()
def occupied():
    "the same equip's occupancy sensor, true where occupied (true everywhere when it has none); false on the site calendar's closed days and holidays"
    o = sib("occupied and sensor")
    out = o.astype(float).eq(1) | o.isna()
    if _CALENDAR and len(points) and "siteRef" in points and len(his.index):
        for p, s in zip(points["id"], points["siteRef"]):
            c = _CALENDAR.get(s)
            if c and p in out:
                out.loc[his.index.tz_convert(c["zone"]).strftime("%Y-%m-%d").isin(c["days"]), p] = False
    return out
def covered(days):
    "true where the point already has `days` of stored history before the row (no verdicts while a window fills)"
    out = pd.DataFrame(False, index=his.index, columns=his.columns)
    for c in raw.columns:
        f = raw[c].first_valid_index()
        if f is not None:
            out[c] = (his.index - f) >= pd.Timedelta(days=days)
    return out
def _units():
    return dict(zip(points["id"], points["unit"])) if len(points) and "unit" in points else {}
def _mark(out, c, a, b, text):
    m = (his.index >= pd.Timestamp(a, unit="s", tz="UTC")) & (his.index <= pd.Timestamp(b, unit="s", tz="UTC"))
    out.loc[m, c] = text
def hunting_frame(deadband=None, setpoint=None, outputs=()):
    "each point's hunting episodes (spectral, persistent, sized), worded; with a loop's setpoint and outputs, a disturbance is left out"
    # For a controlled variable, give its `setpoint` and loop `outputs` (filters on the same equip): a swing
    # the setpoint drives is said so; one the outputs don't share is a disturbance, not hunting, and is left out.
    from baler.single import cycling as _cy
    out = pd.DataFrame(False, index=his.index, columns=his.columns, dtype=object)
    units = _units()
    sp = sib(setpoint) if setpoint else None
    outs = [(f, sib(f)) for f in outputs]
    def _per(frame, c, e):
        if frame is None or c not in frame or frame[c].notna().sum() < 8:
            return None, False
        s = frame[c][(frame.index >= pd.Timestamp(e["start"] - 3600, unit="s", tz="UTC"))
                     & (frame.index <= pd.Timestamp(e["end"], unit="s", tz="UTC"))].dropna()
        s = s[s.ne(s.shift())] if len(s) else s  # the sibling was carried forward onto our times
        if len(s) < 8:
            return None, True
        r = _cy.hunting_series(s, _cy.default_deadband(None, frame[c].values))  # its own unit isn't c's
        ps = [x["period_s"] for x in r["episodes"]]
        return (min(ps, key=lambda p: abs(p / e["period_s"] - 1)) if ps else None), True
    def _same(p, q):
        return p is not None and abs(p / q - 1) <= _cy.SAME_PERIOD
    for c in raw.columns:
        s = raw[c].dropna()
        if len(s) < 8:
            continue
        for e in _cy.hunting_series(s, deadband, units.get(c))["episodes"]:
            words = _cy.words_hunting(e, units.get(c) or "")
            if sp is not None or outs:
                p_sp, _ = _per(sp, c, e)
                o = [(f, *_per(fr, c, e)) for f, fr in outs]
                if _same(p_sp, e["period_s"]):
                    words += " Its setpoint swings at the same period: the setpoint logic drives it, not the loop tuning."
                elif any(_same(p, e["period_s"]) for _, p, _ in o):
                    words += " The loop output swings with it at the same period: the loop is hunting."
                elif any(has for _, _, has in o):
                    continue  # the output held steady: a disturbance passing through, not this loop's fault
            _mark(out, c, e["start"], e["end"], words)
    return out
def short_cycles(min_on=600, min_off=300, per_hour=3, analog=False):
    "each point's short-cycling episodes from a run status (or, analog=True, from kW or speed where the equip has no run status)"
    from baler.single import cycling as _cy
    out = pd.DataFrame(False, index=his.index, columns=his.columns, dtype=object)
    status = sib("run and sensor") if analog else None
    for c in raw.columns:
        s = raw[c].dropna()
        if len(s) < 3 or (analog and status[c].notna().any()):
            continue
        for e in _cy.cycling_series(s, min_on, min_off, per_hour, analog=analog or None)["episodes"]:
            _mark(out, c, e["start"], e["end"], _cy.words_cycling(e))
    return out
def local_hour():
    "each row's hour of the day, in the points' own time zone"
    return pd.DataFrame(np.repeat(his.index.hour.values[:, None], len(his.columns), axis=1), index=his.index,
                        columns=his.columns)
"""

_FRAME = r"""
import ast, time as _time
_t0 = _time.perf_counter()
_tree = ast.parse(CODE)
_last = None
if _tree.body and isinstance(_tree.body[-1], ast.Expr):
    _last = compile(ast.Expression(_tree.body.pop().value), "<rule>", "eval")
_head = compile(_tree, "<rule>", "exec")
""" + FRAME_HELPERS + r"""
points = _read(FILTER)
if globals().get("ONLY") is not None and len(points):  # one group of a calc's points: those sharing its parameters
    _only = set(ONLY)
    points = points[points["id"].map(lambda x: str(x).lstrip("@")).isin(_only)]
globals().update(globals().get("PARAMS") or {})  # a calc's parameters, by name
_ids = list(points["id"]) if len(points) else []
LOOK = pd.Timedelta(minutes=LOOKBACK)
PAD = pd.Timedelta(hours=1)
def _ts(x):
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t
def _compute(a, b):
    global raw, his, A, B
    # an hour more than the lookback: a hold as long as the lookback (held(c, 60) on a 60-minute lookback)
    # begins at a reading, and the first reading after "lookback ago" can be up to a reading's spacing late.
    # Without it such a rule was never found live, and a replay's answer moved with where its span began
    A, B = a - LOOK - PAD, b
    raw = _his(_ids, A, B)
    his = _carry(raw, LOOK + PAD)
    exec(_head, globals())
    r = eval(_last, globals()) if _last is not None else globals().get("result")
    if isinstance(r, pd.Series):
        r = r.to_frame()
    if not isinstance(r, pd.DataFrame):
        raise TypeError("a frame rule ends in a DataFrame: time by point, True (or a message) where in fault")
    return r
def _mask(r):
    if r.dtypes.apply(lambda t: t == bool).all():
        return r.fillna(False).astype(bool)
    return r.notna() & r.ne(False) & r.ne(0) & r.ne("")
_start, _end = _ts(START), _ts(END)
if MODE == "live":
    r = _compute(_end, _end)
    r = r[r.index <= _end]
    out = {}
    if len(r.index):
        m = _mask(r)
        lastrow = m.iloc[-1]
        vals = r.iloc[-1]
        for p in r.columns:
            if bool(lastrow.get(p, False)):
                v = vals[p]
                out[str(p)] = v if isinstance(v, str) else True
    result = {"matches": out, "checked": len(_ids), "seconds": round(_time.perf_counter() - _t0, 3)}
else:
    _step = pd.Timedelta(seconds=STEP_S)
    _iv, _m = [], _start
    _dens = sorted((float(k), float(v)) for k, v in (DENSITY or {}).items())  # [(chunk start s, samples/s)]
    def _pieces(a, b):
        # a month at a time; a month with more samples than fit in memory (1-minute or change-of-value
        # trends on many points) in equal parts, none shorter than a day
        n = 0.0
        for k, rate in _dens:
            lo, hi = max(k, a.timestamp()), min(k + 7 * 86400, b.timestamp())
            n += max(0.0, hi - lo) * rate
        parts = max(1, min(int(math.ceil(n / BUDGET)), int((b - a) / pd.Timedelta(days=1))))
        cuts = [a] + [(a + (b - a) * i / parts).ceil(_step) for i in range(1, parts)] + [b]
        for x, y in zip(cuts, cuts[1:]):
            yield x, y, _compute(x, y)
    _todo = []
    while _m < _end:
        _m2 = min(_end, (_m.tz_convert("UTC").tz_localize(None).to_period("M") + 1).to_timestamp().tz_localize("UTC"))
        _todo.append((_m, _m2))
        _m = _m2
    for _a0, _b0 in _todo:
      for _m, _m2, r in _pieces(_a0, _b0):
        if len(r.index) and len(r.columns) and _m.ceil(_step) < _m2:
            grid = pd.date_range(_m.ceil(_step), _m2, freq=_step, inclusive="left")
            mk = _mask(r)
            g = mk.reindex(mk.index.union(grid)).ffill()
            # carry a state forward no longer than the lookback: past it the point has no data, not a fault
            age = pd.Series(mk.index, index=mk.index).reindex(g.index).ffill()
            fresh = (g.index.to_series() - age).le(LOOK).values
            g = g.loc[grid]
            fresh = pd.Series(fresh, index=mk.index.union(grid)).loc[grid].values
            arr = g.fillna(False).astype(bool).values & fresh[:, None]
            msgs = r.reindex(r.index.union(grid)).ffill().loc[grid]
            secs = np.array([t.timestamp() for t in grid])
            endsec = _m2.timestamp()
            for j, p in enumerate(g.columns):
                col = arr[:, j]
                if not col.any():
                    continue
                d = np.diff(np.concatenate(([False], col, [False])).astype(int))
                for s0, s1 in zip(np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]):
                    v = msgs.iloc[s0, j]
                    _iv.append([str(p), float(secs[s0]), float(secs[s1]) if s1 < len(secs) else endsec,
                                v if isinstance(v, str) else None])
    # join a fault that runs across a month boundary
    _iv.sort(key=lambda x: (x[0], x[1]))
    merged = []
    for x in _iv:
        if merged and merged[-1][0] == x[0] and x[1] <= merged[-1][2]:
            merged[-1][2] = max(merged[-1][2], x[2])
        else:
            merged.append(x)
    result = {"intervals": merged, "still_matching": sorted({x[0] for x in merged if x[2] >= _end.timestamp()}),
     "steps": int((_end - _start) / _step), "points": len(_ids), "errors": 0, "first_error": None, "not_judged": [],
     "seconds": round(_time.perf_counter() - _t0, 2)}
"""


REPLAY_BUDGET = int(os.environ.get("BALER_REPLAY_SAMPLES", "400000"))  # samples a replay holds at once


def _density(app, flt: str, start: float, end: float) -> dict:
    """{week start s: samples per second} over the rule's points, from the chunk index (no decoding),
    so a replay can size its pieces to fit the console's memory."""
    from baler import haystack_api as ha

    try:
        uris = [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(flt, 100000)]
    except Exception:  # noqa: BLE001 - the replay itself reports a bad filter
        return {}
    out: dict = {}
    with app.pool.connection() as conn:
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            q = (f"SELECT c.c0, SUM(c.n) FROM chunks c JOIN points p ON p.id = c.p WHERE p.uri IN "
                 f"({','.join('?' * len(part))}) AND c.c0 < ? AND c.c0 + ? > ? GROUP BY c.c0")
            for c0, n in conn.execute(q, [*part, end * 1000, 7 * 86400000, start * 1000]):
                out[c0 / 1000] = out.get(c0 / 1000, 0) + n / (7 * 86400)
    return out


def _calendar(app) -> dict:
    """The site calendar's off days for occupied(): {site id: {"zone": IANA zone, "days": [...]}}."""
    from baler import haystack_api as ha
    from baler.single import site_calendar

    out = {}
    sites = {e["site"] for e in site_calendar.entries(app)}
    if not sites:
        return out
    zones = {r["id"].id: r.get("tz") for r in app.backend.read_filter("site", 5000)}
    for s, d in site_calendar.off_days(app, sorted(sites)).items():
        out[s] = {"zone": ha._iana(zones.get(s) or "UTC"), "days": d}
    return out


def _frame_run(app, rule: dict, mode: str, start: float, end: float, step_s: int = 900, wall_s: float = 3600,
               only: list[str] | None = None, params: dict | None = None) -> dict:
    dens = _density(app, rule["filter"], start, end) if mode == "replay" else {}
    res = app.console.run(_FRAME, None, fmt="full", wall_s=wall_s, cpu_s=int(wall_s), variables={
        "_CALENDAR": _calendar(app), "ONLY": only, "PARAMS": params or {},
        "DENSITY": {str(k): v for k, v in dens.items()}, "BUDGET": REPLAY_BUDGET,
        "FILTER": rule["filter"], "CODE": rule["code"], "MODE": mode, "STEP_S": int(step_s),
        "LOOKBACK": int(rule.get("lookback_min") or 60),
        "START": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "END": datetime.fromtimestamp(end, timezone.utc).isoformat()})
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "traceback": res.get("traceback")}
    v = res.get("value")
    if not isinstance(v, dict):
        return {"ok": False, "error": "the rule returned no result"}
    return {"ok": True, **v}


def holds_past(code: str, lookback_min: int) -> str | None:
    """Why a frame rule's code can't be judged on its lookback: a held(..., N) longer than it. None if fine."""
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "held" and len(n.args) >= 2:
            m = n.args[1]
            if isinstance(m, ast.Constant) and isinstance(m.value, (int, float)) and m.value > lookback_min:
                return (f"held(..., {m.value:g}) needs {m.value:g} minutes of history before each moment, and the "
                        f"lookback is {lookback_min}: make lookback_min at least {m.value:g}")
    return None


def parse_rule(app, req: dict) -> dict:
    """A rule as POST /rules and /rules/history-test read it; ValueError says what is wrong.
    A rule saved before keeps its form and lookback when the request leaves them out, so an
    edit can't quietly turn a whole-period rule into an hourly one."""
    if not all(isinstance(req.get(k, ""), str) for k in ("name", "filter", "code")):
        raise ValueError("a rule's name, filter and code are text")
    name, flt, code = str(req.get("name", "")).strip(), str(req.get("filter", "")).strip(), str(req.get("code", ""))
    sev = req.get("severity", "warning")
    if not name or not flt or not code.strip() or sev not in SEVERITIES:
        raise ValueError(f"a rule needs name, filter, code and severity ({', '.join(SEVERITIES)})")
    try:
        compile(code, "<rule>", "exec")
    except SyntaxError as exc:
        raise ValueError(f"SyntaxError: {exc}") from None
    cost = req.get("cost_per_hour")
    if cost in ("", None):
        cost = None
    elif not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost < 0:
        raise ValueError("cost_per_hour is a number, 0 or more (blank for none)")
    old = next((r for r in rules(app) if str(r["id"]) == str(req.get("id"))), {}) if req.get("id") else {}
    form = req.get("form") or old.get("form") or "window"
    look = req.get("lookback_min") or old.get("lookback_min") or 60
    if form not in ("window", "frame") or not isinstance(look, int) or not 1 <= look <= 60 * 1440:
        raise ValueError("form is window or frame; lookback_min is 1 to 86400 (60 days)")
    if form == "frame" and holds_past(code, look):
        raise ValueError(holds_past(code, look))
    return {"name": name, "filter": flt, "code": code, "severity": sev, "cost_per_hour": cost, "form": form,
            "lookback_min": look, "pack_rule": old.get("pack_rule")}


def _when(text) -> float:
    """A date (UTC midnight) or an ISO datetime, as epoch seconds."""
    d = datetime.fromisoformat(str(text))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


# Several frame rules' replays in one worker: one process start a pass instead of one per rule, and the
# rules that read the same points over the same moments (the same filter and lookback) read them once.
# Each rule runs _FRAME in its own namespace, as it would alone.
_FRAME_MANY = r"""
import traceback as _tb
_base = dict(globals())
_memo = {}
def _memo_read_all(f, *a, **k):
    key = ("ra", f, a, tuple(sorted(k.items())))
    if key not in _memo:
        _memo[key] = _base["read_all"](f, *a, **k)
    return _memo[key].copy()
def _memo_his_read(pts, start, end=None, tz=None):
    ids = tuple(pts) if isinstance(pts, (list, tuple)) else None
    if ids is None or not all(isinstance(i, str) for i in ids):
        return _base["his_read"](pts, start, end, tz)
    key = ("his", ids, str(start), str(end), tz)
    if key not in _memo:
        _memo[key] = _base["his_read"](list(ids), start, end, tz)
    return _memo[key].copy()
def _memo_value_before(pts, t):
    key = ("vb", tuple(pts), str(t))
    if key not in _memo:
        _memo[key] = _base["value_before"](pts, t)
    return dict(_memo[key])
_shared = {"read_all": _memo_read_all, "his_read": _memo_his_read, "value_before": _memo_value_before}
_code = compile(FRAME_SRC, "<frame>", "exec")
_out = []
for _job in JOBS:
    _ns = {**_base, **_shared, **_job}
    _ns.pop("JOBS", None)
    try:
        exec(_code, _ns)
        _out.append({"ok": True, **_ns["result"]})
    except Exception as _e:
        _out.append({"ok": False, "error": f"{type(_e).__name__}: {_e}", "traceback": "".join(_tb.format_exc())[-4000:]})
result = _out
"""


def replay_many(app, jobs: list[tuple], wall_s: float = 600) -> list[dict]:
    """replay() for each (frame rule, start, end, step[, params]), in one worker; a result each, in order."""
    if not jobs:
        return []
    cal = _calendar(app)
    js = []
    for rule, start, end, step, *rest in jobs:
        js.append({"PARAMS": rest[0] if rest else {}, "ONLY": None, "FILTER": rule["filter"],
                   "CODE": rule["code"], "MODE": "replay", "STEP_S": int(min(step, 900)),
                   "LOOKBACK": int(rule.get("lookback_min") or 60), "BUDGET": REPLAY_BUDGET,
                   "DENSITY": {str(k): v for k, v in _density(app, rule["filter"], start, end).items()},
                   "START": datetime.fromtimestamp(start, timezone.utc).isoformat(),
                   "END": datetime.fromtimestamp(end, timezone.utc).isoformat()})
    res = app.console.run(_FRAME_MANY, None, fmt="full", wall_s=wall_s, cpu_s=int(wall_s),
                          variables={"JOBS": js, "FRAME_SRC": _FRAME, "_CALENDAR": cal})
    v = res.get("value") if res.get("ok") else None
    if not isinstance(v, list) or len(v) != len(jobs):
        err = res.get("error") or "the rules returned no result"
        return [{"ok": False, "error": err} for _ in jobs]
    return v


def replay(app, rule: dict, start: float, end: float, step_s: int = 3600, window_s: int = 3600,
           wall_s: float = 3600, only: list[str] | None = None, params: dict | None = None) -> dict:
    """Run `rule` over stored history from `start` to `end` (epoch seconds),
    every `step_s`: {"ok", "intervals": [[point id, start, end, message]], ...}. A frame rule's `only` (point
    uris) judges just those of its points, and `params` are names its code can use."""
    try:
        compile(rule["code"], "<rule>", "exec")
    except SyntaxError as exc:
        return {"ok": False, "error": f"SyntaxError: {exc}"}
    if rule.get("form") == "frame":
        from baler import haystack_api as ha

        return _frame_run(app, rule, "replay", start, end, step_s=min(step_s, 900), wall_s=wall_s,
                          only=None if only is None else [ha.uri_to_ref(u) for u in only], params=params)
    res = app.console.run(_REPLAY, None, fmt="full", wall_s=wall_s, cpu_s=int(wall_s), variables={
        "FILTER": rule["filter"], "CODE": rule["code"], "STEP_S": int(step_s), "WINDOW_S": int(window_s),
        "PARAMS": params or {},
        "START": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "END": datetime.fromtimestamp(end, timezone.utc).isoformat()})
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "traceback": res.get("traceback")}
    v = res.get("value")
    if not isinstance(v, dict):
        return {"ok": False, "error": "replay returned no result"}
    return {"ok": True, **v}


def _backfill_calc(app, rule: dict, start: float, end: float, site: str | None) -> dict:
    """A backfill of a rule the calculations engine runs: [start, end) marked as written over on its points (the
    site's, with `site`), so the next pass judges it again and stores the periods as the calc's own. Before
    (Dec 23) the rules path stored them beside the calc's (calc_id NULL), replacing the calc's backfill there,
    and the calc's next judgement of the span broke UNIQUE (rule_id, point_uri, opened_at): it failed every
    pass until switched off."""
    from baler.single import calc_periods, calcs

    c = calcs.get(app, int(rule["calc_id"]))
    if c is None:
        return {"ok": False, "error": f"rule {rule['id']} moved to calc {rule['calc_id']}, which is gone"}
    uris = calc_periods.points(app, c["definition"])
    if site:
        from baler import haystack_api as ha

        mine = {ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(f"siteRef==@{site}", None)}
        uris = [u for u in uris if u in mine]
    with app.pool.connection() as conn, conn.transaction():
        ids = conn.point_ids(uris)
        conn.executemany("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                         [(p, int(start * 1000), int(end * 1000)) for p in ids.values()])
    return {"ok": True, "stored": 0, "replaced": 0, "calc": c["id"], "marked": len(ids), "steps": 0,
            "points": len(ids), "errors": 0, "first_error": None, "seconds": 0, "still_matching": 0,
            "says": f"judged again by calc {c['id']} on its next pass"}


def backfill(app, rule: dict, start: float, end: float, step_s: int = 3600, site: str | None = None) -> dict:
    """Replay `rule` and store its intervals as alarms marked backfilled:
    they show in fault history and its cost, never in the alarm list, and
    are never notified. Replaces the rule's earlier backfill in the period.
    With `site` (a site's id), only that site's records: replayed and replaced."""
    from baler import haystack_api as ha

    if rule.get("calc_id"):  # moved to a periods calc: its engine judges the span again, as a late write
        return _backfill_calc(app, rule, start, end, site)
    members = None
    if site:
        rule = {**rule, "filter": f"({rule['filter']}) and siteRef==@{site}"}
        members = [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(f"siteRef==@{site}", None)]
    res = replay(app, rule, start, end, step_s=step_s)
    if not res["ok"]:
        return res
    with app.pool.connection() as conn, conn.transaction():
        if members is None:
            removed = conn.execute("DELETE FROM alarms WHERE rule_id = ? AND backfilled = 1 AND opened_at < ? "
                                   "AND cleared_at > ?", (rule["id"], end, start)).rowcount
        else:
            removed = 0
            for i in range(0, len(members), 500):
                part = members[i:i + 500]
                removed += conn.execute(
                    f"DELETE FROM alarms WHERE rule_id = ? AND backfilled = 1 AND opened_at < ? AND cleared_at > ? "
                    f"AND point_uri IN ({','.join('?' * len(part))})", (rule["id"], end, start, *part)).rowcount
        n, ids = 0, []
        for pid, a, b, msg in res["intervals"]:
            got = conn.execute("INSERT OR IGNORE INTO alarms (rule_id, point_uri, message, severity, opened_at, "
                               "cleared_at, backfilled) VALUES (?,?,?,?,?,?,1) RETURNING id",
                               (rule["id"], ha.ref_to_uri(pid), msg or rule["name"], rule["severity"], a, b)).fetchone()
            if got:
                n += 1
                ids.append(got[0])
        fault_validity.stamp_ids(app, ids)  # judged now: whether its inputs were valid then, written once
        # one that began on stale data and went on once its point reported again: split there, as live
        fault_validity.split_replayed(app, conn, rule, ids, min(step_s, 900) if rule.get("form") == "frame" else step_s)
    return {"ok": True, "stored": n, "replaced": removed, **{k: res[k] for k in (
        "steps", "points", "errors", "first_error", "seconds", "still_matching")}}


def evaluate(app, rule: dict, now: datetime | None = None) -> dict:
    """Run one rule: {"ok", "matches": {point id: message or True}, "error"?}."""
    now = now or datetime.now(timezone.utc)
    if rule.get("form") == "frame":
        try:
            compile(rule["code"], "<rule>", "exec")
        except SyntaxError as exc:
            return {"ok": False, "error": f"SyntaxError: {exc}"}
        res = _frame_run(app, rule, "live", now.timestamp(), now.timestamp(), wall_s=30)
        if not res["ok"]:
            return res
        return {"ok": True, "matches": res["matches"], "checked": res["checked"]}
    try:
        code = _rule_code(rule, now)
    except SyntaxError as exc:
        return {"ok": False, "error": f"SyntaxError: {exc}"}
    res = app.console.run(code, None, wall_s=30)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "traceback": res.get("traceback")}
    value = res.get("value")
    if not isinstance(value, dict):
        return {"ok": False, "error": "the rule must end in a Series or dict keyed by point id"}
    return {"ok": True, "matches": {k: v for k, v in value.items() if v}, "checked": len(value)}


def apply(app, rule: dict, matches: dict, now: float | None = None) -> dict:
    """Open an alarm for each newly matching point, clear those that stopped."""
    from baler import haystack_api as ha

    now = now or time.time()
    opened = cleared = 0
    ids = []
    with app.pool.connection() as conn:
        open_rows = dict(conn.execute("SELECT point_uri, id FROM alarms WHERE rule_id = ? AND cleared_at IS NULL",
                                      (rule["id"],)).fetchall())
        want = {ha.ref_to_uri(k): v for k, v in matches.items()}
        with conn.transaction():
            for uri, msg in want.items():
                if uri not in open_rows:
                    ids.append(conn.execute(
                        "INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?) "
                        "RETURNING id", (rule["id"], uri, msg if isinstance(msg, str) else rule["name"],
                                         rule["severity"], now)).fetchone()[0])
                    opened += 1
            for uri, aid in open_rows.items():
                if uri not in want:
                    conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (now, aid))
                    cleared += 1
            fault_validity.stamp_ids(app, ids)  # judged now: whether its inputs were valid, written once
            # one opened on stale data still matching now its inputs are valid: split here (not a clear)
            fault_validity.split_live(app, conn, rule, {u: a for u, a in open_rows.items() if u in want}, now)
    return {"opened": opened, "cleared": cleared}


def _controller_message(event: dict) -> str:
    """`offnormal (out-of-range): High discharge temp` from a Windrow event."""
    state = event.get("to_state") or event.get("event_state") or "alarm"
    kind = f" ({event['event_type']})" if event.get("event_type") else ""
    text = f": {event['message']}" if event.get("message") else ""
    return f"{state}{kind}{text}"


def controller_alarm(app, topic: str, event: dict, ts=None) -> str | None:
    """A controller's own alarm, forwarded by Windrow (`<label>/alarm`), into
    the same list as rule alarms, under rule id `bacnet:alarm`: off-normal
    opens it (or updates the open one), normal clears it - what compose's
    fault_detector does with the same message (baler.bacnet_alarms).
    Returns 'opened', 'updated', 'cleared' or None."""
    from baler import bacnet_alarms as ba

    state = ba.alarm_state(event)
    if state is None:
        return None
    uri = ba.alarm_point_uri(topic)
    when = ba._when(event, ts).timestamp()
    with app.pool.connection() as conn, conn.transaction():
        row = conn.execute("SELECT id FROM alarms WHERE rule_id = ? AND point_uri = ? AND cleared_at IS NULL",
                           (ba.RULE_ID, uri)).fetchone()
        if state == "normal":
            if row is None:
                return None
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (when, row[0]))
            return "cleared"
        msg, sev = _controller_message(event), ba.severity(event)
        if row is None:
            got = conn.execute("INSERT OR IGNORE INTO alarms (rule_id, point_uri, message, severity, opened_at) "
                               "VALUES (?,?,?,?,?) RETURNING id", (ba.RULE_ID, uri, msg, sev, when)).fetchone()
            fault_validity.stamp_ids(app, [got[0]] if got else [])
            return "opened"
        conn.execute("UPDATE alarms SET message = ?, severity = ? WHERE id = ?", (msg, sev, row[0]))
        return "updated"


def rules(app, enabled_only: bool = False) -> list[dict]:
    with app.pool.connection() as conn:
        q = ("SELECT id, name, filter, code, severity, enabled, created_at, cost_per_hour, form, lookback_min, pack_rule, "
             "description, calc_id FROM rules")
        rows = conn.execute(q + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY name").fetchall()
    return [dict(zip(("id", "name", "filter", "code", "severity", "enabled", "created_at", "cost_per_hour", "form",
                      "lookback_min", "pack_rule", "description", "calc_id"), r))
            | {"enabled": bool(r[5]), "form": r[8] or "window"} for r in rows]


def evaluate_all(app) -> dict:
    out = {}
    for rule in rules(app, enabled_only=True):
        if rule.get("calc_id"):  # moved to a periods calc: the calculations engine judges it (calc_periods)
            continue
        res = evaluate(app, rule)
        out[rule["id"]] = apply(app, rule, res["matches"]) if res["ok"] else {"error": res.get("error")}
    return out


def list_alarms(app, state: str = "open", scope=None) -> list[dict]:
    """`scope`: a site-limited caller's (baler.single.access.SiteScope): only alarms on what its sites hold."""
    from baler import haystack_api as ha

    # backfilled alarms (a rule replayed over history) are fault history, not alarms to act on
    # open: still in alarm now; unacked: in alarm, or cleared but nobody has acknowledged it yet; all
    where = "WHERE a.backfilled = 0" + {"open": " AND a.cleared_at IS NULL",
                                         "unacked": " AND (a.cleared_at IS NULL OR a.acked_at IS NULL)"}.get(state, "")
    with app.pool.connection() as conn:
        rows = conn.execute(
            f"SELECT a.id, a.rule_id, r.name, a.point_uri, a.message, a.severity, a.opened_at, a.cleared_at, "
            f"a.acked_at, a.acked_by, a.continues, a.cleared_why, (SELECT p.opened_at FROM alarms p WHERE p.id = "
            f"a.continues), a.inputs_valid FROM alarms a LEFT JOIN rules r ON r.id = a.rule_id {where} "
            "ORDER BY (a.cleared_at IS NULL) DESC, a.opened_at DESC" + ("" if scope is not None else " LIMIT 2000")).fetchall()
    if scope is not None:
        rows = [r for r in rows if scope.allows(r[3])][:2000]
    refs = [ha.uri_to_ref(r[3]) for r in rows]
    import openhay as oh

    recs = app.backend.read_ids([oh.Ref(x) for x in dict.fromkeys(refs)]) if refs else []
    dis = {ha.uri_to_ref(ha.ref_to_uri(rec["id"].id)): rec.get("dis") for rec in recs if rec}
    from baler.bacnet_alarms import RULE_ID as CONTROLLER
    from baler.single import connector_alarms, mutes

    muted = mutes.active(app)
    conn_names = connector_alarms.labels(app) if any(r[1].startswith(connector_alarms.RULE_PREFIX) for r in rows) else {}

    def source(rule_id):
        return "controller" if rule_id == CONTROLLER else "connector" \
            if rule_id.startswith(connector_alarms.RULE_PREFIX) else "rule"
    return [{"muted": muted.get(r[0]) if r[7] is None else None, "id": r[0], "rule_id": r[1],
             "rule_name": r[2] or {"controller": "Controller alarm", "connector": "Connector down"}.get(source(r[1])),
             "source": source(r[1]), "point_ref": ref, "point_dis": dis.get(ref) or conn_names.get(r[3]) or ref,
             "message": r[4], "severity": r[5], "opened_at": r[6], "cleared_at": r[7], "acked_at": r[8],
             "acked_by": r[9], "continues": r[10], "cleared_why": r[11], "began": r[12] or r[6],
             "inputs_valid": r[13]}
            for r, ref in zip(rows, refs)]


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, require_code, send_json

    @app.route("GET", "/rules")
    def get_rules(h, app, path, query, body):
        claims = require(h, app)
        if claims:  # QA A4: a viewer sees what a rule looks for (name, description, filter), not its code
            out = rules(app)
            from baler.single import calc_failed

            with app.pool.connection() as conn:  # QA A2: "we don't know" on a fault rule, where it is listed
                open_ = calc_failed.open_counts(conn)
            for r in out:
                if r.get("calc_id") in open_:
                    r["not_judged"] = open_[r["calc_id"]]
            if claims.get("role") == "viewer":
                out = [{k: v for k, v in r.items() if k != "code"} for r in out]
            send_json(h, 200, out)

    @app.route("POST", "/rules")
    def save_rule(h, app, path, query, body):
        if not require_code(h, app):  # rule code: admin and the code grant
            return
        req = json_body(h)
        try:
            r = parse_rule(app, req)
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        name, flt, code, sev, cost, form, look = (r[k] for k in ("name", "filter", "code", "severity", "cost_per_hour",
                                                                  "form", "lookback_min"))
        rid = str(req.get("id") or uuid.uuid4())
        prior = next((x for x in rules(app) if x["id"] == rid and x.get("calc_id")), None)
        if prior:  # a moved rule's edit is a new version of its calc: refused, before the rule row changes, while
            # another version waits to be accepted, unless the edit says to replace it (as a calc's save)
            from baler.single import calc_periods, calcs

            edited = {**prior, "name": name, "filter": flt, "code": code, "severity": sev, "cost_per_hour": cost,
                      "form": form, "lookback_min": look,
                      "description": req.get("description") if req.get("description") is not None else prior.get("description")}
            try:
                # what save_from_rule hands calcs.save below, override and reason too, checked before the rule
                # row is written (a bad one refused after it left the rule and its calc out of step)
                d = calcs.parse({**calc_periods._from_rule(edited), "override": req.get("override"),
                                 "reason": req.get("reason"), "replace": req.get("replace")})
                with app.pool.connection() as conn:
                    calcs.check_pending(conn, int(prior["calc_id"]), req.get("replace") is True, d)
                if not calcs._same_as_current(app, int(prior["calc_id"]), d):  # A8: tried before the rule row changes
                    from baler.single.calc_engine import dry_run

                    try:
                        dry_run(app, d, int(prior["calc_id"]))
                    except calcs.SampleFailed:
                        why = req.get("reason")
                        if req.get("override") is not True or not isinstance(why, str) or not why.strip():
                            raise  # else saved over it below, pending, audited (calcs.save)
            except calcs.PendingConflict as exc:
                send_json(h, 409, {"error": str(exc), "pending": exc.pending})
                return
            except calcs.SampleFailed as exc:
                send_json(h, 400, {"error": str(exc), "tried": exc.tried})
                return
            except calcs.CalcError as exc:
                send_json(h, 400, {"error": str(exc)})
                return
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, cost_per_hour, form, "
                         "lookback_min, description) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                         "ON CONFLICT (id) DO UPDATE SET name=excluded.name, filter=excluded.filter, code=excluded.code, "
                         "severity=excluded.severity, enabled=excluded.enabled, cost_per_hour=excluded.cost_per_hour, "
                         "form=excluded.form, lookback_min=excluded.lookback_min, "
                         "description=COALESCE(excluded.description, rules.description)",
                         (rid, name, flt, code, sev, 1 if req.get("enabled", True) else 0, time.time(), cost, form, look,
                          req.get("description")))
        moved = next((x for x in rules(app) if x["id"] == rid and x.get("calc_id")), None)
        if moved:  # /rules is a view of the periods calc it moved to: the edit is a new version of that calc
            from baler.single import calc_periods

            out = calc_periods.save_from_rule(app, moved, require(h, app, "admin").get("sub") or "admin",
                                              replace=req.get("replace") is True,
                                              override={"override": req.get("override"), "reason": req.get("reason")})
            send_json(h, 200, {"ok": True, "id": rid, "calc": out})
            return
        send_json(h, 200, {"ok": True, "id": rid})

    @app.route("DELETE", "/rules/", "/rules/{id}")
    def del_rule(h, app, path, query, body):
        if require(h, app, "admin"):
            rid = path.rsplit("/", 1)[1]
            moved = next((x for x in rules(app) if x["id"] == rid and x.get("calc_id")), None)
            with app.pool.connection() as conn:
                conn.execute("DELETE FROM rules WHERE id = ?", (rid,))
            if moved:  # and the periods calc it moved to (its stored periods stay, as a deleted rule's do)
                from baler.single import calcs

                calcs.delete(app, int(moved["calc_id"]), "rule deleted", force=True, reason=f"rule {rid} deleted")
            send_json(h, 200, {"ok": True})

    @app.route("POST", "/rules/", "/rules/to-calcs", "/rules/history-test", "/rules/{id}/(test|run|backfill)")
    def test_or_run(h, app, path, query, body):
        """POST /rules/<id>/test: evaluate now, change nothing.
        POST /rules/<id>/run: evaluate now and open/clear alarms.
        POST /rules/to-calcs saves calc expressions: admin and the code grant."""
        parts = path.strip("/").split("/")
        if not (require_code(h, app) if parts == ["rules", "to-calcs"] else require(h, app, "admin")):
            return
        if parts == ["rules", "to-calcs"]:  # move rules (all, or {"ids": [...]}) to periods calcs
            from baler.single import calc_periods

            req = json_body(h) or {}
            ids = req.get("ids") if isinstance(req, dict) else []
            if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
                send_json(h, 400, {"error": 'send {"ids": [rule id, ...]}, or nothing for every rule'})
                return
            who = (require(h, app, "admin") or {}).get("sub") or "admin"
            from baler import haystack_api as ha
            from baler.single.calcs import CalcError

            moved, refused = {}, {}
            for r in rules(app):
                if ids is None or r["id"] in ids:
                    try:
                        moved[r["id"]] = calc_periods.migrate_rule(app, r, who)
                    except (CalcError, ha.OpError) as exc:  # stays a rule, run by the rules loop, until it is fixed
                        refused[r["id"]] = f"{r['name']}: {exc}"
            send_json(h, 200, {"moved": moved, "refused": refused})
            return
        found = [r for r in rules(app) if len(parts) == 3 and r["id"] == parts[1]]
        if found and found[0].get("calc_id") and parts[2] in ("backfill", "run"):
            from baler.single import calc_engine

            if parts[2] == "backfill":
                send_json(h, 409, {"error": f"this rule runs as calc {found[0]['calc_id']}: the engine keeps its "
                                            "periods up to date over its history; change it there"})
                return
            send_json(h, 200, {"ok": True, "calc": calc_engine.tick(app, only=int(found[0]["calc_id"]))})
            return
        if parts == ["rules", "history-test"] or (len(parts) == 3 and parts[2] == "backfill"):
            _over_history(h, app, parts)
            return
        if len(parts) != 3 or parts[2] not in ("test", "run"):
            send_json(h, 404, {"error": "not found"})
            return
        found = [r for r in rules(app) if r["id"] == parts[1]]
        if not found:
            send_json(h, 404, {"error": "no such rule"})
            return
        res = evaluate(app, found[0])
        if res["ok"]:
            from baler import haystack_api as ha

            matches = res["matches"]
            if parts[2] == "run":
                res["applied"] = apply(app, found[0], matches)
            res["matches"] = [{"point_ref": k, "point_dis": k, "message": v if isinstance(v, str) else found[0]["name"]}
                              for k, v in matches.items()]
            del ha
        send_json(h, 200, res)

    def _over_history(h, app, parts):
        """POST /rules/history-test {filter, code, name?, cost_per_hour?, days=30, step_min=60}:
        an unsaved rule over the past `days`, as fault history; stores nothing.
        POST /rules/<id>/backfill {days | start, end, step_min}: a saved rule's
        past faults stored as backfilled alarms."""
        from baler.single import faults

        req = json_body(h) if h.headers.get("Content-Length") not in (None, "0") else {}
        try:
            step_s = int(float(req.get("step_min", 60)) * 60)
            now = time.time()
            if req.get("start"):
                start, end = _when(req["start"]), (_when(req["end"]) if req.get("end") else now)
            else:
                days = float(req.get("days", 30))
                if not 0 < days <= 800:
                    raise ValueError("days is between 0 and 800")
                start, end = now - days * 86400, now
        except (TypeError, ValueError) as exc:
            send_json(h, 400, {"error": f"bad period: {exc}"})
            return
        if step_s < 300 or end <= start or (end - start) / step_s > 250_000:
            send_json(h, 400, {"error": "step_min is 5 or more, the period ends after it starts, and at most "
                                        "250,000 steps"})
            return
        if parts[1] == "history-test":
            try:  # the same reading of a rule as saving it: form, lookback and all
                rule = {**parse_rule(app, {"name": "test", "severity": "warning", **req}), "id": "test"}
            except ValueError as exc:
                send_json(h, 400, {"error": str(exc)})
                return
            res = replay(app, rule, start, end, step_s=step_s)
            if res["ok"]:
                from baler import haystack_api as ha

                rows = [("test", ha.ref_to_uri(p), a, b, 1) for p, a, b, _ in res.pop("intervals")]
                res["faults"] = faults.summarize(app, rows, start, end, {"test": rule})
            send_json(h, 200, res)
            return
        found = [r for r in rules(app) if r["id"] == parts[1]]
        if not found:
            send_json(h, 404, {"error": "no such rule"})
            return
        send_json(h, 200, backfill(app, found[0], start, end, step_s=step_s))

    @app.route("GET", "/alarms")
    def get_alarms(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            sc = access.scope(app, claims)
            send_json(h, 200, list_alarms(app, (query.get("state") or ["open"])[0], sc if access.limited(sc) else None))

    @app.route("POST", "/alarms/", "/alarms/{n}/ack")
    def ack(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[2] != "ack" or not parts[1].isdigit():
            send_json(h, 404, {"error": "not found"})
            return
        from baler.single.edit import _who as who_is  # a key by its name, never its id
        who = who_is(app, claims) or claims["sub"]
        sc = access.scope(app, claims)
        if access.limited(sc):
            with app.pool.connection() as conn:
                row = conn.execute("SELECT point_uri FROM alarms WHERE id = ?", (int(parts[1]),)).fetchone()
            if row is None or not sc.allows(row[0]):
                send_json(h, 404, {"ok": False, "error": "no such alarm"})
                return
        with app.pool.connection() as conn:
            n = conn.execute("UPDATE alarms SET acked_at = ?, acked_by = ? WHERE id = ? AND acked_at IS NULL",
                             (time.time(), who, int(parts[1]))).rowcount
            there = n or conn.execute("SELECT 1 FROM alarms WHERE id = ?", (int(parts[1]),)).fetchone()
        if n:
            send_json(h, 200, {"ok": True})
        else:  # said in words, as every other refusal is
            send_json(h, 409 if there else 404, {"ok": False, "error": "already acknowledged" if there else "no such alarm"})

