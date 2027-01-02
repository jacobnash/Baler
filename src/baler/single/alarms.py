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
    POST /rules/history-test {filter, code, days}     an unsaved rule over past history (or start/end, all; extent)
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

import contextlib
import itertools
import logging
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import fault_dates as _fd
from baler.single import fault_validity, rule_verdict
from baler.single import (
    health_safety as _hs,  # clinical, lab and collection spaces: no energy advice
)

log = logging.getLogger(__name__)
SEVERITIES = ("info", "warning", "critical")
_WRAP = """
points = read_all({filter!r})
if len(points):
    his = his_read(list(points['id']), {start!r}, {end!r})
else:
    his = pd.DataFrame()
latest = his.ffill().iloc[-1] if len(his) else pd.Series(dtype=float)
window_start = pd.Timestamp({start!r})
NOT_JUDGED = {{}}  # {{point id: why}}: a window rule's points it could not judge (rule_library's _on, _all_hour, _has)
{code}
"""
_TAIL = """
_r = {result_expr}
if isinstance(_r, pd.DataFrame):
    _r = _r.iloc[:, 0]
_r = dict(_r) if not isinstance(_r, dict) else _r
{{"matches": {{str(k): (v if isinstance(v, str) else bool(v) if v is not None and v == v else False) for k, v in _r.items()}},
 "not_judged": {{str(k): str(v) for k, v in (globals().get("NOT_JUDGED") or {{}}).items()}},
 "ids": [str(i) for i in (points["id"] if len(points) else [])]}}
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
_READS = set()  # every point whose history the rule read (calc_periods' read set)
def _frame(ids):
    key = tuple(ids)
    _READS.update(str(i) for i in ids)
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
_m = _t = _start  # the steps go on from START across each month's read: a month never restarts them (Jan 1 2027)
while _m < _end:
    _m2 = min(_end, (_m.tz_convert("UTC").tz_localize(None).to_period("M") + 1).to_timestamp().tz_localize("UTC"))
    _CH.update(start=_m - _win, end=_m2, frames={})
    while _t < _m2:
        _steps += 1
        his = _slice(_ids, _t - _win, _t)
        window_start = _t - _win
        latest = his.ffill().iloc[-1] if len(his) else pd.Series(dtype=float)
        NOT_JUDGED = {}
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
# the last step's word on each point (G6): what the rule could not judge then, and why
_nj = {str(k): {"reason": str(v), "share": None, "now": True} for k, v in (globals().get("NOT_JUDGED") or {}).items()}
{"intervals": _out, "still_matching": sorted(_open), "steps": _steps, "points": len(_ids), "errors": _errors,
 "first_error": _first_error, "not_judged": _bad, "not_judged_points": _nj, "ids": [str(i) for i in _ids],
 "reads": sorted(_READS | {str(i) for i in _ids}), "vsets": [], "seconds": round(_time.perf_counter() - _t0, 2)}
"""


# Frame rules: the rule's code is one expression over a whole period, a
# time-by-point frame (True or a message where a point is in fault), so a
# year backfills in one pass and the live check is its last row. The code
# sees `points`, `his` (values carried forward), `raw` (as stored) and the
# helpers below; FRAME_HELPERS is documented in rule_packs.py.
FRAME_HELPERS = r"""
import math
_ra = {}
_COARSE = {}  # point id -> why its trend is too coarse to judge (hunting_frame, short_cycles): "can't tell", not "no fault"
_UNIT_OF = {}  # point id -> its unit tag, from every record read
# Not judged (rule-engine audit G6): where an input a rule needs is unknown, its gate fails closed (no fault), and
# the point is noted here so it shows as "not judged: <reason>", never as clean. _PEND holds this frame's notes
# ({point: [unknown mask, reasons]}); _fold adds them up into _UNJUDGED ({point: reasons, rows unknown, rows, now})
_PEND = {}
_UNJUDGED = {}
from baler.single import validity as _vy  # THE definition of a reading valid at a time (round 5)
STATUS_MAX_AGE_H = int(_vy.CEILING_S // 3600)  # a change-of-value point with no reading for longer, its equipment
                                              # quiet, is unknown (G7); a polled one by its own cadence (validity)
COV_HINT = " (if this point is trended on change of value, tag it hisMode: \"cov\")"
_QTY_TAGS = ("temp", "pressure", "flow", "power")  # a point with one of these and no unit can't be judged on a limit
_NO_UNIT = set()  # such points, from every record read (G8)
_COV = set()  # points trended on change of value (hisMode or hisInterpolate "cov", or a cov marker): a steady value
              # stores nothing, so each holds while its equipment reports (validity; review H4, round 5)
def _read(f):
    if f not in _ra:
        _ra[f] = read_all(f)
        if len(_ra[f]) and "unit" in _ra[f]:
            for i, u in zip(_ra[f]["id"], _ra[f]["unit"]):
                if isinstance(u, str) and u:
                    _UNIT_OF[i] = u
        if len(_ra[f]) and "equipRef" in _ra[f]:
            for i, e in zip(_ra[f]["id"], _ra[f]["equipRef"]):
                if isinstance(e, str) and e:
                    _EQUIP_OF.setdefault(i, e)
        if len(_ra[f]):
            for t in ("hisMode", "hisInterpolate"):
                if t in _ra[f]:
                    _COV.update(i for i, v in zip(_ra[f]["id"], _ra[f][t]) if str(v).lower() == "cov")
            if "cov" in _ra[f]:
                _COV.update(i for i, v in zip(_ra[f]["id"], _ra[f]["cov"]) if v is True)
            qty = np.zeros(len(_ra[f]), bool)
            for t in _QTY_TAGS:
                if t in _ra[f]:
                    qty |= _ra[f][t].eq(True).values
            kind = _ra[f]["kind"] if "kind" in _ra[f] else pd.Series([None] * len(_ra[f]))
            for i, q, k in zip(_ra[f]["id"], qty, kind):
                if q and k != "Bool" and i not in _UNIT_OF:
                    _NO_UNIT.add(i)
    return _ra[f]
_ALT = {}  # {point: {input: {source: {reason: mask}}}}: sources that stand in for one another (outside air: the
           # equip's own sensor, else the site's): the point is unknown only where every source it has is unknown
def _note(unknown, reason, alt=None):
    "points where `unknown` (a frame like his) is true were not judged there, for `reason`; alt=(input, source): one of the sources of an input the point has (_has_source), unknown only where all of them are"
    if not len(unknown.columns) or not len(his.index):
        return
    u = unknown.reindex(index=his.index, columns=his.columns).fillna(False).astype(bool)
    for p in u.columns[u.values.any(axis=0)]:
        by = _PEND.setdefault(p, {}) if alt is None else _ALT.setdefault(p, {}).setdefault(alt[0], {}).setdefault(alt[1], {})
        by[reason] = (by[reason] | u[p].values) if reason in by else u[p].values.copy()
def _has_source(cols, alt):
    "these points have source alt[1] of input alt[0] (where it is known, they are judged on it)"
    for p in cols:
        _ALT.setdefault(p, {}).setdefault(alt[0], {}).setdefault(alt[1], {})
def _fold(a, b, live):
    "this frame's notes into _UNJUDGED: rows unknown out of the rows judged ([a, b), or the whole frame live)"
    _LASTUNK.clear()
    if not len(his.index):
        _PEND.clear()
        _ALT.clear()
        return
    n = len(his.index)
    for p, inputs in _ALT.items():  # an input with several sources: unknown where every source is (each one's reasons)
        for srcs in inputs.values():
            unk = [np.logical_or.reduce(list(by.values())) if by else np.zeros(n, bool) for by in srcs.values()]
            allu = np.logical_and.reduce(unk) if unk else np.zeros(n, bool)
            for by in srcs.values():
                for r, x in by.items():
                    if (x & allu).any():
                        d = _PEND.setdefault(p, {})
                        d[r] = (d[r] | (x & allu)) if r in d else (x & allu)
    _ALT.clear()
    sel = np.ones(len(his.index), bool) if live else np.asarray((his.index >= a) & (his.index < b))
    for p, by in _PEND.items():
        m = np.logical_or.reduce(list(by.values()))
        if globals().get("EACH"):  # (a rule judged a point at a time: no fault where its point is not judged)
            _LASTUNK[str(p)] = m
        e = _UNJUDGED.setdefault(str(p), {"reasons": [], "unknown": 0, "rows": 0, "now": False, "now_reasons": []})
        e["unknown"] += int(m[sel].sum())
        e["rows"] += int(sel.sum())
        e["now"] = bool(m[-1])
        e["now_reasons"] = [w for w, x in by.items() if x[-1]]  # why it can't be judged at the frame's end
        e["reasons"] += [w for w, x in by.items() if x[sel].any() and w not in e["reasons"]]
    _PEND.clear()
_LASTUNK = {}  # a rule judged a point at a time: {point: its rows of the last frame (his.index) not judged}
_AT_STEPS = False  # the rule judges at every step itself (silent, replayed): so is each point of such a rule
def _not_judged():
    "{point: {reason, share, now}}: the points a rule could not judge (an input unknown; a trend too coarse)"
    out = {p: {"reason": "; ".join(e["now_reasons"] if e["now"] else e["reasons"]),
               "share": round(e["unknown"] / max(1, e["rows"]), 3), "now": e["now"]}
           for p, e in _UNJUDGED.items() if e["unknown"] or e["now"]}
    for p, why in _COARSE.items():
        out[p] = {"reason": "data too coarse", "detail": why, "share": 1.0, "now": True}
    return out
# a status stored as text (a BACnet multistate, a Niagara enum): its common words read as 1 and 0, where they were
# NaN, so a fan reporting "ON" read as off and its unit was never judged (review H3)
_ON_WORDS = {"on": 1.0, "true": 1.0, "run": 1.0, "running": 1.0, "start": 1.0, "started": 1.0, "occupied": 1.0,
             "occ": 1.0, "active": 1.0, "yes": 1.0, "enabled": 1.0, "off": 0.0, "false": 0.0, "stop": 0.0,
             "stopped": 0.0, "unoccupied": 0.0, "unocc": 0.0, "inactive": 0.0, "no": 0.0, "idle": 0.0,
             "disabled": 0.0}
def _word(x):
    return _ON_WORDS.get(x.strip().lower(), x) if isinstance(x, str) else x
def _num(df):
    if not len(df.columns):
        return df
    return df.apply(lambda c: pd.to_numeric(c if pd.api.types.is_numeric_dtype(c) else c.astype(object).map(_word), errors="coerce"))
def _working_unit(i):
    "the unit a point's values are judged in: the rule's working unit for its kind (RULE_UNITS), else its own"
    from baler.single import units as _u
    own = _UNIT_OF.get(i)
    want = (globals().get("RULE_UNITS") or {}).get(_u.dimension(own)) if own else None
    return want or own
def _to_working(df):
    # read-time conversion to the rule's working units (a pack rule's limits are in °F, inH2O, cfm): a point
    # trended in °C, Pa or L/s is judged on the same scale, its unit tag and stored history untouched. A
    # temperature, pressure, flow or power point with no unit tag reads as unknown: nothing says what it is in,
    # and a limit in °F says nothing about a number that may be °C (rule-engine audit G8)
    if not globals().get("RULE_UNITS") or not len(df.columns):
        return df
    from baler.single import units as _u
    for c in df.columns:
        if c in _NO_UNIT:  # a temperature (pressure, flow, power) with no unit tag: unknown, not judged (G8)
            df[c] = np.nan
            continue
        own, want = _UNIT_OF.get(c), _working_unit(c)
        if own and want and own != want:
            df[c] = _u.convert(df[c].values.astype(float), own, want)
    return df
def _his(ids, a, b, tz=None, before=None):
    # the stored readings of `ids` over [a, b), as numbers in the rule's working units. Read by _input alone.
    # tz="UTC": only the reading times are wanted (a point whose own zone is unknown still has them)
    # before=n: each point's last n readings before `a` instead (not null; by an index seek, however old):
    #   {id: (times s, values as stored)}: the reading carried into the frame and validity's history (round 7)
    if not ids:
        return {} if before else pd.DataFrame()
    _READS.update(str(i) for i in ids)
    # the frame converts what it reads itself (_to_working): the console's unit snapshot of each read (for convert()
    # and column headings, runner._known_frame) is not kept here; on a large replay it took the worker over its memory
    if getattr(his_read, "__self__", None) is not None:
        his_read.__self__.units_known = False
    if before:
        got = samples_before(list(ids), a, int(before)) if "samples_before" in globals() else {}
        return {i: (np.array([float(t) / 1000 for t, _ in (got.get(i) or ())], float),
                    [v for _, v in (got.get(i) or ())]) for i in ids}
    df = _num(his_read(list(ids), a.isoformat(), b.isoformat(), tz=tz) if tz else his_read(list(ids), a.isoformat(), b.isoformat()))
    for i in ids:
        if i not in df:
            df[i] = np.nan
    return _to_working(df[list(ids)])
def _empty():
    return pd.DataFrame(np.nan, index=his.index, columns=his.columns)
_READS = set()  # every point whose history this run read or would read (_his; a change-of-value point's equipment-
               # mates whether or not they were needed this time): a late write to one of them can move it
_VUSED = set()  # the validity settings (floor s, factor) its reads were judged with (calc_periods: the reach)
_INPUTS = {}  # our point: every other input lined up with it (a sibling, a gate, outside air), as read
_EQUIP_OF = {}  # point id -> its equip, from every record read (a change-of-value point holds while that reports)
def _vset():
    "validity's settings for this rule: its parameters validity_floor_minutes and validity_factor (the calc's tuning table), else the site's `validity` setting (VALIDITY: floor_minutes, factor), else validity's defaults; with where they came from, for the reason"
    site = globals().get("VALIDITY") or {}
    fm, fa = globals().get("validity_floor_minutes"), globals().get("validity_factor")
    src = "this rule's setting" if (fm is not None or fa is not None) else (
        site.get("source") or "site default; change it in Settings")
    return {"floor_s": float(fm if fm is not None else site.get("floor_minutes", _vy.FLOOR_S / 60)) * 60,
            "factor": float(fa if fa is not None else site.get("factor", _vy.FACTOR)), "source": src}
def _input(want, owner=None, rows=None, stored=None, a=None, b=None, as_stored=False, last=False, record=True,
           vkw=None):
    # THE ONE READ PATH (rule-engine audit, round 5): every helper that reads a point's history reads it here, and
    # nowhere else (tests/test_rule_engine_review.py finds any that doesn't, by name). Whether a reading still stands
    # at a row is decided by baler.single.validity.validity at that row alone (cadence- and equipment-aware), live
    # and in replay alike, so the engine and the point status never disagree.
    #   want: a list of point ids (the frame's targets: a frame by id); or {owner: point id}, `owner` the column of
    #         `points` that keys it ("equipRef", "siteRef"): lined up with his, a column per our point, recorded
    #         into _INPUTS (the live-judging rule compares them)
    #   -> (values, why) over `rows` (his.index by default): each point's latest reading at or before the row where
    #      it is valid then, else NaN; why: validity's reason where not valid ('' where valid, NaN: no such input)
    #   as_stored: the readings as stored over [a, b) (default the frame), nothing carried or judged (raw)
    #   last: {id: its last reading's time before `a`, or None}
    #   before `a`, each point's last validity.N_GAPS + 1 readings (_his before=): the one carried into the frame,
    #   and how validity knows its usual gap and whether it has ever had two readings, however long ago (round 7:
    #   a fixed window back made a point dead 60 h, or one reporting daily or slower, "learning" for ever)
    #   vkw: validity's settings (floor_s, factor, source): silent(minutes)'s own, else this rule's (_vset)
    a = A if a is None else a
    b = B if b is None else b
    key = want if isinstance(want, dict) else None
    ids = sorted(set(key.values())) if key is not None else list(want)
    if last:
        pre = _his(ids, a, None, before=1)
        return {i: (pd.Timestamp(pre[i][0][-1], unit="s", tz="UTC") if len(pre[i][0]) else None) for i in ids}
    if as_stored:
        return _his(ids, a, b)
    rows = his.index if rows is None else rows
    if key is not None and (not ids or not len(rows) or owner not in points):
        e = _empty()
        return e, e.astype(object)
    vals = np.full((len(rows), len(ids)), np.nan)
    whys = np.full((len(rows), len(ids)), "", dtype=object)
    if ids and len(rows):
        src = _his(ids, a, b) if stored is None else stored.reindex(columns=ids)
        pre = _his(ids, a, None, before=_vy.N_GAPS + 1)
        pre = {c: _readings(*pre[c]) for c in ids}  # as numbers: what the frame itself counts as a reading
        prior = {c: (t[-1], v[-1]) for c, (t, v) in pre.items() if len(t)}
        _READS.update(str(i) for i in ids)
        for c in ids:  # what it would read: a change-of-value point's equipment-mates (validity), needed now or not
            if c in _COV:
                _READS.update(str(i) for i in _mates(c))
        rs = _secs(rows)
        tsrc = _secs(src.index) if len(src.index) else np.zeros(0)
        vk = vkw if vkw is not None else _vset()
        floor = vk["floor_s"]
        _VUSED.add((float(floor), float(vk["factor"])))
        pv = _prior_working(prior, ids)
        pts, ks, vs, needy = [], [], [], []
        num = len(src.index) and all(d.kind in "fiub" for d in src.dtypes)
        arr = src.to_numpy(float, na_value=np.nan) if num else None  # all numbers (the usual case): one array, not a column a time
        for j, c in enumerate(ids):
            if num:
                ok = ~np.isnan(arr[:, j])
                t, v = tsrc[ok], arr[ok, j]
            else:
                ok = src[c].notna().values if len(src.index) else np.zeros(0, bool)
                t, v = tsrc[ok], src[c].values[ok].astype(float)
            if c in pv:  # its last reading before the frame: where a value carried into it comes from
                t, v = np.concatenate(([pv[c][0]], t)), np.concatenate(([pv[c][1]], v))
            pt = {"times": t, "cov": c in _COV}
            k = np.searchsorted(t, rs, side="right") - 1
            age = rs - np.where(k >= 0, t[np.maximum(k, 0)] if len(t) else np.nan, np.nan)
            # validity needs a point's earlier samples only where a reading is past the floor (below it, valid
            # whatever its gap): its last N_GAPS + 1 before the frame (pre), for those points alone
            n = bool(np.any(age > floor))
            if n and c in _COV and np.any(age > _vy.cov_allowance(floor)):
                pt["equip"] = True
            pts.append(pt)
            ks.append(k)
            vs.append(v)
            needy.append(n)
        for j, (c, pt, k, v, n) in enumerate(zip(ids, pts, ks, vs, needy)):
            have = k >= 0
            if n:
                if pt.pop("equip", False):
                    pt["equip_times"] = _equip_times(c, a, b)
                elif not pt["cov"]:
                    pt["times"] = np.concatenate((pre[c][0], pt["times"]))
            ok, why = _vy.validity(pt, rs, **vk) if n else (have, None)
            vals[:, j] = np.where(ok & have, v[np.maximum(k, 0)] if len(v) else np.nan, np.nan)
            whys[:, j] = why if n else np.where(have, "", "no reading")
    if key is None:
        # copy=False: the arrays are this call's own; a copy of each (rows x points, the reasons as objects) is what
        # took a long replay over the worker's memory
        return (pd.DataFrame(vals, index=rows, columns=ids, copy=False),
                pd.DataFrame(whys, index=rows, columns=ids, dtype=object, copy=False))
    if not len(his.index):
        return _empty(), _empty().astype(object)
    # each of our points takes its owner's column (arrays, then one frame: not a column a time)
    out = np.full((len(his.index), len(his.columns)), np.nan)
    outw = np.full((len(his.index), len(his.columns)), np.nan, dtype=object)
    at = {c: j for j, c in enumerate(ids)}
    col = {c: j for j, c in enumerate(his.columns)}
    nounit = []
    for p, o in zip(points["id"], points[owner]):
        i = key.get(o)
        if i is not None and i in at and p in col:
            out[:, col[p]] = vals[:, at[i]]
            outw[:, col[p]] = whys[:, at[i]]
            if record:
                _INPUTS.setdefault(p, []).append(pd.Series(out[:, col[p]].copy(), index=his.index, name=p))
            if i in _NO_UNIT and globals().get("RULE_UNITS"):
                nounit.append(p)
    if nounit:
        _note(pd.DataFrame(True, index=his.index, columns=nounit), "unit unknown")
    return (pd.DataFrame(out, index=his.index, columns=his.columns, copy=False),
            pd.DataFrame(outw, index=his.index, columns=his.columns, dtype=object, copy=False))
def _readings(t, v):
    "(times, values) of the readings among stored ones that read as a number (_num's words): what a frame counts"
    keep = []
    for x in v:
        try:
            keep.append(float(_word(x)) == float(_word(x)))
        except (TypeError, ValueError):
            keep.append(False)
    keep = np.array(keep, bool)
    return (t[keep], [x for x, k in zip(v, keep) if k]) if len(t) else (t, [])
def _prior_working(prior, ids):
    "{id: (time, value in the rule's working units)} of each point's last reading before the frame (value_before)"
    got = {}
    for c in ids:
        x = prior.get(c)
        if x is None:
            continue
        try:
            got[c] = (float(x[0]) if isinstance(x[0], (int, float, np.floating)) else pd.Timestamp(x[0]).timestamp(),
                      float(_word(x[1])))
        except (TypeError, ValueError):
            pass
    if not got:
        return {}
    try:  # all at once (it was a frame a point): the same conversion, column by column
        w = _to_working(pd.DataFrame({c: [v] for c, (_, v) in got.items()}))
        return {c: (t, w[c].iloc[0]) for c, (t, _) in got.items()}
    except (TypeError, ValueError):
        out = {}
        for c, (t, v) in got.items():
            try:
                out[c] = (t, _to_working(pd.DataFrame({c: [v]}))[c].iloc[0])
            except (TypeError, ValueError):
                pass
        return out
def _mates(c):
    "the other points of c's equip (a change-of-value point holds while they report)"
    e = _EQUIP_OF.get(c)
    if e is None:
        return []
    allp = _read("point and his")
    return [i for i, q in zip(allp["id"], allp["equipRef"]) if q == e and i != c] if len(allp) and "equipRef" in allp else []
def _equip_times(c, a, b):
    "the times the other points of c's equip read over [a, b), and each one's last validity.N_GAPS + 1 before `a`"
    flat = _mates(c)
    if not flat:
        return None
    got = _his(flat, a, b, tz="UTC")
    t = _secs(got.index[got.notna().any(axis=1).values]) if len(got.index) else np.zeros(0)
    pre = _his(flat, a, None, before=_vy.N_GAPS + 1)
    return np.concatenate([t] + [_readings(*pre[i])[0] for i in flat])
def _note_input(out, why, what, alt=None):
    "notes our points whose input (out, why from _input) is unknown at a row where the target is known: `what` + why; alt=(input, source): one of several sources of that input"
    if not len(out.columns) or not len(his.index):
        return
    w = why.reindex(index=his.index, columns=his.columns)
    if alt is not None:
        _has_source([c for c in w.columns if w[c].notna().any()], alt)
    unk = out.reindex(index=his.index, columns=his.columns).isna() & his.notna() & w.notna() & w.ne("")
    for r in _reasons(w, unk):
        hint = "" if ("equipment quiet" in r or r == "no reading") else COV_HINT
        _note(unk & w.eq(r), what + r + hint, alt)
def _reasons(w, m):
    "the distinct reasons (text) in `w` where `m`"
    return sorted({r for r in w.values[m.values] if isinstance(r, str) and r}) if m.values.any() else []
def _words(flt):
    return " ".join(w for w in flt.split() if w != "and")
def _sib(flt, note=True):
    s = _read(flt)
    if not len(s) or "equipRef" not in s:
        return _empty()
    key = {}
    for i, e in zip(s["id"], s["equipRef"]):
        key.setdefault(e, i)
    out, why = _input(key, "equipRef")
    if note:  # where it is unknown and the target is known, the point is not judged there, and said so
        w = set(flt.replace("(", " ").replace(")", " ").split())
        _note_input(out, why, "an input gone quiet (" + _words(flt) + "): ",
                    ("outside air temp", "own") if {"outside", "air", "temp"} <= w else None)
    return out
def sib(flt):
    "the same equip's point matching `flt`, as a frame lined up with `his` (NaN where there's none, or where its reading is not valid then: baler.single.validity)"
    return _sib(flt)
def site_oat():
    "outside air temperature for each point's site: an outside air sensor, else the site's weather (NaN where its reading is not valid then)"
    s = _read("(outside or weather) and air and temp and sensor and point")
    if not len(s) or "siteRef" not in s:
        return _empty()
    key = {}
    for i, site, w in zip(s["id"], s["siteRef"], s["weather"] if "weather" in s else [None] * len(s)):
        if site not in key or w is not True:  # a building's own sensor first
            key[site] = i
    out, why = _input(key, "siteRef")
    # an alternative to the equip's own outside air sensor (sib(...).fillna(site_oat())): the point is not judged
    # only where every source of outside air it has is unknown
    _note_input(out, why, "outside air gone quiet: ", ("outside air temp", "site"))
    return out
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
_TGT_WHY = set()  # this frame's reasons a target's own reading is not valid (gone quiet): see _own_reporting
def _own_reporting(cols):
    # silent() and stale() judge a point's own reporting: its reading gone quiet is what they find, not a reason
    # not to judge it (the stale-sensor rule fired only while the target's last value was still held)
    for p in cols:
        for r in _TGT_WHY:
            _PEND.get(p, {}).pop(r, None)
        if p in _PEND and not _PEND[p]:
            del _PEND[p]
def stale(minutes):
    "true where a point has no stored sample in the last `minutes`, counted from its last reading however old. Judged at every reading, the frame's end and, replayed, every step; live, at the time the rule runs, so for a source that delivers in batches make `minutes` longer than its batch interval. A point never read is not judged"
    # #424: it was a rolling window over the frame's rows, so a point with no reading in the frame (alone in it, or
    # every point of it quiet) was never stale, and live it was judged at the last row of any point, not now
    global _AT_STEPS
    _own_reporting(raw.columns)
    if not len(raw.columns):
        return raw.astype(bool)
    idx = raw.index.union(pd.DatetimeIndex([B]))
    step = globals().get("STEP_S")
    if globals().get("MODE") != "live" and step:  # silence has no readings to judge at: judge every step too
        _AT_STEPS = True
        idx = idx.union(pd.date_range(pd.Timestamp(A).ceil(f"{int(step)}s"), B, freq=f"{int(step)}s"))
    sec = _secs(idx)
    own = raw.notna().reindex(index=idx, fill_value=False).values
    last = np.where(own, sec[:, None], np.nan)
    prior = _input(list(raw.columns), last=True)  # each point's last reading before the frame, however old
    for j, c in enumerate(raw.columns):
        if prior.get(c) is not None and len(idx) and np.isnan(last[0, j]):
            last[0, j] = prior[c].timestamp()
    last = pd.DataFrame(last, index=idx, columns=raw.columns).ffill().values
    with np.errstate(invalid="ignore"):
        return pd.DataFrame((sec[:, None] - last) >= float(minutes) * 60, index=idx, columns=raw.columns)
def silent(minutes=None, factor=None, q=None):
    "true where a point's own reading is no longer valid (baler.single.validity, the one definition: by default no reading for @@VALIDITY@@). Its floor and factor are this rule's (its parameters, else the site's `validity` setting); `minutes` sets the floor, either way (silent(30): 30 minutes), `factor` the multiple; `q` is unused. A point with one reading (its rate unknown) is not judged, never silent. Judged at every reading, the frame's end and, replayed, every step. Nothing ever read: live, silent; replayed, not judged (it may not have existed yet)"
    # round 6 (orchestrator): it estimated a rhythm of its own (factor x the 95th percentile of gaps, at least
    # `minutes`), so the stale-sensor rule and "not valid" disagreed about a point quiet between 1 and 2 hours
    global _AT_STEPS
    if not len(raw.columns):
        return raw.astype(bool)
    _own_reporting(raw.columns)
    idx = raw.index.union(pd.DatetimeIndex([B]))
    step = globals().get("STEP_S")
    if globals().get("MODE") != "live" and step:  # silence has no readings to judge at: judge every step too
        _AT_STEPS = True  # (a rule judged a point at a time judges every point at the steps then)
        idx = idx.union(pd.date_range(pd.Timestamp(A).ceil(f"{int(step)}s"), B, freq=f"{int(step)}s"))
    kw = _vset()
    if minutes is not None:
        kw.update(floor_s=float(minutes) * 60.0, source=f"this rule's silent({minutes:g})")
    if factor is not None:
        kw.update(factor=float(factor), source=f"this rule's silent({minutes if minutes is not None else ''}, factor={factor:g})".replace("(, ", "("))
    _, why = _input(list(raw.columns), rows=idx, stored=raw, vkw=kw)
    # (in place where it can be: a replay's rows x points of reasons is the frame's largest array, and each copy of
    # it counted against the worker's memory)
    if not (why.index.equals(idx) and why.columns.equals(raw.columns)):
        why = why.reindex(index=idx, columns=raw.columns)
    if why.isna().values.any():
        why = why.fillna("no reading")
    learn = why.eq(_vy.LEARNING)
    if learn.values.any() and "his" in globals():  # its rate not known yet: not judged there, said so (never "not reporting")
        _note(learn.reindex(his.index).fillna(False), _vy.LEARNING)
    live = globals().get("MODE") == "live"
    return why.ne("") & ~learn & (why.ne("no reading") | live)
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
# a supply fan's status, most specific first: the first of these an equip has is its fan status (review H3: the
# exact `discharge and air` set missed `discharge fan run sensor` and `fan status` points)
FAN_STATUS = ("discharge and air and fan and run and sensor", "discharge and fan and run and sensor",
              "supply and fan and run and sensor", "fan and run and sensor and not exhaust and not return",
              "fan and status and sensor and not exhaust and not return")
# a plant machine's own run status: not one of its pumps' or fans' that shares the equip
RUN_STATUS = ("run and sensor and not pump and not fan and not compressor", "run and sensor")
def _air_of():
    "{equip: the equip that supplies it with air}: its airRef, else its ahuRef (Baler's ref dialog writes ahuRef)"
    out = {}
    for tag in ("ahuRef", "airRef"):  # airRef last: it wins where both are set
        eq = _read(f"equip and {tag}")
        if len(eq) and tag in eq:
            for v, a in zip(eq["id"], eq[tag]):
                if isinstance(a, str) and a:
                    out[v] = a
    return out
def _status_key(flt, air=False):
    "{our equip: its status point's id}: the equip's own point matching `flt` (a filter, or several in order of preference); with air, its air handler's (airRef, else ahuRef) for an equip that has one, its own for one that has none or is an AHU or RTU itself"
    first = {}
    for f in ((flt,) if isinstance(flt, str) else flt):
        s = _read(f)
        if len(s) and "equipRef" in s:
            for i, e in zip(s["id"], s["equipRef"]):
                first.setdefault(e, i)
    if not air:
        return first
    # a unit's own fan where it has no air supplier, or where it is itself an air handler or rooftop unit (review
    # H2: a single-zone unit); anything fed by an air handler, its air handler's. A fan-powered box's own fan (off
    # in cooling, by design) is not the air supply: gating on it hid a hot zone (review round 2, item 5)
    sup = _air_of()
    units_ = _read("equip and (ahu or rtu or airHandlingEquip)")
    units_ = set(units_["id"]) if len(units_) else set()
    key = {e: i for e, i in first.items() if e not in sup or e in units_}
    for v, a in sup.items():
        if v not in key and a in first:
            key[v] = first[a]
    return key
def _secs(idx):
    "epoch seconds of a time index (NaN for an index that holds no times: a frame with no readings)"
    if isinstance(idx, pd.DatetimeIndex):
        return np.asarray((idx - pd.Timestamp(0, tz="UTC")) / pd.Timedelta(seconds=1), float)
    return np.full(len(idx), np.nan)
def _status(flt, air=False):
    "a run status lined up with his, NaN where unknown: no such point, no reading yet, or its reading not valid then (baler.single.validity: a polled status past its own cadence, a change-of-value one past STATUS_MAX_AGE_H with its equipment quiet); and {reason: rows} for each point's unknown rows"
    key = _status_key(flt, air)
    if key:
        val, w = _input(key, "equipRef")
    else:
        val, w = _empty(), _empty().astype(object)
    unknown = val.isna()
    stale = unknown & w.notna() & w.ne("") & w.ne("no reading")
    why = {"no run status": unknown & ~stale}
    for r in _reasons(w, stale):
        why["run status stale: " + r] = stale & w.eq(r)
    return val, why
def running(flt, air=False):
    "true where the run status matching `flt` (a filter or several in order; the equip's own, or with air=True its air handler's (airRef, else ahuRef), its own only where it has no air handler or is one itself) reads on. Unknown (no such point, or its reading not valid then: baler.single.validity) is false, and the point is noted as not judged there"
    v, why = _status(flt, air)
    for r, m in why.items():
        _note(m, r)
    return v.astype(float).eq(1)
def occupied():
    "the same equip's occupancy sensor, true where occupied; where it has none (or no reading), its air handler running (its own supply fan status, else its airRef's); where neither is known, false: not judged. False on the site calendar's closed days and holidays"
    # fails closed (rule-engine audit): "no sensor" used to read as occupied, so a zone rule judged every night's
    # setback on a site with no occupancy points. A fan status whose reading is no longer valid is unknown (G7)
    # the occupancy sensor and the fan stand in for one another: one unknown while the other is known is judged
    o = _sib("occupied and sensor", note=False)
    fan, _ = _status(FAN_STATUS, air=True)  # its own supply fan (an AHU, an RTU), else its airRef's (or ahuRef's)
    out = o.astype(float).eq(1).where(o.notna(), fan.astype(float).eq(1))
    _note(o.isna() & fan.isna(), "occupancy unknown: no occupancy sensor and no fan status")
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
    return {i: _working_unit(i) for i in points["id"]} if len(points) and "unit" in points else {}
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
        got = _cy.hunting_series(s, deadband, units.get(c))
        if got.get("verdict") == "too_coarse":
            _COARSE[str(c)] = got.get("reason") or "trend too coarse to judge"
        for e in got["episodes"]:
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
        got = _cy.cycling_series(s, min_on, min_off, per_hour, analog=analog or None)
        if got.get("verdict") == "too_coarse":
            _COARSE[str(c)] = got.get("reason") or "trend too coarse to judge"
        for e in got["episodes"]:
            _mark(out, c, e["start"], e["end"], _cy.words_cycling(e))
    return out
def local_hour():
    "each row's hour of the day, in each point's own time zone (its tz tag, else its site's frame zone)"
    # his_read gives one frame in one zone (the first point's): a rule over sites in several zones read every
    # other site's hours in that zone (a Berlin meter's 8 am was 2 am in New York, a "night" load)
    import openhay as _oh
    out = pd.DataFrame(np.repeat(his.index.hour.values[:, None], len(his.columns), axis=1), index=his.index,
                       columns=his.columns)
    if not len(his.index) or not len(points) or "tz" not in points:
        return out
    bad = []
    for p, z in zip(points["id"], points["tz"]):
        if p in out and isinstance(z, str) and z:
            # the zone object itself (review L11: UTC has no .key, so a UTC point fell back to the first point's
            # zone); a zone name nobody knows is not judged for that point, not a failed run
            try:
                out[p] = his.index.tz_convert(_oh.haystack_tz(z)).hour.values
            except Exception:  # noqa: BLE001
                bad.append(p)
    if bad:
        out = out.astype(float)
        out[bad] = np.nan
        _note(pd.DataFrame(True, index=his.index, columns=bad), "unknown time zone")
    return out
def upstream(flt):
    "the point matching `flt` on the equip that supplies this point's equip with air (its airRef, else its ahuRef: a VAV's AHU), lined up with his (NaN where there's none)"
    s = _read(flt)
    if not len(s) or "equipRef" not in s:
        return _empty()
    first = {}
    for i, e in zip(s["id"], s["equipRef"]):
        first.setdefault(e, i)
    key = {v: first[a] for v, a in _air_of().items() if a in first}
    out, why = _input(key, "equipRef")
    _note_input(out, why, "an upstream input gone quiet (" + _words(flt) + "): ")
    return out
_VENT_FUNCTIONS = ("hospital", "laboratory", "surgical")
def ventilation_required():
    "true for points whose equip (or site) is marked criticalVentilation, or whose site's primaryFunction is a hospital, laboratory or surgical centre: airflow there is set by code (minimum air changes, pressurisation), so running it is not waste"
    out = pd.DataFrame(False, index=his.index, columns=his.columns)
    if not len(points) or not len(his.columns):
        return out
    marked = set(_read("criticalVentilation")["id"]) if len(_read("criticalVentilation")) else set()
    sites = _read("site and primaryFunction")
    for i, f in (zip(sites["id"], sites["primaryFunction"]) if len(sites) and "primaryFunction" in sites else []):
        if any(w in "".join(ch for ch in str(f).lower() if ch.isalnum()) for w in _VENT_FUNCTIONS):
            marked.add(i)
    for col in ("equipRef", "siteRef"):
        if col in points:
            for p, o in zip(points["id"], points[col]):
                if o in marked and p in out:
                    out[p] = True
    return out
"""

def _validity_text() -> str:
    from baler.single import validity

    return validity.allowance_range()


# silent()'s doc states validity's rule from its constants (round 7, L3: no number written twice)
FRAME_HELPERS = FRAME_HELPERS.replace("@@VALIDITY@@", _validity_text())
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
EACH = globals().get("EACH")  # a rule judged a point at a time (rule_packs.each): the most points to a frame
CELLS = globals().get("CELLS") or 1_000_000
_AT_STEPS = False  # this frame's rule judges at every step itself (silent): a rule judged a point at a time, too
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
    _PEND.clear()
    _ALT.clear()
    _INPUTS.clear()
    _TGT_WHY.clear()
    raw = _input(_ids, as_stored=True)
    # the target is read as every input is (_input): its value at a row is its latest reading where that reading is
    # valid then (baler.single.validity: a polled point for its own measured cadence, a change-of-value point while
    # it or its equipment reports), else unknown: not judged, said so
    tz = raw.index.tz if isinstance(raw.index, pd.DatetimeIndex) and raw.index.tz is not None else "UTC"
    rows = raw.index if isinstance(raw.index, pd.DatetimeIndex) else pd.DatetimeIndex([], tz=tz)
    if _ids:
        # a row at the span's end: a point that went quiet after its last reading is seen as quiet there (not
        # judged) rather than judged, silently, on that last reading's row
        rows = rows.union(pd.DatetimeIndex([pd.Timestamp(B)]).tz_convert(tz))
        if any(c in _COV for c in _ids) or (EACH and MODE != "live"):
            # a steady change-of-value point has no rows of its own: judge it every step, as silent() does. A rule
            # judged a point at a time, replayed, has a row at every step too: where its point's reading is valid
            # at a moment is known at that moment, not at a row of some other point (_asof)
            step = pd.Timedelta(seconds=int(globals().get("STEP_S") or 900))  # every step, as silent() does
            rows = rows.union(pd.date_range(pd.Timestamp(A).ceil(step), B, freq=step).tz_convert(tz))
    his, _why_t = _input(_ids, rows=rows, stored=raw if len(raw.columns) else None)
    nounit = [c for c in his.columns if c in _NO_UNIT and globals().get("RULE_UNITS")]
    if len(his.index) and len(his.columns):
        gone = his.isna()
        never = [c for c in his.columns if not his[c].notna().any() and c not in nounit
                 and not _why_t[c].ne("no reading").any()]
        if never:
            _note(gone[never], "no readings")
        by = {}
        for c in his.columns[gone.values.any(axis=0)]:
            if c not in never and c not in nounit:
                for r in pd.unique(_why_t[c][gone[c]].values):
                    # one that is trended on change of value but untagged would read as gone quiet: the reason says
                    # how to fix it (review round 2, item 7)
                    why = r + ("" if (c in _COV or r == "no reading") else COV_HINT)
                    by.setdefault(why, []).append((c, gone[c] & _why_t[c].eq(r)))
        for why, cm in by.items():
            _note(pd.DataFrame({c: m.values for c, m in cm}, index=his.index), why)
            _TGT_WHY.add(why)
    elif len(his.columns) or _ids:  # nothing to judge any of its points at: none of them judged
        for c in (his.columns if len(his.columns) else _ids):
            _UNJUDGED[str(c)] = {"reasons": ["no readings"], "unknown": 1, "rows": 1, "now": True,
                                 "now_reasons": ["no readings"]}
    if nounit:  # its own value read as unknown (_to_working): not judged, said so
        _note(pd.DataFrame(True, index=his.index, columns=nounit), "unit unknown")
    exec(_head, globals())
    r = eval(_last, globals()) if _last is not None else globals().get("result")
    if isinstance(r, pd.Series):
        r = r.to_frame()
    _hsg = set(globals().get("HS_EQUIPS") or ())
    if _hsg and isinstance(r, pd.DataFrame) and len(points):
        # an energy-saving rule on equipment serving a clinical, lab or collection space, or on a point of no unit
        # whose site or space is one (or whose site can't be found): no finding, said so (health_safety.protected
        # and covers: the point, its unit, its site or its space; health and safety takes precedence)
        _hr = lambda t: [str(v).lstrip("@") if isinstance(v, str) and v else None for v in points[t]] \
            if t in points else [None] * len(points)
        _hc = [p for p, *refs in zip(points["id"], _hr("id"), _hr("equipRef"), _hr("siteRef"), _hr("spaceRef"))
               if p in r.columns and any(x in _hsg for x in refs if x)]
        if _hc:
            r = r.copy()
            r[_hc] = False
            _note(pd.DataFrame(True, index=his.index, columns=[c for c in _hc if c in his.columns]), HS_REASON)
    _fold(a, b, MODE == "live")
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
_step = pd.Timedelta(seconds=STEP_S)
# only an expression on stored values is judged at a last reading: `raw` as a name in the code, not the word in a
# comment or a string, nor an attribute (x.raw)
_ON_RAW = any(isinstance(n, ast.Name) and n.id == "raw" for n in ast.walk(ast.parse(CODE)))
_CHANGED = "an input changed since its last reading"  # a rule on `raw`: no moment its inputs all read as now
_RAW_NJ = {}
def _same(x, t):  # an input reads now as it did at row t (unknown now, or changed: not the same)
    a, b = x.get(t), x.iloc[-1] if len(x) else None
    return (a is not None and b is not None and not pd.isna(b) and not pd.isna(a) and a == b)
def _live_judge_time(p, r, m, now_nj):
    # THE ENGINE'S LIVE-JUDGING RULE (todo/rule-engine-audit.md), the one place the rules loop's live verdict
    # is taken. A point is judged at the latest moment T at which its target and every input and gate it reads
    # are valid (baler.single.validity, through _input: each by its own measured cadence, a change-of-value
    # point while its equipment reports), with each input's value then its latest reading's. Normally T is now:
    # every value is carried to the end row only where it is valid, and one that isn't is unknown there, the
    # point not judged (noted, never a fault): None. An expression on `raw` (stored values only, no row at now)
    # is judged at its target's last reading instead, and only while every other input reads now what it read
    # then; an input that changed since (a fan gone off) leaves no such moment: not judged (None), said so.
    end = r.index[-1]
    if str(p) in now_nj:
        return None
    if not _ON_RAW or bool(m.at[end, p]) or p not in raw.columns:
        return end
    t = raw[p].last_valid_index()
    if t is None or t not in m.index or t >= end:
        return end
    if pd.notna(his[p].iloc[-1]) and all(_same(x, t) for x in _INPUTS.get(p, ())):
        return t
    _RAW_NJ[str(p)] = {"reason": _CHANGED, "share": None, "now": True}
    return None
def _live():
    r = _compute(_end, _end)
    # a rule with no point to judge has no time index (a frame of nothing): nothing to cut, no error
    r = r[r.index <= _end] if isinstance(r.index, pd.DatetimeIndex) else r.iloc[:0]
    out = {}
    if len(r.index):
        m = _mask(r)
        _now_nj = {k for k, x in _not_judged().items() if x.get("now")}
        for p in r.columns:
            T = _live_judge_time(p, r, m, _now_nj)
            if T is not None and bool(m.at[T, p]):
                v = r.at[T, p]
                out[str(p)] = v if isinstance(v, str) else True
    return out
_dens = sorted((float(k), float(v)) for k, v in (globals().get("DENSITY") or {}).items())  # [(chunk start s, samples/s)]
_rates = globals().get("RATES") or {}  # a rule judged a point at a time: {point id: its own samples a second}
def _rate(p):
    return float(_rates.get(str(p).lstrip("@"), 0.0))
def _pieces(a, b):
    # a month at a time; a month with more samples than fit in memory (1-minute or change-of-value
    # trends on many points) in equal parts, none shorter than a day. A rule judged a point at a time: its
    # chunk's cells (its points by its rows: each point's own samples and the steps), within CELLS
    days = int((b - a) / pd.Timedelta(days=1))
    if EACH:
        cells = len(_ids) * (sum(_rate(p) for p in _ids) + 1.0 / STEP_S) * (b - a).total_seconds()
        parts = int(math.ceil(cells / max(1.0, float(CELLS))))
    else:
        n = 0.0
        for k, rate in _dens:
            lo, hi = max(k, a.timestamp()), min(k + 7 * 86400, b.timestamp())
            n += max(0.0, hi - lo) * rate
        parts = int(math.ceil(n / BUDGET))
    parts = max(1, min(parts, days))
    cuts = [a] + [(a + (b - a) * i / parts).ceil(_step) for i in range(1, parts)] + [b]
    for x, y in zip(cuts, cuts[1:]):
        yield x, y, _compute(x, y)
def _asof(r, grid):
    # A rule judged a point at a time (#404): a point's answer at each moment of `grid` is the one at its own
    # latest row at or before the moment: a reading of its own, or a moment the rule judges at itself (the frame's
    # end; every step where silence is judged, or for a change-of-value point; and each step before its first
    # reading in this frame, where its value is the one carried in), and only where the point is judged at that
    # moment (its reading still valid: _note, as live; past it the point is not judged, not in fault). No row of
    # another point has a say: a point's periods are the ones it has alone, whatever else is in its frame (a sensor
    # reporting each 31 minutes had 12 readings in 6 h at its own rows and 11 at some of its neighbours', and
    # flapped). Returns (in fault [moment, point], the row each answer is from).
    if not r.index.is_monotonic_increasing:
        r = r.sort_index()
    mk, sec, gs = _mask(r).values, _secs(r.index), _secs(grid)
    own = raw.notna().reindex(index=r.index, columns=r.columns, fill_value=False).values if len(raw.columns) else \
        np.zeros(mk.shape, bool)
    made = np.asarray(r.index == pd.Timestamp(B))
    steps = np.asarray(r.index.isin(grid))
    hpos = his.index.get_indexer(grid)
    arr = np.zeros((len(gs), len(r.columns)), bool)
    row = np.zeros((len(gs), len(r.columns)), np.int64)
    first = np.where(own.any(axis=0), own.argmax(axis=0), len(r.index))
    for j, p in enumerate(r.columns):
        before = steps & (np.arange(len(r.index)) < first[j])
        rows = np.nonzero(own[:, j] | made | before | (steps if (_AT_STEPS or p in _COV) else False))[0]
        if not len(rows):
            continue
        pos = np.searchsorted(sec[rows], gs, side="right") - 1
        at = rows[np.maximum(pos, 0)]
        ok = (pos >= 0) & mk[at, j]
        unk = _LASTUNK.get(str(p))
        if unk is not None:
            ok &= ~np.where(hpos >= 0, unk[np.maximum(hpos, 0)], False)
        arr[:, j] = ok
        row[:, j] = at
    return r, arr, row
def _replay():
    _iv, _m = [], _start
    _todo = []
    while _m < _end:
        _m2 = min(_end, (_m.tz_convert("UTC").tz_localize(None).to_period("M") + 1).to_timestamp().tz_localize("UTC"))
        _todo.append((_m, _m2))
        _m = _m2
    for _a0, _b0 in _todo:
      for _m, _m2, r in _pieces(_a0, _b0):
        if len(r.index) and len(r.columns) and _m.ceil(_step) < _m2:
            grid = pd.date_range(_m.ceil(_step), _m2, freq=_step, inclusive="left")
            if EACH:
                r, arr, row = _asof(r, grid)
                cols = r.columns
                def _msg(s0, j):
                    return r.iat[row[s0, j], j]
            else:
                mk = _mask(r)
                g = mk.reindex(mk.index.union(grid)).ffill()
                # carry a state forward no longer than the lookback: past it the point has no data, not a fault
                age = pd.Series(mk.index, index=mk.index).reindex(g.index).ffill()
                fresh = (g.index.to_series() - age).le(LOOK).values
                g = g.loc[grid]
                fresh = pd.Series(fresh, index=mk.index.union(grid)).loc[grid].values
                arr = g.fillna(False).astype(bool).values & fresh[:, None]
                msgs = r.reindex(r.index.union(grid)).ffill().loc[grid]
                cols = g.columns
                def _msg(s0, j):
                    return msgs.iloc[s0, j]
            secs = _secs(grid)
            endsec = _m2.timestamp()
            for j, p in enumerate(cols):
                col = arr[:, j]
                if not col.any():
                    continue
                d = np.diff(np.concatenate(([False], col, [False])).astype(int))
                for s0, s1 in zip(np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]):
                    v = _msg(s0, j)
                    _iv.append([str(p), float(secs[s0]), float(secs[s1]) if s1 < len(secs) else endsec,
                                v if isinstance(v, str) else None])
    return _iv
# A rule judged a point at a time (EACH: rule_packs.each) runs in chunks of its points, so a frame (time by point, a
# cell for every stamp of any of its points) stays the same size however many points the rule has: #404, where 600
# points each reporting at its site's own second made frames of 600 columns by every site's stamps, and no pass
# finished. A chunk is sized on its points' own samples (RATES), the busy ones together: EACH points at most, and
# as many as keep a day (live: the lookback and an hour) within CELLS; _pieces cuts its time to the same budget. The
# sizes are only a guess at memory: a chunk that runs out of it anyway is halved and judged again, down to one
# point, and only a point that can't be judged on its own is given back as failed ([[point ids], error]), the
# others' answers standing. None of it has a say in the answers (_asof).
_all, _all_ids, _chunks, _got, _failed, _frames = points, list(_ids), [list(_ids)], [], [], [0]
if EACH and _ids:
    _span = (LOOK + PAD).total_seconds() + (0 if MODE == "live" else 86400)
    _chunks, _c, _sum = [], [], 0.0
    for _p in sorted(_ids, key=_rate):
        if _c and (len(_c) >= int(EACH) or (len(_c) + 1) * (_sum + _rate(_p) + 1.0 / STEP_S) * _span > CELLS):
            _chunks.append(_c)
            _c, _sum = [], 0.0
        _c.append(_p)
        _sum += _rate(_p)
    _chunks.append(_c)
def _judge_chunk(c):
    global points, _ids, raw, his, _AT_STEPS
    if EACH:
        points, _ids = _all[_all["id"].isin(c)], list(c)
    _AT_STEPS = False
    err = None
    try:
        _got.append(_live() if MODE == "live" else _replay())
        _frames[0] += 1
    except Exception as e:
        if not EACH:
            raise
        err = (isinstance(e, MemoryError), f"{type(e).__name__}: {e}")
    if err is None:
        return
    raw = his = None  # (out of the except block: its traceback held the frame that did not fit)
    for p in c:  # what this chunk noted of its points before it failed says nothing
        _UNJUDGED.pop(str(p), None)
        _COARSE.pop(p, None)
        _RAW_NJ.pop(str(p), None)
    if err[0] and len(c) > 1:
        _judge_chunk(c[:len(c) // 2])
        _judge_chunk(c[len(c) // 2:])
    else:  # these points are not judged, and said so by id: the others' answers stand
        _failed.append([[str(p) for p in c], err[1]])
for _c in _chunks:
    _judge_chunk(_c)
_bad = {p for ids, _e in _failed for p in ids}
_ok_ids = [x for x in _all_ids if str(x) not in _bad]
# a point that failed is still one of the rule's points ("ids"): its last word is "not judged" and why, never read
# as judged with no fault (review r2 H2: left out of "ids", it left rule_judgement, and its equipment read clean)
_NJ_FAILED = {p: {"reason": f"could not be judged: {e}", "share": 1.0, "now": True} for ids, e in _failed for p in ids}
if MODE == "live":
    result = {"matches": {k: v for g in _got for k, v in g.items()}, "checked": len(_ok_ids),
              "seconds": round(_time.perf_counter() - _t0, 3), "failed": _failed, "frames": _frames[0],
              "too_coarse": dict(_COARSE), "not_judged_points": {**_not_judged(), **_RAW_NJ, **_NJ_FAILED}, "ids": [str(x) for x in _all_ids],
              "reads": sorted(_READS), "vsets": sorted(_VUSED)}
else:
    # join a fault that runs across a month boundary
    _iv = sorted((x for g in _got for x in g), key=lambda x: (x[0], x[1]))
    merged = []
    for x in _iv:
        if merged and merged[-1][0] == x[0] and x[1] <= merged[-1][2]:
            merged[-1][2] = max(merged[-1][2], x[2])
        else:
            merged.append(x)
    result = {"intervals": merged, "still_matching": sorted({x[0] for x in merged if x[2] >= _end.timestamp()}),
     "steps": int((_end - _start) / _step), "points": len(_ok_ids), "errors": 0, "first_error": None, "not_judged": [],
     "failed": _failed, "frames": _frames[0],
     "too_coarse": dict(_COARSE), "not_judged_points": {**_not_judged(), **_NJ_FAILED}, "ids": [str(x) for x in _all_ids],
     "reads": sorted(_READS), "vsets": sorted(_VUSED), "seconds": round(_time.perf_counter() - _t0, 2)}
"""


REPLAY_BUDGET = int(os.environ.get("BALER_REPLAY_SAMPLES", "400000"))  # samples a replay holds at once
EACH_POINTS = 64        # a rule judged a point at a time (rule_packs.each): the most points to a frame
EACH_CELLS = 1_000_000  # and about the cells (time by point) a frame of them holds, wherever their stamps fall


def _uris(app, flt: str) -> list[str]:
    from baler import haystack_api as ha

    try:
        return [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(flt, 100000)]
    except Exception:  # noqa: BLE001 - the replay itself reports a bad filter
        return []


def point_rates(app, uris: list[str], start: float, end: float) -> dict[str, float]:
    """{point uri: samples a second}, each point's own: its busiest week of [start, end) and the week before, from
    the chunk index (no decoding), or the rate of its samples not yet folded into it if that is more. What a rule
    judged a point at a time is sized on: its frames in the worker (_FRAME) and its worker calls
    (calc_periods._calls).
    ponytail: a week's average; a point that sends a week's worth in an hour is sized too small, and a frame that
    then runs out of memory is halved and judged again (_FRAME), so the cost is time, not an answer."""
    out: dict[str, float] = {}
    week = 7 * 86400
    with app.pool.connection() as conn:
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            for u, n in conn.execute(f"SELECT p.uri, MAX(c.n) FROM chunks c JOIN points p ON p.id = c.p WHERE p.uri IN "
                                     f"({','.join('?' * len(part))}) AND c.c0 < ? AND c.c0 + ? > ? GROUP BY p.uri",
                                     [*part, end * 1000, 2 * week * 1000, start * 1000]):
                out[u] = n / week
            for u, n, ms in conn.execute(f"SELECT p.uri, COUNT(*), MAX(h.ts) - MIN(h.ts) FROM hot h JOIN points p "
                                         f"ON p.id = h.p WHERE p.uri IN ({','.join('?' * len(part))}) GROUP BY p.uri",
                                         part):
                out[u] = max(out.get(u, 0.0), (n - 1) * 1000 / ms if ms else n / week)
    return out


def _each_vars(app, rule: dict, start: float, end: float, only: list[str] | None) -> dict:
    """A frame's EACH, CELLS and RATES: a rule judged a point at a time (rule_packs.each) is judged in chunks of
    its points, sized on each point's own samples; any other rule, all its points in one frame (EACH None)."""
    from baler import haystack_api as ha
    from baler.single import rule_packs

    if not rule_packs.each(rule):
        return {"EACH": None}
    uris = _uris(app, rule["filter"]) if only is None else [ha.ref_to_uri(i) for i in only]
    return {"EACH": EACH_POINTS, "CELLS": EACH_CELLS,
            "RATES": {ha.uri_to_ref(u): v for u, v in point_rates(app, uris, start, end).items()}}


def _density(app, flt: str, start: float, end: float) -> dict:
    """{week start s: samples per second} over the rule's points, from the chunk index (no decoding),
    so a replay can size its pieces to fit the console's memory."""
    uris = _uris(app, flt)
    if not uris:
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


def _working_units(rule: dict) -> dict | None:
    """The units a frame rule's values are converted to as they are read ({dimension: unit}): a pack rule's own
    (its limits are written in them), None for any other rule, whose values are judged as stored."""
    from baler.single import rule_packs

    return rule_packs.working_units(rule)


def _hs_gate(app, rule: dict) -> tuple[list[str], str]:
    """What `rule` must not judge (health_safety.protected: the equips that serve a clinical, lab or collection space,
    the sites and spaces marked as one, and points whose site can't be found), and the not-judged reason
    it gives there: an energy-saving rule (health_safety.REASON), or one whose health and safety check is undecided
    (health_safety.undecided_text); any other rule: none. Reads the stored decision only (health_safety.decision):
    no candidate code runs here (round 7 review, H-D)."""
    from baler.single import faults

    why = _hs.withheld(app, rule)
    if why is None:
        return [], _hs.REASON
    return sorted(faults._protected(app)), why  # units, marked sites and spaces, points with no site found


def _hs_equips(app, rule: dict) -> list[str]:
    return _hs_gate(app, rule)[0]


def _hs_vars(app, rule: dict) -> dict:
    """A frame's HS_EQUIPS and HS_REASON (_hs_gate)."""
    equips, why = _hs_gate(app, rule)
    return {"HS_EQUIPS": equips, "HS_REASON": why}


def _hs_window(app, rule: dict, res: dict, key: str) -> dict:
    """A window-form rule's result with no finding on equipment serving a clinical, lab or collection space where
    the rule gives energy-saving advice (a starter template, health_safety.ENERGY_SAVING_TEMPLATES): said not judged
    for energy, as the frame does (round-3 review). `key`: "matches" (live) or "intervals" (replay)."""
    import openhay as oh

    serving, why = _hs_gate(app, rule)
    serving = set(serving)
    if not serving or not res.get("ok"):
        return res
    pids = list(res.get("matches") or {}) if key == "matches" else list({x[0] for x in res.get("intervals") or []})
    recs = app.backend.read_ids([oh.Ref(str(p).lstrip("@")) for p in pids]) if pids else []
    hit = {str(p) for p, r in zip(pids, recs)
           if r and _hs.covers(serving, r.get("id"), r.get("equipRef"), r.get("siteRef"), r.get("spaceRef"))}
    if not hit:
        return res
    res = dict(res)
    if key == "matches":
        res["matches"] = {k: v for k, v in res["matches"].items() if str(k) not in hit}
        res["not_judged"] = {**(res.get("not_judged") or {}), **{p: {"reason": why, "share": 1.0, "now": True}
                                                               for p in hit}}
    else:
        res["intervals"] = [x for x in res["intervals"] if str(x[0]) not in hit]
        res["not_judged_points"] = {**(res.get("not_judged_points") or {}),
                                    **{p: {"reason": why, "share": 1.0, "now": True} for p in hit}}
    return res


def validity_setting(app) -> dict:
    """The site's `validity` setting as a frame reads it (VALIDITY): floor_minutes, factor, and where it came from."""
    from baler.single import site_settings

    v = site_settings.get(app, "validity")
    return {"floor_minutes": float(v["floor_minutes"]), "factor": float(v["factor"]),
            "source": ("site setting" if site_settings.is_set(app, "validity") else "site default")
            + "; change it in Settings"}


def _frame_run(app, rule: dict, mode: str, start: float, end: float, step_s: int = 900, wall_s: float = 3600,
               only: list[str] | None = None, params: dict | None = None, partial: bool = False) -> dict:
    """The frame rule in one worker call. A rule judged a point at a time (rule_packs.each) runs in frames of some
    of its points (_FRAME); a point that can't be judged (a frame that raised; one out of memory is halved down to
    it) is in "failed" ([[point ids], error]) and the rest are judged. Only a caller that says `partial` gets such
    an answer: for any other, a point not judged fails the whole call, so points never judged can't pass for
    points with no fault."""
    from baler.single import history

    each = _each_vars(app, rule, start, end, only)
    dens = _density(app, rule["filter"], start, end) if mode == "replay" and not each["EACH"] else {}
    with history.own(f"rule {rule.get('id')}"):  # what the rule's code writes is the rule's
        res = app.console.run(_FRAME, None, fmt="full", wall_s=wall_s, cpu_s=int(wall_s), variables={
            "_CALENDAR": _calendar(app), "ONLY": only, "PARAMS": params or {}, **each,
            "DENSITY": {str(k): v for k, v in dens.items()}, "BUDGET": REPLAY_BUDGET,
            "FILTER": rule["filter"], "CODE": rule["code"], "MODE": mode, "STEP_S": int(step_s),
            "RULE_UNITS": _working_units(rule), **_hs_vars(app, rule),
            "LOOKBACK": int(rule.get("lookback_min") or 60), "VALIDITY": validity_setting(app),
            "START": datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "END": datetime.fromtimestamp(end, timezone.utc).isoformat()})
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "traceback": res.get("traceback")}
    v = res.get("value")
    if not isinstance(v, dict):
        return {"ok": False, "error": "the rule returned no result"}
    if v.get("failed") and not partial:
        n = sum(len(ids) for ids, _e in v["failed"])
        return {"ok": False, "error": f"{v['failed'][0][1]} ({n} of its points were not judged)"}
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
                        f"lookback is {lookback_min}: make Lookback (min) at least {m.value:g}")
    return None


def parse_rule(app, req: dict) -> dict:
    """A rule as POST /rules and /rules/history-test read it; ValueError says what is wrong.
    A rule saved before keeps its form and lookback when the request leaves them out, so an
    edit can't quietly turn a whole-period rule into an hourly one."""
    if not all(isinstance(req.get(k, ""), str) for k in ("name", "filter", "code")):
        raise ValueError("a rule's Name, Filter and Code are text")
    name, flt, code = str(req.get("name", "")).strip(), str(req.get("filter", "")).strip(), str(req.get("code", ""))
    sev = req.get("severity", "warning")
    if not name or not flt or not code.strip() or sev not in SEVERITIES:
        raise ValueError(f"a rule needs a Name, a Filter, Code and a Severity ({', '.join(SEVERITIES)})")
    try:
        compile(code, "<rule>", "exec")
    except SyntaxError as exc:
        raise ValueError(f"Code: SyntaxError: {exc.msg} (line {exc.lineno})") from None
    cost = req.get("cost_per_hour")
    if cost in ("", None):
        cost = None
    elif not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost < 0:
        raise ValueError("Cost per hour is a number, 0 or more (blank for none)")
    old = next((r for r in rules(app) if str(r["id"]) == str(req.get("id"))), {}) if req.get("id") else {}
    form = req.get("form") or old.get("form") or "window"
    look = req.get("lookback_min") or old.get("lookback_min") or 60
    if form not in ("window", "frame") or not isinstance(look, int) or not 1 <= look <= 60 * 1440:
        raise ValueError("Runs on is a window of recent data or the whole period; Lookback (min) is 1 to 86400 "
                         "(60 days)")
    if form == "frame" and holds_past(code, look):
        raise ValueError(holds_past(code, look))
    return {"name": name, "filter": flt, "code": code, "severity": sev, "cost_per_hour": cost, "form": form,
            "lookback_min": look, "pack_rule": old.get("pack_rule")}


LAST_INSTANT = 253402300799.0  # 9999-12-31 23:59:59 UTC: the last moment a datetime holds


def _number(x, what: str) -> float:
    """A finite number (not true or false); TypeError or ValueError says which field is wrong."""
    if isinstance(x, bool) or not isinstance(x, (int, float, str)):
        raise TypeError(f"{what} is a number")
    v = float(x)
    if not math.isfinite(v):
        raise ValueError(f"{what} is a finite number")
    return v


def _at(x, what: str = "start") -> float:
    """A period's start or end as sent: epoch seconds, or _when's date or ISO datetime; from 1970 to year 9999."""
    v = _when(x) if isinstance(x, str) else _number(x, what)
    if not 0 <= v <= LAST_INSTANT:
        raise ValueError(f"{what} is between 1970 and the year 9999")
    return v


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
def _memo_samples_before(pts, t, n):
    key = ("sb", tuple(pts), str(t), int(n))
    if key not in _memo:
        _memo[key] = _base["samples_before"](pts, t, n)
    return dict(_memo[key])
_shared = {"read_all": _memo_read_all, "his_read": _memo_his_read, "value_before": _memo_value_before,
           "samples_before": _memo_samples_before}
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
    vs = validity_setting(app)
    js = []
    for rule, start, end, step, *rest in jobs:
        js.append({"PARAMS": rest[0] if rest else {}, "ONLY": None, "FILTER": rule["filter"],
                   "RULE_UNITS": _working_units(rule), **_hs_vars(app, rule),
                   "CODE": rule["code"], "MODE": "replay", "STEP_S": int(min(step, 900)),
                   "LOOKBACK": int(rule.get("lookback_min") or 60), "BUDGET": REPLAY_BUDGET, "VALIDITY": vs,
                   "DENSITY": {str(k): v for k, v in _density(app, rule["filter"], start, end).items()},
                   **_each_vars(app, rule, start, end, None),
                   "START": datetime.fromtimestamp(start, timezone.utc).isoformat(),
                   "END": datetime.fromtimestamp(end, timezone.utc).isoformat()})
    from baler.single import history

    with history.own("rule " + ", ".join(str(j[0].get("id")) for j in jobs)):  # the rules' writes are theirs
        res = app.console.run(_FRAME_MANY, None, fmt="full", wall_s=wall_s, cpu_s=int(wall_s),
                              variables={"JOBS": js, "FRAME_SRC": _FRAME, "_CALENDAR": cal})
    v = res.get("value") if res.get("ok") else None
    if not isinstance(v, list) or len(v) != len(jobs):
        err = res.get("error") or "the rules returned no result"
        return [{"ok": False, "error": err} for _ in jobs]
    # a rule judged a point at a time with points it could not judge: not an answer here (no part answers in a
    # batch); the calc is judged alone, where it takes one (calc_periods.run)
    return [{"ok": False, "error": f"{x['failed'][0][1]} ({sum(len(i) for i, _e in x['failed'])} of its points were "
                                   "not judged)"} if x.get("ok") and x.get("failed") else x for x in v]


def replay(app, rule: dict, start: float, end: float, step_s: int = 3600, window_s: int = 3600,
           wall_s: float = 3600, only: list[str] | None = None, params: dict | None = None,
           partial: bool = False) -> dict:
    """Run `rule` over stored history from `start` to `end` (epoch seconds),
    every `step_s`: {"ok", "intervals": [[point id, start, end, message]], ...}. A frame rule's `only` (point
    uris) judges just those of its points, and `params` are names its code can use. `partial`: take an answer
    with some points not judged ("failed": [[point ids], error], _frame_run) instead of a failure."""
    try:
        compile(rule["code"], "<rule>", "exec")
    except SyntaxError as exc:
        return {"ok": False, "error": f"SyntaxError: {exc}"}
    if rule.get("form") == "frame":
        from baler import haystack_api as ha

        return _frame_run(app, rule, "replay", start, end, step_s=min(step_s, 900), wall_s=wall_s,
                          only=None if only is None else [ha.uri_to_ref(u) for u in only], params=params,
                          partial=partial)
    from baler.single import history

    with history.own(f"rule {rule.get('id')}"):  # what the rule's code writes is the rule's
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
    return _hs_window(app, rule, {"ok": True, **v}, "intervals")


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

        mine = {ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(f"siteRef=={_hq.ref(site)}", None)}
        uris = [u for u in uris if u in mine]
    with app.pool.connection() as conn, conn.transaction():
        ids = conn.point_ids(uris)
        conn.executemany("INSERT INTO dirty_log (p, from_ms, to_ms) VALUES (?, ?, ?)",
                         [(p, int(start * 1000), int(end * 1000)) for p in ids.values()])
    return {"ok": True, "stored": 0, "replaced": 0, "calc": c["id"], "marked": len(ids), "steps": 0,
            "points": len(ids), "errors": 0, "first_error": None, "seconds": 0, "still_matching": 0,
            "says": f"judged again by calc {c['id']} on its next pass"}


REPLAY_END = "replay end: still on where its replay stopped (not a clear)"  # cleared_why (backfill)
# opened_why (backfill, #475): on at its replay's first step, so it began then or before: "found", never "since"
REPLAY_START = _fd.REPLAY_START
REPLAY_PAST = "replay end: still on where a replay asked to stop in the past stopped (not a clear; no later fault " \
              "joined to it)"  # cleared_why (backfill)


def _replays_done(conn, rule_ids, end: float, done: float, site: str | None = None,
                  started: float | None = None, start: float | None = None) -> None:
    """When the replay up to the present (`end`) of each rule finished, and how long it took from `started` (#396:
    findings._reach), over one site (a site's catch-up: its own finish) or every one. A switch-on that runs
    several (a rule pack's, a site's catch-up) says so again once all are done: the live loop looks after that.
    Without `started` the time it took is not known, and a period on at `end` reaches no further than its end.
    `start`: where in history it began judging (#622: a fault found before it was not judged again by it); None
    where not known (a switch-on's), read as all of it, as before it was kept."""
    from baler import haystack_api as ha

    s = ha.ref_to_uri(site) if site else ""
    took = 0.0 if started is None else max(0.0, done - started)  # not known: it reaches nothing past its end
    conn.executemany("INSERT INTO replay_runs (rule_id, site, end, done, took, start) VALUES (?, ?, ?, ?, ?, ?) ON "
                     "CONFLICT (rule_id, site, end) DO UPDATE SET done = max(done, excluded.done), took = max(coalesce("
                     "took, 0), excluded.took), start = CASE WHEN start IS NULL OR excluded.start IS NULL THEN NULL "
                     "ELSE min(start, excluded.start) END", [(r, s, end, done, took, start) for r in rule_ids])


def replays_done(app, rule_ids, end: float, site: str | None = None) -> None:
    """A switch-on that fixed `end` (the present) when it began, and replayed its rules up to it, is done."""
    with app.pool.connection() as conn, conn.transaction():
        _replays_done(conn, list(rule_ids), end, time.time(), site, end)


def backfill(app, rule: dict, start: float, end: float, step_s: int = 3600, site: str | None = None,
             present: bool | None = None, judge: bool = False) -> dict:
    """Replay `rule` and store its intervals as alarms marked backfilled:
    they show in fault history and its cost, never in the alarm list, and
    are never notified. Replaces the rule's earlier backfill in the period.
    With `site` (a site's id), only that site's records: replayed and replaced.
    present: whether its end is the present (a switch-on that fixed its end when it began says so; else: an end
    within a minute of when this began). Only then is a period on at the end the live fault's beginning (#396)."""
    from baler import haystack_api as ha

    began = time.time()
    if present is None:
        present = end >= began - 60

    if rule.get("calc_id"):  # moved to a periods calc: its engine judges the span again, as a late write
        return _backfill_calc(app, rule, start, end, site)
    members = None
    if site:
        rule = {**rule, "filter": f"({rule['filter']}) and siteRef=={_hq.ref(site)}"}
        members = [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(f"siteRef=={_hq.ref(site)}", None)]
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
        # one still on where the replay stopped: its end is the replay's, not a clear. A replay up to the present:
        # findings joins it to the live fault that goes on from it, however long the switch-on took (#396), and
        # this says when it finished. One that stopped in the past joins nothing: it ends there, and says so
        # one on where the replay began: it began then or before (#475: found then, not since then)
        first = min((a for _p, a, _b, _m in res["intervals"]), default=None)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            if first is not None and first < start + step_s:
                conn.execute(f"UPDATE alarms SET opened_why = ?, start_known = 0 WHERE opened_at < ? AND "
                             f"start_known IS NULL AND id IN ({','.join('?' * len(part))})",
                             (REPLAY_START, start + step_s, *part))
            # the rest: began where stored, unless where its point's readings begin; decided now, once
            _fd.decide(app, conn, f"a.id IN ({','.join('?' * len(part))}) OR a.continues IN "
                                  f"({','.join('?' * len(part))})", (*part, *part))
            conn.execute(f"UPDATE alarms SET cleared_why = ? WHERE cleared_at >= ? AND cleared_why IS NULL AND (id IN "
                         f"({','.join('?' * len(part))}) OR continues IN ({','.join('?' * len(part))}))",
                         (REPLAY_END if present else REPLAY_PAST, end - 1, *part, *part))
        if present:
            _replays_done(conn, [rule["id"]], end, time.time(), site, min(began, end), start)
    if site is None and end >= time.time() - 3600:  # it reaches now: what it could not judge is said so
        record_judgement(app, rule, res)
    out = {"ok": True, "stored": n, "replaced": removed, **{k: res[k] for k in (
        "steps", "points", "errors", "first_error", "seconds", "still_matching")}, "not_judged": len(
        [x for x in (res.get("not_judged_points") or {}).values() if x.get("now")])}
    if judge:  # what it judged, by unit, as the rule's test says it (#471); every period found stays stored
        v = rule_verdict.verdict(app, rule, res, start, end)
        out["faults"], out["verdict"] = history_verdict(app, rule, res["intervals"], v, start, end)
    return out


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
        # points whose trend can't show what the rule looks for: not judged, said so (not read as "no fault")
        # and points an input of the rule is unknown for (no run status, a unit missing): not judged, with why
        return {"ok": True, "matches": res["matches"], "checked": res["checked"], "too_coarse": res.get("too_coarse") or {},
                "not_judged": res.get("not_judged_points") or {}, "ids": res.get("ids") or []}
    try:
        code = _rule_code(rule, now)
    except SyntaxError as exc:
        return {"ok": False, "error": f"SyntaxError: {exc}"}
    from baler.single import history

    with history.own(f"rule {rule.get('id')}"):  # what the rule's code writes is the rule's
        res = app.console.run(code, None, wall_s=30)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "traceback": res.get("traceback")}
    value = res.get("value")
    if not isinstance(value, dict) or not isinstance(value.get("matches"), dict):
        return {"ok": False, "error": "the rule must end in a Series or dict keyed by point id"}
    m = value["matches"]
    # what it could not judge (a window rule that fills NOT_JUDGED, as the starter templates do): said, per point
    nj = {k: {"reason": v, "share": None, "now": True} for k, v in (value.get("not_judged") or {}).items()}
    return _hs_window(app, rule, {"ok": True, "matches": {k: v for k, v in m.items() if v}, "checked": len(m),
                                  "not_judged": nj, "ids": value.get("ids") or []}, "matches")


def record_judgement(app, rule: dict, res: dict, now: float | None = None) -> int:
    """Store what a run of `rule` said about each of its points (res: evaluate's, or a replay's that reaches now):
    judged, or not judged and why. A point not judged now (its input unknown at the run's last moment, or its
    trend too coarse) is "not judged: <reason>"; the rest are judged. Returns how many are not judged."""
    from baler import haystack_api as ha

    ids = res.get("ids")
    if ids is None:  # a run that said nothing per point (one that failed): what was recorded stays
        return 0
    now = now or time.time()
    src = res.get("not_judged")
    if not isinstance(src, dict):  # a replay's "not_judged" is its spans that raised; its points are these
        src = res.get("not_judged_points") or {}
    fault = set(res.get("matches") or ()) | set(res.get("still_matching") or ())  # in fault: judged, whatever else
    nj = {p: x for p, x in src.items() if x.get("now") and p not in fault}
    if (rule.get("form") or "window") != "frame":  # #442: a window rule's point whose reading is not valid now
        quiet = window_quiet(app, {p: ha.ref_to_uri(p) for p in ids if p not in fault and p not in nj}, now)
        nj.update({p: {"reason": why, "share": None, "now": True} for p, why in quiet.items()})
    rows = [(rule["id"], ha.ref_to_uri(p), 0 if p in nj else 1, (nj.get(p) or {}).get("reason"),
             (nj.get(p) or {}).get("detail"), (nj.get(p) or {}).get("share"), now) for p in ids]
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("DELETE FROM rule_judgement WHERE rule_id = ?", (rule["id"],))
        conn.executemany("INSERT OR REPLACE INTO rule_judgement (rule_id, point_uri, judged, reason, detail, share, at) "
                         "VALUES (?,?,?,?,?,?,?)", rows)
    return len(nj)


COV_HINT = " (if this point is trended on change of value, tag it hisMode: \"cov\")"  # as the frame's own


QUIET_TTL = 120.0  # seconds a quiet point's last readings are reused while its first and last reading are unchanged
QUIET_MAX = 20000  # the most points whose last readings an app keeps for window_quiet (then it starts again)


def _ends(conn, uris) -> dict[str, tuple[int, int | None, bool]]:
    """{uri: (last_ts ms, first_ts ms, its last reading is not null)} of the points among `uris` with any reading."""
    out = {}
    uris = list(uris)
    for i in range(0, len(uris), 500):
        part = uris[i:i + 500]
        out.update((u, (t, f, bool(ok))) for u, t, f, ok in conn.execute(
            "SELECT uri, last_ts, first_ts, (last_v IS NOT NULL OR last_s IS NOT NULL) FROM points "
            f"WHERE last_ts IS NOT NULL AND uri IN ({','.join('?' * len(part))})", part))
    return out


def window_quiet(app, refs: dict[str, str], now: float) -> dict[str, str]:
    """{point ref: why} of `refs` ({ref: uri}) whose last reading is not valid at `now` (#442), by the engine's one
    definition (baler.single.validity, the site's `validity` setting), as a frame rule reads its target: a window
    rule cannot judge them now. A point with nothing stored is "no readings" (the frame's word, rule_verdict's); a
    reading within the floor is valid whatever its cadence, so only a point quiet past it is read further: its
    last validity.N_GAPS + 1 readings, and a change-of-value one's equipment-mates' when its own has run out.

    What it reads is bounded: a change-of-value point needs only its last reading (points.last_ts, where that is
    not null), and its equipment reports wherever a mate's last reading is within the floor (the polled rule holds
    any reading that young), so in the ordinary case nothing is read from history; each point's readings are read
    at most once a call, and kept on the app (QUIET_TTL, QUIET_MAX) while its first and last reading stay the same,
    so an unchanged quiet point is not read again by every rule every pass."""
    from baler.single import findings as fx
    from baler.single import history, validity

    if not refs:
        return {}
    vs = validity_setting(app)
    floor_s, factor = vs["floor_minutes"] * 60, vs["factor"]
    ms = int(now * 1000) + 1
    with app.pool.connection() as conn:
        ends = _ends(conn, refs.values())
    last = {u: e[0] / 1000 for u, e in ends.items()}
    out = {p: rule_verdict.NO_READINGS for p, u in refs.items() if u not in last}
    quiet = {p: u for p, u in refs.items() if p not in out and now - last[u] > floor_s}
    if not quiet:
        return out
    import openhay as oh

    from baler import haystack_api as ha

    recs = {}
    try:
        recs = {ha.ref_to_uri(r["id"].id): r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(u))
                                                                             for u in quiet.values()]) if r}
    except Exception:
        log.warning("window_quiet: records not readable", exc_info=True)
    cov = {u: _is_cov(recs.get(u)) for u in quiet.values()}
    pm = fx._point_map(app) if any(cov.values()) else {}
    # the equipment of each change-of-value point quiet past its own allowance: it stands while that reports
    eq_of = {u: (pm.get(u) or (None, None))[0] for u in quiet.values()
             if cov[u] and now - last[u] > validity.cov_allowance(floor_s)}
    mates: dict = {}
    if any(e is not None for e in eq_of.values()):
        want = {e for e in eq_of.values() if e is not None}
        for u, (e, _s) in pm.items():
            if e in want:
                mates.setdefault(e, []).append(u)
    with app.pool.connection() as conn:
        ends.update(_ends(conn, {m for ml in mates.values() for m in ml} - set(ends)))
        # an equipment with a mate whose last (not null) reading is within the floor reports: no history read
        fresh = {e for e, ml in mates.items()
                 if any((x := ends.get(m)) and x[2] and 0 <= now - x[0] / 1000 <= floor_s for m in ml)}
        cache = app.__dict__.setdefault("_quiet_reads", {})
        mono = time.monotonic()
        if len(cache) > QUIET_MAX:
            cache.clear()

        seen: dict[str, list] = {}  # this call's: each point read at most once, however many quiet mates it has

        def times(u):
            if u in seen:
                return seen[u]
            end = ends.get(u)
            keep = end is not None and end[0] < ms  # its last N_GAPS + 1 readings: the same at any later `now`
            got = cache.get(u) if keep else None
            if got and got[0] == end[:2] and mono - got[1] < QUIET_TTL:
                seen[u] = got[2]
                return got[2]
            t = seen[u] = [x / 1000 for x, _v in history.samples_before(conn, u, ms, validity.N_GAPS + 1)]
            if keep:
                cache[u] = (end[:2], mono, t)
            return t

        for p, u in quiet.items():
            e = eq_of.get(u)
            own = ends[u]
            # a change-of-value point's verdict is its last reading's age (then its equipment's): that reading is
            # points.last_ts where it is not null
            pt = {"times": [own[0] / 1000] if cov[u] and own[2] else times(u), "cov": cov[u]}
            if e in fresh and pt["times"]:
                continue  # its equipment reports (validity: valid while it does)
            if e is not None and e not in fresh:
                pt["equip_times"] = [t for m in mates.get(e, []) if m != u for t in times(m)]
            ok, why = validity.validity(pt, now, factor=factor, floor_s=floor_s, source=vs["source"])
            if not ok:
                out[p] = why + ("" if (cov[u] or why == "no reading") else COV_HINT)
    return out


def _is_cov(rec) -> bool:
    """A record trended on change of value: hisMode or hisInterpolate "cov", or a cov marker (the frame's _COV)."""
    return bool(rec) and ("cov" in rec or any(str(rec.get(t) or "").lower() == "cov"
                                              for t in ("hisMode", "hisInterpolate")))


def history_verdict(app, rule: dict, intervals: list, v: dict, start: float, end: float) -> tuple[dict, dict]:
    """(fault history, verdict) of a replay's intervals [[point id, a, b, msg]] over [start, end): the faults on the
    units it judged only (rule_verdict.judged_rows), so its counts and hours are of judged units (#471)."""
    from baler import haystack_api as ha
    from baler.single import faults

    rows = rule_verdict.judged_rows(app, v, [(str(rule.get("id")), ha.ref_to_uri(p), a, b, 1)
                                             for p, a, b, _ in intervals])
    got = faults.summarize(app, rows, start, end, {str(rule.get("id")): rule})
    return got, rule_verdict.with_hours(v, got)


# A rule's test over a chosen period (#570): judged newest first, a part at a time, so a test that runs out of time
# keeps what it judged and says so (calc_engine.rule_test's words for the limit)
RULE_TEST_S = float(os.environ.get("BALER_RULE_TEST_S", "3600"))  # a rule's test over history, at most (replay's own)
RULE_TEST_PART_S = 90 * 86400  # the longest part judged in one worker call; 7, 30 and 90 days are one part
CHART_UNITS = 20  # units a test draws a chart for; the rest are listed
CHART_POINTS = 3  # of each unit's points the rule judges, the ones drawn
CHART_SAMPLES = 600  # a drawn point's samples; more are averaged into equal time buckets (findings._bucket)
UNIT_PERIODS = 200  # fault periods listed per unit; the rest are counted
UNITS_LISTED = 200  # units a test lists (in fault first); the rest are counted, so a large estate's answer stays small


def limit_says() -> str:
    return f"stopped: it went over the test's time limit of {RULE_TEST_S:g} s"


def _out_of_time(res: dict) -> bool:
    err = str(res.get("error") or "")
    return not res.get("ok") and (err.startswith("TimeoutError") or "CPU time limit" in err)


def _join(intervals: list, cuts: list) -> list:
    """Each point's intervals [[point id, a, b, msg]] with one that ends at a part's edge (a cut) and the next that
    begins at that same edge (on at the newer part's first step) joined into one: as one run over both parts would
    find it. A fault off for a step at the edge begins a step later, and stays two."""
    out: list = []
    last: dict = {}
    for p, a, b, msg in sorted(intervals, key=lambda x: (str(x[0]), x[1])):
        prev = last.get(p)
        if prev is not None and any(abs(prev[2] - c) < 0.5 and abs(a - c) < 0.5 for c in cuts):
            prev[2] = max(prev[2], b)
            continue
        last[p] = [p, a, b, msg]
        out.append(last[p])
    return out


def _merge_parts(parts: list) -> dict:
    """One replay's answer from replays of consecutive parts [(a, b, res)], newest first: its intervals joined where
    they meet, counts added, and each point's not-judged share over the whole span (a part without it: none of it).
    What a point says now (share None: a window rule's last step) is the newest part's."""
    if len(parts) == 1:
        return parts[0][2]
    newest = parts[0][2]
    total = sum(b - a for a, b, _r in parts) or 1
    cuts = [a for a, _b, _r in parts[:-1]]  # the edges between parts
    out = {**newest, "intervals": _join([x for _a, _b, r in parts for x in r.get("intervals") or []], cuts)}
    for k in ("steps", "errors"):
        out[k] = sum(int(r.get(k) or 0) for _a, _b, r in parts)
    out["seconds"] = round(sum(float(r.get("seconds") or 0) for _a, _b, r in parts), 2)
    out["points"] = max(int(r.get("points") or 0) for _a, _b, r in parts)
    out["first_error"] = next((r["first_error"] for _a, _b, r in reversed(parts) if r.get("first_error")), None)
    for k in ("ids", "reads"):
        out[k] = list(dict.fromkeys(str(i) for _a, _b, r in parts for i in r.get(k) or []))
    out["failed"] = [x for _a, _b, r in parts for x in (r.get("failed") or []) if isinstance(r.get("failed"), list)]
    nj: dict = {}
    for i, (a, b, r) in enumerate(parts):
        for p, x in (r.get("not_judged_points") or {}).items():
            if not isinstance(x, dict) or (x.get("share") is None and i):
                continue
            y = nj.setdefault(p, {**x, "share": 0.0 if x.get("share") is not None else None, "now": bool(i == 0 and x.get("now"))})
            if x.get("share") is not None and y["share"] is not None:
                y["share"] += float(x["share"]) * (b - a) / total
    out["not_judged_points"] = {p: {**y, "share": None if y["share"] is None else round(y["share"], 4)}
                                for p, y in nj.items()}
    return out


def replay_for_test(app, rule: dict, start: float, end: float, step_s: int) -> dict:
    """replay() over [start, end) within RULE_TEST_S, newest part first. Out of time: what it judged, from
    "judged_from" up to `end`, with "stopped" saying so; nothing judged in time is a failure in the same words."""
    t0 = time.time()
    # each edge on a step of the run over the whole period, so each part's first step is one that run takes: a
    # window rule's steps go from `start`, a frame rule's are on the clock's grid of its step (_frame_run)
    size = max(1, RULE_TEST_PART_S // step_s) * step_s
    grid = min(step_s, 900) if rule.get("form") == "frame" else None
    cuts = [start]
    for k in range(1, int((end - start) // size) + 1):
        c = start + k * size
        c = math.ceil(c / grid) * grid if grid else c
        if cuts[-1] < c < end:
            cuts.append(c)
    cuts.append(end)
    parts, stopped = [], False
    for a, b in reversed(list(itertools.pairwise(cuts))):
        left = RULE_TEST_S - (time.time() - t0)
        res = replay(app, rule, a, b, step_s=step_s, wall_s=left) if left >= 1 else {"ok": False,
                                                                                     "error": "TimeoutError"}
        if _out_of_time(res):
            stopped = True
            break
        if not res.get("ok"):
            return res
        parts.append((a, b, res))
    if not parts:
        return {"ok": False, "error": limit_says()}
    out = _merge_parts(parts)
    out["judged_from"] = parts[-1][0]
    if stopped:
        out["stopped"] = limit_says()
    return out


def stored_extent(app, flt: str) -> dict:
    """How far back stored history goes for the points the filter `flt` matches (#570): {points, from (epoch s, or
    None: nothing stored), from_local, tz}, said in their sites' zone (calc_engine._zone_of_points)."""
    from baler import haystack_api as ha
    from baler.single import calc_engine
    from baler.single import findings as fx

    try:
        uris = [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(flt, None)] if flt.strip() else []
    except Exception:  # noqa: BLE001 - a filter that can't be read matches nothing here; the test says why
        uris = []
    first = None
    with app.pool.connection() as conn:
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            (got,) = conn.execute(f"SELECT min(first_ts) FROM points WHERE uri IN ({','.join('?' * len(part))}) AND "
                                  "last_ts IS NOT NULL", part).fetchone()
            if got is not None:
                first = got if first is None else min(first, got)
    tz = calc_engine._zone_of_points(app, uris) if uris else fx.site_tz(app, None)
    at = first / 1000 if first is not None else None
    return {"points": len(uris), "from": at, "from_local": fx.local(at, tz), "tz": tz}


def period_of(app, res: dict, asked: float, start: float, end: float) -> dict:
    """The period a test judged, in its points' sites' zone, named (calc_engine._zone_of_points)."""
    from baler import haystack_api as ha
    from baler.single import calc_engine
    from baler.single import findings as fx

    uris = [ha.ref_to_uri(str(p).lstrip("@")) for p in res.get("ids") or []]
    tz = calc_engine._zone_of_points(app, uris) if uris else fx.site_tz(app, None)
    return {"start": start, "end": end, "asked_start": asked, "tz": tz, "start_local": fx.local(start, tz),
            "end_local": fx.local(end, tz), "asked_start_local": fx.local(asked, tz)}


def _drawn(conn, uri: str, a: float, b: float) -> dict:
    """A point's stored readings in [a, b) to draw: ms times and values (None: no value), at most CHART_SAMPLES."""
    import numpy as np

    from baler.single import findings as fx
    from baler.single import history

    ts, vals = history.read_arrays(conn, uri, int(a * 1000), int(b * 1000))
    if not isinstance(vals, np.ndarray) or not len(ts):  # text values are not drawn
        return {"t": [], "v": [], "bool": False}
    v = vals.astype(np.float64)
    if len(ts) > CHART_SAMPLES:
        t, v2, _step = fx._bucket(np.asarray(ts), v, CHART_SAMPLES)
        return {"t": t, "v": v2, "bool": vals.dtype == bool}
    return {"t": [int(x) for x in ts], "v": [None if math.isnan(x) else float(x) for x in v.tolist()],
            "bool": vals.dtype == bool}


def by_unit(app, res: dict, v: dict, intervals: list, start: float, end: float) -> dict:
    """Each judged unit's fault periods over [start, end) in its site's clock with its zone named, and its hours;
    units in fault first; the first CHART_UNITS with a chart of the points the rule judges there and the others it
    read (CHART_POINTS at most), its fault periods to be shaded (#570)."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import findings as fx

    pm = fx._point_map(app)

    def unit_of(p) -> str:  # as rule_verdict.verdict finds a point's unit: its equipment, or itself
        uri = ha.ref_to_uri(str(p).lstrip("@"))
        return (pm.get(uri) or (None, None))[0] or uri
    pts: dict = {}  # each unit's points the rule judges, then the others its code read there (sib(), say)
    for p in dict.fromkeys(str(p).lstrip("@") for p in [*(res.get("ids") or []), *(res.get("reads") or [])]):
        pts.setdefault(unit_of(p), []).append(p)
    spans: dict = {}
    for p, a, b, _m in intervals:
        a, b = max(a, start), min(b, end)
        if b > a:
            spans.setdefault(unit_of(p), []).append((a, b))
    every = sorted(v.get("judged") or [], key=lambda x: not spans.get(x["equip"]))
    units = every[:UNITS_LISTED]
    recs = {}
    drawn = [str(p) for x in units[:CHART_UNITS] for p in pts.get(x["equip"], [])[:CHART_POINTS]]
    for r in app.backend.read_ids([oh.Ref(p) for p in drawn]) if drawn else []:
        if r:
            recs[str(r["id"].id)] = r
    out = []
    with app.pool.connection() as conn:
        for i, x in enumerate(units):
            site = (pm.get(next((ha.ref_to_uri(p) for p in pts.get(x["equip"], [])), "")) or (None, None))[1]
            tz = fx.site_tz(app, site)
            joined: list = []
            for a, b in sorted(spans.get(x["equip"], [])):
                if joined and a <= joined[-1][1]:
                    joined[-1][1] = max(joined[-1][1], b)
                else:
                    joined.append([a, b])
            u = {"equip": x["equip"], "dis": x["dis"], "site_dis": x.get("site_dis"), "tz": tz,
                 "hours": round(sum(b - a for a, b in joined) / 3600, 2), "count": len(joined),
                 "periods": [{"start": a, "end": b, "start_local": fx.local(a, tz), "end_local": fx.local(b, tz),
                              "hours": round((b - a) / 3600, 2)} for a, b in joined[:UNIT_PERIODS]]}
            if i < CHART_UNITS:
                u["series"] = [{"id": p, "name": str((recs.get(p) or {}).get("dis") or p),
                                "unit": str((recs.get(p) or {}).get("unit") or ""),
                                **_drawn(conn, ha.ref_to_uri(p), start, end)}
                               for p in pts.get(x["equip"], [])[:CHART_POINTS]]
            out.append(u)
    n, total = len(out), len(every)
    says = [f"Listed: the first {n} of {total} units judged (in fault first); the totals above count every one"
            if total > n else None,
            f"Charts for the first {CHART_UNITS} of {total} units judged (in fault first); the rest are listed"
            if n > CHART_UNITS else None]
    return {"units": out, "charts": min(n, CHART_UNITS), "units_judged": total, "not_listed": total - n,
            "says": ". ".join(s for s in says if s) or None}


def worded(rule: dict, res: dict) -> dict:
    """`res` with its error as the form says it (#503): a name the code doesn't have names the names it has, as
    code_places tells them for the rule's form."""
    from baler.single import code_places

    place = "rule_frame" if (rule.get("form") or "window") == "frame" else "rule_window"
    if isinstance(res, dict) and not res.get("ok", True) and res.get("error"):
        res["error"] = code_places.name_error(place, res["error"])
    if isinstance(res, dict) and res.get("first_error"):  # some steps failed: the first one's words
        res["first_error"] = code_places.name_error(place, res["first_error"])
    return res


def run_says(res: dict) -> list[str]:
    """Run now in words (#502): the faults it opened and cleared, then what it judged (its verdict's own words)."""
    if not res.get("ok"):
        return [f"Run now failed: {res.get('error') or 'the rule did not run'}. Nothing was opened or cleared"]
    a = res.get("applied") or {}
    o, c = int(a.get("opened") or 0), int(a.get("cleared") or 0)
    first = (f"Run now: opened {o} fault{'' if o == 1 else 's'}, cleared {c}" if o or c
             else "Run now: nothing changed, no fault opened or cleared")
    return [first, *((res.get("verdict") or {}).get("says") or [])]


def run_verdict(app, rule: dict, res: dict, at: float) -> dict:
    """What a run now (its test) judged, by unit (rule_verdict)."""
    look = int(rule.get("lookback_min") or 60) * 60
    return rule_verdict.verdict(app, rule, res, at - look, at)


def judgement(app) -> list[dict]:
    """Each enabled rule's last word on each point: [{rule_id, rule, point_uri, judged, reason, detail, at}]."""
    with app.pool.connection() as conn:
        # a rule run by the rules loop, a rule moved to a periods calc (the calc's on/off), or a periods calc of
        # its own ("calc:<id>"): each one's last word (review round 2: moved rules were left out)
        rows = conn.execute(
            "SELECT j.rule_id, coalesce(r.name, c.name), j.point_uri, j.judged, j.reason, j.detail, j.at FROM "
            "rule_judgement j LEFT JOIN rules r ON r.id = j.rule_id LEFT JOIN calcs c ON c.id = coalesce(r.calc_id, "
            "CASE WHEN r.id IS NULL AND j.rule_id LIKE 'calc:%' THEN CAST(substr(j.rule_id, 6) AS INTEGER) END) "
            "WHERE CASE WHEN r.id IS NOT NULL AND r.calc_id IS NULL THEN r.enabled ELSE c.enabled END = 1").fetchall()
    return [dict(zip(("rule_id", "rule", "point_uri", "judged", "reason", "detail", "at"), r)) for r in rows]


CLINICAL_CLEAR = "withheld: its unit is marked as serving clinical rooms (not a clear)"  # cleared_why (#408)


def _withheld_now(app, rule: dict, judged: dict | None) -> set[str]:
    """#408: the point URIs a run did not judge because `rule` is withheld where they are (health_safety.withheld's
    reason, as the run's not-judged points say it)."""
    from baler import haystack_api as ha

    src = (judged or {}).get("not_judged")
    if not isinstance(src, dict):
        src = (judged or {}).get("not_judged_points") or {}
    if not src:
        return set()
    why = _hs.withheld(app, rule)
    return {ha.ref_to_uri(str(p)) for p, x in src.items() if why and isinstance(x, dict) and x.get("reason") == why}


def apply(app, rule: dict, matches: dict, now: float | None = None, judged: dict | None = None) -> dict:
    """Open an alarm for each newly matching point, clear those that stopped. `judged`: the run's result, whose
    points not judged are recorded as such (record_judgement)."""
    from baler import haystack_api as ha

    now = now or time.time()
    with app.pool.connection() as conn:  # what this rule's runs had said before this one (#475: its starts)
        before = _fd.prior(conn, rule["id"])
    if judged is not None:
        record_judgement(app, rule, judged, now)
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
            held = _withheld_now(app, rule, judged) if set(open_rows) - set(want) else set()
            for uri, aid in open_rows.items():
                if uri not in want:
                    # #408: one that stopped as its unit was marked clinical is not a fault put right: said, and
                    # never notified as cleared (notify.owed)
                    conn.execute("UPDATE alarms SET cleared_at = ?, cleared_why = ? WHERE id = ?",
                                 (now, CLINICAL_CLEAR if uri in held else None, aid))
                    cleared += 1
            fault_validity.stamp_ids(app, ids)  # judged now: whether its inputs were valid, written once
            # when each began: "since" only after clean runs of the rule as it is now (#475), written once
            _fd.decide_live(conn, [(i, u) for i, u in zip(ids, [u for u in want if u not in open_rows])], before, now)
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
            got = conn.execute("INSERT OR IGNORE INTO alarms (rule_id, point_uri, message, severity, opened_at, "
                               "start_known, opened_why) VALUES (?,?,?,?,?,1,?) RETURNING id",
                               (ba.RULE_ID, uri, msg, sev, when, _fd.CONTROLLER)).fetchone()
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


def record_run(app, rule_id: str, at: float, error: str | None) -> None:
    """The rules loop's record of one rule's run: when, and its error (None: it ran clean). A unit is judged only
    by a rule that ran, inside its window (unit_health), so a rule the loop can't run is never read as clean."""
    from baler.single import unit_health

    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET last_run_at = ?, last_error = ? WHERE id = ?",
                     (at, str(error)[:2000] if error else None, rule_id))
        unit_health.record_run(conn, rule_id, at, str(error) if error else None)  # its run history: clear days


def evaluate_all(app, now: float | None = None) -> dict:
    out = {}
    for rule in rules(app, enabled_only=True):
        if rule.get("calc_id"):  # moved to a periods calc: the calculations engine judges it (calc_periods)
            continue
        at = now or time.time()
        try:
            res = evaluate(app, rule)
            out[rule["id"]] = apply(app, rule, res["matches"], judged=res) if res["ok"] else {"error": res.get("error")}
        except Exception as exc:
            record_run(app, rule["id"], at, f"{type(exc).__name__}: {exc}")
            raise
        record_run(app, rule["id"], at, None if res["ok"] else res.get("error") or "the rule failed")
    return out


HELD_TTL = 30.0  # seconds a page's held_states answer is reused while nothing it reads changed
_HELD: dict = {}


def held_states(app, aids: list[int], now: float | None = None) -> dict[int, dict]:
    """{alarm id: {id, ref, site_ref, state_word, not_now}} for the cleared alarms a finding holds (#472): what that
    finding says of its fault now, in its own words (findings.states: state_word as public() says it, so the
    Alarms row and the finding never disagree), for a whole page of rows in a few queries. Reused for HELD_TTL
    while which findings there are and which are on, their events, the rules' definitions and switches, the calcs'
    audit and the rules' last words are unchanged (a page refresh within it reads no finding again; what only time
    changes, a rule's run going stale, shows within HELD_TTL); `now` given: read afresh."""
    from baler.single import findings as fx

    aids = sorted(set(aids))
    if not aids:
        return {}
    with app.pool.connection() as conn:
        sig = conn.execute(
            "SELECT (SELECT max(id) FROM finding_events), (SELECT count(*) || ':' || coalesce(sum(occurring), 0) "
            "FROM findings), (SELECT group_concat(id || ':' || enabled || ':' || coalesce(calc_id, '') || ':' || "
            "coalesce(code_edited_at, '') || ':' || coalesce(pack_upgraded_at, '') || ':' || coalesce(verdict_at, ''), "
            "'|') FROM rules), (SELECT max(id) FROM calc_audit), (SELECT count(*) || ':' || coalesce(sum(enabled), 0) "
            "FROM calcs), (SELECT count(*) || ':' || coalesce(sum(judged), 0) FROM rule_judgement)").fetchone()
        key = (id(app.pool), tuple(aids))
        got = _HELD.get(key)
        mono = time.monotonic()
        if now is None and got and mono - got[0] < HELD_TTL and got[1] == sig:
            return got[2]
        pairs = []
        for i in range(0, len(aids), 500):
            part = aids[i:i + 500]
            # CROSS JOIN: one pass over the occurrences, then each one's finding by its key (no index on alarm_id;
            # findings first would probe every finding against every id of the page)
            pairs += conn.execute(
                "SELECT o.alarm_id, f.id, f.number, f.site FROM finding_occurrences o CROSS JOIN findings f ON f.id = "
                f"o.finding_id WHERE f.kind != 'manual' AND o.alarm_id IN ({','.join('?' * len(part))})", part).fetchall()
    pub = fx.states(app, [p[1] for p in pairs], now)  # each finding's state, as its own page words it
    out = {}
    for aid, fid, n, _site in pairs:
        p = pub.get(fid) or {}  # its ref and site ref as states() says them (one site name per site, not per row)
        out[aid] = {"id": fid, "ref": p.get("ref") or f"F-{n}", "site_ref": p.get("site_ref") or f"F-{n}",
                    "state_word": p.get("state_word"), "not_now": p.get("not_now")}
    if len(_HELD) > 64:
        _HELD.clear()
    _HELD[key] = (mono, sig, out)
    return out


def list_alarms(app, state: str = "open", scope=None, now: float | None = None) -> list[dict]:
    """`scope`: a site-limited caller's (baler.single.access.SiteScope): only alarms on what its sites hold. `now`:
    what the findings holding cleared alarms say as of then (held_states; default the clock)."""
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
    # #475: when each fault began (or only when it was found), as its finding and every other page say it, in its
    # site's zone (fault_dates, findings.local)
    from baler.single import findings as fx

    starts = _fd.alarm_starts(app, [r[0] for r in rows])
    pm = fx._point_map(app) if rows else {}
    zones: dict = {}

    def _start(aid, uri):
        t, ok = starts.get(aid, (None, False))
        site = (pm.get(uri) or (None, None))[1]
        if site not in zones:
            zones[site] = fx.site_tz(app, site)
        return {"start": t, "start_known": ok, "start_words": _fd.words(t, ok, zones[site]), "tz": zones[site],
                "site_dis": fx.site_name(app, site) if site else None}  # #405: each alarm names its site
    conn_names = connector_alarms.labels(app) if any(r[1].startswith(connector_alarms.RULE_PREFIX) for r in rows) else {}
    # #472: a cleared fault says what the finding holding it says of it now (fault_dates.not_now: stopped, unit off,
    # cannot be checked, rule changed), read for the whole page at once (held_states); one no finding holds says
    # when it stopped, in its site's clock (the shared formatter)
    held = held_states(app, [r[0] for r in rows if r[7] is not None], now)
    # #469: what a person decided on the finding holding each (won't fix, with its reason; snoozed until when)
    decided = fx.decided_by_alarm(app, [r[0] for r in rows], now)
    # #397: an open alarm on a point of a data feed that stopped names it, so the page says them as one entry
    from baler.single import causes

    waits = causes.alarms(app, [(r[0], r[3]) for r in rows if r[7] is None], now or time.time())
    for r in rows:  # set aside as a false finding, its alarm still open: the rule flags it now, said so
        d = decided.get(r[0])
        if d and d["set_aside"] and r[7] is None:
            decided[r[0]] = {**d, "words": d["words"] + fx.FLAGS, "line": d["line"] + fx.FLAGS}

    def _ended(aid, cleared, uri):
        if cleared is None:
            return {}
        site = (pm.get(uri) or (None, None))[1]
        if site not in zones:
            zones[site] = fx.site_tz(app, site)
        stopped = f"stopped {fx.local(cleared, zones[site])}"
        got = held.get(aid)
        if not got or not got["not_now"]:
            return {"ended_words": stopped, **({"finding": got} if got else {})}
        nn = got["not_now"]
        if nn["state"] == _fd.STOPPED:  # the finding's own words for it: "Stopped <time>" of its latest period
            words = stopped
        else:  # its state now, and when this alarm stopped if it is not the finding's latest period
            same = nn.get("end") is not None and abs(nn["end"] - cleared) < 1
            words = got["state_word"] + ("" if same else f" · this alarm {stopped}")
        return {"ended_words": words, "finding": got}

    def source(rule_id):
        return "controller" if rule_id == CONTROLLER else "connector" \
            if rule_id.startswith(connector_alarms.RULE_PREFIX) else "rule"
    return [{"muted": muted.get(r[0]) if r[7] is None else None, "id": r[0], "rule_id": r[1],
             "rule_name": r[2] or {"controller": "Controller alarm", "connector": "Connector down"}.get(source(r[1])),
             "source": source(r[1]), "point_ref": ref, "point_dis": dis.get(ref) or conn_names.get(r[3]) or ref,
             "message": r[4], "severity": r[5], "opened_at": r[6], "cleared_at": r[7], "acked_at": r[8],
             "acked_by": r[9], "continues": r[10], "cleared_why": r[11], "began": r[12] or r[6],
             "inputs_valid": r[13], **_start(r[0], r[3]), **_ended(r[0], r[7], r[3]),
             "decided": decided.get(r[0]), "accepted": bool((decided.get(r[0]) or {}).get("accepted")),
             "set_aside": bool((decided.get(r[0]) or {}).get("set_aside")), "waiting_on": waits.get(r[0])}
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
            from baler.single import rule_packs

            gone = rule_packs.replaced(app)  # code a pack re-install replaced: kept, offered back in the editor
            wait = None
            for r in out:
                state, why = _hs.decision(app, r)  # read only (round 7 review, H-A): the rule's page says it
                r["health_safety"] = {"state": state, "reason": why}
                if state == _hs.UNDECIDED:
                    if why == _hs.NOT_CHECKED:  # #502: what it waits for, and when (read once a page)
                        wait = wait or _hs.waiting(app)
                    r["health_safety"]["says"] = (f"health and safety check undecided: {why}"
                                                  + (f": {wait}" if why == _hs.NOT_CHECKED else ""))
                if r.get("calc_id") in open_:
                    r["not_judged"] = open_[r["calc_id"]]
                if gone.get(str(r["id"])):
                    r["replaced"] = gone[str(r["id"])]
            if claims.get("role") == "viewer":
                out = [{k: v for k, v in r.items() if k not in ("code", "replaced")} for r in out]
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
        # its health and safety decision, made off this request by the background worker (health_safety)
        _hs.request(app, {"filter": flt, "code": code, "form": form, "lookback_min": look})
        moved = next((x for x in rules(app) if x["id"] == rid and x.get("calc_id")), None)
        if moved:  # /rules is a view of the periods calc it moved to: the edit is a new version of that calc
            from baler.single import calc_periods
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )

            out = calc_periods.save_from_rule(app, moved, who_is(app, require(h, app, "admin") or {}) or "admin",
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
        POST /rules/to-calcs saves calc expressions, and POST /rules/history-test runs code that is not saved: each
        admin and the code grant (#611). The rest run a saved rule's code: admins."""
        parts = path.strip("/").split("/")
        if parts == ["rules", "to-calcs"]:
            allowed = require_code(h, app)
        elif parts == ["rules", "history-test"]:
            allowed = require_code(h, app, testing=True)
        else:
            allowed = require(h, app, "admin")
        if not allowed:
            return
        if parts == ["rules", "to-calcs"]:  # move rules (all, or {"ids": [...]}) to periods calcs
            from baler.single import calc_periods

            req = json_body(h) or {}
            ids = req.get("ids") if isinstance(req, dict) else []
            if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
                send_json(h, 400, {"error": 'send {"ids": [rule id, ...]}, or nothing for every rule'})
                return
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )

            who = who_is(app, require(h, app, "admin") or {}) or "admin"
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
            t0 = time.time()
            ran = calc_engine.tick(app, only=int(found[0]["calc_id"]))
            # #502: what it judged now, from the same answer its Test gives, and the faults this run opened and cleared
            res = evaluate(app, found[0])
            if res.get("ok"):
                res["verdict"] = run_verdict(app, found[0], res, t0)
            with app.pool.connection() as conn:
                opened, cleared = conn.execute(
                    "SELECT count(*) FILTER (WHERE opened_at >= ?), count(*) FILTER (WHERE cleared_at >= ?) FROM alarms "
                    "WHERE rule_id = ? AND backfilled = 0", (t0 - 1, t0 - 1, found[0]["id"])).fetchone()
            out = {"ok": bool(res.get("ok")), "calc": ran, "applied": {"opened": opened, "cleared": cleared},
                   "verdict": res.get("verdict"), "error": res.get("error")}
            out["says"] = run_says(out)
            send_json(h, 200, worded(found[0], out))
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
        at = time.time()
        recording = parts[2] == "run" and not found[0].get("calc_id")
        from baler.single import script

        try:
            with script.testing() if parts[2] == "test" else contextlib.nullcontext():  # Test now writes nothing (#611)
                res = evaluate(app, found[0])
            if res["ok"]:
                matches = res["matches"]
                if parts[2] == "run":
                    res["applied"] = apply(app, found[0], matches, judged=res)
                res["verdict"] = run_verdict(app, found[0], res, at)
                if parts[2] == "run":  # #502: never silent: what it opened and cleared, and what it judged
                    res["says"] = run_says(res)
                res.pop("ids", None)
                res["matches"] = [{"point_ref": k, "point_dis": k,
                                   "message": v if isinstance(v, str) else found[0]["name"]} for k, v in matches.items()]
        except Exception as exc:
            # as evaluate_all: the run is recorded after apply, with its error; a failed apply never reads clean
            if recording:
                record_run(app, found[0]["id"], at, f"{type(exc).__name__}: {exc}")
            raise
        if recording:
            record_run(app, found[0]["id"], at, None if res["ok"] else res.get("error") or "the rule failed")
        res = worded(found[0], res)
        if parts[2] == "run" and not res.get("ok"):
            res["says"] = run_says(res)
        send_json(h, 200, res)

    def _over_history(h, app, parts):
        """POST /rules/history-test {filter, code, name?, cost_per_hour?, days=30 | start, end | all, step_min=60}:
        an unsaved rule over the past `days`, a period, or all stored history of its points, as fault history, by
        unit with charts (#570; within RULE_TEST_S, else its newest part, said so); stores nothing.
        {filter, extent: true}: how far back stored history goes for its points; nothing is run.
        POST /rules/<id>/backfill {days | start, end, step_min}: a saved rule's
        past faults stored as backfilled alarms. Each answers what it judged, by unit ("verdict": rule_verdict)."""
        req = json_body(h) if h.headers.get("Content-Length") not in (None, "0") else {}
        test = parts[1] == "history-test"
        if not isinstance(req, dict) or (test and not isinstance(req.get("filter") or "", str)):
            send_json(h, 400, {"error": "send the rule as {filter, code, ...}"})
            return
        if test and req.get("extent"):  # how far back stored history goes for its points; nothing is run (#570)
            send_json(h, 200, {"ok": True, "stored": stored_extent(app, req.get("filter") or "")})
            return
        try:
            step_min = _number(req.get("step_min", 60), "step_min")
            if not 5 <= step_min <= 1e6:
                raise ValueError("step_min is from 5 to 1,000,000")
            step_s = int(step_min * 60)
            now = time.time()
            if test and req.get("all"):  # all stored history of the points the rule matches (#570)
                start, end = stored_extent(app, req.get("filter") or "")["from"], now
                if start is None:
                    raise ValueError("nothing is stored for the points the rule's filter matches")
                start = min(start, now - step_s)
            elif req.get("start") is not None:  # 0 is an instant, not one left out
                start, end = _at(req["start"]), (_at(req["end"], "end") if req.get("end") is not None else now)
            else:
                days = _number(req.get("days", 30), "days")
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
            from baler.single import script

            with script.testing():  # a test writes nothing, whatever its code asks (#611)
                res = replay_for_test(app, rule, start, end, step_s)
            if res["ok"]:  # over what it judged: the whole period, or (out of time) its newest part (#570)
                a, intervals = res.pop("judged_from", start), res.pop("intervals")
                v = rule_verdict.verdict(app, rule, res, a, end)
                res["faults"], res["verdict"] = history_verdict(app, rule, intervals, v, a, end)
                res["by_unit"] = by_unit(app, res, res["verdict"], intervals, a, end)
                res["period"] = period_of(app, res, start, a, end)
                res["stored"] = stored_extent(app, rule["filter"])
                if res.get("stopped"):
                    res["stopped"] = (f"{res['stopped']}: it judged {res['period']['start_local']} to "
                                      f"{res['period']['end_local']} only, of the period from "
                                      f"{res['period']['asked_start_local']}; what it found there is below")
            send_json(h, 200, worded(rule, res))
            return
        found = [r for r in rules(app) if r["id"] == parts[1]]
        if not found:
            send_json(h, 404, {"error": "no such rule"})
            return
        send_json(h, 200, worded(found[0], backfill(app, found[0], start, end, step_s=step_s, judge=True)))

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
        now = time.time()
        with app.pool.connection() as conn:
            n = conn.execute("UPDATE alarms SET acked_at = ?, acked_by = ? WHERE id = ? AND acked_at IS NULL",
                             (now, who, int(parts[1]))).rowcount
            there = n or conn.execute("SELECT 1 FROM alarms WHERE id = ?", (int(parts[1]),)).fetchone()
            new = [f for (f,) in conn.execute("SELECT DISTINCT f.id FROM finding_occurrences o JOIN findings f ON f.id = "
                                              "o.finding_id WHERE o.alarm_id = ? AND f.kind != 'manual' AND f.state = "
                                              "'new'", (int(parts[1]),))] if n else []
        if new:  # #469: its finding is acknowledged with it, by the same person at the same time
            from baler.single import findings as fx

            actor = {**fx.actor_of(app, claims), "who": who}
            for fid in new:
                try:
                    fx.act(app, fid, "ack", {"note": "acknowledged with its alarm"}, actor, now)
                except fx.FindingError:  # changed meanwhile: it says its own state
                    pass
                except Exception:  # #630: the alarm is acknowledged: said so, and why its finding is not, logged
                    import logging

                    logging.getLogger(__name__).exception("alarms: acknowledging finding %s with alarm %s", fid, parts[1])
        if n:
            send_json(h, 200, {"ok": True})
        else:  # said in words, as every other refusal is
            send_json(h, 409 if there else 404, {"ok": False, "error": "already acknowledged" if there else "no such alarm"})

